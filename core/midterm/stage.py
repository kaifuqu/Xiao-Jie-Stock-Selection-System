# -*- coding: utf-8 -*-
"""core/midterm/stage.py — 温斯坦阶段引擎（日线口径，纯函数 / 无记忆 / 可逐日回放）

借鉴 imdodd/AIStock4A 的 backend/engines/stage.py，按小杰「日线 + 无记忆 + 可回放」口径落地：
- 纯函数、无状态；计算第 i 个交易日时只读 closes[..i] 与 bench[..i]，**不使用任何未来数据**；
- 10 个细分态：S1 / S1末 / S1末临界 / S2标准 / S2发展 / S2回调 / S2突破 / S2尝试 / S3 / S4；
- 归并为 4 大阶段（Stage 1 筑底 / 2 上升 / 3 顶部 / 4 下跌）；
- `extract_transitions(min_hold)` 降噪；`confirmed_sub(n=3)` 需连续 n 日成立才认，防抖。

红线：只做阶段标注（环境/阶段标签），不参与任何下单/评分写入；异常一律降级为空。
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Sequence

SLOPE_UP = 0.3
SLOPE_FLAT = -0.3
DIST52_NEAR = -8.0
DEV_NEAR = -7.0
SLOPE_LOOKBACK = 25          # 5 周 ≈ 25 个交易日
YEAR_LINE = 250

S2_SET = ("S2标准", "S2发展", "S2回调", "S2突破", "S2尝试")
SUB_TO_STAGE = {
    "S2标准": 2, "S2发展": 2, "S2回调": 2, "S2突破": 2, "S2尝试": 2,
    "S1末": 1, "S1末临界": 1, "S1": 1,
    "S3": 3, "S4": 4,
}
STAGE_NAME = {1: "Stage 1 筑底", 2: "Stage 2 上升", 3: "Stage 3 顶部", 4: "Stage 4 下跌"}
POSITION_BAND = {
    1: "0%-20%（试仓）",
    2: "60%-100%（顺势）",
    3: "20%-40%（减仓）",
    4: "0%（清仓观望）",
}


def _sma(vals: Sequence[float], n: int, i: int) -> Optional[float]:
    if i + 1 < n:
        return None
    return sum(vals[i - n + 1:i + 1]) / n


def _atr(rows: Sequence[Mapping[str, Any]], n: int, i: int) -> Optional[float]:
    """真实波幅均值（仅供 pivot 计算止损用）。"""
    if i < 1 or i + 1 < n:
        return None
    trs = []
    for k in range(i - n + 1, i + 1):
        h, l, pc = rows[k]["high"], rows[k]["low"], rows[k - 1]["close"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    return sum(trs) / n


def compute_series(rows: Sequence[Mapping[str, Any]],
                   bench_by_date: Optional[Mapping[str, float]] = None,
                   keep: int = 260) -> List[Dict[str, Any]]:
    """rows：升序日 K [{date,open,high,low,close,volume}]（close 非空）。

    返回逐日指标列表（仅保留最后 keep 个交易日，供判定/图表）。
    """
    # 只保留 close 非空的行，避免脏数据把整条序列算崩
    rows = [r for r in rows if r.get("close") is not None]
    if not rows:
        return []
    dates = [str(r["date"]) for r in rows]
    closes = [float(r["close"]) for r in rows]
    vols = [float(r.get("volume") or 0.0) for r in rows]
    bench_by_date = bench_by_date or {}
    bench = [bench_by_date.get(d) for d in dates]

    out: List[Dict[str, Any]] = []
    for i in range(len(rows)):
        p = closes[i]
        ma30, ma60 = _sma(closes, 30, i), _sma(closes, 60, i)
        ma120, ma250 = _sma(closes, 120, i), _sma(closes, YEAR_LINE, i)
        if None in (ma30, ma60, ma120, ma250):
            continue
        ma250_prev = _sma(closes, YEAR_LINE, i - SLOPE_LOOKBACK)
        if ma250_prev is None or i < 60:
            continue
        slope_5w = (ma250 / ma250_prev - 1) * 100
        dev30 = (p / ma30 - 1) * 100
        dev60 = (p / ma60 - 1) * 100
        dev120 = (p / ma120 - 1) * 100
        dev250 = (p / ma250 - 1) * 100
        chg20 = (p / closes[i - 20] - 1) * 100
        chg60 = (p / closes[i - 60] - 1) * 100
        b0, b60 = bench[i], bench[i - 60]
        rs60 = (chg60 - (b60 and (b0 / b60 - 1) * 100)) if (b0 and b60) else 0.0
        hi52 = max(closes[max(0, i - 249):i + 1])
        dist52 = (p / hi52 - 1) * 100
        align = ma30 > ma60 > ma120 > ma250

        # ---- 判定树（与 AIStock4A 一致）----
        if p > ma250:
            if slope_5w > SLOPE_UP:
                if align and rs60 > 0:
                    sub = "S2标准"
                elif p >= ma30 and p >= ma60:
                    sub = "S2发展"
                else:
                    sub = "S2回调"
            elif slope_5w >= SLOPE_FLAT:
                if dist52 >= DIST52_NEAR and dev30 > 0 and dev60 > 0:
                    sub = "S2突破"
                elif dev30 < 0 and dev60 < 0:
                    sub = "S3"
                else:
                    sub = "S1末临界"
            else:
                if dev30 > 0 and dev60 > 0 and chg20 > 0:
                    sub = "S2尝试"
                else:
                    sub = "S3"
        else:
            if p > ma120:
                sub = "S1末" if (dev250 > DEV_NEAR and chg20 > 0) else "S1"
            else:
                sub = "S4"

        out.append(dict(
            date=dates[i], close=round(p, 2), volume=vols[i],
            ma30=round(ma30, 2), ma60=round(ma60, 2),
            ma120=round(ma120, 2), ma250=round(ma250, 2),
            slope_5w=round(slope_5w, 2), dev30=round(dev30, 1), dev60=round(dev60, 1),
            dev120=round(dev120, 1), dev250=round(dev250, 1),
            chg20=round(chg20, 2), chg60=round(chg60, 2), rs60=round(rs60, 1),
            dist52=round(dist52, 1), align=bool(align),
            sub=sub, stage=SUB_TO_STAGE[sub],
        ))
    return out[-keep:] if keep and keep > 0 else out


def extract_transitions(series: Sequence[Mapping[str, Any]], min_hold: int = 1) -> List[Dict[str, Any]]:
    """从逐日序列提取阶段切换事件（按细分态变化，含降噪）。

    min_hold：同一新状态至少连续出现 N 天才记为切换（1=原始逐日，3=确认口径）。
    """
    trans: List[Dict[str, Any]] = []
    prev: Optional[str] = None
    for idx, d in enumerate(series):
        cur = d["sub"]
        if cur == prev:
            continue
        if min_hold > 1:
            nxt = series[idx:idx + min_hold]
            if len(nxt) < min_hold or any(x["sub"] != cur for x in nxt):
                continue
        trans.append(dict(date=d["date"], frm=prev, to=cur,
                          frm_stage=SUB_TO_STAGE.get(prev) if prev else None,
                          to_stage=d.get("stage"), close=d.get("close")))
        prev = cur
    return trans


def confirmed_sub(series: Sequence[Mapping[str, Any]], n: int = 3) -> Optional[str]:
    """当前状态需连续 n 个交易日成立，否则回退到上一个稳定状态（防抖动）。"""
    if not series:
        return None
    cur = series[-1]["sub"]
    tail = series[-n:]
    if len(tail) == n and all(x["sub"] == cur for x in tail):
        return cur
    for d in reversed(series[:-1]):
        if d["sub"] != cur:
            return d["sub"]
    return cur


def s2_family(sub: Optional[str]) -> bool:
    """是否属于 S2 家族（可做多的上升阶段细分态）。"""
    return str(sub or "") in S2_SET


def stage_of_sub(sub: Optional[str]) -> Optional[int]:
    return SUB_TO_STAGE.get(str(sub or ""))


def stage_label(stage: Optional[int]) -> str:
    return STAGE_NAME.get(int(stage), "未知") if stage is not None else "未知"


def stage_summary(series: Sequence[Mapping[str, Any]], n: int = 3) -> Dict[str, Any]:
    """一次性给出「当前细分态 / 大阶段 / 阶段名 / 仓位带」。"""
    sub = confirmed_sub(series, n=n)
    stage = stage_of_sub(sub)
    return {
        "sub": sub,
        "stage": stage,
        "stage_name": stage_label(stage),
        "position_band": POSITION_BAND.get(stage, "未知"),
        "s2_family": s2_family(sub),
        "as_of": str(series[-1]["date"]) if series else None,
    }


__all__ = [
    "compute_series", "extract_transitions", "confirmed_sub", "s2_family",
    "stage_of_sub", "stage_label", "stage_summary",
    "S2_SET", "SUB_TO_STAGE", "STAGE_NAME", "POSITION_BAND",
]
