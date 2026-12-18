# -*- coding: utf-8 -*-
"""tools/test_exit_rules_v2.py — 退出阶梯 v2 纯函数单测（不连网络 / 不写库）。

覆盖八类（五组性质测试 + 结构位/清洗/golden 三组回归）：
1) ATR14 防前视（买入日当日 bar 的极端振幅不得进入 ATR）；
2) 止损宽度 = max(k×ATR, 结构距离) 且封顶 4.5%，capped 标签如实；
3) 仓位 = (净值×0.6%)/宽度，单票上限钳制 + 100 股取整；
4) 分批取整（<300 股不分批；1/3 向下取整到 100 股；剩余 ≥1 手）；
5) 移动止盈 / 含费移成本 / 移成本开盘判定；
6) 结构位距离定版口径（前 20 根最低 low vs 收盘 MA，支撑高于入场价记 0）；
7) 坏 bar 清洗（high=low=0 的脏行不得放大 ATR）；
8) golden-value 回归（固定 K 线 → 精确 ATR/宽度/股数/每腿分配，防重构数值漂移）。
   **T8 是契约测试：参数一变它必然失败，这是信号不是噪声——改 golden 值必须同步修改
   docs/PLAN_EXIT_LADDER_V2_20261120.md 并在提交说明里给出理由，禁止当"过期断言"随手改绿。**
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.paper_trading.exit_rules_v2 import (  # noqa: E402
    atr_pct,
    atr_wilder_prior,
    breakeven_exit_decision,
    breakeven_stop,
    plan_sell_legs,
    position_shares,
    sanitize_bars,
    stop_width,
    stop_width_detail,
    structural_distance_pct,
    trailing_stop,
)


def build_bars(n, base=10.0, rng=0.20):
    """n 根常规 bar：high=base+rng, low=base-rng, close=base。"""
    highs = [base + rng] * n
    lows = [base - rng] * n
    closes = [base] * n
    return highs, lows, closes


def t1_atr_no_lookahead():
    n = 20
    highs, lows, closes = build_bars(n)
    # 买入日 bar（下标 20）给出极端振幅：不得影响 ATR
    crash_highs = highs + [40.0]
    crash_lows = lows + [0.5]
    crash_closes = closes + [1.0]
    atr_ref = atr_wilder_prior(highs, lows, closes, asof_counter=20)
    atr_entry = atr_wilder_prior(crash_highs, crash_lows, crash_closes, asof_counter=20)
    assert abs(atr_ref - atr_entry) < 1e-12, f"前视泄漏: {atr_ref} vs {atr_entry}"
    # 换一天买入日 bar 的另一种极端值 → 仍不变
    huge_highs = highs + [100.0]
    huge_lows = lows + [-90.0]
    huge_closes = closes + [5.0]
    atr_entry2 = atr_wilder_prior(huge_highs, huge_lows, huge_closes, asof_counter=20)
    assert abs(atr_ref - atr_entry2) < 1e-12, "买入日振幅仍然泄漏进 ATR"
    # 手算对照：常规 bar 的单边 TR = max(0.4, 0.2, 0.2) = 0.4
    assert abs(atr_ref - 0.40) < 1e-9, f"ATR 手算不符: {atr_ref}"
    # 数据不足 → 0（调用方必须拒绝开仓）
    assert atr_wilder_prior(highs[:5], lows[:5], closes[:5], asof_counter=5) == 0.0
    print("T1 ATR 防前视      OK")


def t2_stop_width_cap():
    # 高波动 4% ATR 的票：4.8% → 封顶 4.5%（不允许剪到 −3%）
    w = stop_width(0.04, 0.022)
    assert abs(w - 0.045) < 1e-12, w
    # 低波动但结构位远：取结构位
    w = stop_width(0.015, 0.022)
    assert abs(w - 0.022) < 1e-12, w
    # 常规：k×ATR 大于结构位
    w = stop_width(0.025, 0.020)
    assert abs(w - 0.030) < 1e-12, w
    # 双零 → 0（拒绝开仓信号）
    assert stop_width(0.0, 0.0) == 0.0
    print("T2 宽度封顶        OK")


def t3_position_sizing():
    # 宽度 4.5%：raw=1e6*0.006/(10*0.045)=13333 股=13.3 万 > 单票上限 10 万 → 10000 股
    assert position_shares(1_000_000, 10.0, 0.045) == 10_000
    # 宽度 2%：raw=30000 股 > 上限 → 仍 10000 股
    assert position_shares(1_000_000, 10.0, 0.020) == 10_000
    # 高价票：宽度 3%，价格 100 → raw=2000 股=20 万 > 10 万 → 1000 股
    assert position_shares(1_000_000, 100.0, 0.030) == 1_000
    # 未触上限的路径：净值 20 万，价格 30，宽度 4% → raw=1000 股(3 万) ≤ 上限 2 万? 不，上限=2 万=666 股 → 600
    assert position_shares(200_000, 30.0, 0.040) == 600
    # 零参数 → 0
    assert position_shares(0, 10.0, 0.03) == 0
    print("T3 仓位公式        OK")


def t4_partial_rounding():
    # 200 股：不分批
    plan = plan_sell_legs(200, 10.0, 0.03)
    assert plan["mode"] == "single", plan
    # 300 股：(100, 100, 剩 100)
    plan = plan_sell_legs(300, 10.0, 0.03)
    assert plan["mode"] == "split"
    assert plan["leg1"][1] == 100 and plan["leg2"][1] == 100 and plan["remainder_qty"] == 100, plan
    # 1000 股：300/300/400
    plan = plan_sell_legs(1000, 10.0, 0.03)
    assert plan["leg1"][1] == 300 and plan["leg2"][1] == 300 and plan["remainder_qty"] == 400, plan
    # 350 股：100/100/150（1/3=116 → floor 100）
    plan = plan_sell_legs(350, 10.0, 0.03)
    assert plan["leg1"][1] == 100 and plan["leg2"][1] == 100 and plan["remainder_qty"] == 150, plan
    # 触发价与 R 倍数一致：宽度 3% → leg1=+2.4%，leg2=+4.5%
    plan = plan_sell_legs(1000, 10.0, 0.03)
    assert abs(plan["leg1"][0] - 10.24) < 1e-9, plan["leg1"]
    assert abs(plan["leg2"][0] - 10.45) < 1e-9, plan["leg2"]
    # 任何 split 计划的剩余必须 ≥1 手
    for sh in (300, 301, 350, 400, 500, 999, 1001):
        p = plan_sell_legs(sh, 10.0, 0.03)
        total = p["leg1"][1] + p["leg2"][1] + p["remainder_qty"]
        assert total == sh and p["remainder_qty"] >= 100, (sh, p)
    print("T4 分批取整        OK")


def t5_trailing_and_breakeven():
    s = trailing_stop(12.0, 0.5)
    assert abs(s - 11.25) < 1e-9, s                     # 12 − 1.5×0.5
    assert trailing_stop(12.0, 0.5, floor_price=11.5) == 11.5  # 成本底托住
    be = breakeven_stop(10.0)
    assert abs(be - 10.05) < 1e-9, be                   # 含 0.5% 来回费用
    # 移成本执行语义：次日开盘 ≤ 含费成本 → 开盘即走
    assert breakeven_exit_decision(10.03, be) is True
    assert breakeven_exit_decision(10.06, be) is False
    print("T5 移动止盈/移成本 OK")


def t6_structural_distance_and_capped():
    # 20 根前序 bar：low=9.7，close=9.9，high=10.0；入场价 10.0
    highs = [10.0] * 20
    lows = [9.7] * 20
    closes = [9.9] * 20
    dist = structural_distance_pct(10.0, highs, lows, closes, asof_counter=20)
    assert abs(dist - 0.01) < 1e-12, dist               # 支撑=max(9.7, MA 9.9)=9.9
    # 支撑高于入场价（无下方结构）→ 距离记 0
    highs2 = [10.4] * 20
    lows2 = [10.1] * 20
    closes2 = [10.3] * 20
    assert structural_distance_pct(10.0, highs2, lows2, closes2, asof_counter=20) == 0.0
    # 数据不足 → 0（fail-closed）
    assert structural_distance_pct(10.0, highs[:10], lows[:10], closes[:10], asof_counter=10) == 0.0
    # capped 标签：ATR 4% → raw 4.8% → capped=True，宽度 4.5%
    d = stop_width_detail(0.04, 0.02)
    assert d["capped"] is True and abs(d["width"] - 0.045) < 1e-12, d
    # 未触顶：ATR 2% + 结构 1% → raw 2.4% → capped=False
    d2 = stop_width_detail(0.02, 0.01)
    assert d2["capped"] is False and abs(d2["width"] - 0.024) < 1e-12, d2
    print("T6 结构位/capped   OK")


def t7_bad_bar_sanitize():
    highs, lows, closes = build_bars(20)                 # high 10.2 / low 9.8 / close 10.0，TR=0.4
    # 在历史窗口插入一根 high=low=close=0 的脏行（下标 20，作为买入日前最后一根）
    bad_h = highs + [0.0]
    bad_l = lows + [0.0]
    bad_c = closes + [0.0]
    ch, cl, cc, dropped = sanitize_bars(bad_h, bad_l, bad_c)
    assert dropped == 1 and len(cc) == 20, (dropped, len(cc))
    atr_clean = atr_wilder_prior(highs, lows, closes, asof_counter=20)
    atr_with_bad = atr_wilder_prior(bad_h, bad_l, bad_c, asof_counter=21)
    assert abs(atr_clean - atr_with_bad) < 1e-12, f"脏 bar 污染 ATR: {atr_clean} vs {atr_with_bad}"
    assert abs(atr_clean - 0.40) < 1e-9, atr_clean      # 脏行被丢弃，TR 仍 0.4
    print("T7 坏 bar 清洗     OK")


def t8_golden_values():
    # golden 序列：16 根 bar，high=10.2 / low=10.0 / close=10.1 → TR=0.2 恒定
    n = 16
    highs = [10.2] * n
    lows = [10.0] * n
    closes = [10.1] * n
    atr_abs = atr_wilder_prior(highs, lows, closes, asof_counter=n)
    assert abs(atr_abs - 0.2) < 1e-12, atr_abs
    assert abs(atr_pct(atr_abs, 10.0) - 0.02) < 1e-12
    # 结构位：lows 全 10.0、closes 全 10.1 → 支撑 10.1 > 入场 10.0 → 0
    dist = structural_distance_pct(10.0, highs, lows, closes, asof_counter=n)
    assert dist == 0.0, dist
    # 宽度：max(1.2×0.02, 0) = 0.024，未触顶
    d = stop_width_detail(atr_pct(atr_abs, 10.0), dist)
    assert abs(d["width"] - 0.024) < 1e-12 and d["capped"] is False, d
    assert abs(stop_width(atr_pct(atr_abs, 10.0), dist) - 0.024) < 1e-12
    # 仓位：净值 100 万、价格 10、宽度 0.024 → raw 25000 股 > 上限 10000 股
    assert position_shares(1_000_000, 10.0, 0.024) == 10_000
    # 每腿分配：1000 股 → 300/300/400；触发价精确到 1e-9
    p = plan_sell_legs(1000, 10.0, 0.024)
    assert p["leg1"][1] == 300 and p["leg2"][1] == 300 and p["remainder_qty"] == 400, p
    assert abs(p["leg1"][0] - 10.192) < 1e-9 and abs(p["leg2"][0] - 10.36) < 1e-9, p
    # 移动止盈：高点 10.8、ATR 0.2 → 10.5；含费成本 10.05
    assert abs(trailing_stop(10.8, 0.2) - 10.5) < 1e-9
    assert abs(breakeven_stop(10.0) - 10.05) < 1e-9
    print("T8 golden-value    OK")


def main():
    t1_atr_no_lookahead()
    t2_stop_width_cap()
    t3_position_sizing()
    t4_partial_rounding()
    t5_trailing_and_breakeven()
    t6_structural_distance_and_capped()
    t7_bad_bar_sanitize()
    t8_golden_values()
    print("ALL PASS · exit_rules_v2 单测通过（T1–T8）")


if __name__ == "__main__":
    main()
