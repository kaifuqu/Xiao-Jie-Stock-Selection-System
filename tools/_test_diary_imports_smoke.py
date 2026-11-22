# -*- coding: utf-8 -*-
"""机构操盘日记移植战法冒烟测试（P5-28~P5-31 / P4-11）。

覆盖：
1. prepare_p5_lags 新增派生列（high_5_prev / low_5_prev / limit_cnt_5 / vol_peak20_high / vol_peak20_low）；
2. 四个 P5 mask helper 的正例/反例判定；
3. P5 动作清单登记（2026-11-19 用户定档：买入档·低吸，单发构成可交易进池）；
4. P4-11 长下影破位收回的正例/反例判定 + 已并入买入档注册表；

运行：.\_pyenv\venv\Scripts\python.exe tools\_test_diary_imports_smoke.py
"""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np
import pandas as pd

from core.strategies.p5_postmarket_screener import (
    P5PostmarketConfig,
    prepare_p5_lags,
    strategy_masks_p5,
    _p5_mask_long_hui_tou,
    _p5_mask_first_board_reclaim,
    _p5_mask_vol_peak_line,
    _p5_mask_gold_cross_pullback,
    _P5_ACTION_PRIORITY,
    p5_hits_are_actionable,
)
from core.strategies.p4_tail_screener import (
    P4TailScreenerConfig,
    _strategy_low_shadow_reclaim,
    _low_20_prev,
)

PASS = 0
FAIL = 0


def check(name, cond):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name}")


def _mk_df(n, overrides=None):
    """构造满足 mask helper 所需列的最小 DataFrame（末行为「今日」）。"""
    base = {
        "open": 10.0,
        "high": 10.5,
        "low": 9.8,
        "close": 10.2,
        "pre_close": 10.0,
        "pct_chg": 2.0,
        "vol": 1000.0,
        "vol_ratio": 1.0,
        "turnover_rate_f": 4.0,
        "circ_mv": 1_500_000.0,
        "ma5": 10.1,
        "ma10": 10.0,
        "ma20": 9.9,
        "ma60": 9.5,
        "high_20_prev": 12.0,
        "low_20_prev": 9.6,
        "high_5_prev": 10.8,
        "low_5_prev": 9.7,
        "limit_cnt_5": 1.0,
        "limit_cnt_10": 2.0,
        "pct_lag1": -2.0,
        "vol_ma5_prev": 1000.0,
        "vol_peak20_high": 10.5,
        "vol_peak20_low": 9.4,
        "ma5_lag3": 9.99,
        "ma10_lag3": 10.0,
        "_turnover_f_eff": 4.0,
    }
    base.update(overrides or {})
    return pd.DataFrame({k: [v] * n for k, v in base.items()})


def test_p5_derived_columns():
    print("[1] prepare_p5_lags 派生列")
    dates = pd.date_range("2026-08-01", periods=40, freq="B")
    rows = []
    for d in dates:
        rows.append(
            {
                "ts_code": "600000.SH",
                "trade_date": d,
                "open": 10.0, "high": 10.5, "low": 9.8, "close": 10.1,
                "pre_close": 10.0, "pct_chg": 1.0,
                "vol": 1000.0, "vol_ratio": 1.0, "turnover_rate_f": 2.0,
                "circ_mv": 1_000_000.0, "ma5": 10.0, "ma10": 9.9, "ma20": 9.8, "ma60": 9.5,
                "vol_ma5": 900.0, "vol_ma10": 900.0, "vol_ma20": 900.0,
                "ma20_slope_5": 0.5, "high_20": 10.6, "low_60": 9.0,
                "macd": 0.1, "macd_signal": 0.05, "atr_pct": 2.0, "bias_20": 1.0,
                "pe_ttm": 25.0, "pb": 2.0, "ps_ttm": 3.0, "dv_ratio": 1.0,
                "net_main_amount": 1e6, "inst_net_buy": 1e6,
                "cost_50th": 9.9, "cost_95th": 10.4, "winner_rate": 80.0,
                "limit_times": 0, "strth": 0.1,
            }
        )
    # 让第 25 根成为近 20 日高量柱
    rows[25]["vol"] = 5000.0
    rows[25]["high"] = 11.0
    rows[25]["low"] = 9.0
    raw = pd.DataFrame(rows)
    prep = prepare_p5_lags(raw)
    for col in ("high_5_prev", "low_5_prev", "limit_cnt_5", "vol_peak20_high", "vol_peak20_low"):
        check(f"列 {col} 存在", col in prep.columns)
    last = prep.iloc[-1]
    check("高量柱顶映射正确(11.0)", abs(float(last["vol_peak20_high"]) - 11.0) < 1e-9)
    check("高量柱底映射正确(9.0)", abs(float(last["vol_peak20_low"]) - 9.0) < 1e-9)
    # 全量 masks 可跑通且四个新 mask 都在
    masks = strategy_masks_p5(prep, P5PostmarketConfig())
    for name in ("P5-28·★龙回头下影承接", "P5-29·★首板回踩情绪点", "P5-30·★高量柱攻防线", "P5-31·★金叉共振回踩"):
        check(f"mask {name} 已注册", name in masks and len(masks[name]) == len(prep))


