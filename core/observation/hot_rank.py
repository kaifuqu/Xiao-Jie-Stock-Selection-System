# -*- coding: utf-8 -*-
"""多平台热榜特征：只产出辅助特征，永远是 feature_only / 非交易信号。"""
from __future__ import annotations

from typing import Any, Dict, List


def build_hot_features(records: List[Dict[str, Any]], *, as_of: str = "") -> Dict[str, Any]:
    """records: {platform, code, name, rank, source_time?, fetched_at?, pct_chg?, amount?}"""
    by_code: Dict[str, Dict[str, Any]] = {}
    platforms = set()
    for r in records or []:
        if not isinstance(r, dict):
            continue
        code = str(r.get("code") or r.get("ts_code") or "").strip()
        if not code:
            continue
        platform = str(r.get("platform") or "unknown")
        platforms.add(platform)
        try:
            rank = int(r.get("rank") or 0)
        except Exception:
            rank = 0
        item = by_code.setdefault(code, {"code": code, "name": str(r.get("name") or ""),
                                         "platforms": {}, "ranks": [], "rank_changes": []})
        item["platforms"][platform] = rank
        if rank > 0:
            item["ranks"].append(rank)
        prev = r.get("prev_rank")
        if prev is not None and rank > 0:
            try:
                item["rank_changes"].append(int(prev) - rank)
            except Exception:
                pass
        for fld in ("pct_chg", "turnover_rate", "amount"):
            if r.get(fld) is not None:
                item[fld] = r.get(fld)
    out = []
    for code, x in by_code.items():
        ranks = x.pop("ranks")
        changes = x.pop("rank_changes")
        n = len(x["platforms"])
        avg = sum(ranks) / len(ranks) if ranks else None
        spread = (max(ranks) - min(ranks)) if len(ranks) >= 2 else 0
        x.update({
            "platform_count": n,
            "avg_rank": round(avg, 2) if avg is not None else None,
            "consensus_score": round(n * (1.0 + 1.0 / (avg or 100.0)), 4),
            "platform_divergence": int(spread),
            "heat_change": sum(changes) / len(changes) if changes else 0.0,
            "feature_only": True,
            "tradable_signal": False,
            "note": "注意力/流动性代理，只能作辅助特征；不得绕过红牌/风控/估值",
        })
        out.append(x)
    out.sort(key=lambda z: (-z["platform_count"], -(z["avg_rank"] or 999)))
    return {"schema": "hot_rank_features.v1", "as_of": str(as_of or ""),
            "platforms": sorted(platforms), "count": len(out), "items": out,
            "feature_only": True, "tradable_signal": False}
