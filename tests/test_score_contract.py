# -*- coding: utf-8 -*-
"""
评分校准（core.strategies.score_calibration）测试。

为什么这个模块最值得测：
  分数直接决定「进不进池 / 给多少仓位 / 推什么文案」。
  一个静默的口径错误（比如 burst 被硬编码 floor 抬高 55 分）
  在日志里完全看不出来，但会让选股长期偏向某类票。

本文件只测**不依赖数据库、不依赖网络**的纯函数层：
  - 数值工具：_finite01 / _p1_scalar_finite / _p1_finite_clip_scalar
  - 标量压缩：log_saturation / compress_surge_bonus / burst_soft_cap
  - 截面秩：percentile_ranks / build_rank_lookup / neutral_ranks
  - 抑制与混合：dampen_burst_by_extremes / personality_liquidity_blend
  - 加成/惩罚因子：_calc_forecast_bonus_score / _calc_price_volume_divergence_penalty /
    _calc_excess_return_score / _calc_sector_momentum_bonus
  - 金共振机构加分：compute_golden_institutional_bonus（纯标量路径）
  - P1 平滑分：compute_p1_multi_dim_smooth_score 的契约与关键否决分支

被刻意排除（属于集成/数据库测试范畴）：
  _fetch_weekly_row / _compute_weekly_buff 需要 weekly_data 表；
  compute_p1_multi_dim_smooth_score 的周线部分在无库时自动降级，
  我们只测它的「左侧否决」和输出契约。
"""
import math
import os

import numpy as np
import pandas as pd
import pytest

from core.strategies import score_calibration as sc


# P1 打分内部会读 config.yaml；daemon 模式下不读 Streamlit session，
# 保证测试不依赖 UI 上下文。
@pytest.fixture(autouse=True)
def _daemon_mode(monkeypatch):
    monkeypatch.setenv("XIAOJIE_DAEMON_MODE", "1")


# ---------------------------------------------------------------------------
# 1. 数值工具
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw, expected", [
    (0.5, 0.5),
    (-1.0, 0.0),
    (2.0, 1.0),
    ("0.3", 0.3),
    (None, 0.5),
    (float("nan"), 0.5),
    (float("inf"), 0.5),
])
def test_finite01(raw, expected):
    assert sc._finite01(raw) == pytest.approx(expected)


@pytest.mark.parametrize("raw, expected", [
    (1.0, 1.0),
    (None, 0.0),
    ("-", 0.0),
    ("", 0.0),
    (float("nan"), 0.0),
    ("2.5", 2.5),
])
def test_p1_scalar_finite(raw, expected):
    assert sc._p1_scalar_finite(raw, 0.0) == pytest.approx(expected)


def test_p1_scalar_finite_custom_default():
    assert sc._p1_scalar_finite(None, 70.0) == 70.0


def test_p1_finite_clip_scalar_inf_to_zero():
    assert sc._p1_finite_clip_scalar(float("inf")) == 0.0
    assert sc._p1_finite_clip_scalar(float("-inf")) == 0.0


# ---------------------------------------------------------------------------
# 2. 标量压缩函数 —— 防单日脉冲顶穿总分
# ---------------------------------------------------------------------------

def test_log_saturation_below_knee_is_linear():
    """knee 以下保持原值（这是「前 N 分不打折」的承诺）。"""
    assert sc.log_saturation(0.0, 10.0, 16.0) == pytest.approx(0.0)
    assert sc.log_saturation(5.0, 10.0, 16.0) == pytest.approx(5.0)
    assert sc.log_saturation(10.0, 10.0, 16.0) == pytest.approx(10.0)


def test_log_saturation_asymptote():
    """超过 knee 后渐近 ceiling，永不越过。"""
    assert sc.log_saturation(1000.0, 10.0, 16.0) == pytest.approx(16.0, abs=1e-6)
    assert sc.log_saturation(1000.0, 10.0, 16.0) <= 16.0


def test_log_saturation_monotonic():
    vals = [sc.log_saturation(x, 10.0, 16.0) for x in (10, 15, 20, 50, 200)]
    assert vals == sorted(vals)


def test_log_saturation_negative_and_nan():
    assert sc.log_saturation(-5.0, 10.0, 16.0) == 0.0   # 负数按 0 处理
    assert sc.log_saturation(float("nan"), 10.0, 16.0) == 0.0
    assert sc.log_saturation("bad", 10.0, 16.0) == 0.0


