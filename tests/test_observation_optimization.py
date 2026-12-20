# -*- coding: utf-8 -*-
import json
from pathlib import Path

from core.observation import (
    build_hot_features, build_market_snapshot, build_strategy_cards, evaluate_passport,
    guard_ai_output, load_latest, make_passport, record_evidence, run_research, save_prompt,
)
from core.observation.evidence import can_transition
from core.notification.paper_review import build_payload, format_paper_review


def test_passport_policy_three_states():
    ok = make_passport(source="tushare", trade_date="20261221", source_time="15:00", coverage_ratio=1.0)
    assert evaluate_passport(ok)["permission"] == "buy"
    inc = make_passport(source="tushare", trade_date="20261221", coverage_ratio=0.5)
    assert evaluate_passport(inc)["permission"] == "data_insufficient"
    stale = make_passport(source="tushare", trade_date="20261221", stale=True)
    assert evaluate_passport(stale)["permission"] == "watch_only"
    bad = make_passport(source="tushare", trade_date="20261221", quality_flags=["NO_QUOTE"])
    assert evaluate_passport(bad)["permission"] == "data_insufficient"


def test_evidence_lifecycle(tmp_path):
    p = tmp_path / "evidence.jsonl"
    record_evidence("20261221-p5-600000", "unconfirmed", path=p)
    record_evidence("20261221-p5-600000", "pending", previous="unconfirmed", version=2, path=p)
    last = load_latest("20261221-p5-600000", path=p)
    assert last["state"] == "pending" and last["version"] == 2
    assert can_transition("confirmed", "expired") and not can_transition("invalidated", "candidate")


def test_strategy_cards_70_and_gate():
    cards = build_strategy_cards(disabled_ids={"P2-01"}, stats={"P3-01": {"red_card": "RED"}})
    assert len(cards) == 70
    by = {c["strategy_id"]: c for c in cards}
    assert by["P2-01"]["disabled"] and not by["P2-01"]["paper_buy_allowed"]
    assert by["P3-01"]["red_card"] and not by["P3-01"]["paper_buy_allowed"]
    assert by["P4-18"]["paper_buy_allowed"]
    assert by["P5-31"]["strategy_id"] == "P5-31"
    assert all(c["core_condition"] and c["holding_period"] for c in cards)


def test_market_snapshot_and_format():
    rows = [
        {"ts_code": "600000.SH", "name": "A", "pct_chg": 10.0, "amount": 2e8, "limit_times": 2},
        {"ts_code": "000001.SZ", "name": "B", "pct_chg": -10.0, "amount": 1e8},
        {"ts_code": "300001.SZ", "name": "C", "pct_chg": 2.0, "amount": 3e8, "turnover_rate": 4.2},
    ]
    s = build_market_snapshot(rows, trade_date="20261221", source="daily_data", coverage_ratio=1.0,
                              timeline=[{"time": "09:40", "theme": "芯片", "direction": "走强"}])
    assert s["breadth"] == {"up": 2, "down": 1, "flat": 0, "total": 3}
    assert s["limit"]["up"] == 1 and s["limit"]["down"] == 1 and s["limit"]["max_height"] == 2
    assert s["top_amount"][0]["code"] == "300001.SZ"


def test_hot_rank_is_feature_only():
    out = build_hot_features([
        {"platform": "eastmoney", "code": "600000.SH", "name": "A", "rank": 1, "prev_rank": 5},
        {"platform": "ths", "code": "600000.SH", "name": "A", "rank": 4},
        {"platform": "eastmoney", "code": "000001.SZ", "name": "B", "rank": 2},
    ])
    assert out["feature_only"] is True and out["tradable_signal"] is False
    a = out["items"][0]
    assert a["code"] == "600000.SH" and a["platform_count"] == 2
    assert a["tradable_signal"] is False and a["heat_change"] == 4.0


def test_ai_research_guard_and_snapshot(tmp_path, monkeypatch):
    import core.observation.ai_research as ar
    monkeypatch.setattr(ar, "STATE_DIR", tmp_path)
    monkeypatch.setattr(ar, "PROMPT_DIR", tmp_path / "prompts")
    monkeypatch.setattr(ar, "SNAPSHOT_DIR", tmp_path / "sessions")
    save_prompt("postmortem", "v1", "只读研究")
    r = run_research(prompt_name="postmortem", inputs={"date": "20261221"}, provider="deepseek",
                     client=lambda sys, user: "今日仅观察")
    assert r["ok"] and r["trade_eligible"] is False and r["must_pass_deterministic_gate"] is True
    assert r["snapshot"]["prompt"]["version"] == "v1"
    assert guard_ai_output({"trade_eligible": True})["trade_eligible"] is False
    c = run_research(prompt_name="postmortem", inputs={}, max_cost_cny=1.0, confirm_cost=False)
    assert not c["ok"] and c["reason"] == "COST_CONFIRM_REQUIRED"


def test_paper_review_accepts_passport_and_market_snapshot():
    snap = {
        "account": {"total_asset": 3000000, "total_pnl": 0, "total_return": 0, "day_pnl": 0, "position_count": 0},
        "positions": [], "today": {"date": "20261221"},
        "data_passport": make_passport(source="daily_data", trade_date="20261221", coverage_ratio=0.99),
        "market_snapshot": build_market_snapshot([{"pct_chg": 1, "amount": 1e8}], trade_date="20261221"),
    }
    p = build_payload(snap)
    assert p["data_passport"]["quality_status"] == "incomplete" or p["data_passport"]["quality_status"] == "ok"
    body = format_paper_review(p)
    assert "当前持仓" in body or "样本" in body
