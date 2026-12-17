# -*- coding: utf-8 -*-
"""
data/db_core/_trade_dates.py
原 data/db_core.py L1529-L2049（V26.88 拆分）

【职责】
- 交易日集合查询（get_existing_trade_dates / get_all_stock_codes）
- 最新交易日锚定（含半残日检测 + 回退到次新完整日）
- P1 候选代码筛选（市值/估值/退市股过滤）
- QFQ 前复权 + 衍生指标绑定
- 股票基础信息同步（stock_basic L+D+P 合并 + 日线兜底 + Tushare 补全）

【公开 API】（11 个，全 SHIM_API.md 锁住）
- get_existing_trade_dates
- get_all_stock_codes
- get_latest_daily_data_trade_date_yyyymmdd
- is_max_trade_date_daily_rows_sparse
- get_p1_candidate_codes
- get_stock_data_qfq
- get_name_map / get_stock_names
- map_ts_codes_to_names_local / get_index_latest_from_daily_data（尾部归入 _schema_v26.py，此处不重复）
"""
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Set, Tuple, List, Optional

import pandas as pd

from data.db_core._connection import (
    precompute_indicators,
    get_read_conn_singleton,
    table_exists,
    init_tushare_pro,
)

_READ_FAIL_SENTINEL = object()  # 模块级哨兵对象：区分「读不到库」与「库真的空」


# ==================== SQL 日期归一（防「字符串比日期」事故） ====================
# 【P0 修复 2026-11-13】为什么需要这个：
#   库里的日期列同时存在三种物理形态 ——
#     · DATE 类型（signal_log.log_date）
#     · 'YYYY-MM-DD' 字符串（daily_data.trade_date / dim_trade_calendar.trade_date）
#     · 'YYYYMMDD' 字符串（部分历史表 / 内存拼装值）
#   写成 `CAST(col AS VARCHAR) >= '20260915'` 时，'2026-11-10' 与 '20260915'
#   逐字符比较在第 5 位遇到 '-' (0x2D) < '0' (0x30) → 恒为 FALSE。
#   后果是「查询静默返回 0 行」，而不是报错 —— 2026-11 的诚实体检连续数周
#   统计到 0 笔交易正是这个原因（core/stop_rule_backtest.py）。
#   统一用本函数生成比较表达式，永不再手写 CAST(... AS VARCHAR) 比大小。
#
# 用法：
#   expr = sql_date_norm("trade_date")
#   con.execute(f"SELECT ... WHERE {expr} >= CAST(? AS DATE)", ["2026-09-15"])
#
# 注意：参数必须是带横线的 'YYYY-MM-DD'（DuckDB 不接受 'YYYYMMDD' 的 DATE 转换）。
DATABASE_DATE_FORMATS = ("%Y-%m-%d", "%Y%m%d", "%Y/%m/%d")


def sql_date_norm(column: str) -> str:
    """返回把任意日期形态归一成 DATE 的 SQL 表达式（可用于 WHERE / ORDER BY）。"""
    col = str(column or "").strip()
    if not col:
        raise ValueError("sql_date_norm: column 不能为空")
    # COALESCE 顺序有讲究：先试原生 DATE 转换（最快），再试 %Y%m%d 解析。
    return (
        "COALESCE("
        f"TRY_CAST({col} AS DATE), "
        f"TRY_STRPTIME(CAST({col} AS VARCHAR), '%Y%m%d')::DATE"
        ")"
    )


def to_sql_date_param(ymd_or_dash: str) -> str:
    """把 'YYYYMMDD' / 'YYYY-MM-DD' 统一成 DuckDB 认的 'YYYY-MM-DD'。"""
    s = str(ymd_or_dash or "").strip()
    digits = re.sub(r"\D", "", s)
    if len(digits) != 8:
        raise ValueError(f"to_sql_date_param: 无法解析日期 {ymd_or_dash!r}")
    return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"


