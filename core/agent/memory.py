# -*- coding: utf-8 -*-
"""core.agent.memory — 案例记忆 / 相似形态检索（P1）

把历史「决策 + 结果」沉淀为可检索的经验库：
- 每条案例存一组数值特征（综合分/涨幅/量比/主线分/板块强度等）+ 结果（hit、ret_pct、action、strategy、regime）；
- 决策时用当前特征去检索"最相似的 K 条历史案例"，得到同类形态的历史胜率/平均收益，
  把"凭空推理"变成"类比推理"（跨战法、跨 regime 的相似形态）。
- 纯标准库实现（无 numpy / 无向量库依赖），余弦相似度，JSONL 落盘 data/runtime/agent/case_memory.jsonl。

红线：只读研究层，只写 data/runtime/agent/，绝不写主库。
"""
from __future__ import annotations

import json
import math
import os
from datetime import datetime, timedelta, timezone

BJ_TZ = timezone(timedelta(hours=8))
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
AGENT_DIR = os.path.join(_ROOT, "data", "runtime", "agent")
MEMORY_PATH = os.path.join(AGENT_DIR, "case_memory.jsonl")

# 默认特征键（从决策体的 extra 或顶层数值字段提取）
DEFAULT_FEATURE_KEYS = (
    "score", "pct_chg", "volume_ratio", "mainline_score",
    "sector_strength", "t1_win_rate_pct", "t1_avg_ret_pct",
)


def _bj_now() -> str:
    return datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _num(v):
    try:
        f = float(v)
        if math.isnan(f) or math.isinf(f):
            return None
        return f
    except (TypeError, ValueError):
        return None


def extract_features(decision: dict, keys=DEFAULT_FEATURE_KEYS) -> dict:
    """从决策体抽取数值特征（优先 extra，其次顶层；缺的跳过）。"""
    if not isinstance(decision, dict):
        return {}
    out = {}
    extra = decision.get("extra") if isinstance(decision.get("extra"), dict) else {}
    for k in keys:
        v = _num(extra.get(k))
        if v is None:
            v = _num(decision.get(k))
        if v is not None:
            out[k] = v
    return out


def _normalize(vec: dict, keys) -> list:
    """按固定 key 顺序抽成列表（缺的填 0.0）。"""
    return [float(vec.get(k, 0.0)) for k in keys]


def _cosine(a: list, b: list) -> float:
    if not a or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


def load_cases(limit: int = 5000) -> list:
    """读全部案例（坏行跳过），最多返回最近 limit 条。"""
    if not os.path.exists(MEMORY_PATH):
        return []
    out = []
    try:
        with open(MEMORY_PATH, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        return []
    return out[-limit:] if limit and limit > 0 else out


def clear_cases() -> None:
    """清空案例库（测试/重置用）。"""
    try:
        if os.path.exists(MEMORY_PATH):
            os.remove(MEMORY_PATH)
    except OSError:
        pass


def add_case(decision: dict, outcome: dict, *, keys=DEFAULT_FEATURE_KEYS) -> dict:
    """把一条「决策+结果」加入案例库。返回写入的行。"""
    feats = extract_features(decision, keys)
    row = {
        "ts": _bj_now(),
        "code": str(decision.get("code") or ""),
        "strategy": str(decision.get("strategy") or ""),
        "regime": str(decision.get("regime") or ""),
        "action": str(decision.get("action") or ""),
        "features": feats,
        "hit": outcome.get("hit") if isinstance(outcome, dict) else None,
        "ret_pct": outcome.get("ret_pct") if isinstance(outcome, dict) else None,
    }
    try:
        os.makedirs(AGENT_DIR, exist_ok=True)
        with open(MEMORY_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
    except Exception:
        pass
    return row


def similar_cases(query_features: dict, k: int = 5, *, keys=DEFAULT_FEATURE_KEYS,
                  cases: list = None) -> list:
    """检索与 query_features 最相似的 K 条历史案例（余弦相似度，按相似度降序）。

    返回 [{similarity, case...}]，每条附上 similarity。
    """
    if not isinstance(query_features, dict) or not query_features:
        return []
    q = _normalize(query_features, keys)
    pool = cases if isinstance(cases, list) else load_cases()
    scored = []
    for c in pool:
        if not isinstance(c, dict):
            continue
        feats = c.get("features") if isinstance(c.get("features"), dict) else {}
        if not feats:
            continue
        sim = _cosine(q, _normalize(feats, keys))
        if sim > 0:
            item = dict(c)
            item["similarity"] = round(sim, 4)
            scored.append(item)
    scored.sort(key=lambda x: x["similarity"], reverse=True)
    return scored[: max(1, int(k))]


def summarize_cases(cases: list) -> dict:
    """对一组相似案例做统计：样本数、胜率、平均收益（用于给决策者做"类比参考"）。"""
    if not cases:
        return {"n": 0, "win_rate_pct": None, "avg_ret_pct": None, "note": "无相似历史案例"}
    n = 0
    hit = 0
    ret_sum = 0.0
    ret_n = 0
    for c in cases:
        if not isinstance(c, dict):
            continue
        n += 1
        if c.get("hit"):
            hit += 1
        r = _num(c.get("ret_pct"))
        if r is not None:
            ret_sum += r
            ret_n += 1
    return {
        "n": n,
        "win_rate_pct": round(hit / n * 100, 1) if n else None,
        "avg_ret_pct": round(ret_sum / ret_n, 2) if ret_n else None,
        "note": "相似历史形态的平均表现（仅供参考，不构成交易建议）",
    }


def memory_retrieval(query_decision: dict, k: int = 5) -> dict:
    """一站式：抽取 query 特征 → 检索相似案例 → 统计。返回 {features, cases, summary}。"""
    keys = DEFAULT_FEATURE_KEYS
    feats = extract_features(query_decision, keys)
    cases = similar_cases(feats, k, keys=keys)
    return {"features": feats, "cases": cases, "summary": summarize_cases(cases)}


__all__ = [
    "MEMORY_PATH", "DEFAULT_FEATURE_KEYS", "extract_features",
    "load_cases", "clear_cases", "add_case", "similar_cases",
    "summarize_cases", "memory_retrieval",
]
