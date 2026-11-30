# -*- coding: utf-8 -*-
"""
P4 尾盘筛选器（core.strategies.p4_tail_screener）纯函数与契约测试。

设计原则：
  1. 只测纯逻辑，不碰数据库、不碰网络、不碰 config.yaml（显式传 P4TailScreenerConfig）。
  2. 每条断言都对应代码里的一个具体分支，测试名说明「保护的是什么行为」。
  3. 通过 fixture 构造一根"能通过全局否决的健康尾盘 K 线"，再按需单点破坏，
     这样否决分支的测试不会因为无关条件不满足而误绿。

注意：evaluate_p4_tail_screener 内部 P4-12 会尝试读 sw_sector_daily 行业日线。
在无 DB / 无行业数据的测试环境里该函数 fail-closed 返回 None，属于预期行为——
我们只断言它与行业数据可用性无关的契约（输出键、否决传播、winner 地板），
不对 P4-12 的命中与否做断言（那属于集成测试范畴）。
"""
import math

import pandas as pd
import pytest

from core.strategies import p4_tail_screener as m


# ---------------------------------------------------------------------------
# 构造工具
# ---------------------------------------------------------------------------

def make_bars(n: int = 30, *, close: float = 10.0, high: float = 10.1,
              low: float = 9.9, vol: float = 1.0e6) -> pd.DataFrame:
    """造 n 根温和上行的日线，列名对齐 ALL_55_COLS 的子集。

    均线手动给出而非计算，便于精确控制 veto / 策略分支。

    单位口径（重要，写错会误触发「尾盘偷袭」否决）：
      - rt["volume"] 单位是【股】，_today_vol_hand 会除以 100 换成【手】；
      - y["vol_ma5"] 单位是【手】。
    因此 vol_ma5 必须写 vol/100，否则两者差 100 倍，量能判断全错。
    """
    rows = []
    for i in range(n):
        px = close * (1.0 + 0.0005 * i)
        rows.append({
            "close": px,
            "open": px * 0.995,
            "high": px * (1.0 + (high / close - 1.0)),
            "low": px * (low / close),
            "volume": vol,
            "vol_ma5": vol / 100.0,
            "amount": px * vol,
            "ma5": px * 0.99,
            "ma10": px * 0.97,
            "ma20": px * 0.95,
            "ma60": px * 0.90,
            "ma20_slope_5": px * 0.001,
            "macd": px * 0.01,
            "macd_signal": px * 0.005,
            "macd_hist": px * 0.005,
            "pct_chg": 0.5,
            "circ_mv": 2_000_000.0,       # 万元 = 200 亿，过 120 亿地板
            "turnover_rate_f": 3.0,
            "winner_rate": 88.0,
            "vol_ratio": 1.5,
        })
    return pd.DataFrame(rows)


def healthy_rt(**overrides) -> dict:
    """一根"能通过全局否决"的尾盘实时快照。

    每个默认值都刻意设在健康区间内（高于所有 floor、低于所有 cap），
    单项覆盖即可精确触发对应的否决分支。
    """
    rt = {
        "price": 10.02,
        "close": 10.02,
        "pre_close": 10.0,
        "high": 10.03,          # 上影极小，避免「诱多长上影」
        "low": 9.99,
        "open": 10.0,
        "volume": 1.0e6,
        "vol_ratio": 1.5,
        "turnover_rate_f": 3.0,
        "circ_mv": 2_000_000.0,
        "winner_rate": 88.0,
        "net_main_amount": 5.0e7,   # 主力净流入（正），避免「资金暗流」
        "industry": "电子",
    }
    rt.update(overrides)
    return rt


def healthy_df(n: int = 30) -> pd.DataFrame:
    return make_bars(n)


