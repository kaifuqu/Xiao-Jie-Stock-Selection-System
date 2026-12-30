# -*- coding: utf-8 -*-
"""数据护照：为数据、信号、复盘、模拟盘提供可追溯元数据与门禁判定。"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

ROOT = Path(__file__).resolve().parents[2]
STATE_DIR = ROOT / "data" / "runtime" / "state"
PASSPORT_LOG = STATE_DIR / "data_passports.jsonl"
CURRENT_PASSPORT = STATE_DIR / "data_passport_current.json"
_LOCK = threading.Lock()
DEFAULT_MIN_COVERAGE = 0.95
PASSPORT_SHADOW_LAST_DAY = "20261223"
FAILURES_PATH = STATE_DIR / "observation_failures.json"
REQUIRED_FIELDS = (
    "source", "source_time", "fetched_at", "trade_date", "adjustment",
    "coverage_ratio", "fallback_used", "missing_fields", "missing_reason",
    "quality_status",
)
_BAD_QUALITY = {"NO_QUOTE", "QUALITY_UNRESOLVED", "ADJ_FACTOR_MISSING", "PRICE_JUMP", "SUSPENDED"}


def _now() -> str:
    try:
        from core.paper_trading.store import now_bj
        return now_bj().strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def make_passport(
    *,
    source: str,
    trade_date: str,
    source_time: Optional[str] = None,
    fetched_at: Optional[str] = None,
    adjustment: str = "none",
    coverage_ratio: Optional[float] = None,
    covered_count: Optional[int] = None,
    universe_count: Optional[int] = None,
    fallback_used: bool = False,
    fallback_chain: Optional[Iterable[str]] = None,
    missing_fields: Optional[Iterable[str]] = None,
    missing_reason: str = "",
    quality_flags: Optional[Iterable[str]] = None,
    stale: bool = False,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """构造标准数据护照；字段可为空但必须显式，用于下游判断。"""
    fetched_at = str(fetched_at or _now())
    flags = sorted({str(x) for x in (quality_flags or []) if str(x)})
    if coverage_ratio is None and covered_count is not None and universe_count:
        coverage_ratio = float(covered_count) / max(1, int(universe_count))
    if coverage_ratio is None and covered_count is None:
        cov = 0.0
        coverage_unknown = True
    else:
        cov = 1.0 if coverage_ratio is None else max(0.0, min(1.0, float(coverage_ratio)))
        coverage_unknown = False
    missing = sorted({str(x) for x in (missing_fields or []) if str(x)})
    reasons: List[str] = []
    status = "ok"
    if stale:
        status, _ = "stale", reasons.append("STALE_DATA")
    if any(x in _BAD_QUALITY for x in flags):
        status = "invalid" if status == "ok" else status
        reasons.append("BAD_QUALITY:" + ",".join(sorted(set(flags) & _BAD_QUALITY)))
    if missing:
        status = "incomplete" if status == "ok" else status
        reasons.append("MISSING_FIELDS:" + ",".join(missing))
    if fallback_used:
        status = "degraded" if status == "ok" else status
        reasons.append("FALLBACK_SOURCE_USED")
    if coverage_unknown or cov < 1.0:
        status = "incomplete" if status == "ok" else status
        reasons.append("COVERAGE:unknown" if coverage_unknown else f"COVERAGE:{cov:.4f}")
    p = {
        "source": str(source or ""),
        "source_time": str(source_time or "unknown"),
        "fetched_at": fetched_at,
        "trade_date": str(trade_date or ""),
        "adjustment": str(adjustment or "none"),
        "coverage_ratio": None if coverage_unknown else round(cov, 6),
        "covered_count": int(covered_count) if covered_count is not None else None,
        "universe_count": int(universe_count) if universe_count is not None else None,
        "fallback_used": bool(fallback_used),
        "fallback_chain": list(fallback_chain or []),
        "missing_fields": missing,
        "missing_reason": str(missing_reason or ""),
        "quality_flags": flags,
        "quality_status": status,
        "reasons": sorted(set(reasons)),
        "source_metadata_complete": bool(source and trade_date and source_time and fetched_at),
    }
    if extra:
        p["extra"] = dict(extra)
    return p


def evaluate_passport(
    passport: Optional[Dict[str, Any]], *, min_coverage: float = DEFAULT_MIN_COVERAGE,
    allow_fallback: bool = False, expected_trade_date: Optional[str] = None,
) -> Dict[str, Any]:
    """返回 buy / watch_only / data_insufficient 三态许可。

    expected_trade_date 默认 None（不传不校日期，兼容旧调用）；传则规范化比较，
    不一致记 DATE_MISMATCH 并给 data_insufficient。
    """
    if not isinstance(passport, dict) or not passport:
        return {"allowed": False, "permission": "data_insufficient", "reasons": ["NO_PASSPORT"]}
    reasons: List[str] = []
    status = str(passport.get("quality_status") or "unknown")
    _cov_raw = passport.get("coverage_ratio")
    cov = float(_cov_raw) if _cov_raw is not None else -1.0
    if expected_trade_date:
        _exp = str(expected_trade_date).replace("-", "")[:8]
        _got = str(passport.get("trade_date") or "").replace("-", "")[:8]
        if _exp and _got != _exp:
            reasons.append(f"PASSPORT_DATE_MISMATCH:{_got or 'missing'}!={_exp}")
            status = "incomplete" if status == "ok" else status
    if status == "stale" or bool(passport.get("stale")):
        reasons.append("STALE_DATA:仅观察")
    if status == "invalid":
        reasons.append("DATA_INVALID")
    if status == "incomplete" or (_cov_raw is None) or cov < float(min_coverage):
        reasons.append(
            "DATA_INSUFFICIENT:coverage=unknown"
            if _cov_raw is None
            else f"DATA_INSUFFICIENT:coverage={cov:.4f}<{min_coverage:.4f}"
        )
    if passport.get("missing_fields") or passport.get("missing_reason"):
        reasons.append("MISSING_DATA_DECLARED")
    if bool(passport.get("fallback_used")) and not allow_fallback:
        reasons.append("FALLBACK_SOURCE")
    if status == "ok" and not reasons and _cov_raw is not None:
        return {"allowed": True, "permission": "buy", "reasons": []}
    permission = "watch_only" if any(r.startswith("STALE_DATA") for r in reasons) else "data_insufficient"
    return {"allowed": False, "permission": permission, "reasons": reasons or [f"STATUS:{status}"]}


def shadow_mode(trade_date: Optional[str]) -> bool:
    """观察期前 3 个交易日（<=20261223）默认 shadow：只记会拦，不真拦；设 XJ_DATA_PASSPORT_ENFORCE=1 提前生效。"""
    if str(os.environ.get("XJ_DATA_PASSPORT_ENFORCE", "0")).strip().lower() in ("1", "true", "yes", "on"):
        return False
    d = str(trade_date or "").replace("-", "")[:8]
    return (not d) or d <= PASSPORT_SHADOW_LAST_DAY


def record_observation_failure(stage: str, error: Any) -> None:
    """失败计数 + warning（绝不静默 pass）。"""
    try:
        import logging
        logging.getLogger(__name__).warning("[observation] %s 失败: %s", stage, error)
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        data: Dict[str, Any] = {}
        if FAILURES_PATH.exists():
            try:
                data = json.loads(FAILURES_PATH.read_text(encoding="utf-8"))
            except Exception:
                data = {}
        rec = data.get(stage) if isinstance(data.get(stage), dict) else {}
        rec["count"] = int(rec.get("count") or 0) + 1
        rec["last_error"] = f"{type(error).__name__}: {str(error)[:300]}"
        rec["last_at"] = _now()
        data[stage] = rec
        FAILURES_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def strict_mode() -> bool:
    """默认关闭以兼容旧数据；设置 XJ_DATA_PASSPORT_STRICT=1 启用缺失护照拦截。"""
    return str(os.environ.get("XJ_DATA_PASSPORT_STRICT", "0")).strip().lower() in ("1", "true", "yes", "on")


def attach_to_signal(signal: Dict[str, Any], passport: Dict[str, Any]) -> Dict[str, Any]:
    """把护照附加到信号行（不改变原有字段）。"""
    try:
        signal["data_passport"] = passport
    except Exception:
        pass
    return signal


def record_passport(kind: str, passport: Dict[str, Any], key: str = "") -> Dict[str, Any]:
    """追加写入 JSONL 证据日志；异常不影响主流程。"""
    rec = {"recorded_at": _now(), "kind": str(kind), "key": str(key), "passport": passport}
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with _LOCK:
            with PASSPORT_LOG.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
    except Exception:
        pass
    return rec


def save_current_passport(passport: Dict[str, Any]) -> None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = CURRENT_PASSPORT.with_suffix(".tmp")
        tmp.write_text(json.dumps(passport, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        tmp.replace(CURRENT_PASSPORT)
    except Exception:
        pass


def load_current_passport() -> Dict[str, Any]:
    try:
        if CURRENT_PASSPORT.exists():
            return json.loads(CURRENT_PASSPORT.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {}


def passport_from_signal(sig: Dict[str, Any], *, trade_date: str = "", pool: str = "") -> Dict[str, Any]:
    """优先复用信号自带护照；否则从质量标记与覆盖字段构建最小护照。"""
    raw = sig.get("data_passport")
    if isinstance(raw, dict) and raw:
        return raw
    flags = sig.get("data_quality_flags") or []
    if isinstance(flags, str):
        try:
            flags = json.loads(flags)
        except Exception:
            flags = [flags]
    cov = sig.get("data_coverage_ratio", sig.get("coverage_ratio"))
    return make_passport(
        source=str(sig.get("source") or f"signal:{pool or sig.get('pool') or 'unknown'}"),
        trade_date=str(sig.get("trade_date") or trade_date or ""),
        source_time=str(sig.get("source_time") or ""),
        fetched_at=str(sig.get("fetched_at") or ""),
        adjustment=str(sig.get("adjustment") or "none"),
        coverage_ratio=float(cov) if cov is not None else None,
        fallback_used=bool(sig.get("fallback_used")),
        missing_fields=sig.get("missing_fields") or [],
        missing_reason=str(sig.get("missing_reason") or ""),
        quality_flags=flags,
        stale=bool(sig.get("stale") or sig.get("data_stale")),
    )


def __main_self_test() -> None:
    p = make_passport(source="tushare", trade_date="20261221", source_time="15:00", coverage_ratio=1.0)
    assert evaluate_passport(p)["allowed"] is True
    assert evaluate_passport(make_passport(source="x", trade_date="20261221", coverage_ratio=0.5))["permission"] == "data_insufficient"
    assert evaluate_passport(make_passport(source="x", trade_date="20261221", stale=True))["permission"] == "watch_only"
    print("[observation.passport] self-test OK")


if __name__ == "__main__":
    __main_self_test()
