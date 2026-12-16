# -*- coding: utf-8 -*-
"""core.agent.ledger — agent 输出台账（JSONL）

一行 = 一个 agent 的一次输出。红线（ADR-20）：
- 台账只写 data/runtime/agent/agent_ledger.jsonl，绝不写主库；
- 每行必须含 model / prompt_version / evidence_count —— 缺任何一项即审计失败；
- 模型换代 = 新 cohort，旧台账不做横向比较。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

BJ_TZ = timezone(timedelta(hours=8))
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
AGENT_DIR = os.path.join(_ROOT, "data", "runtime", "agent")
LEDGER_PATH = os.path.join(AGENT_DIR, "agent_ledger.jsonl")


def emit(agent: str, code: str, *, model: str, prompt_version: str,
         evidence_count: int, verdict: str | None = None,
         confidence: str | None = None, artifact: str | None = None,
         ok: bool = True) -> dict:
    """追加一行台账。任何异常吞掉（台账失败不得影响产出物）。"""
    row = {
        "ts": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "agent": agent,
        "code": code,
        "model": model,
        "prompt_version": prompt_version,
        "evidence_count": int(evidence_count),
        "verdict": verdict,
        "confidence": confidence,
        "artifact": artifact,
        "ok": bool(ok),
    }
    try:
        os.makedirs(AGENT_DIR, exist_ok=True)
        with open(LEDGER_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:
        pass
    return row


def tail(n: int = 50) -> list[dict]:
    """读最近 n 行台账（坏行跳过）。"""
    if not os.path.exists(LEDGER_PATH):
        return []
    try:
        with open(LEDGER_PATH, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - n * 1024 * 4))
            lines = f.read().decode("utf-8", "ignore").strip().splitlines()
        out = []
        for line in lines[-n:]:
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
        return out
    except OSError:
        return []