# ---------------------------------------------------------------------------
# 1. _safe_float —— 系统的"兜底水位线"，错在这里会静默污染所有阈值判断
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw, expected", [
    (3.5, 3.5),
    ("3.5", 3.5),
    ("  12.0  ", 12.0),
    (None, 0.0),
    ("", 0.0),
    ("-", 0.0),
    ("nan", 0.0),
    ("None", 0.0),
    (float("nan"), 0.0),
    (float("inf"), float("inf")),   # 注意：inf 能通过 float()，函数不拦 inf
    ({}, 0.0),
    ([], 0.0),
])
def test_safe_float_filtering(raw, expected):
    got = m._safe_float(raw, 0.0)
    assert got == expected


def test_safe_float_custom_default():
    assert m._safe_float(None, -1.0) == -1.0
    assert m._safe_float("garbage", 42.0) == 42.0


# ---------------------------------------------------------------------------
# 2. _high_20_prev / _low_20_prev —— 2026-10-15 修过的"含当日"BUG 的守门测试
#    （原 BUG：high_20 含当日 → close > high_20 恒假 → P4-02/P4-05 永不命中）
# ---------------------------------------------------------------------------

def test_high_20_prev_excludes_current_bar():
    """当日创出 100 的新高时，_high_20_prev 必须只看前面 20 根（返回 ~11），
    否则「突破前高」条件会被当日自身满足而失真。"""
    df = make_bars(25, close=10.0, high=10.0)
    df.loc[df.index[-1], "high"] = 100.0     # 当日异常新高
    y = df.iloc[-1]
    h20 = m._high_20_prev(df, y)
    assert h20 < 50.0, f"当日 high=100 被计入前高（返回 {h20}），BUG 回归"


def test_high_20_prev_uses_column_when_present():
    df = make_bars(25)
    df["high_20_prev"] = 0.0
    df.loc[df.index[-1], "high_20_prev"] = 12.34
    assert m._high_20_prev(df, df.iloc[-1]) == pytest.approx(12.34)


def test_high_20_prev_empty_when_no_high_column():
    df = pd.DataFrame([{"close": 10.0}])
    assert m._high_20_prev(df, df.iloc[-1]) == 0.0


def test_low_20_prev_excludes_current_bar():
    """对称性测试：当日砸出 1.0 的极低点时，前低不应被当日污染。"""
    df = make_bars(25, close=10.0, low=10.0)
    df.loc[df.index[-1], "low"] = 1.0
    l20 = m._low_20_prev(df)
    assert l20 > 5.0, f"当日 low=1.0 被计入前低（返回 {l20}）"


def test_low_20_prev_empty_df():
    assert m._low_20_prev(pd.DataFrame()) == 0.0


# ---------------------------------------------------------------------------
# 3. 涨停计数 —— P4-07「连板缩量整理」的核心输入
# ---------------------------------------------------------------------------

def _bars_from_pcts(pcts, base=10.0):
    """给定逐日涨跌幅(%)序列，生成 close 序列的 DataFrame（倒数第1个即为最新）。"""
    closes = [base]
    for p in pcts:
        closes.append(closes[-1] * (1.0 + p / 100.0))
    return pd.DataFrame({"close": closes})


def test_count_consecutive_limit_up_two_days():
    # 序列末尾两天是 +10%，再往前是 +1%
    df = _bars_from_pcts([1.0, 10.0, 10.0])
    assert m._count_consecutive_limit_up(df) == 2


def test_count_consecutive_limit_up_stops_at_non_limit():
    df = _bars_from_pcts([10.0, 1.0, 10.0])   # 最新 +10%，中间 +1% 打断
    assert m._count_consecutive_limit_up(df) == 1


def test_count_consecutive_limit_up_respects_max_days():
    df = _bars_from_pcts([10.0] * 6)
    assert m._count_consecutive_limit_up(df, max_days=2) == 2


def test_count_consecutive_limit_up_short_df():
    assert m._count_consecutive_limit_up(pd.DataFrame({"close": [10.0]})) == 0


def test_has_limit_up_in_window_reports_days_ago():
    df = _bars_from_pcts([5.0, 10.0, 0.5])   # 涨停在"昨日"(距今天数=1)
    hit, days_ago = m._has_limit_up_in_window(df, lookback_days=5)
    assert hit is True and days_ago == 1


