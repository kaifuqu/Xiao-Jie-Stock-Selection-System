"""core.agent.event_extraction — 结构化事件抽取 + 输出 schema 校验（规则 + LLM 输出守卫）。

LLM 抽取必须过本模块的 ``validate_extraction`` / ``parse_llm_extraction``：
字段齐、枚举合法、strength∈[0,3]、confidence∈[0,1]、ts_code 格式正确；解析失败一律拒绝（不猜）。
规则抽取先跑，LLM 只对规则未命中或长文补充。
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Tuple

from core.agent import event_ontology

DIRECTIONS = ("positive", "negative", "neutral", "unknown")
REQUIRED_FIELDS = ("event_type", "direction", "strength", "source", "event_time")
_CODE_RE = re.compile(r"(?<!\d)([03689]\d{5})(?!\d)")
_TS_RE = re.compile(r"^\d{6}(\.(SH|SZ|BJ))?$")


def extract_codes(text: str) -> List[str]:
    out: List[str] = []
    for c in _CODE_RE.findall(str(text or "")):
        if c not in out:
            out.append(c)
    return out


def to_ts_code(code: str) -> str:
    c = str(code or "").strip().split(".")[0]
    if not (len(c) == 6 and c.isdigit()):
        return str(code or "")
    if c.startswith(("6", "9")):
        return c + ".SH"
    if c.startswith(("0", "3")):
        return c + ".SZ"
    return c + ".BJ"


def extract_rule_based(title: str, content: str = "", *, source: str = "", ts_code: str = "",
                       event_time: str = "") -> Dict[str, Any]:
    cls = event_ontology.classify(title, content)
    codes = extract_codes(f"{title or ''} {content or ''}")
    tc = ts_code or (to_ts_code(codes[0]) if codes else "")
    strength = int(cls.get("strength") or 0)
    conf = 0.85 if strength >= 2 else (0.6 if strength == 1 else 0.0)
    return {
        "ts_code": tc,
        "event_type": cls.get("event_type") or "",
        "direction": cls.get("direction") or "unknown",
        "strength": strength,
        "impact": cls.get("impact") or "噪音",
        "reasons": cls.get("reasons") or "",
        "confidence": conf,
        "source": str(source or ""),
        "source_grade": event_ontology.source_grade(source),
        "event_time": str(event_time or ""),
        "title": str(title or "")[:200],
        "codes": codes,
        "extracted_by": "rule",
    }


def validate_extraction(obj: Any) -> Tuple[bool, List[str]]:
    errors: List[str] = []
    if not isinstance(obj, dict):
        return False, ["不是 JSON 对象"]
    for f in REQUIRED_FIELDS:
        if obj.get(f) in (None, ""):
            errors.append(f"缺字段: {f}")
    d = str(obj.get("direction") or "").lower()
    if d not in DIRECTIONS:
        errors.append(f"direction 非法: {d}")
    try:
        st = int(obj.get("strength"))
        if st < 0 or st > 3:
            errors.append(f"strength 越界: {st}")
    except (TypeError, ValueError):
        errors.append("strength 非整数")
    cf = obj.get("confidence")
    if cf is not None:
        try:
            cfv = float(cf)
            if cfv < 0.0 or cfv > 1.0:
                errors.append(f"confidence 越界: {cfv}")
        except (TypeError, ValueError):
            errors.append("confidence 非数值")
    tc = str(obj.get("ts_code") or "")
    if tc and not _TS_RE.match(tc):
        errors.append(f"ts_code 格式异常: {tc}")
    return (not errors), errors


def parse_llm_extraction(raw_text: str) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """从 LLM 文本里取第一个 JSON 对象并校验；解析/校验失败返回 (None 或 obj, errors)。"""
    text = str(raw_text or "").strip()
    if not text:
        return None, ["空输出"]
    candidates = [text]
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if m and m.group(0) != text:
        candidates.append(m.group(0))
    obj = None
    last_err = "无法解析 JSON"
    for cand in candidates:
        try:
            v = json.loads(cand)
            if isinstance(v, dict):
                obj = v
                break
        except ValueError as e:
            last_err = f"JSON 解析失败: {e}"
    if obj is None:
        return None, [last_err]
    ok, errs = validate_extraction(obj)
    if not ok:
        return obj, errs
    return obj, []
