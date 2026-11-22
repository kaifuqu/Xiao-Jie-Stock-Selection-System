# -*- coding: utf-8 -*-
"""退出阶梯 v2 纯函数集（定版 2026-11-20A，见 docs/PLAN_EXIT_LADDER_V2_20261120.md）。

定位：只被 shadow 侧（paper_shadow_*）引用；不写库、不改 engine、不进资金流程。
六条铁律（每一条都对应一次具体的审计教训）：
1. 输入先清洗：坏 bar（h<=0/l<=0/c<=0/h<l/收盘越界/非有限）在 sanitize_bars 统一丢弃，
   一根 high=low=0 的脏行足以把 TR 放大成收盘价量级——所有入口函数内部都先清洗；
2. ATR14 只用**买入日之前**的 bar（asof 严格小于），禁用当日数据防前视；
3. 止损宽度 = max(k×ATR, 结构位距离)，**上限 4.5%**——宽度由波动决定，
   危险宽度由仓位吸收，不由止损吸收（剪止损会复发放宽漂移的旧缺陷）；
   capped=1 必须随 shadow 行落库（封顶止损 ≠ 结构止损，A/B 判读靠它）；
4. 仓位 = (净值×risk%) / 宽度，100 股取整，且被单票市值上限钳制；
5. 分批：<300 股不分批（200 股最低仓切不动 1/3，且 50/50 不在预注册假设）；
6. 移成本执行语义：次日开盘 ≤ 含费成本 → 开盘即走（breakeven_exit_decision），
   纯函数只判定时点，S2（移成本执行时刻）由 shadow tick 落库量测。
"""

from __future__ import annotations

from typing import Sequence, Tuple

LOT = 100
MIN_SHARES_FOR_PARTIAL = 300
STOP_CAP_PCT = 0.045
ATR_K = 1.2
LEG1_R = 0.8
LEG2_R = 1.5
TRAIL_K = 1.5


def sanitize_bars(
    highs: Sequence[float],
    lows: Sequence[float],
    closes: Sequence[float],
    eps: float = 0.005,
) -> Tuple[list[float], list[float], list[float], int]:
    """**入口清洗（唯一收口点，调用方不许自行绕过）**：丢弃任何 h<=0 / l<=0 / c<=0 /
    h<l / 非有限值 / 收盘超出 [low,high]±eps 的 bar。
    一根 high=low=0 的坏行若不丢弃，|0 − prev_close| 会产生收盘价量级的假 TR，
    ATR 被放大后再多的平滑也恢复不回来——这会直接改变止损宽度、仓位、与 A 组/B 组的对比结论。
    返回 (cleaned_highs, cleaned_lows, cleaned_closes, dropped_count)。
    """
    ch: list[float] = []
    cl: list[float] = []
    cc: list[float] = []
    dropped = 0
    n = min(len(highs), len(lows), len(closes))
    for i in range(n):
        try:
            h = float(highs[i])
            l = float(lows[i])
            c = float(closes[i])
        except (TypeError, ValueError):
            dropped += 1
            continue
        if h != h or l != l or c != c:  # NaN
            dropped += 1
            continue
        if h <= 0 or l <= 0 or c <= 0 or h < l:
            dropped += 1
            continue
        if c < l * (1 - eps) or c > h * (1 + eps):
            dropped += 1
            continue
        ch.append(h)
        cl.append(l)
        cc.append(c)
    return ch, cl, cc, dropped


def true_ranges(highs: Sequence[float], lows: Sequence[float], closes: Sequence[float]) -> list[float]:
    """TR[i] = max(high[i]-low[i], |high[i]-close[i-1]|, |low[i]-close[i-1]|)，i>=1。"""
    out: list[float] = []
    for i in range(1, len(closes)):
        out.append(max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1])))
    return out


def atr_wilder_prior(
    highs: Sequence[float],
    lows: Sequence[float],
    closes: Sequence[float],
    asof_counter: int,
    period: int = 14,
) -> float:
    """Wilder ATR14，仅使用下标 [0, asof_counter) 的 bar——买入日当天及以后一律不可见；
    历史窗口先过 sanitize_bars 清洗（坏 bar 在此被丢弃，不会放大 TR、污染 ATR/宽度/仓位）。

    asof_counter 对应「买入日 bar」的下标；序列长度须 >= asof_counter。
    清洗后不足 period+1 根历史 bar 时返回 0.0（调用方应视为数据不足、拒绝开仓）。
    """
    if asof_counter <= 1 or asof_counter > len(closes):
        return 0.0
    ch, cl, cc, _dropped = sanitize_bars(highs[:asof_counter], lows[:asof_counter], closes[:asof_counter])
    tr = true_ranges(ch, cl, cc)
    if len(tr) < period:
        return 0.0
    seed = sum(tr[:period]) / period
    atr = seed
    for r in tr[period:]:
        atr = (atr * (period - 1) + r) / period
    return atr


def atr_pct(atr_abs: float, ref_price: float) -> float:
    if ref_price <= 0 or atr_abs <= 0:
        return 0.0
    return atr_abs / ref_price


