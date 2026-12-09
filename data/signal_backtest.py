# -*- coding: utf-8 -*-
"""
小杰AI选股系统 Pro V27 — T+N 收益回看 & 战法有效性评估
================================================================================
【V29 重写】配套 data/signal_logger.py：
- backfill_pnl：回看历史 signal_log，T+1/T+2/T+5/T+10 全部四档收益写入 signal_pnl
- compute_strategy_effectiveness：按「原子战法 ID」聚合最近 N 天胜率，输出 strategy_effectiveness
- run_daily_backfill：定时任务一站式入口（daemon 18:30 调度）

【V29 修复要点】
1) 原实现的 n_t2_win / n_t10_win 被硬编码为 0，且只算 T+1 / T+5 两档；
   现按 N_DAYS_LIST 全量统计，且每个 N 档独立写入独立行（stat_n_days 维度）。
2) 原实现按 strategies 的 JSON 整体聚合，把「观察 / 分时偏弱」这类描述性文案
   也当成战法；现改用 signal_strategy_ledger 里的原子战法 ID。
3) 原实现无基准时 benchmark_pct 写 0.0，excess_pct 变成「绝对收益」冒充超额；
   现无基准时 benchmark/excess 一律 NULL，绝不伪造指数数据。
4) 原实现用 BDay(n) 推 T+N，遇到节假日会偏移到不存在的交易日；
   现按 signal_log 实际交易日的第 N+1 条真实日线定位。
5) 原实现 max_profit/max_drawdown 只用 close，未用 high/low；现改用真实 high/low。
6) 数据质量标记（data_quality_flags）可过滤，避免新股/停牌/复权错位样本污染统计。

数据源：
- daily_data 表：单股日线 (ts_code, trade_date, close)
- index_daily 表：基准 (ts_code='000300.SH' 沪深 300)
================================================================================
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone, timedelta
from typing import List, Optional

import pandas as pd

from data.signal_logger import _ensure_tables

logger = logging.getLogger(__name__)

BJ_TZ = timezone(timedelta(hours=8))
N_DAYS_LIST = [1, 2, 5, 10]


# V29：战法有效性表结构升级（新增 stat_n_days 维度，使 4 个 N 档各自独立成行）
DDL_STRATEGY_EFFECTIVENESS_V29 = """
CREATE TABLE IF NOT EXISTS strategy_effectiveness (
    id                  BIGINT,
    stat_date           DATE,
    stat_n_days         INT,
    pool                VARCHAR,
    strategy            VARCHAR,
    strategy_label      VARCHAR,
    n_signals           INT,
    n_t1_win            INT,
    n_t2_win            INT,
    n_t5_win            INT,
    n_t10_win           INT,
    t1_win_rate         DOUBLE,
    t2_win_rate         DOUBLE,
    t5_win_rate         DOUBLE,
    t10_win_rate        DOUBLE,
    avg_t5_return       DOUBLE,
    avg_t10_return      DOUBLE,
    avg_excess_t5       DOUBLE,
    n_evaluated         INT,
    n_win               INT,
    win_rate            DOUBLE,
    avg_return          DOUBLE,
    avg_excess          DOUBLE,
    avg_max_drawdown    DOUBLE,
    avg_max_profit      DOUBLE,
    min_n_signals       INT,
    available_n_days    VARCHAR,
    primary_n_days      INT,
    -- 【V30 新增】混合基准超额（纯加列，旧列口径不变）
    avg_excess_sh       DOUBLE,
    avg_excess_sz       DOUBLE,
    avg_excess_cyb      DOUBLE,
    avg_excess_blend    DOUBLE,
    beat_blend_rate     DOUBLE,
    -- 【Tier2.5 新增】净口径聚合（扣费后）；旧列口径不变
    avg_net_return      DOUBLE,
    avg_net_excess      DOUBLE,
    avg_net_excess_blend DOUBLE,
    net_win_rate        DOUBLE
);
CREATE SEQUENCE IF NOT EXISTS seq_strategy_effectiveness START 1;
"""


def _ensure_backtest_tables(db_conn) -> None:
    """确保回测相关表存在并已升级到 V29 结构（幂等）。"""
    try:
        from data.signal_logger import (
            DDL_SIGNAL_PNL,
            _ensure_tier2_net_columns,
            _ensure_v30_index_columns,
            ensure_schema,
        )

        ensure_schema(db_conn)
        # 【V30 关键】回填链路也必须补齐 V30 混合基准新列。
        # 之前只在 signal_logger._ensure_tables 里补，而本函数走的是
        # ensure_schema（不是 _ensure_tables），18:30 回填若先于任何推送发生，
        # 新列就不存在 → INSERT 报 Binder Error，整轮回填失败。
        _ensure_v30_index_columns(db_conn)
        # 【Tier2.5】净口径（扣费后）新列同样要在回填链路补齐，
        # 否则 daemon 先跑 18:30 回填时 INSERT 会因缺列 Binder Error 整轮失败。
        _ensure_tier2_net_columns(db_conn)
        db_conn.execute(DDL_SIGNAL_PNL)
    except Exception as e:
        logger.warning("[signal_backtest] 表准备失败: %s", e)
    try:
        db_conn.execute(DDL_STRATEGY_EFFECTIVENESS_V29)
    except Exception as e:
        logger.warning("[signal_backtest] strategy_effectiveness 升级失败: %s", e)
    # 旧表增列（CREATE TABLE IF NOT EXISTS 不会补列）
    for col, coltype in (
        ("stat_n_days", "INT"),
        ("strategy_label", "VARCHAR"),
        ("n_evaluated", "INT"),
        ("n_win", "INT"),
        ("win_rate", "DOUBLE"),
        ("avg_return", "DOUBLE"),
        ("avg_excess", "DOUBLE"),
        ("avg_max_drawdown", "DOUBLE"),
        ("avg_max_profit", "DOUBLE"),
        ("min_n_signals", "INT"),
        ("available_n_days", "VARCHAR"),
        ("primary_n_days", "INT"),
    ):
        try:
            db_conn.execute(f'ALTER TABLE strategy_effectiveness ADD COLUMN "{col}" {coltype}')
        except Exception:
            pass
    # 【Tier2.5】净口径聚合列补齐（放在建表之后，确保首次建表也能拿到列）
    try:
        from data.signal_logger import _ensure_tier2_net_columns

        _ensure_tier2_net_columns(db_conn)
    except Exception as e:
        logger.debug("[signal_backtest] Tier2.5 净口径列补齐失败: %s", e)


# ============================================================================
# 【Tier2.5】净口径（扣费后）工具
# ----------------------------------------------------------------------------
# 口径说明：
# - 买入价 = signal_log.push_price（信号推送时的实时价，不使用收盘价）
# - 卖出价 = T+N 评估日收盘价（与既有回看口径一致，不改旧列）
# - 份额 = 10 万元本金按买入价整手取整（100 股/手）
# - 费用 = core.execution_model 的真实 A 股费率（佣金万3最低5元 + 印花税万5卖出
#   + 过户费十万分之1双向），滑点按 0 计（净口径只衡量费用侵蚀）
# - 基准缺失时净超额一律 NULL，绝不写 0
# ============================================================================
_NET_EVAL_NOTIONAL = 100000.0


def _net_metrics(push_price: float, sell_px: float) -> Optional[dict]:
    """返回 {"net_return_pct", "net_win"}；无法计算时返回 None。"""
    try:
        from core.execution_model import net_return_pct, round_lot

        if not push_price or push_price <= 0 or not sell_px or sell_px <= 0:
            return None
        shares = round_lot(_NET_EVAL_NOTIONAL / float(push_price))
        if shares <= 0:
            return None
        res = net_return_pct(float(push_price), float(sell_px), int(shares), slippage_bps=0.0)
        net_pct = float(res.get("net_pct"))
        return {"net_return_pct": net_pct, "net_win": bool(net_pct > 0)}
    except Exception as e:
        logger.debug("[tier2.5] 净收益计算失败: %s", e)
        return None


def _col(df, name):
    """安全取列：列不存在时返回等长 None Series（避免下游 KeyError）。"""
    if name in df.columns:
        return df[name]
    import pandas as _pd

    return _pd.Series([None] * len(df), index=df.index)


def _pnl_net_columns(db_conn) -> set:
    """读取 signal_pnl 实际存在的 Tier2.5 列（缺列时降级，不让整条 SQL 失败）。"""
    names = set()
    try:
        names = {
            str(c[1]).lower()
            for c in db_conn.execute("PRAGMA table_info('signal_pnl')").fetchall()
        }
    except Exception:
        names = set()
    return names


def _normalize_date(value):
    """把 YYYY-MM-DD / YYYYMMDD / date / Timestamp 统一为 normalized Timestamp。"""
    if value is None:
        return None
    try:
        s = str(value).strip()
        if not s:
            return None
        if len(s) == 8 and s.isdigit():
            ts = pd.to_datetime(s, format="%Y%m%d", errors="coerce")
        else:
            ts = pd.to_datetime(s, errors="coerce")
        if ts is None or pd.isna(ts):
            return None
        return pd.Timestamp(ts).normalize()
    except Exception:
        return None


def _with_exchange_suffix(code: str, ref_date=None) -> str:
    """
    给 6 位裸代码补交易所后缀，使其能与 daily_data.ts_code 对齐。

    规则与 data/fetcher/_client._normalize_ts_code_val 保持一致。

    【V30.10 修正 2026-10-21】9 开头不再是 .SH，改判 .BJ。
    依据：生产库 daily_data / bars_daily / vw_daily_data_compat 实测后缀分布
        6xxxxx -> .SH (1100 只)
        0/1/2/3 -> .SZ (1022 只)
        9xxxxx -> .BJ (12 只，北交所 920xxx 新代码段)
    旧口径把 9 开头判成 .SH，导致北交所 12 只票在 T+N 回看 /
    战法有效性统计中全部 join miss（查不到行情 → 不出样本）。
    """
    s = str(code or "").strip().upper()
    if not s:
        return s
    if "." in s:
        return s
    if not (len(s) == 6 and s.isdigit()):
        return s
    if s.startswith("6"):
        return f"{s}.SH"
    if s.startswith(("4", "8", "9")):
        return f"{s}.BJ"
    return f"{s}.SZ"


def _normalize_ts_code(value) -> str:
    """signal_log 里的 ts_code 归一化：补后缀 + 大写 + 去空白。"""
    return _with_exchange_suffix(str(value or "").strip().upper())


def _parse_quality_flags(raw):
    """解析 data_quality_flags：JSON 数组或逗号分隔字符串 → 列表。"""
    if raw is None:
        return []
    try:
        if isinstance(raw, (list, tuple, set)):
            return [str(x) for x in raw]
        s = str(raw).strip()
        if not s:
            return []
        if s.startswith("["):
            parsed = json.loads(s)
            if isinstance(parsed, list):
                return [str(x) for x in parsed]
            return [str(parsed)]
        return [p.strip() for p in s.split(",") if p.strip()]
    except Exception:
        return []


# 会让「T+N 收益」失去统计意义的质量标记（新股上市初期、停牌、复权异常等）
EXCLUDE_QUALITY_FLAGS = (
    "NEW_STOCK_SUBSET",
    "SUSPENDED",
    "ADJ_FACTOR_MISSING",
    "ADJ_JUMP",
    "PRICE_JUMP",
)


def _load_benchmark_series(db_conn, start_ts):
    """
    读取**沪深300**单指数序列（benchmark_pct / excess_pct 旧口径，保留可比性）。

    【V30 修复】V30 建表后 index_daily 同一天有 4 个指数行，而本函数的 SQL
    没有限定 ts_code，fetchdf 只会返回**任意第一行**——很可能取到上证指数，
    悄悄把「沪深300 超额」换成了别的口径。因此必须显式 WHERE ts_code='000300.SH'。
    绝不让历史列口径漂移。
    """
    try:
        df = db_conn.execute(
            "SELECT trade_date, close FROM index_daily "
            "WHERE ts_code = '000300.SH' AND trade_date >= ? ORDER BY trade_date",
            [start_ts.strftime("%Y-%m-%d")],
        ).df()
    except Exception:
        return None
    if df is None or df.empty:
        return None
    df["trade_date"] = df["trade_date"].map(_normalize_date)
    df["close"] = pd.to_numeric(df["close"], errors="coerce")
    df = df.dropna(subset=["trade_date", "close"])
    df = df[df["close"] > 0]
    if df.empty:
        return None
    return df.reset_index(drop=True)


# 【V30 新增】混合基准面板：4 指数（上证/深证/创业板/沪深300）
# ---------------------------------------------------------------------------
# 背景：生产库从来没有 index_daily 表，_load_benchmark_series() 恒返回 None，
# 于是 signal_pnl.benchmark_pct / excess_pct 永远 NULL，
# strategy_effectiveness.avg_excess 也永远 NULL（面板「平均超额%」整列为「—」）。
# V30 引入 data/index_daily_store 建表并同步 4 个指数，回填链路改用本函数。
#
# 三条硬约束（沿用 V29 口径，绝不违反）：
#   1. 指数缺失 → 指标一律 NULL，**绝不写 0.0**（0.0 会让超额=绝对收益冒充超额）
#   2. 不改 signal_pnl 既有列口径，benchmark_pct / excess_pct 仍为沪深300
#   3. 任一异常只降级为「无基准」，绝不抛出（调用点在 18:30 主链路）
def _load_index_panel(db_conn, start_ts):
    """加载 4 指数日线面板；表不存在 / 无数据 → 空 dict（调用方按无基准处理）。"""
    try:
        from data.index_daily_store import load_index_panel

        start_str = start_ts.strftime("%Y%m%d") if hasattr(start_ts, "strftime") else str(start_ts)
        # 【V30 运行期修复 5b】必须回看一段**缓冲**再传给指数面板：
        # 指数区间收益的起点要用 log_date 当天（或之前最近交易日）的收盘价，
        # 而 log_date 的最早值可能正好落在 start_ts 上；不给缓冲，
        # 那些信号在指数侧找不到起点，就会被静默判成「无基准」。
        # 30 个自然日缓冲足够覆盖节假日连休。
        buf = (pd.Timestamp(start_ts) - pd.Timedelta(days=30)).strftime("%Y%m%d")
        return load_index_panel(db_conn, start_date=buf)
    except Exception as e:
        logger.warning("[backfill_pnl] 加载指数面板失败（按无基准处理）: %s", e)
        return {}


def _board_index_for_code(ts_code: str) -> Optional[str]:
    """
    按 ts_code 后缀 + 板块前缀，判定该票归属哪个指数（用于归因列）。

    · 沪市主板 600/601/603/605 -> 上证指数
    · 科创板   688/689         -> 创业板指（系统无科创50，暂借用；仅作归因参考）
    · 深市主板 000/001/002/003 -> 深证成指
    · 创业板   300/301         -> 创业板指
    · 北交所 4xx/8xx/92x       -> None（用户明确不涉及北交所，不产出归因）

    判定必须看交易所后缀（.SH/.SZ/.BJ），不能只看 6 位裸代码
    （'000001' 既是上证指数本身、也是深市平安银行）。
    """
    s = str(ts_code or "").strip().upper()
    if "." in s:
        code, mkt = s.split(".", 1)
        mkt = mkt.strip()
    else:
        code, mkt = s, ""
    if len(code) != 6 or not code.isdigit():
        return None
    if mkt == "BJ":
        return None
    if mkt == "SH":
        if code.startswith(("600", "601", "603", "605")):
            return "000001.SH"
        if code.startswith(("688", "689")):
            return "399006.SZ"
        return None
    if mkt == "SZ":
        if code.startswith(("300", "301")):
            return "399006.SZ"
        return "399001.SZ"
    # 无后缀（历史脏数据）：按 6 位前缀兜底
    if code.startswith("6"):
        return "000001.SH"
    if code.startswith(("300", "301")):
        return "399006.SZ"
    if code.startswith(("4", "8", "92")):
        return None
    return "399001.SZ"


def _calc_index_returns(panel, log_date_str, eval_date_str):
    """
    计算本次信号在 [log_date, eval_date] 区间的 4 指数 + 混合基准收益。

    返回 dict：
        bench_sh / bench_sz / bench_cyb / bench_hs300 / bench_blend  (float|None)
        board_attributed                                      (str|None)
        board_excess                                           (float|None)
    任何一项缺数据 → None（NULL 语义），绝不返回 0.0。
    """
    from data.index_daily_store import (
        INDEX_NAMES,
        blend_return_pct,
        single_index_return_pct,
    )

    out = {
        "bench_sh": None,
        "bench_sz": None,
        "bench_cyb": None,
        "bench_hs300": None,
        "bench_blend": None,
        "board_attributed": None,
        "board_excess": None,
    }
    if not panel:
        return out
    out["bench_sh"] = single_index_return_pct(panel, "000001.SH", log_date_str, eval_date_str)
    out["bench_sz"] = single_index_return_pct(panel, "399001.SZ", log_date_str, eval_date_str)
    out["bench_cyb"] = single_index_return_pct(panel, "399006.SZ", log_date_str, eval_date_str)
    out["bench_hs300"] = single_index_return_pct(panel, "000300.SH", log_date_str, eval_date_str)
    out["bench_blend"] = blend_return_pct(panel, log_date_str, eval_date_str)
    return out


def _attach_board_attribution(result: dict, ts_code: str, return_pct: float) -> None:
    """就地写入归因列（board_attributed / board_excess）。北交所 → 保持 None。"""
    try:
        from data.index_daily_store import INDEX_NAMES

        code = _board_index_for_code(ts_code)
        if not code:
            return
        result["board_attributed"] = INDEX_NAMES.get(code, code)
        pct = result.get({"000001.SH": "bench_sh",
                          "399001.SZ": "bench_sz",
                          "399006.SZ": "bench_cyb"}.get(code, ""))
        if pct is not None:
            result["board_excess"] = return_pct - float(pct)
    except Exception:
        return


def _beat_rate(sub_df, col: str = "beat_blend") -> Optional[float]:
    """跑赢混合基准的信号占比（%）。无有效样本或全 NULL → None，绝不返回 0.0。"""
    try:
        if sub_df is None or len(sub_df) == 0 or col not in getattr(sub_df, "columns", []):
            return None
        v = sub_df[col]
        v = v.dropna()
        if v.empty:
            return None
        return float(v.astype(bool).sum()) / float(len(v)) * 100.0
    except Exception:
        return None
def backfill_pnl(db_conn, as_of_date: Optional[str] = None, lookback_days: int = 90) -> int:
    """
    对 signal_log 中已可评估的 T+N 记录，写入/更新 signal_pnl。

    参数：
        as_of_date: 评估截止日 (YYYYMMDD)；None=今天
        lookback_days: 回看 N 天的 log

    返回：成功回写条数
    """
    if db_conn is None:
        return 0

    _ensure_backtest_tables(db_conn)
    as_of = _normalize_date(as_of_date) or pd.Timestamp.now().normalize()
    start_ts = as_of - pd.Timedelta(days=int(lookback_days) + 40)
    start_date_str = start_ts.strftime("%Y-%m-%d")

    try:
        log_df = db_conn.execute(
            "SELECT * FROM signal_log WHERE push_price > 0 AND log_date >= ?",
            [start_date_str],
        ).df()
    except Exception as e:
        logger.warning("backfill_pnl 读取 signal_log 失败: %s", e)
        return 0

    if log_df.empty:
        logger.info("[backfill_pnl] 无可回看记录")
        return 0

    try:
        daily_df = db_conn.execute(
            "SELECT ts_code, trade_date, open, high, low, close FROM daily_data "
            "WHERE trade_date >= ?",
            [start_date_str],
        ).df()
    except Exception as e:
        logger.warning("backfill_pnl 读取日线失败: %s", e)
        return 0

    if daily_df.empty:
        return 0

    daily_df["trade_date"] = daily_df["trade_date"].map(_normalize_date)
    daily_df = daily_df.dropna(subset=["trade_date"])
    for col in ("open", "high", "low", "close"):
        if col not in daily_df.columns:
            daily_df[col] = pd.NA
        daily_df[col] = pd.to_numeric(daily_df[col], errors="coerce")
    daily_df = daily_df.dropna(subset=["close"])
    daily_df = daily_df[daily_df["close"] > 0]
    if daily_df.empty:
        return 0
    daily_by_code: dict = {}
    for code, sub in daily_df.groupby("ts_code"):
        daily_by_code[str(code)] = sub.sort_values("trade_date").reset_index(drop=True)
    # 【V30】旧：单指数沪深300 面板（表不存在 → 恒 None）。
    # 现改为 4 指数 + 等权混合面板；表不存在时仍返回空 dict，行为与旧版一致（无基准）。
    index_panel = _load_index_panel(db_conn, start_ts)
    if index_panel:
        logger.info("[backfill_pnl] 指数面板已就绪: %s", sorted(index_panel.keys()))

    # 【V30 运行期修复 6】旧沪深300 序列必须**独立**加载，不能被 index_panel
    # 的成败左右。旧实现写成 if not index_panel: benchmark_df = ...，
    # 于是 V30 面板一就绪，benchmark_df 反倒被置 None，
    # benchmark_pct / excess_pct / beat_benchmark 三列全被覆盖成 NULL ——
    # 恰好违反「旧口径一列不动、历史数字继续可比」的承诺。
    # 两套基准彼此独立：任一方缺失只影响自己那几列。
    try:
        benchmark_df = _load_benchmark_series(db_conn, start_ts)
    except Exception:
        benchmark_df = None

    rows = []
    n_excluded = 0
    for _, log_row in log_df.iterrows():
        ts_code = _normalize_ts_code(log_row.get("ts_code"))
        if not ts_code:
            continue
        log_date = _normalize_date(log_row.get("log_date")) or _normalize_date(
            log_row.get("trade_date")
        )
        if log_date is None:
            continue
        try:
            push_price = float(log_row.get("push_price") or 0.0)
        except (TypeError, ValueError):
            continue
        if push_price <= 0:
            continue

        flags = _parse_quality_flags(log_row.get("data_quality_flags"))
        if any(f in EXCLUDE_QUALITY_FLAGS for f in flags):
            n_excluded += 1
            continue

        try:
            log_id = int(log_row.get("id"))
        except (TypeError, ValueError):
            continue

        ts_daily = daily_by_code.get(ts_code)
        if ts_daily is None:
            # 【V29 修复】signal_log 历史行的 ts_code 是不带后缀的 6 位纯代码
            # （如 '002268'），而 daily_data 统一带交易所后缀（'002268.SZ'）。
            # 旧实现直接等值查表，全部 miss，导致回填永远 0 条、战法有效性全空。
            ts_daily = daily_by_code.get(_with_exchange_suffix(ts_code, log_date))
        if ts_daily is None or ts_daily.empty:
            continue

        for n in N_DAYS_LIST:
            dates = ts_daily["trade_date"]
            start_idx = int(dates.searchsorted(log_date, side="right")) - 1
            if start_idx < 0:
                continue
            eval_idx = start_idx + n
            if eval_idx >= len(ts_daily):
                continue
            eval_date = ts_daily["trade_date"].iloc[eval_idx]
            if eval_date > as_of:
                continue
            eval_close = float(ts_daily["close"].iloc[eval_idx])
            if eval_close <= 0:
                continue

            window = ts_daily.iloc[start_idx: eval_idx + 1]
            if window.empty:
                continue
            highs = pd.to_numeric(window["high"], errors="coerce").dropna()
            lows = pd.to_numeric(window["low"], errors="coerce").dropna()
            max_high = float(highs.max()) if not highs.empty else float(window["close"].max())
            min_low = float(lows.min()) if not lows.empty else float(window["close"].min())
            max_profit = (max_high - push_price) / push_price * 100.0
            max_drawdown = (min_low - push_price) / push_price * 100.0

            return_pct = (eval_close - push_price) / push_price * 100.0

            benchmark_pct = None
            excess_pct = None
            beat_benchmark = None
            if benchmark_df is not None and not benchmark_df.empty:
                bm_log = benchmark_df[benchmark_df["trade_date"] == log_date]
                bm_eval = benchmark_df[benchmark_df["trade_date"] == eval_date]
                if not bm_log.empty and not bm_eval.empty and float(bm_log["close"].iloc[0]) > 0:
                    benchmark_pct = (
                        (float(bm_eval["close"].iloc[0]) - float(bm_log["close"].iloc[0]))
                        / float(bm_log["close"].iloc[0])
                        * 100.0
                    )
                    excess_pct = return_pct - benchmark_pct
                    beat_benchmark = bool(excess_pct > 0)

            # 【V30 新增】4 指数 + 等权混合基准 + 板块归因。
            # 与上面的沪深300 旧口径并列写入新列，旧列口径完全不动（历史可比）。
            idx_res = _calc_index_returns(index_panel, log_date, eval_date)
            _attach_board_attribution(idx_res, ts_code, return_pct)
            bench_blend = idx_res.get("bench_blend")
            excess_blend = None if bench_blend is None else return_pct - bench_blend
            beat_blend = None if excess_blend is None else bool(excess_blend > 0)

            def _exc(base):
                return None if base is None else return_pct - float(base)

            # 【Tier2.5】净口径（扣费后）：买入价=push_price，卖出价=eval_close
            net_res = _net_metrics(push_price, eval_close)
            net_ret = None if net_res is None else net_res["net_return_pct"]
            net_win = None if net_res is None else net_res["net_win"]

            def _net_exc(base):
                if net_ret is None or base is None:
                    return None
                return net_ret - float(base)

            rows.append({
                "log_id": log_id,
                "eval_date": eval_date.strftime("%Y-%m-%d"),
                "n_days": int(n),
                "eval_close": eval_close,
                "return_pct": return_pct,
                "benchmark_pct": benchmark_pct,
                "excess_pct": excess_pct,
                "max_drawdown_pct": max_drawdown,
                "max_profit_pct": max_profit,
                "win": bool(return_pct > 0),
                "beat_benchmark": beat_benchmark,
                # ---- V30 新增列（旧列口径不变，纯加列）----
                "bench_sh_pct": idx_res.get("bench_sh"),
                "bench_sz_pct": idx_res.get("bench_sz"),
                "bench_cyb_pct": idx_res.get("bench_cyb"),
                "bench_blend_pct": bench_blend,
                "excess_sh_pct": _exc(idx_res.get("bench_sh")),
                "excess_sz_pct": _exc(idx_res.get("bench_sz")),
                "excess_cyb_pct": _exc(idx_res.get("bench_cyb")),
                "excess_blend_pct": excess_blend,
                "beat_blend": beat_blend,
                "board_attributed": idx_res.get("board_attributed"),
                "board_excess_pct": idx_res.get("board_excess"),
                # ---- Tier2.5 净口径新列（旧列口径不变，历史可比）----
                "net_return_pct": net_ret,
                "net_win": net_win,
                "net_excess_pct": _net_exc(benchmark_pct),
                "net_excess_sh_pct": _net_exc(idx_res.get("bench_sh")),
                "net_excess_sz_pct": _net_exc(idx_res.get("bench_sz")),
                "net_excess_cyb_pct": _net_exc(idx_res.get("bench_cyb")),
                "net_excess_blend_pct": _net_exc(bench_blend),
            })

    if not rows:
        if n_excluded:
            logger.info("[backfill_pnl] %d 条信号因数据质量标记被排除", n_excluded)
        return 0

    out_df = pd.DataFrame(rows)
    # V29 修复：原实现先 DELETE log_id 再按 id 手工分配后 INSERT *，
    # 一旦表结构增列就 Binder Error；且 id 每次从 max+1 分配，与旧行冲突。
    # 现改为：按 (log_id, n_days) 幂等去重插入 + 显式列名。
    if "beat_benchmark" in out_df.columns:
        out_df["beat_benchmark"] = out_df["beat_benchmark"].map(
            lambda v: None if v is None or (isinstance(v, float) and v != v) else bool(v)
        )
    # 【V30 新增】beat_blend 同款 NULL 归一化（避免 NaN 写进 BOOLEAN 列）
    if "beat_blend" in out_df.columns:
        out_df["beat_blend"] = out_df["beat_blend"].map(
            lambda v: None if v is None or (isinstance(v, float) and v != v) else bool(v)
        )
    # 【Tier2.5】net_win 同款 NULL 归一化（避免 NaN 写进 BOOLEAN 列）
    if "net_win" in out_df.columns:
        out_df["net_win"] = out_df["net_win"].map(
            lambda v: None if v is None or (isinstance(v, float) and v != v) else bool(v)
        )
    # 【V30 新增】板块归因列统一转 str（None 保持 None，不写空串）
    if "board_attributed" in out_df.columns:
        out_df["board_attributed"] = out_df["board_attributed"].map(
            lambda v: None if v is None or (isinstance(v, float) and v != v) else str(v)
        )
    try:
        # 【V29.1 DuckDB 2.0 修复】必须排空结果集（fetchall），
        # 否则残留 pending result 会让随后的 register("_df_pnl") 抛
        # 「Resource In Use Error: connection has an unfinished result」。
        cur_max = db_conn.execute("SELECT COALESCE(MAX(id),0) FROM signal_pnl").fetchall()
        next_id = int(cur_max[0][0]) if cur_max else 0
    except Exception:
        next_id = 0
    out_df.insert(0, "id", range(next_id + 1, next_id + 1 + len(out_df)))
    try:
        db_conn.register("_df_pnl", out_df)
        cols = ", ".join('"%s"' % c for c in out_df.columns)
        plain = ", ".join(out_df.columns)
        db_conn.execute(
            "DELETE FROM signal_pnl WHERE (log_id, n_days) IN "
            "(SELECT log_id, n_days FROM _df_pnl)"
        )
        db_conn.execute("INSERT INTO signal_pnl (%s) SELECT %s FROM _df_pnl" % (cols, plain))
        db_conn.unregister("_df_pnl")
        logger.info("[backfill_pnl] 写入 %d 条收益记录", len(rows))
        if n_excluded:
            logger.info("[backfill_pnl] %d 条信号因数据质量标记被排除", n_excluded)
        return len(rows)
    except Exception as e:
        logger.warning("[backfill_pnl] 写入失败: %s", e)
        try:
            db_conn.unregister("_df_pnl")
        except Exception:
            pass
        return 0


def compute_strategy_effectiveness(db_conn, lookback_days: int = 30,
                                  min_n_signals: int = 3) -> int:
    """
    聚合最近 N 天的战法 × 池 × 胜率矩阵，写入 strategy_effectiveness 表。

    返回：写入条数
    """
    if db_conn is None:
        return 0
    _ensure_backtest_tables(db_conn)

    since = (
        pd.Timestamp.now().normalize() - pd.Timedelta(days=int(lookback_days))
    ).strftime("%Y-%m-%d")
    try:
        merged = db_conn.execute(
            """
            SELECT l.strategy_id, l.strategy_label, l.pool,
                   p.log_id, p.n_days, p.return_pct, p.win, p.excess_pct,
                   p.max_drawdown_pct, p.max_profit_pct,
                   p.excess_sh_pct, p.excess_sz_pct, p.excess_cyb_pct,
                   p.excess_blend_pct, p.beat_blend,
                   -- 【Tier2.5】净口径（扣费后）列
                   p.net_return_pct, p.net_win,
                   p.net_excess_pct, p.net_excess_sh_pct, p.net_excess_sz_pct,
                   p.net_excess_cyb_pct, p.net_excess_blend_pct
            FROM signal_strategy_ledger l
            JOIN signal_pnl p ON p.log_id = l.log_id
            WHERE p.n_days IN (1, 2, 5, 10)
              AND COALESCE(CAST(l.log_date AS VARCHAR), '') >= ?
              AND COALESCE(l.strategy_id, '') <> ''
            """,
            [since],
        ).df()
    except Exception as e:
        logger.warning("compute_strategy_effectiveness JOIN 失败: %s", e)
        return 0

    if merged is None or merged.empty:
        logger.info("[strategy_effectiveness] 无可评估战法样本（ledger 为空或无 T+N 收益）")
        return 0
    # 【V35 编号重整】旧退役战法 ID（P4-03 机构尾盘潜伏 / P5-07 外资连续建仓）
    # 已被新编号复用（P4-03=均线缩量低吸、P5-07=趋势结构），不能按 ID 过滤，
    # 否则会把新活策略的统计一并剔除。历史退役战的账本行保留在库中供审计，
    # 但不再做「按 ID 排除」——牺牲少量历史噪音，换取新编号统计完整。
    if merged.empty:
        logger.info("[strategy_effectiveness] 样本全部来自已退役战法，跳过写入")
        return 0
    stat_date = datetime.now(BJ_TZ).strftime("%Y-%m-%d")
    rows = []
    for (pool, strategy_id), sub in merged.groupby(["pool", "strategy_id"], dropna=True):
        label = ""
        try:
            nonempty = sub["strategy_label"].dropna()
            nonempty = nonempty[nonempty.astype(str).str.strip() != ""]
            if not nonempty.empty:
                label = str(nonempty.iloc[0])
        except Exception:
            label = ""

        # 【V29.1 根因修复】同一 (pool, strategy) 会同时存在 T+1/T+2/T+5/T+10
        # 多行（同一 log_id 在 signal_pnl 里按 N 档各一行）。旧实现把
        # 「所有 N 档的行数」当成 n_signals、把 T+1 与 T+2 当成两个独立信号
        # 重复计入 n_win/n_evaluated，胜率被系统性稀释、样本量虚高。
        # 现按 signal_uid/log_id 去重，得到唯一信号集合，再分档统计。
        per_n = {}
        seen_signals = set()
        sub = sub.copy()
        sub["log_id"] = pd.to_numeric(sub["log_id"], errors="coerce")
        sub = sub[sub["log_id"].notna()]
        sub["log_id"] = sub["log_id"].astype("int64")
        if sub.empty:
            continue
        for n_days in N_DAYS_LIST:
            sub_n = sub[sub["n_days"] == n_days]
            if sub_n.empty:
                continue
            sub_n = sub_n.drop_duplicates(subset=["log_id"], keep="first")
            returns = pd.to_numeric(sub_n["return_pct"], errors="coerce").dropna()
            exc = pd.to_numeric(sub_n["excess_pct"], errors="coerce").dropna()
            exc_sh = pd.to_numeric(sub_n.get("excess_sh_pct"), errors="coerce").dropna()
            exc_sz = pd.to_numeric(sub_n.get("excess_sz_pct"), errors="coerce").dropna()
            exc_cyb = pd.to_numeric(sub_n.get("excess_cyb_pct"), errors="coerce").dropna()
            exc_blend = pd.to_numeric(sub_n.get("excess_blend_pct"), errors="coerce").dropna()
            dd = pd.to_numeric(sub_n["max_drawdown_pct"], errors="coerce").dropna()
            mp = pd.to_numeric(sub_n["max_profit_pct"], errors="coerce").dropna()
            # 【Tier2.5】净口径统计（列缺失时降级为空，不让整表统计失败）
            net_ret = pd.to_numeric(_col(sub_n, "net_return_pct"), errors="coerce").dropna()
            net_exc = pd.to_numeric(_col(sub_n, "net_excess_pct"), errors="coerce").dropna()
            net_exc_blend = pd.to_numeric(_col(sub_n, "net_excess_blend_pct"), errors="coerce").dropna()
            n_eval = int(len(returns))
            n_win = int(sub_n["win"].astype(bool).sum())
            seen_signals.update(int(x) for x in sub_n["log_id"].tolist())
            per_n[n_days] = {
                "n_eval": n_eval,
                "n_win": n_win,
                "win_rate": (n_win / n_eval) if n_eval > 0 else None,
                "avg_return": float(returns.mean()) if n_eval > 0 else None,
                "avg_excess": float(exc.mean()) if not exc.empty else None,
                "avg_excess_sh": float(exc_sh.mean()) if not exc_sh.empty else None,
                "avg_excess_sz": float(exc_sz.mean()) if not exc_sz.empty else None,
                "avg_excess_cyb": float(exc_cyb.mean()) if not exc_cyb.empty else None,
                "avg_excess_blend": float(exc_blend.mean()) if not exc_blend.empty else None,
                "avg_dd": float(dd.mean()) if not dd.empty else None,
                "avg_mp": float(mp.mean()) if not mp.empty else None,
                # 【Tier2.5】净口径
                "avg_net_return": float(net_ret.mean()) if not net_ret.empty else None,
                "avg_net_excess": float(net_exc.mean()) if not net_exc.empty else None,
                "avg_net_excess_blend": float(net_exc_blend.mean()) if not net_exc_blend.empty else None,
                "net_win_rate": (
                    float(
                        pd.to_numeric(_col(sub_n, "net_win"), errors="coerce").dropna().astype(bool).mean()
                    )
                    if len(pd.to_numeric(_col(sub_n, "net_win"), errors="coerce").dropna()) > 0
                    else None
                ),
            }

        def _g(n, key, _per_n=per_n):
            v = _per_n.get(n)
            return v[key] if v else None

        # 综合口径：只用「最新已成熟 N 档」做唯一一次统计，避免跨档重复计数
        available = sorted([n for n in N_DAYS_LIST if n in per_n], reverse=True)
        primary = available[0] if available else None
        n_eval_all = per_n[primary]["n_eval"] if primary is not None else 0
        n_win_all = per_n[primary]["n_win"] if primary is not None else 0
        sub_primary = sub[sub["n_days"] == primary] if primary is not None else sub.iloc[0:0]
        sub_primary = sub_primary.drop_duplicates(subset=["log_id"], keep="first")
        all_returns = pd.to_numeric(sub_primary["return_pct"], errors="coerce").dropna()
        all_exc = pd.to_numeric(sub_primary["excess_pct"], errors="coerce").dropna()
        all_exc_sh = pd.to_numeric(sub_primary.get("excess_sh_pct"), errors="coerce").dropna()
        all_exc_sz = pd.to_numeric(sub_primary.get("excess_sz_pct"), errors="coerce").dropna()
        all_exc_cyb = pd.to_numeric(sub_primary.get("excess_cyb_pct"), errors="coerce").dropna()
        all_exc_blend = pd.to_numeric(sub_primary.get("excess_blend_pct"), errors="coerce").dropna()
        all_dd = pd.to_numeric(sub_primary["max_drawdown_pct"], errors="coerce").dropna()
        all_mp = pd.to_numeric(sub_primary["max_profit_pct"], errors="coerce").dropna()
        # 【Tier2.5】净口径汇总（primary 档位、log_id 去重后计算）
        all_net_ret = pd.to_numeric(_col(sub_primary, "net_return_pct"), errors="coerce").dropna()
        all_net_exc = pd.to_numeric(_col(sub_primary, "net_excess_pct"), errors="coerce").dropna()
        all_net_exc_blend = pd.to_numeric(_col(sub_primary, "net_excess_blend_pct"), errors="coerce").dropna()
        _net_win_vals = pd.to_numeric(_col(sub_primary, "net_win"), errors="coerce").dropna().astype(bool)
        rows.append({
            "stat_date": stat_date,
            "stat_n_days": primary,
            "pool": str(pool or ""),
            "strategy": str(strategy_id),
            "strategy_label": label,
            "n_signals": int(len(seen_signals)),
            "n_t1_win": _g(1, "n_win"),
            "n_t2_win": _g(2, "n_win"),
            "n_t5_win": _g(5, "n_win"),
            "n_t10_win": _g(10, "n_win"),
            "t1_win_rate": _g(1, "win_rate"),
            "t2_win_rate": _g(2, "win_rate"),
            "t5_win_rate": _g(5, "win_rate"),
            "t10_win_rate": _g(10, "win_rate"),
            "avg_t5_return": _g(5, "avg_return"),
            "avg_t10_return": _g(10, "avg_return"),
            "avg_excess_t5": _g(5, "avg_excess"),
            "n_evaluated": n_eval_all,
            "n_win": n_win_all,
            "win_rate": (n_win_all / n_eval_all) if n_eval_all > 0 else None,
            "avg_return": float(all_returns.mean()) if not all_returns.empty else None,
            "avg_excess": float(all_exc.mean()) if not all_exc.empty else None,
            "avg_excess_sh": float(all_exc_sh.mean()) if not all_exc_sh.empty else None,
            "avg_excess_sz": float(all_exc_sz.mean()) if not all_exc_sz.empty else None,
            "avg_excess_cyb": float(all_exc_cyb.mean()) if not all_exc_cyb.empty else None,
            "avg_excess_blend": float(all_exc_blend.mean()) if not all_exc_blend.empty else None,
            "beat_blend_rate": _beat_rate(sub_primary),
            "avg_max_drawdown": float(all_dd.mean()) if not all_dd.empty else None,
            "avg_max_profit": float(all_mp.mean()) if not all_mp.empty else None,
            "min_n_signals": int(min_n_signals),
            "available_n_days": ",".join(str(n) for n in available),
            "primary_n_days": primary,
            # ---- Tier2.5 净口径聚合（旧列口径不变）----
            "avg_net_return": float(all_net_ret.mean()) if not all_net_ret.empty else None,
            "avg_net_excess": float(all_net_exc.mean()) if not all_net_exc.empty else None,
            "avg_net_excess_blend": float(all_net_exc_blend.mean()) if not all_net_exc_blend.empty else None,
            "net_win_rate": float(_net_win_vals.mean()) if len(_net_win_vals) > 0 else None,
        })

    if not rows:
        return 0

    out_df = pd.DataFrame(rows)
    try:
        # 【V29.1 DuckDB 2.0 修复】同上，必须 fetchall 排空。
        cur_max = db_conn.execute("SELECT COALESCE(MAX(id),0) FROM strategy_effectiveness").fetchall()
        next_id = int(cur_max[0][0]) if cur_max else 0
    except Exception:
        next_id = 0
    out_df.insert(0, "id", range(next_id + 1, next_id + 1 + len(out_df)))
    try:
        db_conn.register("_df_eff", out_df)
        cols = ", ".join('"%s"' % c for c in out_df.columns)
        plain = ", ".join(out_df.columns)
        # 幂等：只重算「当天 + 本次涉及的 (pool, strategy)」的行，不清历史，
        # 也避免本次若有战法缺样本时把当天其它战法的行误删。
        pairs = out_df[["pool", "strategy"]].drop_duplicates()
        db_conn.register("_df_eff_keys", pairs)
        db_conn.execute(
            "DELETE FROM strategy_effectiveness "
            "WHERE CAST(stat_date AS VARCHAR) = ? "
            "AND (pool, strategy) IN (SELECT pool, strategy FROM _df_eff_keys)",
            [stat_date],
        )
        db_conn.execute(
            "INSERT INTO strategy_effectiveness (%s) SELECT %s FROM _df_eff" % (cols, plain)
        )
        db_conn.unregister("_df_eff")
        db_conn.unregister("_df_eff_keys")
        logger.info("[strategy_effectiveness] 写入 %d 条战法胜率记录", len(rows))
        return len(rows)
    except Exception as e:
        logger.warning("[strategy_effectiveness] 写入失败: %s", e)
        try:
            db_conn.unregister("_df_eff")
            db_conn.unregister("_df_eff_keys")
        except Exception:
            pass
        return 0


def run_daily_backfill(db_conn) -> dict:
    """
    一站式定时任务入口：先做 PNL 回填，再做战法胜率聚合。
    返回 {"pnl_count": int, "eff_count": int}
    """
    pnl_n = backfill_pnl(db_conn)
    eff_n = compute_strategy_effectiveness(db_conn)
    return {"pnl_count": pnl_n, "eff_count": eff_n}