def is_trade_date_local(ymd: str) -> Optional[bool]:
    """本地交易日历兜底查询：True/False，库不可用或未收录返回 None。

    【P0 修复 2026-11-13】给 daemon 的 is_today_trading_day_sse 当兜底，
    避免「Tushare trade_cal 网络失败 → 整天按非交易日跳过」（历史上 34 次）。
    只读、无网络、单表扫 1 行，成本可忽略。
    """
    try:
        day = to_sql_date_param(ymd)
    except ValueError:
        return None
    try:
        con = get_read_conn_singleton()
        if con is None:
            return None
        if not table_exists("dim_trade_calendar"):
            return None
        row = con.execute(
            "SELECT is_open FROM dim_trade_calendar "
            "WHERE trade_date = ? OR trade_date = ? LIMIT 1",
            [day, str(ymd)],
        ).fetchone()
        if not row:
            return None
        return bool(row[0])
    except Exception as e:  # noqa: BLE001
        logging.debug("本地交易日历查询失败（忽略）: %s", e)
        return None


def get_existing_trade_dates():
    """返回日线库中已存在的全部交易日期（降序列表，元素为库内存储格式）。"""
    con = get_read_conn_singleton(max_wait_sec=45.0)
    if con is None:
        logging.warning("get_existing_trade_dates: 无法获取只读连接（可能被另一进程独占锁）")
        return _READ_FAIL_SENTINEL
    try:
        dates = con.execute("SELECT DISTINCT trade_date FROM daily_data ORDER BY trade_date DESC").fetchall()
        return [d[0] for d in dates]
    except Exception as e:
        msg = str(e).lower()
        if ("catalog error" in msg or "does not exist" in msg or "no such table" in msg) and "io error" not in msg:
            logging.debug("get_existing_trade_dates: daily_data 表不存在（真·库空），返回空列表")
            return []
        logging.warning("get_existing_trade_dates 查询失败（连接可能已失效/库被独占锁）: %s", e)
        return _READ_FAIL_SENTINEL


def get_all_stock_codes():
    """返回日线库中出现过的全部 ts_code。"""
    con = get_read_conn_singleton(max_wait_sec=120.0)
    if con is None:
        logging.error("get_all_stock_codes: 无法建立 DuckDB 只读连接（占锁超时）")
        return []
    try:
        codes = con.execute("SELECT DISTINCT ts_code FROM daily_data").fetchall()
        return [c[0] for c in codes]
    except Exception as e:
        logging.debug("get_all_stock_codes 查询失败: %s", e, exc_info=True)
        return []


def _trade_date_value_to_yyyymmdd(raw):
    """将库内 trade_date 单元格规范为 8 位 YYYYMMDD；无法解析则返回空串。"""
    if raw is None:
        return ""
    s = re.sub(r"[^0-9]", "", str(raw).strip())[:8]
    return s if len(s) == 8 else ""


def _resolve_p1_daily_anchor_trade_date(con):
    """选择 P1 初筛 / 洗盘锚定用的 trade_date。"""
    try:
        base_table = "daily_data" if table_exists("daily_data") else (
            "vw_daily_data_compat" if table_exists("vw_daily_data_compat") else "daily_data"
        )
        rows = con.execute(
            f"""
            SELECT trade_date, COUNT(*) AS n
            FROM {base_table}
            GROUP BY trade_date
            ORDER BY trade_date DESC
            LIMIT 2
            """
        ).fetchall()
    except Exception as e:
        logging.debug("_resolve_p1_daily_anchor_trade_date: %s", e)
        return None, ""
    if not rows:
        return None, ""
    d_anchor = rows[0][0]
    if len(rows) >= 2:
        d0, n0 = rows[0][0], int(rows[0][1] or 0)
        d1, n1 = rows[1][0], int(rows[1][1] or 0)
        if n1 > 0 and n0 < max(500, int(0.85 * n1)):
            logging.info(
                "P1 日线锚定：采用 %s（%d 行）替代 MAX 日 %s（%d 行），避免日内未完整同步导致截面漂移",
                d1, n1, d0, n0,
            )
            d_anchor = d1
    ymd = _trade_date_value_to_yyyymmdd(d_anchor)
    return d_anchor, ymd