def test_p5_masks():
    print("[2] P5 四条 mask 判定")
    cfg = P5PostmarketConfig()

    # P5-28 龙回头：第一波 28%+，长下影（下影 0.6 ≥ 实体 0.2×2=0.4），收红，缩量，站上 ma20
    df = _mk_df(
        1,
        {"open": 10.0, "high": 10.2, "low": 9.4, "close": 10.1, "pre_close": 10.0,
         "vol": 800.0, "vol_ma5_prev": 1000.0},
    )
    check("P5-28 正例", bool(_p5_mask_long_hui_tou(df, cfg).iloc[0]))
    df2 = _mk_df(1, {"low": 9.95, "high": 10.2, "open": 10.0, "close": 10.1, "vol": 990.0})
    check("P5-28 反例(无下影)", not bool(_p5_mask_long_hui_tou(df2, cfg).iloc[0]))

    # P5-29 首板回踩：近 5 日有板、昨日非涨停、缩量、收盘在中值上方
    df = _mk_df(1, {"close": 10.3, "vol": 700.0, "vol_ma5_prev": 1000.0})
    check("P5-29 正例", bool(_p5_mask_first_board_reclaim(df, cfg).iloc[0]))
    df2 = _mk_df(1, {"close": 10.3, "vol": 950.0})  # 未缩量
    check("P5-29 反例(放量)", not bool(_p5_mask_first_board_reclaim(df2, cfg).iloc[0]))
    df3 = _mk_df(1, {"close": 10.3, "circ_mv": 4_000_000.0})  # 市值 400 亿超限
    check("P5-29 反例(市值超300亿)", not bool(_p5_mask_first_board_reclaim(df3, cfg).iloc[0]))

    # P5-30 高量柱：缩量回踩安全线(10.5)并收回，未破实底(9.4)
    df = _mk_df(1, {"open": 10.4, "high": 10.6, "low": 10.4, "close": 10.55, "vol_ratio": 0.9})
    check("P5-30 正例", bool(_p5_mask_vol_peak_line(df, cfg).iloc[0]))
    df2 = _mk_df(1, {"low": 10.4, "close": 10.3, "vol_ratio": 0.9})  # 未收回安全线
    check("P5-30 反例(未收回)", not bool(_p5_mask_vol_peak_line(df2, cfg).iloc[0]))

    # P5-31 金叉回踩：ma5>ma10 且 3 日前 ma5<=ma10，低点触及 ma5 带内，缩量，站回 ma10
    df = _mk_df(
        1,
        {"ma5": 10.1, "ma10": 10.0, "ma5_lag3": 9.95, "ma10_lag3": 10.0,
         "low": 10.05, "close": 10.08, "open": 10.05, "vol_ratio": 0.8},
    )
    check("P5-31 正例", bool(_p5_mask_gold_cross_pullback(df, cfg).iloc[0]))
    df2 = _mk_df(
        1,
        {"ma5": 10.1, "ma10": 10.0, "ma5_lag3": 10.05, "ma10_lag3": 10.0,  # 非近期金叉
         "low": 10.05, "close": 10.08, "open": 10.05, "vol_ratio": 0.8},
    )
    check("P5-31 反例(金叉过久)", not bool(_p5_mask_gold_cross_pullback(df2, cfg).iloc[0]))

    # 2026-11-19 用户定档：P5-28~P5-31 直接买入档（低吸），单发构成可交易进池
    lab_map = {k: lab for k, lab in _P5_ACTION_PRIORITY}
    for name in ("P5-28·★龙回头下影承接", "P5-29·★首板回踩情绪点", "P5-30·★高量柱攻防线", "P5-31·★金叉共振回踩"):
        check(f"动作清单登记(低吸) {name}", lab_map.get(name) == "低吸")
    check(
        "买入档单发可进池",
        p5_hits_are_actionable(["P5-28·★龙回头下影承接", "P5-30·★高量柱攻防线"]),
    )
    check(
        "观察档口径仍保留给 P5-26/27",
        not p5_hits_are_actionable(["P5-26·★首板低开候补", "P5-27·★龙头首阴低吸"]),
    )


