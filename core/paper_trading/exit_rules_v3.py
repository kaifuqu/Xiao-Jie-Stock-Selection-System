# -*- coding: utf-8 -*-
"""core/paper_trading/exit_rules_v3.py — 出场阶梯 v3「ATR 风险预算」可执行规则集

【本模块与 exit_rules_v2 的关系】
  · v2 是 **shadow 专用** 纯函数集（只落影子账本，不写 paper_order）；
  · v3 是本模块：同一套定版参数，但补上了 v2 缺的「可执行状态机」——
    能直接产出「卖哪一腿、卖多少股、成交价、成交后止损移到哪」，
    由 engine 写进 paper_order / paper_position，是真实资金路径。
  · v3 复用 v2 的 ATR / 清洗 / 结构位 / 分批取整函数（唯一事实源，不许复制第二份口径）。

【为什么是这套参数（对照业界已验证的做法）】
  1) 止损由波动决定，不由「-3%」这个拍脑袋常量决定。
     Turtle System 1 用 2N（2×ATR）止损、System 2 用更宽；海龟的仓位公式同时是
     「1 单位 = 净值 1% / (N × 每点价值)」—— 止损宽度与仓位是一对共轭变量。
     本模块取 k=1.2×ATR14（A 股 T+1 + 30 秒采样，比海龟紧一档），
     同时用「单笔风险 0.6% 净值」反推股数，宽度变了股数自动反向缩放 → 每笔风险恒定。
     这是从「-3% 固定止损 + 固定 5 万」升级到「可变宽度 + 恒定风险」的核心。
  2) 宽度上限 4.5%：低波动票 ATR 太小会把股数放到单票 30% 净值，
     用市值上限（单票 ≤10% 净值）兜住；高波动票 ATR 太大则封顶，
     此时 capped=True 必须落库 —— 封顶止损 ≠ 结构止损，复盘要能分开看。
  3) 分批阶梯 +0.8R / +1.5R：Van Tharp 的 R 倍数口径 +「先落袋再让利润跑」。
     第一腿的第一产出不是收益，是**胜率**（把边界单转成小赢单），
     第二产出才是 payoff；余仓用 ATR 移动止盈去接大波段。
     1/3 + 1/3 + 1/3 是「不预注册 50/50」的分法，避免用优化之名偷自由度。
  4) +0.8R 触发后止损立即移到**含费成本**（entry × 1.005）：
     之后这笔交易在数学上不可能再亏（费用已覆盖），
     这是把「胜率」变成结构性的，而不是靠预测。
  5) T+3 时间止损：3 个交易日没走出 0.5R 且没创过买入后新高 → 换仓。
     资金效率是期望值的一部分（同一笔钱占着不动就是负收益的机会成本）。
  6) 移动止盈 = max(买入后最高价 − 1.5×ATR, 含费成本)：
     Chandelier Exit 的口径（最高价 − N×ATR），floor 用成本价防止回吐到亏损。
     这是「让利润奔跑」与「不许把赚的还回去」的唯一数学折中。

【执行语义（必须与回测口径一致，否则又是「测的和跑的不是一套」）】
  · 止盈腿 = 限价单语义：日内 high 触及即按触发价成交；
  · 止损腿 = 条件单语义：日内 low 穿越即按触发价成交（采样价已在线下则按采样价，更差）；
  · T+1：买入当日一腿都不能卖；
  · 所有成交价按 0.01 元取整后由调用方再叠加滑点。

【本模块禁止做的事】
  · 不写库、不读配置、不抓行情 —— 纯函数，输入输出全在参数里（可 golden 测试）。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional, Sequence, Tuple

from core.paper_trading.exit_rules_v2 import (
    LOT,
    MIN_SHARES_FOR_PARTIAL,
    sanitize_bars,
    structural_distance_pct,
    atr_wilder_prior,
    atr_pct as _atr_pct,
)

# ---- 出场腿标签（写进 paper_order.exit_leg，归因按此分桶）----
LEG_STOP = "STOP"                 # 硬止损（ATR 宽度锚定）
LEG_LEG1 = "LEG1"                 # 第一腿 +0.8R
LEG_LEG2 = "LEG2"                 # 第二腿 +1.5R
LEG_TRAIL = "TRAIL"               # 余仓 ATR 移动止盈
LEG_BREAKEVEN = "BREAKEVEN"       # 保本线被打掉（+0.8R 之后的兜底）
LEG_TIME = "TIME"                 # 时间止损（T+3 未达 0.5R 且无新高）
LEG_MA20 = "MA20"                 # 破 20 日线（仅在已保本后生效）
LEG_MA10 = "MA10"                 # 尾段破 10 日线（仅在已保本后生效）
LEG_DAY_DROP = "DAY_DROP"         # 当日跌幅线（影子模式才可能走到）
LEG_DAY_RISE = "DAY_RISE"         # 当日涨幅线（影子模式才可能走到）
LEG_TIMEOUT = "TIMEOUT"           # 到期强平（max_hold_days>0 才有）

# 腿的优先顺序：风险事件优先记账（同日多触发时取更差的那个，不美化）
_LEG_PRIORITY = {
    LEG_STOP: 0,
    LEG_DAY_DROP: 1,
    LEG_BREAKEVEN: 2,
    LEG_TRAIL: 3,
    LEG_MA20: 4,
    LEG_MA10: 5,
    LEG_LEG2: 6,
    LEG_LEG1: 7,
    LEG_DAY_RISE: 8,
    LEG_TIME: 9,
    LEG_TIMEOUT: 10,
}


@dataclass
class LadderPlan:
    """一笔仓位在开仓时定下的完整出场计划（落库后不可变，除非腿被消化）。"""

    entry_price: float          # 含滑点的实际成交价
    width_pct: float            # 止损宽度 W（0.024 = 2.4%）
    stop_px: float              # 硬止损价 = entry × (1 − W)
    leg1_px: float              # +0.8R 触发价
    leg2_px: float              # +1.5R 触发价
    breakeven_px: float         # 含费成本（止损上移目标）
    leg1_shares: int
    leg2_shares: int
    remainder_shares: int
    atr_abs: float              # 买入日之前的 ATR14 绝对价（移动止盈要用）
    atr_pct: float              # ATR 相对入场价的比例
    capped: bool                # 宽度是否撞上 4.5% 上限
    raw_width_pct: float        # 未封顶前的宽度（诊断用）
    plan_mode: str              # "split"（分批）/ "single"（<300 股，整仓移动止盈）

    @property
    def r_amount(self) -> float:
        """1R 的价格幅度（元）。"""
        return self.entry_price * self.width_pct


def plan_entry(
    *,
    entry_price: float,
    shares: int,
    atr_abs: float,
    structural_dist_pct: float = 0.0,
    k_atr: float = 1.2,
    stop_cap_ratio: float = 0.07,
    stop_cap_atr_mult: float = 0.0,
    leg1_r: float = 1.0,
    leg2_r: float = 2.0,
    breakeven_fee_pct: float = 0.005,
) -> Optional[LadderPlan]:
    """开仓时生成出场阶梯。任何参数非法 → None（调用方必须拒绝开仓，fail-closed）。

    entry_price / shares / atr_abs 任一无效时返回 None：
    宁可少买一笔，也不要用「猜出来的宽度」定止损 —— 那等于没有风控。

    **单位约定（这一层最容易写错，所以钉在这里）**：
      · width_pct / structural_dist_pct / stop_cap_ratio / breakeven_fee_pct
        全部是**小数比例**（0.024 = 2.4%），不是百分数 2.4；
      · LadderPlan.width_pct 同样是小数比例，乘价格得到元。
    曾经把 cfg.stop_cap_pct（4.5，百分数）当比例传进来，导致 min(0.048, 4.5) = 0.048
    —— 封顶静默失效、止损宽度变成 4.8%，而 capped 标签还是 False。
    """
    from core.paper_trading.fees import round_price

    try:
        e = float(entry_price)
        n = int(shares)
        a = float(atr_abs)
    except (TypeError, ValueError):
        return None
    if e <= 0 or n <= 0 or a <= 0:
        return None
    ap = _atr_pct(a, e)
    if ap <= 0:
        return None
    raw_w = max(float(k_atr) * ap, max(float(structural_dist_pct), 0.0))
    if raw_w <= 0:
        return None
    cap = max(float(stop_cap_ratio), 0.0)
    if cap > 1.0:
        # 传入的是百分数（7.0 而不是 0.07）—— 这种单位错误必须显式暴露，
        # 静默 min(0.048, 7.0) 会让封顶失效，而调用方以为限额生效了。
        raise ValueError(f"stop_cap_ratio 必须是小数比例（0.07），收到 {stop_cap_ratio}")
    # 【2026-12-24】ATR 自适应封顶：上限 = max(stop_cap_ratio, k×ATR%)。
    # 高波动票（ATR% 大）不再被固定 4.5% 压太紧、被日内正常回踩洗出去；
    # 低波动票 k×ATR% 小于 stop_cap_ratio 时仍取 stop_cap_ratio，两者取大。
    _atr_cap = float(stop_cap_atr_mult or 0.0)
    if _atr_cap > 0 and ap > 0:
        cap = max(cap, _atr_cap * float(ap))
    w = min(raw_w, cap) if cap > 0 else raw_w
    if w <= 0.002:      # 宽度 < 0.2%（跳一下就破）→ 视为数据异常
        return None
    capped = bool(cap > 0 and raw_w > cap)

    stop_px = round_price(e * (1.0 - w))
    leg1_px = round_price(e * (1.0 + float(leg1_r) * w))
    leg2_px = round_price(e * (1.0 + float(leg2_r) * w))
    be_px = round_price(e * (1.0 + float(breakeven_fee_pct)))
    if stop_px <= 0:
        return None
    # 分批取整：与 exit_rules_v2.plan_sell_legs 同口径（唯一事实源）
    if n >= MIN_SHARES_FOR_PARTIAL:
        third = int((n * (1 / 3)) // LOT) * LOT
        l1 = max(third, LOT)
        l2 = max(third, LOT)
        rem = n - l1 - l2
        if rem < LOT:
            take = LOT - rem
            if l2 - take >= LOT:
                l2 -= take
            elif l1 - take >= LOT:
                l1 -= take
            rem = n - l1 - l2
        mode = "split"
    else:
        l1 = l2 = 0
        rem = n
        mode = "single"
    return LadderPlan(
        entry_price=e,
        width_pct=w,
        stop_px=stop_px,
        leg1_px=leg1_px,
        leg2_px=leg2_px,
        breakeven_px=be_px,
        leg1_shares=l1,
        leg2_shares=l2,
        remainder_shares=rem,
        atr_abs=a,
        atr_pct=ap,
        capped=capped,
        raw_width_pct=raw_w,
        plan_mode=mode,
    )


def atr_for_entry(
    highs: Sequence[float],
    lows: Sequence[float],
    closes: Sequence[float],
    *,
    asof_counter: int,
    period: int = 14,
) -> float:
    """买入日**之前**的 Wilder ATR（绝对价）。数据不足 → 0（调用方拒绝开仓）。"""
    return atr_wilder_prior(highs, lows, closes, asof_counter=asof_counter, period=period)


def structural_pct_for_entry(
    entry_price: float,
    highs: Sequence[float],
    lows: Sequence[float],
    closes: Sequence[float],
    *,
    asof_counter: int,
) -> float:
    """结构位距离（前 20 根最低 low 与前 20 根 MA 的较高者 → 入场价的距离）。"""
    return structural_distance_pct(entry_price, highs, lows, closes, asof_counter=asof_counter)


def risk_budget_shares(
    *,
    equity: float,
    entry_price: float,
    width_pct: float,
    risk_pct: float,
    max_position_pct: float,
    lot: int = LOT,
) -> int:
    """风险预算股数 = (净值 × 单笔风险%) / (价格 × 宽度)，再被单票市值上限钳制。

    与 exit_rules_v2.position_shares 同公式（此处显式暴露 lot 便于非整手板块调用）。
    """
    if equity <= 0 or entry_price <= 0 or width_pct <= 0 or risk_pct <= 0:
        return 0
    raw = (float(equity) * float(risk_pct) / 100.0) / (float(entry_price) * float(width_pct))
    cap_shares = (float(equity) * float(max_position_pct) / 100.0) / float(entry_price)
    n = int(min(raw, cap_shares))
    lot = max(1, int(lot))
    return (n // lot) * lot if lot > 1 else n


def trailing_stop_px(
    *,
    peak_price: float,
    atr_abs: float,
    breakeven_px: float,
    k_trail: float = 1.5,
) -> float:
    """余仓移动止盈价 = max(买入后最高价 − k×ATR, 含费成本)。

    floor 必须是含费成本：+0.8R 之后这笔交易已经锁定不亏，
    任何让「已保本仓位」重新变成亏损单的移动止损都是规则 bug。
    """
    from core.paper_trading.fees import round_price

    try:
        hi = float(peak_price)
        a = float(atr_abs)
        be = float(breakeven_px or 0.0)
    except (TypeError, ValueError):
        return 0.0
    if hi <= 0:
        return 0.0
    raw = hi - float(k_trail) * max(a, 0.0)
    return round_price(max(raw, be, 0.0))


@dataclass
class ExitDecision:
    """一次出场决策。shares=0 表示「触发但不可执行」（调用方跳过）。"""

    leg: str
    fill_px: float
    shares: int
    # 成交后应写回持仓的新止损价（None = 不改）
    new_stop_px: Optional[float] = None
    # 成交后是否把该腿标记为已消化
    mark_leg1_done: bool = False
    mark_leg2_done: bool = False
    # 是否清空整个仓位
    close_all: bool = False
    reason_code: str = ""       # 写进 exit_reason 的兼容码（STOP_LOSS / TAKE_PROFIT / ...）

    def to_dict(self) -> Dict[str, Any]:
        return {
            "leg": self.leg,
            "fill_px": self.fill_px,
            "shares": int(self.shares),
            "new_stop_px": self.new_stop_px,
            "mark_leg1_done": self.mark_leg1_done,
            "mark_leg2_done": self.mark_leg2_done,
            "close_all": self.close_all,
            "reason_code": self.reason_code,
        }


def _fill_take(price: float, day_high: float, line_px: float) -> Optional[float]:
    """限价单成交语义（止盈腿）：采样价已在线之上按采样价（更优），否则按触发价。"""
    try:
        if line_px <= 0:
            return None
        if price >= line_px - 1e-9:
            return float(price)
        if day_high > 0 and day_high >= line_px - 1e-9:
            return float(line_px)
    except (TypeError, ValueError):
        return None
    return None


def _fill_stop(price: float, day_low: float, line_px: float) -> Optional[float]:
    """条件单成交语义（止损腿）：采样价已在线之下按采样价（更差，诚实），否则按触发价。"""
    try:
        if line_px <= 0:
            return None
        if price <= line_px + 1e-9:
            return float(price)
        if day_low > 0 and day_low <= line_px + 1e-9:
            return float(line_px)
    except (TypeError, ValueError):
        return None
    return None


def decide_exit(
    *,
    price: float,
    day_high: float,
    day_low: float,
    shares_held: int,
    entry_price: float,
    width_pct: float,
    stop_px: float,
    leg1_px: float,
    leg2_px: float,
    leg1_shares: int,
    leg2_shares: int,
    breakeven_px: float,
    atr_abs: float,
    peak_price: float,
    leg1_done: bool,
    leg2_done: bool,
    trading_days_held: int,
    time_stop_days: int = 3,
    time_stop_min_r: float = 0.5,
    trail_k: float = 1.5,
    sellable: bool = True,
    ma20: float = 0.0,
    ma10: float = 0.0,
    ma10_late: bool = False,
    ma20_late: bool = False,
    day_drop_px: float = 0.0,
    day_rise_px: float = 0.0,
    timeout: bool = False,
    ma_after_breakeven_only: bool = True,
) -> Optional[ExitDecision]:
    """出场状态机：返回本拍应执行的**一个**动作（None = 什么都不做）。

    为什么一次只做一腿：同一拍卖两腿等于把「分批」退化成「一次清仓」，
    而且会让 paper_order 出现同一时刻两条互相矛盾的成交记录。
    下一拍如果条件仍在，自然会把第二腿卖掉（30 秒间隔，代价可忽略）。

    优先顺序（同日多触发时取风险更差的那个，不美化结果）：
      硬止损 > 当日跌幅 > 保本线/移动止盈 > 破MA20 > 尾段破MA10 > 第二腿 > 第一腿 > 当日涨幅 > 时间止损 > 到期
    """
    if shares_held <= 0 or entry_price <= 0 or width_pct <= 0:
        return None
    if not sellable:
        return None

    candidates: list[Tuple[int, str, float, Dict[str, Any]]] = []

    def _add(leg: str, fill: Optional[float], **kw: Any) -> None:
        if fill is None:
            return
        candidates.append((_LEG_PRIORITY.get(leg, 99), leg, float(fill), kw))

    # ---- 1) 硬止损 + 保本线 + 移动止盈：合并成**一条**止损线 ----
    # 这是本状态机最容易写错的一处：三条线各自判定会让「更松的那条」先命中，
    # 从而按更差的价成交并记错原因。止损位在数学上永远是所有生效止损线的最大值
    # （只紧不松），所以这里先合并再判定，标签取「抬高止损的那一条」。
    stop_line = float(stop_px)
    stop_leg = LEG_STOP
    stop_code = "STOP_LOSS"
    if leg1_done and breakeven_px > 0 and breakeven_px > stop_line:
        stop_line, stop_leg, stop_code = float(breakeven_px), LEG_BREAKEVEN, "BREAKEVEN_STOP"
    # 【2026-12-24 优化·让利润奔跑】首腿之后即启用移动止盈（不再等第二腿）。
    # 余仓止损 floor 仍是保本价：强势票给足「最高价 − k×ATR」的回撤空间去奔跑，
    # 走弱时 trail 会自然回落到保本价，不会比原来更松。
    if leg1_done:
        trail = trailing_stop_px(
            peak_price=max(peak_price, price), atr_abs=atr_abs,
            breakeven_px=breakeven_px, k_trail=trail_k,
        )
        if trail > stop_line:
            stop_line, stop_leg, stop_code = float(trail), LEG_TRAIL, "TRAIL_STOP"
    # 【2026-12-24 修复·幽灵止损】动态止损线（保本 / 移动止盈）是盘中才抬高的，
    # 绝不能用「当日最低(day_low)」回判触及——否则会被抬高止损线之前的早盘低点误触发
    # （典型: 12-24 汇川 58.39、宁波华翔 20.23 这类「时间与价格对不上」的成交）。
    # 动态线只认「采样价穿越」；初始止损(LEG_STOP)自建仓起一直有效，day_low 仍成立。
    if stop_leg == LEG_STOP:
        _stop_fill = _fill_stop(price, day_low, stop_line)
    else:
        _stop_fill = float(price) if float(price) <= stop_line + 1e-9 else None
    _add(stop_leg, _stop_fill, close_all=True, reason_code=stop_code)

    # ---- 2) 当日跌幅线（默认 shadow；engine 传 0 进来即自动关闭）----
    if day_drop_px > 0:
        _add(LEG_DAY_DROP, _fill_stop(price, day_low, day_drop_px), close_all=True,
             reason_code="DAY_DROP")

    # ---- 5) 破均线（结构失效）----
    # 【2026-12-24 用户规则】跌破 MA20、尾盘 14:50 仍未收回(price<MA20) → 一律卖出：
    #   盘中破线不卖（避免被盘中量化洗出去），只在尾段确认失败才清仓；不受「已保本」门控。
    if ma20 > 0 and ma20_late and price < ma20:
        _add(LEG_MA20, price, close_all=True, reason_code="MA20_LATE_BREAK")
    # MA10 尾段破位（沿用旧逻辑：仅在已保本后由均线接管，防开盘噪声双杀）
    _ma_active = (not ma_after_breakeven_only) or leg1_done
    if _ma_active and ma10_late and ma10 > 0:
        _add(LEG_MA10, price if price < ma10 else None, close_all=True,
             reason_code="MA10_LATE_BREAK")

    # ---- 6) 第二腿 +1.5R ----
    if not leg2_done and leg2_shares > 0:
        _add(LEG_LEG2, _fill_take(price, day_high, leg2_px),
             mark_leg2_done=True, reason_code="TAKE_PROFIT_LEG2")

    # ---- 7) 第一腿 +0.8R ----
    if not leg1_done and leg1_shares > 0:
        _add(LEG_LEG1, _fill_take(price, day_high, leg1_px),
             mark_leg1_done=True, reason_code="TAKE_PROFIT_LEG1")

    # ---- 8) 当日涨幅线（影子模式外不得启用；engine 传 0 即关闭）----
    if day_rise_px > 0:
        _add(LEG_DAY_RISE, _fill_take(price, day_high, day_rise_px), close_all=True,
             reason_code="DAY_RISE")

    # ---- 9) 时间止损：T+N 未达 0.5R 且没创过新高 ----
    if int(trading_days_held) >= int(time_stop_days) and time_stop_days > 0:
        r_now = (price / entry_price - 1.0) / width_pct
        no_new_high = peak_price <= entry_price * 1.005
        if r_now < float(time_stop_min_r) and no_new_high:
            _add(LEG_TIME, price, close_all=True, reason_code="TIME_STOP")

    # ---- 10) 到期强平 ----
    if timeout:
        _add(LEG_TIMEOUT, price, close_all=True, reason_code="TIMEOUT")

    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0])
    _prio, leg, fill, kw = candidates[0]
    close_all = bool(kw.get("close_all"))
    mark1 = bool(kw.get("mark_leg1_done"))
    mark2 = bool(kw.get("mark_leg2_done"))
    if close_all:
        qty = int(shares_held)
    elif leg == LEG_LEG1:
        qty = min(int(leg1_shares), int(shares_held))
    elif leg == LEG_LEG2:
        qty = min(int(leg2_shares), int(shares_held))
    else:
        qty = int(shares_held)
    if qty <= 0:
        return None
    # 第一腿成交后止损立即上移到含费成本（这笔交易从此刻起不可能亏）
    new_stop: Optional[float] = None
    if mark1 and not close_all:
        new_stop = max(float(stop_px), float(breakeven_px))
    return ExitDecision(
        leg=leg,
        fill_px=float(fill),
        shares=int(qty),
        new_stop_px=new_stop,
        mark_leg1_done=mark1,
        mark_leg2_done=mark2,
        close_all=close_all or qty >= int(shares_held),
        reason_code=str(kw.get("reason_code") or leg),
    )


def r_multiple(*, pnl_pct: float, width_pct: float) -> Optional[float]:
    """已实现收益折算成 R 倍数（pnl_pct 为小数，如 0.024 = +2.4%）。

    R 倍数是唯一能跨战法、跨波动环境比较的口径：
    同一战法在低波动票上赚 2%、高波动票上赚 5%，按 % 看后者更好，
    按 R 看可能一样 —— 因为前者 R 更窄。归因必须用 R。
    """
    try:
        w = float(width_pct)
        p = float(pnl_pct)
    except (TypeError, ValueError):
        return None
    if w <= 0:
        return None
    return p / w


def mfe_capture_ratio(*, realized_pct: float, mfe_pct: float) -> Optional[float]:
    """MFE 捕获率 = 已实现收益 / 持有期最大浮盈。

    回答的是「卖点烂不烂」：
      · >0.8 极好（几乎卖在最高点附近）；
      · 0.4~0.8 正常（吃到大半段）；
      · <0.3 说明每次都是「冲高不卖、回落才卖」—— 该反思出场，不是选股。
    MFE<=0（从没浮盈过）时返回 None，不参与均值（否则会把分母 0 拉进来污染）。
    """
    try:
        m = float(mfe_pct)
        r = float(realized_pct)
    except (TypeError, ValueError):
        return None
    if m <= 0:
        return None
    return r / m


__all__ = [
    "LOT",
    "LEG_STOP",
    "LEG_LEG1",
    "LEG_LEG2",
    "LEG_TRAIL",
    "LEG_BREAKEVEN",
    "LEG_TIME",
    "LEG_MA20",
    "LEG_MA10",
    "LEG_DAY_DROP",
    "LEG_DAY_RISE",
    "LEG_TIMEOUT",
    "LadderPlan",
    "ExitDecision",
    "plan_entry",
    "atr_for_entry",
    "structural_pct_for_entry",
    "risk_budget_shares",
    "trailing_stop_px",
    "decide_exit",
    "r_multiple",
    "mfe_capture_ratio",
    "sanitize_bars",
]