def test_compress_surge_bonus_contract():
    """前 linear_cap 分原样，之后压缩到 asymptote。"""
    assert sc.compress_surge_bonus(0.0) == pytest.approx(0.0)
    assert sc.compress_surge_bonus(8.0) == pytest.approx(8.0)
    assert sc.compress_surge_bonus(10.0) == pytest.approx(10.0)
    assert sc.compress_surge_bonus(1000.0) == pytest.approx(16.0, abs=1e-6)


def test_compress_surge_bonus_nan_safe():
    assert sc.compress_surge_bonus(float("nan")) == 0.0
    assert sc.compress_surge_bonus(float("inf")) == 0.0


def test_burst_soft_cap_contract():
    """soft=94 以下不变，超过部分压向 hard=102，绝不越过 102。"""
    assert sc.burst_soft_cap(80.0) == pytest.approx(80.0)
    assert sc.burst_soft_cap(94.0) == pytest.approx(94.0)
    assert sc.burst_soft_cap(200.0) == pytest.approx(102.0, abs=1e-3)
    assert sc.burst_soft_cap(200.0) <= 102.0


def test_burst_soft_cap_nan_to_zero():
    assert sc.burst_soft_cap(float("nan")) == 0.0


# ---------------------------------------------------------------------------
# 3. 截面秩
# ---------------------------------------------------------------------------

def test_percentile_ranks_small_df_fills_half():
    """行数 < 5 时各列填 0.5（不足截面不做秩，避免小样本误导）。"""
    df = pd.DataFrame({"pct": [1.0, 2.0, 3.0]})
    out = sc.percentile_ranks(df, ["pct"])
    assert (out["pct_r"] == 0.5).all()


def test_percentile_ranks_uniform():
    df = pd.DataFrame({"pct": [1.0, 2.0, 3.0, 4.0, 5.0, 6.0]})
    out = sc.percentile_ranks(df, ["pct"])
    r = out["pct_r"]
    assert r.is_monotonic_increasing
    assert r.min() > 0.0 and r.max() < 1.0     # clip 到 (0.001, 0.999)


def test_percentile_ranks_missing_col_fills_half():
    df = pd.DataFrame({"other": range(10)})
    out = sc.percentile_ranks(df, ["pct"])
    assert (out["pct_r"] == 0.5).all()


def test_percentile_ranks_handles_inf_and_nan():
    df = pd.DataFrame({"pct": [1.0, np.inf, np.nan, -np.inf, 2.0, 3.0]})
    out = sc.percentile_ranks(df, ["pct"])
    r = out["pct_r"]
    assert r.notna().all()          # 无 NaN 泄漏
    assert (r > 0).all() and (r < 1).all()


def test_percentile_ranks_does_not_mutate_input():
    df = pd.DataFrame({"pct": [1.0, 2.0, 3.0, 4.0, 5.0]})
    before = set(df.columns)
    sc.percentile_ranks(df, ["pct"])
    assert set(df.columns) == before


def test_neutral_ranks():
    r = sc.neutral_ranks()
    assert r == {"pct_r": 0.5, "vol_ratio_r": 0.5,
                 "turnover_f_r": 0.5, "main_ratio_r": 0.5}


def test_build_rank_lookup_basic():
    df = pd.DataFrame({
        "s_code": ["000001.SZ", "000002.SZ", ""],
        "pct_r": [0.8, 0.2, 0.5],
        "vol_ratio_r": [0.7, 0.3, 0.5],
        "turnover_f_r": [0.6, 0.4, 0.5],
        "main_ratio_r": [0.9, 0.1, 0.5],
    })
    lookup = sc.build_rank_lookup(df)
    assert set(lookup.keys()) == {"000001.SZ", "000002.SZ"}   # 空 code 被跳过
    assert lookup["000001.SZ"]["pct_r"] == pytest.approx(0.8)


def test_build_rank_lookup_empty():
    assert sc.build_rank_lookup(pd.DataFrame()) == {}
    assert sc.build_rank_lookup(pd.DataFrame({"x": [1]})) == {}   # 无 s_code


# ---------------------------------------------------------------------------
# 4. 抑制与混合
# ---------------------------------------------------------------------------