def get_latest_daily_data_trade_date_yyyymmdd():
    """返回用于 P1 锚定的 trade_date（YYYYMMDD 字符串）。"""
    if not (table_exists('vw_daily_data_compat') or table_exists('daily_data')):
        return ""
    con = get_read_conn_singleton(max_wait_sec=60.0)
    if con is None:
        return ""
    try:
        _, ymd = _resolve_p1_daily_anchor_trade_date(con)
        return ymd
    except Exception as e:
        logging.debug("get_latest_daily_data_trade_date_yyyymmdd 失败: %s", e)
        return ""


def is_max_trade_date_daily_rows_sparse() -> Tuple[bool, str, int, int]:
    """判断「库内最新交易日」相对「次新交易日」行数是否异常偏少。"""
    empty = (False, "", 0, 0)
    if not table_exists("daily_data"):
        return empty
    con = get_read_conn_singleton(max_wait_sec=60.0)
    if con is None:
        return empty
    try:
        base_table = "daily_data" if table_exists("daily_data") else (
            "vw_daily_data_compat" if table_exists("vw_daily_data_compat") else "daily_data"
        )
        rows = con.execute(
            f"""
            SELECT trade_date, COUNT(*) AS n
            FROM {base_table}
            GROUP BY trade_date
            ORDER BY trade_date DESC
            LIMIT 2
            """
        ).fetchall()
    except Exception as e:
        logging.debug("is_max_trade_date_daily_rows_sparse: %s", e)
        return empty
    if not rows:
        return empty
    d0, n0 = rows[0][0], int(rows[0][1] or 0)
    ymd0 = _trade_date_value_to_yyyymmdd(d0)
    if len(rows) < 2:
        sparse = n0 < 500
        return sparse, ymd0, n0, 0
    n1 = int(rows[1][1] or 0)
    if n1 <= 0:
        sparse = n0 < 500
        return sparse, ymd0, n0, n1
    floor_n = max(500, int(0.85 * n1))
    sparse = n0 < floor_n
    return sparse, ymd0, n0, n1


def get_p1_candidate_codes(min_mv_wan=None):
    """在锚定交易日上按流通市值与估值区间筛选 P1 候选代码。"""
    if min_mv_wan is None:
        try:
            from core.config_manager import get_strategy_min_circ_mv_wan
            min_mv_wan = int(get_strategy_min_circ_mv_wan())
        except Exception:
            try:
                import constants
                min_mv_wan = int(getattr(constants, "STRATEGY_MIN_CIRC_MV_WAN", 1_200_000))
            except Exception:
                min_mv_wan = 1_200_000
    try:
        min_mv_wan = max(0, int(min_mv_wan))
    except (TypeError, ValueError):
        min_mv_wan = 1_000_000
    con = get_read_conn_singleton(max_wait_sec=120.0)
    if con is None:
        logging.error("get_p1_candidate_codes: 无法建立 DuckDB 只读连接（占锁超时）")
        return []
    try:
        if table_exists("daily_data"):
            try:
                _dd_cols = {c[1] for c in con.execute("PRAGMA table_info('daily_data')").fetchall()}
                _needed = {'pe_ttm', 'circ_mv', 'total_mv'}
                if _needed.issubset(_dd_cols):
                    anchor_sql = "daily_data"
                elif table_exists("vw_daily_data_compat"):
                    anchor_sql = "vw_daily_data_compat"
                else:
                    anchor_sql = "daily_data"
            except Exception:
                anchor_sql = "daily_data" if table_exists("daily_data") else ("vw_daily_data_compat" if table_exists("vw_daily_data_compat") else "daily_data")
        elif table_exists("vw_daily_data_compat"):
            anchor_sql = "vw_daily_data_compat"
        else:
            return []
        con.execute(f"SELECT 1 FROM {anchor_sql} LIMIT 1").fetchone()
    except Exception as e:
        logging.debug("get_p1_candidate_codes: 日线存在性探测失败，返回空候选: %s", e, exc_info=True)
        return []
    try:
        anchor_date, _ = _resolve_p1_daily_anchor_trade_date(con)
        if anchor_date is None:
            return []

        schema_df = con.execute(f"DESCRIBE {anchor_sql}").fetchdf()
        cols = set(schema_df['column_name'].astype(str).tolist()) if ('column_name' in schema_df.columns) else set(schema_df['name'].astype(str).tolist())
        has_pe_ttm = 'pe_ttm' in cols
        has_pe = 'pe' in cols
        if has_pe_ttm and has_pe:
            pe_filter = "((pe > 0 AND pe <= 300) OR (pe_ttm > 0 AND pe_ttm <= 300))"
        elif has_pe_ttm:
            pe_filter = "(pe_ttm > 0 AND pe_ttm <= 300)"
        elif has_pe:
            pe_filter = "(pe > 0 AND pe <= 300)"
        else:
            pe_filter = "1=1"

        circ_col = "circ_mv" if "circ_mv" in cols else ("total_mv" if "total_mv" in cols else None)
        mv_clause = f"{circ_col} >= ?" if circ_col else "1=1"

        active_join = ""
        if table_exists("dim_security"):
            try:
                _dim_cols = {c[1] for c in con.execute("PRAGMA table_info('dim_security')").fetchall()}
                if "is_active" in _dim_cols:
                    active_join = (
                        " AND d.ts_code IN (SELECT ts_code FROM dim_security WHERE is_active = TRUE) "
                    )
                else:
                    logging.warning(
                        "get_p1_candidate_codes: dim_security 缺 is_active 列，过滤退市股功能未生效，请运行 sync_stock_basic 后重试。"
                    )
            except Exception as _e:
                logging.debug("get_p1_candidate_codes: dim_security 检测失败: %s", _e)

        query = f"""
            SELECT DISTINCT d.ts_code
            FROM {anchor_sql} d
            WHERE d.trade_date = ?
              AND d.ts_code NOT LIKE '%.BJ'
              AND {mv_clause.replace(circ_col, f'd.{circ_col}') if circ_col else '1=1'}
              AND {pe_filter}
              {active_join}
        """
        params = [anchor_date]
        if circ_col:
            params.append(min_mv_wan)
        codes = con.execute(query, params).fetchall()
        return [c[0] for c in codes]
    except Exception as e:
        logging.error(f"🚨 [初筛崩溃] 提取基础池时异常: {e}")
        return get_all_stock_codes()


