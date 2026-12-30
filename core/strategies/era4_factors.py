# -*- coding: utf-8 -*-
"""core/strategies/era4_factors.py — ERA4 预期收益因子层（P1/P3/P4/P5 共用）

【依据】
本机 2026-03-25~2026-12-28 日线（292234 行 / 188 交易日）+ 1270 行 p1_cache 实证：
  · p1_score 与未来 5 日扣费收益 IC = -0.138（高分档 -1.57% vs <50 档 -0.67%）；
  · 正 IC：52 周高点距离 +0.038、筹码集中度 +0.022、温和当日涨幅 +0.016、
    主力净流入占比 +0.016、MACD 柱 +0.020、股息率 +0.020；
  · 负 IC：ret60 -0.150、ret20 -0.077、MA20 斜率 -0.067、ATR% -0.051、
    换手 -0.023、fund_memory_score -0.066。
公开研究锚点：Jegadeesh(1989) 短期反转、De Bondt&Thaler(1985)、
George&Hwang(2004) 52 周高点、Blitz&van Vliet(2007) 低波动、
Bali 等(2010) MAX 彩票过滤、AQR Hurst 等(2017) 趋势、
Barroso&Santa-Clara(2015) 动量崩溃、Harvey 等(2016) 多重检验 t>3。

【红线】
纯函数、零副作用，只读当前及历史行情；不写库、不改任何配置、不产生新交易行为。
"""
from __future__ import annotations

from typing import Any, Dict, Optional

import numpy as np
import pandas as pd


def _f(v: Any, default: float = 0.0) -> float:
    try:
        x = float(v)
        if x != x or x in (float("inf"), float("-inf")):
            return default
        return x
    except (TypeError, ValueError):
        return default


def era4_factors(df: Optional[pd.DataFrame], y: Any = None, rt: Optional[Dict[str, Any]] = None) -> Dict[str, float]:
    """从尾部日线 df（最后一行 = 当前日）+ rt 现价快照计算 ERA4 因子字典。

    所有字段单位与 daily_data 保持一致：
      pct_chg / ret5 / ret20 / ret60 / dist52w / atr_pct / maxret20 / vol20 / dv_ratio 均为百分数点；
      main_amount / main3 为元；main_ratio / main3_ratio 为主力净流入占流通市值(万分比)。
    """
    rt = rt or {}
    out: Dict[str, float] = {}
    if y is None and df is not None and len(df):
        y = df.iloc[-1]
    if y is None:
        return out

    def g(key: str, default: float = 0.0) -> float:
        v = rt.get(key)
        if v is None:
            try:
                v = y.get(key, default)
            except Exception:
                v = default
        return _f(v, default)

    close = g("price") or g("close")
    if close <= 0:
        close = g("close")
    out.update({
        "close": close,
        "pre_close": g("pre_close"),
        "ma5": g("ma5"), "ma10": g("ma10"), "ma20": g("ma20"),
        "ma60": g("ma60"), "ma120": g("ma120"), "ma250": g("ma250"),
        "macd_hist": g("macd_hist"), "rsi_14": g("rsi_14"),
        "atr_pct": g("atr_pct"), "vol_ratio": g("vol_ratio"),
        "turnover_rate_f": g("turnover_rate_f"),
        "winner_rate": g("winner_rate"), "cyq_concentration": g("cyq_concentration"),
        "pe_ttm": g("pe_ttm"), "pb": g("pb"), "dv_ratio": g("dv_ratio"),
        "circ_mv": g("circ_mv"),
        "net_main_amount": g("net_main_amount"),
        "pct_chg": g("pct_chg"),
    })

    if df is None or len(df) < 2:
        return out

    c = df["close"].astype(float)
    h = df["high"].astype(float) if "high" in df.columns else c
    p = df["pct_chg"].astype(float) if "pct_chg" in df.columns else c.pct_change() * 100.0
    nm = df["net_main_amount"].astype(float) if "net_main_amount" in df.columns else pd.Series(0.0, index=df.index)

    base = float(c.iloc[-1]) if close <= 0 else close
    out["close"] = base
    out["dist52w"] = (base / float(h.tail(250).max()) - 1.0) * 100.0 if float(h.tail(250).max()) > 0 else 0.0
    out["ret5"] = (base / float(c.iloc[-6]) - 1.0) * 100.0 if len(c) >= 6 and float(c.iloc[-6]) > 0 else 0.0
    out["ret20"] = (base / float(c.iloc[-21]) - 1.0) * 100.0 if len(c) >= 21 and float(c.iloc[-21]) > 0 else 0.0
    out["ret60"] = (base / float(c.iloc[-61]) - 1.0) * 100.0 if len(c) >= 61 and float(c.iloc[-61]) > 0 else 0.0
    p20 = p.tail(20).dropna()
    out["maxret20"] = float(p20.max()) if len(p20) else 0.0
    out["vol20"] = float(p20.std(ddof=1)) if len(p20) >= 2 else 0.0
    out["main3"] = float(nm.tail(3).sum())
    cmv = out["circ_mv"]
    if cmv > 0:
        out["main_ratio"] = out["net_main_amount"] / cmv * 10000.0
        out["main3_ratio"] = out["main3"] / cmv * 10000.0
    else:
        out["main_ratio"] = out["main3_ratio"] = 0.0
    return out


