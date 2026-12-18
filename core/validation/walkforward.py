"""walk-forward 样本外稳定性、参数扰动稳健性、样本外评估。

借鉴 xiaozhu-quant-core 的 validation/walkforward.py，按小杰可用形态重写：
小杰的策略是「固定战法」，所以 walk-forward 的核心价值是「跨时间窗口的稳定性」——
把真实成交按建仓时间切成若干连续窗口，要求「多数窗口悲观期望为正」，
这等价于用真实历史证明「不是靠某一段行情吃饭」。

同时提供：
- ``split_walkforward_dates``：滚动折的日期切分（供将来接 stop_rule_backtest 重放）；
- ``check_param_robustness``：对参数做 ±delta 扰动，取最差悲观期望（防过拟合到某组参数）；
- ``evaluate_oos``：对显式样本外成交列表给出门禁友好的 pass 报告。
"""

from __future__ import annotations

import math
from typing import Any, Callable, Dict, List, Optional, Sequence

from core.validation.config import ValidationConfig


def _norm_date(d: Any) -> str:
    s = str(d or "").replace("-", "").split(" ")[0].strip()
    return s[:8] if s.isdigit() and len(s) >= 8 else ""


def _pct_of(trade: Any) -> Optional[float]:
    names = ("pnl_pct", "net_pnl_pct", "net_return_pct", "return_pct")
    v = None
    if isinstance(trade, dict):
        for n in names:
            if trade.get(n) is not None:
                v = trade.get(n)
                break
    else:
        for n in names:
            if getattr(trade, n, None) is not None:
                v = getattr(trade, n)
                break
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _date_of(trade: Any) -> str:
    names = ("entry_date", "entry", "trade_date", "signal_date")
    v = ""
    if isinstance(trade, dict):
        for n in names:
            if trade.get(n):
                v = trade.get(n)
                break
    else:
        for n in names:
            if getattr(trade, n, None):
                v = getattr(trade, n)
                break
    return _norm_date(v)


def split_walkforward_dates(dates: Sequence[str], n_folds: int = 4, train_frac: float = 0.6,
                            embargo: int = 1) -> List[Dict[str, str]]:
    """把排序后的交易日序列切成 n_folds 个「训练窗 + 随后的测试窗」折。

    返回每折 {fold, train_start, train_end, test_start, test_end}。embargo 暂不体现在日期上，
    由重放侧按「测试窗起点前跳过 embargo 个交易日」实现。
    """
    ds = sorted({_norm_date(d) for d in dates if _norm_date(d)})
    n = len(ds)
    n_folds = max(2, int(n_folds or 2))
    if n < n_folds * 2:
        return []
    span = n // n_folds
    train_frac = min(max(float(train_frac or 0.6), 0.2), 0.9)
    out: List[Dict[str, str]] = []
    for i in range(n_folds):
        block_start = i * span
        block_end = n if i == n_folds - 1 else (i + 1) * span
        b = ds[block_start:block_end]
        if not b:
            continue
        cut = max(1, int(len(b) * train_frac))
        train, test = b[:cut], b[cut:]
        if not test:
            continue
        out.append({
            "fold": str(i + 1),
            "train_start": train[0], "train_end": train[-1],
            "test_start": test[0], "test_end": test[-1],
        })
    return out


def _excess_of(trade: Any) -> Optional[float]:
    """交易的相对基准超额（百分点）；无则 None。"""
    names = ("excess_pct", "net_excess_pct")
    v = None
    if isinstance(trade, dict):
        for n in names:
            if trade.get(n) is not None:
                v = trade.get(n)
                break
    else:
        for n in names:
            if getattr(trade, n, None) is not None:
                v = getattr(trade, n)
                break
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _trade_seq_drawdown_pct(pcts: Sequence[float]) -> float:
    """按交易序列累计收益计算最大回撤（百分点）。"""
    cum = 0.0
    peak = 0.0
    mdd = 0.0
    for p in pcts:
        cum += float(p)
        peak = max(peak, cum)
        mdd = max(mdd, peak - cum)
    return round(mdd, 4)


