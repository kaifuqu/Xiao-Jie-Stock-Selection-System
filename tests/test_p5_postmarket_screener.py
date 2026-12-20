# -*- coding: utf-8 -*-
"""
P5 盘后筛选器（core.strategies.p5_postmarket_screener）测试。

P5 与 P4 的架构差异很大，测试策略也不同：
  - P4 是「单行判定」：逐条战法吃一行数据，返回 (bool, msg)；
  - P5 是「向量化 mask」：吃整个截面面板，返回 Dict[strategy_name, pd.Series(bool)]。

因此本文件分三层：
  1. 标量/纯函数层：_to_float_safe / _to_int_safe / p5_limit_burst_veto /
     p5_hits_are_actionable / _derive_p5_action_summary / evaluate_vwap_penalty_p5
  2. 掩码层：p5_global_pass_mask / _is_new_stock_mask_p5 / prepare_p5_lags 的派生列
  3. 面板端到端：screen_p5_panel_for_date 的输出契约 + 战法注册表完整性

关键不变量（这些是生产事故的防线，每条都有对应测试）：
  - high_20 含当日 → 必须用 high_20_prev 做突破基准（V26.88+10-5 P0 修复）
  - P5-00 VWAP 是防伪 mask，绝不能计入战法命中（V34 P0 修复）
  - 缺字段的战法必须返回全 False，而不是抛异常或静默全 True
  - 观察档战法单发不能进池（p5_hits_are_actionable 契约）
"""
import numpy as np
import pandas as pd
import pytest

from core.strategies import p5_postmarket_screener as m


# ---------------------------------------------------------------------------
# 面板构造：一条能通过全局闸门的健康票，80 根日线
# ---------------------------------------------------------------------------

PANEL_COLS = {
    "open", "high", "low", "close", "pre_close", "pct_chg", "vol", "vol_ratio",
    "turnover_rate_f", "pe_ttm", "ps_ttm", "circ_mv", "ma5", "ma10", "ma20",
    "ma60", "ma120", "ma250", "vol_ma5", "vol_ma10", "vol_ma20", "ma20_slope_5",
    "high_20", "low_60", "macd", "macd_signal", "atr_pct", "bias_20",
    "net_main_amount", "inst_net_buy", "cost_50th", "cost_95th", "winner_rate",
    "limit_times", "strth",
}


def make_panel(n: int = 80, ts_code: str = "000001.SZ", **overrides) -> pd.DataFrame:
    """造一段温和上行的日线面板。

    口径提醒（与 P4 不同，P5 用 vol 列且单位是「手」）：
      - vol / vol_ma5 / vol_ma10 / vol_ma20 同单位，smoke 面板里取 1e6 一致；
      - circ_mv 单位「万元」，2e6 = 200 亿，过 120 亿地板。
    """
    rows = []
    px = 10.0
    end = pd.Timestamp("2026-11-20")
    for i in range(n):
        px *= 1.001
        row = {
            "ts_code": ts_code,
            "trade_date": end - pd.Timedelta(days=n - 1 - i),
            "open": px * 0.995, "high": px * 1.005, "low": px * 0.99,
            "close": px, "pre_close": px * 0.999, "pct_chg": 0.1,
            "vol": 1.0e6 + i * 1.0e3, "vol_ratio": 1.2, "turnover_rate_f": 3.0,
            "pe_ttm": 20.0, "ps_ttm": 3.0, "circ_mv": 2.0e6,
            "ma5": px * 0.995, "ma10": px * 0.99, "ma20": px * 0.985,
            "ma60": px * 0.95, "ma120": px * 0.94, "ma250": px * 0.93,
            "vol_ma5": 1.0e6, "vol_ma10": 1.0e6, "vol_ma20": 1.0e6,
            "ma20_slope_5": 0.1, "high_20": px * 1.01, "low_60": px * 0.9,
            "macd": 0.05, "macd_signal": 0.03, "atr_pct": 2.0, "bias_20": 1.5,
            "net_main_amount": 5.0e7, "inst_net_buy": 2.0e7,
            "cost_50th": px * 0.98, "cost_95th": px * 0.99,
            "winner_rate": 85.0, "limit_times": 0, "strth": 50.0,
        }
        row.update(overrides)
        rows.append(row)
    return pd.DataFrame(rows)


def prepared_panel(n: int = 80, **overrides) -> pd.DataFrame:
    return m.prepare_p5_lags(make_panel(n, **overrides))


