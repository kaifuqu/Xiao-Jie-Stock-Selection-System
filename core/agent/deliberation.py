# -*- coding: utf-8 -*-
"""core.agent.deliberation — 多智能体审议（P2）

从"三个各干各的审查员"升级为"协商式辩论"：
    A2 提案（proposal） → red-team 反方挑漏洞（critique） → A3 主持人综合/投票（arbiter）
最终产出结构化决策（decision.build_decision），把"讨论"沉淀成可审计的字段。

可注入 chat_fn 便于离线测试；LLM 不可用时走确定性模板逻辑（仍有"提案-反驳-裁决"三段）。

红线（ADR-20）：research/advisory，只返回结构化结论，不改主库、不进下单判定。
"""
from __future__ import annotations

import json
import re
from typing import Any, Callable, Dict, List, Optional

from core.agent import decision as decision_mod


# ---------- 工具 ----------

def _extract_json(text: str) -> Optional[dict]:
    """从 LLM 文本里尽力抽出第一个 JSON 对象；失败返回 None。"""
    if not isinstance(text, str) or not text.strip():
        return None
    s = text.strip()
    # 直接就是 JSON
    try:
        obj = json.loads(s)
        if isinstance(obj, dict):
            return obj
    except ValueError:
        pass
    # 截取 { ... } 片段
    m = re.search(r"\{.*\}", s, re.DOTALL)
    if m:
        try:
            obj = json.loads(m.group(0))
            if isinstance(obj, dict):
                return obj
        except ValueError:
            return None
    return None


