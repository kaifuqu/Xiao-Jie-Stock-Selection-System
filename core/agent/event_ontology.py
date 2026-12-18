"""core.agent.event_ontology — 事件本体（P1）

把新闻/公告文本映射成：事件类型 + 方向(positive/negative/neutral) + 强度(1~3) + 影响档(重大/一般/噪音) + 源分级(A/B/C)。

规则先行（可解释、可复算、可测）；LLM 只用于规则未命中/长文补充，且输出必须过 ``event_extraction`` 的 schema 校验。
风险类事件在同强度下优先于利类事件（避雷优先）。
"""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

# 同一强度下，越靠前越优先（先写风险/立案类）
EVENT_RULES: List[Dict[str, Any]] = [
    {"type": "立案调查", "direction": "negative", "strength": 3,
     "keywords": ("立案", "立案调查", "立案侦查", "被调查", "涉嫌违法", "涉嫌犯罪")},
    {"type": "退市风险", "direction": "negative", "strength": 3,
     "keywords": ("退市", "终止上市", "暂停上市", "摘牌", "退市风险警示", "*ST", "风险警示")},
    {"type": "处罚违规", "direction": "negative", "strength": 3,
     "keywords": ("行政处罚", "处罚", "违规", "处以罚款", "监管措施", "纪律处分")},
    {"type": "问询监管", "direction": "negative", "strength": 2,
     "keywords": ("问询函", "关注函", "监管函", "监管问询", "年报问询")},
    {"type": "业绩预亏", "direction": "negative", "strength": 2,
     "keywords": ("预亏", "预减", "首亏", "续亏", "业绩下滑", "净利润下降", "由盈转亏", "业绩变脸")},
    {"type": "业绩预增", "direction": "positive", "strength": 2,
     "keywords": ("预增", "预盈", "扭亏", "业绩增长", "净利润增长", "业绩改善")},
    {"type": "商誉减值", "direction": "negative", "strength": 2,
     "keywords": ("商誉减值", "资产减值", "计提减值", "减值准备", "计提坏账")},
    {"type": "减持", "direction": "negative", "strength": 2,
     "keywords": ("减持", "清仓式减持", "拟减持", "减持计划")},
    {"type": "解禁", "direction": "negative", "strength": 2,
     "keywords": ("解禁", "限售股解禁", "限售解禁", "首发原股东限售")},
    {"type": "回购", "direction": "positive", "strength": 2,
     "keywords": ("回购", "股份回购", "拟回购", "回购股份")},
    {"type": "增持", "direction": "positive", "strength": 2,
     "keywords": ("增持", "拟增持", "员工持股计划", "控股股东增持")},
    {"type": "诉讼仲裁", "direction": "negative", "strength": 1,
     "keywords": ("诉讼", "仲裁", "起诉", "纠纷", "被执行")},
    {"type": "停牌复牌", "direction": "neutral", "strength": 1,
     "keywords": ("停牌", "复牌")},
    {"type": "重组收购", "direction": "positive", "strength": 2,
     "keywords": ("重大资产重组", "重组", "收购", "并购", "资产注入", "借壳")},
    {"type": "重大合同", "direction": "positive", "strength": 1,
     "keywords": ("中标", "重大合同", "签订合同", "大额订单", "签署战略合作")},
    {"type": "分红", "direction": "positive", "strength": 1,
     "keywords": ("分红", "派息", "送转", "利润分配", "转增股本")},
    {"type": "增发定增", "direction": "negative", "strength": 1,
     "keywords": ("定增", "增发", "配股", "发行股份", "可转债发行")},
    {"type": "股权激励", "direction": "positive", "strength": 1,
     "keywords": ("股权激励", "限制性股票", "期权激励", "股票期权")},
    {"type": "审计意见", "direction": "negative", "strength": 2,
     "keywords": ("保留意见", "无法表示意见", "否定意见", "非标审计", "带强调事项")},
    {"type": "股权质押", "direction": "negative", "strength": 1,
     "keywords": ("股权质押", "质押")},
    {"type": "董监高变动", "direction": "neutral", "strength": 1,
     "keywords": ("辞职", "离职", "董事长", "董监高", "高管变动", "总经理")},
]

_SOURCE_GRADE_A = ("cninfo", "announce", "ann_", "sse", "szse", "exchange", "巨潮", "上交所", "深交所", "交易所")
_SOURCE_GRADE_B = ("eastmoney", "sina", "cls", "财联社", "证券时报", "同花顺", "媒体", "快讯")


def classify(title: str, content: str = "") -> Dict[str, Any]:
    """规则分类：返回 {impact, impact_score, reasons, event_type, direction, strength, matched_types}。"""
    text = f"{title or ''} {content or ''}"
    matched: List[Tuple[int, Dict[str, Any]]] = []
    for idx, rule in enumerate(EVENT_RULES):
        hits = [kw for kw in rule["keywords"] if kw in text]
        if hits:
            matched.append((idx, {**rule, "hits": hits}))
    if not matched:
        return {"impact": "噪音", "impact_score": 0, "reasons": "", "event_type": "",
                "direction": "neutral", "strength": 0, "matched_types": []}
    # 强度高者优先；同强度按规则表顺序（风险类靠前）
    best_idx, best = max(matched, key=lambda pair: (pair[1]["strength"], -pair[0]))
    strength = int(best["strength"])
    tier = "重大" if strength >= 2 else ("一般" if strength >= 1 else "噪音")
    score = max(int(r["strength"]) for _, r in matched) * 2 + (len(matched) - 1)
    reasons: List[str] = []
    for _, r in matched:
        for h in r["hits"]:
            if h not in reasons:
                reasons.append(h)
    return {
        "impact": tier, "impact_score": int(score), "reasons": "、".join(reasons[:5]),
        "event_type": best["type"], "direction": best["direction"], "strength": strength,
        "matched_types": [r["type"] for _, r in matched],
    }


def source_grade(source: str) -> str:
    """源分级：A=权威公告（交易所/巨潮）；B=主流财经媒体；C=其它。"""
    s = str(source or "").lower()
    if any(k in s for k in _SOURCE_GRADE_A):
        return "A"
    if any(k in s for k in _SOURCE_GRADE_B):
        return "B"
    return "C"


def is_authoritative(source: str) -> bool:
    return source_grade(source) == "A"