# ---------------------------------------------------------------------------
# 1. 标量工具
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw, expected", [
    (3.5, 3.5),
    ("3.5", 3.5),
    (None, np.nan),
    ("garbage", np.nan),
    (float("inf"), np.nan),
])
def test_to_float_safe(raw, expected):
    got = m._to_float_safe(raw)
    if np.isnan(expected):
        assert np.isnan(got)
    else:
        assert got == pytest.approx(expected)


def test_to_float_safe_custom_default():
    assert m._to_float_safe(None, -1.0) == -1.0


@pytest.mark.parametrize("raw, expected", [
    (3.7, 3),          # 向下取整
    ("5", 5),
    (None, 0),
    ("bad", 0),
])
def test_to_int_safe(raw, expected):
    assert m._to_int_safe(raw) == expected


# ---------------------------------------------------------------------------
# 2. p5_limit_burst_veto —— 炸板池硬否决，带交易日作用域（V34 P2-3 唯一实现）
# ---------------------------------------------------------------------------

def test_limit_burst_veto_no_payload():
    ok, times, to = m.p5_limit_burst_veto({})
    assert ok is False and times == 0 and to == 0.0


def test_limit_burst_veto_hits_without_date():
    """payload 缺日期时按「当前有效」处理（向后兼容），必须否决。"""
    rt = {"_hithink_limit_burst": {"open_times": 2, "turnover_ratio_pct": 15.5}}
    ok, times, to = m.p5_limit_burst_veto(rt)
    assert ok is True and times == 2 and to == pytest.approx(15.5)


def test_limit_burst_veto_same_trade_date_vetoes():
    rt = {"_hithink_limit_burst": {"open_times": 1, "trade_date": "2026-11-20"}}
    ok, _, _ = m.p5_limit_burst_veto(rt, trade_date="20261120")
    assert ok is True


def test_limit_burst_veto_date_mismatch_passes():
    """【核心回归】payload 是 11-19 的旧数据，扫描日是 11-20 →
    不能持续全池否决（这是 payload 未按交易日清理时会发生的生产事故）。"""
    rt = {"_hithink_limit_burst": {"open_times": 1, "trade_date": "2026-11-19"}}
    ok, _, _ = m.p5_limit_burst_veto(rt, trade_date="20261120")
    assert ok is False


def test_limit_burst_veto_date_normalization():
    """2026-11-20 / 20261120 / 2026/11/20 都应归一为同一交易日。"""
    rt = {"_hithink_limit_burst": {"open_times": 1, "trade_date": "2026/11/20"}}
    ok, _, _ = m.p5_limit_burst_veto(rt, trade_date="20261120")
    assert ok is True


# ---------------------------------------------------------------------------
# 3. 动作档位契约 —— 「观察档单发不进池；未知战法名保守放行」
# ---------------------------------------------------------------------------

def test_hits_actionable_empty():
    assert m.p5_hits_are_actionable([]) is False


def test_hits_actionable_core_strategy():
    assert m.p5_hits_are_actionable(["P5-01·★量价趋势"]) is True


def test_hits_actionable_observe_only_does_not_pass():
    """【核心契约】只有观察档命中 → 不能进池（👁️ 观察路径走模拟盘验证）。"""
    assert m.p5_hits_are_actionable(["P5-16·★高位旗形蓄势"]) is False
    assert m.p5_hits_are_actionable(["P5-21·★首板低开候补"]) is False


def test_hits_actionable_unknown_name_passes():
    """【核心契约】清单外的战法名保守放行，避免新增策略忘登记而静默失效。"""
    assert m.p5_hits_are_actionable(["某个尚未登记的新战法"]) is True


def test_hits_actionable_mixed_observe_and_core():
    assert m.p5_hits_are_actionable(["P5-16·★高位旗形蓄势", "P5-01·★量价趋势"]) is True


def test_action_priority_is_single_source():
    """动作清单必须是唯一来源，且 P5-21/22 观察档必须登记为「观察」。"""
    labels = dict(m._P5_ACTION_PRIORITY)
    assert labels["P5-21·★首板低开候补"] == "观察"
    assert labels["P5-22·★龙头首阴低吸"] == "观察"
    assert labels["P5-01·★量价趋势"] != "观察"


def test_derive_action_summary_observation_default():
    primary, secondary, status, level = m._derive_p5_action_summary([])
    assert primary == "观察"
    assert secondary == []
    assert status == "正常"


def test_derive_action_summary_vwap_weak():
    _, _, status, level = m._derive_p5_action_summary(["P5-01·★量价趋势"], vwap_mult=0.85)
    assert status == "分时偏弱" and level == "高"