def test_has_limit_up_in_window_none():
    df = _bars_from_pcts([0.5, 0.6, 0.7])
    hit, days_ago = m._has_limit_up_in_window(df, lookback_days=5)
    assert hit is False and days_ago == -1


# ---------------------------------------------------------------------------
# 4. _macd_hist_row —— V30.10 修过的"1×/2× 双口径"BUG 守门
# ---------------------------------------------------------------------------

def test_macd_hist_row_prefers_unified_1x_scale():
    """macd_hist 合法等于 0.0 时，绝不能回退到 macd_bar（2× 口径）。
    这里让 macd_bar 给一个明显非零值，若实现回退就会返回 7.0。"""
    row = pd.Series({"macd_hist": 0.0, "macd_bar": 7.0})
    assert m._macd_hist_row(row) == pytest.approx(0.0)


def test_macd_hist_row_reads_positive_hist():
    row = pd.Series({"macd_hist": 0.35})
    assert m._macd_hist_row(row) == pytest.approx(0.35)


# ---------------------------------------------------------------------------
# 5. _pct_chg_today——把不同数据源的涨跌口径统一，错在这里所有涨幅区间判断全废
# ---------------------------------------------------------------------------

def test_pct_chg_today_uses_pre_close():
    y = healthy_df().iloc[-1]
    rt = {"price": 11.0, "pre_close": 10.0}
    assert m._pct_chg_today(rt, y, 11.0) == pytest.approx(10.0)


def test_pct_chg_today_falls_back_to_y_close():
    y = make_bars(5, close=10.0).iloc[-1]
    rt = {"price": 10.5}          # 无 pre_close
    got = m._pct_chg_today(rt, y, 10.5)
    # 以 y.close 作为前收 → 5%
    assert got == pytest.approx(5.0, abs=0.5)


def test_pct_chg_today_zero_pre_close_returns_zero():
    y = healthy_df().iloc[-1]
    assert m._pct_chg_today({"price": 10.0, "pre_close": 0.0}, y, 10.0) == 0.0


# ---------------------------------------------------------------------------
# 6. p4_global_risk_veto —— 一票否决是 P4 的"胸甲"，每个分支都该有守门测试
# ---------------------------------------------------------------------------

def test_veto_passes_on_healthy_snapshot():
    ok, reason = m.p4_global_risk_veto(healthy_df(), healthy_rt(), m.P4TailScreenerConfig())
    assert ok is True, f"健康快照被误否决: {reason}"
    assert reason == ""


def test_veto_rejects_insufficient_history():
    df = make_bars(1)
    ok, reason = m.p4_global_risk_veto(df, healthy_rt(), m.P4TailScreenerConfig())
    assert ok is False and "历史K线不足" in reason


def test_veto_rejects_missing_price():
    rt = healthy_rt(price=0.0, close=0.0)
    ok, reason = m.p4_global_risk_veto(healthy_df(), rt, m.P4TailScreenerConfig())
    assert ok is False and "有效收盘价" in reason


def test_veto_rejects_below_ma20():
    cfg = m.P4TailScreenerConfig()
    df = healthy_df()
    # ma20 = close*0.95；把现价压到 ma20 之下
    rt = healthy_rt(price=df.iloc[-1]["close"] * 0.90)
    rt["pre_close"] = rt["price"]
    ok, reason = m.p4_global_risk_veto(df, rt, cfg)
    assert ok is False and "ma20" in reason


def test_veto_rejects_tail_volume_too_thin():
    cfg = m.P4TailScreenerConfig()
    # 默认 vol_ma5=1e4 手；送 2e5 股 = 2e3 手 → 20% < 38% → 尾盘偷袭
    rt = healthy_rt(volume=2.0e5)
    ok, reason = m.p4_global_risk_veto(healthy_df(), rt, cfg)
    assert ok is False and "尾盘偷袭" in reason


