# -*- coding: utf-8 -*-
"""core.agent.governance — agent 预算闸与健康台账

红线（ADR-20/22）：
- 预算熔断对交易 fail-open（agent 层坏了不影响任何交易路径），对 agent fail-closed（超预算即拒答，降级模板）；
- 用量账本：data/runtime/agent/gateway_usage.jsonl（一调用一行，可审计）；
- 状态台账：data/runtime/agent/agent_status.json（quiz 不达标 → downgraded）。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

BJ_TZ = timezone(timedelta(hours=8))
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
AGENT_DIR = os.path.join(_ROOT, "data", "runtime", "agent")
USAGE_PATH = os.path.join(AGENT_DIR, "gateway_usage.jsonl")
STATUS_PATH = os.path.join(AGENT_DIR, "agent_status.json")

DEFAULT_CALLS_PER_DAY = int(os.environ.get("AGENT_BUDGET_CALLS_PER_DAY", "200"))
DEFAULT_TOKENS_PER_DAY = int(os.environ.get("AGENT_BUDGET_TOKENS_PER_DAY", "2000000"))


def _today() -> str:
    return datetime.now(BJ_TZ).strftime("%Y-%m-%d")


def _usage_today() -> dict:
    """统计今日用量：{calls, est_tokens}。坏行跳过。"""
    calls = 0
    tokens = 0
    if not os.path.exists(USAGE_PATH):
        return {"calls": 0, "est_tokens": 0}
    today = _today()
    try:
        with open(USAGE_PATH, "r", encoding="utf-8") as f:
            for line in f:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if str(row.get("date")) == today:
                    calls += 1
                    tokens += int(row.get("est_tokens") or 0)
    except OSError:
        pass
    return {"calls": calls, "est_tokens": tokens}


def budget_check(est_tokens: int = 0) -> tuple[bool, str]:
    """调用前检查。返回 (allowed, reason)。"""
    usage = _usage_today()
    if usage["calls"] >= DEFAULT_CALLS_PER_DAY:
        return False, f"今日调用预算已耗尽（{usage['calls']}/{DEFAULT_CALLS_PER_DAY}）"
    if usage["est_tokens"] + est_tokens > DEFAULT_TOKENS_PER_DAY:
        return False, f"今日 token 预算超限（{usage['est_tokens']}+{est_tokens}/{DEFAULT_TOKENS_PER_DAY}）"
    return True, "ok"


def log_usage(role: str, model: str, ok: bool, latency_ms: float,
              est_tokens: int, outcome: str = "ok", note: str = "") -> None:
    """调用后记账（任何异常吞掉，账本失败不阻塞调用方）。"""
    row = {
        "date": _today(),
        "ts": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "role": role, "model": model, "ok": bool(ok),
        "latency_ms": round(float(latency_ms or 0), 0),
        "est_tokens": int(est_tokens or 0), "outcome": outcome, "note": note,
    }
    try:
        os.makedirs(AGENT_DIR, exist_ok=True)
        with open(USAGE_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass


def status_all() -> dict:
    try:
        with open(STATUS_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def set_status(agent: str, status: str, reason: str = "") -> None:
    """status ∈ {active, provisional, downgraded}。"""
    data = status_all()
    data[agent] = {"status": status, "reason": reason,
                   "updated_at": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")}
    try:
        os.makedirs(AGENT_DIR, exist_ok=True)
        tmp = STATUS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, STATUS_PATH)
    except OSError:
        pass


def is_downgraded(agent: str) -> bool:
    return (status_all().get(agent) or {}).get("status") == "downgraded"


def usage_snapshot() -> dict:
    usage = _usage_today()
    return {"today": usage,
            "limits": {"calls_per_day": DEFAULT_CALLS_PER_DAY, "tokens_per_day": DEFAULT_TOKENS_PER_DAY},
            "status": status_all()}
