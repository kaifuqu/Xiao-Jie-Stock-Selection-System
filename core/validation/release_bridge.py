"""验证层 → 运行状态的桥（additive）：把门禁结论写成 data/runtime/state/release_gate_latest.json。

不改变任何现有 verify_system / go_live_gate 行为；只提供一个「可被读取的最新门禁状态」文件与
fail-closed 的读取函数，供 verify_system / UI / 未来的放行判定按需接入。
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict, Optional

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DEFAULT_STATE = os.path.join(_ROOT, "data", "runtime", "state", "release_gate_latest.json")


def _as_dict(report: Any) -> Dict[str, Any]:
    if isinstance(report, dict):
        return report
    if hasattr(report, "to_dict"):
        try:
            return report.to_dict()
        except Exception:
            pass
    return {}


def save_report(report: Any, path: Optional[str] = None) -> str:
    """把门禁报告落成状态文件（原子写：tmp + os.replace）。返回写入路径。"""
    d = _as_dict(report)
    checks = d.get("checks") or []
    passed_all = bool(checks) and all(
        (c.get("passed") if isinstance(c, dict) else getattr(c, "passed", False)) for c in checks
    )
    verdict = str(d.get("verdict") or ("PASS" if passed_all else "REJECT"))
    failing = d.get("failing") or [
        (c.get("name") if isinstance(c, dict) else getattr(c, "name", ""))
        for c in checks
        if not (c.get("passed") if isinstance(c, dict) else getattr(c, "passed", False))
    ]
    state = {
        "verdict": verdict,
        "passed_all": bool(passed_all),
        "live_approved": bool(d.get("live_approved", False)),
        "failing": list(failing or []),
        "generated_at": str(d.get("generated_at") or ""),
        "report": d,
    }
    target = path or DEFAULT_STATE
    os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
    tmp = target + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, target)
    return target


def load_latest(path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    target = path or DEFAULT_STATE
    try:
        with open(target, encoding="utf-8") as f:
            obj = json.load(f)
            return obj if isinstance(obj, dict) else None
    except (OSError, ValueError):
        return None


def is_live_allowed_from_state(path: Optional[str] = None) -> bool:
    """fail-closed：状态缺失/损坏、不是 PASS、或未经人工批准，一律 False。"""
    st = load_latest(path)
    if not st:
        return False
    return bool(st.get("verdict") == "PASS" and st.get("passed_all") is True
                and st.get("live_approved") is True and not (st.get("failing") or []))
