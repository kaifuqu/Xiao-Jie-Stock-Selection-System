# -*- coding: utf-8 -*-
"""
core/stop_rule_backtest.py — 按「真实止损/止盈规则」的策略回测器

【为什么需要这个模块（核心问题）】
系统原先把「战法有效性」算成「买入后死拿到 T+N 日收盘」的收益，
但模拟盘/实盘实际执行的是「+8% 止盈 / -3% 止损 / T+1 / 到期强平」。
两者是**完全不同的交易规则**——用 A 的数据去评价 B，结论会系统性失真：
  · 一个盘中冲高 +12% 又回落收平的战法，按「死拿」算出 0%，
    但按「+8% 就跑」其实早就落袋为安了；
  · 反之，一个慢涨但波动大的战法，死拿看着不错，按 -3% 止损却频繁被洗出去。

本模块用**日线 OHLC**还原真实成交，模拟用户实际要跑的规则：
  1. 信号日收盘后产生 → 次日**开盘价买入**（P5盘后/收盘后必然如此；不吃未来函数）
  2. 买入当日 T+1 锁定，**当天不可卖**
  3. 之后每个交易日：盘中触及 +X% 止盈价 / -Y% 止损价即成交
  3b.【2026-11-05 新增】当日跌幅离场：相对**昨收**跌到 -Z%（默认 -3%）即成交，
     与持仓盈亏无关（浮盈也卖）。它与 -Y% 止损是两条独立的线：
     止损看买入价，这条看「今天这只票的跌幅」。
  4. **跳空处理**（诚实关键）：早盘跳空低开到止损价下方 → 按开盘价成交（亏更多），
     不会让你「恰好」在 -3% 卖在一个根本触及不到的价格上；跳空高开越过止盈同理
  5. 同日既触止盈又触止损（高开回落）→ 保守按**先触止损**处理（不美化结果）
  6. 【2026-11-19 关闭】超过最大持有日仍未触发 → 最后一日收盘强平
     （max_hold_days<=0 时不启用，用户要求卖出只按原有规则）
  7. 买入/卖出均计滑点 + 佣金 + 印花税 + 过户费（净口径）

【输出】
  · 每笔交易明细（买卖价、出场原因、持有天数、净盈亏）
  · 按战法聚合：胜率、期望值、止盈率、止损率、盈利因子、最大单笔回撤
  · 全局汇总：总样本、总体胜率、总期望、盈亏比

【口径冻结】
  · 一律净口径（扣全部费用 + 滑点）。
  · 胜率 = 净收益 > 0 的笔数 / 总笔数。
  · 期望值 = 平均每笔净收益率（这是最该看的数：>0 才可能长期赚钱）。
  · 盈利因子 = 总盈利 / 总亏损绝对值（>1.5 才算健康，>2 优秀）。
  · 样本 < MIN_SAMPLE 不标「可信」。

本模块只读、不写库、不碰实盘，纯分析，绝对安全。
"""
from __future__ import annotations

import logging
import os
import sys
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

# 允许以脚本方式直接运行（python core/stop_rule_backtest.py）
if __package__ in (None, ""):
    sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

_log = logging.getLogger(__name__)

# 【2026-11-28 10→20 / 30→60】与 honest_report 同口径：样本多一点才好下结论。
# 「样本中等」区间（20~59 笔）只做展示，不参与可信度背书与最优评选。
MIN_SAMPLE = 20
STRONG_SAMPLE = 60
LOT_SIZE = 100
# 每笔回测的名义本金（用于把「百分比收益」换算成「赚多少钱」的直觉；不参与胜率统计）
NOMINAL_NOTIONAL = 100000.0


@dataclass
class StopRuleConfig:
    """回测参数（默认对齐模拟盘：+6%/-3%，T+1，到期强平已关闭=0）。"""

    take_profit_pct: float = 6.0
    stop_loss_pct: float = -3.0
    # 【2026-11-05】当日跌幅离场：相对昨收跌到该百分比即离场（负数启用，0=关闭）。
    # 与 stop_loss_pct 的区别：止损看买入价，这条看「当日跌幅」，浮盈也可能被打掉。
    day_drop_exit_pct: float = -3.0
    # 【2026-11-17】当日涨幅离场：相对昨收涨到该百分比即离场（正数启用，0=关闭）。
    # 与 take_profit_pct 的区别：止盈看买入价，这条看「当日涨幅」，止盈性质。
    day_rise_exit_pct: float = 6.0
    # 【2026-11-19 用户关闭到期强平】0 = 不启用（与 config.yaml paper_trading 一致）
    max_hold_days: int = 0
    # 滑点：买入上浮、卖出下调。默认 0.1%，比 0 诚实得多。
    slippage_pct: float = 0.1
    # 费用（对齐 config.yaml paper_trading.fee）
    commission_rate: float = 0.0003
    commission_min: float = 5.0
    stamp_tax_rate: float = 0.0005
    transfer_fee_rate: float = 0.00001
    # 买入方式：
    #   next_open    = 次日开盘（最真实，引擎/门禁主口径）
    #   push_price   = 信号价（偏乐观，P3/P4 引擎实际口径）
    #   next_close   = 次日收盘（无分钟线时「延迟到 09:45」的日线代理）
    #   pullback_next= 次日回踩限价单（限价 = 参考价 ×(1-pullback_pct/100)），未触及 → no_fill
    entry_mode: str = "next_open"
    # D 臂（回踩限价）参数：限价相对参考价（entry.push_price，缺省用信号日收盘）回撤百分比
    pullback_pct: float = 1.0
    # ==================== 【2026-11-27 出场阶梯 v3】====================
    # exit_mode：legacy = 旧固定 -X%/+Y% 规则；atr = ATR 阶梯（与 engine 同一套参数）。
    # 【为什么回测必须支持新规则】「测的和跑的不是一套规则」是本模块存在的唯一理由；
    # 引擎切到 ATR 阶梯后回测若仍按 -3%/+6% 算，诚实报告会立刻与现实脱节。
    exit_mode: str = "legacy"
    atr_period: int = 14
    atr_k_stop: float = 1.2
    stop_cap_ratio: float = 0.045
    atr_min_bars: int = 15
    leg1_r: float = 0.8
    leg2_r: float = 1.5
    leg1_frac: float = 1.0 / 3.0
    leg2_frac: float = 1.0 / 3.0
    breakeven_fee_pct: float = 0.005
    trail_k_atr: float = 1.5
    time_stop_days: int = 3
    time_stop_min_r: float = 0.5
    ma_after_breakeven_only: bool = True
    # 【2026-11-19 审计补丁A·反事实A/B】出场触发语义（配对差分的唯一变量）：
    #   ohlc       = 现行引擎语义：止盈看日内 high（限价单）、止损看日内 low（条件单）
    #   close_only = 旧 30 秒采样近似：止盈只在「收盘价」越过止盈线时触发（冲高全部丢失）；
    #                止损仍看 low —— 30 秒采样必然观察到低位停留，止损两侧都会被采到。
    # 硬性约束：两组的止损触发与全部成交价保持一致（take_px/stop_px 成交），
    # 只差「止盈触发是否依赖日内冲高」 → 共同交易对的净收益相同 ⇒ 配对差分的前提成立。
    touch_mode: str = "ohlc"


