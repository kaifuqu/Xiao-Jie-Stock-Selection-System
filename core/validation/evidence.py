"""可审计证据信封（Evidence）：把「这条信号/成交当时由哪套规则、哪份配置、哪个代码版本产生」钉进产物。

借鉴 xiaozhu-quant-core 的 domain.py Evidence 设计，按小杰轻量落地：
- 不强制改造现有 dict 行结构，提供 ``attach_evidence(row, evidence)`` 把证据信封挂到行上（键 ``__evidence__``）；
- ``config_hash`` / ``rule_version`` / ``code_version`` / ``features`` 四要素足以复现「当时的判定口径」。
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Any, Dict, Optional

EVIDENCE_KEY = "__evidence__"
_EVIDENCE_ENV_KEYS = ("XJ_EVIDENCE", "XJ_CODE_VERSION")

_code_version_cache: Optional[str] = None


def code_version() -> str:
    """当前代码版本标识：优先环境变量，其次 git short hash，最后 unknown（全程不抛异常）。"""
    global _code_version_cache
    for k in _EVIDENCE_ENV_KEYS:
        v = str(os.environ.get(k, "")).strip()
        if v and v.lower() not in ("1", "true", "yes", "on"):
            return v
    if _code_version_cache is not None:
        return _code_version_cache
    val = "unknown"
    try:
        import subprocess

        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=root, capture_output=True, text=True, timeout=3,
        )
        if out.returncode == 0 and out.stdout.strip():
            val = out.stdout.strip()
    except Exception:
        val = "unknown"
    _code_version_cache = val
    return val


def stable_config_hash(d: Any) -> str:
    """配置字典 → 稳定短哈希（不含路径类易变键，排序无关）。"""
    payload = json.dumps(d, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


@dataclass
class Evidence:
    rule_version: str = ""
    config_hash: str = ""
    code_version: str = ""
    created_at: str = ""
    features: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def build_evidence(rule_version: str = "", *, config_hash: Optional[str] = None,
                   config: Optional[Dict[str, Any]] = None,
                   features: Optional[Dict[str, Any]] = None) -> Evidence:
    """构造证据信封；未给 config_hash 但给了 config 时自动算稳定哈希。"""
    if not config_hash and config is not None:
        config_hash = stable_config_hash(config)
    return Evidence(
        rule_version=str(rule_version or ""),
        config_hash=str(config_hash or ""),
        code_version=code_version(),
        created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        features=dict(features or {}),
    )


def attach_evidence(row: Dict[str, Any], evidence: Evidence) -> Dict[str, Any]:
    """把证据信封挂到行 dict 上并返回该行（原地挂载 + 返回值便于链式）。"""
    if isinstance(row, dict):
        row[EVIDENCE_KEY] = evidence.to_dict()
    return row


def evidence_of(row: Any) -> Optional[Dict[str, Any]]:
    """从行 dict 读取已挂载的证据信封；不存在返回 None。"""
    if isinstance(row, dict):
        ev = row.get(EVIDENCE_KEY)
        return ev if isinstance(ev, dict) else None
    return None
