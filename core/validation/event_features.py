"""事件特征影子评估（P1）：把（正向/负向）事件与成交按窗口对齐，比较「命中事件 vs 未命中」的期望差。

只做 shadow 统计：event 类 alpha 若要走「特征」，必须先预注册、并用多重检验折扣
（deflated_pass_threshold(n_trials)）判定，不能因为一次 diff>0 就上生产。
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Sequence

from core.validation import stats as _stats
from core.validation.veto_shadow import match_events


def tag_trades(trades: Iterable[Any], events: Iterable[Any], *, direction: str = "positive",
               lookback_days: int = 5, min_strength: int = 1,
               event_types: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
    """给每笔交易打标签：是否在窗口内命中了指定方向/强度/类型的事件。"""
    policy = {"directions": (str(direction).lower(),), "min_strength": int(min_strength),
              "event_types": list(event_types) if event_types else None}
    matched = match_events(trades or [], events or [], policy=policy, lookback_days=lookback_days)
    out: List[Dict[str, Any]] = []
    for tr, hits in zip(trades or [], matched):
        out.append({
            "trade": tr, "event_hit": bool(hits),
            "event_type": (hits[0]["event_type"] if hits else ""),
            "event_strength": (hits[0]["strength"] if hits else 0),
            "event_date": (hits[0]["date8"] if hits else ""),
        })
    return out


def _pnl(trade: Any) -> Optional[float]:
    if isinstance(trade, dict):
        for k in ("pnl_pct", "net_pnl_pct", "net_return_pct", "return_pct"):
            if trade.get(k) is not None:
                try:
                    return float(trade.get(k))
                except (TypeError, ValueError):
                    return None
    else:
        for k in ("pnl_pct", "net_pnl_pct", "net_return_pct", "return_pct"):
            v = getattr(trade, k, None)
            if v is not None:
                try:
                    return float(v)
                except (TypeError, ValueError):
                    return None
    return None


def _entry_of(trade: Any) -> str:
    if isinstance(trade, dict):
        for k in ("entry_date", "trade_date", "signal_date", "entry"):
            if trade.get(k):
                s = str(trade.get(k)).replace("-", "").split(" ")[0].strip()
                return s[:8] if len(s) >= 8 and s[:8].isdigit() else ""
    return ""


def evaluate_event_feature(trades: Iterable[Any], events: Iterable[Any], *, direction: str = "positive",
                           lookback_days: int = 5, min_strength: int = 1,
                           event_types: Optional[Sequence[str]] = None, n_trials: int = 1,
                           min_n: int = 20) -> Dict[str, Any]:
    """事件特征影子：in-event 组 vs out-event 组的期望差与 t 统计量、多重检验门槛。"""
    tagged = tag_trades(trades, events, direction=direction, lookback_days=lookback_days,
                        min_strength=min_strength, event_types=event_types)
    ins: List[float] = []
    outs: List[float] = []
    for row in tagged:
        p = _pnl(row["trade"])
        if p is None:
            continue
        (ins if row["event_hit"] else outs).append(p)
    n_in, n_out = len(ins), len(outs)
    mean_in = (_stats.mean(ins) if ins else 0.0)
    mean_out = (_stats.mean(outs) if outs else 0.0)
    diff = mean_in - mean_out
    sd_in = _stats.sd(ins)
    sd_out = _stats.sd(outs)
    denom = 0.0
    if n_in >= 2 and n_out >= 2:
        denom = (sd_in * sd_in / n_in + sd_out * sd_out / n_out) ** 0.5
    t_stat = (diff / denom) if denom > 0 else 0.0
    thr = _stats.deflated_pass_threshold(int(n_trials or 1))
    shadow_passed = bool(n_in >= min_n and n_out >= min_n and diff > 0 and t_stat >= thr)
    return {
        "direction": direction, "lookback_days": int(lookback_days), "n_trials": int(n_trials or 1),
        "n_in": n_in, "n_out": n_out,
        "mean_in": round(mean_in, 4), "mean_out": round(mean_out, 4), "diff": round(diff, 4),
        "t_stat": round(t_stat, 3), "deflated_threshold": round(thr, 3),
        "shadow_passed": shadow_passed,
        "detail": f"in={n_in} 笔 均值 {mean_in:.3f}% / out={n_out} 笔 均值 {mean_out:.3f}% / "
                  f"差 {diff:+.3f}% / t={t_stat:.2f} (门槛 {thr:.2f}, n_trials={int(n_trials or 1)})",
    }