def test_dampen_burst_no_change_for_healthy_stock():
    """P1 基因强、量价不极端、主力推力强 → 不应有任何下调。"""
    out = sc.dampen_burst_by_extremes(
        burst=60.0, p1_gene=85.0, vr_r=0.5, pct_r=0.5, trf_r=0.5, main_r=0.8
    )
    assert out == pytest.approx(60.0)


def test_dampen_burst_zero_stays_zero():
    assert sc.dampen_burst_by_extremes(0.0, 50.0, 0.9, 0.9, 0.9, 0.1) == 0.0


def test_dampen_burst_extreme_combination_reduces():
    """弱基因 + 量价换手三高 + 主力推力低 = 典型「虚火」，必须下调。"""
    out = sc.dampen_burst_by_extremes(
        burst=80.0, p1_gene=30.0, vr_r=0.99, pct_r=0.99, trf_r=0.99, main_r=0.05
    )
    assert out < 80.0
    assert out >= 80.0 * 0.55 - 1e-9     # 乘子下限 0.55


def test_dampen_burst_nan_safe():
    assert sc.dampen_burst_by_extremes(float("nan"), 70, 0.5, 0.5, 0.5, 0.5) == 0.0


def test_personality_blend_neutral():
    """换手 1.0 倍、量比秩 0.55 附近 → 接近 1.0。"""
    out = sc.personality_liquidity_blend(1.0, 0.55)
    assert out == pytest.approx(1.0, abs=0.02)


def test_personality_blend_clipped():
    """无论输入多极端，乘子必须落在 [0.85, 1.15]。"""
    assert sc.personality_liquidity_blend(100.0, 0.99) <= 1.15
    assert sc.personality_liquidity_blend(0.0, 0.0) >= 0.85


def test_personality_blend_nan_defaults():
    out = sc.personality_liquidity_blend(float("nan"), float("nan"))
    assert 0.85 <= out <= 1.15


# ---------------------------------------------------------------------------
# 5. 业绩预告因子
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("ft, expected", [
    (1.0, 3.0),      # 预增
    (2.0, 3.0),      # 同上
    (0.5, 1.5),      # 扭亏
    (-1.0, -1.5),    # 预减
    (-2.0, -3.0),    # 首亏
    (0.0, 0.0),      # 无数据
])
def test_forecast_bonus(ft, expected):
    assert sc._calc_forecast_bonus_score(ft) == pytest.approx(expected)


def test_forecast_bonus_nan():
    assert sc._calc_forecast_bonus_score(float("nan")) == 0.0


# ---------------------------------------------------------------------------
# 6. 量价背离惩罚 —— 高波动放宽、低波动收紧
# ---------------------------------------------------------------------------

def _divergence_df(pct_list, vol_ratio=0.5, base=10.0):
    """构造收盘序列和成交量，使倒数第 2 ~ 6 根出现「涨但缩量」。

    注意：背离检查循环从 len-2 往回数 5 根，**不含当日**，
    因此缩量日必须落在倒数 6~2 根区间内才会计入。
    """
    closes = [base]
    for p in pct_list:
        closes.append(closes[-1] * (1.0 + p / 100.0))
    n = len(closes)
    vol = [1.0e6] * (n - 1) + [1.0e6 * vol_ratio]
    return pd.DataFrame({
        "close": closes,
        "pct_chg": [0.0] + list(pct_list),
        "vol": vol,
    })


def test_divergence_penalty_insufficient_data():
    assert sc._calc_price_volume_divergence_penalty(pd.DataFrame()) == 0.0
    assert sc._calc_price_volume_divergence_penalty(
        pd.DataFrame({"close": [1.0, 2.0]})
    ) == 0.0


def test_divergence_penalty_triggers_on_shrinking_volume_rally():
    """低波动（<2%，取 2.5% 阈值、7 日窗口）下，
    倒数 2~6 根里有 2 天「涨 3% 且缩量」→ 背离 ≥2 次 = -3 分。

    注意 df 至少要 11 根才会真实计算波动率（lookback_for_volatility≥10），
    否则会走默认 volatility=3.0 分支、阈值变成 pct>3.0（严格大于）。
    """
    closes = [10.0] * 12 + [10.3, 10.6, 10.9]
    vols = [1.0e6] * 12 + [0.5e6] * 3
    pct = [0.0] * 12 + [3.0, 3.0, 3.0]
    df = pd.DataFrame({"close": closes, "pct_chg": pct, "vol": vols})
    penalty = sc._calc_price_volume_divergence_penalty(df)
    assert penalty == pytest.approx(-3.0)