def _num(v, default=0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _default_chat(role: str, system: str, user: str) -> Optional[Dict[str, Any]]:
    try:
        from core.agent.gateway import chat
        return chat(role, system, user)
    except Exception:
        return None


def _evidence_from_case(case: Dict[str, Any]) -> List[Dict[str, Any]]:
    ev = case.get("evidence")
    if isinstance(ev, list) and ev:
        return [e for e in ev if isinstance(e, dict) and str(e.get("field") or "").strip()]
    # 兜底：用 case 里已知的数值字段构造最小证据
    out = []
    for k in ("score", "pct_chg", "volume_ratio", "mainline_score", "sector_strength"):
        v = case.get(k)
        if v is not None:
            out.append({"field": k, "value": v, "source": "case"})
    return out


# ---------- 确定性模板逻辑（无 LLM 时） ----------

def _template_proposal(case: Dict[str, Any]) -> Dict[str, Any]:
    score = _num(case.get("score"), 0)
    pct = _num(case.get("pct_chg"), 0)
    vol = _num(case.get("volume_ratio"), 1.0)
    mainline = _num(case.get("mainline_score"), 0)
    if score >= 80 and pct <= 6 and vol <= 5 and mainline >= -1:
        action, raw_conf, pos = "buy", 66, 25
    elif score >= 65:
        action, raw_conf, pos = "watch", 58, 0
    else:
        action, raw_conf, pos = "avoid", 55, 0
    return {
        "action": action,
        "position_pct": pos,
        "raw_confidence": raw_conf,
        "invalidation": "跌破MA20/关键支撑或主力净流出即失效",
        "horizon_days": 3,
        "reasons": [
            f"综合分{score:.1f}", f"涨幅{pct:+.2f}%", f"量比{vol:.2f}", f"主线分{mainline:.1f}",
        ],
        "source": "template",
    }


def _template_critique(case: Dict[str, Any], proposal: Dict[str, Any]) -> Dict[str, Any]:
    pct = _num(case.get("pct_chg"), 0)
    vol = _num(case.get("volume_ratio"), 1.0)
    objectts = []
    if pct >= 7:
        objectts.append("涨幅≥7%，追高易冲高回落")
    if vol >= 5:
        objectts.append("量比≥5，情绪或已透支")
    if proposal.get("action") == "buy" and pct < 0:
        objectts.append("当日下跌中推荐买入，需防下跌中继")
    veto = bool(objectts) and proposal.get("action") == "buy" and (
        pct >= 7 or vol >= 5
    )
    return {
        "objections": objectts,
        "veto": veto,
        "severity": "high" if veto else ("medium" if objectts else "low"),
        "source": "template",
    }


def _template_arbiter(case: Dict[str, Any], proposal: Dict[str, Any], critique: Dict[str, Any]) -> Dict[str, Any]:
    action = str(proposal.get("action") or "watch")
    pos = int(proposal.get("position_pct") or 0)
    raw_conf = _num(proposal.get("raw_confidence"), 55)
    if critique.get("veto") and action == "buy":
        action, pos = "watch", 0
        raw_conf = min(raw_conf, 50)
    elif critique.get("severity") == "medium" and action == "buy":
        pos = max(0, int(pos * 0.6))
        raw_conf = min(raw_conf, 60)
    return {
        "action": action,
        "position_pct": pos,
        "raw_confidence": raw_conf,
        "invalidation": proposal.get("invalidation") or "",
        "horizon_days": proposal.get("horizon_days") or 3,
        "verdict_reason": (
            "反方否决，降级为观望" if (critique.get("veto") and action == "watch")
            else ("分歧中收窄仓位" if critique.get("severity") == "medium" else "综合通过")
        ),
        "source": "template",
    }


# ---------- LLM 提示词 ----------

_PROPOSAL_SYS = (
    "你是A2个股分析师，请基于给定结构化证据提出一个交易结论。"
    "只返回一个JSON对象：{\"action\":\"buy|watch|avoid\",\"position_pct\":0-100,"
    "\"raw_confidence\":0-100,\"invalidation\":\"失效条件\",\"horizon_days\":1-60,"
    "\"reasons\":[\"理由1\",\"理由2\"]}。不得编造证据里没有的数据。"
)
_REDTEAM_SYS = (
    "你是反方审查员（red-team），专门找A2结论的漏洞。基于证据与A2提案，只返回一个JSON："
    "{\"objections\":[\"...\"],\"veto\":true|false,\"severity\":\"low|medium|high\"}。"
    "若存在追高/透支/证据不足的硬伤则veto=true。"
)
_ARBITER_SYS = (
    "你是A3主持人，综合A2提案与反方意见做最终裁决。只返回一个JSON："
    "{\"action\":\"buy|watch|avoid\",\"position_pct\":0-100,\"raw_confidence\":0-100,"
    "\"invalidation\":\"...\",\"horizon_days\":1-60,\"verdict_reason\":\"...\"}。"
    "反方veto时不得维持buy。"
)


def _llm_proposal(case: Dict[str, Any], chat_fn) -> Optional[Dict[str, Any]]:
    try:
        resp = chat_fn("proposal", _PROPOSAL_SYS, json.dumps(case, ensure_ascii=False, default=str))
    except Exception:
        resp = None
    text = (resp or {}).get("text") if isinstance(resp, dict) else None
    obj = _extract_json(text or "")
    if obj:
        obj.setdefault("source", (resp or {}).get("model") or "llm")
        return obj
    return None


def _llm_critique(case: Dict[str, Any], proposal: Dict[str, Any], chat_fn) -> Optional[Dict[str, Any]]:
    payload = {"case": case, "proposal": proposal}
    try:
        resp = chat_fn("red_team", _REDTEAM_SYS, json.dumps(payload, ensure_ascii=False, default=str))
    except Exception:
        resp = None
    text = (resp or {}).get("text") if isinstance(resp, dict) else None
    obj = _extract_json(text or "")
    if obj:
        obj.setdefault("source", (resp or {}).get("model") or "llm")
        return obj
    return None


def _llm_arbiter(case: Dict[str, Any], proposal: Dict[str, Any], critique: Dict[str, Any], chat_fn) -> Optional[Dict[str, Any]]:
    payload = {"case": case, "proposal": proposal, "critique": critique}
    try:
        resp = chat_fn("arbiter", _ARBITER_SYS, json.dumps(payload, ensure_ascii=False, default=str))
    except Exception:
        resp = None
    text = (resp or {}).get("text") if isinstance(resp, dict) else None
    obj = _extract_json(text or "")
    if obj:
        obj.setdefault("source", (resp or {}).get("model") or "llm")
        return obj
    return None


# ---------- 主入口 ----------

def deliberate(case: Dict[str, Any], *, chat_fn: Callable = _default_chat,
               use_llm: bool = True, emit: bool = True) -> Dict[str, Any]:
    """完整审议：提案 → 反方 → 裁决，产出结构化决策。

    case 需包含 code/name/pool/strategy/regime + 可选 score/pct_chg 等特征与 evidence。
    返回 {proposal, critique, arbiter, decision, transcript}。
    绝不用模型裁决的话：use_llm=False 或 chat_fn 返回 None → 全走模板。
    """
    case = case if isinstance(case, dict) else {}

    proposal = _llm_proposal(case, chat_fn) if use_llm else None
    if not proposal:
        proposal = _template_proposal(case)

    critique = _llm_critique(case, proposal, chat_fn) if use_llm else None
    if not critique:
        critique = _template_critique(case, proposal)

    arbiter = _llm_arbiter(case, proposal, critique, chat_fn) if use_llm else None
    if not arbiter:
        arbiter = _template_arbiter(case, proposal, critique)

    # 安全兜底：反方 veto 时不得维持 buy（即使 LLM 裁决偷偷维持）
    final_action = str(arbiter.get("action") or "watch").lower()
    final_pos = arbiter.get("position_pct", 0)
    if critique.get("veto") and final_action == "buy":
        final_action, final_pos = "watch", 0

    evidence = _evidence_from_case(case)
    decision_row = decision_mod.build_decision(
        code=case.get("code"), name=case.get("name"), pool=case.get("pool"),
        strategy=case.get("strategy"), action=final_action,
        raw_confidence=arbiter.get("raw_confidence", proposal.get("raw_confidence", 55)),
        evidence=evidence,
        invalidation=arbiter.get("invalidation") or proposal.get("invalidation") or "",
        horizon_days=arbiter.get("horizon_days") or proposal.get("horizon_days") or 3,
        regime=case.get("regime") or "",
        model=str(arbiter.get("source") or "template"),
        position_pct=final_pos,
        extra={
            "proposal": {"action": proposal.get("action"), "raw_conf": proposal.get("raw_confidence"),
                         "source": proposal.get("source")},
            "critique": {"veto": bool(critique.get("veto")), "severity": critique.get("severity"),
                         "objections": critique.get("objections"), "source": critique.get("source")},
            "arbiter_reason": arbiter.get("verdict_reason", ""),
            "reasons": proposal.get("reasons", []),
        },
    )
    if emit:
        decision_row_projected = decision_mod.emit_decision(decision_row)
    else:
        ok, errors = decision_mod.validate_decision(decision_row)
        decision_row_projected = dict(decision_row)
        decision_row_projected["_valid"] = ok
        if not ok:
            decision_row_projected["_invalid"] = errors
    return {
        "proposal": proposal,
        "critique": critique,
        "arbiter": arbiter,
        "decision": decision_row_projected,
    }


__all__ = ["deliberate", "_extract_json"]