def walk_forward_stability(trades: List[Any], cfg: Optional[ValidationConfig] = None, *,
                               n_folds: int = 4, min_per_fold: int = 5,
                               required_positive_ratio: Optional[float] = None) -> Dict[str, Any]:
    """把真实成交按建仓时间切 n_folds 个连续窗口，逐窗算悲观期望，判「多数窗口为正」。

    借鉴更新后的 xiaozhu-quant-core：折级增加 最大回撤 / 基准超额 / 正期望折比例 / 最差折回撤；
    正期望折比例门槛取 cfg.min_oos_positive_fold_ratio（可被 required_positive_ratio 覆盖），
    折均基准超额门槛仅在 cfg.require_oos_benchmark_excess=True 时强制（默认不强制，兼容旧数据）。
    """
    cfg = cfg or ValidationConfig()
    ratio_thr = (float(required_positive_ratio) if required_positive_ratio is not None
                 else float(getattr(cfg, "min_oos_positive_fold_ratio", 0.6)))
    rows = [(tr, _pct_of(tr)) for tr in (trades or [])]
    rows = [(tr, p) for tr, p in rows if p is not None and _date_of(tr)]
    if not rows:
        return {"passed": False, "oos_trades": 0, "folds": [], "detail": "无可按日期切分的成交"}

    dates = [_date_of(tr) for tr, _ in rows]
    folds_meta = split_walkforward_dates(dates, n_folds=n_folds)
    if not folds_meta:
        return {"passed": False, "oos_trades": len(rows), "folds": [],
                "detail": f"交易日不足，无法切 {n_folds} 折"}

    folds: List[Dict[str, Any]] = []
    positive = 0
    used = 0
    oos_trades = 0
    worst_dd = 0.0
    excess_vals: List[float] = []
    for fm in folds_meta:
        lo, hi = fm["test_start"], fm["test_end"]
        hit = [(tr, p) for tr, p in rows if lo <= _date_of(tr) <= hi]
        if not hit:
            folds.append({"fold": fm["fold"], "trades": 0, "expectancy": None, "positive": False})
            continue
        used += 1
        oos_trades += len(hit)
        vals = [p for _, p in hit]
        ex = sum(vals) / len(vals)
        pess = ex - float(cfg.pessimistic_extra_cost_pct)
        pos = bool(pess > 0.0 and len(vals) >= int(min_per_fold))
        if pos:
            positive += 1
        dd = _trade_seq_drawdown_pct(vals)
        worst_dd = max(worst_dd, dd)
        exs = [e for e in (_excess_of(tr) for tr, _ in hit) if e is not None]
        fold_excess = (sum(exs) / len(exs)) if exs else None
        if fold_excess is not None:
            excess_vals.append(fold_excess)
        folds.append({
            "fold": fm["fold"], "window": f"{lo}-{hi}", "trades": len(vals),
            "expectancy": round(ex, 4), "positive": pos,
            "drawdown_pct": round(dd, 4),
            "benchmark_excess_pct": (round(fold_excess, 4) if fold_excess is not None else None),
        })

    ratio = (positive / used) if used else 0.0
    min_positive = max(1, int(math.ceil(used * ratio_thr))) if used else 0
    avg_excess = (sum(excess_vals) / len(excess_vals)) if excess_vals else 0.0
    require_excess = bool(getattr(cfg, "require_oos_benchmark_excess", False))
    max_dd = float(getattr(cfg, "max_drawdown_pct", 25.0))
    passed = bool(
        used >= 2
        and positive >= min_positive
        and oos_trades >= int(cfg.min_oos_trades)
        and worst_dd <= max_dd
        and (avg_excess > 0.0 or not require_excess)
    )
    detail = (f"{used} 个时间窗中 {positive} 个悲观期望为正（门槛≥{ratio_thr:.0%}，需≥{min_positive}）；"
              f"样本外成交 {oos_trades} 笔；最差折回撤 {worst_dd:.2f}pp；折均超额 {avg_excess:.2f}pp")
    return {"passed": passed, "oos_trades": oos_trades, "folds": folds,
            "positive_ratio": round(ratio, 4), "worst_drawdown_pct": round(worst_dd, 4),
            "benchmark_excess_avg_pct": round(avg_excess, 4), "detail": detail}


def evaluate_oos(oos_trade_lists: List[List[Any]], cfg: Optional[ValidationConfig] = None) -> Dict[str, Any]:
    """对显式样本外成交列表（如按折重放得到）给出 pass 报告。"""
    cfg = cfg or ValidationConfig()
    combined = [p for lst in (oos_trade_lists or []) for tr in lst for p in [_pct_of(tr)] if p is not None]
    n = len(combined)
    if n == 0:
        return {"passed": False, "oos_trades": 0, "detail": "无样本外成交"}
    ex = sum(combined) / n
    pess = ex - float(cfg.pessimistic_extra_cost_pct)
    passed = bool(n >= int(cfg.min_oos_trades) and pess > 0.0)
    return {"passed": passed, "oos_trades": n,
            "detail": f"样本外 {n} 笔，悲观期望 {pess:.4f}%"}


def check_param_robustness(base_eval_fn: Callable[[Dict[str, Any]], Any],
                           params: Dict[str, Any], delta_pct: float = 0.20) -> Dict[str, Any]:
    """对数值参数做 ±delta_pct 扰动，取最差悲观期望，判是否稳健。

    base_eval_fn(params) -> trades / metrics dict（任一形态，内部统一转成 pnl_pct 列表）。
    参数扰动方向：每个数值参数分别取 (-delta, +delta) 各一次，按悲观（取最小期望）汇总。
    """
    delta = abs(float(delta_pct))

    def _expectancy_of(result: Any) -> Optional[float]:
        if result is None:
            return None
        if isinstance(result, dict) and "trades" in result:
            result = result["trades"]
        if isinstance(result, list):
            ps = [_pct_of(t) for t in result]
            ps = [p for p in ps if p is not None]
            return (sum(ps) / len(ps)) if ps else None
        if isinstance(result, dict) and "expectancy" in result:
            try:
                return float(result["expectancy"])
            except (TypeError, ValueError):
                return None
        return None

    base = _expectancy_of(base_eval_fn(params))
    if base is None:
        return {"robust": False, "worst_expectancy": None, "detail": "基线评估无有效期望"}

    numeric_keys = [k for k, v in params.items() if isinstance(v, (int, float)) and not isinstance(v, bool)]
    if not numeric_keys:
        return {"robust": False, "worst_expectancy": None, "detail": "无可扰动的数值参数"}

    worst = base
    trials = 0
    for k in numeric_keys:
        base_val = float(params[k])
        span = abs(base_val) * delta if base_val != 0 else delta
        for signed in (-span, span):
            perturbed = dict(params)
            perturbed[k] = base_val + signed
            ex = _expectancy_of(base_eval_fn(perturbed))
            trials += 1
            if ex is not None:
                worst = min(worst, ex)
    robust = bool(worst > 0.0)
    return {"robust": robust, "worst_expectancy": round(worst, 4), "base_expectancy": round(base, 4),
            "trials": trials,
            "detail": f"扰动了 {len(numeric_keys)} 个参数共 {trials} 次，最差悲观期望 {worst:.4f}%"}