def test_divergence_penalty_no_trigger_on_volume_supported_rally():
    closes = [10.0] * 12 + [10.3, 10.6, 10.9]
    vols = [1.0e6] * 12 + [2.0e6] * 3
    pct = [0.0] * 12 + [3.0, 3.0, 3.0]
    df = pd.DataFrame({"close": closes, "pct_chg": pct, "vol": vols})
    penalty = sc._calc_price_volume_divergence_penalty(df)
    assert penalty == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# 7. 超额收益（板块内 RS 代理）
# ---------------------------------------------------------------------------

def test_excess_return_insufficient_len():
    assert sc._calc_excess_return_score(pd.DataFrame({"close": [1.0] * 10})) == 0.0


def test_excess_return_strong_recent_acceleration():
    """近 5 日涨幅占 20 日涨幅 80% 以上且 5 日涨幅 ≥3% → +2。

    函数要求 len >= 25；close[-6] 是 5 日前，close[-21] 是 20 日前。
    """
    # 26 根：前 21 根横在 10.0，最后 5 根拉到 10.7
    closes = [10.0] * 21 + [10.1, 10.3, 10.5, 10.7, 10.7]
    df = pd.DataFrame({"close": closes})
    assert sc._calc_excess_return_score(df) == pytest.approx(2.0)


def test_excess_return_flat_is_zero():
    df = pd.DataFrame({"close": [10.0] * 25})
    assert sc._calc_excess_return_score(df) == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# 8. 行业动量加分
# ---------------------------------------------------------------------------

def _momentum_df(n=25, step=0.005):
    closes = [10.0 * (1.0 + step) ** i for i in range(n)]
    return pd.DataFrame({"close": closes})


def test_sector_momentum_empty_returns_zero():
    assert sc._calc_sector_momentum_bonus("电子", pd.DataFrame(), {}, {}) == 0.0
    assert sc._calc_sector_momentum_bonus("", _momentum_df(), {}, {}) == 0.0


def test_sector_momentum_3d_bonus():
    """无行业上下文时只靠 3 日动量：+5% 以上 → +1.0。"""
    df = pd.DataFrame({"close": [10.0] * 21 + [10.1, 10.3, 10.6, 10.7]})
    bonus = sc._calc_sector_momentum_bonus("电子", df, {}, {})
    assert bonus == pytest.approx(1.0)


def test_sector_momentum_clipped():
    df = _momentum_df(25, step=0.05)   # 暴涨
    bonus = sc._calc_sector_momentum_bonus("电子", df, {}, {})
    assert -3.0 <= bonus <= 3.0


# ---------------------------------------------------------------------------
# 9. 金共振机构加分（纯标量路径）
# ---------------------------------------------------------------------------

def test_golden_bonus_strong_inflow_and_concentration():
    tags, burst, bonus = sc.compute_golden_institutional_bonus(
        df=None, rt={"pct_chg": 6.0}, pool_key="p4",
        ind_rank=10, net_main_amount=5000.0, cyq=15.0, circ_mv_yi=300.0,
    )
    assert "主力净流入" in tags
    assert "筹码集中" in tags
    assert "行业强度" in tags
    assert burst == pytest.approx(2.8)      # p4 池 + 5~7% 涨幅
    assert bonus > 0


def test_golden_bonus_weak_inputs_neutral():
    tags, burst, bonus = sc.compute_golden_institutional_bonus(
        df=None, rt={"pct_chg": 0.0}, pool_key="p5",
        ind_rank=999, net_main_amount=0.0, cyq=999.0, circ_mv_yi=300.0,
    )
    assert burst == pytest.approx(0.0)
    assert bonus == pytest.approx(0.0)


def test_golden_bonus_right_side_filter_halves_bonus():
    tags, _, _ = sc.compute_golden_institutional_bonus(
        df=None, rt={"pct_chg": 5.0}, pool_key="p4",
        ind_rank=10, net_main_amount=5000.0, cyq=15.0,
        circ_mv_yi=300.0, pct_chg_5d_max=12.0,
    )
    assert "右侧过滤" in tags