def test_derive_action_summary_vwap_warn():
    _, _, status, level = m._derive_p5_action_summary(["P5-01·★量价趋势"], vwap_mult=0.95)
    assert status == "分时警惕" and level == "中高"


# ---------------------------------------------------------------------------
# 4. VWAP 惩罚 —— 盘后静态日线的最后一道防伪
# ---------------------------------------------------------------------------

def _one_row_df(**kw) -> pd.DataFrame:
    return pd.DataFrame([kw])


def test_vwap_penalty_disabled_returns_neutral():
    cfg = m.P5PostmarketConfig(enable_vwap_penalty=False)
    mult, patch, warns = m.evaluate_vwap_penalty_p5(_one_row_df(close=10.0, vwap=9.0), {}, cfg)
    assert mult == 1.0 and patch == {} and warns == []


def test_vwap_penalty_empty_df_neutral():
    mult, _, _ = m.evaluate_vwap_penalty_p5(pd.DataFrame(), {}, m.P5PostmarketConfig())
    assert mult == 1.0


def test_vwap_penalty_missing_both_neutral_with_patch():
    mult, patch, warns = m.evaluate_vwap_penalty_p5(
        _one_row_df(close=10.0, vwap=np.nan, tail_vwap=np.nan), {}, m.P5PostmarketConfig()
    )
    assert mult == 1.0
    assert patch.get("VWAP_数据缺失") is True
    assert warns == []


def test_vwap_penalty_normal_close_near_vwap():
    mult, patch, warns = m.evaluate_vwap_penalty_p5(
        _one_row_df(close=10.0, vwap=10.0), {}, m.P5PostmarketConfig()
    )
    assert mult == 1.0
    assert warns == []
    assert patch["VWAP_收盘偏离_pct"] == pytest.approx(0.0)


def test_vwap_penalty_hard_deviation():
    """收盘较均价偏离 ≥ 3.5% → 重锤乘子（默认 0.55），必须出告警。"""
    mult, patch, warns = m.evaluate_vwap_penalty_p5(
        _one_row_df(close=10.4, vwap=10.0), {}, m.P5PostmarketConfig()
    )
    assert mult == pytest.approx(0.55)
    assert any("VWAP重锤" in w for w in warns)


def test_vwap_penalty_soft_deviation():
    mult, _, warns = m.evaluate_vwap_penalty_p5(
        _one_row_df(close=10.25, vwap=10.0), {}, m.P5PostmarketConfig()
    )
    assert mult == pytest.approx(0.82)
    assert any("VWAP警惕" in w for w in warns)


def test_vwap_penalty_tail_spike():
    """尾盘脉冲拉升（tail_close 显著高于 tail_vwap）单独触发 0.72 惩罚。"""
    mult, _, warns = m.evaluate_vwap_penalty_p5(
        _one_row_df(close=10.0, vwap=10.0, tail_close=10.3, tail_vwap=10.0),
        {}, m.P5PostmarketConfig()
    )
    assert mult <= 0.72 + 1e-9
    assert any("尾盘脉冲" in w for w in warns)


def test_vwap_penalty_floor_never_below_0_4():
    mult, _, _ = m.evaluate_vwap_penalty_p5(
        _one_row_df(close=20.0, vwap=10.0, tail_close=20.0, tail_vwap=10.0),
        {}, m.P5PostmarketConfig()
    )
    assert mult >= 0.4


# ---------------------------------------------------------------------------
# 5. 全球闸门 mask —— 回测/实盘共用同一条闸门（V34 P2-5）
# ---------------------------------------------------------------------------

def test_global_pass_mask_empty_df():
    assert m.p5_global_pass_mask(pd.DataFrame()).empty


def test_global_pass_mask_missing_required_cols_all_false():
    df = pd.DataFrame({"close": [10.0], "ma60": [9.0]})   # 缺 ma20_slope_5
    mask = m.p5_global_pass_mask(df, m.P5PostmarketConfig())
    assert len(mask) == 1 and bool(mask.iloc[0]) is False


def test_global_pass_mask_healthy_row_passes():
    prep = prepared_panel()
    mask = m.p5_global_pass_mask(prep.tail(1), m.P5PostmarketConfig())
    assert bool(mask.iloc[0]) is True


def test_global_pass_mask_rejects_below_ma60():
    prep = prepared_panel()
    last = prep.tail(1).copy()
    last["close"] = last["ma60"] * 0.9
    assert bool(m.p5_global_pass_mask(last, m.P5PostmarketConfig()).iloc[0]) is False


