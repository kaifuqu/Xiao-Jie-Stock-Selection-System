# -*- coding: utf-8 -*-
"""core.agent.self_think — 自思考编排层（把 P0/P1/P2 串成闭环）

闭环：
    市场环境(regime) → 元策略(regime_policy)
        → 检索相似历史案例(memory)
        → A2 提案 / 反方 / A3 裁决(deliberation)
        → 套用元策略(降仓/降级)
        → 落结构化决策台账(decision)
    晚些时候：
        → 结果回流 T+1/T+3/T+5(outcome) → 回填案例记忆(memory)
        → 晚间复盘(observer)

所有步骤单一入口、可离线测试（chat_fn / price_source 可注入）。
红线（ADR-20）：只写 data/runtime/agent/ 与 reports/，绝不写主库、绝不进下单判定。
"""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional

from core.agent import (
    decision as decision_mod,
    outcome as outcome_mod,
    memory as memory_mod,
    regime_policy as regime_policy_mod,
    deliberation as deliberation_mod,
    observer as observer_mod,
)

PROMPT_VERSION = decision_mod.PROMPT_VERSION


def decide(case: Dict[str, Any], *, regime: Any = None, chat_fn: Callable = None,
           use_llm: bool = True, memory_k: int = 5, emit: bool = True) -> Dict[str, Any]:
    """一次完整"思考→决策"：regime策略 + 案例记忆 + 多智能体审议 + 套风控 + 落台账。

    case: {code,name,pool,strategy,evidence[],score,pct_chg,volume_ratio,mainline_score,...}
    regime: 可传 dict/字符串；None 时读当前市场环境。
    返回 {decision, proposal, critique, arbiter, memory, policy}。
    """
    case = case if isinstance(case, dict) else {}
    reg_state = regime if regime is not None else regime_policy_mod.current_regime()
    policy = regime_policy_mod.policy_for_regime(reg_state)

    mem = memory_mod.memory_retrieval(case, k=memory_k)

    case2 = dict(case)
    case2.setdefault("regime", policy.get("regime"))
    delib = deliberation_mod.deliberate(
        case2,
        chat_fn=chat_fn or deliberation_mod._default_chat,
        use_llm=use_llm,
        emit=False,  # 先套完元策略再统一落盘
    )

    adj = regime_policy_mod.apply_policy(dict(delib.get("decision") or {}), policy)
    extra = adj.get("extra") if isinstance(adj.get("extra"), dict) else {}
    extra["memory"] = mem.get("summary")
    extra["memory_top"] = [
        {"code": c.get("code"), "similarity": c.get("similarity"),
         "hit": c.get("hit"), "ret_pct": c.get("ret_pct")}
        for c in (mem.get("cases") or [])[:max(1, int(memory_k))]
    ]
    extra["regime_policy"] = {
        "position_cap_pct": policy.get("position_cap_pct"),
        "allow_buy": policy.get("allow_buy"),
        "risk_mode": policy.get("risk_mode"),
    }
    adj["extra"] = extra

    if emit:
        adj = decision_mod.emit_decision(adj)

    return {
        "decision": adj,
        "proposal": delib.get("proposal"),
        "critique": delib.get("critique"),
        "arbiter": delib.get("arbiter"),
        "memory": mem.get("summary"),
        "policy": policy,
    }


def reflect_and_learn(price_source: Callable = None, decisions: List[dict] = None,
                      *, add_to_memory: bool = True) -> Dict[str, Any]:
    """结果回流 + 回填案例记忆。返回 outcome.reflect 的摘要（附 memory_added）。"""
    ds = decisions if decisions is not None else decision_mod.read_decisions()
    ps = price_source if price_source is not None else outcome_mod.snapshot_price_source
    summary = outcome_mod.reflect(ds, ps, write=True)

    lookup = {}
    for d in ds or []:
        if isinstance(d, dict):
            lookup[(str(d.get("code")), str(d.get("ts")))] = d

    added = 0
    if add_to_memory:
        for row in summary.get("rows") or []:
            d = lookup.get((str(row.get("code")), str(row.get("decision_ts"))))
            if d:
                memory_mod.add_case(d, row)
                added += 1
    summary["memory_added"] = added
    return summary


def run_morning(d8: str = None, **kw) -> Dict[str, Any]:
    """晨会：生成本日论点+计划。"""
    return observer_mod.morning_plan(d8, **kw)


def run_evening(d8: str = None, **kw) -> Dict[str, Any]:
    """收盘复盘：计划 vs 实际。"""
    return observer_mod.evening_review(d8, **kw)


def nightly_cycle(d8: str = None, *, price_source: Callable = None,
                  save: bool = True) -> Dict[str, Any]:
    """夜间闭环：结果回流 + 回填记忆 + 晚间复盘。"""
    refl = reflect_and_learn(price_source=price_source)
    review = observer_mod.evening_review(d8, save=save)
    return {"reflection": refl, "review": review}


__all__ = [
    "PROMPT_VERSION", "decide", "reflect_and_learn",
    "run_morning", "run_evening", "nightly_cycle",
]
