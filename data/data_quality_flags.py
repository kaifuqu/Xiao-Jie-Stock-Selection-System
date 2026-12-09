# -*- coding: utf-8 -*-
"""
data/data_quality_flags.py
信号入库前的「数据质量标记层」

【目的】
把 A 股规则层面的数据卫生问题，在信号写入 signal_log 之前识别出来并打标记，
让 T+N 回填可以选择性排除不可信样本，避免污染战法有效性统计。

【只标记，不删除】
本模块只产出标记（list[str]），绝不删除或修改任何原始行情数据，
也绝不改变任何策略的过滤、评分、闸门逻辑。

【标记清单】
- ST_STOCK                : ST / *ST / 退市整理 / 风险警示
- LIMIT_RULE_*            : 所属板块（决定涨跌停幅度口径）
- LIMIT_BOUNDARY_VIOLATION: 实际涨跌幅超出该股所属板块涨跌停限制（数据可疑）
- NEW_STOCK_SUBSET        : 上市初期（默认不足 60 个交易日），波动不具代表性
- SUSPENDED               : 信号日停牌（收盘价=前收盘价）或当日无成交
- ADJ_FACTOR_MISSING      : 复权因子缺失
- PRICE_JUMP              : 收盘价相对前收盘异常跳变（数据错位/脏数据）
- NO_QUOTE                : 行情缺失（无收盘价）
- LOW_LIQUIDITY           : 成交额过低（< 10 万），价格信号不可信
- QUALITY_UNRESOLVED      : 标记过程异常（标记失败但信号照常入库）
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


# ==================== A 股涨跌停规则 ====================
def board_of(ts_code) -> str:
    """
    按证券代码判定所属板块：
      main_sh 沪市主板 60xxxx / main_sz 深市主板 000/001/002/003
      star 科创板 688/689 / gem 创业板 300/301 / bse 北交所
    不依赖任何外部维表，保证缺维表时也能工作。
    """
    code = str(ts_code or "").strip().upper()
    if "." in code:
        code = code.split(".")[0]
    if not code:
        return "other"
    if code.startswith(("688", "689")):
        return "star"
    if code.startswith(("300", "301")):
        return "gem"
    if code.startswith("60"):
        return "main_sh"
    if code.startswith(("000", "001", "002", "003")):
        return "main_sz"
    if code.startswith(("43", "83", "87", "88", "92")):
        return "bse"
    return "other"


BOARD_LIMIT_PCT = {
    "main_sh": 10.0,
    "main_sz": 10.0,
    "star": 20.0,
    "gem": 20.0,
    "bse": 30.0,
    "other": 30.0,
}

BOARD_LABEL = {
    "main_sh": "沪市主板",
    "main_sz": "深市主板",
    "star": "科创板",
    "gem": "创业板",
    "bse": "北交所",
    "other": "未知板块",
}

NEW_STOCK_MIN_TRADING_DAYS = 60
SUSPEND_EPS = 1e-6
ADJ_JUMP_THRESHOLD = 0.35
PRICE_JUMP_THRESHOLD = 25.0
LOW_LIQUIDITY_AMOUNT_WAN = 10.0


def _to_float(v):
    try:
        if v is None:
            return None
        x = float(v)
        if x != x:
            return None
        return x
    except (TypeError, ValueError):
        return None


def is_st_stock(name) -> bool:
    """按名称判断 ST / *ST / 退市整理 / 风险警示。"""
    s = str(name or "").upper().replace(" ", "")
    if not s:
        return False
    return ("ST" in s) or ("\u9000" in s) or ("PT" in s)


ST_BOARD_LIMIT_PCT = {
    "main_sh": 5.0,
    "main_sz": 5.0,
    "star": 20.0,
    "gem": 20.0,
    "bse": 30.0,
    "other": 5.0,
}


def limit_pct_for(ts_code, name=None) -> float:
    """该股当日适用的涨跌停幅度（%）。

    ST / *ST 仅沪深主板降为 ±5%；创业板 / 科创板 / 北交所的风险警示股票
    仍执行注册制 ±20% / ±20% / ±30%（2026-10-18 修正）。
    """
    if is_st_stock(name):
        return ST_BOARD_LIMIT_PCT.get(board_of(ts_code), 5.0)
    return BOARD_LIMIT_PCT.get(board_of(ts_code), 30.0)


def build_signal_quality_flags(
    ts_code,
    trade_date,
    name=None,
    row=None,
    listed_trade_days=None,
    quote_verified=False,
):
    """
    为单条信号生成数据质量标记列表。

    参数:
      ts_code / trade_date : 证券代码 / 交易日
        name               : 证券名称（用于 ST 判定）
        row                : daily_data 中该股该日的一行（dict）
        listed_trade_days  : 该股截至 trade_date 的已上市交易日数
        quote_verified     : row 是否来自 daily_data 的真实行情行。
                            批量标记层传 True；只有此时才允许判定
                            ADJ_FACTOR_MISSING，避免「未查库的即时路径」
                            把「字段根本没查」误判成「复权因子脏数据」。
    返回: 标记列表；无问题返回 ['CLEAN']。
    内部异常返回 ['QUALITY_UNRESOLVED']，绝不影响信号入库。
    """
    flags = []
    try:
        code = str(ts_code or "").strip()
        if not code:
            return ["NO_QUOTE"]

        if is_st_stock(name):
            flags.append("ST_STOCK")

        if listed_trade_days is not None:
            try:
                if int(listed_trade_days) < NEW_STOCK_MIN_TRADING_DAYS:
                    flags.append("NEW_STOCK_SUBSET")
            except (TypeError, ValueError):
                pass

        row = row or {}
        close = _to_float(row.get("close"))
        pre_close = _to_float(row.get("pre_close"))
        pct_chg = _to_float(row.get("pct_chg"))
        vol = _to_float(row.get("vol"))
        amount = _to_float(row.get("amount"))
        adj_factor = _to_float(row.get("adj_factor"))

        if close is None or close <= 0:
            flags.append("NO_QUOTE")

        if pre_close is not None and close is not None and abs(close - pre_close) < SUSPEND_EPS:
            if pct_chg is None or abs(pct_chg) < SUSPEND_EPS:
                flags.append("SUSPENDED")
        if vol is not None and vol == 0:
            flags.append("SUSPENDED")

        if quote_verified and row and adj_factor is None:
            flags.append("ADJ_FACTOR_MISSING")

        if pct_chg is not None:
            lim = limit_pct_for(code, name)
            tolerance = lim + 1.5
            if abs(pct_chg) > tolerance:
                flags.append("LIMIT_BOUNDARY_VIOLATION")
        flags.append("LIMIT_RULE_" + board_of(code).upper())

        if close is not None and pre_close is not None and pre_close > 0:
            jump = (close - pre_close) / pre_close * 100.0
            if abs(jump) > PRICE_JUMP_THRESHOLD:
                flags.append("PRICE_JUMP")

        if amount is not None and amount < LOW_LIQUIDITY_AMOUNT_WAN * 1e4:
            flags.append("LOW_LIQUIDITY")

        if not flags:
            return ["CLEAN"]
        return sorted(set(flags))
    except Exception as e:
        logger.debug("[data_quality_flags] %s %s 标记异常: %s", ts_code, trade_date, e)
        return ["QUALITY_UNRESOLVED"]


def _date_candidates(trade_date) -> List[str]:
    """
    返回 daily_data.trade_date 可能使用的候选字面量。
    生产库实际存的是 'YYYY-MM-DD'，但历史写入器曾用 'YYYYMMDD'，
    两种口径都要查，否则会误判「无行情 → 误标 NO_QUOTE / ADJ_FACTOR_MISSING」。
    """
    raw = str(trade_date or "").strip()
    if not raw:
        try:
            from datetime import datetime, timedelta, timezone

            raw = (datetime.now(timezone(timedelta(hours=8)))).strftime("%Y-%m-%d")
        except Exception:
            raw = ""
    if not raw:
        return []
    cands: List[str] = []
    compact = raw.replace("-", "").replace("/", "").strip()
    if len(compact) == 8 and compact.isdigit():
        iso = "%s-%s-%s" % (compact[:4], compact[4:6], compact[6:])
        cands.extend([iso, compact])
    else:
        cands.append(raw)
    # 去重并保持顺序
    out: List[str] = []
    for c in cands:
        if c and c not in out:
            out.append(c)
    return out


def _with_exchange_suffix(code: str) -> str:
    """
    给 6 位裸代码补交易所后缀，与 daily_data.ts_code 口径对齐。

    signal_log / 主池 item 里的 ts_code 历史上有两种写法：
    6 位纯代码（'002268'）与带后缀（'002268.SZ'）。
    而 daily_data 一律带后缀；不归一化就查不到任何行情行，
    会把每条信号误标成 NO_QUOTE + ADJ_FACTOR_MISSING（假脏数据）。
    规则与 data/fetcher/_client._normalize_ts_code_val 保持一致。
    """
    s = str(code or "").strip().upper()
    if not s or "." in s:
        return s
    if len(s) == 6 and s.isdigit():
        if s.startswith("6"):
            return f"{s}.SH"
        if s.startswith(("4", "8")):
            return f"{s}.BJ"
        return f"{s}.SZ"
    return s


def build_batch_quality_flags(db_conn, items, trade_date=""):
    """
    批量为一批信号生成质量标记，返回 {ts_code: flags}。
    只读 daily_data / stock_basic，不做任何写操作。
    连接异常或表缺失时返回空字典（调用方按无标记处理）。
    """
    out = {}
    if not items or db_conn is None:
        return out
    try:
        codes = []
        for it in items:
            if isinstance(it, dict):
                c = str(it.get("ts_code") or "").strip()
                if c:
                    codes.append(c)
        codes = sorted(set(codes))
        if not codes:
            return out
        # 查询用带后缀口径，返回仍用调用方给的原始代码
        db_codes = {_with_exchange_suffix(c) for c in codes}
        day_list = _date_candidates(trade_date)

        # 调用方通常传 trade_date=""（盘中实时扫描）。此时不能直接用「今天」查：
        # daily_data 是日线表，盘中当天还没有 EOD 行，全部 miss 后每条信号都会
        # 被误标 NO_QUOTE。改为回退到 daily_data 中最近一个已有交易日。
        if not str(trade_date or "").strip():
            try:
                row = db_conn.execute(
                    "SELECT MAX(trade_date) FROM daily_data"
                ).fetchone()
                latest = str(row[0]) if row and row[0] else ""
                if latest:
                    day_list = _date_candidates(latest)
            except Exception as e:
                logger.debug("[data_quality_flags] 最近交易日探测失败: %s", e)

        quote_map = {}
        try:
            if day_list:
                ph = ", ".join(["?"] * len(day_list))
                qf = db_conn.execute(
                    "SELECT ts_code, close, pre_close, pct_chg, vol, amount, adj_factor "
                    "FROM daily_data WHERE ts_code IN (" + ", ".join(["?"] * len(db_codes)) + ") "
                    "AND trade_date IN (" + ph + ")",
                    sorted(db_codes) + list(day_list),
                ).df()
                if qf is not None and not qf.empty:
                    rev = {}
                    for _, r in qf.iterrows():
                        raw_db = str(r["ts_code"]).strip().upper()
                        if raw_db not in quote_map:
                            quote_map[raw_db] = {
                                c: r[c] for c in qf.columns if c != "ts_code"
                            }
                        for orig in codes:
                            if _with_exchange_suffix(orig) == raw_db:
                                rev[orig] = raw_db
                    for orig in codes:
                        if orig in rev and orig not in quote_map:
                            quote_map[orig] = dict(quote_map[rev[orig]])
        except Exception as e:
            logger.debug("[data_quality_flags] 行情读取失败: %s", e)

        name_map = {}
        try:
            nf = db_conn.execute(
                "SELECT ts_code, name FROM stock_basic WHERE ts_code IN ("
                    + ", ".join(["?"] * len(db_codes)) + ")",
                    sorted(db_codes),
            ).df()
            if nf is not None and not nf.empty:
                for _, r in nf.iterrows():
                    raw_db = str(r["ts_code"]).strip().upper()
                    name_map[raw_db] = str(r["name"])
                    for orig in codes:
                        if _with_exchange_suffix(orig) == raw_db:
                            name_map[orig] = str(r["name"])
        except Exception as e:
            logger.debug("[data_quality_flags] stock_basic 读取失败: %s", e)

        listed_days = {}
        try:
            if day_list:
                ph = ", ".join(["?"] * len(day_list))
                nf2 = db_conn.execute(
                    "SELECT ts_code, COUNT(*) AS n FROM daily_data WHERE ts_code IN ("
                    + ", ".join(["?"] * len(db_codes)) + ") AND trade_date <= ? "
                    "GROUP BY ts_code",
                    sorted(db_codes) + [max(day_list)],
                ).df()
                if nf2 is not None and not nf2.empty:
                    for _, r in nf2.iterrows():
                        raw_db = str(r["ts_code"]).strip().upper()
                        listed_days[raw_db] = int(r["n"])
                        for orig in codes:
                            if _with_exchange_suffix(orig) == raw_db:
                                listed_days[orig] = int(r["n"])
        except Exception as e:
            logger.debug("[data_quality_flags] 上市天数统计失败: %s", e)

        for code in codes:
            out[code] = build_signal_quality_flags(
                code,
                trade_date,
                name=name_map.get(code),
                row=quote_map.get(code),
                listed_trade_days=listed_days.get(code),
                quote_verified=code in quote_map,
            )
        return out
    except Exception as e:
        logger.warning("[data_quality_flags] 批量标记失败: %s", e)
        return {}


BLOCKING_FLAGS = (
    "NEW_STOCK_SUBSET",
    "SUSPENDED",
    "ADJ_FACTOR_MISSING",
    "ADJ_JUMP",
    "PRICE_JUMP",
    "NO_QUOTE",
)


def is_blocked(flags) -> bool:
    """该信号是否因数据质量问题应被排除出收益统计。"""
    try:
        fl = set(flags or [])
    except Exception:
        return False
    return any(f in fl for f in BLOCKING_FLAGS)


__all__ = [
    "board_of",
    "BOARD_LIMIT_PCT",
    "ST_BOARD_LIMIT_PCT",
    "BOARD_LABEL",
    "NEW_STOCK_MIN_TRADING_DAYS",
    "is_st_stock",
    "limit_pct_for",
    "build_signal_quality_flags",
    "build_batch_quality_flags",
    "BLOCKING_FLAGS",
    "is_blocked",
]