def test_p4_low_shadow():
    print("[3] P4-11 长下影破位收回")
    cfg = P4TailScreenerConfig()
    n = 25
    base = {
        "open": 10.0, "high": 10.2, "low": 9.9, "close": 10.0, "pre_close": 10.0,
        "pct_chg": 0.0, "vol": 1000.0, "vol_ratio": 1.0, "turnover_rate_f": 3.0,
        "circ_mv": 1_000_000.0, "ma5": 10.0, "ma10": 9.9, "ma20": 9.8, "ma60": 9.0,
        "vol_ma5": 900.0, "macd": 0.1, "macd_signal": 0.05,
        "cost_50th": 10.0, "cost_95th": 10.3, "winner_rate": 85.0,
        "net_main_amount": 1e6,
    }
    df = pd.DataFrame({k: [v] * n for k, v in base.items()})
    supp = _low_20_prev(df)
    check("20日支撑 = 9.9", abs(supp - 9.9) < 1e-9)
    y = df.iloc[-1]

    rt_ok = {"price": 9.95, "open": 10.0, "high": 10.1, "low": 9.4, "vol_ratio": 1.8}
    ok, msg = _strategy_low_shadow_reclaim(
        df, rt_ok, y, cfg, close_live=9.95, pct=-0.5, low_d=9.4
    )
    check(f"P4-11 正例通过 msg={msg}", ok)

    rt_no_break = {"price": 9.95, "open": 10.0, "high": 10.1, "low": 9.89, "vol_ratio": 1.8}
    ok2, _ = _strategy_low_shadow_reclaim(
        df, rt_no_break, y, cfg, close_live=9.95, pct=-0.5, low_d=9.89
    )
    check("P4-11 反例(未破位)", not ok2)

    rt_no_reclaim = {"price": 9.70, "open": 10.0, "high": 10.1, "low": 9.4, "vol_ratio": 1.8}
    ok3, _ = _strategy_low_shadow_reclaim(
        df, rt_no_reclaim, y, cfg, close_live=9.70, pct=-3.0, low_d=9.4
    )
    check("P4-11 反例(未收回)", not ok3)

    rt_no_vol = {"price": 9.95, "open": 10.0, "high": 10.1, "low": 9.4, "vol_ratio": 0.6}
    ok4, _ = _strategy_low_shadow_reclaim(
        df, rt_no_vol, y, cfg, close_live=9.95, pct=-0.5, low_d=9.4
    )
    check("P4-11 反例(缩量不算诱空)", not ok4)

    # 2026-11-19 定档：P4-11 已从 obs 观察档移入正选注册表（obs_strats 之前出现）
    import inspect
    from core.strategies.p4_tail_screener import evaluate_p4_tail_screener
    _src = inspect.getsource(evaluate_p4_tail_screener)
    _main_block = _src.split("obs_strats = [")[0]
    check("P4-11 已并入正选(买入档)注册表", "P4-11·★长下影破位收回" in _main_block)


if __name__ == "__main__":
    test_p5_derived_columns()
    test_p5_masks()
    test_p4_low_shadow()
    print(f"\n== 结果: PASS={PASS} FAIL={FAIL} ==")
    sys.exit(0 if FAIL == 0 else 1)
