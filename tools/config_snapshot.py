# -*- coding: utf-8 -*-
"""tools/config_snapshot.py — U11 配置治理工具（2026-12-01）

【用途】每次改动配置（闸门/轮询/参数/rule_version）后跑一次，保证 8 周 A/B 能逐字重建当时的运行配置：
    python tools/config_snapshot.py            # 打快照：config hash + git 指针 + last-known-good
    python tools/config_snapshot.py --list     # 查看历史与当前
    python tools/config_snapshot.py --rollback <hash8>   # 从历史快照恢复 config.yaml（重启 daemon 生效）

【产物】
    data/runtime/config_versions/<ts>_<hash8>/config.yaml     快照本体
    data/runtime/state/config_version.json                     current / lkg / history(≤50)

【约束】
    本工具不执行 git commit / git tag —— 打 tag 需用户审核后手动执行（例如 git tag -a v2026-12-01C）。
    回滚只恢复配置文件；代码层回滚走 git checkout / tag，不在本工具职责内。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(ROOT, "config.yaml")
VER_DIR = os.path.join(ROOT, "data", "runtime", "config_versions")
STATE_PATH = os.path.join(ROOT, "data", "runtime", "state", "config_version.json")
BJ_TZ = timezone(timedelta(hours=8))
MAX_HISTORY = 50


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _git_describe() -> str:
    try:
        return subprocess.run(
            ["git", "describe", "--tags", "--always", "--dirty"],
            cwd=ROOT, capture_output=True, text=True, timeout=10,
        ).stdout.strip() or "no-git"
    except Exception:
        return "no-git"


def _read_state() -> dict:
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def _write_state(st: dict) -> None:
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_PATH)


def snapshot() -> dict:
    digest = _sha256(CONFIG_PATH)
    hash8 = digest[:8]
    ts = datetime.now(BJ_TZ).strftime("%Y%m%d_%H%M%S")
    d = os.path.join(VER_DIR, f"{ts}_{hash8}")
    os.makedirs(d, exist_ok=True)
    target = os.path.join(d, "config.yaml")
    shutil.copy2(CONFIG_PATH, target)
    st = _read_state()
    prev = st.get("current") or {}
    entry = {
        "ts": ts,
        "hash8": hash8,
        "sha256": digest,
        "dir": os.path.relpath(d, ROOT),
        "git": _git_describe(),
    }
    if prev and prev.get("hash8") != hash8:
        st["lkg"] = prev  # 上一个不同 hash 的版本 = last-known-good 候选
    st["current"] = entry
    hist = list(st.get("history") or [])
    if not hist or hist[-1].get("hash8") != hash8:
        hist.append(entry)
        st["history"] = hist[-MAX_HISTORY:]
    _write_state(st)
    print(f"[config_snapshot] 已打快照 {entry['dir']}  hash8={hash8}  git={entry['git']}")
    print(f"[config_snapshot] 若要固化进 git：git add config.yaml && git commit ... && git tag -a <tag>")
    return entry


def list_versions() -> None:
    st = _read_state()
    print("current:", json.dumps(st.get("current") or {}, ensure_ascii=False))
    print("lkg    :", json.dumps(st.get("lkg") or {}, ensure_ascii=False))
    for h in (st.get("history") or [])[-10:]:
        print("  -", h.get("ts"), h.get("hash8"), h.get("git"))


def rollback(hash8: str) -> None:
    st = _read_state()
    cands = [e for e in (st.get("history") or []) if str(e.get("hash8")) == str(hash8)]
    if not cands:
        raise SystemExit(f"[config_snapshot] 未找到 hash8={hash8} 的历史快照")
    entry = cands[-1]
    src = os.path.join(ROOT, entry["dir"], "config.yaml")
    if not os.path.exists(src):
        raise SystemExit(f"[config_snapshot] 快照文件缺失: {src}")
    shutil.copy2(src, CONFIG_PATH)
    print(f"[config_snapshot] 已恢复 config.yaml ← {entry['dir']}（重启 daemon 后生效）")
    print("[config_snapshot] 记得再跑一次无参快照，把回滚动作本身也记账")


def main() -> None:
    ap = argparse.ArgumentParser(description="U11 配置治理：快照 / 历史 / 回滚")
    ap.add_argument("--rollback", metavar="HASH8", help="回滚到指定 hash8 的配置快照")
    ap.add_argument("--list", action="store_true", help="查看 current/lkg/history")
    args = ap.parse_args()
    if args.list:
        list_versions()
    elif args.rollback:
        rollback(args.rollback)
    else:
        snapshot()


if __name__ == "__main__":
    main()