@dataclass
class Trade:
    """一笔回测交易。"""

    ts_code: str
    strategy_ids: List[str]
    name: str
    pool: str
    signal_date: str
    entry_date: str = ""
    entry_price: float = 0.0
    exit_date: str = ""
    exit_price: float = 0.0
    exit_reason: str = ""      # TAKE_PROFIT / STOP_LOSS / DAY_DROP / DAY_RISE / TIMEOUT
    holding_days: int = 0
    shares: int = 0
    net_pnl: float = 0.0
    net_pnl_pct: float = 0.0
    status: str = "ok"         # ok / pending（数据不足未可评估）
    # 【2026-11-19 审计补丁A·洞2】同一根日K内止盈线与止损线都被触及时置 True：
    # 按保守口径记止损出场，但事后要能用这个标记剥离"双触主导误差项"。
    both_touched: bool = False


def _round_price(p: float) -> float:
    from core.paper_trading.fees import round_price

    return round_price(p)


def _slip(price: float, side: str, slippage_pct: float) -> float:
    from core.paper_trading.fees import apply_slippage

    return apply_slippage(price, side, slippage_pct)


def _fees(buy_px: float, sell_px: float, shares: int, cfg: StopRuleConfig):
    from core.paper_trading.fees import compute_fee

    fb = compute_fee(
        price=buy_px, shares=shares, side="BUY",
        commission_rate=cfg.commission_rate, commission_min=cfg.commission_min,
        stamp_tax_rate=cfg.stamp_tax_rate, transfer_fee_rate=cfg.transfer_fee_rate,
    )
    fs = compute_fee(
        price=sell_px, shares=shares, side="SELL",
        commission_rate=cfg.commission_rate, commission_min=cfg.commission_min,
        stamp_tax_rate=cfg.stamp_tax_rate, transfer_fee_rate=cfg.transfer_fee_rate,
    )
    return fb, fs


def _simulate_atr_one(
    buy_px: float,
    bars: List[Dict[str, Any]],
    buy_idx: int,
    cfg: StopRuleConfig,
) -> Tuple[float, str, int, bool, float]:
    """ATR 阶梯出场回测（与 engine 的 _atr_exit_decision 同规则、同优先级）。

    返回 (卖出价, 出场原因, 出场下标, 是否双触, 峰值价)。

    【纪律】这里的任何一条判定都必须与 core/paper_trading/exit_rules_v3.decide_exit
    保持一致 —— 两处规则一旦分叉，「回测口径 = 实盘口径」的承诺就断了。
    共用的是同一个 decide_exit 函数，本函数只负责把日线 bar 喂成 tick。
    """
    from core.paper_trading import exit_rules_v3 as _x3

    # ATR 只用买入日之前的 bar（防前视，与引擎一致）
    pre_h = [b.get("high", 0.0) for b in bars[:buy_idx]]
    pre_l = [b.get("low", 0.0) for b in bars[:buy_idx]]
    pre_c = [b.get("close", 0.0) for b in bars[:buy_idx]]
    need = max(int(cfg.atr_min_bars), int(cfg.atr_period) + 1)
    atr_abs = 0.0
    struct_pct = 0.0
    if len(pre_c) >= need:
        atr_abs = _x3.atr_for_entry(pre_h, pre_l, pre_c, asof_counter=len(pre_c),
                                    period=int(cfg.atr_period))
        struct_pct = _x3.structural_pct_for_entry(buy_px, pre_h, pre_l, pre_c,
                                                  asof_counter=len(pre_c))
    if atr_abs <= 0:
        # 宽度不可得 → 与引擎 fail-closed 一致：不产生交易（调用方标 pending）
        return 0.0, "ATR_UNAVAILABLE", buy_idx, False, buy_px
    shares = 1000  # 股数只影响分批取整口径，不影响收益率
    plan = _x3.plan_entry(
        entry_price=buy_px, shares=shares, atr_abs=atr_abs,
        structural_dist_pct=struct_pct, k_atr=float(cfg.atr_k_stop),
        stop_cap_ratio=float(cfg.stop_cap_ratio),
        leg1_r=float(cfg.leg1_r), leg2_r=float(cfg.leg2_r),
        breakeven_fee_pct=float(cfg.breakeven_fee_pct),
    )
    if plan is None:
        return 0.0, "ATR_UNAVAILABLE", buy_idx, False, buy_px

    shares_left = plan.leg1_shares + plan.leg2_shares + plan.remainder_shares
    leg1_done = leg2_done = False
    peak = buy_px
    # 分批：按「加权平均卖出价」还原总收益（每腿独立计入股数）
    proceeds = 0.0
    sold = 0
    exit_reason = ""
    exit_idx = buy_idx
    both = False
    stop_px = plan.stop_px

    for j in range(buy_idx + 1, len(bars)):
        b = bars[j]
        o, h, l, c = (float(b.get(k) or 0.0) for k in ("open", "high", "low", "close"))
        if o <= 0 or h <= 0 or l <= 0 or c <= 0:
            continue
        peak = max(peak, h)
        # 跳空：开盘已越过止损/止盈 → 按开盘价（诚实，更差）
        d = _x3.decide_exit(
            price=c, day_high=h, day_low=l,
            shares_held=shares_left, entry_price=buy_px, width_pct=plan.width_pct,
            stop_px=stop_px, leg1_px=plan.leg1_px, leg2_px=plan.leg2_px,
            leg1_shares=plan.leg1_shares, leg2_shares=plan.leg2_shares,
            breakeven_px=plan.breakeven_px, atr_abs=atr_abs, peak_price=peak,
            leg1_done=leg1_done, leg2_done=leg2_done,
            trading_days_held=j - buy_idx,
            time_stop_days=int(cfg.time_stop_days),
            time_stop_min_r=float(cfg.time_stop_min_r),
            trail_k=float(cfg.trail_k_atr),
        )
        if d is None:
            continue
        fill = float(d.fill_px)
        # 跳空修正：开盘方向更差时按开盘价
        if d.close_all and o < fill and o <= stop_px + 1e-9:
            fill = o
        qty = min(int(d.shares), shares_left)
        if qty <= 0:
            continue
        proceeds += fill * qty
        sold += qty
        shares_left -= qty
        exit_idx = j
        exit_reason = d.leg
        if d.mark_leg1_done:
            leg1_done = True
            stop_px = max(stop_px, plan.breakeven_px)
        if d.mark_leg2_done:
            leg2_done = True
        if shares_left <= 0:
            break
    if sold <= 0:
        return 0.0, "NO_EXIT", buy_idx, False, peak
    avg_sell = proceeds / sold
    return avg_sell, exit_reason, exit_idx, both, peak


