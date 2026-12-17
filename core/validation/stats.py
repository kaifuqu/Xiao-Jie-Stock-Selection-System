"""验证层统计工具：bootstrap 置信区间（含按信号日聚类）、Wilson 区间、purged K-Fold、多重检验折扣门槛。

纯函数、stdlib-only（math / random / statistics），不依赖 numpy / scipy，可离线运行。
借鉴自 xiaozhu-quant-core 的验证层思路，按小杰口径（按建仓日聚类、单笔与聚类两套）重写。
"""

from __future__ import annotations

import math
import random
from typing import Any, Dict, List, Sequence, Tuple


def mean(xs: Sequence[float]) -> float:
    xs = [float(x) for x in xs]
    return (sum(xs) / len(xs)) if xs else 0.0


def sd(xs: Sequence[float]) -> float:
    """样本标准差（n-1 分母）。样本不足返回 0.0。"""
    vals = [float(x) for x in xs]
    n = len(vals)
    if n < 2:
        return 0.0
    m = sum(vals) / n
    var = sum((x - m) ** 2 for x in vals) / (n - 1)
    return math.sqrt(max(0.0, var))


def t_stat_one_sample(xs: Sequence[float]) -> float:
    """单样本 t 统计量 = mean / (sd / sqrt(n))。sd<=0 或样本不足返回 0.0。"""
    vals = [float(x) for x in xs]
    n = len(vals)
    if n < 2:
        return 0.0
    s = sd(vals)
    if s <= 0.0:
        return 0.0
    return mean(vals) / (s / math.sqrt(n))


def _percentile(sorted_vals: Sequence[float], q: float) -> float:
    """对已排序序列做线性插值分位（q∈[0,1]）。"""
    vals = list(sorted_vals)
    if not vals:
        return 0.0
    if q <= 0.0:
        return float(vals[0])
    if q >= 1.0:
        return float(vals[-1])
    idx = q * (len(vals) - 1)
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    if lo == hi:
        return float(vals[lo])
    return float(vals[lo] * (hi - idx) + vals[hi] * (idx - lo))


def bootstrap_ci_mean(samples: Sequence[float], iters: int = 2000, seed: int = 42,
                      alpha: float = 0.05) -> Tuple[float, float, float]:
    """单笔 bootstrap：返回 (点估计均值, 下界, 上界)。"""
    vals = [float(x) for x in samples]
    if not vals:
        return 0.0, 0.0, 0.0
    rng = random.Random(int(seed))
    n = len(vals)
    draws: List[float] = []
    for _ in range(max(1, int(iters))):
        s = sum(vals[rng.randrange(n)] for _ in range(n))
        draws.append(s / n)
    draws.sort()
    return mean(vals), _percentile(draws, alpha / 2.0), _percentile(draws, 1.0 - alpha / 2.0)


def bootstrap_ci_mean_clustered(samples: Sequence[float], clusters: Sequence[Any],
                                iters: int = 2000, seed: int = 42,
                                alpha: float = 0.05) -> Tuple[float, float, float]:
    """按 cluster（信号日）整簇重抽样的 bootstrap：返回 (点估计均值, 下界, 上界)。

    同一 cluster 内的样本永远一起进出，正确反映「同一天多笔高度相关」，
    避免把 349 笔落在 22 天当成 349 个独立样本而虚高置信度。
    """
    vals = [float(x) for x in samples]
    if not vals:
        return 0.0, 0.0, 0.0
    groups: Dict[Any, List[float]] = {}
    for v, c in zip(vals, clusters):
        groups.setdefault(c, []).append(v)
    keys = list(groups.keys())
    rng = random.Random(int(seed))
    m = len(keys)
    draws: List[float] = []
    for _ in range(max(1, int(iters))):
        total = 0.0
        cnt = 0
        for _ in range(m):
            k = keys[rng.randrange(m)]
            g = groups[k]
            total += sum(g)
            cnt += len(g)
        draws.append(total / cnt if cnt else 0.0)
    draws.sort()
    return mean(vals), _percentile(draws, alpha / 2.0), _percentile(draws, 1.0 - alpha / 2.0)


def wilson_interval(k: int, n: int, z: float = 1.96) -> Tuple[float, float, float]:
    """胜率 Wilson 区间：返回 (p, 下界, 上界)。n<=0 返回 (0,0,0)。"""
    if n <= 0:
        return 0.0, 0.0, 0.0
    p = float(k) / float(n)
    denom = 1.0 + z * z / n
    center = (p + z * z / (2.0 * n)) / denom
    half = (z * math.sqrt((p * (1.0 - p) + z * z / (4.0 * n)) / n)) / denom
    return p, max(0.0, center - half), min(1.0, center + half)


def purged_kfold_splits(n: int, k: int = 5, embargo: int = 1) -> List[Tuple[List[int], List[int]]]:
    """按序 purged K-Fold：返回 (train_idx, test_idx) 列表。

    test 段前后各 embargo 个样本从 train 剔除，避免信息泄漏（重叠标签/持有时段）。
    """
    n = int(n)
    if n <= 0:
        return []
    k = max(2, int(k))
    fold = n // k
    if fold < 1:
        return []
    out: List[Tuple[List[int], List[int]]] = []
    for i in range(k):
        test_start = i * fold
        test_end = n if i == k - 1 else (i + 1) * fold
        test_idx = list(range(test_start, test_end))
        train_idx = [
            j for j in range(n)
            if j < test_start - embargo or j >= test_end + embargo
        ]
        out.append((train_idx, test_idx))
    return out


def _norm_cdf(x: float) -> float:
    return 0.5 * math.erfc(-float(x) / math.sqrt(2.0))


def norm_ppf(p: float) -> float:
    """标准正态分位（二分法逼近，stdlib-only）。"""
    p = min(max(float(p), 1e-12), 1.0 - 1e-12)
    lo, hi = -10.0, 10.0
    for _ in range(200):
        mid = (lo + hi) / 2.0
        if _norm_cdf(mid) < p:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2.0


def deflated_pass_threshold(n_trials: int, alpha: float = 0.05,
                            t_min: float = 1.0, t_max: float = 4.5) -> float:
    """多重检验折扣门槛：尝试次数越多，要求的 t 门槛越高（Bonferroni 思路）。

    单次 alpha→t≈1.645；n_trials=10→≈2.58；n_trials=69→≈3.2。封顶 t_max。
    """
    n = max(1, int(n_trials or 1))
    a = alpha / n
    t = norm_ppf(1.0 - a)
    return float(min(max(t, t_min), t_max))


# ---------------- 便捷组合 ----------------

def summarize_returns(returns_pct: Sequence[float], clusters: Sequence[Any] = None,
                      *, clustered: bool = True, iters: int = 2000, seed: int = 42,
                      n_trials: int = 1) -> Dict[str, float]:
    """把收益率序列汇成门禁常用量：均值、t、聚类/单笔 CI 下界、多重检验门槛。"""
    if clusters is not None and clustered:
        m, lo, hi = bootstrap_ci_mean_clustered(returns_pct, clusters, iters=iters, seed=seed)
    else:
        m, lo, hi = bootstrap_ci_mean(returns_pct, iters=iters, seed=seed)
    return {
        "mean": m,
        "t_stat": t_stat_one_sample(returns_pct),
        "ci_low": lo,
        "ci_high": hi,
        "deflated_threshold": deflated_pass_threshold(n_trials),
    }
