# -*- coding: utf-8 -*-
"""core/midterm/pullback.py — 回踩均线入场纪律（不追高）

借鉴 imdodd/AIStock4A 的 tools/backtest_pullback.py 口径：
  买点日 T 之后 N 个交易日内，收盘价 ≤ MA(k) 的首日，以当日 MA(k) 价买入
  （k ∈ {5,10,20}；窗口内未回踩则该信号放弃）。

为什么这么做：突破当日常常是情绪最高点，追高容易吃回撤；等回踩均线再买，
把「情绪价」换成「结构性支撑价」，回撤更容易量化，也天然契合 P6 的「先手尾盘 + 次日回踩加仓」。

红线：纯函数，仅计算「若买」的入场价/日期，不写库、不下单。
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Sequence


def ma_at(rows: Sequence[Mapping[str, Any]], i: int, n: int) -> Optional[float]:
    """第 i 根日线的 n 日均线（收盘价口径）；不足 n 根返回 None。"""
    if n <= 0 or i + 1 < n:
        return None
    try:
        return sum(float(rows[k]["close"]) for k in range(i - n + 1, i + 1)) / n
    except (TypeError, ValueError, KeyError):
        return None


def find_pullback_entry(rows: Sequence[Mapping[str, Any]], signal_idx: int,
                        ma_days: Sequence[int] = (5, 10, 20), window: int = 5) -> Dict[str, Any]:
    """在买点日后 window 个交易日内寻找「首次收盘 ≤ MA(k)」，返回入场信息。

    返回：
      {triggered, entry_date, entry_price, ma_days_used, days_after, per_n: {...}, window}
    - 若同一天多个 k 触发，取「最大的 k」（更靠近主趋势均线，更保守）；
    - window 内未触发 → triggered=False，entry_* 为 None。
    """
    if not rows or signal_idx is None or signal_idx < 0:
        return {"triggered": False, "entry_date": None, "entry_price": None,
                "ma_days_used": None, "days_after": None, "per_n": {}, "window": window}
    n = int(window or 0)
    if n <= 0:
        return {"triggered": False, "entry_date": None, "entry_price": None,
                "ma_days_used": None, "days_after": None, "per_n": {}, "window": 0}

    last = len(rows) - 1
    per_n: Dict[int, Dict[str, Any]] = {}
    best: Optional[Dict[str, Any]] = None

    for k in ma_days:
        hit: Optional[Dict[str, Any]] = None
        for j in range(int(signal_idx) + 1, min(int(signal_idx) + 1 + n, last + 1)):
            ma = ma_at(rows, j, int(k))
            if ma is None:
                continue
            close = float(rows[j]["close"])
            if close <= ma:
                hit = {"day": j, "date": str(rows[j]["date"]),
                       "ma": round(ma, 2), "close": round(close, 2),
                       "days_after": j - int(signal_idx)}
                break
        per_n[int(k)] = hit
        if hit and (best is None
                    or hit["day"] == best["day"] and int(k) > int(best["k"])
                    or hit["day"] < best["day"]):
            best = {**hit, "k": int(k)}

    if best is None:
        return {"triggered": False, "entry_date": None, "entry_price": None,
                "ma_days_used": None, "days_after": None, "per_n": per_n, "window": n}
    return {"triggered": True, "entry_date": best["date"], "entry_price": best["ma"],
            "ma_days_used": best["k"], "days_after": best["days_after"],
            "per_n": per_n, "window": n}


__all__ = ["ma_at", "find_pullback_entry"]