def simulate_one(
    entry: Dict[str, Any],
    bars: List[Dict[str, Any]],
    cfg: StopRuleConfig,
) -> Trade:
    """模拟单条信号的完整交易（bars 为该股票按日期升序的日线，含 open/high/low/close/trade_date）。"""
    ts_code = str(entry.get("ts_code") or "")
    strat = entry.get("strategy_ids") or []
    if isinstance(strat, str):
        # 【2026-11-30 P0 修复·碎片】signal_log.strategy_ids 是列表字符串
        # （'["P5-05A", "P5-03A", "P5-08"]'）。旧实现按逗号 split，产出
        # '["P5-05A"' / '"P5-03A"' / '"P5-08"]' —— 每个战法都被拆成带 JSON 引号/括号的碎片，
        # 回测聚合按字符串分桶 → 同一战法被拆成 3~4 个桶，红牌表据此落盘出 '"P5-13C"' 这类脏 ID。
        # 改为走 registry 的原子 ID 抽取（正则），一次把碎片还原成 P5-05A / P5-03A / P5-08。
        try:
            from core.strategy_id_registry import parse_atomic_strategy_ids

            _ids = parse_atomic_strategy_ids(strat)
        except Exception:
            _ids = []
        strat = _ids if _ids else [x.strip() for x in strat.replace("|", ",").split(",") if x.strip()]
    tr = Trade(
        ts_code=ts_code, strategy_ids=list(strat),
        name=str(entry.get("name") or ""), pool=str(entry.get("pool") or ""),
        signal_date=str(entry.get("signal_date") or ""),
    )
    if len(bars) < 2:
        tr.status = "pending"
        return tr

    # 定位信号日在 bars 中的位置（信号日 = log_date）
    sig_idx = None
    for i, b in enumerate(bars):
        if str(b.get("trade_date") or "") >= tr.signal_date:
            # 用第一个 >= 信号日的 bar 作为基准；真正买入看 entry_mode
            sig_idx = i
            break
    if sig_idx is None:
        tr.status = "pending"
        return tr

    # 确定买入
    _em = str(getattr(cfg, "entry_mode", "next_open") or "next_open").strip().lower()
    if _em == "next_close":
        # C 臂（延迟入场日线代理）：次日收盘价买入。本地无分钟线，无法还原 09:45 精确价。
        buy_idx = sig_idx + 1
        if buy_idx >= len(bars):
            tr.status = "pending"
            return tr
        raw_buy = float(bars[buy_idx].get("close") or 0.0)
        if raw_buy <= 0:
            raw_buy = float(bars[buy_idx].get("open") or 0.0)
        if raw_buy <= 0:
            tr.status = "pending"
            return tr
        tr.entry_date = str(bars[buy_idx].get("trade_date") or "")
    elif _em == "pullback_next":
        # D 臂（回踩限价单）：次日挂 limit = ref×(1-pullback_pct/100)。
        #   · 次日 open 已低于限价 → 按更优的开盘价成交（跳空低开，限价单以更优价成交）
        #   · 次日 low 触及限价 → 按限价成交
        #   · 未触及 → no_fill（空仓，不计入统计，单列成交率）
        buy_idx = sig_idx + 1
        if buy_idx >= len(bars):
            tr.status = "pending"
            return tr
        _ref = float(entry.get("push_price") or 0.0)
        if _ref <= 0:
            _ref = float(bars[sig_idx].get("close") or 0.0)
        if _ref <= 0:
            tr.status = "pending"
            return tr
        _pb = max(0.0, float(getattr(cfg, "pullback_pct", 1.0) or 0.0))
        _limit = _round_price(_ref * (1.0 - _pb / 100.0))
        _nb = bars[buy_idx]
        _no = float(_nb.get("open") or 0.0)
        _nl = float(_nb.get("low") or 0.0)
        if _no <= 0 and _nl <= 0:
            tr.status = "pending"
            return tr
        if _no > 0 and _no <= _limit:
            raw_buy = _no
        elif _nl > 0 and _nl <= _limit:
            raw_buy = _limit
        else:
            tr.status = "no_fill"
            tr.entry_date = str(_nb.get("trade_date") or "")
            return tr
        tr.entry_date = str(_nb.get("trade_date") or "")
    elif _em == "push_price":
        buy_idx = sig_idx
        raw_buy = float(entry.get("push_price") or 0.0)
        if raw_buy <= 0:
            tr.status = "pending"
            return tr
        tr.entry_date = str(bars[buy_idx].get("trade_date") or "")
    else:  # next_open（默认，引擎/门禁主口径）
        buy_idx = sig_idx + 1
        if buy_idx >= len(bars):
            tr.status = "pending"   # 信号太新，还没有次日数据
            return tr
        raw_buy = float(bars[buy_idx].get("open") or 0.0)
        if raw_buy <= 0:
            raw_buy = float(bars[buy_idx].get("close") or 0.0)
        if raw_buy <= 0:
            tr.status = "pending"
            return tr
        tr.entry_date = str(bars[buy_idx].get("trade_date") or "")

    buy_px = _slip(raw_buy, "BUY", cfg.slippage_pct)
    if buy_px <= 0:
        tr.status = "pending"
        return tr
    tr.entry_price = buy_px

    # ==================== 【2026-11-27】ATR 阶梯分支 ====================
    # 用同一套 decide_exit 规则跑日线；与引擎的区别只有「喂 tick 的粒度」
    # （引擎 30 秒采样 + 日内 high/low，回测用日线 OHLC）。
    if str(getattr(cfg, "exit_mode", "legacy") or "legacy").strip().lower() == "atr":
        avg_sell, _leg, _eidx, _both, _peak = _simulate_atr_one(buy_px, bars, buy_idx, cfg)
        if avg_sell <= 0 or _leg in ("ATR_UNAVAILABLE", "NO_EXIT"):
            tr.status = "pending"
            return tr
        sell_px = _slip(avg_sell, "SELL", cfg.slippage_pct)
        if sell_px <= 0:
            tr.status = "pending"
            return tr
        tr.exit_price = sell_px
        tr.exit_reason = _leg
        tr.exit_date = str(bars[_eidx].get("trade_date") or "")
        tr.holding_days = _eidx - buy_idx
        tr.both_touched = bool(_both)
        shares = int(NOMINAL_NOTIONAL / buy_px) // LOT_SIZE * LOT_SIZE
        if shares <= 0:
            shares = LOT_SIZE
        tr.shares = shares
        fb, fs = _fees(buy_px, sell_px, shares, cfg)
        tr.net_pnl = fs.cash_delta + fb.cash_delta
        cost_basis = -fb.cash_delta
        tr.net_pnl_pct = (tr.net_pnl / cost_basis * 100.0) if cost_basis > 0 else 0.0
        tr.status = "ok"
        return tr

    take_px = _round_price(buy_px * (1.0 + cfg.take_profit_pct / 100.0))
    stop_px = _round_price(buy_px * (1.0 + cfg.stop_loss_pct / 100.0))

    # T+1：买入当日不可卖，从 buy_idx+1 开始评估
    exit_price = 0.0
    exit_reason = ""
    exit_idx = None
    # 【2026-11-19 用户关闭到期强平】max_hold_days <= 0 = 不启用：持有到最后可用数据日
    mh = int(cfg.max_hold_days or 0)
    last_idx = (len(bars) - 1) if mh <= 0 else min(buy_idx + mh, len(bars) - 1)
    for j in range(buy_idx + 1, last_idx + 1):
        o = float(bars[j].get("open") or 0.0)
        h = float(bars[j].get("high") or 0.0)
        low = float(bars[j].get("low") or 0.0)
        c = float(bars[j].get("close") or 0.0)
        if o <= 0 or h <= 0 or low <= 0 or c <= 0:
            continue
        # 【2026-11-05】当日跌幅离场线：昨收 = 前一根 bar 的收盘（买入次日就取买入日收盘）。
        # 与 stop_px 的区别：stop_px 看买入价，这条看「当日跌幅」，浮盈也能被打掉。
        day_drop_px = 0.0
        if float(cfg.day_drop_exit_pct) < 0.0:
            _prev_close = float(bars[j - 1].get("close") or 0.0)
            if _prev_close > 0:
                day_drop_px = _round_price(_prev_close * (1.0 + float(cfg.day_drop_exit_pct) / 100.0))
        # 【2026-11-17】当日涨幅离场线：相对昨收涨到阈值（正数启用，0=关闭）。
        day_rise_px = 0.0
        if float(cfg.day_rise_exit_pct) > 0.0:
            _prev_close_r = float(bars[j - 1].get("close") or 0.0)
            if _prev_close_r > 0:
                day_rise_px = _round_price(_prev_close_r * (1.0 + float(cfg.day_rise_exit_pct) / 100.0))
        # 【2026-11-19 审计补丁A·反事实A/B】触发语义（配对差分的唯一变量）：
        #   ohlc       → 止盈看日内 high（限价单会被瞬时冲高成交）；止损看日内 low
        #   close_only → 止盈只在「收盘价」越过止盈线（旧 30 秒采样看不到瞬时冲高）；
        #                止损仍看 low（30 秒采样必见低位，止损两侧都会被采到）
        # 硬性约束：两组止损触发与全部成交价一致（固定 take_px/stop_px），
        # 共同交易对的净收益相同 → 配对差分的前提成立（不要把"旧语义"写成第二份模拟器）。
        _tm = str(getattr(cfg, "touch_mode", "ohlc") or "ohlc").strip().lower()
        if _tm == "intraday":  # 兼容旧命名（tools 早期参数名）
            _tm = "ohlc"
        # 跳空优先判定（诚实：开盘已越过阈值，按开盘价成交）——两组同口径，不参与 A/B 变量
        if o <= stop_px:
            exit_price, exit_reason, exit_idx = o, "STOP_LOSS", j
            break
        if o >= take_px:
            exit_price, exit_reason, exit_idx = o, "TAKE_PROFIT", j
            break
        if day_drop_px > 0 and o <= day_drop_px:
            exit_price, exit_reason, exit_idx = o, "DAY_DROP", j
            break
        if day_rise_px > 0 and o >= day_rise_px:
            exit_price, exit_reason, exit_idx = o, "DAY_RISE", j
            break
        if _tm == "close_only":
            hit_take = c >= take_px
            _rise_cond = (day_rise_px > 0 and c >= day_rise_px)
        else:
            hit_take = h >= take_px
            _rise_cond = (day_rise_px > 0 and h >= day_rise_px)
        _take_exit_px = take_px
        _stop_cond = low <= stop_px
        _drop_cond = (day_drop_px > 0 and low <= day_drop_px)
        _stop_exit_px = stop_px
        _drop_exit_px = day_drop_px
        _rise_exit_px = day_rise_px
        # 两条止损线各自独立判定（不能先取 min：持仓深套时 stop_px 远低于当日跌幅线，
        # 先取 min 会把「本该在当日跌幅线出掉」的仓位当成继续扛到深套，严重失真）。
        stop_hits: List[Tuple[float, int, str]] = []
        if _stop_cond:
            stop_hits.append((_stop_exit_px, 0, "STOP_LOSS"))
        if _drop_cond:
            stop_hits.append((_drop_exit_px, 1, "DAY_DROP"))
        if stop_hits:
            # 同日双触（含止盈+止损）：保守按先触止损处理（不美化）；
            # 两条止损线都够到时取更低成交价（更差），同价则记 STOP_LOSS。
            # 【2026-11-19 审计补丁A·洞2】双触必须打标记：剔除它才能证明限价语义修复的净效果。
            if hit_take:
                tr.both_touched = True
            exit_price, _prio, exit_reason = min(stop_hits)
            exit_idx = j
            break
        if hit_take:
            exit_price, exit_reason, exit_idx = _take_exit_px, "TAKE_PROFIT", j
            break
        # 【2026-11-17】当日涨幅离场：止盈性质，放在止盈判定之后（止盈是主口径先记录）
        if _rise_cond:
            exit_price, exit_reason, exit_idx = _rise_exit_px, "DAY_RISE", j
            break

    if exit_idx is None:
        # 【2026-11-19 用户关闭到期强平】mh <= 0：规则已移除，数据用尽仍未触发 → pending（不计入结果）
        if mh <= 0:
            tr.status = "pending"
            return tr
        # 到期强平：最后一日收盘
        j = last_idx
        c = float(bars[j].get("close") or 0.0)
        if c <= 0:
            tr.status = "pending"
            return tr
        exit_price, exit_reason, exit_idx = c, "TIMEOUT", j
        # 数据没到 max_hold 就用完了 → 其实还没成熟，标 pending 不计入
        if (last_idx - buy_idx) < mh and j == len(bars) - 1:
            tr.status = "pending"
            return tr

    sell_px = _slip(exit_price, "SELL", cfg.slippage_pct)
    if sell_px <= 0:
        tr.status = "pending"
        return tr
    tr.exit_price = sell_px
    tr.exit_reason = exit_reason
    tr.exit_date = str(bars[exit_idx].get("trade_date") or "")
    tr.holding_days = exit_idx - buy_idx

    # 按名义本金换成整手股数，计真实费用
    shares = int(NOMINAL_NOTIONAL / buy_px) // LOT_SIZE * LOT_SIZE
    if shares <= 0:
        shares = LOT_SIZE
    tr.shares = shares
    fb, fs = _fees(buy_px, sell_px, shares, cfg)
    tr.net_pnl = fs.cash_delta + fb.cash_delta   # 卖出流入 - 买入流出
    cost_basis = -fb.cash_delta                   # 买入总成本（正）
    tr.net_pnl_pct = (tr.net_pnl / cost_basis * 100.0) if cost_basis > 0 else 0.0
    tr.status = "ok"
    return tr


