# -*- coding: utf-8 -*-
"""core.agent.regime_policy — regime 元控制器（P1）

"先想清楚现在是什么市场，再决定怎么打"：
- 输入当前市场环境（regime 字典/字符串）+ 可选情绪状态 → 输出一份「元策略」：
  {regime, position_cap_pct, allow_buy, buy_confidence_floor, risk_mode,
   strategy_weights, notes}
- 把元策略套到单条决策上（apply_policy）：
  · 总仓位按 position_cap 截断；
  · 不允许买入的 regime（熊/冰点）里，buy 降级为 watch；
  · 置信度低于该 regime 的买入门槛时，buy 也降级为 watch。
- 纯标准库、纯规则（不依赖把决策交给 LLM 拍板），可离线测试。

红线（ADR-20）：research/advisory，不改主库、不进下单判定。
"""
from __future__ import annotations

import os
from typing import Any, Dict

# 归一化后的四档市场状态
REGIME_TREND = "trend"   # 趋势/多头/主升
REGIME_RANGE = "range"   # 震荡/横盘/中性
REGIME_BEAR = "bear"     # 熊/空头/退潮/弱势
REGIME_PANIC = "panic"   # 冰点/恐慌/极弱

_VALID = {REGIME_TREND, REGIME_RANGE, REGIME_BEAR, REGIME_PANIC}

# 关键词 → 归一化 regime
_KEYWORDS = {
    REGIME_PANIC: ("冰点", "恐慌", "极弱", "崩盘", "极度恐慌", "崩溃", "极冷"),
    REGIME_BEAR: ("熊市", "退潮", "空头", "下行", "弱势", "下跌", "空头排列", "转弱", "退却"),
    REGIME_TREND: ("牛市", "趋势", "多头", "主升", "强势", "上行", "主升浪", "多头排列", "上升"),
    REGIME_RANGE: ("震荡", "横盘", "中性", "结构", "轮动", "箱体", "分歧"),
}

# 每档元策略基线
_BASE_POLICY: Dict[str, Dict[str, Any]] = {
    REGIME_TREND: {
        "position_cap_pct": 80, "allow_buy": True, "buy_confidence_floor": 55,
        "risk_mode": "normal",
        "strategy_weights": {"momentum": 1.2, "pullback": 1.0, "reversal": 0.9, "auction": 1.0, "tail": 1.0, "after": 1.0},
        "notes": ["趋势市：允许顺势买入，仓位上限 80%"],
    },
    REGIME_RANGE: {
        "position_cap_pct": 50, "allow_buy": True, "buy_confidence_floor": 65,
        "risk_mode": "cautious",
        "strategy_weights": {"momentum": 0.9, "pullback": 1.2, "reversal": 1.0, "auction": 0.8, "tail": 1.0, "after": 1.0},
        "notes": ["震荡市：以低吸/回踩为主，追高谨慎，仓位上限 50%"],
    },
    REGIME_BEAR: {
        "position_cap_pct": 25, "allow_buy": True, "buy_confidence_floor": 75,
        "risk_mode": "defensive",
        "strategy_weights": {"momentum": 0.6, "pullback": 0.7, "reversal": 1.0, "auction": 0.5, "tail": 0.8, "after": 0.9},
        "notes": ["熊市/退潮：只做超跌反抽，轻仓、严门槛，仓位上限 25%"],
    },
    REGIME_PANIC: {
        "position_cap_pct": 10, "allow_buy": False, "buy_confidence_floor": 90,
        "risk_mode": "sit_out",
        "strategy_weights": {"momentum": 0.3, "pullback": 0.3, "reversal": 0.8, "auction": 0.2, "tail": 0.3, "after": 0.5},
        "notes": ["冰点/恐慌：以观望为主，原则上不新开仓，仓位上限 10%"],
    },
}