def get_stock_data_qfq(ts_code, limit=400, offset=0):
    """取出历史数据 -> 动态执行前复权 -> 绑定计算全量技术指标 -> 返回。"""
    try:
        con = get_read_conn_singleton()
        if con is None:
            # 【首屏提速 2026-12-17】主库被 daemon 等外部进程独占时，这里每次调用都会打一条
            # error，逐票补水时会刷几十条。降级为 debug：连接可用性由 _connection 统一告警。
            logging.debug(f"[连接阻断] 无法获取 DuckDB 只读连接，跳过 {ts_code} K线读取")
            return pd.DataFrame()

        limit = max(1, min(int(limit), 5000))
        offset = max(0, int(offset))
        source_table = "daily_data"
        if not table_exists("daily_data"):
            source_table = "vw_daily_data_compat" if table_exists("vw_daily_data_compat") else "daily_data"
        else:
            try:
                _dd_cols = {c[1] for c in con.execute("PRAGMA table_info('daily_data')").fetchall()}
                _needed_v26 = {'fund_memory_score', 'capital_resonance_score', 'ma20'}
                if not _needed_v26.issubset(_dd_cols) and table_exists("vw_daily_data_compat"):
                    source_table = "vw_daily_data_compat"
            except Exception:
                pass
        query = f"""
            SELECT * FROM {source_table}
            WHERE ts_code = ?
            ORDER BY trade_date DESC LIMIT ? OFFSET ?
        """
        df = con.execute(query, [str(ts_code), limit, offset]).fetchdf()

        if not df.empty and 'trade_date' in df.columns:
            numeric_cols = [
                'open', 'high', 'low', 'close', 'pre_close', 'vol', 'volume', 'amount',
                'adj_factor', 'pe', 'pe_ttm', 'pb', 'ps_ttm', 'circ_mv', 'total_mv',
                'turnover_rate', 'turnover_rate_f', 'vol_ratio'
            ]
            for c in numeric_cols:
                if c in df.columns:
                    df[c] = pd.to_numeric(df[c], errors='coerce')

            df['trade_date'] = pd.to_datetime(df['trade_date'], errors='coerce').dt.strftime('%Y%m%d')
            df = df.dropna(subset=['trade_date'])

            df = df.sort_values('trade_date').reset_index(drop=True)

            try:
                from core.strategies.fund_mv_utils import series_effective_turnover_f_daily
                if not df.empty and "close" in df.columns and ("vol" in df.columns or "volume" in df.columns):
                    df["turnover_rate_f"] = series_effective_turnover_f_daily(df)
            except Exception as e:
                logging.debug("turnover_rate_f 日线回填跳过 [%s]: %s", ts_code, e)

            is_qfq_done = False
            if 'adj_factor' in df.columns:
                df['adj_factor'] = df['adj_factor'].ffill().bfill()
                latest_factor = df['adj_factor'].iloc[-1]

                if pd.notna(latest_factor) and latest_factor > 0:
                    df['qfq_factor'] = df['adj_factor'] / latest_factor
                    for col in ['open', 'high', 'low', 'close', 'pre_close']:
                        if col in df.columns:
                            df[col] = df[col] * df['qfq_factor']
                    df.drop(columns=['qfq_factor'], inplace=True, errors='ignore')
                    is_qfq_done = True

            try:
                df = precompute_indicators(df)
                df = annotate_list_days(df, ts_code=str(ts_code), as_of_date=str(df['trade_date'].iloc[-1]))
                logging.info(f"[{ts_code}] 已完成 QFQ({is_qfq_done}) + 指标绑定 + 上市日注入，返回 {len(df)} 行")
            except Exception as e:
                logging.error(f"🚨 [{ts_code}] 绑定的衍生指标计算失败: {e}，启动极简滚动兜底防崩矩阵")

                if 'close' in df.columns:
                    close_s = df['close']
                    ma_windows = {'ma5': 5, 'ma10': 10, 'ma20': 20, 'ma30': 30, 'ma60': 60, 'ma120': 120, 'ma250': 250}
                    for col, w in ma_windows.items():
                        if col not in df.columns:
                            df[col] = close_s.rolling(window=w, min_periods=1).mean().ffill().bfill()

                    if 'boll_mid' not in df.columns:
                        df['boll_mid'] = df['ma20']
                    if 'boll_upper' not in df.columns:
                        df['boll_upper'] = df['boll_mid'] * 1.1
                    if 'boll_lower' not in df.columns:
                        df['boll_lower'] = df['boll_mid'] * 0.9
                    if 'vwap' not in df.columns:
                        df['vwap'] = close_s

                if 'vma5' not in df.columns and 'vol' in df.columns:
                    df['vma5'] = df['vol'].rolling(window=5, min_periods=1).mean().ffill().bfill()

                other_cols = [
                    'macd_diff', 'macd_dea', 'macd_bar', 'atr', 'atr_pct', 'atr20',
                    'bias_20', 'rsi_6', 'max_60d_pct', 'ma20_slope_5'
                ]
                for col in other_cols:
                    if col not in df.columns:
                        df[col] = 0.0

                logging.warning(f"⚠️ [{ts_code}] 兜底完毕，已启用极简滚动矩阵，保证下游策略不断流！")

            try:
                df = annotate_list_days(df, ts_code=str(ts_code), as_of_date=str(df['trade_date'].iloc[-1]))
            except Exception as _e_ld:
                logging.debug("[%s] 上市日注入跳过: %s", ts_code, _e_ld)
            return df

        return pd.DataFrame()
    except Exception as e:
        logging.error(f"🚨 [致命断层] 提取 {ts_code} K线时报错: {e}")
        return pd.DataFrame()