def aggregate(
    trades: List[Trade],
    cfg: Optional[StopRuleConfig] = None,
    *,
    signal_dates: Optional[Dict[int, str]] = None,
) -> Dict[str, Any]:
    """按战法聚合已成交（status=ok）的交易。

    【2026-11-30 P0 修复·代际归一】
    旧实现直接拿 Trade.strategy_ids 分桶，而该字段来自 signal_log.strategy_ids
    的逗号 split —— 两个叠加的污染：
      ① 碎片桶：'["P5-05A"' / '"P5-05A"]' / '"P5-05A"' 被当成三个不同战法；
      ② 裸号跨代际混账：旧 08（超级中军点火）与新 08（趋势质量）落在同一个 "P5-08" 桶。
    结果红牌表「拦错方向」。现在统一走 core.strategy_generations：
      先按信号日折算到现行编号（旧号迁移、已删除别名丢弃），再分桶。
    没有任何一行的编号能披露代际时（signal_dates 缺省），按交易日实际行为准 ——
    Trade.signal_date 本身可用于判定期次，故这里优先用它。
    """
    from core.strategy_generations import canonicalize_many
    from core.strategy_id_registry import parse_atomic_strategy_ids

    ok = [t for t in trades if t.status == "ok"]
    agg: Dict[str, Dict[str, Any]] = {}

    def _bucket(cid: str) -> Dict[str, Any]:
        if cid not in agg:
            agg[cid] = {"n": 0, "win": 0, "pnls": [], "pcts": [], "days": [],
                        "stop": 0, "day_drop": 0, "day_rise": 0, "take": 0, "timeout": 0,
                        "profit": 0.0, "loss": 0.0}
        return agg[cid]

    for t in ok:
        # 期次以该笔信号自己的 signal_date 为准（Trade.signal_date 已是 YYYYMMDD）
        era_date = t.signal_date or (signal_dates or {}).get(id(t)) or ""
        # 兜底：即便上游仍传进带 JSON 引号/括号的碎片，也在这里还原成原子 ID
        raw_ids: List[str] = []
        for x in (t.strategy_ids or []):
            raw_ids.extend(parse_atomic_strategy_ids(x) or [str(x)])
        for cid in canonicalize_many(raw_ids, era_date):
            b = _bucket(cid)
            b["n"] += 1
            b["pnls"].append(t.net_pnl)
            b["pcts"].append(t.net_pnl_pct)
            b["days"].append(t.holding_days)
            if t.net_pnl > 0:
                b["win"] += 1
                b["profit"] += t.net_pnl
            else:
                b["loss"] += abs(t.net_pnl)
            if t.exit_reason == "STOP_LOSS":
                b["stop"] += 1
            elif t.exit_reason == "DAY_DROP":
                b["day_drop"] += 1
            elif t.exit_reason == "DAY_RISE":
                b["day_rise"] += 1
            elif t.exit_reason == "TAKE_PROFIT":
                b["take"] += 1
            elif t.exit_reason == "TIMEOUT":
                b["timeout"] += 1

    rows: List[Dict[str, Any]] = []
    for cid, b in agg.items():
        n = b["n"]
        avg_pct = (sum(b["pcts"]) / n) if n > 0 else 0.0
        profit_factor = (b["profit"] / b["loss"]) if b["loss"] > 0 else (float("inf") if b["profit"] > 0 else 0.0)
        rows.append({
            "strategy_id": cid,
            "n": n,
            "win_rate": (b["win"] / n * 100.0) if n > 0 else 0.0,
            "avg_pnl_pct": avg_pct,
            "avg_pnl_amt": (sum(b["pnls"]) / n) if n > 0 else 0.0,
            "total_pnl_amt": sum(b["pnls"]),
            "take_rate": (b["take"] / n * 100.0) if n > 0 else 0.0,
            "stop_rate": (b["stop"] / n * 100.0) if n > 0 else 0.0,
            "day_drop_rate": (b["day_drop"] / n * 100.0) if n > 0 else 0.0,
            "day_rise_rate": (b["day_rise"] / n * 100.0) if n > 0 else 0.0,
            "timeout_rate": (b["timeout"] / n * 100.0) if n > 0 else 0.0,
            "avg_hold_days": (sum(b["days"]) / n) if n > 0 else 0.0,
            "profit_factor": profit_factor,
            "sample_ok": n >= MIN_SAMPLE,
            "sample_label": ("样本充足" if n >= STRONG_SAMPLE else ("样本中等" if n >= MIN_SAMPLE else "样本不足")),
        })
    # 排序：可信样本优先 → 期望值（最该看的指标）
    rows.sort(key=lambda r: (r["sample_ok"], r["avg_pnl_pct"]), reverse=True)

    # 全局
    total_n = len(ok)
    total_win = sum(1 for t in ok if t.net_pnl > 0)
    total_profit = sum(t.net_pnl for t in ok if t.net_pnl > 0)
    total_loss = sum(-t.net_pnl for t in ok if t.net_pnl < 0)
    global_pf = (total_profit / total_loss) if total_loss > 0 else (float("inf") if total_profit > 0 else 0.0)
    global_avg_pct = (sum(t.net_pnl_pct for t in ok) / total_n) if total_n > 0 else 0.0
    # 【2026-11-19 审计补丁A·洞2】双触占比：>20% 说明"固定按止损记账"是主导误差项，
    # 必须先按此修正结论再谈胜负（这是证明限价/条件单语义修复效果的前置指标）。
    both_n = sum(1 for t in ok if t.both_touched)
    return {
        "available": True,
        "rows": rows,
        "summary": {
            "n_trades": total_n,
            "win_rate": (total_win / total_n * 100.0) if total_n > 0 else 0.0,
            "avg_pnl_pct": global_avg_pct,
            "profit_factor": global_pf,
            "total_pnl_amt": sum(t.net_pnl for t in ok),
            "both_touched_n": both_n,
            "both_touched_ratio": (both_n / total_n * 100.0) if total_n > 0 else 0.0,
        },
        "config": cfg or StopRuleConfig(),
    }


