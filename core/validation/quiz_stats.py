"""统计学化的考卷判据：命中率必须相对 baseline + 聚类 bootstrap + Wilson CI，而不是裸阈值。

背景：agent_golden_quiz 的 A2 旧判据「命中率 ≥55%」在市场普涨时几乎必然通过，
且没有按独立信号日聚类、没有置信区间。这里提供可复算的严格判据：
- baseline：多数类基线 max(上涨占比, 下跌占比)（「永远猜多数方向」的命中率下限）；
- 区间：Wilson（二项）与按信号日聚类的 bootstrap（同日多笔高度相关，不能当独立样本）；
- 通过条件：样本足、聚类 CI 下界 > baseline、超额 ≥ min_excess。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Tuple

from core.validation import stats as _stats


def majority_baseline(truths: Sequence[bool]) -> float:
    """多数类基线：永远猜多数方向能达到的命中率（≤0.5 的样本多数类至少 0.5）。"""
    vals = [bool(x) for x in truths]
    n = len(vals)
    if n == 0:
        return 0.5
    up = sum(1 for x in vals if x)
    return max(up, n - up) / n


def compare_hit_rate(outcomes: Sequence[bool], clusters: Optional[Sequence[Any]] = None, *,
                     baseline: Optional[float] = None, min_n: int = 60, alpha: float = 0.05,
                     batched: bool = True, iters: int = 2000, seed: int = 42,
                     min_excess: float = 0.0) -> Dict[str, Any]:
    """对比命中率与 baseline。

    outcomes: 每条「方向判对/判错」的 True/False 序列（只含已计分的样本）。
    clusters: 每条 outcome 对应的信号日/日期（用于聚类 bootstrap）；None 退化为单笔 bootstrap。
    baseline: 若不传，取 0.5（裸硬币）；调用方通常传 majority_baseline(actual_direction)。
    """
    ys = [1.0 if bool(x) else 0.0 for x in (outcomes or [])]
    n = len(ys)
    if n == 0:
        return {"n": 0, "hits": 0, "hit_rate": None, "baseline": baseline if baseline is not None else 0.5,
                "ci_low": None, "ci_high": None, "wilson_low": None, "wilson_high": None,
                "excess": None, "passed": False, "provisional": True,
                "independent_days": 0, "detail": "无已计分样本"}
    hits = int(sum(ys))
    hit_rate = hits / n
    base = baseline if baseline is not None else 0.5
    wil = _stats.wilson_interval(hits, n)
    wil_lo, wil_hi = wil[1], wil[2]
    if clusters is not None and len(clusters) == n and batched:
        _, ci_lo, ci_hi = _stats.bootstrap_ci_mean_clustered(ys, list(clusters), iters=iters, seed=seed, alpha=alpha)
        ind_days = len({c for c in clusters})
        ci_kind = "clustered_by_day"
    else:
        _, ci_lo, ci_hi = _stats.bootstrap_ci_mean(ys, iters=iters, seed=seed, alpha=alpha)
        ind_days = n
        ci_kind = "per_trade"
    excess = hit_rate - base
    passed = bool(n >= int(min_n) and ci_lo > base and excess >= float(min_excess))
    return {
        "n": n, "hits": hits, "hit_rate": round(hit_rate, 4), "baseline": round(base, 4),
        "ci_kind": ci_kind, "ci_low": round(ci_lo, 4), "ci_high": round(ci_hi, 4),
        "wilson_low": round(wil_lo, 4), "wilson_high": round(wil_hi, 4),
        "excess": round(excess, 4), "independent_days": int(ind_days),
        "passed": passed, "provisional": bool(n < int(min_n)),
        "detail": f"命中率 {hit_rate:.1%}，{ci_kind} 95%CI 下界 {ci_lo:.1%}，baseline {base:.1%}，"
                  f"超额 {excess:+.1%}，独立日 {ind_days}",
    }


def evaluate_direction_quiz(hits: int, misses: int, actual_truths: Sequence[bool],
                            clusters: Optional[Sequence[Any]] = None, *, min_n: int = 60,
                            min_excess: float = 0.0, iters: int = 2000, seed: int = 42) -> Dict[str, Any]:
    """便捷封装：hits/misses 计数 + 实际涨跌标签（算多数类基线）→ compare_hit_rate。"""
    n = int(hits) + int(misses)
    outcomes = [True] * int(hits) + [False] * int(misses)
    base = majority_baseline(actual_truths)
    return compare_hit_rate(outcomes, clusters, baseline=base, min_n=min_n,
                            min_excess=min_excess, iters=iters, seed=seed)