def get_name_map():
    """名称映射别名，与 get_stock_names 一致。"""
    return get_stock_names()


_STOCK_BASIC_BACKFILL_CAP = 400


def _fetch_merged_stock_basic_tushare(pro) -> pd.DataFrame:
    """合并 list_status=L/D/P 的全市场 stock_basic，去重时保留先出现的行。"""
    fields = "ts_code,name,industry,list_date,delist_date,list_status"
    parts: List[pd.DataFrame] = []
    for st in ("L", "D", "P"):
        try:
            df = pro.stock_basic(exchange="", list_status=st, fields=fields)
            if df is not None and not df.empty:
                parts.append(df)
        except Exception as e:
            logging.warning("stock_basic list_status=%s 拉取失败（跳过该桶）: %s", st, e)
    if not parts:
        return pd.DataFrame()
    merged = pd.concat(parts, ignore_index=True)
    merged = merged.copy()
    merged["ts_code"] = merged["ts_code"].astype(str)
    merged = merged.drop_duplicates(subset=["ts_code"], keep="first")
    return merged


def _backfill_stock_basic_from_daily_gaps(pro, base_df: pd.DataFrame) -> pd.DataFrame:
    """daily_data 中存在但 L+D+P 主表未覆盖的 ts_code，按只请求补行。"""
    fields = "ts_code,name,industry,list_date,delist_date,list_status"
    have: Set[str] = {
        str(x).strip().upper() for x in base_df["ts_code"].tolist() if str(x).strip()
    }
    if not table_exists("daily_data"):
        return pd.DataFrame()
    try:
        con = get_read_conn_singleton()
        dfc = con.execute("SELECT DISTINCT ts_code FROM daily_data").fetchdf()
    except Exception as e:
        logging.debug("_backfill_stock_basic_from_daily_gaps: distinct 失败: %s", e)
        return pd.DataFrame()
    if dfc is None or dfc.empty:
        return pd.DataFrame()
    missing: List[str] = []
    for raw in dfc["ts_code"].tolist():
        tc = str(raw).strip()
        if not tc or tc.upper() in have:
            continue
        missing.append(tc)
    if not missing:
        return pd.DataFrame()
    cap = int(_STOCK_BASIC_BACKFILL_CAP)
    if len(missing) > cap:
        logging.warning(
            "stock_basic 日线兜底：未命中主表的 distinct 代码数=%s，超过 cap=%s，仅补前 %s 只",
            len(missing), cap, cap,
        )
        missing = missing[:cap]
    out_parts: List[pd.DataFrame] = []
    for i, tc in enumerate(missing):
        try:
            df1 = pro.stock_basic(ts_code=tc, fields=fields)
            if df1 is not None and not df1.empty:
                out_parts.append(df1)
        except Exception as e:
            logging.debug("stock_basic 单只补全失败 ts_code=%s: %s", tc, e)
        if i > 0 and (i + 1) % 40 == 0:
            time.sleep(0.15)
    if not out_parts:
        return pd.DataFrame()
    extra = pd.concat(out_parts, ignore_index=True)
    extra["ts_code"] = extra["ts_code"].astype(str)
    return extra