def _load_bars(con: Any, codes: List[str], since: str) -> Dict[str, List[Dict[str, Any]]]:
    """按代码加载日线 OHLC（升序）。日期比较统一去横线，兼容 DATE/VARCHAR 两种存储。"""
    if not codes:
        return {}
    placeholders = ",".join(["?"] * len(codes))
    rows = con.execute(
        f"SELECT ts_code, CAST(trade_date AS VARCHAR) AS trade_date, open, high, low, close "
        f"FROM daily_data WHERE ts_code IN ({placeholders}) "
        f"AND REPLACE(CAST(trade_date AS VARCHAR), '-', '') >= ? "
        f"ORDER BY ts_code, trade_date",
        list(codes) + [since],
    ).fetchall()
    out: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        code = str(r[0])
        out.setdefault(code, []).append({
            "trade_date": str(r[1] or "").replace("-", "")[:8],
            "open": float(r[2] or 0.0), "high": float(r[3] or 0.0),
            "low": float(r[4] or 0.0), "close": float(r[5] or 0.0),
        })
    return out


def load_signal_entries(
    con: Any,
    *,
    pool: Optional[str] = None,
    lookback_days: int = 180,
) -> Tuple[List[Dict[str, Any]], str]:
    """读取回测信号（统一日期归一化），返回 (entries, since_yyyymmdd)。

    【2026-11-19 修复】log_date 若为 DATE 类型，CAST 成 VARCHAR 是 '2026-11-19' 带横线格式，
    与 'YYYYMMDD' 的 since 做字面比较会整表过滤为 0（'2026-11-19' < '20260523'），
    回测样本静默归零。统一 REPLACE 去掉横线后再比较，两种存储格式都兼容。
    """
    import datetime as _dt

    since = (_dt.date.today() - _dt.timedelta(days=int(lookback_days))).strftime("%Y%m%d")
    sql = (
        "SELECT ts_code, name, pool, strategy_ids, push_price, "
        "REPLACE(CAST(log_date AS VARCHAR), '-', '') AS sig_date "
        "FROM signal_log WHERE push_price > 0 "
        "AND REPLACE(CAST(log_date AS VARCHAR), '-', '') >= ? "
    )
    params: List[Any] = [since]
    if pool:
        sql += " AND pool = ?"
        params.append(pool)
    sql += " ORDER BY log_date"
    sig_rows = con.execute(sql, params).fetchall()

    entries: List[Dict[str, Any]] = []
    for r in sig_rows:
        entries.append({
            "ts_code": str(r[0] or ""),
            "name": str(r[1] or ""),
            "pool": str(r[2] or ""),
            "strategy_ids": str(r[3] or ""),
            "push_price": float(r[4] or 0.0),
            "signal_date": str(r[5] or "").replace("-", "")[:8],
        })
    return entries, since


