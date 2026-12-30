# -*- coding: utf-8 -*-
"""
core/paper_trading/engine.py — 模拟盘交易引擎

【职责】
  · on_signals(pool_key, rows)：消费 P3/P4 正式候选行，按信号价买入。
  · on_tick()：交易时段轮询持仓，按 止损 / 当日跌幅 / 止盈 / 当日涨幅 / 破20日线 / 破10日线(14:55) / 到期 七类规则 100% 清仓。
  · daily_settle()：收盘后写 paper_equity_daily 日净值。

【交易规则（A 股真实约束）】
  · 买入价 = 信号行「现价」字段（pipeline 写入的信号时刻真实价）。
  · 止损 = 买入价 × (1 + stop_loss_pct/100)，默认 -3%。
  · 止盈 = 买入价 × (1 + take_profit_pct/100)，默认 +6%（2026-11-17 用户调整：整体盈利 ≥6% 无条件卖出）。
  · 当日跌幅离场 = 现价 ≤ 昨收 × (1 + day_drop_exit_pct/100)，默认 -3%：
    只要「今天这只票跌了 3%」就卖，不管这笔持仓是浮盈还是浮亏。
  · 当日涨幅离场 = 现价 ≥ 昨收 × (1 + day_rise_exit_pct/100)，默认 +6%：
    只要「今天这只票涨了 6%」就卖，不管这笔持仓整体是浮盈还是浮亏（2026-11-17 用户新增）。
  · 破20日线离场 = 现价 < MA20（近 20 个交易日收盘均线，不含当日）→ 无条件 100% 清仓，
    涨跌都卖（2026-11-18 用户新增）。
  · 破10日线尾段离场 = 现价 < MA10 且时间 ≥ 14:55 仍未拉回均线 → 强制清仓
    （14:55 前破线容忍，给日内拉回机会；2026-11-18 用户新增）。
  · 多条件同时触发时按 止损 > 当日跌幅 > 止盈 > 当日涨幅 > 破20日线 > 破10日线(14:55) > 到期 取原因（风险事件优先记录）。
  · T+1：当日买入次日才可卖（enforce_t_plus_1=True 时）。
  · 100 股整手：不足 1 手直接放弃该信号。
  · 现金不足 / 已持仓 / 停牌 / 跌停封板 / 报价无效 → 跳过并记录 skip_reason。

【执行归属】
  仅由守护进程调用；UI 侧完全只读。
"""
from __future__ import annotations

import logging
import re
import threading
import time
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from core.paper_trading import store
from core.paper_trading import entry_window as _ew
from core.paper_trading.config import PaperTradingConfig, load_config
from core.paper_trading.fees import FeeBreakdown, apply_slippage, compute_fee, limit_price, round_price

_log = logging.getLogger(__name__)

ACCOUNT_ID = store.ACCOUNT_ID

SKIP_ALREADY_HELD = "ALREADY_HELD"
SKIP_INSUFFICIENT_CASH = "INSUFFICIENT_CASH"
SKIP_LOT_TOO_SMALL = "LOT_TOO_SMALL"
SKIP_BAD_PRICE = "BAD_PRICE"
SKIP_NO_QUOTE = "NO_QUOTE"
SKIP_SUSPENDED = "SKIP_SUSPENDED"
SKIP_LIMIT_DOWN = "SKIP_LIMIT_DOWN"
SKIP_LIMIT_UP = "SKIP_LIMIT_UP"
SKIP_EXCLUDED_DELISTING = "EXCLUDED_DELISTING"
SKIP_COHORT_CLOSED = "COHORT_CLOSED"
SKIP_ACCOUNT_PAUSED = "ACCOUNT_PAUSED"
SKIP_DISABLED = "DISABLED"
# 【2026-12-22 P1-5/P1-7】总仓位上限 / 流动性参与率闸门
SKIP_GROSS_EXPOSURE = "SKIP_GROSS_EXPOSURE"
SKIP_LIQUIDITY = "SKIP_LIQUIDITY"
# 【P1 2026-11-30】卖出冷却（rebuy cooldown）：最近一次卖出仍在冷却窗口内 → 禁止重开仓。
# 背景：30 秒监控 + 2.5 分钟扫描的频率下，止损卖出的票当日就被扫描信号买回，
# 形成「卖出 → 回买 → 再止损」的手续费绞肉机。冷却后 skip_reason 形如
# REBUY_COOLDOWN:last_sell=20261130（P5 队列结算时按同一 SKIP 流水回查转 DROPPED）。
SKIP_REBUY_COOLDOWN = "REBUY_COOLDOWN"

EXIT_STOP_LOSS = "STOP_LOSS"
EXIT_TAKE_PROFIT = "TAKE_PROFIT"
# 【2026-11-05 新增·用户抛出要求】当日跌幅离场：相对**昨收**跌到阈值（默认 -3%）无条件卖出，
# 与持仓盈亏无关（浮盈也跑）。注意它与 STOP_LOSS 不是一回事：
#   STOP_LOSS   = 相对「买入价」跌 -3%（-3% 止损）
#   DAY_DROP    = 相对「昨收」当日跌 -3%（今天这只票弱，先出来）
EXIT_DAY_DROP = "DAY_DROP"
# 【2026-11-17 用户新增】当日涨幅离场：相对**昨收**涨到阈值（默认 +6%）无条件卖出（止盈性质）。
# 注意它与 TAKE_PROFIT 不是一回事：
#   TAKE_PROFIT = 相对「买入价」整体浮盈 +6%（看这笔持仓赚没赚）
#   DAY_RISE    = 相对「昨收」当日涨 +6%（不看持仓盈亏，今天涨太猛先锁定）
EXIT_DAY_RISE = "DAY_RISE"
# 【2026-11-18 用户抛出要求】破均线离场（两条，与持仓盈亏无关，涨跌都卖）：
#   MA20_BREAK      = 现价跌破 20 日线（截至昨日收盘口径）→ 立即 100% 清仓（趋势破坏不等尾段）；
#   MA10_LATE_BREAK = 现价跌破 10 日线且时间 ≥ 14:55 仍未拉回 → 强制清仓
#                     （14:55 前破线容忍，给日内拉回机会；收盘前收不回均线才卖）。
EXIT_MA20_BREAK = "MA20_BREAK"
EXIT_MA10_LATE_BREAK = "MA10_LATE_BREAK"
# 【P0-3 修复 2026-11-04】到期强平：持有交易日数达到 max_hold_days 仍未被止损/止盈触发时，
# 按当时价格强制平仓。此前模拟盘完全没有超期逻辑 —— 只要没碰到 ±3%/8% 就无限期持有，
# 与回测「T+10 收盘强平」口径不一致，导致两套结果永远对不上。
EXIT_TIMEOUT = "TIMEOUT"
# 【2026-12-01 U3b】盘中熔断全清：NAV 代理 ≤ -3.5%（绝对降级口径）触发，成交=采样现价+滑点
EXIT_BREAKER = "BREAKER_EXIT"
EXIT_EXPERIMENT_END = "END_OF_EXPERIMENT"

OBS_TIER = "C"

# A 股涨跌停幅度（用于判定「跌停封板无法卖出」）
LIMIT_PCT_BY_BOARD = {
    "main": 10.0,       # 主板
    "star": 20.0,       # 科创板 688
    "gem": 20.0,        # 创业板 300/301
    "bse": 30.0,        # 北交所 8xx/4xx/920（不再误判成主板 10%）
}

# ST / *ST 降档幅度：仅沪深主板 ±5%。
# 创业板 / 科创板 / 北交所的风险警示股票仍执行注册制幅度（±20% / ±20% / ±30%）。
# 2026-10-18 修正：原先 ST 无条件 5%，会把创业板 ST 的跌停价算高 15 个百分点。
ST_LIMIT_PCT_BY_BOARD = {
    "main": 5.0,
    "star": 20.0,
    "gem": 20.0,
    "bse": 30.0,
}

# 【V30.4 2026-10-18 A股合规】各板块买入最小数量与递增单位：
#   · 主板（沪 60 / 深 00）：100 股起，1 手 = 100 股，之后只能 100 的整数倍；
#   · 创业板（300/301）：最低 200 股，之后 1 股递增（即最小买入 200，之后任意整数）；
#   · 科创板（688/689）：最低 200 股，之后 1 股递增；
#   · 北交所（4xx/8xx/920）：最低 100 股，之后 1 股递增。
# 原实现 cfg.lot_size=100 一刀切，会在科创板/创业板出现「买 100 股」的非法委托。
MIN_BUY_SHARES_BY_BOARD = {"main": 100, "star": 200, "gem": 200, "bse": 100}

# 无涨跌幅限制的品种前缀：这些票不能套用 ±10%/±20%/±30% 涨跌停规则。
#   · N/C 开头 = 上市首日（沪深注册制新股上市前 5 日不设涨跌幅）；
#   · U 开头 = 未盈利上市（科创板/创业板未盈利企业上市首日）；
#   · D = 当日新上市（北交所新股上市首日不设涨跌幅）。
#   · 退 / PT = 退市整理期 / 风险警示，应整体排除出模拟盘（不参与、不可交易）。
NO_LIMIT_PREFIXES = ("N", "C", "U", "D")
EXCLUDE_NAME_PREFIXES = ("退", "PT")

# 新股上市后无涨跌幅限制的天数（注册制）：
#   · 沪深主板注册制新股：上市前 5 个交易日；
#   · 创业板 / 科创板：上市前 5 个交易日；
#   · 北交所：上市首日。
NO_LIMIT_DAYS = 5


def board_of(code: str) -> str:
    """按代码首位判断板块，返回 main/star/gem/bse。"""
    c = str(code or "").strip()
    symbol = c.split(".")[0] if "." in c else c
    suffix = c.rsplit(".", 1)[-1].upper() if "." in c else ""
    if suffix == "BJ" or symbol.startswith(("4", "8", "920")):
        return "bse"
    if symbol.startswith("688") or symbol.startswith("689"):
        return "star"
    if symbol.startswith("300") or symbol.startswith("301"):
        return "gem"
    return "main"


def is_st_stock(name: str) -> bool:
    """ST / *ST 标记识别（名称含 ST 即视为 5% 涨跌停品种）。"""
    n = str(name or "").upper().replace(" ", "")
    return "ST" in n


def is_no_limit_stock(code: str, name: Any = None) -> bool:
    """上市初期无涨跌幅限制的品种：N / C / U / D 开头。

    【V30.5 2026-10-18 修正】A股 N/C/U/D 标记挂在 *名称* 开头，代码仍是纯 6 位数字
    （如 301569.SZ 的名称是「C联亚药业」）。原实现只查代码前缀，导致所有真实
    新股都会被当成「有涨跌幅限制」而套用 ±10/20/30%，在上市首日算出根本不存在的
    涨跌停价。这里同时识别代码前缀（兼容历史伪造数据）与名称前缀（生产真实形态）。
    """
    symbol = str(code or "").strip().split(".")[0].upper()
    if symbol and symbol.startswith(NO_LIMIT_PREFIXES):
        return True
    n = str(name or "").strip().upper().replace(" ", "")
    return bool(n) and n.startswith(NO_LIMIT_PREFIXES)


def is_excluded_name(name: str) -> bool:
    """退市整理期 / PT 类标的：名字以「退」或「PT」开头，模拟盘一律不参与。"""
    n = str(name or "").strip().upper().replace(" ", "")
    return n.startswith(EXCLUDE_NAME_PREFIXES)


def has_no_limit_window(list_date: Any, trade_date: Any, board: str) -> bool:
    """判断该交易日是否处于「无涨跌幅限制」窗口（新股上市初期）。

    list_date / trade_date 均接受 'YYYYMMDD' / 'YYYY-MM-DD' / date / datetime。
    """
    ld = _to_ymd(list_date)
    td = _to_ymd(trade_date)
    if not ld or not td:
        return False
    if td < ld:
        return False
    idx = _trade_day_index_since(ld, td)
    if idx is None:
        # 交易日历不可用（或目标日早于日历覆盖起点）时的保守降级：
        # 用「周一至周五」计数代替自然日差——自然日把周末也算作交易日，
        # 会把新股的 5 日无涨跌幅窗口算短、提前套用涨跌停价（2026-11-18 修复）。
        idx = _weekday_index_since(ld, td)
        if idx is None:
            return False
    if board == "bse":
        return idx <= 0
    return idx < NO_LIMIT_DAYS


_TRADE_CAL_CACHE: Optional[List[str]] = None
_TRADE_CAL_CACHE_AT = 0.0


def _trade_day_index_since(list_date_ymd: str, trade_date_ymd: str) -> Optional[int]:
    """返回「trade_date 相对 list_date 的交易日序号」（list_date 当天记 0）。

    【V30.5 2026-10-18 修正】原实现用自然日差 (d_trade - d_list).days 近似交易日，
    在国庆长假（10-01 ~ 10-07 休市）后上市的新股会被算成「已上市 5 日以上」而
    错误套用涨跌停 —— 实际交易所按 *交易日* 计数，沪深新股上市前 5 个交易日无涨跌幅。
    这里改从 dim_trade_calendar 读取真实开市日序列。

    注意：dim_trade_calendar 只入库到「今天」（sync_trade_calendar 刻意不臆造未来），
    所以当天/未来交易日往往查不到。这里对超出日历覆盖的目标日按「周一至周五」
    前向估算（覆盖国庆/春节等长假会略偏保守，但绝不会把新股的 5 日窗口算短）；
    日历整体不可用时返回 None 交由上层自然日降级。
    """
    global _TRADE_CAL_CACHE, _TRADE_CAL_CACHE_AT
    now_mono = time.monotonic()
    if _TRADE_CAL_CACHE is not None and (now_mono - _TRADE_CAL_CACHE_AT) < 3600.0:
        cal = _TRADE_CAL_CACHE
    else:
        cal = None
        try:
            from data.db_core import get_read_conn

            with get_read_conn(read_only=True) as con:
                try:
                    cal = [
                        str(r[0] or "").strip().replace("-", "")[:8]
                        for r in con.execute(
                            "SELECT REPLACE(CAST(trade_date AS VARCHAR),'-','') FROM dim_trade_calendar "
                            "WHERE is_open IS TRUE ORDER BY 1"
                        ).fetchall()
                    ]
                except Exception:
                    cal = []
                if not cal:
                    # 表缺失/为空时退回「主库实际有行情的交易日序列」。
                    # 这比自然日差可靠得多：daily_data 的日期本身就是真实开市日。
                    cal = [
                        str(r[0] or "").strip().replace("-", "")[:8]
                        for r in con.execute(
                            "SELECT DISTINCT REPLACE(CAST(trade_date AS VARCHAR),'-','') "
                            "FROM daily_data ORDER BY 1"
                        ).fetchall()
                    ]
            cal = [d for d in cal if len(d) == 8 and d.isdigit()]
        except Exception as e:  # noqa: BLE001
            _log.debug("[模拟盘] 读取 dim_trade_calendar 失败（新股窗口按自然日降级）: %s", e)
            cal = None
        _TRADE_CAL_CACHE = cal
        _TRADE_CAL_CACHE_AT = now_mono
    if not cal:
        # 日历表整体不可用（隔离库 / 表未同步）：退回「周一至周五」计数。
        # 比自然日差可靠得多（自然日差会把周末当交易日，指数虚高一倍），
        # 且方向保守：遇长假会高估「已上市天数」，只会让无涨跌幅窗口更长，
        # 绝不会把新股提前按 ±10/20% 判成涨停/跌停。
        return _weekday_index_since(list_date_ymd, trade_date_ymd)
    last_cal = cal[-1]
    if list_date_ymd > last_cal:
        # 上市日在日历覆盖范围之外（尚未上市），窗口不成立
        return None
    try:
        start = cal.index(list_date_ymd)
    except ValueError:
        # 上市日当天休市/日历未覆盖：取之后第一个开市日作为窗口起点
        start = next((i for i, d in enumerate(cal) if d >= list_date_ymd), len(cal))
    if trade_date_ymd in cal:
        end = cal.index(trade_date_ymd)
    elif trade_date_ymd > last_cal:
        # 目标日在未来：日历最后开市日 + 工作日估算
        try:
            d_last = datetime.strptime(last_cal, "%Y%m%d").date()
            d_tar = datetime.strptime(trade_date_ymd, "%Y%m%d").date()
        except ValueError:
            return None
        extra = 0
        cur = d_last
        while cur < d_tar:
            cur += timedelta(days=1)
            if cur.weekday() < 5:
                extra += 1
        end = len(cal) - 1 + extra
    else:
        return None
    if end < start:
        return None
    return end - start


def _weekday_index_since(list_date_ymd: str, trade_date_ymd: str) -> Optional[int]:
    """无交易日历时用「周一至周五」计数，返回 trade_date 相对 list_date 的序号。"""
    try:
        d_list = datetime.strptime(list_date_ymd, "%Y%m%d").date()
        d_tar = datetime.strptime(trade_date_ymd, "%Y%m%d").date()
    except ValueError:
        return None
    if d_tar < d_list:
        return None
    idx = 0
    cur = d_list
    while cur < d_tar:
        cur += timedelta(days=1)
        if cur.weekday() < 5:
            idx += 1
    return idx


def _to_ymd(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, (date, datetime)):
        return v.strftime("%Y%m%d")
    s = str(v).strip().replace("-", "").replace("/", "")
    return s[:8] if len(s) >= 8 and s[:8].isdigit() else ""


def _f(v: Any, default: float = 0.0) -> float:
    """宽松 float 转换；'--' / None / 空串 / '10.5%' 都能处理。"""
    if v is None:
        return default
    if isinstance(v, (int, float)):
        try:
            fv = float(v)
        except (TypeError, ValueError):
            return default
        if fv != fv:  # NaN
            return default
        return fv
    s = str(v).strip().replace("%", "").replace(",", "")
    if s in ("", "--", "-", "None", "nan"):
        return default
    try:
        return float(s)
    except (TypeError, ValueError):
        return default


