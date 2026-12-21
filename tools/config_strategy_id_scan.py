# -*- coding: utf-8 -*-
"""只读配置战法编号体检：config.yaml 中残留的旧编号或非法编号。"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Set

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

PATTERN = re.compile(r"\bP(?:2|3|4|5|6|6L)-\d{2}[A-Z]?\b", re.IGNORECASE)
WHITELIST = {"P5-00"}


def _current_ids() -> Set[str]:
    ids: Set[str] = set()
    try:
        from core.strategy_catalog import load_registry
        ids |= {str(r["strategy_id"]).upper() for r in load_registry(force=True)}
    except Exception:
        pass
    ids |= {"P6-01", "P6-02", "P6-03"}
    ids |= {f"P6L-{i:02d}" for i in range(1, 5)}
    return ids


def scan_config(path: Path | None = None) -> Dict[str, Any]:
    p = Path(path) if path else ROOT / "config.yaml"
    current = _current_ids()
    findings: List[Dict[str, Any]] = []
    if p.exists():
        text = p.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), 1):
            stripped = line.split("#", 1)[0]
            for m in PATTERN.finditer(stripped):
                value = m.group(0).upper()
                if value in WHITELIST or value in current:
                    continue
                findings.append({"file": p.name, "line": lineno, "value": value,
                                 "text": line.strip()[:240]})
    return {"ok": len(findings) == 0, "current_count": len(current),
            "whitelist": sorted(WHITELIST), "findings": findings,
            "finding_count": len(findings)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="配置战法编号只读体检")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--path", default="")
    a = ap.parse_args(argv)
    out = scan_config(Path(a.path) if a.path else None)
    if a.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    elif out["ok"]:
        print(f"[config_strategy_id_scan] OK | current={out['current_count']} findings=0")
    else:
        print(f"[config_strategy_id_scan] ERR | findings={out['finding_count']}")
        for x in out["findings"][:30]:
            print(f"  {x['file']}:{x['line']} {x['value']} | {x['text']}")
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