def exit_cfg_kwargs_from_paper(pc: Any) -> Dict[str, Any]:
    """从模拟盘配置对象提取「出场口径」参数（StopRuleConfig 可直接 ** 展开）。

    【2026-12 唯一来源】出场阶梯 v3 参数此前在三处各抄一份：
      · run_stop_rule_backtest(use_paper_config=True) 的默认加载；
      · honest_report 正向/悲观两条回测；
      · tools 里的手动回测。
    悲观口径漏传 exit_mode 的断层就是这么来的（引擎跑 ATR、悲观口径按 legacy 算）。
    现在所有路径都从这里取，口径再分叉只可能是有人绕开本函数。
    """
    return {
        "exit_mode": str(getattr(pc, "exit_mode", "legacy") or "legacy"),
        "atr_period": int(getattr(pc, "atr_period", 14)),
        "atr_k_stop": float(getattr(pc, "atr_k_stop", 1.2)),
        "stop_cap_ratio": float(getattr(pc, "stop_cap_ratio", 0.045)),
        "atr_min_bars": int(getattr(pc, "atr_min_bars", 15)),
        "leg1_r": float(getattr(pc, "leg1_r", 0.8)),
        "leg2_r": float(getattr(pc, "leg2_r", 1.5)),
        "leg1_frac": float(getattr(pc, "leg1_frac", 1.0 / 3.0)),
        "leg2_frac": float(getattr(pc, "leg2_frac", 1.0 / 3.0)),
        "breakeven_fee_pct": float(getattr(pc, "breakeven_fee_ratio", 0.005)),
        "trail_k_atr": float(getattr(pc, "trail_k_atr", 1.5)),
        "time_stop_days": int(getattr(pc, "time_stop_days", 3)),
        "time_stop_min_r": float(getattr(pc, "time_stop_min_r", 0.5)),
        "ma_after_breakeven_only": bool(getattr(pc, "ma_after_breakeven_only", True)),
    }


