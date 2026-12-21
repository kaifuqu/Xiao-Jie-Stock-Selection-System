# -*- coding: utf-8 -*-
import json

from core.observation import (
    DATA_INSUFFICIENT, DATA_QUALITY_INVALID, DATA_SOURCE_DEGRADED, DATA_STALE,
    COVERAGE_INSUFFICIENT, NO_SIGNAL, SIGNAL_CANDIDATE,
    build_market_context, build_strategy_cards, classify_data_state,
    format_context, format_health_report, get_source_health, make_passport,
    record_source_result, render_cards_markdown,
)
from core.observation import test_connection as probe_connection
from core.notification.paper_review import build_payload, format_paper_review


def test_classify_data_state_distinguishes_no_signal_and_bad_data():
    ok = make_passport(source="daily_data", trade_date="20261221", coverage_ratio=1.0)
    assert classify_data_state(has_signal=True, passport=ok)["state"] == SIGNAL_CANDIDATE
    no = classify_data_state(has_signal=False, passport=ok, data_complete=True)
    assert no["state"] == NO_SIGNAL and no["count_as_no_signal"] is True
    inc = make_passport(source="daily_data", trade_date="20261221", coverage_ratio=0.5,
                        missing_fields=["financials"])
    bad = classify_data_state(has_signal=False, passport=inc)
    assert bad["state"] == DATA_INSUFFICIENT and bad["count_as_no_signal"] is False
    stale = make_passport(source="daily_data", trade_date="20261221", stale=True)
    assert classify_data_state(has_signal=True, passport=stale)["state"] == DATA_STALE
    degraded = make_passport(source="eastmoney", trade_date="20261221", fallback_used=True)
    assert classify_data_state(has_signal=True, passport=degraded)["state"] == DATA_SOURCE_DEGRADED
    low = make_passport(source="daily_data", trade_date="20261221", coverage_ratio=0.90)
    assert classify_data_state(has_signal=True, passport=low)["state"] == COVERAGE_INSUFFICIENT
    invalid = make_passport(source="daily_data", trade_date="20261221", quality_flags=["NO_QUOTE"])
    assert classify_data_state(has_signal=True, passport=invalid)["state"] == DATA_QUALITY_INVALID


def test_market_context_and_review_integration():
    rows = [
        {"ts_code": "600000.SH", "name": "A", "pct_chg": 10.0, "amount": 2e8, "limit_times": 2},
        {"ts_code": "600001.SH", "name": "B", "pct_chg": 6.0, "amount": 1e8, "broken_board": True},
        {"ts_code": "000001.SZ", "name": "C", "pct_chg": -10.0, "amount": 3e8},
    ]
    ctx = build_market_context(
        rows, trade_date="20261221", source="daily_data", source_time="15:00",
        coverage_ratio=1.0, timeline=[{"time": "09:40", "theme": "芯片", "direction": "走强"}],
        industries=[{"name": "电子", "pct_chg": 3.2}], themes=[{"name": "芯片", "pct_chg": 4.1}],
        global_indices=[{"name": "沪深300", "pct_chg": 0.5}], macro_risks=[{"name": "汇率", "level": "低"}],
    )
    assert ctx["breadth"] == {"up": 2, "down": 1, "flat": 0, "total": 3}
    assert ctx["limit"]["up"] == 1 and ctx["limit"]["down"] == 1
    assert ctx["limit"]["broken"] == 1 and ctx["limit"]["max_height"] == 2
    assert ctx["themes"][0]["name"] == "芯片" and ctx["read_only"] is True and ctx["trade_signal"] is False
    assert "市场环境" in format_context(ctx)

    snap = {
        "account": {"total_asset": 3000000, "total_pnl": 0, "total_return": 0, "day_pnl": 0, "position_count": 0},
        "positions": [], "today": {"date": "20261221"},
        "data_passport": make_passport(source="daily_data", trade_date="20261221", coverage_ratio=1.0),
        "market_context": ctx,
    }
    body = format_paper_review(build_payload(snap))
    assert "市场环境" in body and "芯片" in body


def test_data_source_health_never_leaks_secret(tmp_path, monkeypatch):
    monkeypatch.setenv("XJ_TUSHARE_TOKEN", "super-secret-token-value")
    health_path = tmp_path / "data_source_health.json"
    record_source_result("tushare", ok=False, status="unavailable", error="timeout", path=health_path)
    snap = get_source_health(config_path=tmp_path / "no.yaml", health_path=health_path)
    ts = snap["sources"]["tushare"]
    assert ts["configured"] is True and ts["status"] == "unavailable"
    assert "super-secret-token-value" not in json.dumps(snap, ensure_ascii=False)
    assert "super-secret-token-value" not in format_health_report(snap)
    assert snap["sources"]["eastmoney"]["configured"] is True  # 公共来源无需凭据
    record_source_result("tushare", ok=True, status="ok", latency_ms=12.3, coverage_ratio=0.99, path=health_path)
    ts2 = get_source_health(config_path=tmp_path / "no.yaml", health_path=health_path)["sources"]["tushare"]
    assert ts2["status"] == "ok" and ts2["coverage_ratio"] == 0.99

    def _boom():
        raise RuntimeError("network down")

    failed = probe_connection("tushare", _boom, health_path=health_path)
    assert failed["ok"] is False and failed["status"] == "unavailable"
    untested = probe_connection("hithink", None, health_path=health_path)
    assert untested["status"] == "no_probe" and untested["ok"] is False


def test_strategy_cards_no_misleading_allow_label():
    cards = build_strategy_cards(disabled_ids={"P2-01"}, stats={"P3-01": {"red_card": "RED"}})
    assert len(cards) == 70
    by = {c["strategy_id"]: c for c in cards}
    assert by["P2-01"]["disabled"] and not by["P2-01"]["paper_buy_allowed"]
    assert by["P3-01"]["red_card"] and not by["P3-01"]["paper_buy_allowed"]
    md = render_cards_markdown(cards, stats_as_of="2026-12-21 09:00:00")
    assert ("无样本·观察中" in md or "未拦截·观察中" in md)
    assert "| 允许 |" not in md
    assert "统计截至：2026-12-21 09:00:00" in md
    assert "不代表已验证" in md