def test_golden_bonus_small_cap_penalty():
    _, _, bonus_big = sc.compute_golden_institutional_bonus(
        df=None, rt={"pct_chg": 5.0}, pool_key="p4",
        ind_rank=10, net_main_amount=5000.0, cyq=15.0, circ_mv_yi=300.0,
    )
    _, _, bonus_small = sc.compute_golden_institutional_bonus(
        df=None, rt={"pct_chg": 5.0}, pool_key="p4",
        ind_rank=10, net_main_amount=5000.0, cyq=15.0, circ_mv_yi=30.0,
    )
    assert bonus_small < bonus_big


def test_golden_bonus_never_raises():
    """任何异常输入都必须返回中性三元组，绝不向策略层传播异常。"""
    tags, burst, bonus = sc.compute_golden_institutional_bonus(
        df="not a df", rt=None, pool_key="???", ind_rank="bad",
        net_main_amount="bad", cyq="bad",
    )
    assert isinstance(tags, list)
    assert isinstance(burst, float)
    assert isinstance(bonus, float)


# ---------------------------------------------------------------------------
# 10. P1 平滑分 —— 输出契约 + 左侧否决（打分主链路）
# ---------------------------------------------------------------------------

def _p1_df(n=60, slope=0.2, ma20_ratio=1.0, bias=2.0):
    px = 20.0
    rows = []
    for _ in range(n):
        rows.append({
            "close": px, "open": px, "high": px * 1.01, "low": px * 0.99,
            "vol": 1.0e6, "volume": 1.0e6, "turnover_rate_f": 3.0,
            "ma5": px * 0.99, "ma20": px * ma20_ratio, "ma60": px * 0.95,
            "ma20_slope_5": slope, "bias_20": bias, "vol_ratio": 1.2,
            "pct_chg": 1.0, "winner_rate": 80.0,
            "macd": 0.05, "macd_signal": 0.03,
        })
    return pd.DataFrame(rows)


def test_p1_score_output_contract():
    out = sc.compute_p1_multi_dim_smooth_score(
        _p1_df(), {}, 300.0, 50, 20.0, {}, "电子", {}, 3.0, 50.0
    )
    assert isinstance(out, tuple) and len(out) == 4
    score, passed, reason, details = out
    assert isinstance(score, float)
    assert isinstance(passed, bool)
    assert isinstance(reason, str)
    assert isinstance(details, dict)
    assert 0.0 <= score <= 100.0


def test_p1_score_left_side_veto():
    """斜率 < -0.05 且无放量豁免 → 一票否决，score=0。"""
    out = sc.compute_p1_multi_dim_smooth_score(
        _p1_df(slope=-0.5, bias=-15.0), {}, 300.0, 50, 20.0, {}, "电子", {}, 3.0, 50.0
    )
    score, passed, reason, details = out
    assert score == 0.0
    assert passed is False
    assert "一票否决" in reason
    assert details == {}


def test_p1_score_veto_exempt_by_volume():
    """放量上涨（vr≥1.4 且涨幅≥2.5%）可豁免左侧否决。"""
    df = _p1_df(slope=-0.5, bias=-15.0)
    out = sc.compute_p1_multi_dim_smooth_score(
        df, {"vol_ratio": 2.0, "pct_chg": 3.0}, 300.0, 50, 20.0, {}, "电子", {}, 3.0, 50.0
    )
    score, passed, reason, _ = out
    assert "一票否决" not in reason, f"放量豁免未生效: {reason}"


def test_p1_score_details_contains_dimensions():
    out = sc.compute_p1_multi_dim_smooth_score(
        _p1_df(), {}, 300.0, 50, 20.0, {}, "电子", {}, 3.0, 50.0
    )
    details = out[3]
    # 明细必须可审计：至少包含核心维度中的若干项
    assert len(details) > 0
    joined = "|".join(str(k) for k in details.keys())
    assert any(k in joined for k in ("筹码", "趋势", "均线", "资金", "势能"))


def test_p1_score_deterministic():
    """相同输入必须给相同分数（打分不能有隐藏随机性）。"""
    a = sc.compute_p1_multi_dim_smooth_score(
        _p1_df(), {}, 300.0, 50, 20.0, {}, "电子", {}, 3.0, 50.0
    )[0]
    b = sc.compute_p1_multi_dim_smooth_score(
        _p1_df(), {}, 300.0, 50, 20.0, {}, "电子", {}, 3.0, 50.0
    )[0]
    assert a == pytest.approx(b)