def run_stop_rule_backtest(
    con: Any,
    *,
    cfg: Optional[StopRuleConfig] = None,
    pool: Optional[str] = None,
    lookback_days: int = 180,
    use_paper_config: bool = True,
) -> Dict[str, Any]:
    """从 signal_log 读取信号，按真实止损规则回测并聚合。

    【关键】use_paper_config=True（默认）时，止盈/止损/滑点/持有天数/费率
    直接取自模拟盘配置（config.yaml 的 paper_trading 段），
    保证「回测用的规则」与「模拟盘/实盘跑的规则」**永远一致**。
    这是本改造的核心：口径统一，结论才有意义。
    """
    c = cfg or StopRuleConfig()
    if use_paper_config and cfg is None:
        try:
            from core.paper_trading.config import load_config

            pc = load_config()
            c = StopRuleConfig(
                take_profit_pct=pc.take_profit_pct,
                stop_loss_pct=pc.stop_loss_pct,
                day_drop_exit_pct=float(getattr(pc, "day_drop_exit_pct", -3.0)),
                day_rise_exit_pct=float(getattr(pc, "day_rise_exit_pct", 6.0)),
                max_hold_days=int(getattr(pc, "max_hold_days", 0)),
                slippage_pct=pc.slippage_pct,
                commission_rate=pc.commission_rate,
                commission_min=pc.commission_min,
                stamp_tax_rate=pc.stamp_tax_rate,
                transfer_fee_rate=pc.transfer_fee_rate,
                # 【2026-11-27】出场口径必须同源：引擎切 ATR 阶梯后，回测若仍按
                # 固定 -3%/+6% 算，诚实报告/战法榜立刻与现实脱节（「测的≠跑的」）。
                **exit_cfg_kwargs_from_paper(pc),
            )
        except Exception as e:  # noqa: BLE001
            _log.warning("[止损规则回测] 读模拟盘配置失败，用默认值: %s", e)
    try:
        entries, since = load_signal_entries(con, pool=pool, lookback_days=lookback_days)
    except Exception as e:  # noqa: BLE001
        _log.warning("[止损规则回测] 读取 signal_log 失败: %s", e)
        return {"available": False, "error": str(e)[:200], "rows": [], "trades": []}
    codes = sorted({e["ts_code"] for e in entries if e["ts_code"]})
    bars = _load_bars(con, codes, since)

    trades: List[Trade] = []
    for e in entries:
        b = bars.get(e["ts_code"]) or []
        if not b:
            continue
        trades.append(simulate_one(e, b, c))

    result = aggregate(trades, c)
    result["trades"] = [
        {"ts_code": t.ts_code, "strategy_ids": t.strategy_ids, "entry_date": t.entry_date,
         "exit_date": t.exit_date, "exit_reason": t.exit_reason, "holding_days": t.holding_days,
         "net_pnl_pct": round(t.net_pnl_pct, 2), "status": t.status}
        for t in trades if t.status == "ok"
    ]
    result["pending_count"] = sum(1 for t in trades if t.status == "pending")
    result["no_fill_count"] = sum(1 for t in trades if t.status == "no_fill")
    return result


def format_report(result: Dict[str, Any]) -> str:
    """把回测结果格式化成可读文本。"""
    if not result.get("available"):
        return f"[止损规则回测] 不可用: {result.get('error')}"
    cfg: StopRuleConfig = result.get("config") or StopRuleConfig()
    s = result.get("summary") or {}
    lines = [
        "===== 按真实止损规则回测（+%.0f%%止盈 / %.0f%%止损 / 当日跌幅%.0f%% / 当日涨幅+%.0f%% / 最多持有%d日 / 滑点%.2f%%）=====" % (
            cfg.take_profit_pct, cfg.stop_loss_pct, cfg.day_drop_exit_pct,
            cfg.day_rise_exit_pct, cfg.max_hold_days, cfg.slippage_pct),
        "总成交笔数: %d | 胜率: %.1f%% | 平均每笔净收益: %+.2f%% | 盈利因子: %s" % (
            int(s.get("n_trades", 0)), float(s.get("win_rate", 0.0)),
            float(s.get("avg_pnl_pct", 0.0)),
            ("%.2f" % s["profit_factor"]) if s.get("profit_factor") not in (None) and s.get("profit_factor") != float("inf") else "∞"),
        "（未成熟待观察: %d 条，不计入统计）" % int(result.get("pending_count", 0)),
        "",
        "%-10s %5s %7s %9s %7s %7s %8s %8s %7s %8s" % (
            "战法", "样本", "胜率", "期望/笔", "止盈率", "止损率", "当日跌幅", "当日涨幅", "均持仓", "盈利因子"),
    ]
    for r in (result.get("rows") or [])[:20]:
        pf = r.get("profit_factor")
        pf_s = ("∞" if pf == float("inf") else ("%.2f" % pf)) if pf is not None else "—"
        lines.append("%-10s %5d %6.1f%% %8+.2f%% %6.0f%% %6.0f%% %7.0f%% %7.0f%% %6.1f %8s  %s" % (
            r["strategy_id"], r["n"], r["win_rate"], r["avg_pnl_pct"],
            r["take_rate"], r["stop_rate"], r.get("day_drop_rate", 0.0),
            r.get("day_rise_rate", 0.0),
            r["avg_hold_days"], pf_s, r["sample_label"]))
    lines.append("")
    lines.append("解读：期望/笔 >0 才有长期赚钱可能；盈利因子 >1.5 健康、>2 优秀；"
                 "样本不足的战法先别下结论。")
    return "\n".join(lines)