def normalize_regime(regime_state: Any) -> str:
    """把 regime 字典/字符串归一化为四档之一；无法判断默认 range。"""
    text = ""
    if isinstance(regime_state, dict):
        for k in ("regime", "state", "label", "name", "desc", "regime_name"):
            v = regime_state.get(k)
            if v:
                text = str(v)
                break
    elif isinstance(regime_state, str):
        text = regime_state
    low = text.strip().lower()
    if low in _VALID:
        return low
    for reg, kws in _KEYWORDS.items():
        for kw in kws:
            if kw in text:
                return reg
    # 英文关键词
    if any(w in low for w in ("trend", "bull", "up")):
        return REGIME_TREND
    if any(w in low for w in ("bear", "down", "weak")):
        return REGIME_BEAR
    if any(w in low for w in ("panic", "crash", "freeze", "ice")):
        return REGIME_PANIC
    return REGIME_RANGE


def _sentiment_is_panic(sentiment_state: Any) -> bool:
    text = ""
    if isinstance(sentiment_state, dict):
        text = str(sentiment_state.get("state") or sentiment_state.get("label") or sentiment_state.get("name") or "")
    elif isinstance(sentiment_state, str):
        text = sentiment_state
    return any(kw in text for kw in _KEYWORDS[REGIME_PANIC]) or "panic" in text.lower()


def policy_for_regime(regime_state: Any, *, sentiment_state: Any = None,
                      strategy_profiles: Any = None) -> Dict[str, Any]:
    """给定市场环境，产出元策略 dict。

    sentiment_state 若为"冰点/恐慌"，会把 regime 至少升级为 panic；使风控更保守。
    strategy_profiles 可选：{strategy_name: 权重} 会长进 strategy_weights 供上层参考。
    """
    regime = normalize_regime(regime_state)
    if _sentiment_is_panic(sentiment_state) and regime != REGIME_PANIC:
        regime = REGIME_PANIC
    sub = _BASE_POLICY[regime]
    policy = {
        "regime": regime,
        "position_cap_pct": int(sub["position_cap_pct"]),
        "allow_buy": bool(sub["allow_buy"]),
        "buy_confidence_floor": int(sub["buy_confidence_floor"]),
        "risk_mode": str(sub["risk_mode"]),
        "strategy_weights": dict(sub["strategy_weights"]),
        "notes": list(sub["notes"]),
    }
    if isinstance(strategy_profiles, dict) and strategy_profiles:
        policy["strategy_weights"].update({str(k): v for k, v in strategy_profiles.items()})
    return policy


def apply_policy(decision: Dict[str, Any], policy: Dict[str, Any]) -> Dict[str, Any]:
    """把元策略套到单条决策上，返回调整后的决策（不修改入参）+ 附带 policy_notes。"""
    if not isinstance(decision, dict):
        return decision
    if not isinstance(policy, dict):
        return decision
    out = dict(decision)
    notes = list(out.get("policy_notes") or [])
    cap = int(policy.get("position_cap_pct") or 100)
    pos = out.get("position_pct", 0)
    try:
        pos = int(round(float(pos)))
    except (TypeError, ValueError):
        pos = 0
    if pos > cap:
        out["position_pct"] = cap
        notes.append(f"仓位 {pos}% 截断至 regime 上限 {cap}%")
    action = str(out.get("action") or "watch").lower()
    allow_buy = bool(policy.get("allow_buy", True))
    floor = int(policy.get("buy_confidence_floor") or 0)
    conf = out.get("confidence", 0)
    try:
        conf_i = int(round(float(conf)))
    except (TypeError, ValueError):
        conf_i = 0
    if action == "buy":
        if not allow_buy:
            out["action"] = "watch"
            out["position_pct"] = 0
            notes.append(f"{policy.get('regime')} regime 不允许新开仓，买入降级为观望")
        elif conf_i < floor:
            out["action"] = "watch"
            out["position_pct"] = 0
            notes.append(f"置信度 {conf_i} < 买入门槛 {floor}，降级为观望")
    out["policy_notes"] = notes
    return out


def current_regime() -> Dict[str, Any]:
    """读当前市场环境（尽力而为，失败返回 {}）。只读。"""
    try:
        from core.regime_analyzer import get_market_regime
        return get_market_regime() or {}
    except Exception:
        return {}


__all__ = [
    "REGIME_TREND", "REGIME_RANGE", "REGIME_BEAR", "REGIME_PANIC",
    "normalize_regime", "policy_for_regime", "apply_policy", "current_regime",
]