def stop_width_detail(
    atr_pct_: float,
    structural_dist_pct: float,
    k: float = ATR_K,
    cap: float = STOP_CAP_PCT,
) -> dict:
    """宽度明细：{"width", "capped", "raw"}。
    capped=True 表示宽度撞上了 4.5% 上限——此时止损位**不在结构位**，而是封顶止损。
    shadow 行必须落 capped 标签，否则两周后无法区分
    「结构止损被噪声打掉」和「封顶止损被打掉」——这恰好是 A 组 vs B 组要回答的问题。
    """
    raw = max(k * max(atr_pct_, 0.0), max(structural_dist_pct, 0.0))
    if raw <= 0:
        return {"width": 0.0, "capped": False, "raw": 0.0}
    return {"width": min(raw, cap), "capped": raw > cap, "raw": raw}


def stop_width(atr_pct_: float, structural_dist_pct: float, k: float = ATR_K, cap: float = STOP_CAP_PCT) -> float:
    """宽度 = max(k×ATR, 结构位距离)，再封顶 cap。永不返回负值。"""
    return stop_width_detail(atr_pct_, structural_dist_pct, k=k, cap=cap)["width"]


def structural_distance_pct(
    entry_price: float,
    highs: Sequence[float],
    lows: Sequence[float],
    closes: Sequence[float],
    asof_counter: int,
    low_lookback: int = 20,
    ma_window: int = 20,
) -> float:
    """「结构位距离」定版口径（写进 plan §1，W3 shadow 以此复现）：
    支撑 = max(前 low_lookback 根的最低 low, 前 ma_window 根收盘简单均值 MA)，
    **仅用下标 < asof_counter 的 bar（不含买入日）**，坏 bar 先清洗。
    返回 max((entry − 支撑)/entry, 0)；支撑高于入场价（无下方结构）或数据不足时返回 0，
    宽度完全交给 ATR 项（此时 stop_width_detail 会如实给出 capped/raw）。
    """
    if asof_counter <= 0 or entry_price <= 0 or low_lookback <= 0 or ma_window <= 0:
        return 0.0
    ch, cl, cc, _dropped = sanitize_bars(highs[:asof_counter], lows[:asof_counter], closes[:asof_counter])
    if len(cl) < low_lookback or len(cc) < ma_window:
        return 0.0
    prev_low = min(cl[-low_lookback:])
    ma = sum(cc[-ma_window:]) / ma_window
    support = max(prev_low, ma)
    return max((entry_price - support) / entry_price, 0.0)


def position_shares(
    equity: float,
    price: float,
    width_pct: float,
    risk_pct: float = 0.006,
    max_position_pct: float = 0.10,
    lot: int = LOT,
) -> int:
    """股数 = (净值×risk%) / 止损宽度，市值上限钳制，向下取整到整手。"""
    if equity <= 0 or price <= 0 or width_pct <= 0:
        return 0
    raw_shares = (equity * risk_pct) / (price * width_pct)
    cap_shares = (equity * max_position_pct) / price
    shares = min(raw_shares, cap_shares)
    return int(shares // lot) * lot


def plan_sell_legs(
    shares: int,
    entry_price: float,
    width_pct: float,
    r1: float = LEG1_R,
    r2: float = LEG2_R,
    lot: int = LOT,
) -> dict:
    """分批计划。返回：
    {"mode": "split", "leg1": (触发价, 股数, True  # 之后止损移成本),
     "leg2": (触发价, 股数, False), "remainder_qty": int, "trail_k": TRAIL_K}
    <300 股 -> {"mode": "single", "remainder_qty": shares, ...}（整仓走移动止盈）。
    每腿股数 = floor(shares/3 -> 整手)，且保证剩余 >=1 手。
    """
    if shares < MIN_SHARES_FOR_PARTIAL:
        return {"mode": "single", "remainder_qty": int(shares), "trail_k": TRAIL_K}
    third = int((shares * (1 / 3)) // lot) * lot
    leg1_qty = max(third, lot)
    leg2_qty = max(third, lot)
    remainder = shares - leg1_qty - leg2_qty
    if remainder < lot:
        take = lot - remainder
        if leg2_qty - take >= lot:
            leg2_qty -= take
        elif leg1_qty - take >= lot:
            leg1_qty -= take
        remainder = shares - leg1_qty - leg2_qty
    leg1_trigger = entry_price * (1 + r1 * width_pct)
    leg2_trigger = entry_price * (1 + r2 * width_pct)
    return {
        "mode": "split",
        "leg1": (leg1_trigger, leg1_qty, True),
        "leg2": (leg2_trigger, leg2_qty, False),
        "remainder_qty": remainder,
        "trail_k": TRAIL_K,
    }


def trailing_stop(high_since_entry: float, atr_abs: float, k: float = TRAIL_K, floor_price: float = 0.0) -> float:
    """移动止盈参考价 = max(high − k×ATR, floor)。floor 在 leg1 成交后应传成本价（止损移成本）。"""
    return max(high_since_entry - k * atr_abs, floor_price)


def breakeven_stop(entry_price: float, fee_roundtrip_pct: float = 0.005) -> float:
    """「移成本」的严格口径：含来回费用，卖出净额不低于买入成本。"""
    return entry_price * (1 + fee_roundtrip_pct)


def breakeven_exit_decision(next_open: float, breakeven_price: float) -> bool:
    """移成本的执行语义（S2 口径）：+0.8R 触发后，**次日开盘价 ≤ 含费成本 → 开盘即走**（返回 True）。
    纯函数只给判定；实际执行时刻由 shadow tick 落库（S2 = 触发日 → 实际离场日的滞后分布）。
    """
    return float(next_open) <= float(breakeven_price)