def parse_signal_row(row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """把扫描引擎输出行归一化为模拟盘信号结构。

    过滤规则（与设计一致）：
      · pool_tier == 'observation' → 拒绝（观察池不买）
      · 执行层级 == 'C' → 拒绝（P4 尾盘快照不完整 / 0% 仓位）
      · 现价 <= 0 → 拒绝
    """
    if not isinstance(row, dict):
        return None
    code = str(row.get("代码") or "").strip()
    if not code:
        return None
    if str(row.get("pool_tier") or "main").strip().lower() == "observation":
        return None
    tier = str(row.get("执行层级") or "").strip().upper()
    if tier == OBS_TIER:
        return None
    pos_hint = str(row.get("建议仓位") or "").strip()
    if pos_hint.startswith("0%"):
        return None
    price = _f(row.get("现价"), 0.0)
    if price <= 0:
        return None
    strat_raw = row.get("战法") or ""
    strategy_ids: List[str] = []
    strategy_names: List[str] = []
    try:
        from core.strategy_id_registry import parse_labeled_atomic_strategies

        for cid, label in parse_labeled_atomic_strategies(strat_raw):
            strategy_ids.append(cid)
            strategy_names.append(label or cid)
    except Exception as e:  # noqa: BLE001
        _log.debug("模拟盘解析原子战法失败 code=%s: %s", code, e)
        strategy_ids = []
        strategy_names = []
    score = _f(row.get("综合分"), 0.0)
    name = str(row.get("名称") or "").strip()
    for ch in ("⭐", "★", "☆", "🌟"):
        name = name.replace(ch, "")
    return {
        "code": code,
        "name": name.strip(),
        "price": price,
        "score": score,
        "strategy_ids": strategy_ids,
        "strategy_names": strategy_names,
        "signal_raw": row,
    }


def sort_key(sig: Dict[str, Any]) -> Tuple[float, float, str]:
    """买入优先级：综合分降序 → 价格降序 → 代码升序（保证可复现）。"""
    return (-float(sig.get("score") or 0.0), -float(sig.get("price") or 0.0), str(sig.get("code")))


def _order_id(prefix: str, trade_date: str, code: str, seq: int) -> str:
    return f"{prefix}{trade_date}{code}{seq:04d}"


def _next_seq(con: Any, trade_date: str, code: str) -> int:
    from core.paper_trading.schema import TABLE_ORDER

    try:
        r = store._row(
            con,
            f"SELECT COUNT(*) AS n FROM {TABLE_ORDER} WHERE trade_date = ? AND code = ?",
            [trade_date, code],
        )
    except Exception:  # noqa: BLE001
        return 1
    return int((r or {}).get("n") or 0) + 1


def _sellable_today(buy_date: str, today: str, *, enforce_t_plus_1: bool) -> bool:
    """T+1 判定：买入日 != 今天即可卖。"""
    if not enforce_t_plus_1:
        return True
    return str(buy_date) != str(today)


def _holding_days(buy_date: str, today: str) -> int:
    """自然日差（UI 展示用；交易日口径在排行榜里另算）。"""
    try:
        b = datetime.strptime(str(buy_date), "%Y%m%d").date()
        t = datetime.strptime(str(today), "%Y%m%d").date()
        return max(0, (t - b).days)
    except Exception:  # noqa: BLE001
        return 0


def _should_force_timeout(buy_date: str, today: str, max_hold_days: Any) -> bool:
    """到期强平判定（**交易日**口径，不是自然日）。

    【P0-3】为什么必须用交易日：max_hold_days=10 的语义是「最多持有 10 个交易日」，
    若用自然日差，国庆/春节长假会把 10 个交易日算成 16+ 天，导致提前强平。

    【保守失败策略】以下情况一律**不强平**（宁可继续持有，也不误卖）：
      - max_hold_days <= 0 或非法 → 该功能未启用
      - 交易日历不可用（_trade_day_index_since 返回 None）→ 无法判断，不冒险

    这是与回测（core/stop_rule_backtest.py）对齐的关键：回测在 T+max_hold 收盘强平，
    模拟盘此前完全没有超期逻辑，导致「只要不碰 ±3%/8% 就无限持有」。
    """
    try:
        mh = int(max_hold_days or 0)
    except (TypeError, ValueError):
        return False
    if mh <= 0:
        return False
    idx = _trade_day_index_since(str(buy_date or ""), str(today or ""))
    if idx is None:
        return False
    return int(idx) >= mh


# ==================== 【2026-11-19 审计修复】成交语义与影子记录 ====================

def _touch_take_fill(price: float, day_high: float, take_px: float) -> Optional[float]:
    """止盈成交价（**限价单语义**）：日内最高价触及止盈线即视为已成交。

    修复的问题（审计发现）：30 秒采样看不见「日内瞬时冲高 +6% 又回落」的常态行情，
    止盈几乎永远拿不到；而向下破位后价格停留在低位、止损每拍都能看见 ——
    「赢的一半被系统性丢掉、亏的一半被系统性留下」。
    这里用报价的 day_high 覆盖采样间隙：
      - 采样价已在线之上 → 按采样价成交（更优）；
      - 仅日内高点触及（采样间隙里的冲高）→ 按止盈线价成交（限价单愿意成交的价）。
    返回 None 表示未触发。
    """
    try:
        if float(take_px) <= 0:
            return None
        if float(price) >= float(take_px) - 1e-9:
            return float(price)
        if float(day_high) > 0 and float(day_high) >= float(take_px) - 1e-9:
            return float(take_px)
    except (TypeError, ValueError):
        return None
    return None


def _touch_stop_fill(price: float, day_low: float, stop_px: float) -> Optional[float]:
    """止损成交价（**条件单语义**）：日内最低价穿越止损线即视为已触发。

      - 采样价已在线之下 → 按采样价成交（穿价/跳空的诚实口径，价格更差）；
      - 仅日内低点穿越（采样间隙穿越后拉回）→ 按止损线价成交。
    返回 None 表示未触发。
    """
    try:
        if float(stop_px) <= 0:
            return None
        if float(price) <= float(stop_px) + 1e-9:
            return float(price)
        if float(day_low) > 0 and float(day_low) <= float(stop_px) + 1e-9:
            return float(stop_px)
    except (TypeError, ValueError):
        return None
    return None


def _intraday_extremes_ok(price: float, pre_close: float, day_high: float, day_low: float) -> bool:
    """日内 high/low 有效性校验（审计补丁A · 洞1：源可能返回昨日/异常极值）。

    合法必要条件（全部满足才采用，否则调用方退回「只用现价」）：
      · 0 < day_low <= price <= day_high（矛盾即无效）；
      · day_high == day_low 时必须等于现价（不等 = 陈旧报价残留，例如昨日的极值）；
      · high/low 相对昨收都在 ±35% 宽容带内（覆盖全板最大涨跌幅并留 buffer）。
    目的：防假止盈/假止损，并防陈旧极值污染 max/min_price_since_buy（MFE 的地基）。
    """
    try:
        p = float(price)
        pc = float(pre_close)
        h = float(day_high)
        l = float(day_low)  # noqa: E741
    except (TypeError, ValueError):
        return False
    if p <= 0 or h <= 0 or l <= 0:
        return False
    if l > p + 1e-9 or h < p - 1e-9:
        return False
    if abs(h - l) < 1e-9 and abs(h - p) > 1e-6:
        return False
    if pc > 0 and (h > pc * 1.35 or l < pc * 0.65):
        return False
    return True


_TIMESTOP_SHADOW_SEEN: set = set()


def _obs_append(path_name: str, rec: Dict[str, Any]) -> None:
    """观测文件 append（best-effort，永不抛出）。"""
    try:
        import json as _json
        import os as _os

        root = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
        path = _os.path.join(root, "data", "runtime", "observability", path_name)
        _os.makedirs(_os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(_json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


def _settle_observability(con: Any, trade_date: str, *, cfg: PaperTradingConfig) -> None:
    """盘后观测落盘（审计补丁A · 洞3 + 条件时间止损影子）。只记录，绝不改变交易行为。

    1) 影子线当日复盘：把 day_line_shadow.jsonl 里今天的触发，对照收盘/最终卖价 →
       回答「这条影子线是不是卖早了」——它的死活判据。
    2) 条件时间止损影子（建议形态）：持有 ≥3 交易日 且 涨幅 < +2% 且 未创买入后新高
       → 记录「本应换仓」事件，用于决定是否恢复该规则。
    """
    try:
        import json as _json
        import os as _os

        root = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
        dl_path = _os.path.join(root, "data", "runtime", "observability", "day_line_shadow.jsonl")
        # ---- 1) 影子线当日复盘 ----
        if _os.path.exists(dl_path):
            positions = {str(p.get("code")): p for p in store.load_positions(con)}
            exits_today = {
                str(r.get("code")): _f(r.get("exec_price"), 0.0)
                for r in store._rows(
                    con,
                    "SELECT code, exec_price FROM paper_order WHERE trade_date = ? AND side = 'SELL'",
                    [trade_date],
                )
            }
            today_lines: List[Dict[str, Any]] = []
            try:
                with open(dl_path, "r", encoding="utf-8") as f:
                    for raw_line in f:
                        raw_line = raw_line.strip()
                        if not raw_line:
                            continue
                        try:
                            rec = _json.loads(raw_line)
                        except Exception:  # noqa: BLE001
                            continue
                        if str(rec.get("trade_date")) == str(trade_date):
                            today_lines.append(rec)
            except Exception:  # noqa: BLE001
                today_lines = []
            for rec in today_lines:
                code = str(rec.get("code") or "")
                line_name = str(rec.get("line") or "")
                trigger_px = _f(rec.get("trigger_px"), 0.0)
                pos = positions.get(code)
                ref_px = _f((pos or {}).get("last_price"), 0.0) if pos else _f(exits_today.get(code), 0.0)
                if trigger_px <= 0 or ref_px <= 0:
                    continue
                # 「卖早了」的直接检验：若按影子线卖出，之后价格是否回到触发价上方（跌幅线）
                # 或跌回触发价下方（涨幅线）。
                if line_name == EXIT_DAY_DROP:
                    recovered = ref_px > trigger_px
                else:
                    recovered = ref_px < trigger_px
                _obs_append("day_line_shadow.jsonl", {
                    "type": "daily_review",
                    "trade_date": str(trade_date),
                    "code": code,
                    "name": str(rec.get("name") or ""),
                    "line": line_name,
                    "trigger_px": round(float(trigger_px), 3),
                    "close_or_exit_px": round(float(ref_px), 3),
                    "delta_vs_trigger_pct": round((ref_px / trigger_px - 1.0) * 100.0, 2),
                    "would_have_missed_recovery": bool(recovered),
                })
        # ---- 2) 条件时间止损影子（只记录，不动仓位）----
        for pos in store.load_positions(con):
            code = str(pos.get("code") or "")
            if not code:
                continue
            key = f"{trade_date}|{code}"
            if key in _TIMESTOP_SHADOW_SEEN:
                continue
            idx = _trade_day_index_since(str(pos.get("buy_date") or ""), str(trade_date))
            if idx is None or int(idx) < 3:
                continue
            buy_raw = _f(pos.get("buy_price_raw"), 0.0)
            last = _f(pos.get("last_price"), 0.0)
            if buy_raw <= 0 or last <= 0:
                continue
            pnl_pct = (last / buy_raw - 1.0) * 100.0
            max_since = _f(pos.get("max_price_since_buy"), 0.0)
            no_new_high = (max_since <= buy_raw * 1.005) if max_since > 0 else True
            if pnl_pct < 2.0 and no_new_high:
                _TIMESTOP_SHADOW_SEEN.add(key)
                if len(_TIMESTOP_SHADOW_SEEN) > 8192:
                    _TIMESTOP_SHADOW_SEEN.clear()
                _obs_append("time_stop_shadow.jsonl", {
                    "type": "would_rotate",
                    "trade_date": str(trade_date),
                    "code": code,
                    "name": str(pos.get("name") or ""),
                    "buy_date": str(pos.get("buy_date") or ""),
                    "held_trading_days": int(idx),
                    "pnl_pct": round(pnl_pct, 2),
                    "max_since_buy": round(max_since, 3),
                    "buy_price_raw": round(buy_raw, 3),
                })
    except Exception as e:  # noqa: BLE001
        _log.debug("[模拟盘] 盘后观测落盘失败（已忽略）: %s", e)


_DAY_SHADOW_SEEN: set = set()


def _record_day_line_shadow(
    *,
    today: str,
    code: str,
    name: str,
    line: str,
    fill_px: float,
    price: float,
    pre_close: float,
    pnl_pct: float,
) -> None:
    """当日跌幅/涨幅线的影子记录（双锚点修复的验证数据，只记录不卖）。

    每票每天每条线最多记一次 → data/runtime/observability/day_line_shadow.jsonl。
    两周后用该账本统计：若执行这两条线会额外卖出多少笔、卖出点的后续表现如何，
    再决定 enforce 或正式删除。
    """
    key = f"{today}|{code}|{line}"
    if key in _DAY_SHADOW_SEEN:
        return
    _DAY_SHADOW_SEEN.add(key)
    if len(_DAY_SHADOW_SEEN) > 8192:
        _DAY_SHADOW_SEEN.clear()
    try:
        import json as _json
        import os as _os

        root = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
        path = _os.path.join(root, "data", "runtime", "observability", "day_line_shadow.jsonl")
        _os.makedirs(_os.path.dirname(path), exist_ok=True)
        rec = {
            "ts": store.now_bj().strftime("%Y-%m-%d %H:%M:%S"),
            "trade_date": str(today),
            "code": str(code),
            "name": str(name or ""),
            "line": str(line),
            "trigger_px": round(float(fill_px), 3),
            "price": round(float(price), 3),
            "pre_close": round(float(pre_close or 0.0), 3),
            "pnl_pct_at_trigger": round(float(pnl_pct), 2),
        }
        with open(path, "a", encoding="utf-8") as f:
            f.write(_json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


def _make_buy_order(
    cfg: PaperTradingConfig,
    sig: Dict[str, Any],
    *,
    seq: int,
    trade_date: str,
    order_ts: str,
    cash_after: float,
    fee: FeeBreakdown,
    shares: int,
    exec_price: float,
) -> Dict[str, Any]:
    return {
        "order_id": _order_id("B", trade_date, sig["code"], seq),
        "client_order_id": f"{ACCOUNT_ID}|{sig['code']}|BUY|{trade_date}|{seq}",
        "side": "BUY",
        "order_ts": order_ts,
        "trade_date": trade_date,
        "pool": "",  # 由 on_signals 填充
        "code": sig["code"],
        "name": sig["name"],
        "strategy_ids": ",".join(sig["strategy_ids"]),
        "strategy_names": ",".join(sig["strategy_names"]),
        "signal_score": float(sig.get("score") or 0.0),
        "entry_phase": str(sig.get("signal_raw", {}).get("entry_phase")
                           or _entry_phase_now(order_ts, sig.get("pool") or "")),
        "exec_price": exec_price,
        "shares": shares,
        "gross_amount": fee.gross_amount,
        "commission": fee.commission,
        "stamp_tax": fee.stamp_tax,
        "transfer_fee": fee.transfer_fee,
        "total_fee": fee.total_fee,
        "cash_delta": fee.cash_delta,
        "buy_price_raw": float(sig["price"]),
        "pnl": None,
        "pnl_pct": None,
        "holding_days": None,
        "exit_reason": None,
        "skip_reason": None,
        "reason_code": "",
        "note": f"cash_after={cash_after:.2f}",
        "rule_version": str(getattr(cfg, "rule_version", "") or ""),
        # 【2026-11-27】建仓侧的出场口径与环境键（二维归因的取数来源；
        # sector/regime 由 _on_signals_tx 在建仓前写入 sig，此处只做透传）
        "exit_mode": ("atr" if getattr(cfg, "use_atr_exit", False) else "legacy"),
        "sector": str(sig.get("sector") or ""),
        "regime_primary": str(sig.get("regime_primary") or ""),
        "regime_sentiment": str(sig.get("regime_sentiment") or ""),
    }


def _make_skip_order(
    sig: Dict[str, Any],
    *,
    seq: int,
    trade_date: str,
    order_ts: str,
    reason: str,
    pool: str,
) -> Dict[str, Any]:
    return {
        "order_id": _order_id("S", trade_date, sig["code"], seq),
        "client_order_id": f"{ACCOUNT_ID}|{sig['code']}|SKIP|{trade_date}|{seq}",
        "side": "SKIP",
        "order_ts": order_ts,
        "trade_date": trade_date,
        "pool": pool,
        "code": sig["code"],
        "name": sig["name"],
        "strategy_ids": ",".join(sig["strategy_ids"]),
        "strategy_names": ",".join(sig["strategy_names"]),
        "signal_score": float(sig.get("score") or 0.0),
        "exec_price": None,
        "shares": 0,
        "gross_amount": 0.0,
        "commission": 0.0,
        "stamp_tax": 0.0,
        "transfer_fee": 0.0,
        "total_fee": 0.0,
        "cash_delta": 0.0,
        "buy_price_raw": float(sig.get("price") or 0.0),
        "pnl": None,
        "pnl_pct": None,
        "holding_days": None,
        "exit_reason": None,
        "skip_reason": reason,
        "note": "",
    }


def _record_skip(con: Any, sig: Dict[str, Any], *, reason: str, pool: str, trade_date: str, order_ts: str) -> None:
    """跳过信号也写流水（可审计），但不写任何 skip 记录以外的副作用。"""
    # 【V32.2 2026-12-02】漏斗计数只在这里累加一次：_record_skip 是**所有**跳过路径的
    # 唯一收口（散布在 _on_signals_tx 里的 20 个分支都走它），在此计数可保证不漏、不重复。
    # 旧实现只打「候选=N 买入=M 跳过=K」一行，看不出到底是红牌拦的、分数拦的，
    # 还是现金不足 —— 排查「为什么今天没买」必须逐只翻流水。
    try:
        _skip_stat_add(pool, trade_date, reason)
    except Exception:  # noqa: BLE001 —— 计数失败绝不影响交易流水
        pass
    try:
        seq = _next_seq(con, trade_date, sig["code"])
        cid = f"{ACCOUNT_ID}|{sig['code']}|SKIP|{trade_date}|{seq}"
        if store.order_exists(con, cid):
            return
        store.insert_order(
            con,
            _make_skip_order(
                sig, seq=seq, trade_date=trade_date, order_ts=order_ts, reason=reason, pool=pool
            ),
        )
    except Exception as e:  # noqa: BLE001
        _log.debug("记录跳过流水失败 code=%s reason=%s: %s", sig.get("code"), reason, e)


# ==================== 【V32.2】跳过漏斗计数（进程内、线程安全、按池按日）====================
# 目的：把「候选 → 各闸门拦截 → 成交」逐级计数打进一行日志，让「今天为什么只买了 2 只」
# 一眼可答，不用逐只翻 order 流水。
# 键为 (pool, trade_date)；每次 on_signals 结束 drain 一次，不跨批累积、不落盘。
_SKIP_STATS: Dict[Tuple[str, str], Dict[str, int]] = {}
_SKIP_STATS_LOCK = threading.Lock()


def _skip_stat_key(reason: str) -> str:
    """把 reason 归一成漏斗层级键：`RED_CARD:P5-03` / `MIN_SCORE:41.2<45.0` → 前缀。"""
    r = str(reason or "").strip() or "UNKNOWN"
    return r.split(":", 1)[0].strip() or "UNKNOWN"


def _skip_stat_add(pool: str, trade_date: str, reason: str) -> None:
    key = (str(pool or "").lower(), str(trade_date or "")[:8])
    src = _skip_stat_key(reason)
    _today = str(trade_date or "")[:8]
    with _SKIP_STATS_LOCK:
        # 只保留当日桶，防止长期运行无界增长（跨日自动换桶）
        for k in [k for k in _SKIP_STATS if k[1] != _today]:
            _SKIP_STATS.pop(k, None)
        bucket = _SKIP_STATS.setdefault(key, {})
        bucket[src] = bucket.get(src, 0) + 1


def _skip_stat_drain(pool: str, trade_date: str) -> Dict[str, int]:
    key = (str(pool or "").lower(), str(trade_date or "")[:8])
    with _SKIP_STATS_LOCK:
        return dict(_SKIP_STATS.pop(key, {}) or {})


def _format_skip_funnel(stats: Dict[str, int], total: int) -> str:
    """把漏斗计数排成「拦截层级[次数]」的单行摘要，按次数降序。"""
    if not stats:
        return "无拦截"
    items = sorted(stats.items(), key=lambda kv: (-kv[1], kv[0]))
    return " ".join(f"{k}[{v}]" for k, v in items) + f" 合计{sum(stats.values())}/{total}"


def compute_shares(
    *,
    cash: float,
    total_asset: float,
    price: float,
    cfg: PaperTradingConfig,
    code: str = "",
) -> Tuple[int, float, bool]:
    """按仓位模式 + 板块买入规则计算可买股数。

    【V30.11 2026-11-04】目标金额由 cfg.position_amount(total_asset) 决定：
      · fixed_amount 模式：固定金额/只（默认 5 万），与总资产脱钩，
        保证 20 只票风险敞口一致 → 按战法横向比较收益才有意义。
      · pct 模式：总资产 × position_pct（向后兼容）。

    返回 (shares, target_amount, cash_limited)；shares=0 表示不可买。
    cash_limited=True 表示「仓位目标够，但现金不够」→ 记 INSUFFICIENT_CASH；
    cash_limited=False 且 shares=0 表示「目标金额不足一手」→ 记 LOT_TOO_SMALL。
    target_amount 不含费用；实际扣款以费用引擎结果为准。
    """
    if price <= 0:
        return 0, 0.0, True
    target = cfg.position_amount(total_asset)
    # 【2026-12-01 U2】fixed_amount 改为净值比例 + 上下限（防净值回撤时现金底线被固定额压穿）：
    # 单票 = clamp(fixed_amount_pct_nav × 当日在册净值, min, max)。逐笔按下单时点净值重算——
    # 任何 -5% 净值事件都会在下一笔下单时立即体现（覆盖同样的风险窗口）。
    # 被动含义：顺周期降杠杆 —— 回撤时仓位自动变小，是主动选择，不是缺陷。
    if bool(getattr(cfg, "fixed_amount_nav_clamp", False)) and str(
        getattr(cfg, "sizing_mode", "fixed_amount") or "fixed_amount"
    ).strip().lower() == "fixed_amount":
        _nav_pct = float(getattr(cfg, "fixed_amount_pct_nav", 0.0167) or 0.0167)
        _nav_lo = float(getattr(cfg, "fixed_amount_min", 40000.0) or 40000.0)
        _nav_hi = float(getattr(cfg, "fixed_amount_max", 60000.0) or 60000.0)
        _nav_ta = max(0.0, float(total_asset or 0.0))
        target = max(_nav_lo, min(_nav_hi, _nav_pct * _nav_ta))
    # 【2026-12-22 P1-6】fixed_amount 与风险预算对齐（取 min）：
    #   单票风险 = 目标金额 × 止损宽度；不得超过 risk_pct_per_trade% × 净值。
    #   旧行为 fixed_amount 完全无视 0.6% 预算（5万×3%≈0.05% NAV，预算大量闲置）；
    #   现在 target = min(target, 风险预算额)，文档口径与执行一致。
    if bool(getattr(cfg, "fixed_amount_risk_cap", False)) and str(
        getattr(cfg, "sizing_mode", "fixed_amount") or "fixed_amount"
    ).strip().lower() == "fixed_amount":
        try:
            _stop_pct = abs(float(cfg.resolve_stop_loss_pct(code))) / 100.0
            _risk_amt = float(getattr(cfg, "risk_pct_per_trade", 0.6)) / 100.0 * max(0.0, float(total_asset or 0.0))
            if _stop_pct > 0.0 and _risk_amt > 0.0:
                target = min(target, _risk_amt / _stop_pct)
        except Exception:  # noqa: BLE001
            pass
    board = board_of(code) if code else "main"
    lot = max(1, int(cfg.lot_size))
    min_buy = int(MIN_BUY_SHARES_BY_BOARD.get(board, lot))
    if board == "main":
        # 主板：100 股整手
        max_by_cash = int(cash // (price * lot)) * lot
        n = int(target // (price * lot)) * lot
        if n <= 0:
            return 0, target, False
        if n > max_by_cash:
            n = max_by_cash
        if n <= 0:
            return 0, target, True
        return n, target, False

    # 创业板 / 科创板：最低 min_buy 股（200），之后 1 股递增；
    # 北交所：最低 100 股，之后 1 股递增。
    n = int(target // price)
    if n < min_buy:
        # 仓位目标都买不起最小数量 -> 不是「现金不够」，是「一手都不到」
        return 0, target, False
    max_by_cash = int(cash // price)
    if n > max_by_cash:
        n = max_by_cash
    if n < min_buy:
        return 0, target, True
    return n, target, False


def _market_value(con: Any) -> float:
    """持仓市值：优先用 last_price，缺失时回退买入价（避免估值跳 0）。"""
    total = 0.0
    for p in store.load_positions(con):
        px = _f(p.get("last_price"), 0.0)
        if px <= 0:
            px = _f(p.get("buy_price_raw"), 0.0)
        total += px * int(p.get("shares") or 0)
    return total


def _total_asset(con: Any, cash: float) -> float:
    return float(cash) + _market_value(con)


def _shrink_to_affordable(shares: int, price: float, cfg: PaperTradingConfig, *, code: str, cash: float) -> int:
    """费用算完后发现现金不够，把股数回缩到「含费用也能买得起」的最大值。

    【V30.4】原实现固定 shares -= 100：主板正确，但创业板/科创板/北交所允许 1 股递增，
    减 100 会把本来能买 260 股的仓位压到 160 股（或者直接砍成 0 误判 INSUFFICIENT_CASH）。
    这里按板块规则回缩：主板按 100 股整手下台阶，其余按 1 股递减。
    """
    n = int(shares)
    if n <= 0 or price <= 0:
        return 0
    board = board_of(code)
    min_buy = int(MIN_BUY_SHARES_BY_BOARD.get(board, 100))
    step = int(cfg.lot_size) if board == "main" else 1
    step = max(1, step)
    while n > 0:
        if board == "main":
            n = (n // step) * step
        if n < min_buy:
            return 0
        fee = compute_fee(
            price=price,
            shares=n,
            side="BUY",
            commission_rate=cfg.commission_rate,
            commission_min=cfg.commission_min,
            stamp_tax_rate=cfg.stamp_tax_rate,
            transfer_fee_rate=cfg.transfer_fee_rate,
        )
        if fee.cash_delta >= -cash:
            return n
        n -= step
    return 0


def _settle_trading_day(con: Any, trade_date: str, *, cfg: PaperTradingConfig, force: bool = False) -> Optional[Dict[str, Any]]:
    """写 / 更新某交易日净值行。已存在且非 force 时跳过（幂等）。"""
    acct = store.load_account(con) or {}
    # 【2026-11-27 实验重启】账户 start_date = 本轮第一天：早于它的净值行一律不写。
    # 背景：实验清空后若在 11-27（周五）结算，会凭空多出一天净值 → 下周一的「第1天」
    # 被算成第2天，cohort_start 也会错记成 11-27。早于首日的结算直接跳过。
    _start = re.sub(r"\D", "", str(acct.get("start_date") or ""))
    if _start and str(trade_date).replace("-", "") < _start:
        _log.info(
            "[模拟盘] 跳过 %s 结算：早于本轮实验首日 %s", trade_date, _start
        )
        return None
    cash = _f(acct.get("cash"), 0.0)
    mv = _market_value(con)
    total = cash + mv
    prev = store.latest_equity(con)
    if prev and str(prev.get("trade_date")) == str(trade_date) and not force:
        return prev
    if prev and str(prev.get("trade_date")) > str(trade_date):
        # 更晚的净值已存在，禁止回写历史
        return prev
    prev_total = _f(prev.get("total_asset"), 0.0) if prev else float(acct.get("initial_capital") or 0.0)
    init_cap = float(acct.get("initial_capital") or 0.0)
    # 【审计修复 2026-11-20 · 结算口径 = TWR】注资/撤资不是收益：
    #   r_t = (NAV_t − flow_t)/NAV_{t−1} − 1；cum 为链式复利；口径钉死在 core/paper_trading/twr.py。
    # 修复前 daily_pct 把 11-18 的 200 万注资算成 +207.9% 伪收益、cum 用 300 万口径 −1.23%——两条都错。
    try:
        from core.paper_trading import twr as _twr
        _flows = _twr.net_flows_by_date(store.load_capital_events(con))
    except Exception as e:  # noqa: BLE001
        _log.warning("结算读取资金事件失败（按 0 flow 结算）: %s", e)
        _flows = {}
    _td_norm = str(trade_date).replace("-", "")
    flow_t = float(_flows.get(_td_norm, 0.0))
    daily_pnl = total - prev_total - flow_t
    daily_pct = (daily_pnl / prev_total) if prev_total > 0 else 0.0
    cum_pnl = total - init_cap - sum(float(v) for k, v in _flows.items() if str(k) <= _td_norm)
    try:
        from core.paper_trading import twr as _twr2
        # 【2026-12-22 审计修复】base_capital=init_cap：累计收益率从本金起算、含首日收益。
        # 旧写法（base 不传）首行 cum 恒为 0 → 第 2 天 cum_return 退化为当日收益、
        # 且首日收益被永久吞掉，与 cum_pnl 口径不一致。
        _series = _twr2.compute_twr(
            list(reversed(store.load_equity_series(con, limit=10000))),
            _flows,
            base_capital=init_cap,
        ) if prev else []
        _prev_cum = float(_series[-1]["cum"]) if _series else 0.0
    except Exception:  # noqa: BLE001
        _prev_cum = 0.0
    cum_ret = (1.0 + _prev_cum) * (1.0 + daily_pct) - 1.0
    # 回撤：相对历史峰值总资产（含当日；新高日回撤恒为 0，且不允许正值）
    peak = init_cap
    for row in store.load_equity_series(con, limit=10000):
        ta = _f(row.get("total_asset"), 0.0)
        if ta > peak:
            peak = ta
    if total > peak:
        peak = total
    drawdown = min(0.0, (total / peak) - 1.0) if peak > 0 else 0.0
    pos_n = store.count_positions(con)
    day_trades = 0
    day_fee = 0.0
    try:
        from core.paper_trading.schema import TABLE_ORDER

        r = store._row(
            con,
            f"SELECT COUNT(*) AS n, COALESCE(SUM(total_fee), 0) AS fee FROM {TABLE_ORDER} "
            f"WHERE trade_date = ? AND side IN ('BUY','SELL')",
            [trade_date],
        )
        day_trades = int((r or {}).get("n") or 0)
        day_fee = float((r or {}).get("fee") or 0.0)
    except Exception as e:  # noqa: BLE001
        _log.debug("统计当日成交/费用失败: %s", e)
    row = {
        "trade_date": trade_date,
        "cash": cash,
        "market_value": mv,
        "total_asset": total,
        "daily_pnl": daily_pnl,
        "daily_pnl_pct": daily_pct,
        "cum_pnl": cum_pnl,
        "cum_return": cum_ret,
        "drawdown_pct": drawdown,
        "position_count": pos_n,
        "trade_count": day_trades,
        "total_fee": day_fee,
        # 【2026-11-27】资金利用率 + 组合热度（每日落库）：
        #   cash_pct 长期偏高 = 策略"空转"，期望值再高也没用；
        #   risk_heat_pct 长期超预算 = 组合已超载，任何一次同步下跌都会击穿单日熔断。
        "cash_pct": (cash / total * 100.0) if total > 0 else 0.0,
        "risk_heat_pct": 0.0,   # 下面立刻按当前持仓算
        "exit_mode": "atr" if getattr(cfg, "use_atr_exit", False) else "legacy",
    }
    try:
        from core.paper_trading import risk_gate as _rg

        _heat = _rg.portfolio_heat(store.load_positions(con))
        row["risk_heat_pct"] = (_heat / total * 100.0) if total > 0 else 0.0
    except Exception as e:  # noqa: BLE001
        _log.debug("组合热度统计失败（记 0）: %s", e)
    # 【2026-11-19 审计补丁A】规则版本戳 + 该版本 cohort 起始日（报表按版本切分依赖这两列）
    _rv = str(getattr(cfg, "rule_version", "") or "")
    _cohort_start = str(trade_date)
    try:
        from core.paper_trading.schema import TABLE_EQUITY as _TE

        _r = store._row(
            con,
            f"SELECT MIN(trade_date) AS d FROM {_TE} WHERE account_id = ? AND rule_version = ?",
            [store.ACCOUNT_ID, _rv],
        )
        if _r and _r.get("d"):
            _cohort_start = str(_r.get("d"))
    except Exception:  # noqa: BLE001
        pass
    row["rule_version"] = _rv
    row["cohort_start"] = _cohort_start
    # 【2026-11-19 审计补丁B·B1】补录已知历史资金事件（幂等；TWR 的唯一 flow 来源）
    try:
        store.ensure_known_capital_events(con)
    except Exception:  # noqa: BLE001
        pass
    # 【2026-12-22 P0-3】基准对比：结算前用只读连接算好当日基准，直接写进行。
    # 注意：绝不能把 index_daily 查询跑在写连接上——表缺失会令整条写事务 aborted。
    try:
        from data.db_core import get_read_conn
        from core.paper_trading import benchmark as _bm
        with get_read_conn(read_only=True) as _rcon:
            _bv = _bm.values_for_date(_rcon, trade_date)
        row["bench_close"] = _bv.get("bench_close")
        row["bench_return"] = _bv.get("bench_return")
        row["bench2_close"] = _bv.get("bench2_close")
        row["bench2_return"] = _bv.get("bench2_return")
        if _bv.get("bench_return") is not None:
            row["excess_return"] = float(daily_pct) - float(_bv["bench_return"])
        if _bv.get("bench2_return") is not None:
            row["excess2_return"] = float(daily_pct) - float(_bv["bench2_return"])
    except Exception as e:  # noqa: BLE001
        _log.debug("[模拟盘] 基准取值失败（不影响结算）: %s", e)
    store.insert_or_update_equity(con, row)
    idx = int(acct.get("trading_day_index") or 0)
    if not prev or str(prev.get("trade_date")) < str(trade_date):
        idx += 1
    store.update_account(
        con,
        cash=cash,
        trading_day_index=idx,
        last_equity_date=trade_date,
        status=("COHORT_CLOSED" if idx >= int(cfg.cohort_days) else None),
    )
    # 【2026-11-19 审计补丁A】盘后观测：影子线复盘 + 条件时间止损影子（只记录，不影响交易）
    _settle_observability(con, trade_date, cfg=cfg)
    return row


# ==================== 停机缺口净值回填（P1-7/8，2026-11-14）====================

def _close_on_or_before(con: Any, ts_code: str, yyyymmdd: str) -> Optional[float]:
    """取某票在指定日之前（含）最近一个收盘价；daily_data 两种日期格式都兼容。"""
    try:
        d1 = f"{yyyymmdd[:4]}-{yyyymmdd[4:6]}-{yyyymmdd[6:8]}"
        r = con.execute(
            "SELECT close FROM daily_data WHERE ts_code = ? "
            "AND CAST(trade_date AS VARCHAR) <= ? "
            "ORDER BY CAST(trade_date AS VARCHAR) DESC LIMIT 1",
            [ts_code, d1],
        ).fetchone()
        if r and r[0] is not None:
            v = _f(r[0], 0.0)
            return v if v > 0 else None
    except Exception as e:  # noqa: BLE001
        _log.debug("[模拟盘][回填] 收盘价查询失败 %s %s: %s", ts_code, yyyymmdd, e)
    return None


def _backfill_equity_gap_impl(
    con: Any,
    *,
    cfg: Optional[PaperTradingConfig] = None,
    max_days: int = 30,
) -> Dict[str, Any]:
    """停机导致 15:05±90min 结算窗口错过后，按历史收盘补写缺口交易日净值（幂等）。

    【背景 2026-11-14】上线审计发现 paper_equity_daily 在 11-09~11-13 断链：
    daemon 只在 15:05±90min 的 catchup 窗口内补跑结算，若那段时间整机停机
    （如 11-10 直到 20:16 才有第一条作业记录），当天的净值行就永久丢失 ——
    净值序列出现空洞，归因/回撤连续性受损。

    【口径】只补「现金流不变」的缺口：
      · 缺口内存在任何 BUY/SELL 成交 → 不补（现金变动无法还原）；
      · 市值用 daily_data 当日（或最近可得）收盘价；全部取不到时退到买入价，
        并在日志明示使用了近似价；
      · 只补 daily_data 里真实存在的交易日，不编造日期。
    """
    c = cfg or load_config()
    out: Dict[str, Any] = {"ok": True, "filled": 0, "dates": []}
    acct = store.load_account(con) or {}
    if not acct:
        return out
    prev = store.latest_equity(con)
    if not prev:
        return out
    last_date = re.sub(r"\D", "", str(prev.get("trade_date") or ""))
    # 本轮实验首日之前不补净值（同 _settle_trading_day 的重启守卫）
    _start = re.sub(r"\D", "", str(acct.get("start_date") or ""))
    if _start and last_date < _start:
        last_date = _start
    today = store.today_yyyymmdd()
    if not last_date or last_date >= today:
        return out

    # 缺口内不允许有成交（现金无法还原，宁可不补）
    try:
        mx = store._row(
            con,
            "SELECT MAX(CAST(trade_date AS VARCHAR)) AS d FROM paper_order "
            "WHERE side IN ('BUY','SELL')",
        )
        mx_d = re.sub(r"\D", "", str((mx or {}).get("d") or ""))
        if mx_d and last_date < mx_d < today:
            out["ok"] = False
            out["reason"] = f"缺口内存在成交({mx_d})，不自动补净值"
            _log.warning("[模拟盘][回填] 跳过：%s", out["reason"])
            return out
    except Exception as e:  # noqa: BLE001
        _log.debug("[模拟盘][回填] 缺口成交流水检查失败(继续): %s", e)

    # 候选交易日来自 daily_data（本地、离线）
    try:
        rows = con.execute(
            "SELECT DISTINCT CAST(trade_date AS VARCHAR) AS d FROM daily_data "
            "ORDER BY d DESC LIMIT 400"
        ).fetchall()
    except Exception as e:  # noqa: BLE001
        out["ok"] = False
        out["reason"] = f"读取交易日失败: {e}"
        return out
    dates: List[str] = []
    for (d,) in rows:
        dg = re.sub(r"\D", "", str(d or ""))
        if len(dg) == 8 and last_date < dg < today:
            dates.append(dg)
    dates = sorted(set(dates))[-int(max_days):]
    if not dates:
        return out

    positions = store.load_positions(con)
    cash = _f(acct.get("cash"), 0.0)
    init_cap = float(acct.get("initial_capital") or 0.0)
    peak = init_cap
    for row in store.load_equity_series(con, limit=10000):
        peak = max(peak, _f(row.get("total_asset"), 0.0))
    prev_total = _f(prev.get("total_asset"), 0.0) or init_cap
    approx_used = False
    # 【审计修复 2026-11-20 · 结算口径=TWR】回填路径同样按 flow 调整：注资不是收益
    try:
        from core.paper_trading import twr as _twr3
        _flows_rebuild = _twr3.net_flows_by_date(store.load_capital_events(con))
    except Exception:  # noqa: BLE001
        _flows_rebuild = {}
    _cum_chain = 0.0
    _flow_cum = 0.0
    # 【2026-12-22 审计修复】回填链的起点必须是「已有净值序列的累计值」（含首日收益），
    # 否则缺口回填后累计收益同样从 0 起算、丢掉此前收益。
    try:
        from core.paper_trading import twr as _twr_seed
        _existing = list(reversed(store.load_equity_series(con, limit=10000)))
        if _existing:
            _seed_series = _twr_seed.compute_twr(_existing, _flows_rebuild, base_capital=init_cap)
            _cum_chain = float(_seed_series[-1]["cum"]) if _seed_series else 0.0
            prev_total = _f(prev.get("total_asset"), 0.0) or init_cap
            peak = max(peak, _f(_existing[-1].get("total_asset"), 0.0))
    except Exception:  # noqa: BLE001
        pass

    for d in dates:
        mv = 0.0
        for p in positions:
            code = str(p.get("code") or "")
            shares = int(_f(p.get("shares"), 0))
            if not code or shares <= 0:
                continue
            px = _close_on_or_before(con, code, d)
            if px is None:
                px = _f(p.get("buy_price_exec"), 0.0)
                approx_used = True
            mv += px * shares
        total = cash + mv
        flow_d = float(_flows_rebuild.get(str(d).replace("-", ""), 0.0))
        _flow_cum += flow_d
        daily_pnl = total - prev_total - flow_d
        daily_pct = (daily_pnl / prev_total) if prev_total > 0 else 0.0
        cum_pnl = total - init_cap - _flow_cum
        _cum_chain = (1.0 + _cum_chain) * (1.0 + daily_pct) - 1.0
        cum_ret = _cum_chain
        if total > peak:
            peak = total
        drawdown = min(0.0, (total / peak) - 1.0) if peak > 0 else 0.0
        store.insert_or_update_equity(con, {
            "trade_date": d,
            "cash": cash,
            "market_value": mv,
            "total_asset": total,
            "daily_pnl": daily_pnl,
            "daily_pnl_pct": daily_pct,
            "cum_pnl": cum_pnl,
            "cum_return": cum_ret,
            "drawdown_pct": drawdown,
            "position_count": len(positions),
            "trade_count": 0,
            "total_fee": 0.0,
        })
        peak = max(peak, total)
        prev_total = total
        out["filled"] += 1
        out["dates"].append(d)

    try:
        idx = int(acct.get("trading_day_index") or 0) + out["filled"]
        store.update_account(
            con,
            cash=cash,
            trading_day_index=idx,
            last_equity_date=dates[-1],
            status=("COHORT_CLOSED" if idx >= int(c.cohort_days) else None),
        )
    except Exception as e:  # noqa: BLE001
        _log.debug("[模拟盘][回填] 账户进度更新失败(净值行已补): %s", e)

    _log.warning(
        "[模拟盘][回填] 停机缺口净值补写 %d 天（%s ~ %s）%s",
        out["filled"],
        dates[0],
        dates[-1],
        "；部分收盘价缺失，已退用买入价近似" if approx_used else "",
    )
    return out


@store.write_transaction
def backfill_equity_gap(con, *, cfg: Optional[PaperTradingConfig] = None, max_days: int = 30) -> Dict[str, Any]:
    """开写连接执行缺口回填（幂等；无缺口时不写任何行）。"""
    try:
        return _backfill_equity_gap_impl(con, cfg=cfg, max_days=max_days)
    except Exception as e:  # noqa: BLE001
        _log.warning("[模拟盘][回填] 异常（已吞）: %s", e)
        return {"ok": False, "filled": 0, "reason": str(e)[:300]}


# ==================== 对外 API：买入 ====================

_LOT_META_CACHE: Optional[Dict[str, str]] = None
_LOT_META_CACHE_AT = 0.0

_PREV_CLOSE_CACHE: Dict[str, Tuple[str, float]] = {}
_PREV_CLOSE_CACHE_AT = 0.0


_PREV_CLOSE_KEYS = ("昨收", "昨收价", "pre_close", "prev_close", "preClose", "前收盘", "昨收盘")


def _resolve_pre_close(sig: Dict[str, Any], trade_date: str) -> float:
    """取信号票「上一交易日收盘价」，用于涨停/跌停封板判定。

    【V30.5 2026-10-18 修正】生产买入链原来只读 signal_raw['昨收']，
    但 pipeline / P3 / P4 的输出行里从来没有中文 '昨收' 键（有的是 pre_close、
    以及涨幅/今开等派生字段），于是 prev_close 恒为 0，涨停封板买入过滤在生产中
    实际从未生效 —— 涨停板买不到的票被当成可成交建仓，直接污染模拟胜率。
    这里改成三级回退：
      ① 信号行内任一别名（昨收 / 昨收价 / pre_close / 前收盘 …）；
      ② daily_data 里该票 trade_date 之前最近一个交易日记录的 pre_close；
      ③ 仍拿不到则返回 0，调用方按「不做涨跌停过滤」处理（不阻塞买入）。
    """
    global _PREV_CLOSE_CACHE, _PREV_CLOSE_CACHE_AT
    raw = sig.get("signal_raw") or {}
    if isinstance(raw, dict):
        for key in _PREV_CLOSE_KEYS:
            v = raw.get(key)
            if v is None:
                continue
            fv = _f(v, 0.0)
            if fv > 0:
                return fv
    code = str(sig.get("code") or "").strip()
    if not code:
        return 0.0
    now_mono = time.monotonic()
    if (now_mono - _PREV_CLOSE_CACHE_AT) >= 300.0:
        _PREV_CLOSE_CACHE = {}
        _PREV_CLOSE_CACHE_AT = now_mono
    hit = _PREV_CLOSE_CACHE.get(code)
    if hit and hit[0] == trade_date:
        return float(hit[1])
    out = 0.0
    try:
        from data.db_core import get_read_conn

        with get_read_conn(read_only=True) as con:
            row = con.execute(
                "SELECT pre_close, close FROM daily_data WHERE CAST(ts_code AS VARCHAR)=? "
                "AND REPLACE(CAST(trade_date AS VARCHAR),'-','')<? "
                "ORDER BY REPLACE(CAST(trade_date AS VARCHAR),'-','') DESC LIMIT 1",
                [code, trade_date],
            ).fetchone()
        if row is not None:
            out = _f(row[0], 0.0) or _f(row[1], 0.0)
    except Exception as e:  # noqa: BLE001
        _log.debug("[模拟盘] 查 prev_close 失败 code=%s: %s", code, e)
        out = 0.0
    _PREV_CLOSE_CACHE[code] = (trade_date, out)
    return out


def _load_lot_meta_map() -> Dict[str, str]:
    """code -> list_date（来自 stock_basic），用于新股无涨跌幅窗口判定。

    缓存 1 小时：DuckDB 单写者约束下，扫描期批量读一次就够。
    读不到就返回空 dict（降级为「按常规涨跌停处理」，不阻塞买入）。
    """
    global _LOT_META_CACHE, _LOT_META_CACHE_AT
    now_mono = time.monotonic()
    if _LOT_META_CACHE is not None and (now_mono - _LOT_META_CACHE_AT) < 3600.0:
        return _LOT_META_CACHE
    out: Dict[str, str] = {}
    try:
        from data.db_core import get_read_conn

        with get_read_conn(read_only=True) as con:
            if con is None:
                raise RuntimeError("只读连接不可用（单例/直连均失败）")
            cur = con.execute("SELECT ts_code, list_date FROM stock_basic").fetchall()
        for r in cur or []:
            c = str(r[0] or "").strip()
            ld = str(r[1] or "").strip().replace("-", "")[:8]
            if c and len(ld) == 8 and ld.isdigit():
                out[c] = ld
    except Exception as e:  # noqa: BLE001
        _log.debug("[模拟盘] 读取 stock_basic.list_date 失败（按常规涨跌停处理）: %s", e)
        out = {}
    _LOT_META_CACHE = out
    _LOT_META_CACHE_AT = now_mono
    return out


# ==================== 【2026-11-27】ATR 阶梯出场：买入侧数据 ====================

def _load_atr_bars(con: Any, codes: List[str], asof_ymd: str, *, need_bars: int = 60) -> Dict[str, Dict[str, List[float]]]:
    """批量取每只票「买入日之前」的 OHLC 历史（升序），供 ATR / 结构位计算。

    【为什么必须用独立只读连接】
    事务内若某条 SQL 失败，整个 write_transaction 会被置为 aborted，
    下一句必然抛 "Current transaction is aborted" —— 这是 2026-11-19 已经踩过的坑
    （_load_ma_map 的修复）。取数失败最多丢「ATR 出场」，绝不能污染买卖事务。

    asof_ymd：买入日（YYYYMMDD）；只取 trade_date < asof 的 bar，防前视。
    """
    bare = [str(c).split(".")[0] for c in codes if str(c)]
    uniq = sorted({b for b in bare if b})
    if not uniq:
        return {}
    try:
        from data.db_core import get_read_conn

        with get_read_conn(read_only=True) as rcon:
            has_tbl = rcon.execute(
                "SELECT 1 FROM information_schema.tables WHERE table_name = 'daily_data' LIMIT 1"
            ).fetchone()
            if not has_tbl:
                return {}
            ph = ",".join(["?"] * len(uniq))
            rows = rcon.execute(
                "SELECT code6, trade_date, open, high, low, close FROM ("
                "  SELECT regexp_replace(CAST(ts_code AS VARCHAR), '\\.?[A-Z]+$', '') AS code6,"
                "         REPLACE(CAST(trade_date AS VARCHAR), '-', '') AS trade_date,"
                "         open, high, low, close,"
                "         ROW_NUMBER() OVER (PARTITION BY regexp_replace(CAST(ts_code AS VARCHAR), '\\.?[A-Z]+$', '')"
                "                        ORDER BY REPLACE(CAST(trade_date AS VARCHAR), '-', '') DESC) rn"
                "  FROM daily_data"
                f"  WHERE regexp_replace(CAST(ts_code AS VARCHAR), '\\.?[A-Z]+$', '') IN ({ph})"
                "    AND REPLACE(CAST(trade_date AS VARCHAR), '-', '') < ?"
                ") t WHERE rn <= ? ORDER BY code6, trade_date ASC",
                [*uniq, str(asof_ymd), int(max(need_bars, 20))],
            ).fetchall()
    except Exception as e:  # noqa: BLE001
        _log.warning("[模拟盘][atr] 读取历史 K 线失败（本批 ATR 出场降级为固定止损）: %s", e)
        return {}
    out: Dict[str, Dict[str, List[float]]] = {}
    for r in rows or []:
        c6 = str(r[0] or "")
        if not c6:
            continue
        bucket = out.setdefault(c6, {"highs": [], "lows": [], "closes": []})
        bucket["highs"].append(_f(r[3], 0.0))
        bucket["lows"].append(_f(r[4], 0.0))
        bucket["closes"].append(_f(r[5], 0.0))
    # 归一化到「裸代码」键（调用方传什么格式都能命中）
    return out


def _emit_atr_stop_shadow(code: str, exec_price: float, atr_abs: float,
                          struct_pct: float, cfg: PaperTradingConfig,
                          trade_date: str = "", source: str = "") -> None:
    """q5a: ATR 止损宽度 1.2→1.8 影子 A/B；只对照并记录，不写入任何 live 出场字段。"""
    try:
        mode = str(getattr(cfg, "atr_k_stop_shadow_mode", "shadow") or "shadow").strip().lower()
        if mode == "off" or exec_price <= 0 or atr_abs <= 0:
            return
        from core.paper_trading import exit_rules_v3 as _x3
        k_shadow = float(getattr(cfg, "atr_k_stop_shadow", 1.8) or 1.8)
        live_plan = _x3.plan_entry(
            entry_price=exec_price, shares=1, atr_abs=atr_abs,
            structural_dist_pct=struct_pct, k_atr=float(cfg.atr_k_stop),
            stop_cap_ratio=float(cfg.stop_cap_ratio),
            stop_cap_atr_mult=float(getattr(cfg, "stop_cap_atr_mult", 0.0)),
            leg1_r=float(cfg.leg1_r), leg2_r=float(cfg.leg2_r),
            breakeven_fee_pct=float(cfg.breakeven_fee_ratio),
        )
        shadow_plan = _x3.plan_entry(
            entry_price=exec_price, shares=1, atr_abs=atr_abs,
            structural_dist_pct=struct_pct, k_atr=k_shadow,
            stop_cap_ratio=float(cfg.stop_cap_ratio),
            stop_cap_atr_mult=float(getattr(cfg, "stop_cap_atr_mult", 0.0)),
            leg1_r=float(cfg.leg1_r), leg2_r=float(cfg.leg2_r),
            breakeven_fee_pct=float(cfg.breakeven_fee_ratio),
        )
        if live_plan is None or shadow_plan is None:
            return
        from core.observation import decision_ledger as _dl
        _dl.emit("atr_stop_shadow", code=str(code)[:6],
                 signal_uid=_dl.signal_uid(trade_date, source or "atr", code),
                 source=source or "atr", live_k=float(cfg.atr_k_stop), shadow_k=k_shadow,
                 live_stop_pct=round(float(live_plan.width_pct), 4),
                 shadow_stop_pct=round(float(shadow_plan.width_pct), 4),
                 live_stop_px=round(float(live_plan.stop_px), 4),
                 shadow_stop_px=round(float(shadow_plan.stop_px), 4),
                 shadow_only=True)
    except Exception:
        pass


def _build_exit_plan(
    sig: Dict[str, Any],
    code: str,
    exec_price: float,
    shares: int,
    bars: Optional[Dict[str, List[float]]],
    cfg: PaperTradingConfig,
) -> Optional[Dict[str, Any]]:
    """按 ATR 阶梯构造出场计划；返回可直接写入持仓行的 dict，失败返回 None。

    失败（历史不足 / ATR 为 0 / 宽度异常）→ None，调用方此次**不建仓**。
    fail-closed 的理由：没有可靠的止损宽度就没有仓位规模公式，
    用固定 5 万硬上等于把这一笔的风险交给运气。
    """
    from core.paper_trading import exit_rules_v3 as _x3

    if not bars:
        return None
    highs = list(bars.get("highs") or [])
    lows = list(bars.get("lows") or [])
    closes = list(bars.get("closes") or [])
    need = max(int(cfg.atr_min_bars), int(cfg.atr_period) + 1, 22)
    if len(closes) < need:
        return None
    asof = len(closes)
    atr_abs = _x3.atr_for_entry(highs, lows, closes, asof_counter=asof, period=int(cfg.atr_period))
    if atr_abs <= 0:
        return None
    struct_pct = _x3.structural_pct_for_entry(
        exec_price, highs, lows, closes, asof_counter=asof
    )
    plan = _x3.plan_entry(
        entry_price=exec_price,
        shares=int(shares),
        atr_abs=atr_abs,
        structural_dist_pct=struct_pct,
        k_atr=float(cfg.atr_k_stop),
        stop_cap_ratio=float(cfg.stop_cap_ratio),
        stop_cap_atr_mult=float(getattr(cfg, "stop_cap_atr_mult", 0.0)),
        leg1_r=float(cfg.leg1_r),
        leg2_r=float(cfg.leg2_r),
        breakeven_fee_pct=float(cfg.breakeven_fee_ratio),
    )
    if plan is None:
        return None
    _emit_atr_stop_shadow(code, exec_price, atr_abs, struct_pct, cfg,
                          trade_date=str(sig.get("trade_date") or ""), source="build_exit_plan")
    if plan.width_pct < float(cfg.min_stop_width_ratio):
        return None
    return {
        "exit_mode": "atr",
        "stop_width_pct": plan.width_pct,
        "atr_abs": plan.atr_abs,
        "atr_pct": plan.atr_pct,
        "raw_width_pct": plan.raw_width_pct,
        "stop_capped": plan.capped,
        "leg1_price": plan.leg1_px,
        "leg2_price": plan.leg2_px,
        "leg1_shares": plan.leg1_shares,
        "leg2_shares": plan.leg2_shares,
        "breakeven_price": plan.breakeven_px,
        "leg1_done": False,
        "leg2_done": False,
        "stop_loss_price": plan.stop_px,
        # ATR 模式下没有「固定止盈价」：take_profit_price 只作为第一腿触发价的镜像，
        # 保留它让老 UI / 报表不至于显示 0（真正的分批价在 leg1_price / leg2_price）。
        "take_profit_price": plan.leg1_px,
        "risk_amount": float(plan.width_pct) * float(exec_price) * int(shares),
    }


def _atr_sizing_shares(
    *,
    exec_price: float,
    bars: Optional[Dict[str, List[float]]],
    cfg: PaperTradingConfig,
    total_asset: float,
    slot_amount: float,
    cash: float,
    code: str,
) -> Tuple[int, Optional[Dict[str, Any]]]:
    """风险预算股数 + 出场计划（两步耦合，必须一起算）。

    返回 (shares, plan)。plan 为 None 时 shares 仍是「按 ATR 算不出来时的保守股数」，
    调用方据 plan is None 决定是否放弃建仓。

    为什么必须先算宽度再算股数：
      股数 = 风险预算 / (价格 × 宽度)。宽度来自 ATR（外部数据），
      所以「先定 5 万再定止损」在数学上不可能让每笔风险相等。
    """
    from core.paper_trading import exit_rules_v3 as _x3

    if not bars:
        return 0, None
    highs = list(bars.get("highs") or [])
    lows = list(bars.get("lows") or [])
    closes = list(bars.get("closes") or [])
    need = max(int(cfg.atr_min_bars), int(cfg.atr_period) + 1, 22)
    if len(closes) < need or exec_price <= 0:
        return 0, None
    asof = len(closes)
    atr_abs = _x3.atr_for_entry(highs, lows, closes, asof_counter=asof, period=int(cfg.atr_period))
    if atr_abs <= 0:
        return 0, None
    struct_pct = _x3.structural_pct_for_entry(exec_price, highs, lows, closes, asof_counter=asof)
    raw_w = max(float(cfg.atr_k_stop) * (atr_abs / exec_price), max(struct_pct, 0.0))
    if raw_w <= 0:
        return 0, None
    # 【2026-12-24】ATR 自适应封顶：上限 = max(stop_cap_ratio, k×ATR%)，与 plan_entry 同口径
    _ap = (atr_abs / exec_price) if exec_price > 0 else 0.0
    cap = float(cfg.stop_cap_ratio)
    _atr_cap = float(getattr(cfg, "stop_cap_atr_mult", 0.0) or 0.0)
    if _atr_cap > 0 and _ap > 0:
        cap = max(cap, _atr_cap * _ap)
    width = min(raw_w, cap) if cap > 0 else raw_w
    if width < float(cfg.min_stop_width_ratio):
        return 0, None

    board = board_of(code)
    lot = max(1, int(cfg.lot_size)) if board == "main" else 1
    min_buy = int(MIN_BUY_SHARES_BY_BOARD.get(board, lot))

    # ① 标准槽位（保证战法横向可比）
    slot_shares = int(max(slot_amount, 0.0) // exec_price)
    # ③ 单票市值上限
    cap_shares = int(total_asset * float(cfg.max_position_pct) / 100.0 // exec_price)
    # ④ 现金
    cash_shares = int(max(cash, 0.0) // exec_price)

    # 【P0-4 2026-11-30】股数口径由 sizing_mode 决定，出场计划两口径共用：
    #   fixed_amount = 固定槽位（每只 5 万）：股数只受 槽位/市值上限/现金 约束；
    #   risk_budget  = 再叠加单笔风险预算（ATR v3 原口径）。
    _sizing = str(getattr(cfg, "sizing_mode", "fixed_amount") or "fixed_amount").strip().lower()
    if _sizing == "risk_budget":
        # ② 单笔风险上限（保证风险预算）
        risk_shares = _x3.risk_budget_shares(
            equity=total_asset, entry_price=exec_price, width_pct=width,
            risk_pct=float(cfg.risk_pct_per_trade),
            max_position_pct=100.0,   # 市值上限单独算，避免两个上限互相掩盖
            lot=lot,
        )
        n = min(slot_shares, risk_shares, cap_shares, cash_shares)
    else:
        n = min(slot_shares, cap_shares, cash_shares)
    if board == "main":
        n = (n // lot) * lot
    if n < min_buy:
        return 0, None
    plan = _x3.plan_entry(
        entry_price=exec_price, shares=int(n), atr_abs=atr_abs,
        structural_dist_pct=struct_pct,
        k_atr=float(cfg.atr_k_stop), stop_cap_ratio=float(cfg.stop_cap_ratio),
        stop_cap_atr_mult=float(getattr(cfg, "stop_cap_atr_mult", 0.0)),
        leg1_r=float(cfg.leg1_r), leg2_r=float(cfg.leg2_r),
        breakeven_fee_pct=float(cfg.breakeven_fee_ratio),
    )
    if plan is None:
        return 0, None
    _emit_atr_stop_shadow(code, exec_price, atr_abs, struct_pct, cfg, source="atr_sizing_shares")
    return int(n), {
        "exit_mode": "atr",
        "stop_width_pct": plan.width_pct,
        "atr_abs": plan.atr_abs,
        "atr_pct": plan.atr_pct,
        "raw_width_pct": plan.raw_width_pct,
        "stop_capped": plan.capped,
        "leg1_price": plan.leg1_px,
        "leg2_price": plan.leg2_px,
        "leg1_shares": plan.leg1_shares,
        "leg2_shares": plan.leg2_shares,
        "breakeven_price": plan.breakeven_px,
        "leg1_done": False,
        "leg2_done": False,
        "stop_loss_price": plan.stop_px,
        "take_profit_price": plan.leg1_px,
        "risk_amount": float(plan.width_pct) * float(exec_price) * int(n),
    }


def _record_gate_shadow(rec: Dict[str, Any]) -> None:
    """闸门影子记录（shadow 模式）：只记录「本会拦下的信号」，不改执行。"""
    try:
        import json as _json
        import os as _os

        root = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
        path = _os.path.join(root, "data", "runtime", "observability", "risk_gate_shadow.jsonl")
        _os.makedirs(_os.path.dirname(path), exist_ok=True)
        rec = dict(rec or {})
        rec.setdefault("ts", store.now_bj().strftime("%Y-%m-%d %H:%M:%S"))
        with open(path, "a", encoding="utf-8") as f:
            f.write(_json.dumps(rec, ensure_ascii=False, default=str) + "\n")
    except Exception:  # noqa: BLE001
        pass


def _entry_phase_now(order_ts: Any, pool_key: Any = None) -> str:
    try:
        return str(_ew.classify_entry_time(str(order_ts)[11:16], pool_key).get("phase") or "")
    except Exception:
        return ""


@store.write_transaction
def _on_signals_tx(con: Any, pool_key: str, sigs: List[Dict[str, Any]], cfg: PaperTradingConfig, *, allow_new: bool) -> Dict[str, Any]:
    trade_date = store.today_yyyymmdd()
    order_ts = store.now_bj().strftime("%Y-%m-%d %H:%M:%S")
    acct = store.ensure_account(con, initial_capital=cfg.initial_capital)
    status = str(acct.get("status") or "RUNNING")
    if not allow_new:
        return {"pool": pool_key, "bought": 0, "skipped": 0, "reason": SKIP_DISABLED}
    if status == "PAUSED":
        return {"pool": pool_key, "bought": 0, "skipped": 0, "reason": SKIP_ACCOUNT_PAUSED}
    if status == "COHORT_CLOSED":
        return {"pool": pool_key, "bought": 0, "skipped": 0, "reason": SKIP_COHORT_CLOSED}
    if not acct.get("start_date"):
        store.update_account(con, start_date=trade_date)
    cash = _f(acct.get("cash"), 0.0)
    held = {str(p["code"]) for p in store.load_positions(con)}
    bought = 0
    skipped = 0
    results: List[Dict[str, Any]] = []
    lot_meta = _load_lot_meta_map()

    # ==================== 【2026-11-27】组合级风控上下文（每批信号只算一次）====================
    # 四道闸门（行业集中度 / 组合热度 / 熔断 / regime）需要的现场数据在这里一次性取齐，
    # 循环里只做纯判定 —— 避免在 60 只票的循环里反复查库（DuckDB 单写者，开销实打实）。
    from core.paper_trading import risk_gate as _gate

    # 【2026-12-01 U5 · Cohort C】临时分数带闸（分池 × 批内分位 20–90 通过）：
    # 替代已被 U1 实验否决的 min_signal_score=45 绝对地板（docs/EXP_U1_FINAL_SCORE_GATE_20261201.md）。
    # 证据：final_score 呈倒 U（中段 50–74 net−excess 最好、两端差）；P1 综合分 ≥75 最差。
    # 标签：临时止血值 —— expires_on = P0-2 新刻度落地；影子账本按分数桶继续跟踪。
    # 批次样本 < 15 时分位无意义 → 本批放行（fail-open）。
    _band_mode = str(getattr(cfg, "temp_score_band_mode", "enforce") or "enforce").strip().lower()
    _band_lo = float(getattr(cfg, "temp_score_band_lo_pct", 20.0) or 20.0)
    _band_hi = float(getattr(cfg, "temp_score_band_hi_pct", 90.0) or 90.0)
    _band_pct_map: Dict[int, float] = {}
    if _band_mode in ("shadow", "enforce") and len(sigs) >= 15:
        import bisect as _bisect

        _scs = sorted(float(s.get("score") or 0.0) for s in sigs)
        for _s in sigs:
            _sc = float(_s.get("score") or 0.0)
            _band_pct_map[id(_s)] = round(_bisect.bisect_right(_scs, _sc) / max(1, len(_scs)) * 100.0, 1)

    # 【2026-12-01 U8】止血阀：滚动 60 回合悲观期望 < -0.3%/回合（70 回合确认）→ 暂停新开。
    # 阀值由 governance.check_stop_valve 在每日结算后计算并落 state；此处只读状态，不重复查库。
    try:
        from core.paper_trading.governance import stop_valve_active

        _sv = stop_valve_active()
        if _sv.get("active"):
            allow_new = False
            _log.info("[模拟盘] 止血阀生效：暂停新开（%s）", _sv.get("reason") or "—")
    except Exception as _sv_err:  # noqa: BLE001 —— 状态读取失败按不拦处理（结算侧会重算）
        _log.debug("[模拟盘] 止血阀状态读取失败: %s", _sv_err)

    total_now = _total_asset(con, cash)
    positions_now = store.load_positions(con)
    sector_map = _gate.load_sector_map() if int(cfg.max_per_sector) > 0 else {}
    # 【2026-12-01 P0-4】缓存/瞬时读失败会把整只票 sector 写成空（归因丢列、行业闸失效）；
    # 空映射且行业闸启用时强制重读一次（dim_security 覆盖 5925/5925，读空才是异常）。
    if int(cfg.max_per_sector) > 0 and not sector_map:
        sector_map = _gate.load_sector_map(force=True)
    regime_now = _gate.get_regime_snapshot()
    portfolio_risk_limit = float(getattr(cfg, "portfolio_risk_pct", 6.0) or 0.0)
    sector_limit = int(getattr(cfg, "max_per_sector", 0) or 0)
    gate_mode_enforce = bool(getattr(cfg, "regime_gate_enforced", False))
    sizing_mode = str(getattr(cfg, "sizing_mode", "fixed_amount") or "fixed_amount").strip().lower()
    atr_mode = bool(getattr(cfg, "use_atr_exit", False))

    # 【P0-1/P0-2 2026-11-30】红牌战法 + H1 情绪硬闸的批次上下文（每批只取一次）。
    # 红牌来源：go_live_gate.json 的 red_cards（此前只存在于报告层，从未拦过任何交易）；
    # H1 来源：最近一次扫描写入的情绪状态文件（core/sentiment_shadow._state）。
    try:
        from core.red_card_gate import match_red_card as _rc_match_fn
    except Exception:  # noqa: BLE001
        _rc_match_fn = None
    # 【2026-12-17 淘汰纪律】人工停用清单（config.yaml → strategies.disabled_ids）：
    # 停用只拦「新开仓」，signal_log 照常落库 → 样本继续累积，判卷照常可算。
    try:
        from core.strategy_catalog import match_disabled as _dis_match_fn
    except Exception:  # noqa: BLE001
        _dis_match_fn = None
    h1_gate: Dict[str, Any] = {"level": "ok", "score": None, "state": "", "reason": ""}
    try:
        from core.sentiment_shadow import entry_gate as _h1_entry_gate

        h1_gate = _h1_entry_gate(pool_key) or h1_gate
    except Exception as e:  # noqa: BLE001
        _log.debug("[模拟盘][h1] 情绪闸读取失败（按放行处理）: %s", e)
    if str(h1_gate.get("level") or "ok") in ("all_block", "p5_block"):
        _log.warning(
            "[模拟盘][h1] 情绪硬闸生效：level=%s score=%s state=%s → 本批禁新开仓（存量照常出场）",
            h1_gate.get("level"), h1_gate.get("score"), h1_gate.get("state"),
        )

    # 【P1 2026-11-30】卖出冷却上下文：本批一次性取「每票最近卖出日」，
    # 循环里只做交易日序号对比（不逐只查库）。
    rebuy_cooldown_days = int(getattr(cfg, "rebuy_cooldown_days", 0) or 0)
    last_sell_map: Dict[str, str] = {}
    if rebuy_cooldown_days > 0:
        try:
            last_sell_map = store.last_sell_dates(con)
        except Exception as e:  # noqa: BLE001
            _log.debug("[模拟盘][cooldown] 最近卖出日读取失败（本批按无冷却处理）: %s", e)

    # 熔断判定（单日跌幅 / 连亏 / 冷却窗口）：
    #   · 单日跌幅用最近一条净值算（最新净值 = 上一交易日收盘口径，盘中无当日净值）
    #   · 连亏笔数按「完整交易」算（分批腿不算），否则止盈第一腿会被误判成亏损
    #   · 【2026-12 第二批】cb_cooldown_days 真正生效：触发 → 落盘冷却状态 → 冷却 N 个
    #     交易日内禁新开；期满自动恢复，且连亏计数只从「触发日之后」的交易重算 ——
    #     否则「禁新开 → 无新交易 → 连亏永远是 3」会把熔断锁成永久停机（自锁）。
    cb_tripped = False
    cb_reason = ""
    if bool(getattr(cfg, "circuit_breaker_enabled", True)):
        _cooldown_days = int(getattr(cfg, "cb_cooldown_days", 0) or 0)
        _trip_state = _gate.load_cb_trip() if _cooldown_days > 0 else {}
        _cool = _gate.cb_cooldown_check(
            trip=_trip_state, today=trade_date, cooldown_days=_cooldown_days,
            day_index_fn=_trade_day_index_since,
        )
        if _cool.get("active"):
            cb_tripped = True
            cb_reason = (
                f"CB_COOLDOWN(触发日 {_cool.get('trip_date')}，"
                f"冷却 {_cooldown_days} 交易日，原因 {_cool.get('reason') or '—'})"
            )
            _log.warning("[模拟盘] 组合熔断冷却中 → 本批禁止新开仓：%s", cb_reason)
        else:
            if _cool.get("expired"):
                # 冷却期满：清状态，旧连亏作废（只从触发日之后新平仓的交易重算）
                _gate.clear_cb_trip()
            _today_pct = 0.0
            try:
                _prev_eq = store.latest_equity(con)
                if _prev_eq and _f(_prev_eq.get("total_asset"), 0.0) > 0:
                    _today_pct = (total_now - _f(_prev_eq.get("total_asset"), 0.0)) / _f(_prev_eq.get("total_asset"), 1.0)
            except Exception as e:  # noqa: BLE001
                _log.debug("[模拟盘] 熔断单日跌幅读取失败（按 0 处理）: %s", e)
            _streak = 0
            try:
                _recent = store.load_recent_closed_trades(con, limit=20)
                _cut = str(_cool.get("trip_date") or "")
                if _cut and _cool.get("expired"):
                    # 冷却期满：把触发日（含）之前的平仓流水剔出连亏计数，
                    # 只让「冷却结束后新发生的交易」决定是否再次熔断。
                    _recent = [
                        t for t in (_recent or [])
                        if str(t.get("sell_date") or t.get("trade_date") or "") > _cut
                    ]
                _streak = _gate.loss_streak(_recent)
            except Exception as e:  # noqa: BLE001
                _log.debug("[模拟盘] 熔断连亏读取失败（按 0 处理）: %s", e)
            _cb = _gate.circuit_breaker(
                today_pnl_pct=_today_pct, recent_loss_streak=_streak,
                daily_loss_pct=float(getattr(cfg, "cb_daily_loss_pct", -2.5) or 0.0) / 100.0,
                consecutive_losses=int(getattr(cfg, "cb_consecutive_losses", 3) or 0),
            )
            cb_tripped = bool(_cb.get("tripped"))
            cb_reason = str(_cb.get("reason") or "")
            if cb_tripped:
                _log.warning("[模拟盘] 组合熔断触发 → 本批禁止新开仓：%s", cb_reason)
                if _cooldown_days > 0:
                    _gate.save_cb_trip(trade_date, cb_reason)

    # ATR 历史 K 线：本批一次性取（每只票 60 根），失败则该批退化为固定止损
    atr_bars_map: Dict[str, Dict[str, List[float]]] = {}
    # 【P0-4 2026-11-30】固定金额口径（sizing_mode=fixed_amount）同样要取 ATR bar：
    # 宽度用于出场阶梯，与股数口径解耦（fixed_amount 只改「买多少」，不改「怎么出场」）。
    if atr_mode:
        _codes = [str(s["code"]) for s in sigs if s.get("code")]
        try:
            atr_bars_map = _load_atr_bars(con, _codes, trade_date, need_bars=max(60, int(cfg.atr_period) + 20))
        except Exception as e:  # noqa: BLE001
            _log.warning("[模拟盘][atr] 批量取 K 线异常（退化为固定止损）: %s", e)
            atr_bars_map = {}
        if _codes and not atr_bars_map:
            _log.warning(
                "[模拟盘][atr] ATR 历史 K 线为空（%d 只候选）→ 本批按固定止损建仓，"
                "出场阶梯与风险预算均未生效", len(_codes),
            )

    # 【2026-12-24 用户规则】均线空头排列(MA5<MA10<MA20)一律不买入：本批一次性取候选票 MA
    ma_bear_filter = bool(getattr(cfg, "ma_bear_filter_enabled", True))
    bear_map: Dict[str, bool] = {}
    if ma_bear_filter:
        _bcodes = [str(s["code"]) for s in sigs if s.get("code")]
        try:
            _m5 = _load_ma_map(con, _bcodes, trade_date, 5)
            _m10 = _load_ma_map(con, _bcodes, trade_date, 10)
            _m20 = _load_ma_map(con, _bcodes, trade_date, 20)
            for _c in _bcodes:
                v5 = _m5.get(_c); v10 = _m10.get(_c); v20 = _m20.get(_c)
                if v5 and v10 and v20 and v5 > 0 and v10 > 0 and v20 > 0 and v5 < v10 < v20:
                    bear_map[_c] = True
        except Exception as e:  # noqa: BLE001
            _log.debug("[模拟盘][ma_bear] 均线取数失败（本次不拦）: %s", e)

    for sig in sorted(sigs, key=sort_key):
        code = sig["code"]
        # 【V30.4 A股合规】退市整理期 / PT 标的：模拟盘不建仓。
        if is_excluded_name(sig.get("name")):
            _record_skip(con, sig, reason="EXCLUDED_DELISTING", pool=pool_key, trade_date=trade_date, order_ts=order_ts)
            skipped += 1
            continue
        # 【2026-12-24 用户规则】均线空头排列(MA5<MA10<MA20)一律不买入
        if ma_bear_filter and bear_map.get(code):
            _record_skip(con, sig, reason="MA_BEAR_ALIGN", pool=pool_key, trade_date=trade_date, order_ts=order_ts)
            skipped += 1
            continue
        # ---- 【P0-1 2026-11-30】红牌战法硬闸：命中即不建仓（存量持仓照常按规则出场）----
        if _rc_match_fn is not None:
            try:
                _rc_hit = _rc_match_fn(
                    list(sig.get("strategy_ids") or []) + list(sig.get("strategy_names") or [])
                )
            except Exception:  # noqa: BLE001
                _rc_hit = None
            if _rc_hit:
                _record_skip(
                    con, sig, reason=f"RED_CARD:{_rc_hit}",
                    pool=pool_key, trade_date=trade_date, order_ts=order_ts,
                )
                skipped += 1
                continue
        # ---- 【2026-12-17 淘汰纪律】人工停用战法硬闸（config strategies.disabled_ids）----
        # 只拦新开仓；signal_log 照常落库（样本保留，判卷不被冻结）。
        if _dis_match_fn is not None:
            try:
                _dis_hit = _dis_match_fn(
                    list(sig.get("strategy_ids") or []) + list(sig.get("strategy_names") or [])
                )
            except Exception:  # noqa: BLE001
                _dis_hit = None
            if _dis_hit:
                _record_skip(
                    con, sig, reason=f"DISABLED_STRATEGY:{_dis_hit}",
                    pool=pool_key, trade_date=trade_date, order_ts=order_ts,
                )
                skipped += 1
                continue
        # ---- 【P0-2 2026-11-30】H1 情绪硬闸：all_block 全禁新开 / p5_block 仅 P5 ----
        _h1_level = str(h1_gate.get("level") or "ok")
        if _h1_level in ("all_block", "p5_block"):
            _record_skip(
                con, sig,
                reason=("H1_ALL_BLOCK" if _h1_level == "all_block" else "H1_P5_BLOCK")
                + f":score={h1_gate.get('score')}",
                pool=pool_key, trade_date=trade_date, order_ts=order_ts,
            )
            skipped += 1
            continue
        # ---- 数据护照硬闸（数据过期/不完整/回退来源 → 不建仓）----
        try:
            from core.observation.passport import (
                evaluate_passport, load_current_passport, strict_mode, shadow_mode,
            )
            _pp = sig.get("data_passport") if isinstance(sig.get("data_passport"), dict) else None
            if _pp is None:
                _cur_pp = load_current_passport()
                if _cur_pp:
                    _pp = _cur_pp
            _shadow = shadow_mode(trade_date)
            _pp_bad_reason = ""
            if _pp is not None:
                _pv = evaluate_passport(_pp, expected_trade_date=trade_date)
                if not _pv.get("allowed"):
                    _pp_bad_reason = "DATA_PASSPORT:" + ",".join(
                        str(x) for x in (_pv.get("reasons") or ["DENY"])[:2])
            elif strict_mode():
                _pp_bad_reason = "DATA_PASSPORT:NO_PASSPORT"
            if _pp_bad_reason:
                if _shadow:
                    _record_gate_shadow({
                        "gate": "data_passport", "mode": "shadow", "pool": pool_key,
                        "code": code, "name": sig.get("name"), "reason": "DATA_PASSPORT_WOULD_SKIP:" + _pp_bad_reason,
                        "trade_date": trade_date,
                    })
                    _log.warning("[模拟盘][影子] 数据护照会拦下 %s %s: %s", pool_key, code, _pp_bad_reason)
                else:
                    _record_skip(con, sig, reason=_pp_bad_reason, pool=pool_key,
                                 trade_date=trade_date, order_ts=order_ts)
                    skipped += 1
                    continue
        except Exception as _pp_err:  # noqa: BLE001
            try:
                from core.observation.passport import record_observation_failure
                record_observation_failure("paper_passport_gate", _pp_err)
            except Exception:
                pass
        # ---- 【2026-12 第二批】入场分数下限：综合分 < min_signal_score 不建仓 ----
        # 与扫描侧 push_min_score 的区别：那个管「推不推送」，这个管「买不买」。
        # shadow 模式只把「本会拦下」的信号写进 risk_gate_shadow.jsonl（五步法留痕），
        # enforce 才真正 SKIP + 落流水；阈值 0 = 关闭，保持历史行为。
        _min_score = float(getattr(cfg, "min_signal_score", 0.0) or 0.0)
        if _min_score > 0.0:
            _sig_score = float(sig.get("score") or 0.0)
            if _sig_score < _min_score:
                _msm = str(getattr(cfg, "min_signal_score_mode", "shadow") or "shadow").strip().lower()
                _record_gate_shadow({
                    "gate": "min_score", "pool": pool_key, "code": code, "name": sig.get("name"),
                    "reason": f"MIN_SCORE({_sig_score:.1f} < {_min_score:.1f})",
                    "score": _sig_score, "threshold": _min_score, "mode": _msm,
                    # 【2026-12-01 U17】影子账本分桶：供 U1 复核 / P0-2 新刻度重推
                    "score_band": (
                        "<0" if _sig_score < 0 else
                        "0-45" if _sig_score < 45 else
                        "45-60" if _sig_score < 60 else
                        "60-75" if _sig_score < 75 else ">=75"
                    ),
                })
                if _msm == "enforce":
                    _record_skip(
                        con, sig, reason=f"MIN_SCORE:{_sig_score:.1f}<{_min_score:.1f}",
                        pool=pool_key, trade_date=trade_date, order_ts=order_ts,
                    )
                    skipped += 1
                    continue
        # 【2026-12-01 U5 · Cohort C】临时分数带（shadow 留痕 / enforce 真拦）——详见本函数头部说明
        if _band_mode in ("shadow", "enforce") and id(sig) in _band_pct_map:
            _u5_bp = _band_pct_map[id(sig)]
            if _u5_bp < _band_lo or _u5_bp > _band_hi:
                _u5_sc = float(sig.get("score") or 0.0)
                _record_gate_shadow({
                    "gate": "temp_score_band", "pool": pool_key, "code": code, "name": sig.get("name"),
                    "reason": f"BAND({_u5_bp:.1f}% not in [{_band_lo:g},{_band_hi:g}]%)",
                    "score": _u5_sc, "mode": _band_mode,
                    # U17：分数桶留痕（供 P0-2 新刻度重推）
                    "score_band": (
                        "<0" if _u5_sc < 0 else
                        "0-45" if _u5_sc < 45 else
                        "45-60" if _u5_sc < 60 else
                        "60-75" if _u5_sc < 75 else ">=75"
                    ),
                })
                if _band_mode == "enforce":
                    _record_skip(
                        con, sig, reason=f"TEMP_SCORE_BAND:{_u5_bp:.1f}%",
                        pool=pool_key, trade_date=trade_date, order_ts=order_ts,
                    )
                    skipped += 1
                    continue
        if code in held:
            _record_skip(con, sig, reason=SKIP_ALREADY_HELD, pool=pool_key, trade_date=trade_date, order_ts=order_ts)
            skipped += 1
            continue
        # ---- 【P1 2026-11-30】卖出冷却：卖出后 N 个交易日内（含卖出当日）禁止重开仓 ----
        # 判定 = 交易日序号差 < N。N=1：卖出当日禁回买，次一交易日恢复；N=2：次日也禁。
        # 日历不可用（序号取不到）时至少拦「同一天」——宁可少拦一天，不误杀整周。
        if rebuy_cooldown_days > 0:
            _last_sell = last_sell_map.get(code)
            if _last_sell:
                _cool_gap = _trade_day_index_since(_last_sell, trade_date)
                _cool_hit = (
                    (_cool_gap is not None and int(_cool_gap) < rebuy_cooldown_days)
                    or (_cool_gap is None and _last_sell == str(trade_date))
                )
                if _cool_hit:
                    _record_skip(
                        con, sig,
                        reason=f"{SKIP_REBUY_COOLDOWN}:last_sell={_last_sell}",
                        pool=pool_key, trade_date=trade_date, order_ts=order_ts,
                    )
                    skipped += 1
                    continue
        if store.count_positions(con) >= int(cfg.max_positions):
            _record_skip(con, sig, reason="MAX_POSITIONS", pool=pool_key, trade_date=trade_date, order_ts=order_ts)
            skipped += 1
            continue
        # ---- 【2026-11-27】组合熔断：触发即整批不再开新仓（存量持仓照常按规则卖）----
        if cb_tripped:
            _record_skip(con, sig, reason=f"CIRCUIT_BREAKER:{cb_reason}", pool=pool_key, trade_date=trade_date, order_ts=order_ts)
            skipped += 1
            continue
        # ---- 行业集中度闸门：防伪分散（60 只全在同一个板块 = 一个仓位）----
        if sector_limit > 0:
            _sec = _gate.sector_gate(
                code=code, positions=positions_now, max_per_sector=sector_limit, sector_map=sector_map,
            )
            if not _sec["allowed"]:
                _record_gate_shadow({
                    "gate": "sector", "pool": pool_key, "code": code, "name": sig.get("name"),
                    "reason": _sec["reason"], "sector": _sec["sector"], "count": _sec["count"],
                    "mode": "enforce",
                })
                _record_skip(con, sig, reason=str(_sec["reason"]), pool=pool_key, trade_date=trade_date, order_ts=order_ts)
                skipped += 1
                continue
        # ---- regime 闸门：冰点/退潮禁新开。shadow 模式只记录，不拦 ----
        _gate_res = _gate.regime_gate(
            regime=regime_now,
            block_sentiment=list(getattr(cfg, "regime_block_sentiment", []) or []),
            block_primary=list(getattr(cfg, "regime_block_primary", []) or []),
        )
        if not _gate_res["allowed"]:
            if gate_mode_enforce:
                _record_gate_shadow({
                    "gate": "regime", "pool": pool_key, "code": code, "name": sig.get("name"),
                    "reason": _gate_res["reason"], "mode": "enforce",
                    "primary": _gate_res["primary"], "sentiment": _gate_res["sentiment"],
                })
                _record_skip(con, sig, reason=str(_gate_res["reason"]), pool=pool_key, trade_date=trade_date, order_ts=order_ts)
                skipped += 1
                continue
            _record_gate_shadow({
                "gate": "regime", "pool": pool_key, "code": code, "name": sig.get("name"),
                "reason": _gate_res["reason"], "mode": "shadow",
                "primary": _gate_res["primary"], "sentiment": _gate_res["sentiment"],
            })
        price = float(sig["price"])
        exec_price = apply_slippage(price, "BUY", cfg.slippage_pct)
        board = board_of(code)
        min_buy = int(MIN_BUY_SHARES_BY_BOARD.get(board, 100))
        total = _total_asset(con, cash)
        slot_amount = cfg.position_amount(total)
        exit_plan: Optional[Dict[str, Any]] = None
        _atr_fallback = False
        if atr_mode:
            # ATR 阶梯：宽度先定，股数由风险预算反推
            shares, exit_plan = _atr_sizing_shares(
                exec_price=exec_price,
                bars=atr_bars_map.get(str(code).split(".")[0]),
                cfg=cfg, total_asset=total, slot_amount=slot_amount,
                cash=cash, code=code,
            )
            if shares <= 0 or exit_plan is None:
                if str(getattr(cfg, "atr_unavailable_action", "skip")).strip().lower() == "legacy_fixed":
                    # 兜底：退回旧固定止损。必须显式标记数据来源，
                    # 否则这批「宽度与波动无关」的样本会和真 ATR 样本混在一张归因表里。
                    shares, _target, cash_limited = compute_shares(
                        cash=cash, total_asset=total, price=exec_price, cfg=cfg, code=code
                    )
                    if shares > 0:
                        _atr_fallback = True
                        _log.warning(
                            "[模拟盘][atr] %s 宽度不可得 → 兜底旧固定止损建仓"
                            "（exit_mode=atr_fallback，归因需与该口径分组）", code,
                        )
                    else:
                        reason = SKIP_INSUFFICIENT_CASH if cash_limited else SKIP_LOT_TOO_SMALL
                        _record_skip(con, sig, reason=reason, pool=pool_key, trade_date=trade_date, order_ts=order_ts)
                        skipped += 1
                        continue
                else:
                    _record_skip(con, sig, reason="ATR_WIDTH_UNAVAILABLE", pool=pool_key, trade_date=trade_date, order_ts=order_ts)
                    skipped += 1
                    continue
        else:
            shares, _target, cash_limited = compute_shares(
                cash=cash, total_asset=total, price=exec_price, cfg=cfg, code=code
            )
        if shares <= 0:
            if atr_mode:
                _record_skip(con, sig, reason=SKIP_INSUFFICIENT_CASH, pool=pool_key, trade_date=trade_date, order_ts=order_ts)
            else:
                reason = SKIP_INSUFFICIENT_CASH if cash_limited else SKIP_LOT_TOO_SMALL
                _record_skip(con, sig, reason=reason, pool=pool_key, trade_date=trade_date, order_ts=order_ts)
            skipped += 1
            continue
        # ---- 组合热度闸门：加完这笔后在险金额是否仍 ≤ 预算 ----
        if portfolio_risk_limit > 0:
            _new_risk = 0.0
            if exit_plan:
                _new_risk = float(exit_plan.get("risk_amount") or 0.0)
            else:
                _stopped = exec_price * cfg.resolve_stop_loss_ratio(code)
                _new_risk = max(exec_price - _stopped, 0.0) * int(shares)
            _heat = _gate.heat_gate(
                total_asset=total, positions=positions_now,
                portfolio_risk_pct=portfolio_risk_limit, new_risk_amount=_new_risk,
            )
            if not _heat["allowed"]:
                _record_gate_shadow({
                    "gate": "heat", "pool": pool_key, "code": code, "name": sig.get("name"),
                    "reason": _heat["reason"], "mode": "enforce",
                    "heat_pct": _heat.get("heat_pct"), "budget_pct": _heat.get("budget_pct"),
                })
                _record_skip(con, sig, reason=str(_heat["reason"]), pool=pool_key, trade_date=trade_date, order_ts=order_ts)
                skipped += 1
                continue
        # 【V30.4 A股合规】涨停封板买不到：现价已封在涨停价，买单只能排队，
        # 模拟盘按「信号价可成交」的前提建仓会把不可能成交的票算进胜率。
        # 新股上市初期（N/C/U/D 开头或上市前 5 个交易日）无涨跌幅限制，不套用。
        prev_close = _resolve_pre_close(sig, trade_date)
        no_limit = (
            is_no_limit_stock(code, sig.get("name"))
            or has_no_limit_window(lot_meta.get(code), trade_date, board)
        )
        if prev_close > 0 and not no_limit and _is_limit_up_locked(
            price, prev_close, code, sig.get("name"), no_limit=no_limit
        ):
            _record_skip(con, sig, reason=SKIP_LIMIT_UP, pool=pool_key, trade_date=trade_date, order_ts=order_ts)
            skipped += 1
            continue
        # 【2026-12-22 P1-8】涨停近价保护：现价距涨停价 < near% 且量能异常 → 视为买不到
        try:
            _near = max(0.0, float(getattr(cfg, "limit_up_near_pct", 0.2) or 0.0))
            if _near > 0 and prev_close > 0 and not no_limit:
                _limit_px = _limit_up_price(prev_close, code, sig.get("name"), no_limit=no_limit)
                _vr = sig.get("vol_ratio")
                _turn = sig.get("turnover_rate_f")
                _hot = (_vr is not None and float(_vr) >= 3.0) or (_turn is not None and float(_turn) >= 15.0)
                if _limit_px != float("inf") and _hot and price >= _limit_px * (1.0 - _near / 100.0) and price < _limit_px:
                    _record_skip(con, sig, reason=f"{SKIP_LIMIT_UP}:near({price:.2f}~{_limit_px:.2f})",
                                 pool=pool_key, trade_date=trade_date, order_ts=order_ts)
                    skipped += 1
                    continue
        except Exception:  # noqa: BLE001
            pass
        # 【2026-12-22 P1-5】总仓位上限：组合总市值 + 本笔 ≤ max_gross_exposure_pct × 总资产
        try:
            _gmax = float(getattr(cfg, "max_gross_exposure_pct", 60.0) or 60.0)
            if 0 < _gmax < 100 and total > 0 and exec_price > 0:
                _exp_now = max(0.0, total - cash)
                _room = _gmax / 100.0 * total - _exp_now
                if _room <= 0:
                    _record_skip(con, sig, reason=SKIP_GROSS_EXPOSURE, pool=pool_key, trade_date=trade_date, order_ts=order_ts)
                    skipped += 1
                    continue
                if exec_price * shares > _room:
                    _lot = max(1, int(cfg.lot_size))
                    _fit = int(int(_room // exec_price) // _lot) * _lot
                    if _fit <= 0:
                        _record_skip(con, sig, reason=SKIP_GROSS_EXPOSURE, pool=pool_key, trade_date=trade_date, order_ts=order_ts)
                        skipped += 1
                        continue
                    shares = int(_fit)
        except Exception:  # noqa: BLE001
            pass
        # 【2026-12-22 P1-7】流动性/冲击成本：参与率超限 → 跳过；参与率高 → 加滑点
        # 注意：adv 查询必须走独立只读连接（写事务里表缺失会污染整条事务）。
        if bool(getattr(cfg, "liquidity_enabled", True)):
            try:
                from core.paper_trading import liquidity as _lq
                from data.db_core import get_read_conn
                _lq_res = {"allowed": True, "reason": "", "slippage_addon_pct": 0.0}
                with get_read_conn(read_only=True) as _rcon:
                    _lq_res = _lq.evaluate(
                        _rcon, code=code, trade_date=trade_date, price=exec_price, shares=int(shares),
                        max_participation_pct=float(getattr(cfg, "liquidity_max_participation_pct", 1.0)),
                        impact_coef=float(getattr(cfg, "liquidity_impact_coef", 0.5)),
                        impact_cap_pct=0.5,
                    )
                if not _lq_res["allowed"]:
                    _record_skip(con, sig, reason=f"{SKIP_LIQUIDITY}:{_lq_res['reason']}", pool=pool_key, trade_date=trade_date, order_ts=order_ts)
                    skipped += 1
                    continue
                _addon = float(_lq_res.get("slippage_addon_pct") or 0.0)
                if _addon > 0:
                    exec_price = apply_slippage(price, "BUY", float(cfg.slippage_pct) + _addon)
            except Exception as e:  # noqa: BLE001
                _log.debug("[模拟盘] 流动性评估失败（放行）: %s", e)
        fee = compute_fee(
            price=exec_price,
            shares=shares,
            side="BUY",
            commission_rate=cfg.commission_rate,
            commission_min=cfg.commission_min,
            stamp_tax_rate=cfg.stamp_tax_rate,
            transfer_fee_rate=cfg.transfer_fee_rate,
        )
        if fee.cash_delta < -cash:
            shares = _shrink_to_affordable(shares, exec_price, cfg, code=code, cash=cash)
            if shares <= 0:
                _record_skip(con, sig, reason=SKIP_INSUFFICIENT_CASH, pool=pool_key, trade_date=trade_date, order_ts=order_ts)
                skipped += 1
                continue
            # 股数被现金回缩后必须重算分批腿股数：否则 leg1+leg2 会超过实际持仓，
            # 卖出时因「腿股数 > 持仓」被钳制，分批比例变成 50/50 而无人察觉。
            if exit_plan:
                _rebuilt = _build_exit_plan(
                    sig, code, exec_price, int(shares),
                    atr_bars_map.get(str(code).split(".")[0]), cfg,
                )
                if _rebuilt is None:
                    _record_skip(con, sig, reason="ATR_WIDTH_UNAVAILABLE", pool=pool_key, trade_date=trade_date, order_ts=order_ts)
                    skipped += 1
                    continue
                exit_plan = _rebuilt
            fee = compute_fee(
                price=exec_price,
                shares=shares,
                side="BUY",
                commission_rate=cfg.commission_rate,
                commission_min=cfg.commission_min,
                stamp_tax_rate=cfg.stamp_tax_rate,
                transfer_fee_rate=cfg.transfer_fee_rate,
            )
        seq = _next_seq(con, trade_date, code)
        cid = f"{ACCOUNT_ID}|{code}|BUY|{trade_date}|{seq}"
        if store.order_exists(con, cid):
            skipped += 1
            continue
        cash += fee.cash_delta
        # 【V30.4 A股合规】止损/止盈价必须是可挂单的 0.01 元整数分，
        # 原 round(..., 4) 会产生 9.7158 这种根本不存在的委托价。
        # 【P0 修复 2026-10-19】止损比按 ts_code 板块差异化：主板 -3% / 创业板 -5% / 科创板 -5%
        # 【2026-11-27】ATR 模式下 stop/take 由出场计划给定（不再用固定 -3%/+6%）。
        if exit_plan:
            stop_px = float(exit_plan.get("stop_loss_price") or 0.0)
            take_px = float(exit_plan.get("take_profit_price") or 0.0)
        else:
            sl_ratio = cfg.resolve_stop_loss_ratio(code)
            stop_px = round_price(price * sl_ratio)
            take_px = round_price(price * cfg.take_profit_ratio)
        if stop_px <= 0:
            stop_px = 0.01
        _sector_now = _gate.sector_of(code, sector_map) if sector_map else ""
        # 归因键写回 sig：买入流水要按「建仓当时的行业/环境」分组，
        # 事后补算会用到"当前的行业分类"，历史分组就会漂移。
        sig["sector"] = _sector_now
        sig["regime_primary"] = str(regime_now.get("primary") or "")
        sig["regime_sentiment"] = str(regime_now.get("sentiment") or "")
        pos = {
            "code": code,
            "name": sig["name"],
            "pool": pool_key,
            "strategy_ids": ",".join(sig["strategy_ids"]),
            "strategy_names": ",".join(sig["strategy_names"]),
            "signal_score": float(sig.get("score") or 0.0),
            "buy_date": trade_date,
            "buy_time": store.now_bj().strftime("%H:%M:%S"),
            "entry_phase": _entry_phase_now(store.now_bj().strftime("%Y-%m-%d %H:%M:%S"), pool_key),
            "buy_price_raw": price,
            "buy_price_exec": exec_price,
            "shares": int(shares),
            "buy_amount": fee.gross_amount,
            "buy_commission": fee.commission,
            "buy_stamp_tax": fee.stamp_tax,
            "buy_transfer_fee": fee.transfer_fee,
            "net_cost": -fee.cash_delta,
            "stop_loss_price": stop_px,
            "take_profit_price": take_px,
            "last_price": price,
            "price_ts": order_ts,
            "unrealized_pnl": 0.0,
            "unrealized_pnl_pct": 0.0,
            # 【2026-11-19 审计修复】持有期极值从成交价起步，之后由逐拍报价 high/low 累积
            "max_price_since_buy": float(price),
            "min_price_since_buy": float(price),
            "rule_version": str(getattr(cfg, "rule_version", "") or ""),
            "entry_signal_json": store.dumps({
                **(sig.get("signal_raw") or {}),
                "_entry_phase": str((sig.get("signal_raw") or {}).get("entry_phase")
                                    or _entry_phase_now(order_ts, pool_key)),
            }),
            "sizing_scheme": (
                (
                    f"risk_budget:{float(cfg.risk_pct_per_trade):g}%"
                    if sizing_mode == "risk_budget"
                    else f"fixed_slot:{slot_amount:g}"
                )
                if (exit_plan and not _atr_fallback)
                else f"{cfg.position_mode}:{slot_amount:g}"
            ),
            # ---- 【2026-11-27】出场阶梯 v3 状态（分批必须持久化，否则重启会重复卖同一腿）----
            # exit_mode 必须如实反映数据来源：atr_fallback 的仓位走的是旧固定止损，
            # 若混记成 atr，归因会把「宽度与波动无关」的样本当成新规则的效果。
            "exit_mode": ("atr_fallback" if _atr_fallback
                          else str((exit_plan or {}).get("exit_mode") or "legacy")),
            "stop_width_pct": (exit_plan or {}).get("stop_width_pct"),
            "atr_abs": (exit_plan or {}).get("atr_abs"),
            "atr_pct": (exit_plan or {}).get("atr_pct"),
            "raw_width_pct": (exit_plan or {}).get("raw_width_pct"),
            "stop_capped": (exit_plan or {}).get("stop_capped"),
            "leg1_price": (exit_plan or {}).get("leg1_price"),
            "leg2_price": (exit_plan or {}).get("leg2_price"),
            "leg1_shares": (exit_plan or {}).get("leg1_shares"),
            "leg2_shares": (exit_plan or {}).get("leg2_shares"),
            "breakeven_price": (exit_plan or {}).get("breakeven_price"),
            "leg1_done": False,
            "leg2_done": False,
            "peak_price_since_buy": float(price),
            "risk_amount": (
                float((exit_plan or {}).get("risk_amount") or 0.0)
                if exit_plan
                else max(exec_price - stop_px, 0.0) * int(shares)
            ),
            # ---- 组合风控 / 二维归因的分组键（建仓当时的环境，事后不可改）----
            "sector": _sector_now,
            "regime_primary": str(regime_now.get("primary") or ""),
            "regime_sentiment": str(regime_now.get("sentiment") or ""),
            # Trade 级唯一键：分批各腿都继承它，归因按它聚回"一笔交易"
            "position_key": f"{code}|{trade_date}",
        }
        store.insert_position(con, pos)
        # 新仓位进入内存视图：后续同批信号的热度/行业上限判定必须看到它，
        # 否则同一批 10 个同行业信号会全部放行（闸门只对"上一批"生效）。
        positions_now.append(pos)
        held.add(code)
        order = _make_buy_order(
            cfg,
            sig,
            seq=seq,
            trade_date=trade_date,
            order_ts=order_ts,
            cash_after=cash,
            fee=fee,
            shares=int(shares),
            exec_price=exec_price,
        )
        order["pool"] = pool_key
        store.insert_order(con, order)
        held.add(code)
        bought += 1
        results.append({
            "code": code,
            "name": sig.get("name") or code,
            "shares": int(shares),
            "price": exec_price,
            "amount": float(fee.gross_amount),
            "stop": float(stop_px),
            "take": float(take_px),
            "strategies": list(sig.get("strategy_ids") or sig.get("strategy_names") or []),
            "cash_after": float(cash),
            "cash_delta": fee.cash_delta,
        })
    store.update_account(con, cash=cash)
    # 【V32.2】批次漏斗：候选 → 成交 / 逐级拦截。放在事务尾部（此时 sigs 已全部过闸），
    # 一行日志即可回答「今天这批为什么只买了 N 只」，无需逐只翻 order 流水。
    _funnel = _skip_stat_drain(pool_key, trade_date)
    _log.info(
        "[模拟盘][%s] 批次漏斗 | 候选=%d 成交=%d 拦截=%d | %s",
        pool_key, len(sigs), int(bought), int(skipped),
        _format_skip_funnel(_funnel, len(sigs)),
    )
    for _lvl, _n in sorted(_funnel.items(), key=lambda kv: (-kv[1], kv[0]))[:5]:
        if _n >= 3:
            _log.info("[模拟盘][%s] 拦截明细 %s=%d 只（占比 %.0f%%）",
                      pool_key, _lvl, _n, (_n / max(1, len(sigs)) * 100.0))
    return {"pool": pool_key, "bought": bought, "skipped": skipped, "details": results, "cash": cash,
            "skip_funnel": _funnel}


# ==================== 【V36·P5 待执行队列】 ====================
# P5 在 20:05 盘后出信号，按当晚收盘价「当日成交」存在前视偏差；
# 因此 P5 行只入队，次日 09:35 验证后按实时价成交。

_PENDING_MAX_CALENDAR_DAYS = 5


def _pending_id(signal_date: str, code: str, pool: str = "p5") -> str:
    return f"{ACCOUNT_ID}|{str(pool or 'p5')}|{signal_date}|{code}"


def _queue_pending_p5(sigs: List[Dict[str, Any]], cfg: PaperTradingConfig) -> Dict[str, Any]:
    """P5 盘后正式行 → 待执行队列（同一 (信号日, 代码) 幂等去重）。"""
    if not sigs:
        return {"pool": "p5", "bought": 0, "skipped": 0, "pending": 0, "reason": "NO_SIGNAL"}

    # 【P0-1/P0-2 2026-11-30】入队前硬闸：红牌战法 / H1 情绪（p5_block 或 all_block）直接不进队列。
    # 次日竞价执行时 _on_signals_tx 还会再拦一次（双保险：防队列在闸门收紧前就已埋单）。
    blocked_red = 0
    blocked_h1 = 0
    blocked_disabled = 0
    _keep: List[Dict[str, Any]] = []
    try:
        from core.red_card_gate import match_red_card as _rc_match_fn
    except Exception:  # noqa: BLE001
        _rc_match_fn = None
    # 【2026-12-17 淘汰纪律】人工停用清单：P5 入队前同样拦截（样本已在 signal_log 保留）
    try:
        from core.strategy_catalog import match_disabled as _dis_match_fn
    except Exception:  # noqa: BLE001
        _dis_match_fn = None
    _h1_level = "ok"
    try:
        from core.sentiment_shadow import entry_gate as _h1_entry_gate

        _h1_level = str((_h1_entry_gate("p5") or {}).get("level") or "ok")
    except Exception:  # noqa: BLE001
        _h1_level = "ok"
    for sig in sigs:
        _rc_hit = None
        if _rc_match_fn is not None:
            try:
                _rc_hit = _rc_match_fn(
                    list(sig.get("strategy_ids") or []) + list(sig.get("strategy_names") or [])
                )
            except Exception:  # noqa: BLE001
                _rc_hit = None
        if _rc_hit:
            blocked_red += 1
            _log.info("[模拟盘][p5] 入队红牌拦截 %s（战法=%s）", sig.get("code"), _rc_hit)
            continue
        if _dis_match_fn is not None:
            try:
                _dis_hit = _dis_match_fn(
                    list(sig.get("strategy_ids") or []) + list(sig.get("strategy_names") or [])
                )
            except Exception:  # noqa: BLE001
                _dis_hit = None
            if _dis_hit:
                blocked_disabled += 1
                _log.info("[模拟盘][p5] 入队停用战法拦截 %s（战法=%s）", sig.get("code"), _dis_hit)
                continue
        if _h1_level in ("all_block", "p5_block"):
            blocked_h1 += 1
            continue
        _keep.append(sig)
    if blocked_red or blocked_h1 or blocked_disabled:
        _log.warning(
            "[模拟盘][p5] 入队硬闸：红牌拦截=%d 停用拦截=%d 情绪拦截=%d（level=%s）",
            blocked_red, blocked_disabled, blocked_h1, _h1_level,
        )
    sigs = _keep
    if not sigs:
        return {
            "pool": "p5", "bought": 0, "skipped": 0, "pending": 0,
            "blocked_red": blocked_red, "blocked_h1": blocked_h1,
            "blocked_disabled": blocked_disabled,
            "reason": "HARD_GATE_BLOCKED",
        }

    _queue_dup = 0
    _queue_obs = 0

    @store.write_transaction
    def _tx(con: Any) -> int:
        nonlocal _queue_dup, _queue_obs
        signal_date = store.today_yyyymmdd()
        created = store.now_bj().strftime("%Y-%m-%d %H:%M:%S")
        store.ensure_account(con, initial_capital=cfg.initial_capital)
        queued = 0
        for sig in sigs:
            pid = _pending_id(signal_date, sig["code"])
            if store.pending_exists(con, pid):
                _queue_dup += 1
                continue
            raw = sig.get("signal_raw") or {}
            is_obs = bool(raw.get("p5_obs_only")) or any(
                "👁️" in str(raw.get(k) or "") for k in ("操盘提示", "风险标签")
            )
            if is_obs:
                _queue_obs += 1
            store.insert_pending_signal(
                con,
                {
                    "pending_id": pid,
                    "signal_date": signal_date,
                    "pool": "p5",
                    "code": sig["code"],
                    "name": sig["name"],
                    "price_raw": float(sig["price"]),
                    "score": float(sig.get("score") or 0.0),
                    "strategy_ids": ",".join(sig.get("strategy_ids") or []),
                    "strategy_names": ",".join(sig.get("strategy_names") or []),
                    "is_obs": is_obs,
                    "status": "PENDING",
                    "created_ts": created,
                },
            )
            queued += 1
        return queued

    queued = _tx()
    # 【V32.2】入队漏斗：候选 → 红牌/情绪拦截 → 重复去重 → 实际入队（含观察档）。
    # 旧日志只有「入队=N 红牌拦截=X 情绪拦截=Y」，看不出「去重丢了几只」——
    # 而重复去重恰恰是重跑当晚最容易出现的一档，缺它就会误判成闸门拦太狠。
    _log.info(
        "[模拟盘][p5] 入队漏斗 | 候选=%d 红牌拦截=%d 情绪拦截=%d 重复去重=%d 观察档=%d 新入队=%d",
        len(sigs) + int(blocked_red) + int(blocked_h1),
        int(blocked_red), int(blocked_h1), int(_queue_dup), int(_queue_obs), int(queued),
    )
    return {
        "pool": "p5",
        "bought": 0,
        "skipped": 0,
        "pending": queued,
        "blocked_red": blocked_red,
        "blocked_h1": blocked_h1,
        "dedup_skipped": _queue_dup,
        "obs_queued": _queue_obs,
        "reason": "QUEUED" if queued else "NO_NEW",
    }


def _queue_pending_generic(pool_key: str, sigs: List[Dict[str, Any]], cfg: PaperTradingConfig,
                            *, reason: str = "ENTRY_WINDOW") -> Dict[str, Any]:
    """任意池的信号入待执行队列：窗口外不丢信号，窗口到后再按实时价成交。"""
    pk = str(pool_key or "").strip().lower()
    if not sigs:
        return {"pool": pk, "bought": 0, "skipped": 0, "pending": 0, "reason": "NO_SIGNAL"}

    @store.write_transaction
    def _tx(con: Any) -> int:
        signal_date = store.today_yyyymmdd()
        created = store.now_bj().strftime("%Y-%m-%d %H:%M:%S")
        store.ensure_account(con, initial_capital=cfg.initial_capital)
        queued = 0
        for sig in sigs:
            pid = _pending_id(signal_date, str(sig["code"]), pk)
            if store.pending_exists(con, pid):
                continue
            raw = sig.get("signal_raw") or {}
            is_obs = bool(raw.get("p5_obs_only")) or any(
                "👁️" in str(raw.get(k) or "") for k in ("操盘提示", "风险标签")
            )
            store.insert_pending_signal(con, {
                "pending_id": pid,
                "signal_date": signal_date,
                "pool": pk,
                "code": sig["code"],
                "name": sig["name"],
                "price_raw": float(sig["price"]),
                "score": float(sig.get("score") or 0.0),
                "strategy_ids": ",".join(sig.get("strategy_ids") or []),
                "strategy_names": ",".join(sig.get("strategy_names") or []),
                "is_obs": is_obs,
                "status": "PENDING",
                "created_ts": created,
            })
            try:
                from core.observation import decision_ledger as _dl
                _dl.emit("paper_queue", pool=pk, code=str(sig["code"])[:6],
                         signal_uid=_dl.signal_uid(signal_date, pk, sig["code"]),
                         pending_id=pid, score=float(sig.get("score") or 0.0),
                         is_obs=is_obs)
            except Exception:
                pass
            queued += 1
        return queued

    try:
        queued = _tx()
    except Exception as e:  # noqa: BLE001
        _log.warning("[模拟盘][%s] 入待执行队列失败（已吞）: %s", pk, e)
        return {"pool": pk, "bought": 0, "skipped": 0, "pending": 0, "reason": "QUEUE_ERROR",
                "error": str(e)[:200]}
    _log.info("[模拟盘][%s] 买入窗口外入队=%d（%s）", pk, queued, reason)
    return {"pool": pk, "bought": 0, "skipped": 0, "pending": queued, "reason": "QUEUED",
            "queue_reason": reason}


def _execute_pending_p5(price_map: Dict[str, float], cfg: PaperTradingConfig) -> Dict[str, Any]:
    """次日结算 P5 待执行队列（按实时价成交，不依赖任何已退役池）。

    price_map: {代码: 可成交参考价}（≥09:35 验证后的实时价，防前视）。
    覆盖不到的代码留在队列里等下一次；超过 N 个自然日未成交的作废（EXPIRED）。
    """
    from datetime import datetime as _dt

    trade_date = store.today_yyyymmdd()

    def _age_days(sd: str) -> Optional[int]:
        try:
            return (_dt.strptime(trade_date, "%Y%m%d") - _dt.strptime(sd, "%Y%m%d")).days
        except (TypeError, ValueError):
            return None

    @store.write_transaction
    def _prep(con: Any) -> Dict[str, Any]:
        items: List[Dict[str, Any]] = []
        expired = 0
        for it in store.load_pending_signals(con, status="PENDING"):
            sd = str(it.get("signal_date") or "")
            age = _age_days(sd)
            if age is None or age > _PENDING_MAX_CALENDAR_DAYS:
                store.update_pending_signal(
                    con, str(it["pending_id"]), status="EXPIRED", drop_reason="STALE_OVER_N_DAYS"
                )
                expired += 1
                continue
            if sd >= trade_date:
                continue
            price = float(price_map.get(str(it.get("code") or "")) or 0.0)
            if price <= 0:
                continue
            items.append({**it, "exec_price_hint": price})
        return {"items": items, "expired": expired}

    prep = _prep()
    items = prep["items"]
    if not items:
        return {"executed": 0, "dropped": 0, "expired": prep["expired"], "reason": "NONE_READY"}

    sigs: List[Dict[str, Any]] = []
    for it in items:
        ids = [x for x in str(it.get("strategy_ids") or "").split(",") if x]
        names = [x for x in str(it.get("strategy_names") or "").split(",") if x]
        sigs.append(
            {
                "code": str(it["code"]),
                "name": str(it.get("name") or it["code"]),
                "price": float(it["exec_price_hint"]),
                "score": float(it.get("score") or 0.0),
                "strategy_ids": ids,
                "strategy_names": names,
                "signal_raw": {
                    "pending_from": str(it.get("signal_date") or ""),
                    "p5_obs_only": bool(it.get("is_obs")),
                    "price_raw_prev": float(it.get("price_raw") or 0.0),
                },
            }
        )

    out = _on_signals_tx("p5", sigs, cfg, allow_new=True)
    details = list(out.get("details") or [])
    try:
        _notify_paper_buys_safe("p5", details, cfg)
    except Exception as e:  # noqa: BLE001
        _log.debug("[模拟盘][p5→次日] 买入推送异常（已吞）: %s", e)
    bought_codes = {str(d.get("code")) for d in details}
    price_by_code = {str(d.get("code")): d.get("price") for d in details}

    @store.write_transaction
    def _mark(con: Any) -> Dict[str, int]:
        executed = dropped = 0
        for it in items:
            code = str(it["code"])
            pid = str(it["pending_id"])
            if code in bought_codes:
                store.update_pending_signal(
                    con, pid, status="EXECUTED", executed_trade_date=trade_date,
                    executed_price=price_by_code.get(code),
                )
                executed += 1
                continue
            skip = store.find_order_by_code(con, code, trade_date, side="SKIP")
            if skip:
                store.update_pending_signal(
                    con, pid, status="DROPPED", drop_reason=str(skip.get("skip_reason") or "SKIP")
                )
                dropped += 1
        return {"executed": executed, "dropped": dropped}

    marked = _mark()
    _log.info(
        "[模拟盘][p5→次日] 待执行=%d 成交=%d 放弃=%d 过期=%d",
        len(items), marked["executed"], marked["dropped"], prep["expired"],
    )
    return {
        "executed": marked["executed"],
        "dropped": marked["dropped"],
        "expired": prep["expired"],
        "candidates": len(items),
    }


_PENDING_FLUSH_LOCK = threading.Lock()


def _execute_pending_generic(*, cfg: Optional[PaperTradingConfig] = None,
                             price_map: Optional[Dict[str, float]] = None,
                             now_bj: Any = None) -> Dict[str, Any]:
    """执行当前窗口允许的待执行队列（按池判定，不再共用 11:00/14:30 规则）。

    · p3：仅当日 10:30–14:29；
    · p4：仅当日 14:30–14:56（14:57 起停止新开仓）；
    · p5：次日 09:35 早盘二次验证后至 10:29；验证不可用则 09:45 起兜底买入；
    · 盘中池 P3/P4 仍受追高上限约束；P5 收盘后信号按次日开盘执行，不因隔夜跳空丢弃。
    """
    c = cfg or load_config()
    if not getattr(c, "entry_window_enabled", True):
        # 兼容旧测试/手工回放：关闭时间窗时仍走旧 P5 队列行为
        pm = dict(price_map or {})
        return _execute_pending_p5(pm, c)

    now = now_bj or store.now_bj()
    trade_date = store.today_yyyymmdd()
    now_min = _ew.minute_of_day(now)
    max_chase = float(getattr(c, "entry_max_chase_pct", 3.0) or 3.0)

    with _PENDING_FLUSH_LOCK:
        from datetime import datetime as _dt

        def _age_days(sd: str) -> Optional[int]:
            try:
                return (_dt.strptime(trade_date, "%Y%m%d") - _dt.strptime(sd, "%Y%m%d")).days
            except (TypeError, ValueError):
                return None

        @store.write_transaction
        def _prep(con: Any) -> Dict[str, Any]:
            items: List[Dict[str, Any]] = []
            expired = 0
            validation_dropped = 0
            window_dropped = 0
            for it in store.load_pending_signals(con, status="PENDING"):
                sd = str(it.get("signal_date") or "")
                age = _age_days(sd)
                p = _ew.normalize_pool(it.get("pool") or "p5")
                if age is None or age > _PENDING_MAX_CALENDAR_DAYS:
                    store.update_pending_signal(con, str(it["pending_id"]), status="EXPIRED",
                                                drop_reason="STALE_OVER_N_DAYS")
                    expired += 1
                    continue
                if p not in _ew.NEXT_DAY_POOLS and sd != trade_date:
                    store.update_pending_signal(con, str(it["pending_id"]), status="EXPIRED",
                                                drop_reason="INTRADAY_SIGNAL_STALE")
                    expired += 1
                    continue
                if p in _ew.NEXT_DAY_POOLS:
                    if sd >= trade_date:
                        continue
                phase = _ew.classify_pool_entry_minute(now_min, p)
                if not phase.get("allowed"):
                    # 未到窗口/错过窗口都保留队列，下一交易日同窗口继续重试；
                    # 仅极端过期（> _PENDING_MAX_CALENDAR_DAYS）才 EXPIRED，不丢信号。
                    continue

                p5_validation = "n/a"
                if p == "p5":
                    try:
                        from core.p5_morning_validation import pending_validation_status

                        p5_validation = pending_validation_status(
                            str(it.get("code") or ""), sd, today_cal=trade_date
                        )
                    except Exception as e:  # noqa: BLE001
                        _log.debug("[模拟盘][p5] 早盘验证读取失败（按不可用处理）: %s", e)
                        p5_validation = "unavailable"
                    if p5_validation == "rejected":
                        store.update_pending_signal(
                            con, str(it["pending_id"]), status="DROPPED",
                            drop_reason="P5_MORNING_VALIDATION_REJECTED",
                        )
                        validation_dropped += 1
                        continue
                    if p5_validation == "unavailable" and now_min < _ew.P5_VALIDATION_FALLBACK_MIN:
                        continue

                items.append({
                    **it, "pool_key": p, "phase": phase, "p5_validation": p5_validation,
                })
            return {
                "items": items, "expired": expired,
                "validation_dropped": validation_dropped,
                "window_dropped": window_dropped,
            }

        prep = _prep()
        items = list(prep.get("items") or [])
        validation_dropped = int(prep.get("validation_dropped") or 0)
        window_dropped = int(prep.get("window_dropped") or 0)
        # 旧字段 window_dropped 仅为兼容保留；分池窗口外改为保留队列次日重试（不丢）。
        if not items:
            return {"executed": 0, "dropped": validation_dropped,
                    "expired": int(prep.get("expired") or 0),
                    "validation_dropped": validation_dropped,
                    "window_dropped": 0, "reason": "NONE_READY"}

        pm = dict(price_map or {})
        open_map: Dict[str, float] = {}
        pre_map: Dict[str, float] = {}
        vwap_map: Dict[str, float] = {}
        # 【2026-12-24 入场时机精确化】对所有待执行票抓全量快照，取当日开盘价/昨收/成交额+量算 VWAP。
        # fetch_realtime_batch 三源均返回 open/high/low/pre_close/volume/amount（volume=股, amount=元）。
        _all_codes = [str(it["code"]) for it in items]
        try:
            from data.api_fetcher import fetch_realtime_batch
            rt = fetch_realtime_batch(_all_codes) or {}
        except Exception as e:  # noqa: BLE001
            rt = {}
            _log.warning("[模拟盘][待执行] 全量实时快照抓取失败（保留队列）: %s", e)
        for code, q in (rt or {}).items():
            code = str(code)
            if not isinstance(q, dict):
                continue
            px = _f(q.get("price"), 0.0)
            if px > 0:
                pm.setdefault(code, px)  # price_map 已有的以它为准，缺失才补
            op = _f(q.get("open"), 0.0)
            if op > 0:
                open_map[code] = op
            pre = _f(q.get("pre_close"), 0.0)
            if pre > 0:
                pre_map[code] = pre
            hi = _f(q.get("high"), 0.0)
            lo = _f(q.get("low"), 0.0)
            amt = _f(q.get("amount"), 0.0)
            vol = _f(q.get("volume"), 0.0)
            if amt > 0 and vol > 0:
                raw_vwap = amt / vol  # amount(元)/volume(股) = 元/股
                # D4: 三源单位夹逼 —— VWAP 必须落在当日 [low*0.99, high*1.01] 内，
                # 否则视为单位错位/脏快照，拒绝该 VWAP 而不喂给 enforce 回踩闸。
                if hi > 0 and lo > 0 and (lo * 0.99 <= raw_vwap <= hi * 1.01):
                    vwap_map[code] = raw_vwap
                else:
                    _obs_append("vwap_anomaly.jsonl", {
                        "ts": _now_bj().isoformat() if hasattr(_now_bj(), "isoformat") else str(_now_bj()),
                        "code": code, "amount": amt, "volume": vol, "vwap_raw": raw_vwap,
                        "low": lo, "high": hi, "price": px, "action": "DROP_VWAP_REF",
                    })
                    _log.warning("[模拟盘][待执行][VWAP异常] %s raw=%.4f 不在[%.3f,%.3f]，跳过VWAP参照",
                                code, raw_vwap, lo, hi)

        # 入场时机参数
        pullback_confirm = bool(getattr(c, "entry_pullback_confirm", True))
        pullback_mode = str(getattr(c, "entry_pullback_mode", "shadow") or "shadow").strip().lower()
        ma5_tol = float(getattr(c, "entry_pullback_ma5_tol_pct", 2.0) or 2.0)
        use_ma5 = bool(getattr(c, "entry_pullback_use_ma5", False))
        vwap_confirm = bool(getattr(c, "entry_vwap_confirm", True))
        vwap_tol = float(getattr(c, "entry_vwap_tol_pct", 0.0) or 0.0)
        chase_all_pools = bool(getattr(c, "entry_chase_all_pools", False))
        ma5_map: Dict[str, float] = {}
        if pullback_confirm and use_ma5:
            try:
                ma5_map = _load_ma_map(None, _all_codes, trade_date, 5) or {}
            except Exception as e:  # noqa: BLE001
                _log.debug("[模拟盘][待执行] MA5 取数失败（回踩确认跳过）: %s", e)

        ready: List[Dict[str, Any]] = []
        dropped_price: List[Dict[str, Any]] = []
        for it in items:
            code = str(it["code"])
            # 【2026-12-24 修复历史未决】队列里 code 可能带 .SH/.SZ 后缀（历史全码兼容），
            # 而行情快照/pm 的 key 是 6 位裸码。查价一律裸码兜底，避免 pm.get 取空 → px<=0 → 永久 PENDING。
            code6 = code.split(".")[0][:6]
            px = float(pm.get(code) or pm.get(code6) or 0.0)
            if px <= 0:
                continue
            raw_px = float(it.get("price_raw") or 0.0)
            open_px = float(open_map.get(code) or open_map.get(code6) or 0.0)
            pre_px = float(pre_map.get(code) or pre_map.get(code6) or 0.0)
            vwap = float(vwap_map.get(code) or vwap_map.get(code6) or 0.0)
            p = str(it.get("pool_key") or "")
            # ① 不追高：锚优先当日开盘价，其次昨收，再退信号入队价（精确「现价 ≤ 开盘×(1+3%)」）
            chase_ref = open_px if open_px > 0 else (pre_px if pre_px > 0 else raw_px)
            if (p not in _ew.NEXT_DAY_POOLS or chase_all_pools) and chase_ref > 0 \
                    and px > chase_ref * (1.0 + max_chase / 100.0):
                it["_drop_reason"] = f"ENTRY_PRICE_CHASE>{max_chase:g}%"
                dropped_price.append(it)
                continue
            # ② 回踩确认（100% 精确口径）：现价须 ≤ VWAP（可叠加 MA5），全池；shadow 只记录不拦
            ref = None
            if vwap_confirm and vwap > 0:
                ref = vwap * (1.0 + vwap_tol / 100.0)
            if use_ma5:
                ma5 = float(ma5_map.get(code) or 0.0)
                if ma5 > 0:
                    r2 = ma5 * (1.0 + ma5_tol / 100.0)
                    ref = r2 if ref is None else min(ref, r2)
            live_pullback_blocked = bool(
                pullback_confirm and ref is not None and px > ref + 1e-9 and pullback_mode == "enforce"
            )
            if pullback_confirm and ref is not None and px > ref + 1e-9:
                if pullback_mode == "enforce":
                    it["_drop_reason"] = "ENTRY_NO_PULLBACK>VWAP_MA5"
                    dropped_price.append(it)
                    continue
                _log.info("[模拟盘][待执行][回踩·shadow] %s 现价%.3f > ref%.3f(vwap=%.3f ma5=%.3f) 放行",
                          code, px, ref, vwap, float(ma5_map.get(code) or 0.0))

            # E3/P1-1 战法意图分闸：逆势/深回踩豁免策略的 VWAP 参照放宽 +0.5%，
            # 其余保持原口径。默认 shadow 只落证据不改 live；enforce 时作为单变量 A/B 生效。
            intent_mode = str(getattr(c, "entry_pullback_intent_gate_mode", "shadow") or "shadow").strip().lower()
            if intent_mode != "off" and ref is not None:
                try:
                    from core import strategy_intent as _si

                    names = [x for x in str(it.get("strategy_names") or "").split(",") if x]
                    ids = [x for x in str(it.get("strategy_ids") or "").split(",") if x]
                    prim = names[0] if names else (ids[0] if ids else "")
                    dom = _si.domain_of(prim) if prim else _si.DOMAIN_TREND
                    relief = sorted(_si.relief_for_hits(names or ids))
                    relaxed = (dom == _si.DOMAIN_COUNTER_TREND
                               or "R_NEAR_MA20" in relief or "R_DEEP_SEA" in relief or "R_DRAWDOWN" in relief)
                    ref_intent = (px * 1.005) if relaxed else ref
                    intent_blocked = bool(pullback_confirm and px > ref_intent + 1e-9)
                    _obs_append("entry_intent_gate_shadow.jsonl", {
                        "ts": str(_now_bj()), "code": code, "pool": p,
                        "strategy": prim, "domain": dom, "relief": relief, "relaxed": relaxed,
                        "px": px, "vwap": vwap, "ref_live": ref, "ref_intent": ref_intent,
                        "live_blocked": live_pullback_blocked, "intent_blocked": intent_blocked,
                        "mode": intent_mode,
                    })
                    if intent_mode == "enforce" and intent_blocked and not live_pullback_blocked:
                        it["_drop_reason"] = "ENTRY_INTENT_VWAP_BLOCK"
                        dropped_price.append(it)
                        continue
                except Exception as e:  # noqa: BLE001
                    _log.debug("[模拟盘][意图分闸] 评估异常（忽略，保持原口径）: %s", e)
            ready.append({**it, "exec_price_hint": px})

        if not ready:
            @store.write_transaction
            def _mark_price_drop(con: Any) -> None:
                for it in dropped_price:
                    store.update_pending_signal(con, str(it["pending_id"]), status="DROPPED",
                                                drop_reason=str(it.get("_drop_reason") or f"ENTRY_PRICE_CHASE>{max_chase:g}%"))
            if dropped_price:
                _mark_price_drop()
            _drop_reasons: Dict[str, int] = {}
            for it in dropped_price:
                _dr = str(it.get("_drop_reason") or f"ENTRY_PRICE_CHASE>{max_chase:g}%")
                _drop_reasons[_dr] = int(_drop_reasons.get(_dr, 0) or 0) + 1
                try:
                    from core.observation import decision_ledger as _dl
                    _dl.emit("entry_gate", pool=str(it.get("pool_key") or ""),
                             code=str(it.get("code") or "")[:6],
                             signal_uid=_dl.signal_uid(it.get("signal_date"), it.get("pool_key"), it.get("code")),
                             status="DROPPED", drop_reason=_dr)
                except Exception:
                    pass
            return {"executed": 0,
                    "dropped": len(dropped_price) + validation_dropped,
                    "expired": int(prep.get("expired") or 0),
                    "validation_dropped": validation_dropped,
                    "window_dropped": 0, "reason": "ENTRY_PRICE_GATE",
                    "drop_reasons": _drop_reasons}

        # group by pool; call engine once per pool to keep batch gates/score-band intact
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for it in ready:
            grouped.setdefault(str(it.get("pool_key") or "p5"), []).append(it)

        total_exec = total_drop = 0
        notes: Dict[str, Any] = {}
        for pk, its in grouped.items():
            sigs: List[Dict[str, Any]] = []
            for it in its:
                ids = [x for x in str(it.get("strategy_ids") or "").split(",") if x]
                names = [x for x in str(it.get("strategy_names") or "").split(",") if x]
                it_phase = it.get("phase") or {}
                sigs.append({
                    "code": str(it["code"]),
                    "name": str(it.get("name") or it["code"]),
                    "price": float(it["exec_price_hint"]),
                    "score": float(it.get("score") or 0.0),
                    "strategy_ids": ids,
                    "strategy_names": names,
                    "pool": pk,
                    "signal_raw": {
                        "pending_from": str(it.get("signal_date") or ""),
                        "p5_obs_only": bool(it.get("is_obs")),
                        "price_raw_prev": float(it.get("price_raw") or 0.0),
                        "entry_phase": it_phase.get("phase"),
                        "entry_window_reason": it_phase.get("reason"),
                        "p5_validation": str(it.get("p5_validation") or "n/a"),
                    },
                })
            try:
                out = _on_signals_tx(pk, sigs, c, allow_new=True)
            except Exception as e:  # noqa: BLE001
                _log.warning("[模拟盘][待执行][%s] 执行异常（保留部分队列）: %s", pk, e)
                notes[pk] = {"error": str(e)[:200]}
                continue
            details = list(out.get("details") or [])
            try:
                _notify_paper_buys_safe(pk, details, c)
            except Exception:
                pass
            bought_codes = {str(d.get("code")) for d in details}
            price_by_code = {str(d.get("code")): d.get("price") for d in details}

            @store.write_transaction
            def _mark(con: Any, its=its, bought_codes=bought_codes, price_by_code=price_by_code) -> Dict[str, int]:
                ex = dr = 0
                for it in its:
                    code = str(it["code"])
                    pid = str(it["pending_id"])
                    if code in bought_codes:
                        store.update_pending_signal(con, pid, status="EXECUTED",
                                                    executed_trade_date=trade_date,
                                                    executed_price=price_by_code.get(code))
                        ex += 1
                        try:
                            from core.observation import decision_ledger as _dl
                            _dl.emit("fill", pool=str(it.get("pool_key") or ""), code=code[:6],
                                     signal_uid=_dl.signal_uid(it.get("signal_date"), it.get("pool_key"), code),
                                     status="EXECUTED", exec_price=price_by_code.get(code))
                        except Exception:
                            pass
                    else:
                        skip = store.find_order_by_code(con, code, trade_date, side="SKIP")
                        reason = str((skip or {}).get("skip_reason") or "ENTRY_NOT_BOUGHT")
                        store.update_pending_signal(con, pid, status="DROPPED", drop_reason=reason)
                        dr += 1
                        try:
                            from core.observation import decision_ledger as _dl
                            _dl.emit("entry_gate", pool=str(it.get("pool_key") or ""), code=code[:6],
                                     signal_uid=_dl.signal_uid(it.get("signal_date"), it.get("pool_key"), code),
                                     status="DROPPED", drop_reason=reason)
                        except Exception:
                            pass
                return {"executed": ex, "dropped": dr}

            marked = _mark()
            total_exec += int(marked["executed"])
            total_drop += int(marked["dropped"])
            notes[pk] = {"candidates": len(its), **marked}

        if dropped_price:
            @store.write_transaction
            def _mark_price_drop2(con: Any) -> None:
                for it in dropped_price:
                    store.update_pending_signal(
                        con, str(it["pending_id"]), status="DROPPED",
                        drop_reason=str(it.get("_drop_reason") or f"ENTRY_PRICE_CHASE>{max_chase:g}%"),
                    )
            _mark_price_drop2()
            total_drop += len(dropped_price)
        total_drop += validation_dropped
        _drop_reasons: Dict[str, int] = {}
        for it in dropped_price:
            _dr = str(it.get("_drop_reason") or f"ENTRY_PRICE_CHASE>{max_chase:g}%")
            _drop_reasons[_dr] = int(_drop_reasons.get(_dr, 0) or 0) + 1
        _log.info(
            "[模拟盘][待执行] executed=%d dropped=%d expired=%d validation_drop=%d pools=%s drop_reasons=%s",
            total_exec, total_drop, int(prep.get("expired") or 0), validation_dropped, notes, _drop_reasons,
        )
        return {"executed": total_exec, "dropped": total_drop,
                "expired": int(prep.get("expired") or 0),
                "validation_dropped": validation_dropped,
                "window_dropped": 0, "pools": notes,
                "drop_reasons": _drop_reasons}


def _pending_codes() -> List[str]:
    """读取队列中仍为 PENDING 的代码（供独立结算钩子补齐报价用）。"""

    @store.write_transaction
    def _tx(con: Any) -> List[str]:
        return [str(it.get("code") or "") for it in store.load_pending_signals(con, status="PENDING")]

    try:
        return [c for c in _tx() if c]
    except Exception as e:  # noqa: BLE001
        _log.debug("[模拟盘][p5→次日] 读取待执行代码失败（已吞）: %s", e)
        return []


def settle_pending_signals(price_map: Optional[Dict[str, float]] = None) -> Dict[str, Any]:
    """对外 API：独立结算 P5 待执行队列（由 paper_tick_job 每 30 秒推进，不依赖任何已退役池）。

    price_map 缺省时用实时行情补齐；永不抛出。
    """
    try:
        c = load_config()
        if not c.enabled:
            return {"executed": 0, "dropped": 0, "expired": 0, "reason": SKIP_DISABLED}
        if bool(getattr(c, "entry_window_enabled", True)):
            return _execute_pending_generic(cfg=c, price_map=price_map)
        pm: Dict[str, float] = dict(price_map or {})
        if not pm:
            codes = _pending_codes()
            if not codes:
                return {"executed": 0, "dropped": 0, "expired": 0, "reason": "NO_PENDING"}
            try:
                from data.api_fetcher import fetch_realtime_batch

                rt = fetch_realtime_batch(codes) or {}
                for code, q in rt.items():
                    try:
                        px = float((q or {}).get("price") or 0.0)
                    except (TypeError, ValueError):
                        px = 0.0
                    if px > 0:
                        pm[str(code)] = px
            except Exception as e:  # noqa: BLE001
                _log.warning("[模拟盘][p5→次日] 实时报价补齐失败（已吞）: %s", e)
        return _execute_pending_p5(pm, c)
    except Exception as e:  # noqa: BLE001
        _log.warning("[模拟盘][p5→次日] 结算外层异常（已吞）: %s", e, exc_info=True)
        return {"executed": 0, "dropped": 0, "expired": 0, "reason": "EXCEPTION", "error": str(e)[:300]}


def load_today_buy_orders(trade_date: Optional[str] = None) -> List[Dict[str, Any]]:
    """读取指定交易日的全部 BUY 订单（用于补推历史买入通知）。

    注意：必须在持有主库写连接的进程内调用（DuckDB 单写者约束）。
    返回订单 dict 列表，按下单时间升序。
    """

    @store.write_transaction
    def _tx(con: Any) -> List[Dict[str, Any]]:
        d = trade_date or store.today_yyyymmdd()
        cur = con.execute(
            "SELECT order_ts, code, name, pool, exec_price, shares, gross_amount, "
            "strategy_ids, strategy_names, signal_score, cash_delta "
            "FROM paper_order WHERE side='BUY' AND trade_date=? ORDER BY order_ts",
            [d],
        )
        cols = [x[0] for x in (cur.description or [])]
        return [{c: r[i] for i, c in enumerate(cols)} for r in cur.fetchall()]

    try:
        return list(_tx() or [])
    except Exception as e:  # noqa: BLE001
        _log.warning("[模拟盘] 读取历史买入订单失败: %s", e)
        return []


def _load_today_stop_take(trade_date: Optional[str] = None) -> Dict[str, Any]:
    """读取指定交易日买入的持仓的止损/止盈价（order 表没有这两列）。"""

    @store.write_transaction
    def _tx(con: Any) -> Dict[str, Any]:
        d = trade_date or store.today_yyyymmdd()
        cur = con.execute(
            "SELECT code, stop_loss_price, take_profit_price FROM paper_position WHERE buy_date=?",
            [d],
        )
        return {str(r[0]): {"stop": r[1], "take": r[2]} for r in cur.fetchall()}

    try:
        return _tx() or {}
    except Exception as e:  # noqa: BLE001
        _log.debug("[模拟盘] 读取止损止盈失败（忽略）: %s", e)
        return {}


def notify_historical_buys(trade_date: Optional[str] = None, cfg: Optional[PaperTradingConfig] = None) -> int:
    """把指定交易日已成交的买入订单补推一条企微汇总。返回推送的笔数。

    用于「新功能上线后，把当天已成交但未推送过的买入补发一次」。
    仅推 BUY 订单，且只推一次（由调用方用状态文件/记忆保证幂等）。
    """
    try:
        c = cfg or load_config()
        if not c.enabled:
            return 0
        orders = load_today_buy_orders(trade_date)
        if not orders:
            return 0
        # 从持仓表补止损/止盈价（order 表没有这两列）
        stop_take = _load_today_stop_take(trade_date)
        buys: List[Dict[str, Any]] = []
        for o in orders:
            code = str(o.get("code") or "")
            name = str(o.get("name") or code)
            px = _f(o.get("exec_price"), 0.0)
            sh = int(_f(o.get("shares"), 0.0))
            # strategy_ids 存的是原子编号（P3-09），strategy_names 存中文标签
            ids_txt = str(o.get("strategy_ids") or "").strip()
            st = stop_take.get(code) or {}
            buys.append({
                "code": code,
                "name": name,
                "shares": sh,
                "price": px,
                "amount": _f(o.get("gross_amount"), px * sh),
                "stop": _f(st.get("stop"), 0.0),
                "take": _f(st.get("take"), 0.0),
                "strategies": [x for x in ids_txt.split(",") if x],
                "cash_after": None,
                "order_ts": str(o.get("order_ts") or ""),
                "pool": str(o.get("pool") or ""),
            })
        _notify_paper_buys_safe("p3(补推)", buys, c)
        return len(buys)
    except Exception as e:  # noqa: BLE001
        _log.warning("[模拟盘] 补推历史买入异常（已吞）: %s", e)
        return 0


def _notify_paper_buys_safe(pool_key: str, buys: List[Dict[str, Any]], cfg: PaperTradingConfig) -> None:
    """模拟盘买入成交后异步推送企业微信；任何异常吞掉，绝不影响交易主链路。

    展示：股票名称(代码) / 买入价 / 买入股数 / 买入金额 / 止损止盈 / 战法 / 剩余现金。
    受三重约束：cfg.notify_buys 开关、全局通知总闸(notification.enabled)、企微总控。
    推送走有界线程池(push_markdown_async)，非阻塞。
    """
    try:
        if not buys:
            return
        if not bool(getattr(cfg, "notify_buys", True)):
            return
        try:
            from core.config_manager import get_notification_config

            ncfg = get_notification_config()
            if not ncfg.get("enabled"):
                return
            url = str(ncfg.get("wechat_webhook_url") or "").strip()
            if not url:
                return
        except Exception as e:  # noqa: BLE001
            _log.debug("[模拟盘] 读取通知配置失败，跳过买入推送: %s", e)
            return
        try:
            from core.master_control import is_wechat_push_master_enabled

            if not is_wechat_push_master_enabled():
                _log.debug("[模拟盘] 企微总控关闭，跳过买入推送")
                return
        except Exception as e:  # noqa: BLE001
            _log.debug("[模拟盘] 企微总控读取异常，继续尝试推送: %s", e)

        try:
            ts = store.now_bj().strftime("%H:%M:%S")
        except Exception:  # noqa: BLE001
            ts = ""
        lines: List[str] = [f"## 📥 模拟盘买入 [{pool_key}] {ts}"]
        for b in buys:
            code = str(b.get("code") or "")
            name = str(b.get("name") or code)
            px = _f(b.get("price"), 0.0)
            sh = int(_f(b.get("shares"), 0.0))
            amt = _f(b.get("amount"), px * sh)
            stop = _f(b.get("stop"), 0.0)
            take = _f(b.get("take"), 0.0)
            lines.append(f"**{name} ({code})**")
            # 补推场景显示真实成交时刻
            ots = str(b.get("order_ts") or "").strip()
            if ots:
                lines.append(f"- 成交时间：{ots}")
            lines.append(f"- 买入价：¥{px:.2f}")
            lines.append(f"- 买入股数：{sh} 股")
            lines.append(f"- 买入金额：¥{amt:,.2f}")
            if stop > 0 and take > 0:
                lines.append(f"- 止损 ¥{stop:.2f} / 止盈 ¥{take:.2f}")
            strat = b.get("strategies") or []
            _strat_txt = ""
            try:
                from core.paper_trading.strategy_labels import format_strategy_line

                _strat_txt = format_strategy_line([str(x) for x in strat])
            except Exception as e:  # noqa: BLE001
                _log.debug("[模拟盘] 战法说明渲染失败，回落纯编号: %s", e)
                _strat_txt = "/".join(str(x) for x in strat if x)
            if _strat_txt:
                lines.append(f"- 战法：{_strat_txt}")
            if b.get("cash_after") is not None:
                lines.append(f"- 剩余现金：¥{_f(b.get('cash_after'), 0.0):,.2f}")
            lines.append("")
        lines.append("> 模拟盘自动成交，仅供策略验证参考，不构成投资建议")
        body = "\n".join(lines).strip()
        from core.notification.gateway import get_wechat_gateway

        get_wechat_gateway(url).push_markdown_async(body)
        _log.info("[模拟盘][%s] 已推送买入企微通知 %d 笔", pool_key, len(buys))
    except Exception as e:  # noqa: BLE001
        _log.warning("[模拟盘] 买入企微推送异常（已吞，不影响交易）: %s", e)


_EXIT_REASON_CN: Dict[str, str] = {
    EXIT_STOP_LOSS: "止损",
    EXIT_TAKE_PROFIT: "止盈",
    EXIT_DAY_DROP: "当日跌幅离场",
    EXIT_DAY_RISE: "当日涨幅离场",
    EXIT_MA20_BREAK: "跌破 MA20",
    EXIT_MA10_LATE_BREAK: "尾盘跌破 MA10",
    EXIT_TIMEOUT: "持有时长到期",
    EXIT_BREAKER: "熔断全清",
    EXIT_EXPERIMENT_END: "实验期结束",
    "STOP": "止损",
    "LEGACY_TP": "止盈",
    "MA20": "跌破 MA20",
    "MA10": "尾盘跌破 MA10",
}


def _format_paper_sell_message(pool_key: str, sells: List[Dict[str, Any]], ts: Optional[str] = None) -> str:
    """模拟盘卖出 → 企微 markdown 文本（纯函数，可单测）。"""
    lines: List[str] = [f"## 📤 模拟盘卖出 [{pool_key}] {ts or ''}".rstrip()]
    for s in (sells or []):
        code = str(s.get("code") or "")
        name = str(s.get("name") or code)
        px = _f(s.get("price"), 0.0)
        sh = int(_f(s.get("shares"), 0.0))
        amt = _f(s.get("amount"), px * sh)
        pnl = _f(s.get("pnl"), 0.0)
        pnl_pct = _f(s.get("pnl_pct"), 0.0) * 100.0
        lines.append(f"**{name} ({code})**")
        lines.append(f"- 卖出价：¥{px:.2f}")
        lines.append(f"- 卖出股数：{sh} 股")
        lines.append(f"- 卖出金额：¥{amt:,.2f}")
        lines.append(f"- 盈亏：¥{pnl:+,.2f}（{pnl_pct:+.2f}%）")
        reason_raw = str(s.get("reason") or "").strip()
        reason_cn = _EXIT_REASON_CN.get(reason_raw, reason_raw or "—")
        lines.append(f"- 出场原因：{reason_cn}")
        hd = s.get("holding_days")
        if hd is not None:
            lines.append(f"- 持有天数：{hd} 个交易日")
        strat = s.get("strategies") or []
        _strat_txt = ""
        try:
            from core.paper_trading.strategy_labels import format_strategy_line

            _strat_txt = format_strategy_line([str(x) for x in strat])
        except Exception:  # noqa: BLE001
            _strat_txt = "/".join(str(x) for x in strat if x)
        if _strat_txt:
            lines.append(f"- 战法：{_strat_txt}")
        if s.get("cash_after") is not None:
            lines.append(f"- 剩余现金：¥{_f(s.get('cash_after'), 0.0):,.2f}")
        lines.append("")
    lines.append("> 模拟盘自动成交，仅供策略验证参考，不构成投资建议")
    return "\n".join(lines).strip()


def _notify_paper_sells_safe(pool_key: str, sells: List[Dict[str, Any]], cfg: PaperTradingConfig) -> None:
    """模拟盘卖出成交后异步推送企业微信；异常吞掉，绝不影响交易主链路。

    受三重约束：cfg.notify_sells 开关、全局通知总闸(notification.enabled)、企微总控。
    与买入推送同一网关与线程池（push_markdown_async），非阻塞。
    """
    try:
        if not sells:
            return
        if not bool(getattr(cfg, "notify_sells", True)):
            return
        try:
            from core.config_manager import get_notification_config

            ncfg = get_notification_config()
            if not ncfg.get("enabled"):
                return
            url = str(ncfg.get("wechat_webhook_url") or "").strip()
            if not url:
                return
        except Exception as e:  # noqa: BLE001
            _log.debug("[模拟盘] 读取通知配置失败，跳过卖出推送: %s", e)
            return
        try:
            from core.master_control import is_wechat_push_master_enabled

            if not is_wechat_push_master_enabled():
                _log.debug("[模拟盘] 企微总控关闭，跳过卖出推送")
                return
        except Exception as e:  # noqa: BLE001
            _log.debug("[模拟盘] 企微总控读取异常，继续尝试卖出推送: %s", e)
        try:
            ts = store.now_bj().strftime("%H:%M:%S")
        except Exception:  # noqa: BLE001
            ts = ""
        body = _format_paper_sell_message(pool_key, sells, ts=ts)
        from core.notification.gateway import get_wechat_gateway

        get_wechat_gateway(url).push_markdown_async(body)
        _log.info("[模拟盘][%s] 已推送卖出企微通知 %d 笔", pool_key, len(sells))
    except Exception as e:  # noqa: BLE001
        _log.warning("[模拟盘] 卖出企微推送异常（已吞，不影响交易）: %s", e)


def _notify_paper_sells_from_out(out: Dict[str, Any], cfg: PaperTradingConfig) -> None:
    """把 _on_tick_tx 的卖出明细按 pool 分组推送企微（异常全吞）。"""
    try:
        details = list((out or {}).get("sold_details") or [])
        if not details:
            return
        groups: Dict[str, List[Dict[str, Any]]] = {}
        for d in details:
            groups.setdefault(str(d.get("pool") or "模拟盘"), []).append(d)
        for pk, sells in groups.items():
            _notify_paper_sells_safe(pk, sells, cfg)
    except Exception as e:  # noqa: BLE001
        _log.warning("[模拟盘] 卖出一组推送异常（已吞）: %s", e)


def on_signals(pool_key: str, rows: Any, *, cfg: Optional[PaperTradingConfig] = None, allow_new: bool = True) -> Dict[str, Any]:
    """消费扫描结果：过滤 → 排序 → 买入/排队。永不抛出。

    pool_key: 'p3' / 'p4' / 'p5' / 'panel'
      · p3/p4（分时可用池）：正式行 → 当日按行内现价模拟买入；
      · p5（盘后池）：正式行 → 入「待执行队列」，次日结算，
        避免盘后按收盘价成交的前视偏差
    rows: run_scan_engine 返回的正式行 list
    """
    c = cfg or load_config()
    pk = str(pool_key or "").strip().lower()
    try:
        if pk not in ("p3", "p4", "p5", "panel"):
            return {"pool": pk, "bought": 0, "skipped": 0, "reason": "INVALID_POOL"}
        if not c.enabled or not allow_new:
            return {"pool": pk, "bought": 0, "skipped": 0, "reason": SKIP_DISABLED}
        sigs: List[Dict[str, Any]] = []
        for row in (rows or []):
            sig = parse_signal_row(row)
            if sig is not None:
                sig["pool"] = pk
                sigs.append(sig)
        # 2026-12-21B 用户口径：分池买入时点。
        # P3 10:30–14:29；P4 14:30–14:56；P5 次日 09:35 验证后–10:29；窗口外只入队、不丢信号。
        if bool(getattr(c, "entry_window_enabled", True)):
            from core.paper_trading import entry_window as _entry_window
            now = store.now_bj()
            phase = _entry_window.classify_pool_entry_time(now, pk)
            if not phase.get("allowed"):
                if pk == "p5":
                    out = _queue_pending_p5(sigs, c)
                    _log.info("[模拟盘][p5] 买入窗口外入队=%d（%s）", int(out.get("pending") or 0), phase.get("reason"))
                    return out
                if pk in ("p3", "p4", "panel"):
                    return _queue_pending_generic(pk, sigs, c, reason=str(phase.get("reason")))
            else:
                # 到窗口后先执行积压队列（同一批信号里，先处理更早的信号，再处理新信号）
                try:
                    _execute_pending_generic(cfg=c, now_bj=now)
                except Exception as e:  # noqa: BLE001
                    _log.debug("[模拟盘][待执行] 窗口内结算异常（已吞）: %s", e)
        if pk == "p5":
            out = _queue_pending_p5(sigs, c)
            _log.info(
                "[模拟盘][p5] 入队=%d（次日 09:35 验证后–10:29；验证缺失 09:45 兜底）| 红牌拦截=%d 情绪拦截=%d",
                int(out.get("pending") or 0),
                int(out.get("blocked_red") or 0),
                int(out.get("blocked_h1") or 0),
            )
            return out
        if not sigs:
            return {"pool": pk, "bought": 0, "skipped": 0, "reason": "NO_SIGNAL"}
        out = _on_signals_tx(pk, sigs, c, allow_new=True)
        _log.info(
            "[模拟盘][%s] 候选=%d 买入=%d 跳过=%d 现金=%.2f",
            pk, len(sigs), int(out.get("bought") or 0), int(out.get("skipped") or 0), _f(out.get("cash"), 0.0),
        )
        # 买入成交 → 企微实时通知（异步、异常隔离，不影响扫描/交易）
        try:
            _notify_paper_buys_safe(pk, list(out.get("details") or []), c)
        except Exception as e:  # noqa: BLE001
            _log.debug("[模拟盘] 买入推送外层异常（已吞）: %s", e)
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("[模拟盘][%s] on_signals 异常（已吞，不影响扫描）: %s", pk, e, exc_info=True)
        return {"pool": pk, "bought": 0, "skipped": 0, "reason": "EXCEPTION", "error": str(e)[:300]}


# ==================== 对外 API：卖出监控 ====================

def _is_limit_down_locked(price: float, pre_close: float, code: str, name: str) -> bool:
    """跌停封板判定：现价 ≤ 跌停价。

    【V30.4 2026-10-18】跌停价改用 Decimal ROUND_HALF_UP 按 0.01 元取整，
    并去掉 1.001 浮点容差 —— 交易所的跌停价就是分位整数，用浮点比例判断会
    在 9.045 这类价格上误判（原公式算出 9.0449999 < 真实跌停价 9.05）。
    【V30.5 2026-10-18】新股上市初期（名称 N/C/U/D 开头，或上市前 5 个交易日）
    不设涨跌幅，不能套用涨跌停价判定卖出。
    """
    if pre_close <= 0:
        return False
    # 新股上市初期无涨跌幅窗口（上市首日 N/C/U/D 开头，或上市前 5 个交易日）
    if is_no_limit_stock(code, name):
        return False
    board = board_of(code)
    if is_st_stock(name):
        amp = float(ST_LIMIT_PCT_BY_BOARD.get(board, 5.0))
    else:
        amp = float(LIMIT_PCT_BY_BOARD.get(board, 10.0))
    down_price = limit_price(pre_close, -amp)
    return float(price) <= down_price


def _suspended(price: float, volume: Any) -> bool:
    """停牌判定：价格有效但成交量为 0 且无成交额 → 视为停牌/无流动性。"""
    if price <= 0:
        return True
    try:
        v = _f(volume, 0.0)
    except Exception:  # noqa: BLE001
        return False
    return v <= 0


def _limit_up_price(pre_close: float, code: str, name: str, *, no_limit: Optional[bool] = None) -> float:
    if no_limit if no_limit is not None else is_no_limit_stock(code, name):
        return float("inf")
    board = board_of(code)
    amp = float(ST_LIMIT_PCT_BY_BOARD.get(board, 5.0)) if is_st_stock(name) else float(
        LIMIT_PCT_BY_BOARD.get(board, 10.0)
    )
    return limit_price(pre_close, amp)


def _is_limit_up_locked(
    price: float,
    pre_close: float,
    code: str,
    name: str,
    *,
    no_limit: Optional[bool] = None,
) -> bool:
    """涨停封板判定：现价 >= 涨停价 —— 涨停板上买不到，必须跳过买入。"""
    if pre_close <= 0:
        return False
    return float(price) >= _limit_up_price(pre_close, code, name, no_limit=no_limit)


def _ma_avg(closes: List[float], period: int) -> float:
    """近 period 个收盘的简单均值；有效样本不足 period 根返回 0.0（规则不适用——宁可不卖，不误卖）。"""
    vals: List[float] = []
    for x in (closes or []):
        try:
            fv = float(x or 0.0)
        except (TypeError, ValueError):
            continue
        if fv > 0.0:
            vals.append(fv)
    if period <= 0 or len(vals) < int(period):
        return 0.0
    return sum(vals[: int(period)]) / float(int(period))


def _load_ma_map(con: Any, codes: List[str], today: str, period: int) -> Dict[str, float]:
    """批量取 {code: MA(period)}（截至昨日收盘口径，不含当日未完成 K 线）。

    【2026-11-19 P0 修复】两个叠加 bug 曾让本函数每一拍都抛 BinderException 并被吞掉：
      ① 生产库 daily_data 的代码列名是 ts_code（带 .SH/.SZ/.BJ 后缀），不是 code；
      ② 事务内吞掉失败语句会把整个 write_transaction 置为 aborted，下一句
         update_position_quote 必然抛 "Current transaction is aborted" ——
         整拍监控全灭（现价不落库，止损/止盈/破均线/当日涨跌幅规则全部失效）。
    修法：改用独立只读连接取数（失败最多丢均线规则，绝不污染写事务），
    并按 ts_code 归一化（剥后缀）与持仓 code 匹配，trade_date 统一去横杠比较。
    """
    if not codes or int(period) <= 0:
        return {}
    bare_to_raw = {str(c).split(".")[0]: str(c) for c in codes if str(c)}
    if not bare_to_raw:
        return {}
    try:
        from data.db_core import get_read_conn

        with get_read_conn(read_only=True) as rcon:
            has_tbl = rcon.execute(
                "SELECT 1 FROM information_schema.tables WHERE table_name = 'daily_data' LIMIT 1"
            ).fetchone()
            if not has_tbl:
                return {}
            ph = ",".join(["?"] * len(bare_to_raw))
            rows = rcon.execute(
                "SELECT code6, close FROM ("
                "  SELECT regexp_replace(CAST(ts_code AS VARCHAR), '\\.?[A-Z]+$', '') AS code6, close,"
                "         ROW_NUMBER() OVER (PARTITION BY regexp_replace(CAST(ts_code AS VARCHAR), '\\.?[A-Z]+$', '')"
                "                        ORDER BY REPLACE(CAST(trade_date AS VARCHAR), '-', '') DESC) rn"
                "  FROM daily_data"
                f"  WHERE regexp_replace(CAST(ts_code AS VARCHAR), '\\.?[A-Z]+$', '') IN ({ph})"
                "    AND REPLACE(CAST(trade_date AS VARCHAR), '-', '') < ?"
                ") t WHERE rn <= ?",
                [*bare_to_raw.keys(), str(today), int(period)],
            ).fetchall()
    except Exception as e:  # noqa: BLE001
        _log.debug("[模拟盘] 均线取数失败（本次跳过均线规则）: %s", e)
        return {}
    agg: Dict[str, List[float]] = {}
    for code6, close in rows:
        try:
            v = float(close or 0.0)
        except (TypeError, ValueError):
            v = 0.0
        if v > 0.0:
            agg.setdefault(str(code6), []).append(v)
    out: Dict[str, float] = {}
    for c6, vals in agg.items():
        ma = _ma_avg(vals, int(period))
        raw = bare_to_raw.get(c6)
        if ma > 0.0 and raw:
            out[raw] = ma
    return out


def _atr_exit_decision(
    *,
    pos: Dict[str, Any],
    price: float,
    day_high: float,
    day_low: float,
    today: str,
    now_minute: int,
    late_minute: int,
    ma20_late_minute: int = 890,
    ma20_map: Dict[str, float],
    ma10_map: Dict[str, float],
    ma_enabled: bool,
    pre_close: float,
    cfg: PaperTradingConfig,
):
    """ATR 阶梯仓位的本拍出场决策（纯判定，不改库）。

    把「持仓行里持久化的分批状态」翻译成 exit_rules_v3.decide_exit 的入参。
    任何一项状态缺失都按「该腿尚未消化」处理 —— 保守方向是「还不卖」，
    而不是「再卖一次」：重复卖同一腿是真实的资金错误（超卖），
    晚卖一腿最多是少赚几个点。
    """
    from core.paper_trading import exit_rules_v3 as _x3

    buy_px = _f(pos.get("buy_price_exec"), 0.0) or _f(pos.get("buy_price_raw"), 0.0)
    width = _f(pos.get("stop_width_pct"), 0.0)
    if buy_px <= 0 or width <= 0:
        # 状态不全（理论上不该发生）：退回硬止损，至少不会让仓位裸奔
        stop_px = _f(pos.get("stop_loss_price"), 0.0)
        if stop_px > 0:
            fill = _touch_stop_fill(price, day_low, stop_px)
            if fill is not None:
                return _x3.ExitDecision(
                    leg=_x3.LEG_STOP, fill_px=float(fill),
                    shares=int(pos.get("shares") or 0), close_all=True,
                    reason_code="STOP_LOSS",
                )
        return None

    shares_held = int(pos.get("shares") or 0)
    leg1_done = bool(pos.get("leg1_done"))
    leg2_done = bool(pos.get("leg2_done"))
    ma20 = _f(ma20_map.get(str(pos.get("code"))), 0.0) if ma_enabled else 0.0
    ma10 = _f(ma10_map.get(str(pos.get("code"))), 0.0) if ma_enabled else 0.0

    # 时间止损要「持有交易日数」：日历日差会高估（周末/停牌），
    # 用交易日索引，取不到就退化为自然日差（宁可晚一天，不早一天误杀）。
    td_held = _trade_day_index_since(str(pos.get("buy_date") or ""), str(today))
    if td_held is None:
        td_held = _holding_days(str(pos.get("buy_date") or ""), str(today))

    day_drop_px = 0.0
    day_rise_px = 0.0
    _mode = str(getattr(cfg, "day_exit_mode", "shadow") or "shadow").strip().lower()
    if _mode == "enforce":
        ref = pre_close if pre_close > 0 else _resolve_pre_close({"code": pos.get("code")}, today)
        if ref > 0:
            _dp = float(getattr(cfg, "day_drop_exit_pct", 0.0) or 0.0)
            if _dp < 0:
                day_drop_px = round_price(ref * (1.0 + _dp / 100.0))
            _rp = float(getattr(cfg, "day_rise_exit_pct", 0.0) or 0.0)
            if _rp > 0:
                day_rise_px = round_price(ref * (1.0 + _rp / 100.0))

    return _x3.decide_exit(
        price=price,
        day_high=day_high,
        day_low=day_low,
        shares_held=shares_held,
        entry_price=buy_px,
        width_pct=width,
        stop_px=_f(pos.get("stop_loss_price"), 0.0),
        leg1_px=_f(pos.get("leg1_price"), 0.0),
        leg2_px=_f(pos.get("leg2_price"), 0.0),
        leg1_shares=int(pos.get("leg1_shares") or 0),
        leg2_shares=int(pos.get("leg2_shares") or 0),
        breakeven_px=_f(pos.get("breakeven_price"), 0.0),
        atr_abs=_f(pos.get("atr_abs"), 0.0),
        peak_price=_f(pos.get("peak_price_since_buy"), 0.0) or price,
        leg1_done=leg1_done,
        leg2_done=leg2_done,
        trading_days_held=int(td_held or 0),
        time_stop_days=int(getattr(cfg, "time_stop_days", 3) or 0),
        time_stop_min_r=float(getattr(cfg, "time_stop_min_r", 0.5) or 0.0),
        trail_k=float(getattr(cfg, "trail_k_atr", 1.5) or 1.5),
        sellable=True,   # T+1 由调用方判（它还要记录 skip 原因）
        ma20=ma20,
        ma10=ma10,
        ma10_late=bool(ma_enabled and now_minute >= late_minute),
        ma20_late=bool(ma_enabled and now_minute >= ma20_late_minute),
        day_drop_px=day_drop_px,
        day_rise_px=day_rise_px,
        timeout=_should_force_timeout(
            str(pos.get("buy_date") or ""), today, getattr(cfg, "max_hold_days", 0)
        ),
        ma_after_breakeven_only=bool(getattr(cfg, "ma_after_breakeven_only", True)),
    )


def _atr_execute_exit(
    con: Any,
    pos: Dict[str, Any],
    *,
    decision: Any,
    price: float,
    day_high: float,
    day_low: float,
    order_ts: str,
    today: str,
    pre_close: float,
    cash: float,
    cfg: PaperTradingConfig,
    sold_details: Optional[List[Dict[str, Any]]] = None,
) -> float:
    """执行一笔 ATR 阶梯卖出（可能只卖一腿）。返回更新后的现金。

    对账恒等式（每一腿各自成立）：
      cost_released = 剩余 net_cost × (卖出股数 / 卖出前股数)
      pnl           = 卖出现金流入 − cost_released
      Σ(各腿 pnl)   = 整笔交易净盈亏   ← 这是分腿记账正确的唯一定义
    """
    from core.paper_trading import exit_rules_v3 as _x3

    code = str(pos.get("code"))
    name = str(pos.get("name") or "")
    shares_before = int(pos.get("shares") or 0)
    qty = min(int(decision.shares), shares_before)
    if qty <= 0:
        return cash
    exec_price = apply_slippage(float(decision.fill_px or price), "SELL", cfg.slippage_pct)
    fee = compute_fee(
        price=exec_price,
        shares=qty,
        side="SELL",
        commission_rate=cfg.commission_rate,
        commission_min=cfg.commission_min,
        stamp_tax_rate=cfg.stamp_tax_rate,
        transfer_fee_rate=cfg.transfer_fee_rate,
    )
    net_cost = _f(pos.get("net_cost"), 0.0)
    cost_released = net_cost * (float(qty) / float(shares_before)) if shares_before > 0 else net_cost
    pnl = fee.cash_delta - cost_released
    pnl_pct = (pnl / cost_released) if cost_released > 0 else 0.0
    buy_px = _f(pos.get("buy_price_exec"), 0.0) or _f(pos.get("buy_price_raw"), 0.0)
    width = _f(pos.get("stop_width_pct"), 0.0)

    # MFE / MAE / 捕获率（腿级也要记：第一腿的捕获率才是最该看的那个数）
    _peak = max(
        _f(pos.get("peak_price_since_buy"), 0.0),
        _f(pos.get("max_price_since_buy"), 0.0),
        price, day_high,
    )
    _min_raw = _f(pos.get("min_price_since_buy"), 0.0)
    _min_cands = [v for v in (_min_raw if _min_raw > 0 else None, day_low, price) if v and v > 0]
    _min_since = min(_min_cands) if _min_cands else price
    mfe_pct = ((_peak / buy_px) - 1.0) * 100.0 if buy_px > 0 else None
    mae_pct = ((_min_since / buy_px) - 1.0) * 100.0 if buy_px > 0 else None
    r_mult = _x3.r_multiple(pnl_pct=pnl_pct, width_pct=width) if width > 0 else None
    capture = _x3.mfe_capture_ratio(
        realized_pct=pnl_pct * 100.0, mfe_pct=float(mfe_pct or 0.0)
    )

    note = (
        f"last={price:.3f} exec={exec_price:.3f} leg={decision.leg} "
        f"w={width*100:.2f}%"
    )
    if r_mult is not None:
        note += f" r={r_mult:+.2f}R"
    if pre_close > 0:
        note += f" dchg={(price / pre_close - 1.0) * 100.0:.2f}%"
    if mfe_pct is not None and mae_pct is not None:
        note += f" mfe={mfe_pct:.2f}% mae={mae_pct:.2f}%"
    if capture is not None:
        note += f" cap={capture:.2f}"

    cash += fee.cash_delta
    seq = _next_seq(con, today, code)
    store.insert_order(
        con,
        {
            "order_id": _order_id("S", today, code, seq),
            "client_order_id": f"{ACCOUNT_ID}|{code}|SELL|{today}|{seq}",
            "side": "SELL",
            "order_ts": order_ts,
            "trade_date": today,
            "pool": str(pos.get("pool") or ""),
            "code": code,
            "name": name,
            "strategy_ids": str(pos.get("strategy_ids") or ""),
            "strategy_names": str(pos.get("strategy_names") or ""),
            "signal_score": _f(pos.get("signal_score"), 0.0),
            "entry_phase": str(pos.get("entry_phase") or ""),
            "exec_price": exec_price,
            "shares": int(qty),
            "gross_amount": fee.gross_amount,
            "commission": fee.commission,
            "stamp_tax": fee.stamp_tax,
            "transfer_fee": fee.transfer_fee,
            "total_fee": fee.total_fee,
            "cash_delta": fee.cash_delta,
            "buy_price_raw": buy_px,
            "pnl": pnl,
            "pnl_pct": pnl_pct,
            "holding_days": _holding_days(str(pos.get("buy_date") or ""), today),
            "exit_reason": str(decision.reason_code or decision.leg),
            "skip_reason": None,
            "note": note,
            "mfe_pct": mfe_pct,
            "mae_pct": mae_pct,
            "both_touched": False,
            # 【P0 2026-11-30】版本戳继承「仓位进场版本」而非当前配置：
            # 11-30 前建的 legacy 仓在新版本期被卖出时，流水仍盖旧戳 → 归因表里
            # 它永远留在旧版本桶（对照组），不会因为「卖出发生在新版本」被混入主组。
            "rule_version": str(pos.get("rule_version") or getattr(cfg, "rule_version", "") or ""),
            "sizing_scheme": str(pos.get("sizing_scheme") or ""),
            # 【2026-11-27】腿级归因
            "exit_leg": str(decision.leg),
            "exit_mode": "atr",
            "r_multiple": r_mult,
            "peak_price": _peak,
            "mfe_capture_ratio": capture,
            "sector": str(pos.get("sector") or ""),
            "regime_primary": str(pos.get("regime_primary") or ""),
            "regime_sentiment": str(pos.get("regime_sentiment") or ""),
            "position_key": str(pos.get("position_key") or f"{code}|{pos.get('buy_date') or today}"),
        },
    )
    remaining = shares_before - qty
    if remaining <= 0:
        store.delete_position(con, code)
        _log.info(
            "[模拟盘][atr] 清仓 %s %s qty=%d price=%.3f leg=%s pnl=%.2f (%.2f%%)",
            code, name, qty, exec_price, decision.leg, pnl, pnl_pct * 100.0,
        )
    else:
        store.apply_partial_exit(
            con, code,
            sold_shares=int(qty),
            remaining_shares=int(remaining),
            cost_released=float(cost_released),
            new_stop_px=decision.new_stop_px,
            mark_leg1_done=bool(decision.mark_leg1_done),
            mark_leg2_done=bool(decision.mark_leg2_done),
            last_price=price,
            price_ts=order_ts,
            peak_price=_peak,
        )
        _log.info(
            "[模拟盘][atr] 分批卖出 %s %s qty=%d/%d price=%.3f leg=%s pnl=%.2f (%.2f%%) 剩余=%d 新止损=%s",
            code, name, qty, shares_before, exec_price, decision.leg, pnl, pnl_pct * 100.0,
            remaining, f"{decision.new_stop_px:.3f}" if decision.new_stop_px else "不变",
        )
    if sold_details is not None:
        try:
            sold_details.append({
                "pool": str(pos.get("pool") or ""),
                "code": code,
                "name": name,
                "price": float(exec_price),
                "shares": int(qty),
                "amount": float(fee.gross_amount),
                "pnl": float(pnl),
                "pnl_pct": float(pnl_pct),
                "reason": str(decision.reason_code or decision.leg),
                "holding_days": _holding_days(str(pos.get("buy_date") or ""), today),
                "strategies": [x for x in str(pos.get("strategy_ids") or "").split(",") if x],
                "cash_after": float(cash),
                "exit_mode": "atr",
                "leg": str(decision.leg),
            })
        except Exception:  # noqa: BLE001
            pass
    return cash


_LEGACY_LEG_MAP = {
    EXIT_STOP_LOSS: "STOP",
    EXIT_TAKE_PROFIT: "LEGACY_TP",
    EXIT_DAY_DROP: "DAY_DROP",
    EXIT_DAY_RISE: "DAY_RISE",
    EXIT_MA20_BREAK: "MA20",
    EXIT_MA10_LATE_BREAK: "MA10",
    EXIT_TIMEOUT: "TIMEOUT",
    EXIT_EXPERIMENT_END: "TIMEOUT",
}


def _legacy_leg_label(reason: Any) -> Optional[str]:
    """把 legacy 的 exit_reason 映射到统一的腿标签（归因按腿分桶的唯一口径）。"""
    return _LEGACY_LEG_MAP.get(str(reason or "").strip().upper())


def _strategy_ids_of(obj: Any) -> List[str]:
    """从仓位/信号里取原子战法 id 列表（兼容 list 与逗号串）。"""
    raw = obj.get("strategy_ids") if isinstance(obj, dict) else obj
    if isinstance(raw, (list, tuple, set)):
        return [str(x).strip().upper() for x in raw if str(x).strip()]
    return [x.strip().upper() for x in str(raw or "").split(",") if x.strip()]


def _intraday_breaker_probe(
    con: Any,
    cfg: PaperTradingConfig,
    now: datetime,
    quotes: Dict[str, Dict[str, Any]],
    positions: List[Dict[str, Any]],
    cash: float,
) -> bool:
    """【2026-12-01 U3b】盘中 NAV 代理熔断探针（绝对降级口径）。

    · NAV 代理 = cash + Σ(最新报价价 × 持股)；对照上一交易日收盘权益
      （paper_equity_daily 中 trade_date < 今日的最新一行 = 昨收；15:05 结算前今日行不存在）。
    · 黄灯 ≤ cb_warn_pct（默认 -2.0%）：只写状态 + 告警一次，不拦新开、不清仓。
    · 全清 ≤ cb_intraday_full_exit_pct（默认 -3.5%）：每交易日只触发一次 force；
      14:55（now_minute>=895）后触发改为挂次日（pending_next_day，由次日首拍执行）。
    · 卖不掉的（停牌/跌停/T+1）循环内已 skip，尾部再写 pending_next_day 兜底。
    · 指数实时不可得 → 签字版降级口径：绝对值 + mode=absolute_degraded。
    返回 True 表示本拍执行全清（调用方按 _breaker_force 处理）。
    """
    try:
        import json as _json
        import os as _os

        _root = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
        _path = _os.path.join(_root, "data", "runtime", "state", "intraday_breaker.json")
        _today = now.strftime("%Y%m%d")
        try:
            with open(_path, "r", encoding="utf-8") as f:
                _state: Dict[str, Any] = _json.load(f) or {}
        except Exception:  # noqa: BLE001
            _state = {}
        _prev_total = 0.0
        try:
            _r = con.execute(
                "SELECT total_asset FROM paper_equity_daily WHERE trade_date < ? "
                "ORDER BY trade_date DESC LIMIT 1",
                [_today],
            ).fetchone()
            _prev_total = float(_r[0]) if _r and _r[0] is not None else 0.0
        except Exception:  # noqa: BLE001
            _prev_total = 0.0
        if _prev_total <= 0:
            return False
        _nav = float(cash or 0.0)
        for _p in positions or []:
            _q = (quotes or {}).get(str(_p.get("code") or "")) or {}
            _px = _f(_q.get("price"), 0.0) or _f(_p.get("last_price"), 0.0)
            try:
                _nav += float(_px) * int(_p.get("shares") or 0)
            except Exception:  # noqa: BLE001
                continue
        _day_pct = (_nav / _prev_total - 1.0) * 100.0
        _warn_pct = float(getattr(cfg, "cb_warn_pct", -2.0) or -2.0)
        _full_pct = float(getattr(cfg, "cb_intraday_full_exit_pct", -3.5) or -3.5)
        _now_minute = int(now.hour * 60 + now.minute)
        _force = False
        _changed = False
        if _state.get("trade_date") != _today:
            # 新交易日：继承昨日 14:55 后挂的全清（今日首拍执行）
            _force = bool(_state.get("pending_next_day"))
            _state = {
                "trade_date": _today, "pending_next_day": False, "full_exit_done": False,
                "warn_notified": False, "inherit_pending": _force,
            }
            _changed = True
        if (not _state.get("pending_next_day")) and (not _state.get("full_exit_done")) and _day_pct <= _full_pct:
            if _now_minute < 895:
                _force = True
                _state["full_exit_done"] = True
            else:
                _state["pending_next_day"] = True
            _state["full_exit_trigger_pct"] = round(_day_pct, 3)
            _changed = True
        if _day_pct <= _warn_pct and not _state.get("warn_notified"):
            _state["warn_notified"] = True
            _state["warn_pct"] = round(_day_pct, 3)
            _changed = True
            try:
                from core.config_manager import get_notification_config
                from core.notification.gateway import get_wechat_gateway

                _ncfg = get_notification_config()
                _url = str(_ncfg.get("wechat_webhook_url") or "").strip()
                if _ncfg.get("enabled") and _url:
                    get_wechat_gateway(_url).push_markdown_async(
                        f"## 黄灯：盘中 NAV 代理 {_day_pct:+.2f}% ≤ {_warn_pct}%\n"
                        "> 仅展示告警，不拦新开、不清仓（三级熔断：-2.5% 停新开 / -3.5% 全清）。"
                    )
            except Exception:  # noqa: BLE001
                pass
        _state["nav_proxy"] = round(_nav, 2)
        _state["prev_total"] = round(_prev_total, 2)
        _state["day_pct"] = round(_day_pct, 3)
        _state["mode"] = "absolute_degraded"  # 指数实时不可得时的签字版降级口径
        _state["last_check"] = now.strftime("%Y-%m-%d %H:%M:%S")
        if _force:
            _state["force_ts"] = _state["last_check"]
            _log.warning(
                "[模拟盘] 盘中 NAV 代理 %+.2f%% ≤ %.2f%% → 触发全清（%s）",
                _day_pct, _full_pct, EXIT_BREAKER,
            )
        if _changed or True:
            try:
                _os.makedirs(_os.path.dirname(_path), exist_ok=True)
                with open(_path, "w", encoding="utf-8") as f:
                    _json.dump(_state, f, ensure_ascii=False, indent=2)
            except Exception:  # noqa: BLE001
                pass
        return bool(_force)
    except Exception as e:  # noqa: BLE001 —— 探针失败按「不触发」，绝不影响正常监控
        _log.debug("[模拟盘] 盘中熔断探针异常（按不触发）: %s", e)
        return False


@store.write_transaction
def _on_tick_tx(
    con: Any,
    quotes: Dict[str, Dict[str, Any]],
    today: str,
    cfg: PaperTradingConfig,
    now_bj: Optional[datetime] = None,
) -> Dict[str, Any]:
    now = now_bj or store.now_bj()
    order_ts = now.strftime("%Y-%m-%d %H:%M:%S")
    positions = store.load_positions(con)
    if not positions:
        return {"checked": 0, "sold": 0, "held": 0, "skipped": []}
    # 【2026-11-18】破均线离场：批量取 MA20 / MA10（截至昨日收盘口径；每拍一次，20 只量级开销可忽略）
    ma_enabled = bool(getattr(cfg, "ma_exit_enabled", False))
    ma20_map: Dict[str, float] = {}
    ma10_map: Dict[str, float] = {}
    if ma_enabled:
        _pos_codes = [str(p.get("code") or "") for p in positions if p.get("code")]
        ma20_map = _load_ma_map(con, _pos_codes, today, int(getattr(cfg, "ma_break_exit_period", 20) or 20))
        ma10_map = _load_ma_map(con, _pos_codes, today, int(getattr(cfg, "ma10_late_exit_period", 10) or 10))
    late_minute = int(getattr(cfg, "ma_late_check_minute", 895) or 895)
    ma20_late_minute = int(getattr(cfg, "ma20_late_check_minute", 890) or 890)
    # 【2026-11-19 审计补丁A·MA可观测性】均线覆盖数进返回值；覆盖 <80% 持仓数就 WARN。
    # 背景：_load_ma_map 失败曾是静默 _log.debug + 返回 {} → 均线规则无声死亡，
    # 心跳里看不出「规则已经不生效」。这里把覆盖率显式化。
    ma20_cov = len(ma20_map) if ma_enabled else 0
    ma10_cov = len(ma10_map) if ma_enabled else 0
    if ma_enabled and positions and (ma20_cov < 0.8 * len(positions) or ma10_cov < 0.8 * len(positions)):
        _log.warning(
            "[模拟盘] 均线覆盖不足（破均线规则可能静默失效）: MA20 %d/%d, MA10 %d/%d —— 检查只读连接/daily_data",
            ma20_cov, len(positions), ma10_cov, len(positions),
        )
    now_minute = int(now.hour * 60 + now.minute)
    sold = 0
    sold_both = 0
    held = 0
    skipped: List[Dict[str, str]] = []
    sold_details: List[Dict[str, Any]] = []
    cash = _f((store.load_account(con) or {}).get("cash"), 0.0)
    # 【2026-12-01 U3b】盘中 NAV 代理熔断探针（绝对降级口径）：黄灯只展示；≤-3.5% 返回全清 force。
    _breaker_force = _intraday_breaker_probe(con, cfg, now, quotes, positions, cash)
    for pos in positions:
        code = str(pos.get("code"))
        name = str(pos.get("name") or "")
        q = quotes.get(code) or {}
        price = _f(q.get("price"), 0.0)
        if price <= 0:
            skipped.append({"code": code, "reason": SKIP_NO_QUOTE})
            continue
        # 报价有效性：与上次现价偏离过大视为无效报价，不据此交易
        last = _f(pos.get("last_price"), 0.0)
        dev_cap = float(cfg.quote_stale_deviation_pct) / 100.0
        if last > 0 and abs(price - last) / last > dev_cap:
            skipped.append({"code": code, "reason": SKIP_BAD_PRICE})
            store.update_position_quote(con, code, last_price=price, price_ts=order_ts)
            continue
        if _suspended(price, q.get("volume")):
            skipped.append({"code": code, "reason": SKIP_SUSPENDED})
            store.update_position_quote(con, code, last_price=price, price_ts=order_ts)
            continue
        pre_close = _f(q.get("pre_close"), 0.0)
        if _is_limit_down_locked(price, pre_close, code, name):
            skipped.append({"code": code, "reason": SKIP_LIMIT_DOWN})
            store.update_position_quote(con, code, last_price=price, price_ts=order_ts)
            continue
        buy_px = _f(pos.get("buy_price_raw"), 0.0)
        if buy_px <= 0:
            skipped.append({"code": code, "reason": SKIP_BAD_PRICE})
            continue
        # 【P0 修复 2026-10-19】优先用 position 已存的 stop_loss_price（按板差异化计算时已落库），
        # 兜底才用 cfg.stop_loss_ratio（保持向后兼容）。
        # 若 position 没存（老 schema），则按 ts_code 重新算板级止损比。
        stored_stop_px = _f(pos.get("stop_loss_price"), 0.0)
        if stored_stop_px > 0:
            stop_px = stored_stop_px
        else:
            sl_ratio = cfg.resolve_stop_loss_ratio(code)
            stop_px = buy_px * sl_ratio
        stored_take_px = _f(pos.get("take_profit_price"), 0.0)
        if stored_take_px > 0:
            take_px = stored_take_px
        else:
            take_px = buy_px * cfg.take_profit_ratio
        # 【2026-11-19 审计补丁A·洞1+洞4】日内 high/low 的使用条件：
        #   · 洞4：买入当日不采用全天 high/low（含买入前半天，会伪造"买入前已触线"的假信号，
        #     并污染 max/min_price_since_buy）；同日只信采样到的现价。
        #   · 洞1：high/low 与现价/昨收矛盾或超出宽容带（源返回昨日极值/异常值）→ 只用现价，
        #     防止假止盈/假止损，也让 MFE/MAE 永不吸收陈旧极值。
        _day_high_raw = _f(q.get("high"), 0.0)
        _day_low_raw = _f(q.get("low"), 0.0)
        _same_day_buy = str(pos.get("buy_date") or "") == str(today)
        if (not _same_day_buy) and _intraday_extremes_ok(price, pre_close, _day_high_raw, _day_low_raw):
            day_high = max(float(_day_high_raw), price)
            day_low = min(float(_day_low_raw), price)
        else:
            day_high = price
            day_low = price
        # ==================== 【2026-11-27】ATR 阶梯出场分支 ====================
        # 关键：用**持仓行自己的 exit_mode** 决定走哪套规则，而不是当前配置。
        # 理由：config 从 legacy 切到 atr 时，存量仓位是在旧规则下建的（止损 -3%、无止盈腿），
        # 半路换成 ATR 阶梯等于「用一个仓位没被优化过的止损宽度去管它」——
        # 那会把两种口径的样本混在一起，配对差分直接作废。新老仓位各走各的，直到平仓。
        _pos_exit_mode = str(pos.get("exit_mode") or "legacy").strip().lower()
        if _pos_exit_mode == "atr" and not _breaker_force:  # U3b：熔断全清强制走 legacy 全额卖出路径
            _decision = _atr_exit_decision(
                pos=pos, price=price, day_high=day_high, day_low=day_low,
                today=today, now_minute=now_minute, late_minute=late_minute,
                ma20_late_minute=ma20_late_minute,
                ma20_map=ma20_map, ma10_map=ma10_map, ma_enabled=ma_enabled,
                pre_close=pre_close, cfg=cfg,
            )
            if _decision is None:
                held += 1
                store.update_position_quote(
                    con, code, last_price=price, price_ts=order_ts,
                    extreme_high=day_high, extreme_low=day_low,
                )
                continue
            if not _sellable_today(
                str(pos.get("buy_date") or ""), today, enforce_t_plus_1=bool(cfg.enforce_t_plus_1)
            ):
                skipped.append({"code": code, "reason": "T_PLUS_1_LOCKED"})
                store.update_position_quote(
                    con, code, last_price=price, price_ts=order_ts,
                    extreme_high=day_high, extreme_low=day_low,
                )
                continue
            cash = _atr_execute_exit(
                con, pos, decision=_decision, price=price, day_high=day_high, day_low=day_low,
                order_ts=order_ts, today=today, pre_close=pre_close, cash=cash, cfg=cfg,
                sold_details=sold_details,
            )
            sold += 1
            continue
        # 【2026-11-19 审计修复】止盈=限价单语义（日内高点触及即成交）；
        # 止损=条件单语义（日内低点穿越即触发；已在线下按采样价=穿价的诚实口径）
        take_fill = _touch_take_fill(price, day_high, take_px)
        stop_fill = _touch_stop_fill(price, day_low, stop_px)
        hit_stop = stop_fill is not None
        hit_take = take_fill is not None
        # 【2026-11-19 审计补丁A·洞2】同一采样窗内止盈/止损都被触及 → 按保守口径记止损，
        # 但必须打标记：否则「限价语义修复」的改善会被双触偏差吃掉、永远无法被证明。
        both_touched = bool(hit_take and hit_stop)
        # 【2026-11-05 新增·用户抛出要求】当日跌幅离场：
        #   相对**昨收**的当日跌幅达到阈值（默认 -3%）就无条件卖出 ——
        #   不管这笔持仓是浮盈还是浮亏（所以它独立于按买入价算的 STOP_LOSS）。
        #   阈值按 0.01 元取整（A 股最小报价单位），避免 10×0.97=9.699999… 的浮点误判。
        drop_pct = float(getattr(cfg, "day_drop_exit_pct", 0.0) or 0.0)
        drop_ratio = (1.0 + drop_pct / 100.0) if drop_pct < 0 else 0.0
        drop_px = 0.0
        if drop_ratio > 0.0:
            ref_close = pre_close
            if ref_close <= 0:
                # 报价缺 pre_close 时回库兜底（与买入链 _resolve_pre_close 同口径）；
                # 仍然取不到 → 本条规则不生效（不拿 0 当昨收去误杀）。
                ref_close = _resolve_pre_close({"code": code}, today)
            if ref_close > 0:
                drop_px = round_price(ref_close * drop_ratio)
        drop_fill = _touch_stop_fill(price, day_low, drop_px) if drop_px > 0 else None
        # 【2026-11-17 用户新增】当日涨幅离场：
        #   相对**昨收**的当日涨幅达到阈值（默认 +6%）就无条件止盈卖出 ——
        #   不管这笔持仓整体是浮盈还是浮亏（对称于上面的当日跌幅规则）。
        rise_pct = float(getattr(cfg, "day_rise_exit_pct", 0.0) or 0.0)
        rise_ratio = (1.0 + rise_pct / 100.0) if rise_pct > 0 else 0.0
        rise_px = 0.0
        if rise_ratio > 0.0:
            rise_ref_close = pre_close
            if rise_ref_close <= 0:
                rise_ref_close = _resolve_pre_close({"code": code}, today)
            if rise_ref_close > 0:
                rise_px = round_price(rise_ref_close * rise_ratio)
        rise_fill = _touch_take_fill(price, day_high, rise_px) if rise_px > 0 else None
        # 【2026-11-19 审计修复·双锚点冲突】当日两条线的执行开关：
        # 止损/止盈锚定买入价、当日两条线锚定昨收 → 真实止损宽度随「信号日涨幅」随机漂移，
        # 且买入价高出昨收 6% 时当日涨幅线会变成必亏出场器。
        # shadow（默认）= 只把「若执行会在何价卖出」写进影子账本，不卖；enforce = 旧行为。
        _day_mode = str(getattr(cfg, "day_exit_mode", "shadow") or "shadow").strip().lower()
        if _day_mode != "enforce":
            pnl_now_pct = ((price / buy_px) - 1.0) * 100.0 if buy_px > 0 else 0.0
            if drop_fill is not None:
                _record_day_line_shadow(
                    today=today, code=code, name=name, line=EXIT_DAY_DROP,
                    fill_px=drop_fill, price=price, pre_close=pre_close, pnl_pct=pnl_now_pct,
                )
                drop_fill = None
            if rise_fill is not None:
                _record_day_line_shadow(
                    today=today, code=code, name=name, line=EXIT_DAY_RISE,
                    fill_px=rise_fill, price=price, pre_close=pre_close, pnl_pct=pnl_now_pct,
                )
                rise_fill = None
        hit_day_drop = drop_fill is not None
        hit_day_rise = rise_fill is not None
        # 【2026-11-18 用户抛出要求】破均线离场（两条，涨跌都卖，与持仓盈亏无关）：
        #   ① 现价 < MA20 → 立即清仓（趋势破坏，不等尾段）；
        #   ② 现价 < MA10 且时间 ≥ 14:55 仍未拉回 → 强制清仓（14:55 前破线容忍，给日内拉回机会）。
        ma20 = _f(ma20_map.get(code), 0.0)
        hit_ma20 = ma_enabled and ma20 > 0.0 and now_minute >= ma20_late_minute and price < ma20
        ma10 = _f(ma10_map.get(code), 0.0)
        hit_ma10_late = ma_enabled and now_minute >= late_minute and ma10 > 0.0 and price < ma10
        # 【P0-3 修复】到期强平判定（交易日口径，非自然日）。
        # 语义：持有交易日数 >= max_hold_days 即强制平仓；max_hold_days<=0 表示不启用。
        # 判定逻辑抽在 _should_force_timeout（纯函数，可单测）。
        hit_timeout = _should_force_timeout(
            str(pos.get("buy_date") or ""), today, getattr(cfg, "max_hold_days", 0)
        )
        if not (hit_stop or hit_take or hit_timeout or hit_day_drop or hit_day_rise
                or hit_ma20 or hit_ma10_late or _breaker_force):
            held += 1
            store.update_position_quote(
                con, code, last_price=price, price_ts=order_ts,
                extreme_high=day_high, extreme_low=day_low,
            )
            continue
        if not _sellable_today(str(pos.get("buy_date") or ""), today, enforce_t_plus_1=bool(cfg.enforce_t_plus_1)):
            # T+1 未解禁：记录但不卖，下一交易日继续监控
            skipped.append({"code": code, "reason": "T_PLUS_1_LOCKED"})
            store.update_position_quote(
                con, code, last_price=price, price_ts=order_ts,
                extreme_high=day_high, extreme_low=day_low,
            )
            continue
        # 【2026-11-19 审计修复】出场原因与成交价（优先级：止损 > 当日跌幅 > 止盈 > 当日涨幅 > 破MA20 > 破MA10 > 到期）
        # 止盈/止损按「限价单/条件单语义」的触发价成交（见 _touch_* 帮助函数），
        # 不再用「采样那一刻的现价」——那会系统性丢掉冲高止盈、留下破位止损。
        if _breaker_force:
            # 【2026-12-01 U3b】熔断全清优先级最高：市价清仓（成交=采样现价+滑点）
            reason, fill_px = EXIT_BREAKER, price
        elif hit_stop:
            reason, fill_px = EXIT_STOP_LOSS, stop_fill
        elif hit_day_drop:
            reason, fill_px = EXIT_DAY_DROP, drop_fill
        elif hit_take:
            reason, fill_px = EXIT_TAKE_PROFIT, take_fill
        elif hit_day_rise:
            reason, fill_px = EXIT_DAY_RISE, rise_fill
        elif hit_ma20:
            reason, fill_px = EXIT_MA20_BREAK, price
        elif hit_ma10_late:
            reason, fill_px = EXIT_MA10_LATE_BREAK, price
        else:
            reason, fill_px = EXIT_TIMEOUT, price
        exec_price = apply_slippage(float(fill_px or price), "SELL", cfg.slippage_pct)
        shares = int(pos.get("shares") or 0)
        fee = compute_fee(
            price=exec_price,
            shares=shares,
            side="SELL",
            commission_rate=cfg.commission_rate,
            commission_min=cfg.commission_min,
            stamp_tax_rate=cfg.stamp_tax_rate,
            transfer_fee_rate=cfg.transfer_fee_rate,
        )
        net_cost = _f(pos.get("net_cost"), 0.0)
        # 净盈亏 = 卖出现金流入 − 买入总成本（含全部费用）
        pnl = fee.cash_delta - net_cost
        pnl_pct = (pnl / net_cost) if net_cost > 0 else 0.0
        # 【2026-11-19 审计修复】MFE/MAE：持有期内相对买入价的最大有利/最大不利偏移
        # （持仓极值来自逐拍报价 high/low 的累积追踪；平仓时落库，用于区分买点烂 vs 卖点烂）
        _max_since = max(_f(pos.get("max_price_since_buy"), 0.0), price, day_high)
        _min_raw = _f(pos.get("min_price_since_buy"), 0.0)
        _min_cands = [v for v in (_min_raw if _min_raw > 0 else None, day_low, price) if v and v > 0]
        _min_since = min(_min_cands) if _min_cands else price
        mfe_pct = ((_max_since / buy_px) - 1.0) * 100.0 if buy_px > 0 else None
        mae_pct = ((_min_since / buy_px) - 1.0) * 100.0 if buy_px > 0 else None
        # 备注里带上「当日涨跌幅」，事后复盘能直接看出是止损还是当日跌幅离场
        note = f"last={price:.3f} exec={exec_price:.3f}"
        if pre_close > 0:
            note += f" dchg={(price / pre_close - 1.0) * 100.0:.2f}%"
        # 复盘可读性：破均线卖出时把当时的均线值写进备注（哪条线、离多近一目了然）
        if ma20 > 0.0:
            note += f" ma20={ma20:.3f}"
        if ma10 > 0.0:
            note += f" ma10={ma10:.3f}"
        if mfe_pct is not None and mae_pct is not None:
            note += f" mfe={mfe_pct:.2f}% mae={mae_pct:.2f}%"
        if both_touched:
            note += " both_touched=1"
        cash += fee.cash_delta
        seq = _next_seq(con, today, code)
        store.insert_order(
            con,
            {
                "order_id": _order_id("S", today, code, seq),
                "client_order_id": f"{ACCOUNT_ID}|{code}|SELL|{today}|{seq}",
                "side": "SELL",
                "order_ts": order_ts,
                "trade_date": today,
                "pool": str(pos.get("pool") or ""),
                "code": code,
                "name": name,
                "strategy_ids": str(pos.get("strategy_ids") or ""),
                "strategy_names": str(pos.get("strategy_names") or ""),
                "signal_score": _f(pos.get("signal_score"), 0.0),
                "entry_phase": str(pos.get("entry_phase") or ""),
                "exec_price": exec_price,
                "shares": shares,
                "gross_amount": fee.gross_amount,
                "commission": fee.commission,
                "stamp_tax": fee.stamp_tax,
                "transfer_fee": fee.transfer_fee,
                "total_fee": fee.total_fee,
                "cash_delta": fee.cash_delta,
                "buy_price_raw": buy_px,
                "pnl": pnl,
                "pnl_pct": pnl_pct,
                "holding_days": _holding_days(str(pos.get("buy_date") or ""), today),
                "exit_reason": reason,
                "skip_reason": None,
                "note": note,
                "mfe_pct": mfe_pct,
                "mae_pct": mae_pct,
                "both_touched": bool(both_touched),
                # 【P0 2026-11-30】继承仓位进场版本戳（同 ATR 分支注释：legacy 仓不混入新版本桶）
                "rule_version": str(pos.get("rule_version") or getattr(cfg, "rule_version", "") or ""),
                "sizing_scheme": str(pos.get("sizing_scheme") or ""),
                # 【2026-11-27】legacy 口径也要落腿标签：归因表按 exit_leg 分桶，
                # legacy 组若全为 NULL，就永远无法与 atr 组同表比较。
                "exit_leg": _legacy_leg_label(reason),
                "exit_mode": "legacy",
                "sector": str(pos.get("sector") or ""),
                "regime_primary": str(pos.get("regime_primary") or ""),
                "regime_sentiment": str(pos.get("regime_sentiment") or ""),
                "position_key": str(pos.get("position_key") or f"{code}|{pos.get('buy_date') or today}"),
            },
        )
        store.delete_position(con, code)
        sold_details.append({
            "pool": str(pos.get("pool") or ""),
            "code": code,
            "name": name,
            "price": float(exec_price),
            "shares": int(shares),
            "amount": float(fee.gross_amount),
            "pnl": float(pnl),
            "pnl_pct": float(pnl_pct),
            "reason": str(reason or ""),
            "holding_days": _holding_days(str(pos.get("buy_date") or ""), today),
            "strategies": [x for x in str(pos.get("strategy_ids") or "").split(",") if x],
            "cash_after": float(cash),
            "exit_mode": "legacy",
        })
        sold += 1
        if both_touched:
            sold_both += 1
        _log.info(
            "[模拟盘] 卖出 %s %s price=%.3f reason=%s pnl=%.2f (%.2f%%)",
            code, name, exec_price, reason, pnl, pnl_pct * 100.0,
        )
    # 【2026-12-01 U3b】全清未尽（停牌/跌停/T+1 锁定 → 循环内已 skip）→ 挂次日首拍重试
    if _breaker_force and (len(positions) - sold) > 0:
        try:
            import json as _json
            import os as _os

            _root = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
            _p = _os.path.join(_root, "data", "runtime", "state", "intraday_breaker.json")
            _st = _json.load(open(_p, "r", encoding="utf-8")) if _os.path.exists(_p) else {}
            _st["pending_next_day"] = True
            _st["pending_reason"] = f"unsold={len(positions) - sold}"
            with open(_p, "w", encoding="utf-8") as _f2:
                _json.dump(_st, _f2, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001
            _log.warning("[模拟盘] 熔断挂单落盘失败: %s", e)
    store.update_account(con, cash=cash)
    return {
        "checked": len(positions), "sold": sold, "held": held, "skipped": skipped, "cash": cash,
        # 【2026-11-19 审计补丁A】可观测性字段：双触卖出计数 + 均线覆盖（进心跳/日报）
        "both_touched_sold": sold_both,
        "ma20_coverage": ma20_cov,
        "ma10_coverage": ma10_cov,
        # 【2026-12-18】卖出明细（供 on_tick 事务后按池推企微；异常隔离）
        "sold_details": sold_details,
    }


def on_tick(*, quotes: Optional[Dict[str, Dict[str, Any]]] = None, today: Optional[str] = None, cfg: Optional[PaperTradingConfig] = None, now_bj: Optional[datetime] = None) -> Dict[str, Any]:
    """持仓阈值监控一帧。永不抛出。

    quotes: {code: {'price': float, 'pre_close': float, 'volume': float}}；为 None 时自动抓实时。
    now_bj: 仅供测试注入「当前北京时间」（破10日线尾段判定依赖时刻）；正常调用留空。
    """
    c = cfg or load_config()
    try:
        if not c.enabled:
            return {"checked": 0, "sold": 0, "held": 0, "reason": SKIP_DISABLED}
        qmap = quotes if quotes is not None else _fetch_quotes_for_positions()
        if not qmap:
            return {"checked": 0, "sold": 0, "held": 0, "reason": "NO_POSITIONS_OR_QUOTES"}
        td = today or store.today_yyyymmdd()
        out = _on_tick_tx(qmap, td, c, now_bj=now_bj)
        # 【2026-12-18】卖出成交 → 企微实时推送（事务外、异常隔离，不影响交易）
        try:
            _notify_paper_sells_from_out(out, c)
        except Exception as e:  # noqa: BLE001
            _log.debug("[模拟盘] 卖出推送外层异常（已吞）: %s", e)
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("[模拟盘] on_tick 异常（已吞）: %s", e, exc_info=True)
        return {"checked": 0, "sold": 0, "held": 0, "reason": "EXCEPTION", "error": str(e)[:300]}


def _fetch_quotes_for_positions() -> Dict[str, Dict[str, Any]]:
    """拉取全部当前持仓的实时报价（复用 api_fetcher 多源回退）。"""
    try:
        from data.db_core import get_read_conn
        from data.api_fetcher import fetch_realtime_batch

        with get_read_conn(read_only=True) as con:
            rows = store.load_positions(con)
        codes = [str(r.get("code")) for r in rows if r.get("code")]
        if not codes:
            return {}
        rt = fetch_realtime_batch(codes) or {}
        return {str(k): (v or {}) for k, v in rt.items()}
    except Exception as e:  # noqa: BLE001
        _log.debug("[模拟盘] 拉取持仓实时报价失败: %s", e)
        return {}


# ==================== 对外 API：收盘结算 ====================

@store.write_transaction
def daily_settle(con, *, trade_date: Optional[str] = None, cfg: Optional[PaperTradingConfig] = None, force: bool = False) -> Dict[str, Any]:
    """收盘后写日净值（幂等）。需要写连接：会 INSERT OR REPLACE paper_equity_daily。

    【V30.11】收盘后顺带推送「按战法收益归因」报告 —— 这是 1-2 个月实验选出
    最优战法的核心产出。推送失败绝不影响净值结算。
    """
    c = cfg or load_config()
    try:
        td = trade_date or store.today_yyyymmdd()
        row = _settle_trading_day(con, td, cfg=c, force=force)
    except Exception as e:  # noqa: BLE001
        _log.warning("[模拟盘] daily_settle 异常（已吞）: %s", e)
        return {"trade_date": trade_date, "row": None, "error": str(e)[:300]}
    # 四桶归因（new/legacy/mixed/long）：只写归因表，不改任何交易规则
    try:
        from core.paper_trading.sleeve_attribution import settle_sleeve_attribution
        _n = settle_sleeve_attribution(con, td)
        _log.info("[模拟盘] 四桶归因已写入 %s 行（trade_date=%s）", _n, td)
    except Exception as _sa_err:  # noqa: BLE001
        _log.debug("[模拟盘] 四桶归因写入失败（已吞）: %s", _sa_err)
    # 归因报告推送（独立 try，任何异常不影响上面的结算结果）
    try:
        from core.paper_trading.attribution import notify_attribution_report

        notify_attribution_report(cfg=c)
    except Exception as e:  # noqa: BLE001
        _log.debug("[模拟盘] 归因报告推送异常（已吞）: %s", e)
    return {"trade_date": td, "row": row}


def _self_test() -> None:
    """引擎纯逻辑自检（不碰 DuckDB）：阈值边界 + 股数整手 + 板块涨跌停。"""
    cfg = load_config()
    cfg.enabled = True
    # 【2026-12-01 U2】历史断言按「固定 5 万」口径保留，显式关闭净值 clamp；clamp 专项断言在下方。
    cfg.fixed_amount_nav_clamp = False
    # 【V30.11】仓位口径：fixed_amount 模式 → 每只固定 5 万，与总资产脱钩。
    # 10 元 → 5万/10 = 5000 股（主板 100 股整手）
    n, target, cash_limited = compute_shares(cash=1_000_000.0, total_asset=1_000_000.0, price=10.0, cfg=cfg)
    assert n == 5000, n
    assert abs(target - 50000.0) < 1e-6, target
    assert cash_limited is False
    # 现金不足时按现金收敛
    n2, _t2, cash_limited2 = compute_shares(cash=5000.0, total_asset=1_000_000.0, price=10.0, cfg=cfg)
    assert n2 == 500, n2
    assert cash_limited2 is False
    # 现金连一手都不够 → INSUFFICIENT_CASH
    n2b, _t2b, cash_limited3 = compute_shares(cash=500.0, total_asset=1_000_000.0, price=10.0, cfg=cfg)
    assert n2b == 0 and cash_limited3 is True, (n2b, cash_limited3)
    # 不足一手
    n3, _t3, cash_limited4 = compute_shares(cash=1_000_000.0, total_asset=1_000_000.0, price=300.0, cfg=cfg)
    assert n3 == 100, n3  # 5万/300 = 166 → 100 股（主板整手）
    assert cash_limited4 is False
    # 目标金额不足一手 → LOT_TOO_SMALL
    # 注意：fixed_amount 模式与 total_asset 脱钩（target 恒为 5 万），
    # 所以「金额不足一手」要用「价位过高」来构造：5万买不起 200 股 × 300 元 = 6 万。
    n4, _t4, cash_limited5 = compute_shares(cash=1_000_000.0, total_asset=1_000_000.0, price=400.0, cfg=cfg)
    assert n4 == 100 and cash_limited5 is False, (n4, cash_limited5)
    # fixed_amount 模式下 target 不随 total_asset 变化（实验口径：每只风险敞口一致）
    _n5, t5, _c5 = compute_shares(cash=1_000_000.0, total_asset=10_000.0, price=10.0, cfg=cfg)
    assert abs(t5 - 50000.0) < 1e-6, t5
    # 【2026-12-01 U2】净值 clamp 专项：300 万 → 50,100（区间内）；240 万 → 40,080；100 万 → 40,000 下限；
    # 500 万 → 60,000 上限。防的正是 NAV 240 万时 50×5万=250 万 > NAV 的自毁场景。
    cfg.fixed_amount_nav_clamp = True
    _n6, t6, _c6 = compute_shares(cash=1_000_000.0, total_asset=3_000_000.0, price=10.0, cfg=cfg)
    assert abs(t6 - 50100.0) < 1e-6, t6
    _n7, t7, _c7 = compute_shares(cash=1_000_000.0, total_asset=2_400_000.0, price=10.0, cfg=cfg)
    assert abs(t7 - 40080.0) < 1e-6, t7
    _n8, t8, _c8 = compute_shares(cash=1_000_000.0, total_asset=1_000_000.0, price=10.0, cfg=cfg)
    assert abs(t8 - 40000.0) < 1e-6, t8
    _n9, t9, _c9 = compute_shares(cash=10_000_000.0, total_asset=5_000_000.0, price=10.0, cfg=cfg)
    assert abs(t9 - 60000.0) < 1e-6, t9
    cfg.fixed_amount_nav_clamp = False
    # 阈值：买入 10 元 → 止损 9.70 / 止盈 10.60（2026-11-17 用户调整：+6% / -3%）
    assert abs(cfg.stop_loss_ratio - 0.97) < 1e-9
    assert abs(cfg.take_profit_ratio - 1.06) < 1e-9
    # 当日涨幅离场价比（相对昨收 +6%）：0 = 关闭
    assert abs(cfg.day_rise_exit_ratio - 1.06) < 1e-9, cfg.day_rise_exit_ratio
    # 止损已统一为所有板 -3%（不再按板差异化，避免污染战法归因）
    assert abs(cfg.resolve_stop_loss_pct("300750") - (-3.0)) < 1e-9
    assert abs(cfg.resolve_stop_loss_pct("688001") - (-3.0)) < 1e-9
    # 板块与涨跌停
    assert board_of("600000") == "main"
    assert board_of("688001") == "star"
    assert board_of("300750") == "gem"
    assert is_st_stock("ST康美")
    assert not is_st_stock("浦发银行")
    assert _is_limit_down_locked(9.00, 10.00, "600000", "浦发银行")  # -10% 跌停
    assert not _is_limit_down_locked(9.05, 10.00, "600000", "浦发银行")
    assert _is_limit_down_locked(9.50, 10.00, "300750", "宁德时代") is False  # 创业板 -20% → -8.0 才是跌停
    assert _is_limit_down_locked(8.00, 10.00, "300750", "宁德时代")
    assert _is_limit_down_locked(9.50, 10.00, "600001", "ST某某")  # ST -5% → 9.50
    # 信号行过滤
    good = {"代码": "600000", "名称": "浦发银行", "现价": "10.00", "综合分": 80.0, "战法": "P3-01·测试"}
    assert parse_signal_row(good) is not None
    bad_obs = dict(good, pool_tier="observation")
    assert parse_signal_row(bad_obs) is None
    bad_tier = dict(good, **{"执行层级": "C"})
    assert parse_signal_row(bad_tier) is None
    bad_px = dict(good, **{"现价": "--"})
    assert parse_signal_row(bad_px) is None
    s = parse_signal_row(good)
    assert s and s["strategy_ids"] == ["P3-01"], s
    # 【P0-3】到期强平判定（交易日口径）：max_hold_days<=0 不启用；同日=0 天不强平
    assert _should_force_timeout("20261104", "20261104", 10) is False
    assert _should_force_timeout("20261104", "20261104", 0) is False      # 未启用
    assert _should_force_timeout("20261104", "20261104", -1) is False     # 非法值
    assert _should_force_timeout("20261104", "20261104", None) is False   # 缺失
    # 20261020 → 20261104 为 11 个交易日：>=10 应强平，>=12 不应
    assert _should_force_timeout("20261020", "20261104", 10) is True, "满10交易日应强平"
    assert _should_force_timeout("20261020", "20261104", 12) is False, "未满12交易日不应强平"
    # 【2026-11-19 审计修复】限价/条件单成交语义（30 秒采样 vs 日内 high/low）
    # 止盈=限价单：采样价 10.7 / 日内高 10.85 / 止盈线 10.8 → 应在止盈线价成交
    assert abs(_touch_take_fill(10.7, 10.85, 10.8) - 10.8) < 1e-9
    # 采样价已在线上 → 按采样价（更优）
    assert abs(_touch_take_fill(10.9, 10.95, 10.8) - 10.9) < 1e-9
    # 日内高未触及 → 未触发
    assert _touch_take_fill(10.5, 10.79, 10.8) is None
    # 止损=条件单：采样价 9.6 已在线下 → 按采样价（穿价/跳空的诚实口径，更差）
    assert abs(_touch_stop_fill(9.6, 9.55, 9.7) - 9.6) < 1e-9
    # 仅日内低点 9.65 穿越止损线 9.7（采样间隙穿越后拉回）→ 应按止损线价成交
    assert abs(_touch_stop_fill(9.8, 9.65, 9.7) - 9.7) < 1e-9
    # 未触发
    assert _touch_stop_fill(9.8, 9.75, 9.7) is None
    # 非法阈值 → 不触发（保守失败）
    assert _touch_take_fill(10.0, 10.5, 0) is None
    assert _touch_stop_fill(10.0, 9.5, 0) is None
    # 【2026-11-19 审计补丁A·洞1】日内 high/low 有效性校验（陈旧/矛盾报价 → 退回现价）
    assert _intraday_extremes_ok(10.2, 10.0, 10.5, 9.9)                      # 正常
    assert _intraday_extremes_ok(10.0, 10.0, 10.0, 10.0)                     # high==low==现价
    assert not _intraday_extremes_ok(10.2, 10.0, 9.8, 9.7)                   # high < 现价：矛盾
    assert not _intraday_extremes_ok(10.2, 10.0, 12.0, 11.9)                 # low > 现价：矛盾
    assert not _intraday_extremes_ok(10.2, 10.0, 14.0, 10.1)                 # high 超昨收+35% 宽容带
    assert not _intraday_extremes_ok(10.0, 10.0, 10.2, 10.2)                 # high==low 却不等于现价（陈旧）
    assert not _intraday_extremes_ok(10.0, 10.0, 0, 0)                       # 缺失
    print("[engine] self-test OK | shares/threshold/board/filter/timeout/touch-fill/extremes verified")


if __name__ == "__main__":
    _self_test()


__all__ = [
    "EXIT_DAY_DROP",
    "EXIT_DAY_RISE",
    "EXIT_EXPERIMENT_END",
    "EXIT_STOP_LOSS",
    "EXIT_TAKE_PROFIT",
    "EXIT_TIMEOUT",
    "board_of",
    "compute_shares",
    "daily_settle",
    "is_st_stock",
    "LIMIT_PCT_BY_BOARD",
    "ST_LIMIT_PCT_BY_BOARD",
    "on_signals",
    "on_tick",
    "parse_signal_row",
]