def _read_security_dim_df() -> pd.DataFrame:
    """优先读取 dim_security；不存在则回退 stock_basic。"""
    con = get_read_conn_singleton()
    if con is None:
        return pd.DataFrame()
    for tbl in ("dim_security", "stock_basic"):
        try:
            if table_exists(tbl):
                try:
                    df = con.execute(
                        f"SELECT ts_code, name, industry, list_date FROM {tbl}"
                    ).fetchdf()
                except Exception:
                    df = con.execute(
                        f"SELECT ts_code, name, industry FROM {tbl}"
                    ).fetchdf()
                if df is not None and not df.empty:
                    return df
        except Exception:
            continue
    return pd.DataFrame()


_SECURITY_LIST_DATE_CACHE: dict = {}
_SECURITY_LIST_DATE_CACHE_TS: float = 0.0
_SECURITY_LIST_DATE_TTL_SEC = 900.0


def _load_security_list_date_map() -> dict:
    """读 dim_security.stock_basic 的 ts_code -> list_date 映射（进程内 TTL 缓存）。

    【V30-修复】次新股过滤（P1 event_filter / P2 次新拦截 / P5 新股掩码）此前全部拿到
    默认值 list_days=999，等于完全放行。这里把 Tushare stock_basic 落库的上市日统一
    注入到日线 DataFrame 与实时快照，让过滤链真正拿得到上市天数。
    TTL 缓存避免每只票都打一次 DuckDB（全市场 1000+ 只会放大成秒级 IO）。
    """
    global _SECURITY_LIST_DATE_CACHE, _SECURITY_LIST_DATE_CACHE_TS
    now_ts = time.time()
    if _SECURITY_LIST_DATE_CACHE and (now_ts - _SECURITY_LIST_DATE_CACHE_TS) < _SECURITY_LIST_DATE_TTL_SEC:
        return _SECURITY_LIST_DATE_CACHE
    out: dict = {}
    try:
        df = _read_security_dim_df()
        if df is not None and not df.empty and "ts_code" in df.columns:
            ld = df.get("list_date")
            for code, val in zip(df["ts_code"].astype(str), ld if ld is not None else []):
                txt = "" if val is None else str(val).strip()
                if len(txt) >= 10:
                    txt = txt[:10]
                if txt and len(txt) == 8 and txt.isdigit():
                    txt = f"{txt[:4]}-{txt[4:6]}-{txt[6:8]}"
                if txt:
                    out[code] = txt
    except Exception as e:
        logging.debug("_load_security_list_date_map 失败: %s", e)
    _SECURITY_LIST_DATE_CACHE = out
    _SECURITY_LIST_DATE_CACHE_TS = now_ts
    return out