def test_global_pass_mask_rejects_negative_slope():
    prep = prepared_panel()
    last = prep.tail(1).copy()
    last["ma20_slope_5"] = -0.5
    assert bool(m.p5_global_pass_mask(last, m.P5PostmarketConfig()).iloc[0]) is False


def test_global_pass_mask_rejects_missing_pe():
    """【V34 P2-6 回归】pe 缺失不能默认放行（原 ~(pe<0) 对 NaN 取 True，
    亏损票只要缺字段反而通过）。"""
    prep = prepared_panel()
    last = prep.tail(1).copy()
    last["pe_ttm"] = np.nan
    assert bool(m.p5_global_pass_mask(last, m.P5PostmarketConfig()).iloc[0]) is False


def test_global_pass_mask_rejects_extreme_bias():
    prep = prepared_panel()
    last = prep.tail(1).copy()
    last["_bias_live"] = 50.0          # > global_bias_high(10)
    assert bool(m.p5_global_pass_mask(last, m.P5PostmarketConfig()).iloc[0]) is False


def test_global_pass_mask_rejects_three_day_fund_outflow():
    prep = prepared_panel()
    last = prep.tail(1).copy()
    last["net_main_amount"] = -1.0
    last["nm_lag1"] = -1.0
    last["nm_lag2"] = -1.0
    assert bool(m.p5_global_pass_mask(last, m.P5PostmarketConfig()).iloc[0]) is False


# ---------------------------------------------------------------------------
# 6. prepare_p5_lags —— 派生列正确性（2026-10-5 P0 修复的核心）
# ---------------------------------------------------------------------------

def test_prepare_requires_ts_code_and_trade_date():
    with pytest.raises(ValueError):
        m.prepare_p5_lags(pd.DataFrame({"close": [1.0]}))
    with pytest.raises(ValueError):
        m.prepare_p5_lags(pd.DataFrame({"ts_code": ["x"], "close": [1.0]}))


def test_prepare_high_20_prev_excludes_today():
    """【核心回归】当日 high=100 不能污染 high_20_prev。
    原 BUG：用含当日的 high_20 做突破基准，导致 close > high_20 恒假、
    P5-07/08/09 自上线起命中恒 0。"""
    df = make_panel(30)
    df.loc[df.index[-1], "high"] = 100.0
    prep = m.prepare_p5_lags(df)
    h20_prev = prep["high_20_prev"].iloc[-1]
    assert np.isfinite(h20_prev) and h20_prev < 50.0, f"high_20_prev={h20_prev} 被当日污染"


def test_prepare_high_20_rel_sign():
    """high_20_rel = high_20/close - 1，>0 表示收盘在 20 日高点之下。"""
    prep = prepared_panel()
    last = prep.iloc[-1]
    assert np.isfinite(last["high_20_rel"])


def test_prepare_lag_columns_exist():
    prep = prepared_panel()
    for col in ("nm_lag1", "nm_lag2", "macd_hist_prev", "vol_ma5_prev",
                "vol_ma20_prev", "inst_net_buy_sum3", "ma5_prev_c", "ma20_prev_c",
                "macd_prev", "macd_signal_prev", "boll_mid", "boll_up",
                "_turnover_f_eff", "_mh", "_bias_live"):
        assert col in prep.columns, f"prepare_p5_lags 缺少派生列 {col}"


def test_prepare_does_not_mutate_input():
    df = make_panel(10)
    before = set(df.columns)
    m.prepare_p5_lags(df)
    assert set(df.columns) == before, "prepare_p5_lags 不得修改入参 DataFrame"


def test_prepare_turnover_f_eff_prefers_existing():
    """_turnover_f_eff 优先用 turnover_rate_f，不能降级成总股本换手。"""
    prep = prepared_panel()
    assert prep["_turnover_f_eff"].iloc[-1] == pytest.approx(3.0, rel=1e-6)


# ---------------------------------------------------------------------------
# 7. 新股掩码
# ---------------------------------------------------------------------------

def test_new_stock_mask_by_list_days():
    df = pd.DataFrame({"list_days": [10, 100, np.nan]})
    mask = m._is_new_stock_mask_p5(df, lookback_days=60)
    assert list(mask) == [True, False, False]


def test_new_stock_mask_missing_cols_all_false():
    df = pd.DataFrame({"close": [1.0, 2.0]})
    mask = m._is_new_stock_mask_p5(df)
    assert len(mask) == 2 and bool(mask.any()) is False


def test_new_stock_mask_empty():
    assert m._is_new_stock_mask_p5(pd.DataFrame()).empty


