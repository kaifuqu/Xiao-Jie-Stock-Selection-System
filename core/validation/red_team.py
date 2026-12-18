"""红队审计（P2）：对一份策略/信号/成交做对抗式体检，专门抓「结论骗人」的常见漏洞。

检查项：
- 前视（lookahead）：entry_date 早于 signal_date（时间倒置），或同日建档（警惕用收盘价成交）；
- 重复计数（duplicate_trades）：同一 (code, entry_date, pnl) 出现多次，虚增样本；
- 样本过小 / 单日集中 / 时间跨度过短；
- 多重检验未登记（n_trials 缺失）、参数过多（>5 个数值参数，过拟合棘轮）；
- 分母口径不一致（meta.metrics 与从 trades 重算不一致）；
- 未提供基准对比；未声明幸存者/退市样本处理；多窗口反复挑选却无多重检验登记。

纯函数、只读；返回 {passed, clean, errors, warnings, issues, summary}。
passed = 无 error 级问题（warning 仍会列出）。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional


def _norm8(v: Any) -> str:
    s = str(v or "").replace("-", "").split(" ")[0].strip()
    return s[:8] if len(s) >= 8 and s[:8].isdigit() else ""


def _gt(obj: Any, names, default=None):
    if isinstance(obj, dict):
        for n in names:
            if obj.get(n) is not None:
                return obj.get(n)
        return default
    for n in names:
        v = getattr(obj, n, None)
        if v is not None:
            return v
    return default


def _pnl(obj: Any) -> Optional[float]:
    v = _gt(obj, ("pnl_pct", "net_pnl_pct", "net_return_pct", "return_pct"))
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _code(obj: Any) -> str:
    v = _gt(obj, ("code", "ts_code", "代码"), "")
    s = str(v or "").strip().split(".")[0]
    return s[-6:] if len(s) > 6 else s


def audit_trades(trades: List[Any], meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    rows = list(trades or [])
    meta = meta or {}
    issues: List[Dict[str, str]] = []

    def add(code: str, severity: str, detail: str) -> None:
        issues.append({"code": code, "severity": severity, "detail": detail})

    dated: List[tuple] = []
    for i, tr in enumerate(rows):
        e8 = _norm8(_gt(tr, ("entry_date", "trade_date", "entry", "signal_date")))
        p = _pnl(tr)
        if not e8 or p is None:
            add("missing_fields", "error", f"第 {i} 笔缺 entry_date 或 pnl_pct")
        if e8 and p is not None:
            dated.append((e8, p, tr, i))

        s8 = _norm8(_gt(tr, ("signal_date", "signal_date8")))
        if s8 and e8:
            if e8 < s8:
                add("lookahead", "error", f"第 {i} 笔 entry_date={e8} 早于 signal_date={s8}（前视/时间倒置）")
            elif e8 == s8:
                add("same_day_entry", "warning", f"第 {i} 笔 entry 与 signal 同日（{e8}），警惕收盘价成交前视")

    n = len(dated)
    if n < 30:
        add("tiny_sample", "warning", f"样本仅 {n} 笔（<30），结论可信度低")

    if dated:
        from collections import Counter

        day_counts = Counter(e8 for e8, *_ in dated)
        top_day, top_n = day_counts.most_common(1)[0]
        if top_n / n > 0.5:
            add("single_day_concentration", "warning", f"{top_n}/{n} 笔集中在 {top_day} 单日")
        dates = sorted(day_counts)
        try:
            span = (datetime.strptime(dates[-1], "%Y%m%d") - datetime.strptime(dates[0], "%Y%m%d")).days
            if span < 365:
                add("short_span", "warning", f"样本跨度仅 {span} 天（<365）")
        except ValueError:
            pass

        dup = Counter((_code(tr), e8, round(p, 6)) for e8, p, tr, _ in dated)
        dups = sum(c - 1 for c in dup.values() if c > 1)
        if dups > 0:
            add("duplicate_trades", "warning", f"疑似重复计数 {dups} 笔（同 code+entry_date+pnl）")

    # ---- meta 级检查 ----
    if meta:
        try:
            n_trials = int(meta.get("n_trials") or 0)
        except (TypeError, ValueError):
            n_trials = 0
        if n_trials < 1:
            add("multiple_testing_unregistered", "warning", "meta 未登记 n_trials（多次尝试/反复挑选未做多重检验折扣）")

        params = meta.get("params") or meta.get("strategy_params") or {}
        if isinstance(params, dict):
            numeric_params = [k for k, v in params.items() if isinstance(v, (int, float)) and not isinstance(v, bool)]
            if len(numeric_params) > 5:
                add("too_many_params", "warning", f"数值参数 {len(numeric_params)} 个（>5 过拟合棘轮）")

        m = meta.get("metrics") or {}
        if isinstance(m, dict):
            if "n_trades" in m and int(m.get("n_trades") or 0) != n:
                add("denominator_inconsistent", "error",
                    f"meta.metrics.n_trades={m.get('n_trades')} vs 实际 {n}")
            ind = len({e8 for e8, *_ in dated})
            if "independent_signal_days" in m and int(m.get("independent_signal_days") or 0) != ind:
                add("denominator_inconsistent", "error",
                    f"meta.metrics.independent_signal_days={m.get('independent_signal_days')} vs 实际 {ind}")

        if not meta.get("benchmark") and meta.get("benchmark_excess") is None and meta.get("excess") is None:
            add("no_benchmark", "warning", "meta 未提供基准对比")

        if meta.get("delisted_included") is False:
            add("survivorship_unchecked", "warning", "meta 声明未包含退市/幸存者样本")

        try:
            if int(meta.get("windows_tried") or 0) > 1 and n_trials < 1:
                add("cherry_picked_window", "warning", f"尝试了 {meta.get('windows_tried')} 个窗口却未登记 n_trials")
        except (TypeError, ValueError):
            pass
    else:
        add("no_meta", "warning", "未提供 meta，未核对 n_trials/参数数/口径/基准")

    errors = [x for x in issues if x["severity"] == "error"]
    warnings = [x for x in issues if x["severity"] == "warning"]
    return {
        "passed": not errors,
        "clean": not issues,
        "errors": len(errors),
        "warnings": len(warnings),
        "issues": issues,
        "summary": f"红队审计：{len(errors)} error / {len(warnings)} warning；"
                   f"{'通过' if not errors else '存在硬伤，不可放行'}",
    }
