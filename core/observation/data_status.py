# -*- coding: utf-8 -*-
"""策略信号的数据状态三态扩展：把无信号与数据不足彻底分开。"""
from __future__ import annotations

from typing import Any, Dict, Iterable, Optional

SIGNAL_CANDIDATE = "signal_candidate"
NO_SIGNAL = "no_signal"
DATA_INSUFFICIENT = "data_insufficient"
DATA_STALE = "data_stale"
DATA_SOURCE_DEGRADED = "data_source_degraded"
COVERAGE_INSUFFICIENT = "coverage_insufficient"
DATA_QUALITY_INVALID = "data_quality_invalid"
ALL_STATES = (
    SIGNAL_CANDIDATE, NO_SIGNAL, DATA_INSUFFICIENT, DATA_STALE,
    DATA_SOURCE_DEGRADED, COVERAGE_INSUFFICIENT, DATA_QUALITY_INVALID,
)
BAD_FLAGS = {"NO_QUOTE", "QUALITY_UNRESOLVED", "ADJ_FACTOR_MISSING", "PRICE_JUMP", "SUSPENDED"}


def classify_data_state(
    *, has_signal: bool, passport: Optional[Dict[str, Any]] = None,
    data_complete: Optional[bool] = None, error: Optional[str] = None,
    min_coverage: float = 0.95,
) -> Dict[str, Any]:
    """返回显式状态；任何异常/缺失都不能被记作 no_signal。"""
    p = passport if isinstance(passport, dict) else {}
    reasons = []
    if error:
        return {"state": DATA_INSUFFICIENT, "has_signal": bool(has_signal),
                "count_as_no_signal": False, "reasons": [f"ERROR:{error}"]}
    status = str(p.get("quality_status") or "").lower()
    cov = p.get("coverage_ratio")
    cov_f = None if cov is None else float(cov)
    flags = {str(x) for x in (p.get("quality_flags") or [])}
    stale = status == "stale" or bool(p.get("stale"))
    degraded = status == "degraded" or bool(p.get("fallback_used"))
    invalid = status == "invalid" or bool(flags & BAD_FLAGS)
    insufficient = status in ("incomplete", "unknown") or bool(p.get("missing_fields"))
    low_cov = cov_f is not None and cov_f < float(min_coverage)
    if not p and data_complete is None:
        return {"state": DATA_INSUFFICIENT, "has_signal": bool(has_signal),
                "count_as_no_signal": False, "reasons": ["NO_PASSPORT"]}
    if invalid:
        reasons.append("QUALITY_INVALID")
    if stale:
        reasons.append("STALE")
    if degraded:
        reasons.append("FALLBACK_SOURCE")
    if low_cov:
        reasons.append(f"COVERAGE<{min_coverage:.2f}")
    if insufficient or data_complete is False:
        reasons.append("DATA_INCOMPLETE")
    if not has_signal:
        if reasons or data_complete is False:
            return {"state": DATA_INSUFFICIENT, "has_signal": False,
                    "count_as_no_signal": False, "reasons": reasons or ["DATA_INCOMPLETE"]}
        return {"state": NO_SIGNAL, "has_signal": False, "count_as_no_signal": True, "reasons": []}
    if invalid:
        state = DATA_QUALITY_INVALID
    elif stale:
        state = DATA_STALE
    elif degraded:
        state = DATA_SOURCE_DEGRADED
    elif low_cov:
        state = COVERAGE_INSUFFICIENT
    elif insufficient:
        state = DATA_INSUFFICIENT
    else:
        state = SIGNAL_CANDIDATE
    return {"state": state, "has_signal": bool(has_signal),
            "count_as_no_signal": state == NO_SIGNAL, "reasons": reasons}


def data_status_summary(states: Iterable[str]) -> Dict[str, int]:
    out = {s: 0 for s in ALL_STATES}
    for s in states or []:
        if s in out:
            out[s] += 1
    return out
