# -*- coding: utf-8 -*-
"""
小杰AI选股系统 Pro V30 — 基准指数数据底座（index_daily）
================================================================================
【解决什么问题】
V29 把「信号 T+N 收益回填」打通了，signal_pnl 表里也预留了
benchmark_pct / excess_pct / beat_benchmark 三列，但生产库**从来没有
index_daily 表**，daily_data 里也没有任何指数行，于是：

    _load_benchmark_series()  ->  SELECT ... FROM index_daily  ->  抛异常
                            ->  return None
                            ->  benchmark_pct / excess_pct 永远写 NULL
                            ->  strategy_effectiveness.avg_excess 永远 NULL
                            ->  UI 面板「平均超额%」整列是「—」

也就是说：系统从上线至今，从来没能回答过一句最基本的话 ——
「这只票 T+2 涨 3%，是大盘也在涨 3%，还是它真的跑赢了？」

本模块补上这最后一公里。

【设计原则（全部沿用 V29 已确立的口径）】
  1. 指数缺失 → 指标一律 NULL，**绝不写 0.0**。
     写 0.0 会让「超额 = 绝对收益」冒充超额，这正是 V29 修过的 Bug。
  2. 纯新增表，不改任何既有表结构，零破坏性。
  3. 幂等：建表 / 写入都按 (ts_code, trade_date) 覆盖，重复执行行数不变。
  4. 拉取走 data.tushare_rate_limiter.rate_limited_call，不绕过限流。
  5. 任何异常只 logger.warning，绝不抛出（调用点在 daemon 主链路上）。
================================================================================
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

logger = logging.getLogger(__name__)

BJ_TZ = timezone(timedelta(hours=8))

# V30：参与混合基准的 4 个指数
#   - 上证指数 / 深证成指 / 创业板指：用户明确要求纳入的三个
#   - 沪深300：**必须保留**。现有 signal_pnl.benchmark_pct / excess_pct
#     以及 strategy_effectiveness.avg_excess_t5 都是沪深300 口径，
#     去掉它会破坏历史数字的可比性。
INDEX_CODES: Tuple[str, ...] = ("000001.SH", "399001.SZ", "399006.SZ", "000300.SH")

INDEX_NAMES: Dict[str, str] = {
    "000001.SH": "上证指数",
    "399001.SZ": "深证成指",
    "399006.SZ": "创业板指",
    "000300.SH": "沪深300",
}

# 混合基准权重：三大指数等权（无参数、可解释）
BLEND_CODES: Tuple[str, ...] = ("000001.SH", "399001.SZ", "399006.SZ")

# 默认回看窗口（对齐 data/db_core/constants.py 的 MAX_DAYS 量级）
DEFAULT_LOOKBACK_DAYS = 130

DDL_INDEX_DAILY = """
CREATE TABLE IF NOT EXISTS index_daily (
    ts_code      VARCHAR NOT NULL,
    trade_date   DATE    NOT NULL,
    open         DOUBLE,
    high         DOUBLE,
    low          DOUBLE,
    close        DOUBLE,
    pre_close    DOUBLE,
    pct_chg      DOUBLE,
    vol          DOUBLE,
    amount       DOUBLE,
    PRIMARY KEY (ts_code, trade_date)
);
"""


def _isnan(v) -> bool:
    """None / NaN 判定（pandas 标量与 None 通用）。"""
    if v is None:
        return True
    try:
        return bool(v != v)
    except Exception:
        return False


def ensure_index_table(db_conn) -> bool:
    """
    幂等建表。任意异常只记日志（返回 False），绝不抛出。
    """
    if db_conn is None:
        return False
    try:
        db_conn.execute(DDL_INDEX_DAILY)
        return True
    except Exception as e:
        logger.warning("[index-store] 建表 index_daily 失败: %s", e)
        return False


def _fetch_one(pro, ts_code: str, start_date: str, end_date: str) -> Optional[pd.DataFrame]:
    """拉单个指数日线（走限流器）。失败返回 None，不抛出。"""
    try:
        from data.tushare_rate_limiter import rate_limited_call

        df = rate_limited_call(
            lambda: pro.index_daily(ts_code=ts_code, start_date=start_date, end_date=end_date),
            endpoint=f"index_daily_{ts_code}",
        )
    except Exception as e:
        logger.warning("[index-store] 拉取 %s 失败: %s", ts_code, e)
        return None
    if df is None or len(df) == 0:
        return None
    try:
        df = df.copy()
        df["trade_date"] = df["trade_date"].astype(str).str.replace("-", "", regex=False).str[:8]
        keep = [
            "trade_date", "open", "high", "low", "close",
            "pre_close", "pct_chg", "vol", "amount",
        ]
        for c in keep:
            if c not in df.columns:
                df[c] = None
        df = df[keep]
        df.insert(0, "ts_code", ts_code)
        for c in keep[1:]:
            df[c] = pd.to_numeric(df[c], errors="coerce")
        # 脏数据过滤：日期非法 / 收盘价非正数一律丢弃
        df = df[df["trade_date"].str.len() == 8]
        df = df[df["close"].notna() & (df["close"] > 0)]
        df = df.drop_duplicates(subset=["ts_code", "trade_date"], keep="last")
        return df.sort_values("trade_date").reset_index(drop=True)
    except Exception as e:
        logger.warning("[index-store] 整理 %s 数据失败: %s", ts_code, e)
        return None


def sync_index_daily(
    db_conn,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
    index_codes: Optional[Tuple[str, ...]] = None,
) -> Dict[str, Any]:
    """
    拉取指数日线并按 (ts_code, trade_date) 覆盖写入 index_daily。

    参数：
        db_conn          DuckDB 连接（需 daemon 持有写锁时调用）
        lookback_days    回看自然日数（默认 130，足够覆盖 MAX_DAYS 窗口）
        index_codes      覆盖指数清单，默认 INDEX_CODES

    返回：{ok, fetched, written, per_index: {ts_code: n}, skipped: [...]}
    幂等：同一批数据重复执行，行数不变。
    """
    result: Dict[str, Any] = {
        "ok": False, "fetched": 0, "written": 0,
        "per_index": {}, "skipped": [],
    }
    if db_conn is None:
        result["skipped"].append("db_conn=None")
        return result
    if not ensure_index_table(db_conn):
        result["skipped"].append("建表失败")
        return result

    codes = tuple(index_codes or INDEX_CODES)
    end_dt = datetime.now(BJ_TZ)
    start_dt = end_dt - timedelta(days=int(lookback_days))
    start_s = start_dt.strftime("%Y%m%d")
    end_s = end_dt.strftime("%Y%m%d")

    try:
        from data.fetcher import _client as _fclient

        pro = _fclient._ensure_pro_initialized()
    except Exception as e:
        result["skipped"].append("Tushare 初始化失败: %s" % e)
        return result
    if pro is None:
        result["skipped"].append("Tushare 未初始化")
        return result

    frames: List[pd.DataFrame] = []
    for code in codes:
        df = _fetch_one(pro, code, start_s, end_s)
        if df is None or df.empty:
            result["skipped"].append(code)
            continue
        result["fetched"] += len(df)
        result["per_index"][code] = len(df)
        frames.append(df)

    if not frames:
        result["skipped"].append("全部指数拉取失败")
        return result

    out = pd.concat(frames, ignore_index=True)
    cols = ["ts_code", "trade_date", "open", "high", "low",
            "close", "pre_close", "pct_chg", "vol", "amount"]
    out = out[cols]
    try:
        # 幂等覆盖：先删同区间旧行，再插入（按主键 ts_code+trade_date）
        lo = str(out["trade_date"].min())
        hi = str(out["trade_date"].max())
        codes_list = ",".join("'%s'" % c for c in codes)
        db_conn.execute(
            "DELETE FROM index_daily WHERE ts_code IN (%s) "
            "AND trade_date BETWEEN STRPTIME(?, '%%Y%%m%%d')::DATE "
            "AND STRPTIME(?, '%%Y%%m%%d')::DATE" % codes_list,
            [lo, hi],
        )
        # 逐行 INSERT（executemany 无法用 STRPTIME 转换 YYYYMMDD → DATE）
        sql = (
            "INSERT INTO index_daily (ts_code, trade_date, open, high, low, close, "
            "pre_close, pct_chg, vol, amount) "
            "VALUES (?, STRPTIME(?, '%Y%m%d')::DATE, ?, ?, ?, ?, ?, ?, ?, ?)"
        )
        params = []
        for row in out[cols].itertuples(index=False, name=None):
            params.append((
                row[0], row[1],
                None if _isnan(row[2]) else float(row[2]),
                None if _isnan(row[3]) else float(row[3]),
                None if _isnan(row[4]) else float(row[4]),
                None if _isnan(row[5]) else float(row[5]),
                None if _isnan(row[6]) else float(row[6]),
                None if _isnan(row[7]) else float(row[7]),
                None if _isnan(row[8]) else float(row[8]),
                None if _isnan(row[9]) else float(row[9]),
            ))
        db_conn.executemany(sql, params)
        result["written"] = len(out)
        result["ok"] = True
        logger.info(
            "[index-store] 指数同步完成: %d 行 / %d 指数 %s",
            result["written"], len(result["per_index"]), result["per_index"],
        )
    except Exception as e:
        logger.warning("[index-store] 写入 index_daily 失败: %s", e)
        result["skipped"].append("写入失败: %s" % e)

    return result


def sync_index_quietly(db_conn=None, lookback_days: int = DEFAULT_LOOKBACK_DAYS) -> Dict[str, Any]:
    """
    daemon 侧安全包装：绝不抛出，失败只记日志。
    独立 try/except 包住，防止指数同步把 19:45 日线主任务带崩。

    【V30 运行期修复 2】原实现写的是
        db_conn = get_write_conn()          # ← 这是 @contextmanager 对象
        return sync_index_daily(db_conn)     # ← 于是报
    真实异常：'_GeneratorContextManager' object has no attribute 'execute'，
    ensure_index_table 直接失败，指数同步永远建不了表。

    现改为：
      1) 优先 get_conn()：返回**进程内全局写连接单例**。daemon 晚间链本就在
         这个单例里（单写者铁律），复用它既不额外抢锁，也不会新开连接。
      2) 单例拿不到（例如被 _save_in_progress 挡住）时，才退到
         get_write_conn() 的 with 用法短连接；依然失败就老实记日志跳过。
    """
    if db_conn is not None:
        try:
            return sync_index_daily(db_conn, lookback_days=lookback_days)
        except Exception as e:
            logger.warning("[index-store] 静默同步异常（已忽略）: %s", e)
            return {"ok": False, "fetched": 0, "written": 0,
                    "per_index": {}, "skipped": [str(e)]}

    try:
        from data.db_core import get_conn

        conn = get_conn()
        if conn is not None:
            return sync_index_daily(conn, lookback_days=lookback_days)
    except Exception as e:
        logger.warning("[index-store] 取全局写连接失败，改用短连接: %s", e)

    try:
        from data.db_core import get_write_conn

        with get_write_conn() as conn:  # ← contextmanager 必须 with
            return sync_index_daily(conn, lookback_days=lookback_days)
    except Exception as e:
        logger.warning("[index-store] 静默同步异常（已忽略）: %s", e)
        return {"ok": False, "fetched": 0, "written": 0, "per_index": {}, "skipped": [str(e)]}


def _norm_td(value) -> Optional[str]:
    """
    把任意日期形态归一成 8 位 'YYYYMMDD' 字符串。

    【V30 运行期修复】backfill_pnl() 里 log_date / eval_date 是
    _normalize_date() 归一后的 **pd.Timestamp**，直接 str() 会得到
    '2026-01-05 00:00:00'，与 index_daily 的 'YYYYMMDD' 字符串
    比较永远不相等 → _last_index_at_or_before 全 miss → 全部 NULL。
    这里统一兜底，绝不依赖调用方传什么格式。
    """
    if value is None:
        return None
    try:
        if isinstance(value, pd.Timestamp):
            return value.strftime("%Y%m%d")
        s = str(value).strip()
        if not s:
            return None
        if s.isdigit() and len(s) == 8:
            return s
        ts = pd.to_datetime(s, errors="coerce")
        if ts is None or pd.isna(ts):
            return None
        return pd.Timestamp(ts).strftime("%Y%m%d")
    except Exception:
        return None


def load_index_panel(
    db_conn,
    index_codes: Optional[Tuple[str, ...]] = None,
    start_date: Optional[str] = None,
) -> Dict[str, pd.DataFrame]:
    """
    读取指数面板，供回填链路计算超额收益。

    返回：{ts_code: DataFrame[trade_date(str 'YYYYMMDD'), close]}
          表不存在 / 无数据时返回空 dict（调用方按「无基准」处理）

    与旧 _load_benchmark_series() 的差别：
      - 旧：单指数沪深300，且拼不出列名（Tushare 返回 trade_date 列名不一致）
      - 新：4 指数 dict，日期统一成 'YYYYMMDD' 字符串列名对齐
    """
    if db_conn is None:
        return {}
    codes = tuple(index_codes or INDEX_CODES)
    sql = (
        "SELECT ts_code, CAST(trade_date AS VARCHAR) AS td, close "
        "FROM index_daily WHERE ts_code IN (%s)"
        % ",".join("'%s'" % c for c in codes)
    )
    if start_date:
        # 【V30 运行期修复 5】trade_date 是 DATE 列，CAST 成 VARCHAR 得到的是
        # **ISO 带横线** 形式（'2026-06-05'）。旧代码拿 8 位串（'20260605'）去比，
        # 字符串比较 '2026-06-05' >= '20260605' 恒为 False，
        # 于是带 start_date 的查询永远返回 0 行 → 回填链路指数面板恒空
        # → 混合基准列全 NULL。现改为按 DATE 直接比较。
        _sd = _norm_td(start_date) or str(start_date).replace("-", "")
        sql += " AND trade_date >= STRPTIME('%s', '%%Y%%m%%d')::DATE" % _sd
    sql += " ORDER BY ts_code, td"
    try:
        df = db_conn.execute(sql).df()
    except Exception:
        # 表不存在（V30 首次运行前的正常状态）——静默降级
        return {}
    if df is None or df.empty:
        return {}

    out: Dict[str, pd.DataFrame] = {}
    try:
        for code in codes:
            sub = df[df["ts_code"] == code][["td", "close"]].copy()
            if sub.empty:
                continue
            sub["td"] = sub["td"].astype(str).str.replace("-", "", regex=False).str[:8]
            sub["close"] = pd.to_numeric(sub["close"], errors="coerce")
            sub = sub.dropna(subset=["close"])
            sub = sub[sub["close"] > 0]
            sub = sub.drop_duplicates(subset=["td"], keep="last")
            if not sub.empty:
                out[code] = sub.sort_values("td").reset_index(drop=True)
    except Exception as e:
        logger.warning("[index-store] load_index_panel 整理失败: %s", e)
        return {}
    return out


def blend_return_pct(panel: Dict[str, pd.DataFrame], log_date: str, eval_date: str) -> Optional[float]:
    """
    计算三大指数等权混合基准在 [log_date, eval_date] 区间的收益率（%）。

    · 三个指数里有几个算出结果就平均几个；一个都算不出 → 返回 None（NULL 语义）
    · 绝不用 0.0 冒充「没涨没跌」
    """
    vals: List[float] = []
    for code in BLEND_CODES:
        v = single_index_return_pct(panel, code, log_date, eval_date)
        if v is not None:
            vals.append(v)
    if not vals:
        return None
    return sum(vals) / len(vals)


def single_index_return_pct(
    panel: Dict[str, pd.DataFrame], code: str, log_date: str, eval_date: str
) -> Optional[float]:
    """
    单指数区间收益率（%）。

    缺天处理（V30 修正）：Tushare 的 index_daily 偶发缺某一天。若目标日
    在序列里不存在，则**取该日之前最近的一个可用交易日**（前向填充），因为：
      - 指数理论上不停市，缺口多为接口抖动，用最近值比判 NULL 更贴近真实行情
      - 个股侧 T+N 也是按「实际存在的交易日」定位，两侧口径保持一致
    若目标日早于序列首日（无法前向）→ 返回 None（NULL 语义，绝不用 0.0）。
    """
    p = panel.get(code)
    if p is None or p.empty:
        return None
    d0 = _norm_td(log_date)
    d1 = _norm_td(eval_date)
    if d0 is None or d1 is None:
        return None
    tds = p["td"].tolist()
    closes = p["close"].tolist()
    i0 = _last_index_at_or_before(tds, d0)
    i1 = _last_index_at_or_before(tds, d1)
    if i0 is None or i1 is None:
        return None
    c0 = float(closes[i0])
    c1 = float(closes[i1])
    if c0 <= 0:
        return None
    return (c1 - c0) / c0 * 100.0


def _last_index_at_or_before(sorted_tds: List[str], target: str) -> Optional[int]:
    """在已排序日期列表里找 <= target 的最后一个下标；找不到返回 None。"""
    lo, hi, ans = 0, len(sorted_tds) - 1, None
    while lo <= hi:
        mid = (lo + hi) // 2
        if sorted_tds[mid] <= target:
            ans = mid
            lo = mid + 1
        else:
            hi = mid - 1
    return ans


def latest_index_quotes(db_conn, limit_n: int = 1) -> List[Dict[str, Any]]:
    """
    取各指数最近 N 个交易日的行情，用于面板「市场水位条」。

    返回：[{ts_code, name, trade_date, close, pct_chg, chg_5d, chg_20d}, ...]
    """
    out: List[Dict[str, Any]] = []
    if db_conn is None:
        return out
    try:
        rows = db_conn.execute(
            "SELECT ts_code, CAST(trade_date AS VARCHAR) AS td, close, pct_chg "
            "FROM index_daily WHERE close IS NOT NULL "
            "ORDER BY ts_code, td DESC"
        ).df()
    except Exception:
        return out
    if rows is None or rows.empty:
        return out

    try:
        for code in INDEX_CODES:
            sub = rows[rows["ts_code"] == code].copy()
            if sub.empty:
                continue
            # 【V30 运行期修复 6】CAST(DATE AS VARCHAR) 是 '2026-10-13'（带横线），
            # 旧代码 str[:8] 会截成 '2026-10-'，面板上指数日期会显示成乱码。
            # 先去横线再取 8 位。
            sub["td"] = sub["td"].astype(str).str.replace("-", "", regex=False).str[:8]
            sub = sub.sort_values("td", ascending=False).reset_index(drop=True)
            last = sub.iloc[0]
            item: Dict[str, Any] = {
                "ts_code": code,
                "name": INDEX_NAMES.get(code, code),
                "trade_date": str(last["td"]),
                "close": None if pd.isna(last["close"]) else float(last["close"]),
                "pct_chg": None if pd.isna(last.get("pct_chg")) else float(last["pct_chg"]),
            }
            for span, key in ((5, "chg_5d"), (20, "chg_20d")):
                try:
                    if len(sub) > span:
                        base = float(sub["close"].iloc[span])
                        cur = float(sub["close"].iloc[0])
                        item[key] = (cur - base) / base * 100.0 if base > 0 else None
                    else:
                        item[key] = None
                except Exception:
                    item[key] = None
            out.append(item)
    except Exception as e:
        logger.warning("[index-store] latest_index_quotes 失败: %s", e)
        return []
    return out
