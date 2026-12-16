# -*- coding: utf-8 -*-
"""core.agent.regime_link — learning_state/proposals 驱动 regime/仓位联动（P0 第三步，advisory）

把三样东西合成一份"regime advisory"：
- `regime_policy.policy_for_regime()`：按当前 regime 给出 `position_cap_pct / allow_buy / buy_confidence_floor`（护栏基线）；
- `proposal`：按战法胜率给出的**受控权重乘数**（±10%/次）；
- `shadow_gate`：是否已过"影子盘 ≥N 日"晋级门禁（决定这份联动"能否被人工落 override"）。

输出 `regime_advisory.json`：**始终 advisory**，不改任何生产配置；只有影子门禁 eligible + 人工确认令牌，
才可由 `shadow_gate.apply()` 落"覆盖文件"。ADR-20：只写 data/runtime/agent/。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from core.agent import regime_policy
from core.agent import proposal
from core.agent import shadow_gate

BJ_TZ = timezone(timedelta(hours=8))
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
AGENT_DIR = os.path.join(_ROOT, "data", "runtime", "agent")
ADVISORY_PATH = os.path.join(AGENT_DIR, "regime_advisory.json")


def _now() -> str:
    return datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _recent_regime() -> str:
    """从已评估决策里取最近占比最高的 regime（无数据默认 range）。"""
    try:
        from core.agent import decision_log_db
        rows = decision_log_db.load_evaluated_rows(limit=200)
        from collections import Counter
        c = Counter(str(r.get("regime") or "").lower() for r in rows)
        c.pop("", None)
        if c:
            return c.most_common(1)[0][0]
    except Exception:
        pass
    return "range"


def build_advisory(regime: str = None, sentiment_state: Any = None,
                   proposals: list = None, shadow: Dict[str, Any] = None) -> Dict[str, Any]:
    """合成 regime advisory（advisory，需人工确认才可落 override）。"""
    reg = regime or _recent_regime()
    pol = regime_policy.policy_for_regime(reg, sentiment_state=sentiment_state) or {}
    if proposals is None:
        proposals = (proposal.load_proposals() or {}).get("proposals") or []
    weight_mult = proposal.proposals_to_policy(proposals).get("weight_mult", {})
    gate = shadow if shadow is not None else shadow_gate.status()
    eligible = bool(gate.get("eligible"))
    adv = {
        "updated_at": _now(),
        "regime": pol.get("regime") or reg,
        "base_policy": {
            "position_cap_pct": pol.get("position_cap_pct"),
            "allow_buy": pol.get("allow_buy"),
            "buy_confidence_floor": pol.get("buy_confidence_floor"),
            "risk_mode": pol.get("risk_mode"),
        },
        "strategy_weight_mult": weight_mult,
        "shadow_gate": {
            "status": gate.get("status"), "eligible": eligible,
            "shadow_days": gate.get("shadow_days"), "min_shadow_days": gate.get("min_shadow_days"),
            "avg_excess_pct": gate.get("avg_excess_pct"),
        },
        # 建议态：把权重乘数应用后的"目标仓位上限"作为 advisory 呈现（不自动执行）
        "advisory": {
            "note": "仅研究建议；落 override 需影子门禁 eligible + 人工确认令牌。",
            "can_apply": eligible,
            "confirm_token": shadow_gate.expected_token() if eligible else None,
        },
    }
    return adv


def save_advisory(adv: Dict[str, Any], path: str = None) -> str:
    path = path or ADVISORY_PATH
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(adv, f, ensure_ascii=False, indent=1, default=str)
        os.replace(tmp, path)
    except Exception:
        pass
    return path


def load_advisory(path: str = None) -> Dict[str, Any]:
    path = path or ADVISORY_PATH
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


__all__ = ["ADVISORY_PATH", "build_advisory", "save_advisory", "load_advisory"]