def test_veto_rejects_macd_dead_cross_warning():
    cfg = m.P4TailScreenerConfig()
    df = healthy_df()
    # macd_signal<0 且 macd 向下发散
    df.loc[df.index[-1], "macd_signal"] = -0.5
    df.loc[df.index[-1], "macd"] = 0.10
    df.loc[df.index[-2], "macd"] = 0.20
    rt = healthy_rt()
    ok, reason = m.p4_global_risk_veto(df, rt, cfg)
    assert ok is False and "动能死叉" in reason


def test_veto_rejects_fund_reflow():
    cfg = m.P4TailScreenerConfig()
    rt = healthy_rt(net_main_amount=-1.0e8)   # 主力大幅净流出 + 涨幅低
    ok, reason = m.p4_global_risk_veto(healthy_df(), rt, cfg)
    assert ok is False and "资金暗流" in reason


def test_veto_rejects_small_circ_mv():
    cfg = m.P4TailScreenerConfig()
    rt = healthy_rt(circ_mv=100_000.0)        # 10 亿 < 120 亿地板
    ok, reason = m.p4_global_risk_veto(healthy_df(), rt, cfg)
    assert ok is False and "规模过小" in reason


def test_veto_rejects_st_stock():
    cfg = m.P4TailScreenerConfig()
    rt = healthy_rt(name="*ST康美")
    ok, reason = m.p4_global_risk_veto(healthy_df(), rt, cfg)
    assert ok is False and "ST" in reason


def test_veto_rejects_fake_breakout_pattern_a():
    """模式A：现价跌破开盘价、早盘冲高 ≥2%、量比放大 → 主力诱多。"""
    cfg = m.P4TailScreenerConfig()
    rt = healthy_rt(open=10.5, high=10.8, price=10.2, close=10.2, vol_ratio=2.0)
    # 保证涨幅仍在合理区间内，确保否决来自假突破而非涨幅
    rt["pre_close"] = 10.1
    ok, reason = m.p4_global_risk_veto(healthy_df(), rt, cfg)
    assert ok is False and "假突破" in reason


# ---------------------------------------------------------------------------
# 7. evaluate_p4_tail_screener —— 输出契约（下游 pipeline/推送/模拟盘全靠它）
# ---------------------------------------------------------------------------

REQUIRED_KEYS = {
    "veto_pass", "veto_reason", "strategies", "strategy_checks",
    "p4_core_screener_pass", "detail",
}


def test_evaluate_output_contract_keys():
    out = m.evaluate_p4_tail_screener(healthy_df(), healthy_rt(), m.P4TailScreenerConfig())
    assert REQUIRED_KEYS.issubset(out.keys())
    assert isinstance(out["strategies"], list)
    assert isinstance(out["strategy_checks"], dict)
    assert isinstance(out["detail"], dict)


def test_evaluate_veto_short_circuits_and_skips_strategy_checks():
    """被否决时应当提前返回：不跑任何战法，strategy_checks 为空。"""
    rt = healthy_rt(price=0.0, close=0.0)
    out = m.evaluate_p4_tail_screener(healthy_df(), rt, m.P4TailScreenerConfig())
    assert out["veto_pass"] is False
    assert out["strategies"] == []
    assert out["strategy_checks"] == {}


def test_evaluate_runs_all_registered_strategies_when_not_vetoed():
    """未被否决时，注册表里每一条战法都应产生一条 check 记录（含观察档）。"""
    out = m.evaluate_p4_tail_screener(healthy_df(), healthy_rt(), m.P4TailScreenerConfig())
    assert out["veto_pass"] is True
    checks = out["strategy_checks"]
    # 注册表覆盖 P4-01..P4-08 + P4-11 + P4-12（正选/买入档）+ P4-09/P4-10（观察档）
    expected_prefixes = [f"P4-{i:02d}" for i in range(1, 13)]
    for pref in expected_prefixes:
        assert any(k.startswith(pref) for k in checks), f"注册表缺少 {pref}"