def annotate_list_days(
    df: pd.DataFrame,
    ts_code: str = "",
    as_of_date: str = "",
) -> pd.DataFrame:
    """给日线 DataFrame 附加 list_date / list_days 两列（就地修改并返回同一对象）。

    - list_date: YYYY-MM-DD 字符串，缺失留空
    - list_days: 自然日天数；dim_security 缺失时回退 len(df)（≈ 上市以来可用 K 线根数）
    list_days 刻意用自然日而不是交易日计数：调用方的阈值（10/20/30/60/90 日）都是
    「上市初期高波动」的粗筛口径，自然日更保守（数值更大 → 更少误杀），且与
    event_filter.is_new_stock 的实现口径完全一致，避免两处对同一天给出不同结论。
    """
    if df is None or len(df) == 0:
        return df
    code = str(ts_code or "").strip()
    if not code:
        return df
    ld_map = _load_security_list_date_map()
    list_date = str(ld_map.get(code, "") or "")
    if list_date:
        if "list_date" in df.columns:
            try:
                df["list_date"] = list_date
            except Exception:
                df = df.copy()
                df["list_date"] = list_date
        else:
            df["list_date"] = list_date
        base = pd.to_datetime(list_date, errors="coerce")
        ref = pd.to_datetime(str(as_of_date)[:10].replace("-", ""), format="%Y%m%d", errors="coerce") \
            if as_of_date else pd.Timestamp.now(tz=timezone(timedelta(hours=8))).tz_localize(None)
        days = None
        if pd.notna(base):
            days = int(max(0, (ref - base).days))
            if pd.isna(ref):
                days = None
        if days is None:
            try:
                days = int(len(df))
            except Exception:
                days = 999
        df["list_days"] = int(days)
    else:
        if "list_date" not in df.columns:
            df["list_date"] = ""
        if "list_days" not in df.columns:
            df["list_days"] = int(len(df))
    return df


def get_stock_names():
    """从本地维表优先拉取 ts_code->name 映射；失败再回退 Tushare。"""
    try:
        df = _read_security_dim_df()
        if df is not None and not df.empty and "ts_code" in df.columns and "name" in df.columns:
            out = dict(zip(df["ts_code"].astype(str), df["name"].astype(str)))
            if out:
                return out
        pro = init_tushare_pro()
        if not pro:
            logging.debug("get_stock_names: Tushare Pro 初始化失败，返回空映射")
            return {}
        df = _fetch_merged_stock_basic_tushare(pro)
        if df is None or df.empty:
            logging.debug("get_stock_names: stock_basic 拉取结果为空，返回空映射")
            return {}
        return dict(zip(df["ts_code"], df["name"]))
    except Exception as e:
        logging.debug("get_stock_names 异常: %s", e, exc_info=True)
        return {}