def _self_test() -> None:
    """纯逻辑自检：覆盖止盈、止损、跳空、到期、T+1 不卖。"""
    cfg = StopRuleConfig(take_profit_pct=8.0, stop_loss_pct=-3.0, max_hold_days=10, slippage_pct=0.0)
    # 入场价 = 次日 open = 10.0；止盈 10.80，止损 9.70
    base = [
        {"trade_date": "20260101", "open": 9.9, "high": 10.0, "low": 9.8, "close": 9.9},   # 信号日
        {"trade_date": "20260102", "open": 10.0, "high": 10.2, "low": 9.9, "close": 10.1},  # 买入日
        {"trade_date": "20260103", "open": 10.1, "high": 10.6, "low": 10.0, "close": 10.4},  # 未触发
        {"trade_date": "20260104", "open": 10.5, "high": 10.9, "low": 10.4, "close": 10.8},  # 触止盈(10.8)
    ]
    tr = simulate_one({"ts_code": "600000", "strategy_ids": ["P3-01"], "signal_date": "20260101"}, base, cfg)
    assert tr.status == "ok", tr.status
    assert tr.entry_price == 10.0, tr.entry_price
    assert tr.exit_reason == "TAKE_PROFIT", tr.exit_reason
    assert tr.holding_days == 2, tr.holding_days   # 买入日+2
    assert tr.net_pnl_pct > 7.0, tr.net_pnl_pct

    # 止损：先跌到 9.6（<9.70）
    base2 = [
        {"trade_date": "20260101", "open": 9.9, "high": 10.0, "low": 9.8, "close": 9.9},
        {"trade_date": "20260102", "open": 10.0, "high": 10.2, "low": 9.9, "close": 10.1},
        {"trade_date": "20260103", "open": 10.0, "high": 10.1, "low": 9.6, "close": 9.65},  # 触止损
    ]
    tr2 = simulate_one({"ts_code": "600001", "strategy_ids": ["P3-02"], "signal_date": "20260101"}, base2, cfg)
    assert tr2.exit_reason == "STOP_LOSS", tr2.exit_reason
    assert abs(tr2.exit_price - 9.70) < 0.001, tr2.exit_price
    assert tr2.net_pnl_pct < -2.0, tr2.net_pnl_pct

    # 跳空低开：次日直接开在 9.5（低于止损 9.70）→ 按开盘 9.5 成交，亏损更大
    base3 = [
        {"trade_date": "20260101", "open": 9.9, "high": 10.0, "low": 9.8, "close": 9.9},
        {"trade_date": "20260102", "open": 10.0, "high": 10.2, "low": 9.9, "close": 10.1},
        {"trade_date": "20260103", "open": 9.5, "high": 9.6, "low": 9.4, "close": 9.45},  # 跳空低开
    ]
    tr3 = simulate_one({"ts_code": "600002", "strategy_ids": ["P3-03"], "signal_date": "20260101"}, base3, cfg)
    assert tr3.exit_reason == "STOP_LOSS", tr3.exit_reason
    assert abs(tr3.exit_price - 9.5) < 0.001, ("跳空应按开盘价成交", tr3.exit_price)
    assert tr3.net_pnl_pct < -4.0, tr3.net_pnl_pct   # 比 -3% 更惨，诚实

    # 数据不足（信号太新）→ pending
    tr4 = simulate_one({"ts_code": "600003", "strategy_ids": ["P3-04"], "signal_date": "20260102"},
                       base2[:2], cfg)
    assert tr4.status == "pending", tr4.status

    # 到期强平：连续小涨没触发止盈，第10日收盘平
    base5 = [{"trade_date": "20260101", "open": 9.9, "high": 10.0, "low": 9.8, "close": 9.9},
             {"trade_date": "20260102", "open": 10.0, "high": 10.1, "low": 9.9, "close": 10.0}]
    for k in range(12):
        base5.append({"trade_date": "202601%02d" % (3 + k), "open": 10.0, "high": 10.2,
                      "low": 9.95, "close": 10.05})
    tr5 = simulate_one({"ts_code": "600004", "strategy_ids": ["P3-05"], "signal_date": "20260101"}, base5, cfg)
    assert tr5.exit_reason == "TIMEOUT", tr5.exit_reason
    assert tr5.holding_days == 10, tr5.holding_days

    # 【2026-11-05】当日跌幅离场：浮盈也会被这条规则打掉
    #   买入 10.0 → 买入日收盘 10.5；次日相对昨收回落 3%+（低点 10.15）
    #   当日跌幅线 = 10.5×0.97 = 10.185 → 命中后按 10.185 离场，此时相对买入价仍是浮盈
    base6 = [
        {"trade_date": "20260101", "open": 9.9, "high": 10.0, "low": 9.8, "close": 9.9},
        {"trade_date": "20260102", "open": 10.0, "high": 10.6, "low": 9.95, "close": 10.5},  # 买入日
        {"trade_date": "20260103", "open": 10.45, "high": 10.5, "low": 10.15, "close": 10.2},  # 当日跌幅离场
    ]
    tr6 = simulate_one({"ts_code": "600005", "strategy_ids": ["P3-06"], "signal_date": "20260101"}, base6, cfg)
    assert tr6.exit_reason == "DAY_DROP", tr6.exit_reason
    assert abs(tr6.exit_price - 10.19) < 0.011, ("当日跌幅线应取 10.5×0.97", tr6.exit_price)
    assert tr6.net_pnl_pct > 0, ("当日跌幅离场不应被算成亏损", tr6.net_pnl_pct)
    # 关闭该规则（0）后，同一根 K 线不应再因「当日跌幅」离场（数据太新 → pending）
    tr6b = simulate_one(
        {"ts_code": "600005", "strategy_ids": ["P3-06"], "signal_date": "20260101"},
        base6,
        StopRuleConfig(take_profit_pct=8.0, stop_loss_pct=-3.0, day_drop_exit_pct=0.0,
                       max_hold_days=10, slippage_pct=0.0),
    )
    assert tr6b.exit_reason != "DAY_DROP", ("关闭后不应按当日跌幅离场", tr6b.exit_reason)
    assert tr6b.status == "pending", (tr6b.status, tr6b.exit_reason)

    # 【2026-11-17】当日涨幅离场：相对昨收涨 6%+ 即止盈卖出（中间涨幅，整体止盈线未到）
    #   买入 10.0 → 买入日收盘 9.6；次日相对昨收 9.6 涨 6%+（高点 10.3 >= 9.6×1.06=10.176）
    #   止盈线 10.80（临时配置 +8%）未到、止损线未碰 → 应记为 DAY_RISE，且仍是盈利离场
    base7 = [
        {"trade_date": "20260101", "open": 9.9, "high": 10.0, "low": 9.8, "close": 9.9},
        {"trade_date": "20260102", "open": 10.0, "high": 10.05, "low": 9.55, "close": 9.6},  # 买入日
        {"trade_date": "20260103", "open": 9.9, "high": 10.3, "low": 9.85, "close": 10.25},   # 当日涨幅离场
    ]
    tr7 = simulate_one({"ts_code": "600006", "strategy_ids": ["P3-07"], "signal_date": "20260101"}, base7, cfg)
    assert tr7.exit_reason == "DAY_RISE", tr7.exit_reason
    assert abs(tr7.exit_price - 10.18) < 0.011, ("当日涨幅线应取 9.6×1.06", tr7.exit_price)
    assert tr7.net_pnl_pct > 0, ("当日涨幅离场应为盈利离场", tr7.net_pnl_pct)
    # 关闭该规则（0）后，同一根 K 线不应再因「当日涨幅」离场（数据太新 → pending）
    tr7b = simulate_one(
        {"ts_code": "600006", "strategy_ids": ["P3-07"], "signal_date": "20260101"},
        base7,
        StopRuleConfig(take_profit_pct=8.0, stop_loss_pct=-3.0, day_drop_exit_pct=-3.0,
                       day_rise_exit_pct=0.0, max_hold_days=10, slippage_pct=0.0),
    )
    assert tr7b.exit_reason != "DAY_RISE", ("关闭后不应按当日涨幅离场", tr7b.exit_reason)
    assert tr7b.status == "pending", (tr7b.status, tr7b.exit_reason)

    # 聚合
    agg = aggregate([tr, tr2, tr3, tr5, tr6, tr7])
    assert agg["summary"]["n_trades"] == 6, agg["summary"]
    print("[stop_rule_backtest] self-test OK | 止盈/止损/跳空/到期/当日跌幅/当日涨幅/T+1 全通过")


if __name__ == "__main__":
    _self_test()


__all__ = [
    "StopRuleConfig",
    "Trade",
    "simulate_one",
    "aggregate",
    "run_stop_rule_backtest",
    "format_report",
    "exit_cfg_kwargs_from_paper",
    "MIN_SAMPLE",
    "STRONG_SAMPLE",
]