def _tilt_cfg() -> Dict[str, float]:
    try:
        import yaml
        from pathlib import Path
        root = Path(__file__).resolve().parents[2]
        cfg = yaml.safe_load((root / "config.yaml").read_text(encoding="utf-8")) or {}
        t = ((cfg.get("strategies") or {}).get("expected_return_tilt")) or {}
        return {k: float(v) for k, v in t.items() if isinstance(v, (int, float))}
    except Exception:
        return {}


_TILT_DEFAULTS: Dict[str, float] = {
    "dist52w_near_bonus": 2.0, "chip_concentration_bonus": 1.5,
    "low_atr_bonus": 1.5, "dividend_bonus": 1.0, "main_inflow_bonus": 1.0,
    "ret20_overheat_penalty": 2.5, "ret60_overheat_penalty": 3.0,
    "atr_high_penalty": 2.0, "max20_lottery_penalty": 1.5,
}


def expected_return_tilt(f: Dict[str, float]) -> float:
    """返回 ERA4 预期收益倾斜分（正=加分，负=扣分；量级约 -10 ~ +8）。"""
    if not f:
        return 0.0
    w = _TILT_DEFAULTS
    try:
        w = dict(_TILT_DEFAULTS)
        w.update(_tilt_cfg())
    except Exception:
        pass
    s = 0.0
    d52 = f.get("dist52w", -99.0)
    if -3.0 <= d52 <= 0.5:
        s += w["dist52w_near_bonus"]
    if f.get("cyq_concentration", 0.0) >= 65.0:
        s += w["chip_concentration_bonus"]
    if 0.0 < f.get("atr_pct", 99.0) <= 3.5:
        s += w["low_atr_bonus"]
    if f.get("dv_ratio", 0.0) > 0.5:
        s += w["dividend_bonus"]
    if f.get("net_main_amount", 0.0) > 0:
        s += w["main_inflow_bonus"]
    if f.get("ret20", 0.0) > 20.0:
        s -= w["ret20_overheat_penalty"]
    if f.get("ret60", 0.0) > 40.0:
        s -= w["ret60_overheat_penalty"]
    if f.get("atr_pct", 0.0) > 8.0:
        s -= w["atr_high_penalty"]
    if f.get("maxret20", 0.0) > 9.0:
        s -= w["max20_lottery_penalty"]
    return round(s, 3)


__all__ = ["era4_factors", "expected_return_tilt"]
