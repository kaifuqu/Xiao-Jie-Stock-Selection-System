# -*- coding: utf-8 -*-
"""core/midterm/stops.py — 四合一止损/止盈（成本8% / 峰值回撤8pp / 时间止损10日 / 平台破位）

借鉴 imdodd/AIStock4A 的 stops.py + backtest_pullback.py 生产口径：
  · 成本止损     ：收盘 ≤ 入场价 × (1 − cost_stop_pct%)；
  · 峰值回撤止盈 ：持仓最高收盘相对入场收益 ≥ 8pp 后启动，收盘 ≤ 最高收盘 × (1 − 8%)；
  · 时间止损     ：持仓 ≥ 10 个交易日且收益 < 3%；
  · 平台破位     ：收盘 < 入场前 60 个交易日的最低收盘（结构止损，简单可回测）。

为什么用「平台破位」而不是「买点前高」：回踩买入价必然低于突破前高，若拿前高当枢轴会当日误触发；
改用「买入前 60 日最低收盘」才符合「买在均线、卖在结构破位」的因果顺序。

红线：纯函数，只算「若买后」的止损触发，不写库、不下单。
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Sequence

from .config import P6Config


def stop_levels(entry_price: Optional[float], pivot: Optional[float], atr20: Optional[float],
                platform_low: Optional[float], cfg: Optional[P6Config] = None) -> Dict[str, Optional[float]]:
    """给出四条止损/风险线的价位（供看板展示，不判定触发）。"""
    cfg = cfg or P6Config()
    out: Dict[str, Optional[float]] = {
        "cost_stop": None, "atr_stop": None, "platform_break": None, "peak_trail_trigger": None,
    }
    try:
        if entry_price:
            out["cost_stop"] = round(float(entry_price) * (1 - float(cfg.cost_stop_pct) / 100.0), 2)
        if pivot and atr20:
            out["atr_stop"] = round(float(pivot) - float(cfg.atr_stop_k) * float(atr20), 2)
        if platform_low:
            out["platform_break"] = round(float(platform_low), 2)
        if entry_price:
            out["peak_trail_trigger"] = round(float(entry_price) * (1 + float(cfg.peak_trail_start_pct) / 100.0), 2)
    except (TypeError, ValueError):
        pass
    return out


def evaluate_exit(entry_price: Optional[float], entry_date: Optional[str],
                  bars: Sequence[Mapping[str, Any]], platform_low: Optional[float] = None,
                  cfg: Optional[P6Config] = None) -> Dict[str, Any]:
    """按四合一规则逐日判定是否退出。

    bars：从**入场日当天起**的日线序列（含入场日；后续为持有期），元素含 date/close。
    返回：{exit, reason, exit_date, exit_price, hold_days, gain_pct, peak_gain_pct, peak_close}
    reason ∈ {None, "cost_stop", "platform_break", "peak_trail", "time_stop"}（先触发先返回）。
    """
    cfg = cfg or P6Config()
    if not bars or entry_price is None:
        return {"exit": False, "reason": None, "exit_date": None, "exit_price": None,
                "hold_days": 0, "gain_pct": None, "peak_gain_pct": None, "peak_close": None}
    try:
        entry_price = float(entry_price)
    except (TypeError, ValueError):
        return {"exit": False, "reason": None, "exit_date": None, "exit_price": None,
                "hold_days": 0, "gain_pct": None, "peak_gain_pct": None, "peak_close": None}

    cost_stop = entry_price * (1 - float(cfg.cost_stop_pct) / 100.0)
    peak = entry_price
    peak_gain_pct = 0.0

    for idx, b in enumerate(bars):
        try:
            close = float(b["close"])
        except (TypeError, ValueError, KeyError):
            continue
        peak = max(peak, close)
        gain_pct = (close / entry_price - 1) * 100 if entry_price else 0.0
        peak_gain_pct = (peak / entry_price - 1) * 100 if entry_price else 0.0
        hold_days = idx  # 入场日 idx=0；每过一根日线 +1（交易日口径）

        reason: Optional[str] = None
        if close <= cost_stop:
            reason = "cost_stop"
        elif platform_low is not None and close < float(platform_low):
            reason = "platform_break"
        elif peak_gain_pct >= float(cfg.peak_trail_start_pct) and \
                close <= peak * (1 - float(cfg.peak_trail_dd_pct) / 100.0):
            reason = "peak_trail"
        elif hold_days >= int(cfg.time_stop_days) and gain_pct < float(cfg.time_stop_min_gain_pct):
            reason = "time_stop"

        if reason:
            return {"exit": True, "reason": reason, "exit_date": str(b.get("date")),
                    "exit_price": round(close, 2), "hold_days": hold_days,
                    "gain_pct": round(gain_pct, 2), "peak_gain_pct": round(peak_gain_pct, 2),
                    "peak_close": round(peak, 2)}

    close = float(bars[-1].get("close") or entry_price)
    return {"exit": False, "reason": None, "exit_date": None, "exit_price": None,
            "hold_days": len(bars) - 1,
            "gain_pct": round((close / entry_price - 1) * 100, 2) if entry_price else None,
            "peak_gain_pct": round(peak_gain_pct, 2), "peak_close": round(peak, 2)}


__all__ = ["stop_levels", "evaluate_exit"]
