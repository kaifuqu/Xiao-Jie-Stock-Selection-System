# -*- coding: utf-8 -*-
"""2026-12-21 升级计划（Freeze v2）回归：编号扫描、护照门禁、四桶归因、配置化阈值、前进样本闸。"""
from pathlib import Path
import json
import hashlib

import pytest

from core.observation.passport import make_passport, evaluate_passport, shadow_mode
from core.paper_trading.sleeve_attribution import classify_sleeve, build_rows_for_day, NEW_SIX
from core.paper_trading.schema import ALL_TABLES
from tools.config_strategy_id_scan import scan_config
from tools.research_forward_paper import _is_forward_eligible, _refresh_ok


def test_config_strategy_id_scan_whitelists_vwap_mask(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text("strategies:\n  p5:\n    score: 1.0\n    ok: P5-00\n    bad: P5-34\n", encoding="utf-8")
    out = scan_config(p)
    assert out["ok"] is False
    assert [x["value"] for x in out["findings"]] == ["P5-34"]
    p.write_text("strategies:\n  p5:\n    ok: P5-00\n    ok2: P5-31\n", encoding="utf-8")
    assert scan_config(p)["ok"] is True


def test_passport_expected_date_and_shadow_window():
    p = make_passport(source="daily_data", trade_date="20261221", coverage_ratio=1.0)
    assert evaluate_passport(p, expected_trade_date="20261221")["permission"] == "buy"
    assert evaluate_passport(p, expected_trade_date="20261222")["permission"] == "data_insufficient"
    assert evaluate_passport(make_passport(source="x", trade_date="20261221"))["permission"] == "data_insufficient"
    assert shadow_mode("20261221") is True and shadow_mode("20261223") is True
    assert shadow_mode("20261224") is False


def test_sleeve_four_buckets_and_p5_00_strip():
    assert classify_sleeve("P4-18", "p4") == "new"
    assert classify_sleeve("P5-29,P5-00", "p5") == "new"
    assert classify_sleeve("P5-29,P5-01", "p5") == "mixed"
    assert classify_sleeve("P5-01", "p5") == "legacy"
    assert classify_sleeve("P6L-01", "p6_longterm") == "long"
    assert all(x not in NEW_SIX for x in ("P5-01", "P5-02"))
    assert "paper_sleeve_attribution" in ALL_TABLES


def test_sleeve_rows_from_memory_schema():
    import duckdb
    from core.paper_trading.schema import ensure_paper_tables

    con = duckdb.connect(":memory:")
    ensure_paper_tables(con, migrate=True)
    con.execute(
        "INSERT INTO paper_position (account_id, code, name, pool, strategy_ids, shares, last_price, net_cost, unrealized_pnl) "
        "VALUES ('PAPER_MAIN','600000','A','p4','P4-18',100,11.0,1000.0,100.0)"
    )
    rows = build_rows_for_day(con, "20261221")
    assert rows and rows[0]["sleeve"] == "new" and rows[0]["unrealized_pnl"] == 100.0
    con.close()


def test_forward_paper_gate_and_nested_refresh():
    assert _is_forward_eligible("20261030") is False
    assert _is_forward_eligible("2026-12-18") is False
    assert _is_forward_eligible("20261231") is True
    assert _refresh_ok({"ok": True, "daily": {"ok": True}, "daily_basic": {"ok": True}}) is True
    assert _refresh_ok({"ok": True, "daily": {"ok": False}, "daily_basic": {"ok": True}}) is False


def test_new_strategy_thresholds_config_matches_defaults():
    from core.config_manager import get_p4_tail_screener_config, get_p5_postmarket_config

    p4, p5 = get_p4_tail_screener_config(), get_p5_postmarket_config()
    assert (p4.p4n18_pct_lo, p4.p4n18_pct_hi, p4.p4n19_break_vr_min) == (1.0, 5.0, 1.3)
    assert (p5.n29_pct_lo, p5.n29_pct_hi, p5.n31_atrp_max) == (1.0, 6.0, 4.0)


def test_latest_freeze_doc_and_hash_are_consistent():
    from tools import upgrade_guard as ug

    freeze = ug.latest_freeze_doc()
    assert Path(freeze).name == "UPGRADE_FREEZE_20261221.md"
    config = Path(ug.CONFIG_PATH)
    if config.exists():
        assert ug.parse_frozen_hash(freeze) == ug.sha256_file(str(config))


def test_entry_window_constraints_and_snapshots():
    from core.paper_trading.entry_window import classify_pool_entry_time
    from core.paper_trading.attribution import _entry_path
    assert classify_pool_entry_time("09:26", "p3")["allowed"] is False
    assert classify_pool_entry_time("10:29", "p3")["allowed"] is False
    assert classify_pool_entry_time("10:30", "p3")["phase"] == "p3_1030_1429"
    assert classify_pool_entry_time("14:29", "p3")["allowed"] is True
    assert classify_pool_entry_time("14:30", "p3")["allowed"] is False

    assert classify_pool_entry_time("14:29", "p4")["allowed"] is False
    assert classify_pool_entry_time("14:30", "p4")["phase"] == "p4_1430_1457"
    assert classify_pool_entry_time("14:56", "p4")["allowed"] is True
    assert classify_pool_entry_time("14:57", "p4")["allowed"] is False

    # P2 不在本次调整范围，保持旧全局窗口（09:26 只入队，11:00 起可买）
    assert classify_pool_entry_time("09:26", "p2")["allowed"] is False
    assert classify_pool_entry_time("11:00", "p2")["phase"] == "regular_1100_1430"
    assert classify_pool_entry_time("14:30", "p2")["phase"] == "priority_1430_1457"
    assert classify_pool_entry_time("09:26", "p5")["allowed"] is False
    assert classify_pool_entry_time("09:35", "p5")["phase"] == "p5_validation_0935_1029"
    assert classify_pool_entry_time("10:29", "p5")["allowed"] is True
    assert classify_pool_entry_time("10:30", "p5")["allowed"] is False
    assert classify_pool_entry_time("09:26", "p6_midterm")["phase"] == "open_0926_1029"
    assert classify_pool_entry_time("10:29", "p6_longterm")["allowed"] is True
    assert classify_pool_entry_time("10:30", "p6_longterm")["allowed"] is False

    assert _entry_path({"entry_phase": "priority_1430_1457", "buy_time": "09:26:00"}) == "priority_1430_1457"
    assert _entry_path({"entry_phase": "p5_validation_0935_1029", "buy_time": "09:36:00"}) == "p5_validation_0935_1029"
    assert _entry_path({"entry_phase": "p3_1030_1429", "buy_time": "09:36:00"}) == "p3_1030_1429"
    assert _entry_path({"entry_phase": "not_known_label"}) == "unknown"
    assert _entry_path({"buy_time": "09:26:00"}) == "before_1100"
    assert _entry_path({"buy_time": "11:05:00"}) == "regular_1100_1430"
    assert _entry_path({"buy_time": "14:31:00"}) == "priority_1430_1457"