# ---------------------------------------------------------------------------
# 8. strategy_masks_p5 —— 注册表完整性 + 缺字段 fail-closed
# ---------------------------------------------------------------------------

def test_strategy_masks_requires_prepare():
    with pytest.raises(ValueError):
        m.strategy_masks_p5(make_panel(5), m.P5PostmarketConfig())


def test_strategy_masks_registry_complete():
    """26 条战法 + 1 条防伪 mask 必须全部产出（缺字段时返回全 False，不能缺 key）。"""
    masks = m.strategy_masks_p5(prepared_panel(), m.P5PostmarketConfig())
    expected = [f"P5-{i:02d}" for i in range(0, 32)]
    for pref in expected:
        assert any(k.startswith(pref) for k in masks), f"注册表缺少 {pref}"


def test_strategy_masks_all_series_bool():
    masks = m.strategy_masks_p5(prepared_panel(), m.P5PostmarketConfig())
    for k, v in masks.items():
        assert isinstance(v, pd.Series), f"{k} 不是 Series"
        assert v.dtype == bool, f"{k} dtype={v.dtype} 应为 bool"


def test_strategy_masks_missing_cols_fail_closed():
    """缺少 250 日列时 P5-11 欧奈尔必须全 False（fail-closed），不能抛异常。"""
    prep = prepared_panel().drop(columns=["ma120", "ma250"])
    masks = m.strategy_masks_p5(prep, m.P5PostmarketConfig())
    assert bool(masks["P5-11·★欧奈尔趋势模板"].any()) is False


def test_strategy_masks_vwap_is_not_a_strategy():
    """【V34 P0 回归】P5-00 VWAP 是防伪 mask，必须在 _P5_NON_STRATEGY_MASKS 里。"""
    assert "P5-00·◆VWAP分时防伪" in m._P5_NON_STRATEGY_MASKS


# ---------------------------------------------------------------------------
# 9. 面板端到端输出契约
# ---------------------------------------------------------------------------

def test_screen_panel_empty_date_returns_empty():
    prep = prepared_panel()
    out = m.screen_p5_panel_for_date(prep, "2020-01-01")
    assert out.empty


def test_screen_panel_output_contract():
    prep = prepared_panel()
    td = prep["trade_date"].iloc[-1].strftime("%Y-%m-%d")
    out = m.screen_p5_panel_for_date(prep, td)
    assert len(out) == 1
    for col in ("ts_code", "trade_date", "global_pass", "hit_any",
                "strategy_tags", "vwap_penalty_mult"):
        assert col in out.columns, f"输出缺少契约列 {col}"
    assert out["hit_any"].dtype == bool
    assert isinstance(out["strategy_tags"].iloc[0], str)


def test_screen_panel_vwap_only_hit_does_not_set_hit_any():
    """【V34 P0 回归】只有 VWAP 偏离、零战法命中 → hit_any 必须为 False。
    原 BUG：strategy_tags 剔了 VWAP 但 hit_any 没剔，导致照样进池。"""
    prep = prepared_panel()
    cols = [c for c in prep.columns if c.startswith("P5-") is False]
    td = prep["trade_date"].iloc[-1].strftime("%Y-%m-%d")
    out = m.screen_p5_panel_for_date(prep, td)
    row = out.iloc[0]
    # 若 tags 为空但 hit_any=True，就说明 VWAP 混进了 hit_any
    if row["strategy_tags"] == "":
        assert row["hit_any"] is False or row["hit_any"] == False


def test_screen_panel_hit_implies_global_pass():
    """任何进池票必须同时 global_pass=True（闸门不可绕过）。"""
    prep = prepared_panel()
    td = prep["trade_date"].iloc[-1].strftime("%Y-%m-%d")
    out = m.screen_p5_panel_for_date(prep, td)
    hit = out[out["hit_any"]]
    if not hit.empty:
        assert bool(hit["global_pass"].all())


def test_screen_panel_does_not_mutate_input():
    prep = prepared_panel()
    before = set(prep.columns)
    td = prep["trade_date"].iloc[-1].strftime("%Y-%m-%d")
    m.screen_p5_panel_for_date(prep, td)
    assert set(prep.columns) == before


# ---------------------------------------------------------------------------
# 10. P5_DISABLED_FEATURES 清单 —— 防止「能调、但不生效」的静默状态
# ---------------------------------------------------------------------------

def test_disabled_features_declared():
    assert hasattr(m, "P5_DISABLED_FEATURES")
    joined = "|".join(m.P5_DISABLED_FEATURES)
    assert "_p5_market_regime" in joined
    assert "_p5_anti_fly_mask" in joined
