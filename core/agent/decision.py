# -*- coding: utf-8 -*-
"""core.agent.decision — 结构化决策 schema + 决策台账（P0-1 地基）

设计目标（把"AI 解说员"升级为"可审计的决策者"）：
- 决策不再是自由一句话，而是结构体：动作(action) + 仓位(position_pct) + 置信度(confidence)
  + 证据(evidence[]) + 失效条件(invalidation) + 预期持有(horizon_days)。
- 强制证据：无 evidence 的决策视为无效（禁止 LLM 凭空断言）。
- 置信度校准：证据条数不足时对置信度硬上限（防止"自信af信地错"）。
- 台账只写 data/runtime/agent/decisions.jsonl（ADR-20：绝不写主库、绝不进下单判定）。

schema（dict）：
    {
      "ts": "YYYY-MM-DD HH:MM:SS",   # 北京时间
      "code": "600519.SH",            # 标的
      "name": "贵州茅台",
      "pool": "p3",                   # 池
      "strategy": "主升",             # 战法
      "action": "buy|watch|avoid",
      "position_pct": 0..100,         # 建议仓位（百分比，研究口径）
      "confidence": 0..100,           # 校准后置信度
      "evidence": [{"field","value","source"}...],
      "invalidation": "跌破MA20...",  # 决策失效条件（文本）
      "horizon_days": 1..60,          # 预期持有天数
      "regime": "震荡市",             # 决策时市场环境
      "model": "claude-opus-5-5-high|template",
      "prompt_version": "selfthink-v1",
      "raw_confidence": 0..100,       # 校准前原始置信度
      "extra": {...}                   # 附加字段
    }
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

BJ_TZ = timezone(timedelta(hours=8))
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
AGENT_DIR = os.path.join(_ROOT, "data", "runtime", "agent")
DECISIONS_PATH = os.path.join(AGENT_DIR, "decisions.jsonl")

PROMPT_VERSION = "selfthink-v1"
VALID_ACTIONS = ("buy", "watch", "avoid")

# 证据条数 → 置信度硬上限（校准）
_CONF_CAP_BY_EVIDENCE = {0: 0, 1: 55, 2: 70, 3: 82}
_CONF_CAP_DEFAULT = 90  # >=4 条证据时上限


def _bj_now_str() -> str:
    return datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _to_int(v, default=0) -> int:
    try:
        return int(round(float(v)))
    except (TypeError, ValueError):
        return default


def calibrated_confidence(raw_confidence, evidence_count: int) -> int:
    """按证据条数对置信度做上限校准，返回 0..100 的整数。

    目的：证据越多越可信；证据不足时不允许出现高置信度（防"自信地错"）。
    桶：0条→0；1条→55；2条→70；3条→82；≥4条→90。
    """
    raw = max(0, min(100, _to_int(raw_confidence, 0)))
    ev = max(0, _to_int(evidence_count, 0))
    if ev <= 3:
        cap = _CONF_CAP_BY_EVIDENCE.get(ev, 0)
    else:
        cap = _CONF_CAP_DEFAULT
    return min(raw, cap)


def validate_decision(d: dict) -> tuple:
    """校验结构体。返回 (ok: bool, errors: list[str])。"""
    errors = []
    if not isinstance(d, dict):
        return False, ["决策不是 dict"]
    if not str(d.get("code") or "").strip():
        errors.append("缺 code")
    action = str(d.get("action") or "").lower()
    if action not in VALID_ACTIONS:
        errors.append(f"action 非法: {action!r}（应为 {VALID_ACTIONS}）")
    pos = _to_int(d.get("position_pct"), -1)
    if not (0 <= pos <= 100):
        errors.append(f"position_pct 越界: {pos}")
    conf = _to_int(d.get("confidence"), -1)
    if not (0 <= conf <= 100):
        errors.append(f"confidence 越界: {conf}")
    ev = d.get("evidence")
    if not isinstance(ev, list) or not ev:
        errors.append("无 evidence（无证据的决策视为无效）")
    else:
        for i, e in enumerate(ev):
            if not isinstance(e, dict) or not str(e.get("field") or "").strip():
                errors.append(f"evidence[{i}] 缺 field")
                break
    hz = _to_int(d.get("horizon_days"), 0)
    if not (1 <= hz <= 60):
        errors.append(f"horizon_days 越界: {hz}")
    return (len(errors) == 0), errors


def build_decision(*, code, name, pool, strategy, action, raw_confidence,
                   evidence, invalidation="", horizon_days=1, regime="",
                   model="template", extra=None, position_pct=0) -> dict:
    """组装一条决策结构体（含置信度校准 + 时间戳 + prompt_version）。"""
    ev = evidence if isinstance(evidence, list) else []
    conf = calibrated_confidence(raw_confidence, len(ev))
    row = {
        "ts": _bj_now_str(),
        "code": str(code or "").strip(),
        "name": str(name or "").strip(),
        "pool": str(pool or "").lower(),
        "strategy": str(strategy or "").strip(),
        "action": str(action or "watch").lower(),
        "position_pct": max(0, min(100, _to_int(position_pct, 0))),
        "confidence": conf,
        "raw_confidence": max(0, min(100, _to_int(raw_confidence, 0))),
        "evidence": ev,
        "invalidation": str(invalidation or "").strip(),
        "horizon_days": max(1, min(60, _to_int(horizon_days, 1))),
        "regime": str(regime or "").strip(),
        "model": str(model or "template"),
        "prompt_version": PROMPT_VERSION,
        "extra": extra if isinstance(extra, dict) else {},
    }
    return row


def emit_decision(d: dict, *, strict: bool = False) -> dict:
    """校验后追加写台账。非法决策在 strict 模式抛 ValueError，否则返回带 _invalid 标记且不写。

    台账失败任何异常都吞掉（不影响产出物，符合 ADR-20 对研究层的容错要求）。
    """
    ok, errors = validate_decision(d)
    if not ok:
        if strict:
            raise ValueError("决策非法: " + "; ".join(errors))
        d = dict(d) if isinstance(d, dict) else {}
        d["_invalid"] = errors
        d["_valid"] = False
        return d
    d["_valid"] = True
    try:
        os.makedirs(AGENT_DIR, exist_ok=True)
        with open(DECISIONS_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(d, ensure_ascii=False, default=str) + "\n")
    except Exception:
        pass
    return d


def read_decisions(limit: int = 200) -> list:
    """读最近 limit 条决策（坏行跳过）。"""
    if not os.path.exists(DECISIONS_PATH):
        return []
    out = []
    try:
        with open(DECISIONS_PATH, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        return []
    return out[-limit:] if limit and limit > 0 else out


__all__ = [
    "DECISIONS_PATH", "PROMPT_VERSION", "VALID_ACTIONS",
    "calibrated_confidence", "validate_decision", "build_decision",
    "emit_decision", "read_decisions",
]
