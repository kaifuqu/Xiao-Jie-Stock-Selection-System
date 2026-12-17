"""组合/交易指标：时间加权净值（TWR）、CAGR、Sharpe、利润集中度、基准超额。

TWR（时间加权收益）剔除出入金对净值的扭曲，是评估「策略本身赚不赚钱」的正确口径；
与「简单期末/期初」相比，加资/减资不会污染收益率。全部纯函数、stdlib-only。
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence


def twr(equity_points: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """时间加权收益。

    equity_points: 序列，每点为 ``{total: 期末总权益, flow: 本周期净入金(可为负/缺省0)}``。
    返回 {period_returns, index（累计 TWR 指数，起点=1.0）, cumulative_pct（累计百分比）}。
    首点的 flow 视为初始建仓，不计入收益。
    """
    pts = list(equity_points or [])
    if len(pts) < 2:
        return {"period_returns": [], "index": 1.0, "cumulative_pct": 0.0}

    def _f(p, k, default=0.0):
        try:
            v = p.get(k) if isinstance(p, dict) else None
            return float(v) if v is not None else default
        except (TypeError, ValueError):
            return default

    idx = 1.0
    period_returns: List[float] = []
    prev_total = _f(pts[0], "total", 0.0)
    for p in pts[1:]:
        total = _f(p, "total", 0.0)
        flow = _f(p, "flow", 0.0)
        base = prev_total + flow
        r = (total / base - 1.0) if base > 0 else 0.0
        period_returns.append(r)
        idx *= (1.0 + r)
        prev_total = total
    return {"period_returns": period_returns, "index": idx, "cumulative_pct": (idx - 1.0) * 100.0}


def cagr(start_equity: float, end_equity: float, days: float) -> float:
    """年化复合增长率（%）。days<=0 或起值<=0 返回 0。"""
    try:
        s, e, d = float(start_equity), float(end_equity), float(days)
    except (TypeError, ValueError):
        return 0.0
    if s <= 0 or d <= 0 or e <= 0:
        return 0.0
    return ((e / s) ** (365.25 / d) - 1.0) * 100.0


def sharpe(period_returns: Sequence[float], periods_per_year: float = 252.0, risk_free: float = 0.0) -> float:
    """年化 Sharpe（无风险默认 0）。样本不足/无波动返回 0。"""
    rs = [float(r) for r in period_returns if r is not None]
    n = len(rs)
    if n < 3 or periods_per_year <= 0:
        return 0.0
    m = sum(rs) / n
    var = sum((x - m) ** 2 for x in rs) / (n - 1)
    sd = math.sqrt(max(0.0, var))
    if sd <= 0:
        return 0.0
    return (m - float(risk_free)) / sd * math.sqrt(periods_per_year)


def max_drawdown(equity_series: Sequence[float]) -> Dict[str, float]:
    """最大回撤。返回 {fraction, pct}（fraction=0.2 即 20%）。"""
    vals = [float(v) for v in (equity_series or []) if v is not None]
    if len(vals) < 2:
        return {"fraction": 0.0, "pct": 0.0}
    peak = vals[0]
    worst = 0.0
    for v in vals:
        peak = max(peak, v)
        if peak > 0:
            worst = max(worst, (peak - v) / peak)
    return {"fraction": worst, "pct": worst * 100.0}


def top_concentration(trade_pnl: Sequence[float], top_n: int = 1) -> float:
    """前 top_n 笔盈利占总盈利(正贡献)比。全部为正也可；无正贡献返回 0。"""
    gains = [p for p in (float(x) for x in (trade_pnl or []) if x is not None) if p > 0]
    gross = sum(gains)
    if gross <= 0:
        return 0.0
    top_n = max(1, int(top_n))
    return sum(sorted(gains, reverse=True)[:top_n]) / gross


def benchmark_excess(strategy_returns: Sequence[float], benchmark_returns: Sequence[float]) -> Dict[str, float]:
    """相对基准的平均超额（百分点）。两者等长按配对平均；不等长按各自均值差。"""
    s = [float(x) for x in strategy_returns if x is not None]
    b = [float(x) for x in benchmark_returns if x is not None]
    if not s or not b:
        return {"excess_pct": 0.0}
    if len(s) == len(b):
        diffs = [si - bi for si, bi in zip(s, b)]
        return {"excess_pct": sum(diffs) / len(diffs)}
    return {"excess_pct": (sum(s) / len(s)) - (sum(b) / len(b))}