def test_evaluate_obs_only_flag_present_and_consistent():
    out = m.evaluate_p4_tail_screener(healthy_df(), healthy_rt(), m.P4TailScreenerConfig())
    assert "p4_obs_only" in out
    # obs_only 语义：无任何正选命中且至少一条观察档命中
    if out["p4_obs_only"]:
        assert out["p4_core_screener_pass"] is False
        assert len(out["detail"].get("p4_obs_hits") or []) > 0


def test_evaluate_winner_floor_vetoes_below_threshold(monkeypatch):
    """winner_rate 机构地板：任一正选命中但 winner_rate < floor 时，
    必须整体否决（strategies 清空、veto_pass=False）。

    为避免依赖真实策略自然命中，这里 monkeypatch 注册表最简的一条战法为"恒命中"，
    精确验证地板否决逻辑本身。
    """
    cfg = m.P4TailScreenerConfig()

    def _always_hit(*_a, **_k):
        return True, "OK(stub)"

    # 让 P4-01 恒命中
    monkeypatch.setattr(m, "_strategy_bald_bull", _always_hit)
    rt = healthy_rt(winner_rate=50.0)   # 低于 winner_floor(默认82)
    out = m.evaluate_p4_tail_screener(healthy_df(), rt, cfg)
    assert out["p4_core_screener_pass"] is False
    assert out["strategies"] == []
    assert out["veto_pass"] is False
    assert "机构地板" in out["veto_reason"]


def test_evaluate_winner_floor_does_not_fire_on_missing_data(monkeypatch):
    """winner_rate 缺失(0) 时不能否决——否则数据缺失会被误当成散户高波动清空整池。"""
    cfg = m.P4TailScreenerConfig()

    def _always_hit(*_a, **_k):
        return True, "OK(stub)"

    monkeypatch.setattr(m, "_strategy_bald_bull", _always_hit)
    rt = healthy_rt(winner_rate=0.0)    # 缺失
    out = m.evaluate_p4_tail_screener(healthy_df(), rt, cfg)
    assert out["p4_core_screener_pass"] is True
    assert out["veto_pass"] is True


def test_evaluate_strategy_exception_is_isolated(monkeypatch):
    """单条战法抛异常时，不能污染其它战法结果，也不能让 evaluate 整体崩。"""
    cfg = m.P4TailScreenerConfig()

    def _boom(*_a, **_k):
        raise RuntimeError("strategy blew up")

    monkeypatch.setattr(m, "_strategy_bald_bull", _boom)
    out = m.evaluate_p4_tail_screener(healthy_df(), healthy_rt(), cfg)
    # 不应抛出；该战法在 checks 中记录为异常信息
    assert out["veto_pass"] is True
    p401 = [k for k in out["strategy_checks"] if k.startswith("P4-01")]
    assert p401, "异常战法仍应留下一条 check 记录"
    assert "异常" in out["strategy_checks"][p401[0]]


# ---------------------------------------------------------------------------
# 8. screen_p4_tail_universe —— 批量封装契约（pipeline 直接消费）
# ---------------------------------------------------------------------------

def test_screen_universe_returns_dataframe_with_contract_columns():
    rows = [
        ("000001.SZ", healthy_df(), healthy_rt()),
        ("000002.SZ", make_bars(1), healthy_rt()),   # 这条会被否决
    ]
    df = m.screen_p4_tail_universe(rows, m.P4TailScreenerConfig())
    assert isinstance(df, pd.DataFrame)
    for col in ("ts_code", "veto_pass", "veto_reason", "strategies", "p4_core_screener_pass"):
        assert col in df.columns
    assert len(df) == 2
    assert df.iloc[1]["ts_code"] == "000002.SZ"
    assert df.iloc[1]["veto_pass"] in (False, 0) or df.iloc[1]["veto_pass"] is False


def test_screen_universe_strategies_joined_by_pipe():
    df = m.screen_p4_tail_universe(
        [("000001.SZ", healthy_df(), healthy_rt())], m.P4TailScreenerConfig()
    )
    # strategies 列必须是 "|".join(list) 后的字符串
    assert isinstance(df.iloc[0]["strategies"], str)
