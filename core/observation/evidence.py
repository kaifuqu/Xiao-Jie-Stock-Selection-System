# -*- coding: utf-8 -*-
"""信号证据生命周期：区分候选、确认、失效、数据不足与过期，并保存快照版本。"""
from __future__ import annotations

import json
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[2]
STATE_DIR = ROOT / "data" / "runtime" / "state"
EVIDENCE_LOG = STATE_DIR / "signal_evidence_lifecycle.jsonl"
_LOCK = threading.Lock()

STATES = ("unconfirmed", "pending", "candidate", "confirmed", "invalidated",
          "data_insufficient", "expired")
_TRANSITIONS = {
    "unconfirmed": {"pending", "candidate", "data_insufficient", "expired", "invalidated"},
    "pending": {"candidate", "data_insufficient", "invalidated", "expired"},
    "candidate": {"confirmed", "data_insufficient", "invalidated", "expired"},
    "confirmed": {"invalidated", "expired"},
    "data_insufficient": {"pending", "candidate", "expired", "invalidated"},
    "invalidated": set(),
    "expired": {"candidate", "pending"},
}


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def can_transition(old: str, new: str) -> bool:
    if old not in STATES or new not in STATES:
        return False
    return old == new or new in _TRANSITIONS.get(old, set())


def build_event(
    signal_uid: str, state: str, *, previous: Optional[str] = None,
    evidence: Optional[Dict[str, Any]] = None, version: int = 1,
    reason: str = "", snapshot: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    if state not in STATES:
        raise ValueError(f"invalid evidence state: {state}")
    if previous and not can_transition(previous, state):
        raise ValueError(f"invalid evidence transition: {previous} -> {state}")
    return {
        "signal_uid": str(signal_uid),
        "state": state,
        "previous_state": previous or "",
        "version": int(version),
        "changed_at": _now(),
        "reason": str(reason or ""),
        "evidence": dict(evidence or {}),
        "snapshot": dict(snapshot or {}),
    }


def record_evidence(
    signal_uid: str, state: str, *, previous: Optional[str] = None,
    evidence: Optional[Dict[str, Any]] = None, version: int = 1,
    reason: str = "", snapshot: Optional[Dict[str, Any]] = None,
    path: Optional[Path] = None,
) -> Dict[str, Any]:
    event = build_event(signal_uid, state, previous=previous, evidence=evidence,
                        version=version, reason=reason, snapshot=snapshot)
    target = Path(path) if path else EVIDENCE_LOG
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with _LOCK:
            with target.open("a", encoding="utf-8") as f:
                f.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")
    except Exception:
        pass
    return event


def load_latest(signal_uid: str, *, path: Optional[Path] = None) -> Dict[str, Any]:
    target = Path(path) if path else EVIDENCE_LOG
    if not target.exists():
        return {}
    latest: Dict[str, Any] = {}
    try:
        with target.open("r", encoding="utf-8") as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if str(rec.get("signal_uid")) == str(signal_uid):
                    latest = rec
    except Exception:
        return {}
    return latest


def transition(
    signal_uid: str, new_state: str, *, evidence: Optional[Dict[str, Any]] = None,
    reason: str = "", snapshot: Optional[Dict[str, Any]] = None,
    path: Optional[Path] = None,
) -> Dict[str, Any]:
    old = load_latest(signal_uid, path=path)
    previous = old.get("state") if old else None
    version = int(old.get("version") or 0) + 1 if old else 1
    return record_evidence(signal_uid, new_state, previous=previous, evidence=evidence,
                           version=version, reason=reason, snapshot=snapshot, path=path)
