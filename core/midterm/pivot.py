# -*- coding: utf-8 -*-
"""core/midterm/pivot.py — 利弗莫尔关键点 + 六维质量分（A/B/C/D 分档）

借鉴 imdodd/AIStock4A 的 backend/engines/pivot.py：
- 关键点 `pivot` = 前 60 日最高收盘；
- 买点：`close > pivot` 且 `volume >= 1.3 × MA50(volume)` 且 `阶段 ∈ S2 家族`；
- 止损：`pivot − 1.5 × ATR20`；
- 卖点：`close < 前 60 日最低收盘` 且放量；
- 假突破：触发后 3 日内收盘重回关键点下方；
- 六维质量分（100）：收盘位置 20 + 量能 20 + 平台蓄势 20 + 热度 20 + 均线结构 10 + 风险扣分 10；
  分档：>=80 A档 | 65–79 B档 | 50–64 C档 | <50 不入列（D）。

红线：纯函数，仅做候选标注，不写库、不影响现有评分。
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .stage import S2_SET, _atr

LOOKBACK = 60
VOL_WIN = 50
VOL_K = 1.3
ATR_WIN = 20
ATR_STOP_K = 1.5
FALSE_BREAK_DAYS = 3


def pivot_high(rows: Sequence[Mapping[str, Any]], i: int) -> Optional[float]:
    if i < LOOKBACK:
        return None
    return max(float(r["close"]) for r in rows[i - LOOKBACK:i])


def pivot_low(rows: Sequence[Mapping[str, Any]], i: int) -> Optional[float]:
    if i < LOOKBACK:
        return None
    return min(float(r["close"]) for r in rows[i - LOOKBACK:i])


def vol_ma(vols: Sequence[float], i: int, n: int = VOL_WIN) -> Optional[float]:
    if i + 1 < n:
        return None
    return sum(vols[i - n + 1:i + 1]) / n


def _clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


def score_quality(rows: Sequence[Mapping[str, Any]], i: int,
                  series_i: Mapping[str, Any], volma: Optional[float]) -> Tuple[int, Dict[str, float]]:
    """六维质量分，返回 (score, detail)。"""
    r = rows[i]
    rng = max(float(r["high"]) - float(r["low"]), 1e-9)
    close_pos = _clamp((float(r["close"]) - float(r["low"])) / rng) * 20

    ratio = (float(r.get("volume") or 0.0) / volma) if volma else 1.0
    if ratio <= 1.0:
        vol_score = 0.0
    elif ratio <= 1.3:
        vol_score = (ratio - 1.0) / 0.3 * 10
    else:
        vol_score = 10 + _clamp((ratio - 1.3) / 0.7) * 10

    seg = rows[max(0, i - LOOKBACK):i]
    if not seg:
        return 0, {}
    avg_close = sum(float(x["close"]) for x in seg) / len(seg)
    amp = (max(float(x["high"]) for x in seg) - min(float(x["low"]) for x in seg)) / avg_close if avg_close else 1.0
    amp_score = _clamp((0.30 - amp) / 0.30) * 20
    ma60 = series_i.get("ma60")
    if ma60:
        flat_days = sum(1 for x in seg if abs(float(x["close"]) / float(ma60) - 1) <= 0.08)
        flat_score = (flat_days / len(seg)) * 20
    else:
        flat_score = 0.0
    base_score = amp_score * 0.6 + flat_score * 0.4

    prev_close = float(rows[i - 1]["close"]) if i >= 1 else float(r["close"])
    chg = (float(r["close"]) / prev_close - 1) * 100 if prev_close else 0.0
    heat_score = _clamp(chg / 5.0) * 10 + _clamp(float(series_i.get("rs60") or 0.0) / 15.0) * 10

    struct = 0.0
    if series_i.get("ma30") and series_i.get("ma60") and float(series_i["ma30"]) > float(series_i["ma60"]):
        struct += 4
    if series_i.get("ma60") and series_i.get("ma120") and float(series_i["ma60"]) > float(series_i["ma120"]):
        struct += 3
    if series_i.get("ma120") and float(r["close"]) > float(series_i["ma120"]):
        struct += 2
    if float(series_i.get("slope_5w") or 0.0) > 0:
        struct += 1

    atr = _atr(rows, ATR_WIN, i) or 0.0
    atr_ratio = atr / float(r["close"]) if r["close"] else 0.0
    dist52 = float(series_i.get("dist52") or 0.0)
    risk = 5 * (1 - min(abs(dist52), 40) / 40) + 5 * (1 - min(atr_ratio, 0.08) / 0.08)

    total = close_pos + vol_score + base_score + heat_score + struct + risk
    detail = dict(close_pos=round(close_pos, 1), vol=round(vol_score, 1),
                  base=round(base_score, 1), heat=round(heat_score, 1),
                  struct=round(struct, 1), risk=round(risk, 1))
    return int(round(total)), detail


def grade_of(score: Any) -> str:
    try:
        s = float(score)
    except (TypeError, ValueError):
        return "D"
    if s >= 80:
        return "A"
    if s >= 65:
        return "B"
    if s >= 50:
        return "C"
    return "D"


def scan(rows: Sequence[Mapping[str, Any]], series: Sequence[Mapping[str, Any]],
         rs60_map: Optional[Mapping[str, float]] = None) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """返回 (pivots, signals)。signals 含 type=buy/sell。

    series 与 rows 尾部对齐（compute_series 只保留最后 keep 根）。
    """
    if not rows or not series:
        return [], []
    vols = [float(r.get("volume") or 0.0) for r in rows]
    off = len(rows) - len(series)
    pivots: List[Dict[str, Any]] = []
    signals: List[Dict[str, Any]] = []
    prev_hit = False
    prev_break = False

    for i in range(len(rows)):
        ph, pl = pivot_high(rows, i), pivot_low(rows, i)
        if ph is None:
            continue
        si = i - off
        if si < 0 or si >= len(series):
            continue
        s = series[si]
        volma = vol_ma(vols, i)
        if not volma:
            continue

        close = float(rows[i]["close"])
        vol = float(rows[i].get("volume") or 0.0)
        hit = close > ph and vol >= VOL_K * volma
        brk = close < pl and vol >= VOL_K * volma

        if hit and not prev_hit and s.get("sub") in S2_SET:
            score, detail = score_quality(rows, i, s, volma)
            atr = _atr(rows, ATR_WIN, i) or 0.0
            status = "confirmed"
            for k in range(1, FALSE_BREAK_DAYS + 1):
                if i + k < len(rows) and float(rows[i + k]["close"]) < ph:
                    status = "false_break"
                    break
            signals.append(dict(
                type="buy", date=str(rows[i]["date"]), pivot=round(ph, 2),
                price=round(close, 2), sub=s.get("sub"), stage=s.get("stage"),
                vol_ratio=round(vol / volma, 2),
                quality=score, grade=grade_of(score), detail=detail,
                atr20=round(atr, 3), stop=round(ph - ATR_STOP_K * atr, 2),
                status=status,
            ))
            pivots.append(dict(date=str(rows[i]["date"]), price=round(ph, 2), kind="high60",
                               atr20=round(atr, 3), stop=round(ph - ATR_STOP_K * atr, 2)))

        if brk and not prev_break:
            atr = _atr(rows, ATR_WIN, i) or 0.0
            signals.append(dict(
                type="sell", date=str(rows[i]["date"]), pivot=round(pl, 2),
                price=round(close, 2), sub=s.get("sub"), stage=s.get("stage"),
                vol_ratio=round(vol / volma, 2),
                quality=0, grade="-", detail={},
                atr20=round(atr, 3), stop=None, status="confirmed",
            ))
            pivots.append(dict(date=str(rows[i]["date"]), price=round(pl, 2), kind="low60",
                               atr20=round(atr, 3), stop=None))

        prev_hit, prev_break = hit, brk

    return pivots, signals


__all__ = [
    "pivot_high", "pivot_low", "vol_ma", "score_quality", "grade_of", "scan",
    "LOOKBACK", "VOL_WIN", "VOL_K", "ATR_WIN", "ATR_STOP_K", "FALSE_BREAK_DAYS",
]
