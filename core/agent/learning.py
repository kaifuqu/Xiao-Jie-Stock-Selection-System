# -*- coding: utf-8 -*-
"""core.agent.learning — 自我进化"夜间学习循环"编排（P0 闭环）

把 P0 的三块拼成一条受控闭环（全部 agent 侧、不写主库、不改生产配置）：
    ① 入库：decisions.jsonl → fact_decision_log；真实信号 signal_log → 决策样本
    ② 回填：T+1/T+3/T+5 + MAE + hit
    ③ 归因：按 strategy|regime|action 汇总
    ④ 提案：proposal.build（受控幅度上限 + 最小样本门槛）→ proposals.json
    ⑤ 影子对比：champion(中性) vs challenger(来自提案) → learning_state.json（只给"是否可晋级"结论）
    ⑥ 漂移检查：用最近样本 vs 整体基线，触发回滚/降级建议（guardrails.detect_drift）

红线（ADR-20）：只读快照库、只写 data/runtime/agent/；提及的任何变化都只是"建议"，
绝不自动应用，需要人工复核 + 真实影子盘验证。永不抛出。
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict

from core.agent import decision_log_db
from core.agent import proposal
from core.agent import shadow_compare
from core.agent import shadow_gate
from core.agent import regime_link
from core.agent import guardrails

BJ_TZ = timezone(timedelta(hours=8))
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
AGENT_DIR = os.path.join(_ROOT, "data", "runtime", "agent")
EVENTS_PATH = guardrails.EVENTS_PATH


def _now() -> str:
    return datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _d8() -> str:
    return datetime.now(BJ_TZ).strftime("%Y%m%d")


def run_nightly(*, decisions: list = None, price_source: Callable = None,
                snapshot_path: str = None, save: bool = True) -> Dict[str, Any]:
    """执行一次完整夜间学习循环。永不抛出，返回各阶段摘要。"""
    summary: Dict[str, Any] = {"ran_at": _now(), "date": _d8(), "steps": {}}
    records: list = []
    try:
        # ① 入库（自思考/面板 + 真实 signal_log 派生）
        n_dec = decision_log_db.sync_agent_ledger(decisions=decisions)
        n_sig = decision_log_db.ingest_signal_log(snapshot_path=snapshot_path)
        summary["steps"]["sync"] = {"from_decisions": n_dec, "from_signal_log": n_sig}
    except Exception as e:  # noqa: BLE001
        summary["steps"]["sync"] = {"error": f"{type(e).__name__}: {e}"}

    try:
        # ② 回填结果
        n_eval = decision_log_db.evaluate_outcomes(price_source=price_source, snapshot_path=snapshot_path)
        summary["steps"]["evaluate"] = {"updated": n_eval}
    except Exception as e:  # noqa: BLE001
        summary["steps"]["evaluate"] = {"error": f"{type(e).__name__}: {e}"}

    try:
        # ③ 归因
        agg = decision_log_db.summary()
        summary["steps"]["attribution"] = {"buckets": len(agg), "detail": agg}
    except Exception as e:  # noqa: BLE001
        agg = {}
        summary["steps"]["attribution"] = {"error": f"{type(e).__name__}: {e}"}

    proposals = []
    try:
        # ④ 提案（受控幅度）
        proposals = proposal.build_proposals(agg)
        path = proposal.save_proposals(proposals, d8=_d8(),
                                       meta={"buckets": len(agg)})
        summary["steps"]["proposals"] = {"n": len(proposals), "path": path,
                                         "items": proposals}
    except Exception as e:  # noqa: BLE001
        summary["steps"]["proposals"] = {"error": f"{type(e).__name__}: {e}"}

    try:
        # ⑤ 影子对比（冠军 vs 挑战者）
        records = decision_log_db.load_evaluated_rows()
        champ_policy = dict(shadow_compare.NEUTRAL_POLICY)
        chall_policy = proposal.proposals_to_policy(proposals) if proposals else dict(shadow_compare.NEUTRAL_POLICY)
        cmp = shadow_compare.compare(records, champ_policy, chall_policy)
        state = {
            "updated_at": _now(), "records": len(records),
            "champion_policy": champ_policy, "challenger_policy": chall_policy,
            "champion": cmp.get("champion"), "challenger": cmp.get("challenger"),
            "promote": bool(cmp.get("decision")), "reason": cmp.get("reason"),
        }
        if save:
            _save_state(state)
        summary["steps"]["shadow_compare"] = {"promote": state["promote"], "reason": state["reason"],
                                              "champion": state["champion"], "challenger": state["challenger"]}
        # 晋级建议事件审计
        if state["promote"]:
            try:
                guardrails.record_event("promote_candidate", {"reason": state["reason"]})
            except Exception:
                pass
    except Exception as e:  # noqa: BLE001
        cmp = {}
        summary["steps"]["shadow_compare"] = {"error": f"{type(e).__name__}: {e}"}

    try:
        # ⑥ 漂移检查：整体基线 vs 最近窗口（仅给建议）
        drift = _drift_check(records)
        summary["steps"]["drift"] = drift
        if drift.get("drift"):
            try:
                guardrails.record_event("drift", drift)
            except Exception:
                pass
    except Exception as e:  # noqa: BLE001
        summary["steps"]["drift"] = {"error": f"{type(e).__name__}: {e}"}

    try:
        # ⑦ 影子门禁：记录当日影子表现（净超额/胜率/样本），评估能否晋级
        net = decision_log_db.net_stats()
        sg = shadow_gate.record_shadow_day(
            excess_pct=net.get("avg_excess_pct_t3"),
            win_rate_pct=net.get("excess_win_rate_pct"),
            n=net.get("excess_n"),
            note="nightly",
        )
        summary["steps"]["shadow_gate"] = {
            k: sg.get(k) for k in ("status", "eligible", "shadow_days",
                                   "progress_pct", "avg_excess_pct")
        }
    except Exception as e:  # noqa: BLE001
        summary["steps"]["shadow_gate"] = {"error": f"{type(e).__name__}: {e}"}

    try:
        # ⑧ regime / 仓位联动（advisory；落 override 需门禁+人工确认）
        adv = regime_link.build_advisory(proposals=proposals, shadow=shadow_gate.status())
        regime_link.save_advisory(adv)
        summary["steps"]["regime_advisory"] = {
            "regime": adv.get("regime"),
            "can_apply": (adv.get("advisory") or {}).get("can_apply"),
            "position_cap_pct": (adv.get("base_policy") or {}).get("position_cap_pct"),
        }
    except Exception as e:  # noqa: BLE001
        summary["steps"]["regime_advisory"] = {"error": f"{type(e).__name__}: {e}"}

    summary["table"] = _safe_table_stats()
    return summary


def _save_state(state: Dict[str, Any]) -> None:
    import json
    try:
        os.makedirs(AGENT_DIR, exist_ok=True)
        tmp = shadow_compare.LEARNING_STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=1, default=str)
        os.replace(tmp, shadow_compare.LEARNING_STATE_PATH)
    except Exception:
        pass


def _drift_check(records: list) -> Dict[str, Any]:
    """整体胜率作为基线，最近 20% 样本作为"近期"，掉超过阈值即建议回滚/降级。"""
    recs = [r for r in (records or []) if isinstance(r, dict) and r.get("hit") is not None]
    if len(recs) < 20:
        return {"drift": False, "reason": "样本不足，暂不判定漂移", "n": len(recs)}
    base = sum(1 for r in recs if r.get("hit")) / len(recs) * 100
    recent_n = max(5, len(recs) // 5)
    recent = recs[-recent_n:]
    recent_rate = sum(1 for r in recent if r.get("hit")) / len(recent) * 100
    res = guardrails.detect_drift(base, recent_rate, recent_n=len(recent))
    res.update({"baseline_win_rate": round(base, 1), "recent_win_rate": round(recent_rate, 1),
                "recent_n": len(recent)})
    return res


def _safe_table_stats() -> Dict[str, Any]:
    try:
        return decision_log_db.table_stats()
    except Exception:
        return {}


def load_state() -> Dict[str, Any]:
    return shadow_compare.load_state()


__all__ = ["run_nightly", "load_state"]
