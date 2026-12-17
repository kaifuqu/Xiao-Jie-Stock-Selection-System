"""验证层单测：统计 / 门禁 / walk-forward / 成本 / 指标 / 证据 / 日历守卫。"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.validation import (
    ValidationConfig, evaluate_gates, assert_live_allowed, GateRejected,
    bootstrap_ci_mean, bootstrap_ci_mean_clustered, wilson_interval,
    purged_kfold_splits, deflated_pass_threshold,
    walk_forward_stability, check_param_robustness,
    compute_fee, effective_stamp_tax_rate,
    twr, top_concentration,
    build_evidence, attach_evidence, evidence_of,
    check_trade_dates,
)


def _synth_trades():
    dates = ["20250102", "20250301", "20250501", "20250701", "20250901", "20251101",
             "20260105", "20260302", "20260504", "20260701", "20260901", "20261102"]
    trades = []
    for i, d in enumerate(dates):
        pos = 0.5 + 0.1 * i
        for _ in range(4):
            trades.append({"entry_date": d, "exit_date": d, "pnl_pct": pos, "code": "A", "pool": "p5", "strategy": "x"})
        trades.append({"entry_date": d, "exit_date": d, "pnl_pct": -0.4, "code": "A", "pool": "p5", "strategy": "x"})
    return trades


def _lenient_cfg():
    return ValidationConfig(
        min_trades=20, min_independent_days=8, min_sample_years=1.0,
        yearly_min_trades=3, pessimistic_extra_cost_pct=0.3, min_profit_factor=1.0,
        max_drawdown_pct=100.0, top1_profit_share_max=1.0, top3_profit_share_max=1.0,
        require_benchmark_excess=False, require_param_robust=True,
        min_oos_trades=5, clustered_bootstrap=True, bootstrap_iters=500,
    )


def test_bootstrap_ci_bounds():
    xs = [1.0, 2.0, 3.0, 2.5, 1.5, 2.2, 2.8]
    m, lo, hi = bootstrap_ci_mean(xs, iters=500, seed=7)
    assert lo <= m <= hi
    # 聚类版：按簇整簇重抽样
    clusters = ["d1", "d1", "d2", "d2", "d3", "d3", "d4"]
    m2, lo2, hi2 = bootstrap_ci_mean_clustered(xs, clusters, iters=500, seed=7)
    assert lo2 <= m2 <= hi2


def test_wilson_and_kfold():
    p, lo, hi = wilson_interval(30, 50)
    assert 0.0 <= lo <= p <= hi <= 1.0
    splits = purged_kfold_splits(20, k=4, embargo=1)
    assert len(splits) == 4
    for train, test in splits:
        assert test and train
        assert set(train).isdisjoint(set(test))


def test_deflated_threshold_monotonic():
    t1 = deflated_pass_threshold(1)
    t10 = deflated_pass_threshold(10)
    t69 = deflated_pass_threshold(69)
    assert t1 < t10 < t69


def test_gates_pass_with_full_evidence():
    cfg = _lenient_cfg()
    trades = _synth_trades()
    report = evaluate_gates(
        trades, cfg,
        data_contract={"passed": True},
        perturbation={"robust": True, "worst_expectancy": 0.1},
        preregistered=True, n_trials=1,
        oos_report={"passed": True, "oos_trades": len(trades), "detail": "ok"},
        expected={"config_hash": "h", "rule_version": "v", "strategy_params": "p"},
        actual={"config_hash": "h", "rule_version": "v", "strategy_params": "p"},
        live_approved=True,
    )
    assert report.verdict == "PASS", report.failing
    assert_live_allowed(report)  # 不抛异常


def test_gates_reject_without_approval():
    cfg = _lenient_cfg()
    trades = _synth_trades()
    report = evaluate_gates(
        trades, cfg,
        data_contract={"passed": True}, perturbation={"robust": True},
        preregistered=True, n_trials=1,
        oos_report={"passed": True, "oos_trades": len(trades)},
        expected={"config_hash": "h", "rule_version": "v", "strategy_params": "p"},
        actual={"config_hash": "h", "rule_version": "v", "strategy_params": "p"},
        live_approved=False,
    )
    assert report.verdict == "REJECT"
    assert "human_live_approval" in report.failing
    try:
        assert_live_allowed(report)
        raise AssertionError("应当抛 GateRejected")
    except GateRejected:
        pass


def test_gates_no_loss_is_not_pass():
    cfg = _lenient_cfg()
    trades = [{"entry_date": "20250102", "pnl_pct": 1.0}] * 25  # 全为正，无亏损样本
    report = evaluate_gates(
        trades, cfg, data_contract={"passed": True}, perturbation={"robust": True},
        preregistered=True, n_trials=1, oos_report={"passed": True, "oos_trades": 25},
        expected={"config_hash": "h", "rule_version": "v", "strategy_params": "p"},
        actual={"config_hash": "h", "rule_version": "v", "strategy_params": "p"},
        live_approved=True,
    )
    assert report.verdict == "REJECT"
    assert "profit_factor" in report.failing


def test_gates_metrics_inconsistency_caught():
    cfg = _lenient_cfg()
    trades = _synth_trades()
    report = evaluate_gates(trades, cfg, metrics={"n_trades": 999},
                            data_contract={"passed": True}, perturbation={"robust": True},
                            preregistered=True, n_trials=1,
                            oos_report={"passed": True, "oos_trades": len(trades)},
                            expected={"config_hash": "h", "rule_version": "v", "strategy_params": "p"},
                            actual={"config_hash": "h", "rule_version": "v", "strategy_params": "p"},
                            live_approved=True)
    assert "metrics_trades_consistency" in report.failing


def test_walkforward_stability():
    cfg = _lenient_cfg()
    stable = walk_forward_stability(_synth_trades(), cfg, n_folds=3, min_per_fold=3, required_positive_ratio=0.6)
    assert stable["passed"] is True, stable
    # 造一段大幅亏损的窗口 → 稳定性下降
    trades = _synth_trades()
    for t in trades:
        if t["entry_date"] >= "20260901":
            t["pnl_pct"] = -3.0
    unstable = walk_forward_stability(trades, cfg, n_folds=3, min_per_fold=3, required_positive_ratio=0.8)
    assert unstable["passed"] is False, unstable


def test_param_robustness():
    def eval_fn(params):
        # 期望随 param 增大而下降；扰动到很大时翻负
        p = params.get("score_bar", 40.0)
        return {"expectancy": 5.0 - 0.2 * (p - 40.0)}

    assert check_param_robustness(eval_fn, {"score_bar": 40.0}, delta_pct=0.2)["robust"] is True
    assert check_param_robustness(eval_fn, {"score_bar": 40.0}, delta_pct=0.2)["robust"] is True
    # 增大到导致翻负的场景
    def eval_bad(params):
        p = params.get("score_bar", 40.0)
        return {"expectancy": 0.2 - 0.1 * (p - 40.0)}
    assert check_param_robustness(eval_bad, {"score_bar": 40.0}, delta_pct=0.2)["robust"] is False


def test_stamp_tax_boundary():
    assert effective_stamp_tax_rate("2023-08-25") < effective_stamp_tax_rate("2023-08-28") or \
        float(effective_stamp_tax_rate("2023-08-25")) > float(effective_stamp_tax_rate("2023-08-28"))
    before = compute_fee(10.0, 1000, "SELL", commission_rate=0.0003, trade_date="2023-08-25")
    after = compute_fee(10.0, 1000, "SELL", commission_rate=0.0003, trade_date="2023-09-01")
    # 卖方印花税按成交日切换：2023-08-28 前 0.1%（10 元），之后 0.05%（5 元）
    assert float(before.stamp_tax) >= float(after.stamp_tax)
    assert float(before.total) > float(after.total)


def test_twr_and_concentration():
    pts = [{"total": 100.0, "flow": 0.0}, {"total": 110.0, "flow": 0.0},
           {"total": 120.0, "flow": 50.0}]  # 第三个周期含 50 入金
    res = twr(pts)
    assert abs(res["index"] - 1.10 * (120.0 / (110.0 + 50.0)) ) < 1e-9
    assert top_concentration([1.0, 1.0, 1.0, -1.0], 1) == 1.0 / 3.0


def test_evidence_roundtrip():
    ev = build_evidence("v2026-12-01A", config={"a": 1})
    row = attach_evidence({"code": "A"}, ev)
    got = evidence_of(row)
    assert got["rule_version"] == "v2026-12-01A"
    assert got["config_hash"]


def test_calendar_guard_weekend():
    res = check_trade_dates(["2023-01-07"])  # 周六
    assert res["passed"] is False
    res2 = check_trade_dates(["2026-12-17"])  # 周四
    assert res2["passed"] is True
