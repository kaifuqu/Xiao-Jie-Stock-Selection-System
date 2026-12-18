# -*- coding: utf-8 -*-
"""core/midterm/anomaly.py — 量能异动扫描（含「高位放量滞涨」风险标签）

借鉴 imdodd/AIStock4A 的 backend/screener.py 口径：
  量比 >= 2 为前提（当日总量 / 前 5 日均量）：
    - 放量上攻     量比>=2 且 涨幅 >= 3%
    - 放量下跌     量比>=2 且 涨幅 <= -3%
    - 高位放量滞涨 量比>=2 且 |涨幅| < 1.5% 且 距52周高 >= -10%
  附加标签：涨停（10cm>=9.7 / 20cm>=19.7）、ST。

明确纪律：**异动 ≠ 可以买入**（很多异动是诱多陷阱）。本模块只做「情绪/风险观测」，
输出只进 P6 的「风险提示」列，绝不作为买入依据。

红线：纯函数，只读日线，不写库、不下单。
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Sequence

VR_MIN = 2.0


def _mean(vals: Sequence[float]) -> Optional[float]:
    vals = [float(v) for v in vals if v is not None]
    if not vals:
        return None
    return sum(vals) / len(vals)


def classify_anomaly(rows: Sequence[Mapping[str, Any]], name: Optional[str] = None,
                     code: Optional[str] = None, vr_min: float = VR_MIN) -> Dict[str, Any]:
    """对最后一根日线做量能异动分类，返回结构化结果（不做任何买卖建议）。

    返回：
      {is_anomaly, tag, extra, vol_ratio, chg_pct, dist52_pct, note}
    """
    out: Dict[str, Any] = {
        "is_anomaly": False, "tag": None, "extra": [],
        "vol_ratio": None, "chg_pct": None, "dist52_pct": None,
        "note": "量能异动只作情绪/风险观测，不构成买入依据。",
    }
    try:
        rows = [r for r in rows if r.get("close") is not None]
        if len(rows) < 2:
            return out
        vol = float(rows[-1].get("volume") or 0.0)
        avg5 = _mean([float(r.get("volume") or 0.0) for r in rows[-6:-1]]) if len(rows) >= 7 else None
        vr = (vol / avg5) if (avg5 and avg5 > 0) else None
        prev_close = float(rows[-2]["close"])
        chg = (float(rows[-1]["close"]) / prev_close - 1) * 100 if prev_close else None
        hi = max(float(r["close"]) for r in rows[-250:])
        dist52 = (float(rows[-1]["close"]) / hi - 1) * 100 if hi else None

        out["vol_ratio"] = round(vr, 2) if vr is not None else None
        out["chg_pct"] = round(chg, 2) if chg is not None else None
        out["dist52_pct"] = round(dist52, 2) if dist52 is not None else None

        if vr is None or chg is None or vr < float(vr_min):
            return out

        tag: Optional[str] = None
        if chg >= 3:
            tag = "放量上攻"
        elif chg <= -3:
            tag = "放量下跌"
        elif abs(chg) < 1.5 and dist52 is not None and dist52 >= -10:
            tag = "高位放量滞涨"
        if tag is None:
            return out

        extra: List[str] = []
        c = str(code or "").lower()
        is_20cm = c.startswith(("688", "300", "sh68", "sz30"))
        if (chg >= 19.7 and is_20cm) or (chg >= 9.7 and not is_20cm):
            extra.append("涨停")
        if name and "ST" in str(name).upper():
            extra.append("ST")

        out.update({"is_anomaly": True, "tag": tag, "extra": extra})
        return out
    except Exception:  # noqa: BLE001
        return out


__all__ = ["classify_anomaly", "VR_MIN"]
