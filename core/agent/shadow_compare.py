# -*- coding: utf-8 -*-
"""core.agent.shadow_compare — 冠军/挑战者影子对比（P0 自我进化的"验证"环节）

不真跑后台、不改任何生产配置：用**已评估的决策记录**做"反事实回放"——
同一批历史样本，分别按「冠军口径」和「挑战者口径（来自 proposal）」决定"哪些会出手、加权后表现如何"，
再复用 `guardrails.should_promote` 判定挑战者是否显著更优（样本≥min_sample 且胜率领先≥margin）。

口径说明：
- "出手" = record.action=='buy' 且 confidence≥policy.min_confidence 且 score≥policy.min_score
  （watch/avoid 记录不参与出手集，但其结果仍可作为"没出手"的参照，本版先只统计出手集）。
- 加权收益 = t3_ret × policy.weight_mult[strategy]（缺省 1.0），用于体现"提权/降权"对组合的影响。
- 胜负用 hit（与 outcome 一致）；胜率 = 出手集中的命中率。

ADR-20：纯计算、只读，结果写 data/runtime/agent/learning_state.json，不进任何执行判定。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

from core.agent import guardrails

BJ_TZ = timezone(timedelta(hours=8))
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
AGENT_DIR = os.path.join(_ROOT, "data", "runtime", "agent")
LEARNING_STATE_PATH = os.path.join(AGENT_DIR, "learning_state.json")

NEUTRAL_POLICY = {"min_confidence": 0.0, "min_score": 0.0, "weight_mult": {}}


def _now() -> str:
    return datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _f(v, default=0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def evaluate_policy(records: List[dict], policy: Dict[str, Any]) -> Dict[str, Any]:
    """按某套口径回放出手，返回 {n_taken, n_evaluated, win_rate_pct, avg_ret_pct_t3, avg_weighted_ret}。"""
    policy = policy or NEUTRAL_POLICY
    min_conf = _f(policy.get("min_confidence"), 0.0)
    min_score = _f(policy.get("min_score"), 0.0)
    wm = policy.get("weight_mult") or {}
    n_taken = 0
    n_eval = 0
    wins = 0
    ret_sum = 0.0
    wret_sum = 0.0
    for r in records or []:
        if not isinstance(r, dict):
            continue
        if str(r.get("action") or "").lower() != "buy":
            continue
        if _f(r.get("confidence"), 0.0) < min_conf:
            continue
        if _f(r.get("score"), 0.0) < min_score:
            continue
        n_taken += 1
        t3 = r.get("t3_ret")
        mult = _f(wm.get(str(r.get("strategy") or ""), 1.0), 1.0)
        hit = r.get("hit")
        if t3 is not None:
            n_eval += 1
            ret_sum += _f(t3)
            wret_sum += _f(t3) * mult
        if hit is True:
            wins += 1
    return {
        "n_taken": n_taken,
        "n_evaluated": n_eval,
        "win_rate_pct": round(wins / n_taken * 100, 1) if n_taken else None,
        "avg_ret_pct_t3": round(ret_sum / n_eval, 2) if n_eval else None,
        "avg_weighted_ret": round(wret_sum / n_eval, 2) if n_eval else None,
    }


def compare(records: List[dict], champion_policy: Dict[str, Any], challenger_policy: Dict[str, Any],
            *, min_sample: int = guardrails.MIN_CHALLENGER_SAMPLE,
            margin_pct: float = guardrails.PROMOTE_MARGIN_PCT) -> Dict[str, Any]:
    """冠军 vs 挑战者回放对比，复用 should_promote 判定（只给结论）。"""
    champ = evaluate_policy(records, champion_policy or NEUTRAL_POLICY)
    chall = evaluate_policy(records, challenger_policy or NEUTRAL_POLICY)
    # should_promote 期望 {win_rate_pct, n}
    promote = guardrails.should_promote(
        {"win_rate_pct": champ.get("win_rate_pct"), "n": champ.get("n_evaluated") or 0},
        {"win_rate_pct": chall.get("win_rate_pct"), "n": chall.get("n_evaluated") or 0},
        min_sample=min_sample, margin_pct=margin_pct,
    )
    return {"champion": champ, "challenger": chall,
            "decision": promote.get("promote"), "reason": promote.get("reason")}


def _default_challenger_from_proposals() -> Dict[str, Any]:
    try:
        from core.agent import proposal
        data = proposal.load_proposals()
        plist = data.get("proposals") or []
        return proposal.proposals_to_policy(plist)
    except Exception:
        return dict(NEUTRAL_POLICY)


def run_default(*, records: List[dict] = None, champion_policy: Dict[str, Any] = None,
                challenger_policy: Dict[str, Any] = None, save: bool = True) -> Dict[str, Any]:
    """一站式：取已评估决策 → 冠军(中性) vs 挑战者(来自提案) → 结论 → 落 learning_state.json。"""
    if records is None:
        try:
            from core.agent import decision_log_db
            records = decision_log_db.load_evaluated_rows()
        except Exception:
            records = []
    champ = champion_policy or dict(NEUTRAL_POLICY)
    chall = challenger_policy or _default_challenger_from_proposals()
    res = compare(records, champ, chall)
    state = {
        "updated_at": _now(),
        "records": len(records or []),
        "champion_policy": champ,
        "challenger_policy": chall,
        "champion": res.get("champion"),
        "challenger": res.get("challenger"),
        "promote": bool(res.get("decision")),
        "reason": res.get("reason"),
    }
    if save:
        try:
            os.makedirs(AGENT_DIR, exist_ok=True)
            tmp = LEARNING_STATE_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False, indent=1, default=str)
            os.replace(tmp, LEARNING_STATE_PATH)
        except Exception:
            pass
    return state


def load_state() -> Dict[str, Any]:
    if not os.path.exists(LEARNING_STATE_PATH):
        return {}
    try:
        with open(LEARNING_STATE_PATH, "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


__all__ = [
    "LEARNING_STATE_PATH", "NEUTRAL_POLICY", "evaluate_policy", "compare",
    "run_default", "load_state",
]
