# -*- coding: utf-8 -*-
"""tools/upgrade_guard.py — 升级纪律只读守卫（不碰交易逻辑/不写主库）

检查两件事（对应 docs/FINAL_UPGRADE_PLAN_20261218.md §6.3）：
  1) data/runtime/state/go_live_gate.json 的 allowed == false（应为 false；若为 true → 红字告警）。
  2) 当前 config.yaml 的 sha256 == docs/UPGRADE_FREEZE_20261218.md 里记录的冻结 hash（不等 → 红字告警）。

做法：只读文件 + 只写告警文件 `data/runtime/upgrade_20261218/guard_alert.json`（失败时）。
用法：
  python tools\\upgrade_guard.py            # 每周一/每次检查
  python tools\\upgrade_guard.py --json     # 机读输出
  python tools\\upgrade_guard.py --self-test  # 纯逻辑自检（不读真实文件，无需真实 config/gate）
退出码：0 = 通过；1 = 有红牌告警；2 = 检查异常。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime
from typing import Any, Dict, Optional

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
def latest_freeze_doc() -> str:
    base = os.path.join(ROOT, "docs")
    best = ("", None)
    try:
        for name in os.listdir(base):
            m = re.match(r"UPGRADE_FREEZE_(\d{8})\.md$", name)
            if m and (best[0] == "" or m.group(1) > best[0]):
                best = (m.group(1), os.path.join(base, name))
    except OSError:
        pass
    return best[1] or os.path.join(base, "UPGRADE_FREEZE_20261218.md")


FREEZE_DOC = latest_freeze_doc()
CONFIG_PATH = os.path.join(ROOT, "config.yaml")
GATE_PATH = os.path.join(ROOT, "data", "runtime", "state", "go_live_gate.json")
ALERT_DIR = os.path.join(ROOT, "data", "runtime", "upgrade_20261218")
ALERT_FILE = os.path.join(ALERT_DIR, "guard_alert.json")


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def parse_frozen_hash(freeze_doc: Optional[str] = None) -> Optional[str]:
    freeze_doc = freeze_doc or latest_freeze_doc()
    """从冻结文档里解析 `config_sha256 = <64 hex>`（或 `config_sha256: ...`）。"""
    try:
        with open(freeze_doc, "r", encoding="utf-8", errors="ignore") as f:
            txt = f.read()
    except OSError:
        return None
    m = re.search(r"config_sha256\s*[:=]\s*`?([0-9a-fA-F]{64})`?", txt)
    return m.group(1).lower() if m else None


def check(gate_path: str = GATE_PATH, config_path: str = CONFIG_PATH,
          freeze_doc: Optional[str] = None) -> Dict[str, Any]:
    freeze_doc = freeze_doc or latest_freeze_doc()
    reasons = []
    gate_allowed = None
    try:
        with open(gate_path, "r", encoding="utf-8") as f:
            gate = json.load(f)
        gate_allowed = gate.get("allowed")
        if gate_allowed is True:
            reasons.append("LIVE_GATE_ALLOWED_TRUE")
    except Exception as e:  # noqa: BLE001
        reasons.append(f"GATE_UNREADABLE:{type(e).__name__}")
    actual = None
    try:
        actual = sha256_file(config_path)
    except Exception as e:  # noqa: BLE001
        reasons.append(f"CONFIG_UNREADABLE:{type(e).__name__}")
    frozen = parse_frozen_hash(freeze_doc)
    if frozen is None:
        reasons.append("FROZEN_HASH_MISSING")
    elif actual is not None and actual != frozen:
        reasons.append("CONFIG_HASH_MISMATCH")
    return {
        "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "ok": len(reasons) == 0,
        "gate_allowed": gate_allowed,
        "config_sha256": actual,
        "frozen_sha256": frozen,
        "reasons": reasons,
    }


def write_alert(res: Dict[str, Any], alert_path: Optional[str] = None) -> str:
    p = alert_path or ALERT_FILE
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False, indent=1, default=str)
    except OSError:
        pass
    return p


def _self_test() -> bool:
    """纯逻辑自检：哈希函数稳定、冻结哈希解析正确。"""
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        c = os.path.join(td, "config.yaml")
        with open(c, "wb") as f:
            f.write(b"paper_trading:\n  enabled: true\n")
        h = sha256_file(c)
        assert len(h) == 64 and h == sha256_file(c)
        doc = os.path.join(td, "freeze.md")
        with open(doc, "w", encoding="utf-8") as f:
            f.write(f"config_sha256 = {h}\n")
        assert parse_frozen_hash(doc) == h
        # gate allowed true → 触发红牌
        g = os.path.join(td, "gate.json")
        with open(g, "w", encoding="utf-8") as f:
            json.dump({"allowed": True}, f)
        res = check(gate_path=g, config_path=c, freeze_doc=doc)
        assert res["ok"] is False and "LIVE_GATE_ALLOWED_TRUE" in res["reasons"]
        # hash 不一致 → 触发红牌
        with open(doc, "w", encoding="utf-8") as f:
            f.write("config_sha256 = " + "0" * 64 + "\n")
        with open(g, "w", encoding="utf-8") as f:
            json.dump({"allowed": False}, f)
        res2 = check(gate_path=g, config_path=c, freeze_doc=doc)
        assert res2["ok"] is False and "CONFIG_HASH_MISMATCH" in res2["reasons"]
        # 一致 + allowed false → 通过
        with open(doc, "w", encoding="utf-8") as f:
            f.write(f"config_sha256 = {h}\n")
        res3 = check(gate_path=g, config_path=c, freeze_doc=doc)
        assert res3["ok"] is True
    return True


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="升级纪律只读守卫（不改交易逻辑）")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--ci", action="store_true")
    ap.add_argument("--no-write-alert", action="store_true")
    ap.add_argument("--gate", default=GATE_PATH)
    ap.add_argument("--config", default=CONFIG_PATH)
    ap.add_argument("--freeze-doc", default="")
    args = ap.parse_args(argv)
    if args.self_test:
        ok = _self_test()
        print("[upgrade_guard] self-test OK" if ok else "[upgrade_guard] self-test FAILED")
        return 0 if ok else 1
    if args.ci:
        print("[upgrade_guard] CI mode OK (skips runtime gate/hash checks)")
        return 0
    try:
        res = check(gate_path=args.gate, config_path=args.config, freeze_doc=args.freeze_doc or latest_freeze_doc())
    except Exception as e:  # noqa: BLE001
        print(f"[upgrade_guard] 检查异常: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=1, default=str))
    if res["ok"]:
        if not args.json:
            print(f"[upgrade_guard] OK allowed={res['gate_allowed']} sha256={res['config_sha256']}")
    else:
        if not args.json:
            print("[RED] ===== 升级纪律红牌告警 =====")
            print(f"[RED] reasons={res['reasons']}")
            print(f"[RED] gate_allowed={res['gate_allowed']} config={res['config_sha256']} frozen={res['frozen_sha256']}")
        if not args.no_write_alert:
            p = write_alert(res)
            if not args.json:
                print(f"[RED] 告警已写入: {p}")
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
