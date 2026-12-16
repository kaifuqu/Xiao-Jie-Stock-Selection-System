# -*- coding: utf-8 -*-
"""core.agent.observer — 晨会反思 Agent（P2，元认知）

"没人问也在想"：
- 晨会（morning）：读一遍状态（regime、情绪、可选候选池/记忆摘要）→ 输出「当日论点 + 计划」，
  落盘 data/runtime/agent/plans/plan_YYYYMMDD.json 与 .md；
- 收盘复盘（evening）：对比「计划 vs 实际」（当日决策与结果）→ 写教训复盘 review_YYYYMMDD.md。

数据全部可注入（regime/sentiment/watch_candidates/decisions/outcomes），便于离线测试；
LLM 可选，不可用则走确定性模板。红线：只写 data/runtime/agent/，不改主库。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from core.agent import decision as decision_mod
from core.agent import outcome as outcome_mod
from core.agent import memory as memory_mod

BJ_TZ = timezone(timedelta(hours=8))
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
AGENT_DIR = os.path.join(_ROOT, "data", "runtime", "agent")
PLANS_DIR = os.path.join(AGENT_DIR, "plans")


def _bj_today() -> str:
    return datetime.now(BJ_TZ).strftime("%Y%m%d")


def _now_str() -> str:
    return datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _plan_paths(d8: str) -> tuple:
    os.makedirs(PLANS_DIR, exist_ok=True)
    return (os.path.join(PLANS_DIR, f"plan_{d8}.json"),
            os.path.join(PLANS_DIR, f"plan_{d8}.md"),
            os.path.join(PLANS_DIR, f"review_{d8}.md"))


# ---------- 晨会 ----------

def _template_thesis(regime_norm: str, sentiment_label: str, watch_candidates: List[dict]) -> List[str]:
    lines = []
    if regime_norm == "trend":
        lines.append("市场处于趋势/多头环境：可顺势，仓位上限较高。")
    elif regime_norm == "range":
        lines.append("市场处于震荡/横盘：以回踩低吸为主，追高谨慎。")
    elif regime_norm == "bear":
        lines.append("市场处于退潮/弱势：只做超跌反抽，轻仓、严门槛。")
    else:
        lines.append("市场冰点/恐慌：以观望为主，原则上不新开仓。")
    if sentiment_label:
        lines.append(f"市场情绪：{sentiment_label}。")
    if watch_candidates:
        lines.append(f"今日候选观察 {len(watch_candidates)} 只，优先看高分+主线+资金一致者。")
    else:
        lines.append("今日暂无候选池数据，保持观察。")
    return lines


def _template_plan(regime_norm: str, watch_candidates: List[dict]) -> Dict[str, Any]:
    # 根据 regime 收紧仓位上限
    cap = {"trend": 80, "range": 50, "bear": 25, "panic": 10}.get(regime_norm, 50)
    watchlist = []
    for c in (watch_candidates or [])[:10]:
        if not isinstance(c, dict):
            continue
        watchlist.append({
            "code": str(c.get("code") or ""),
            "name": str(c.get("name") or ""),
            "strategy": str(c.get("strategy") or ""),
            "score": c.get("score"),
            "plan": "重点观察" if (c.get("score") or 0) >= 75 else "跟踪",
        })
    return {"position_cap_pct": cap, "watchlist": watchlist}


def morning_plan(d8: str = None, *, regime: Any = None, sentiment: Any = None,
                 watch_candidates: List[dict] = None, focus: List[str] = None,
                 save: bool = True) -> Dict[str, Any]:
    """生成晨会论点+计划。返回 plan dict（含 md 文本）。"""
    d8 = d8 or _bj_today()
    from core.agent import regime_policy
    policy = regime_policy.policy_for_regime(regime or {})
    regime_norm = policy.get("regime")
    sent_label = ""
    if isinstance(sentiment, dict):
        sent_label = str(sentiment.get("state") or sentiment.get("label") or sentiment.get("name") or "")
    elif isinstance(sentiment, str):
        sent_label = sentiment

    thesis = _template_thesis(regime_norm, sent_label, watch_candidates or [])
    plan_body = _template_plan(regime_norm, watch_candidates or [])
    plan = {
        "date": d8,
        "created_at": _now_str(),
        "regime": regime_norm,
        "sentiment": sent_label,
        "position_cap_pct": plan_body["position_cap_pct"],
        "allow_buy": bool(policy.get("allow_buy", True)),
        "buy_confidence_floor": int(policy.get("buy_confidence_floor", 0)),
        "thesis": thesis,
        "watchlist": plan_body["watchlist"],
        "focus": list(focus or []),
    }
    md = _render_plan_md(plan)
    if save:
        jp, mp, _ = _plan_paths(d8)
        try:
            with open(jp, "w", encoding="utf-8") as f:
                json.dump(plan, f, ensure_ascii=False, indent=1)
            with open(mp, "w", encoding="utf-8") as f:
                f.write(md)
        except OSError:
            pass
    plan["markdown"] = md
    return plan


def _render_plan_md(plan: dict) -> str:
    lines = [f"# 晨会论点与计划（{plan.get('date')}）", "",
             f"> 只读研究输出，非交易指令。生成于 {plan.get('created_at')}。", "",
             f"- 市场环境：{plan.get('regime')}（仓位上限 {plan.get('position_cap_pct')}%，allow_buy={plan.get('allow_buy')}）",
             f"- 情绪：{plan.get('sentiment') or '-'}", ""]
    lines.append("## 当日论点")
    for t in plan.get("thesis") or []:
        lines.append(f"- {t}")
    wl = plan.get("watchlist") or []
    lines.append("")
    lines.append(f"## 观察池（{len(wl)}）")
    for w in wl:
        lines.append(f"- {w.get('name')}({w.get('code')}) {w.get('strategy')} 分{w.get('score')} → {w.get('plan')}")
    if plan.get("focus"):
        lines.append("")
        lines.append("## 关注点")
        for x in plan["focus"]:
            lines.append(f"- {x}")
    return "\n".join(lines) + "\n"


def load_plan(d8: str) -> Optional[dict]:
    jp, _, _ = _plan_paths(d8)
    if not os.path.exists(jp):
        return None
    try:
        with open(jp, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


# ---------- 收盘复盘 ----------

def evening_review(d8: str, *, plan: dict = None, decisions: List[dict] = None,
                   outcomes: List[dict] = None, save: bool = True) -> Dict[str, Any]:
    """对比"计划 vs 实际"，产出复盘教训。返回 review dict（含 markdown）。"""
    d8 = d8 or _bj_today()
    plan = plan if isinstance(plan, dict) else load_plan(d8)
    decisions = [d for d in (decisions or []) if isinstance(d, dict)]
    outcomes = [o for o in (outcomes or []) if isinstance(o, dict)]

    plan_codes = {str(w.get("code") or "") for w in (plan or {}).get("watchlist") or [] if isinstance(w, dict)}
    decided_codes = {str(d.get("code") or "") for d in decisions}

    hit_n = sum(1 for o in outcomes if o.get("hit"))
    total_n = sum(1 for o in outcomes if o.get("hit") is not None)
    win_rate = round(hit_n / total_n * 100, 1) if total_n else None

    followed = sorted(plan_codes & decided_codes)
    missed = sorted(plan_codes - decided_codes)
    unplanned = sorted(decided_codes - plan_codes)

    lessons = []
    if plan is None:
        lessons.append("今日无晨会计划，无法对照；建议先跑 morning_plan。")
    else:
        if followed:
            lessons.append(f"计划内兑现 {len(followed)} 只：{followed}")
        if missed:
            lessons.append(f"计划内未行动 {len(missed)} 只：{missed}")
        if unplanned:
            lessons.append(f"计划外新增 {len(unplanned)} 只：{unplanned}")
    if win_rate is not None:
        lessons.append(f"今日已评估决策 {total_n} 条，命中率 {win_rate}%。")
    if total_n == 0:
        lessons.append("今日暂无可评估结果（T+ 前瞻数据尚不足）。")

    review = {
        "date": d8,
        "created_at": _now_str(),
        "n_plan_watchlist": len(plan_codes),
        "n_decisions": len(decisions),
        "followed": followed, "missed": missed, "unplanned": unplanned,
        "outcome_total": total_n, "win_rate_pct": win_rate,
        "lessons": lessons,
    }
    md = _render_review_md(review)
    if save:
        _, _, rp = _plan_paths(d8)
        try:
            with open(rp, "w", encoding="utf-8") as f:
                f.write(md)
        except OSError:
            pass
    review["markdown"] = md
    return review


def _render_review_md(review: dict) -> str:
    lines = [f"# 收盘复盘（{review.get('date')}）", "",
             f"> 只读研究输出，非交易指令。生成于 {review.get('created_at')}。", "",
             "## 计划 vs 实际",
             f"- 计划观察池：{review.get('n_plan_watchlist')} 只",
             f"- 当日决策：{review.get('n_decisions')} 条",
             f"- 命中率：{review.get('win_rate_pct')}%（样本 {review.get('outcome_total')}）", ""]
    lines.append("## 教训 / 待改进")
    for x in review.get("lessons") or []:
        lines.append(f"- {x}")
    return "\n".join(lines) + "\n"


__all__ = [
    "PLANS_DIR", "morning_plan", "evening_review", "load_plan",
]
