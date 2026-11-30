# -*- coding: utf-8 -*-
"""第二批 C/D/E 契约测试（2026-12）。

C. cb_cooldown 熔断冷却状态机：触发→冷却禁开→期满恢复；状态随库路径隔离。
D. CI 真实逐笔：go_live_gate 优先用真实逐笔样本，聚合近似必须标记降级口径。
E. exit_mode 默认值：回测工具出场口径从模拟盘配置同源取。
"""
import datetime as _d
import math

from core.paper_trading import risk_gate as rg


def _day_gap(a, b):
    da = _d.datetime.strptime(a, "%Y%m%d").date()
    db = _d.datetime.strptime(b, "%Y%m%d").date()
    return (db - da).days


def test_cb_cooldown_window_and_expiry():
    trip = {"trip_date": "20260105", "reason": "CB_STREAK(连亏 3)"}
    r1 = rg.cb_cooldown_check(trip=trip, today="20260106", cooldown_days=2, day_index_fn=_day_gap)
    assert r1["active"] is True and r1["expired"] is False
    r2 = rg.cb_cooldown_check(trip=trip, today="20260107", cooldown_days=2, day_index_fn=_day_gap)
    assert r2["active"] is False and r2["expired"] is True


def test_cb_cooldown_disabled_paths():
    trip = {"trip_date": "20260105", "reason": "x"}
    assert rg.cb_cooldown_check(trip={}, today="20260106", cooldown_days=2)["active"] is False
    assert rg.cb_cooldown_check(trip=trip, today="20260105", cooldown_days=0)["active"] is False


def test_cb_cooldown_calendar_unavailable_conservative():
    trip = {"trip_date": "20260105", "reason": "x"}
    same = rg.cb_cooldown_check(trip=trip, today="20260105", cooldown_days=2, day_index_fn=None)
    assert same["active"] is True
    nxt = rg.cb_cooldown_check(trip=trip, today="20260106", cooldown_days=2, day_index_fn=None)
    assert nxt["active"] is False and nxt["expired"] is True


def test_cb_state_roundtrip(tmp_path, monkeypatch):
    import data.db_core._connection as conn

    monkeypatch.setattr(conn, "db_path", str(tmp_path / "quant_data.duckdb"))
    assert rg.load_cb_trip() == {}
    rg.save_cb_trip("20260105", "CB_DAILY(-2.6% <= -2.5%)")
    st = rg.load_cb_trip()
    assert st["trip_date"] == "20260105" and "CB_DAILY" in st["reason"]
    assert str(tmp_path) in rg._cb_state_path()
    rg.clear_cb_trip()
    assert rg.load_cb_trip() == {}


def test_ci_lower_bound_sanity():
    from core.go_live_gate import ci_lower_bound

    assert ci_lower_bound([1.0] * 60) > 0
    assert ci_lower_bound([3.0, -9.0] * 30) < 0
    assert ci_lower_bound([1.0]) is None
    vals = [1.0, 2.0, 3.0, 4.0]
    m = sum(vals) / 4
    var = sum((x - m) ** 2 for x in vals) / 3
    assert abs(ci_lower_bound(vals) - (m - 1.645 * math.sqrt(var / 4))) < 1e-9


def test_go_live_gate_prefers_real_trade_pcts():
    from core import go_live_gate as gl

    report = {
        "available": True,
        "summary": {"n_trades": 60, "win_rate": 55.0, "avg_pnl_pct": 1.2, "profit_factor": 1.6},
        "pessimistic": {
            "summary": {"n_trades": 60, "win_rate": 52.0, "avg_pnl_pct": 0.8, "profit_factor": 1.4},
            "poll_lag_slippage_pct": 0.5,
            "trade_pcts": [5.0, -4.0] * 30,
        },
        "rows": [],
    }
    v = gl.evaluate(None, report=report, independent_days=31)
    assert v["metrics"]["ci_basis"] == "per_trade"
    assert v["metrics"]["ci_lower_95"] < 0


def test_go_live_gate_fallback_marks_approx():
    from core import go_live_gate as gl

    report = {
        "available": True,
        "summary": {"n_trades": 40, "win_rate": 50.0, "avg_pnl_pct": 1.0, "profit_factor": 1.5},
        "pessimistic": {"summary": {"n_trades": 40, "win_rate": 50.0,
                                    "avg_pnl_pct": 1.0, "profit_factor": 1.5}},
        "rows": [{"strategy_id": "P5-01", "n": 40, "avg_pnl_pct": 1.0}],
    }
    v = gl.evaluate(None, report=report, independent_days=31)
    assert v["metrics"]["ci_basis"] == "aggregate_approx"


def test_stop_rule_config_default_legacy_but_paper_atr():
    from core.stop_rule_backtest import StopRuleConfig, exit_cfg_kwargs_from_paper

    assert StopRuleConfig().exit_mode == "legacy"

    class P:
        exit_mode = "atr"

    assert StopRuleConfig(**exit_cfg_kwargs_from_paper(P())).exit_mode == "atr"
