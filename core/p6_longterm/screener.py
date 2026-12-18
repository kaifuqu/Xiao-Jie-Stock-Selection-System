# -*- coding: utf-8 -*-
"""core/p6_longterm/screener.py — P6 中长期低换手池：4 个子池纯函数选股器

纯函数层（不读库/不写库/不读配置文件），输入一个「截面 DataFrame」（每个 ts_code 一行，
列取自 daily_data 的预计算列），输出各子池候选列表。可 golden 单测。

子池（全部「买回踩、不追突破」，出场交给模拟盘既有引擎 / 后续 MA60-break 复查）：
  · P6L-01 质量红利低波：高股息 + 低波 + 质量 + 估值，回踩 MA60 区
  · P6L-02 低换手低波反转：低换手 + 低波 + 温和回踩（bias_20 <= 0）
  · P6L-03 趋势质量：短期斜率上倾 + 长期趋势向上 + 质量，回踩 MA20/MA60 区
  · P6L-04 均线趋势跟随：MA20>MA60>MA120 多头排列，回踩 MA60 附近

口径说明：
  · atr_pct 为 ATR 占价百分比（低=低波动）；dv_ratio 股息率%；turnover_rate_f 换手率%；
    bias_20=(close-ma20)/ma20*100；amount 单位千元；circ_mv 单位万。
  · 所有因子做「截面百分位」打分（0~1），再加权成 0~100 综合分；NaN 记中性 0.5。
  · 缺列自动降级为中性，不抛异常（宁可少一个维度，不让整池挂掉）。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

# 四个子池的展示标签（与战法 id 绑定）
SUB_POOLS = {
    "P6L-01": "质量红利低波",
    "P6L-02": "低换手低波反转",
    "P6L-03": "趋势质量",
    "P6L-04": "均线趋势跟随",
}

DEFAULT_CFG: Dict[str, Any] = {
    "top_n": 30,
    "min_top_n": 15,
    # 通用流动性/规模闸（缺列则跳过该闸）
    "min_amount_k": 50000.0,      # 当日成交额 ≥ 5000 万（amount 单位千元）
    "min_circ_mv_wan": 100000.0,  # 流通市值 ≥ 10 亿（circ_mv 单位万）
    "exclude_st": True,
    # P6L-02 闸
    "max_turnover": 6.0,
    "max_atr_pct": 4.0,
    "max_bias_20": 0.0,
    "min_bias_20": -12.0,
    # 行业上限（同行业最多几只）
    "max_per_industry": 4,
}


def _num(df: pd.DataFrame, col: str, default: float = np.nan) -> pd.Series:
    """安全取数值列：缺列返回填默认值的 Series，脏值 coerce 成 NaN。"""
    if col in df.columns:
        return pd.to_numeric(df[col], errors="coerce")
    return pd.Series([default] * len(df), index=df.index, dtype="float64")


def _pct_rank(s: pd.Series, ascending: bool = True) -> pd.Series:
    """截面百分位 0~1（越大越好时 ascending=True；越小越好传 False）。NaN → 中性 0.5。"""
    s = pd.to_numeric(s, errors="coerce")
    r = s.rank(pct=True, ascending=ascending)
    return r.fillna(0.5)


def _bell(x: pd.Series, center: float, scale: float) -> pd.Series:
    """越接近 center 越高的钟形（scale 越大越平）；用于「回踩区」打分。NaN→中性。"""
    x = pd.to_numeric(x, errors="coerce")
    v = np.exp(-((x - center) ** 2) / (2.0 * (scale ** 2)))
    return pd.Series(v, index=x.index).fillna(0.5)


def _name_of(row: pd.Series) -> str:
    for k in ("name", "名称", "stock_name"):
        v = row.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def _industry_of(row: pd.Series) -> str:
    for k in ("industry", "industry_name", "sw_industry", "行业"):
        v = row.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def _passes_common(row: pd.Series, cfg: Dict[str, Any], *, amount: float, circ_mv: float) -> bool:
    """通用闸：成交额、流通市值、代码/价格有效、排除 ST。"""
    code = str(row.get("ts_code") or "").strip()
    close = _safe_f(row.get("close"))
    if not code or close is None or close <= 0:
        return False
    if cfg.get("exclude_st") and ("ST" in _name_of(row) or "退" in _name_of(row)):
        return False
    if amount == amount and amount < float(cfg.get("min_amount_k", 0) or 0):
        return False
    if circ_mv == circ_mv and circ_mv < float(cfg.get("min_circ_mv_wan", 0) or 0):
        return False
    return True


def _safe_f(v: Any) -> Optional[float]:
    try:
        f = float(v)
        return f if f == f else None
    except (TypeError, ValueError):
        return None


def _row(cand: Dict[str, Any]) -> Dict[str, Any]:
    """输出候选的通用结构（供桥接映射成中式信号行）。"""
    return cand


def _assemble(df, gated_idx, weights, scores, sid, reason_fn, cfg) -> List[Dict[str, Any]]:
    """把加权分做成 0~100，取 top_n，做行业上限，返回候选 dict 列表。"""
    sub = df.loc[gated_idx].copy()
    comp = sum(w * scores[name] for name, w in weights.items())  # 0~1
    comp = comp.fillna(0.5)
    sub["_score"] = (comp * 100.0).round(1)
    top_n = max(int(cfg.get("min_top_n", 15)), int(cfg.get("top_n", 30)))
    order = sub.sort_values("_score", ascending=False)
    out: List[Dict[str, Any]] = []
    per_ind: Dict[str, int] = {}
    max_ind = int(cfg.get("max_per_industry", 4) or 4)
    for idx, r in order.iterrows():
        ind = _industry_of(r) or "—"
        if per_ind.get(ind, 0) >= max_ind:
            continue
        per_ind[ind] = per_ind.get(ind, 0) + 1
        close = _safe_f(r.get("close"))
        out.append({
            "code": str(r.get("ts_code") or "").strip(),
            "name": _name_of(r),
            "industry": "" if ind == "—" else ind,
            "price": round(close, 3) if close is not None else None,
            "score": float(r.get("_score")),
            "strategy_id": sid,
            "sub_pool": SUB_POOLS[sid],
            "reason": reason_fn(r),
            "factors": {
                "close": close,
                "ma20": _safe_f(r.get("ma20")),
                "ma60": _safe_f(r.get("ma60")),
                "ma120": _safe_f(r.get("ma120")),
                "ma20_slope_5": _safe_f(r.get("ma20_slope_5")),
                "atr_pct": _safe_f(r.get("atr_pct")),
                "bias_20": _safe_f(r.get("bias_20")),
                "dv_ratio": _safe_f(r.get("dv_ratio")),
                "pe_ttm": _safe_f(r.get("pe_ttm")),
                "pb": _safe_f(r.get("pb")),
                "turnover_rate_f": _safe_f(r.get("turnover_rate_f")),
                "amount": _safe_f(r.get("amount")),
            },
        })
        if len(out) >= top_n:
            break
    return out


# ==================== 子池 1：质量红利低波 ====================
def select_ql_vol(df: pd.DataFrame, cfg: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    cfg = {**DEFAULT_CFG, **(cfg or {})}
    dv = _num(df, "dv_ratio")
    atr = _num(df, "atr_pct")
    pe = _num(df, "pe_ttm")
    pb = _num(df, "pb")
    ma60 = _num(df, "ma60")
    ma120 = _num(df, "ma120")
    close = _num(df, "close")
    amount = _num(df, "amount")
    circ = _num(df, "circ_mv")

    gated_idx = []
    for idx, row in df.iterrows():
        c = _safe_f(close.get(idx))
        m60 = _safe_f(ma60.get(idx))
        m120 = _safe_f(ma120.get(idx))
        if not _passes_common(row, cfg, amount=amount.get(idx), circ_mv=circ.get(idx)):
            continue
        if dv.get(idx) != dv.get(idx) or dv.get(idx) < 1.0:  # 股息率 ≥1%
            continue
        if m60 is None or m120 is None or c is None or c < m120 * 0.90:  # 不在深度破位
            continue
        gated_idx.append(idx)
    if not gated_idx:
        return []
    g = df.loc[gated_idx]

    weights = {"dividend": 0.35, "lowvol": 0.25, "quality": 0.20, "pullback": 0.20}
    scores = {
        "dividend": _pct_rank(dv.loc[gated_idx], ascending=True),          # 股息率越高越好
        "lowvol": _pct_rank(atr.loc[gated_idx], ascending=False),          # atr_pct 越低越好
        "quality": _pct_rank(pe.loc[gated_idx], ascending=False),          # pe 越低越好（质量便宜）
        "pullback": _bell((close.loc[gated_idx] / ma60.loc[gated_idx]), 1.0, 0.06),  # close≈ma60
    }

    def reason(r):
        return (f"股息率{_safe_f(r.get('dv_ratio')) or 0:.1f}% | ATR{_safe_f(r.get('atr_pct')) or 0:.1f}%"
                f" | PE{_safe_f(r.get('pe_ttm')) or 0:.0f} | 回踩MA60区")
    return _assemble(g, gated_idx, weights, scores, "P6L-01", reason, cfg)


# ==================== 子池 2：低换手低波反转 ====================
def select_lt_reversal(df: pd.DataFrame, cfg: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    cfg = {**DEFAULT_CFG, **(cfg or {})}
    turn = _num(df, "turnover_rate_f")
    atr = _num(df, "atr_pct")
    bias = _num(df, "bias_20")
    amount = _num(df, "amount")
    circ = _num(df, "circ_mv")

    gated_idx = []
    for idx, row in df.iterrows():
        if not _passes_common(row, cfg, amount=amount.get(idx), circ_mv=circ.get(idx)):
            continue
        t = _safe_f(turn.get(idx))
        a = _safe_f(atr.get(idx))
        b = _safe_f(bias.get(idx))
        if t is None or t > float(cfg["max_turnover"]):
            continue
        if a is None or a > float(cfg["max_atr_pct"]):
            continue
        if b is None or b > float(cfg["max_bias_20"]) or b < float(cfg["min_bias_20"]):
            continue
        gated_idx.append(idx)
    if not gated_idx:
        return []
    g = df.loc[gated_idx]

    weights = {"lowturn": 0.35, "lowvol": 0.30, "reversal": 0.20, "liquidity": 0.15}
    scores = {
        "lowturn": _pct_rank(turn.loc[gated_idx], ascending=False),   # 换手越低越好
        "lowvol": _pct_rank(atr.loc[gated_idx], ascending=False),     # atr 越低越好
        "reversal": _bell(bias.loc[gated_idx], -4.0, 5.0),            # bias≈-4% 温和回踩
        "liquidity": _pct_rank(amount.loc[gated_idx], ascending=True),  # 成交额越大越好
    }

    def reason(r):
        return (f"换手{_safe_f(r.get('turnover_rate_f')) or 0:.1f}% | ATR{_safe_f(r.get('atr_pct')) or 0:.1f}%"
                f" | 回踩{_safe_f(r.get('bias_20')) or 0:.1f}%")
    return _assemble(g, gated_idx, weights, scores, "P6L-02", reason, cfg)


# ==================== 子池 3：趋势质量 ====================
def select_quality_momentum(df: pd.DataFrame, cfg: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    cfg = {**DEFAULT_CFG, **(cfg or {})}
    slope = _num(df, "ma20_slope_5")
    ma60 = _num(df, "ma60")
    ma120 = _num(df, "ma120")
    ma20 = _num(df, "ma20")
    close = _num(df, "close")
    rsi = _num(df, "rsi_14")
    pe = _num(df, "pe_ttm")
    pb = _num(df, "pb")
    amount = _num(df, "amount")
    circ = _num(df, "circ_mv")

    gated_idx = []
    for idx, row in df.iterrows():
        if not _passes_common(row, cfg, amount=amount.get(idx), circ_mv=circ.get(idx)):
            continue
        s = _safe_f(slope.get(idx))
        m60 = _safe_f(ma60.get(idx))
        m120 = _safe_f(ma120.get(idx))
        r = _safe_f(rsi.get(idx))
        if s is None or s <= 0:                      # 短期斜率上倾
            continue
        if m60 is None or m120 is None or m60 <= m120:  # 长期趋势向上
            continue
        if r is not None and (r < 40 or r > 78):      # 不超买也不弱
            continue
        gated_idx.append(idx)
    if not gated_idx:
        return []
    g = df.loc[gated_idx]

    weights = {"momentum": 0.40, "quality": 0.30, "pullback": 0.30}
    scores = {
        "momentum": _pct_rank(slope.loc[gated_idx], ascending=True) + _pct_rank(
            (close.loc[gated_idx] / ma120.loc[gated_idx] - 1.0), ascending=True) * 0.0,
        "quality": _pct_rank(pe.loc[gated_idx], ascending=False),
        "pullback": _bell((close.loc[gated_idx] / ma20.loc[gated_idx]), 1.0, 0.05),  # 回踩 MA20 区
    }
    # momentum 两项各占一半（斜率 + 相对 MA120 位置）
    scores["momentum"] = 0.5 * _pct_rank(slope.loc[gated_idx], ascending=True) + \
        0.5 * _pct_rank((close.loc[gated_idx] / ma120.loc[gated_idx] - 1.0), ascending=True)

    def reason(r):
        return (f"斜率{_safe_f(r.get('ma20_slope_5')) or 0:.2f} | MA60>MA120 | RSI{_safe_f(r.get('rsi_14')) or 0:.0f}")
    return _assemble(g, gated_idx, weights, scores, "P6L-03", reason, cfg)


# ==================== 子池 4：均线趋势跟随 ====================
def select_trend_follow(df: pd.DataFrame, cfg: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    cfg = {**DEFAULT_CFG, **(cfg or {})}
    ma20 = _num(df, "ma20")
    ma60 = _num(df, "ma60")
    ma120 = _num(df, "ma120")
    close = _num(df, "close")
    slope = _num(df, "ma20_slope_5")
    amount = _num(df, "amount")
    circ = _num(df, "circ_mv")

    gated_idx = []
    for idx, row in df.iterrows():
        if not _passes_common(row, cfg, amount=amount.get(idx), circ_mv=circ.get(idx)):
            continue
        m20 = _safe_f(ma20.get(idx))
        m60 = _safe_f(ma60.get(idx))
        m120 = _safe_f(ma120.get(idx))
        c = _safe_f(close.get(idx))
        if m20 is None or m60 is None or m120 is None or c is None:
            continue
        if not (m20 > m60 > m120):        # 多头排列
            continue
        if not (c > m60 and c <= m60 * 1.12):  # 回踩 MA60 附近，不追高
            continue
        gated_idx.append(idx)
    if not gated_idx:
        return []
    g = df.loc[gated_idx]

    weights = {"alignment": 0.40, "pullback": 0.35, "slope": 0.25}
    scores = {
        "alignment": _pct_rank((ma20.loc[gated_idx] / ma60.loc[gated_idx] - 1.0) +
                               (ma60.loc[gated_idx] / ma120.loc[gated_idx] - 1.0), ascending=True),
        "pullback": _bell((close.loc[gated_idx] / ma60.loc[gated_idx]), 1.0, 0.05),  # close≈ma60
        "slope": _pct_rank(slope.loc[gated_idx], ascending=True),
    }

    def reason(r):
        return (f"MA20>MA60>MA120 多头 | 距MA60 {( (_safe_f(r.get('close')) or 0)/(_safe_f(r.get('ma60')) or 1)-1)*100:.1f}%")
    return _assemble(g, gated_idx, weights, scores, "P6L-04", reason, cfg)


def screen_all(df: pd.DataFrame, cfg: Optional[Dict[str, Any]] = None) -> Dict[str, List[Dict[str, Any]]]:
    """跑全部 4 个子池，返回 {strategy_id: [候选...]}。任何子池异常都不影响其它子池。"""
    out: Dict[str, List[Dict[str, Any]]] = {}
    for sid, fn in (
        ("P6L-01", select_ql_vol),
        ("P6L-02", select_lt_reversal),
        ("P6L-03", select_quality_momentum),
        ("P6L-04", select_trend_follow),
    ):
        try:
            out[sid] = fn(df, cfg)
        except Exception:  # noqa: BLE001
            out[sid] = []
    return out


__all__ = [
    "SUB_POOLS",
    "DEFAULT_CFG",
    "select_ql_vol",
    "select_lt_reversal",
    "select_quality_momentum",
    "select_trend_follow",
    "screen_all",
]
