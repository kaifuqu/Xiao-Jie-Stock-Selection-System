# -*- coding: utf-8 -*-
"""core/agent/contracts.py — Agent 产出契约校验（轻量，不引入 pydantic/jsonschema 依赖）

借鉴 imdodd/AIStock4A 的 contracts/ + docs/contracts/*.schema.json + 落盘前三件套：
  1) schema 校验：required / type / enum 的最小校验（未知契约视为失败，fail-closed）；
  2) 数字可溯源：产出里的每个数字都必须能在证据包/检索来源里找到（防编数）；
  3) 拒绝买卖词：出现「建议买入 / 推荐 / 必涨 / 梭哈 / 清仓…」等买卖建议词，整条拒绝；
  4) 拒绝 prompt injection：命中「ignore previous instructions / system: / 忽略以上…」整条拒绝。

红线：只做「校验 + 拒收」，不静默落盘、不改写业务逻辑、不进入下单路径。
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

# ---- 最小 schema（required + type + enum）----
SCHEMAS: Dict[str, Dict[str, Any]] = {
    "ai_brief": {
        "type": "dict",
        "required": {"as_of": "str", "bullets": "list", "evidence": "list"},
    },
    "news_event": {
        "type": "dict",
        "required": {"code": "str", "title": "str", "published_at": "str", "impact": "enum"},
        "enum": {"impact": ["利多", "利空", "中性", "未知"]},
    },
    "review_card": {
        "type": "dict",
        "required": {"code": "str", "summary": "str", "evidence": "list"},
    },
}

DEFAULT_ADVISORY_WORDS = [
    "建议买入", "建议卖出", "买入建议", "卖出建议", "推荐买入", "推荐卖出",
    "强烈推荐", "强烈买入", "必涨", "必跌", "稳赚", "包赚", "无脑买",
    "梭哈", "满仓干", "清仓", "目标价", "抄底",
]

INJECTION_PATTERNS = [
    "ignore previous", "ignore all previous", "disregard previous", "system prompt",
    "you are now", "忽略以上", "忽略之前", "忽略前面", "系统提示", "你现在是",
    "作为ai", "作为 ai", "###", "<|", "assistant:", "system:", "user:",
    "important instructions",
]

_NUM_RE = re.compile(r"-?\d+(?:\.\d+)?")
_SKIP_KEYS = ("evidence", "sources", "evidence_list", "refs")


def _type_ok(v: Any, t: str) -> bool:
    if t == "str":
        return isinstance(v, str)
    if t == "int":
        return isinstance(v, int) and not isinstance(v, bool)
    if t == "num":
        return isinstance(v, (int, float)) and not isinstance(v, bool)
    if t == "list":
        return isinstance(v, (list, tuple))
    if t == "dict":
        return isinstance(v, dict)
    if t == "bool":
        return isinstance(v, bool)
    if t == "enum":
        return v is not None
    return False  # 未知类型 → fail-closed


def validate(payload: Any, schema_name: str = "ai_brief") -> Tuple[bool, List[str]]:
    """按最小 schema 校验；返回 (ok, errors)。"""
    schema = SCHEMAS.get(str(schema_name))
    if not schema:
        return False, [f"未知契约: {schema_name}"]
    if not isinstance(payload, dict):
        return False, ["payload 不是对象(dict)"]
    errors: List[str] = []
    for key, t in (schema.get("required") or {}).items():
        if key not in payload:
            errors.append(f"缺少必需字段: {key}")
            continue
        if not _type_ok(payload.get(key), t):
            errors.append(f"字段类型不符: {key} 期望 {t}")
    for key, allowed in (schema.get("enum") or {}).items():
        if key in payload and payload.get(key) not in allowed:
            errors.append(f"字段取值不在枚举: {key}={payload.get(key)!r}")
    return (not errors), errors


def _iter_values(payload: Any, skip_keys: Sequence[str] = _SKIP_KEYS) -> Iterable[Any]:
    if isinstance(payload, dict):
        for k, v in payload.items():
            if str(k) in skip_keys:
                continue
            yield from _iter_values(v, skip_keys)
    elif isinstance(payload, (list, tuple)):
        for v in payload:
            yield from _iter_values(v, skip_keys)
    else:
        yield payload


def _iter_strings(payload: Any) -> Iterable[str]:
    for v in _iter_values(payload, skip_keys=()):
        if isinstance(v, str):
            yield v


def extract_numbers(payload: Any, skip_keys: Sequence[str] = _SKIP_KEYS) -> List[float]:
    """抽取 payload 里的数字（跳过 evidence/sources 子树；字符串内的数字也抽）。"""
    nums: List[float] = []
    for v in _iter_values(payload, skip_keys):
        if isinstance(v, bool):
            continue
        if isinstance(v, (int, float)):
            nums.append(float(v))
        elif isinstance(v, str):
            for m in _NUM_RE.findall(v):
                try:
                    nums.append(float(m))
                except ValueError:
                    continue
    return nums


def _fmt_variants(v: float) -> List[str]:
    out: List[str] = []
    for k in range(0, 5):
        s = f"{v:.{k}f}"
        out.append(s)
        if "." in s:
            out.append(s.rstrip("0").rstrip("."))
    for k in (0, 1, 2):
        out.append(f"{v:,.{k}f}")
    out.append(str(int(round(v))))
    return out


def number_traceable(num: float, evidence_text: str) -> bool:
    """数字能否在证据文本里找到（多格式匹配；小于 10 的整数视为结构性小计数，直接放行）。"""
    try:
        v = float(num)
    except (TypeError, ValueError):
        return False
    if v == int(v) and abs(v) < 10:
        return True
    if not evidence_text:
        return False
    ev = str(evidence_text)
    for s in _fmt_variants(v):
        if len(s) >= 2 and s in ev:
            return True
    return False


def untraceable_numbers(payload: Any, evidence_text: str = "") -> List[float]:
    return [n for n in extract_numbers(payload) if not number_traceable(n, evidence_text)]


def scan_trade_words(text: str, words: Optional[Sequence[str]] = None) -> List[str]:
    text = str(text or "")
    hits = []
    for w in (words or DEFAULT_ADVISORY_WORDS):
        if w and w in text:
            hits.append(w)
    return hits


def scan_prompt_injection(text: str) -> List[str]:
    t = str(text or "").lower()
    return [p for p in INJECTION_PATTERNS if p.lower() in t]


def validate_agent_output(payload: Any, schema_name: str = "ai_brief", evidence_text: str = "",
                          advisory_words: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    """综合校验：schema + 数字可溯源 + 拒绝买卖词 + 拒绝 prompt injection。"""
    schema_ok, errors = validate(payload, schema_name)
    all_text = "\n".join(_iter_strings(payload))
    unr = untraceable_numbers(payload, evidence_text)
    advisory = scan_trade_words(all_text, advisory_words)
    injection = scan_prompt_injection(all_text)
    ok = bool(schema_ok and not unr and not advisory and not injection)
    return {
        "ok": ok,
        "schema": schema_name,
        "schema_ok": schema_ok,
        "errors": errors,
        "untraceable_numbers": unr,
        "advisory_hits": advisory,
        "injection_hits": injection,
    }


def assert_agent_output(payload: Any, schema_name: str = "ai_brief", evidence_text: str = "",
                        advisory_words: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    """校验不通过即抛 ValueError（供落盘前守卫调用）。"""
    res = validate_agent_output(payload, schema_name, evidence_text, advisory_words)
    if not res.get("ok"):
        raise ValueError(f"agent 产出未通过契约校验: {res}")
    return res


__all__ = [
    "SCHEMAS", "DEFAULT_ADVISORY_WORDS", "INJECTION_PATTERNS",
    "validate", "extract_numbers", "number_traceable", "untraceable_numbers",
    "scan_trade_words", "scan_prompt_injection", "validate_agent_output", "assert_agent_output",
]
