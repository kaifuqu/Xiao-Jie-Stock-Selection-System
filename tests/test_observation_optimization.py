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
    cards = build_strategy_cards(disabled_ids={"P3-06"}, stats={"P3-01": {"red_card": "RED"}})
    assert len(cards) == 75
    by = {c["strategy_id"]: c for c in cards}
    assert by["P3-06"]["disabled"] and not by["P3-06"]["paper_buy_allowed"]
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


class _FakeCursor:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


class _FakeDailyCon:
    DATES = ["20260101", "20260102", "20260103", "20260105", "20260106"]
    PRICES = {"20260101": 10.0, "20260102": 11.0, "20260103": 12.0, "20260105": 13.0, "20260106": 14.0}

    def execute(self, sql, params=None):
        s = str(sql)
        if s.startswith("DESCRIBE daily_data"):
            return _FakeCursor([("trade_date",), ("ts_code",), ("close",)])
        if "SELECT DISTINCT REPLACE(CAST(trade_date" in s:
            return _FakeCursor([(d,) for d in self.DATES])
        if "regexp_replace(CAST(ts_code" in s:
            return _FakeCursor([("600000.SH", d, px) for d, px in self.PRICES.items()])
        raise AssertionError(f"unexpected SQL: {s}")


def test_export_forward_returns_normalizes_dates_and_codes():
    from tools import export_validation_pack as evp

    fwd = evp._forward_returns(_FakeDailyCon(), ["600000.SH"], ["2026-01-01 10:00:00"])
    assert abs(fwd["20260101|600000"]["t1_ret_pct"] - 10.0) < 1e-6
    assert abs(fwd["20260101|600000"]["t3_ret_pct"] - 30.0) < 1e-6
    assert evp._shadow_date_key("2026-12-29 14:08:10") == "20261229"
    assert evp._shadow_fwd_key("2026-01-01 10:00:00", "600000.SH") == "20260101|600000"


def test_build_entry_gate_shadow_attaches_runtime_forward_labels(tmp_path, monkeypatch):
    from tools import export_validation_pack as evp

    rt = tmp_path / "observability"
    rt.mkdir()
    (rt / "risk_gate_shadow.jsonl").write_text(
        json.dumps({"ts": "2026-01-01 10:00:00", "trade_date": "20260101", "code": "600000.SH",
                    "pool": "p3", "gate": "min_score", "mode": "enforce", "reason": "MIN_SCORE(45<60)"}) + "\n",
        encoding="utf-8",
    )
    pending = [{
        "signal_date": "20260101", "code": "600000", "pool": "p3",
        "drop_reason": "ENTRY_PRICE_CHASE>3%",
    }]
    rows = evp._build_entry_gate_shadow(_FakeDailyCon(), pending, str(tmp_path))
    assert len(rows) == 2
    by_gate = {r["gate"]: r for r in rows}
    assert abs(by_gate["entry_price_gate"]["t1_ret_pct"] - 10.0) < 1e-6
    assert abs(by_gate["min_score"]["t3_ret_pct"] - 30.0) < 1e-6
    assert by_gate["min_score"]["status"] == "enforce"


def test_shadow_lab_metrics_and_shortlist_guard():
    from tools import shadow_optimization_lab as sol

    assert sol.wilson_lo95(0, 10) < 0.10
    st = sol.summarize_returns([2.0, -4.0, 6.0], ["20260101", "20260101", "20260102"])
    assert st["independent_days"] == 2 and st["pf"] == 2.0
    assert sol.classify_strategy({"n": 60, "independent_days": 20, "expectancy_pct": 0.3,
                                   "pf": 1.5, "expectancy_ci_lo95": 0.1}) == "RELIABLE_POSITIVE"
    assert sol.classify_strategy({"n": 5, "independent_days": 2, "expectancy_pct": 5.0,
                                   "pf": 9.0, "expectancy_ci_lo95": 0.1}) == "INSUFFICIENT"
    short = sol.build_shortlist([], {"signals_all": []})
    assert short["candidates"] == [] and short["status"] == "EMPTY_NO_RELIABLE_POSITIVE_EXPECTANCY"
    assert sol.bucket_reason("PASSPORT_DATE_MISMATCH:20261227!=20261221") == "PASSPORT_DATE_MISMATCH"
    assert sol.bucket_reason("H1_ALL_BLOCK:score=35.0") == "H1_SENTIMENT_BLOCK"


def test_shadow_lab_analyze_readonly(tmp_path):
    from tools import shadow_optimization_lab as sol

    exp = tmp_path / "20261230"
    exp.mkdir()
    headers = {
        "trades_closed": ["signal_date", "code", "pool", "strategy_ids", "net_pnl_pct", "mfe_pct", "mae_pct", "exit_reason"],
        "signals_all": ["trade_date", "ts_code", "pool", "strategy_ids", "score", "regime"],
        "orders_all": ["trade_date", "pool", "code", "side", "skip_reason"],
        "pending_queue": ["signal_date", "pool", "code", "status", "drop_reason"],
        "entry_gate_shadow": ["trade_date", "code", "pool", "gate", "status", "drop_reason", "t1_ret_pct", "t3_ret_pct", "source"],
        "push_vs_fill": ["signal_date", "pool", "code", "pushed", "enqueued", "bought", "drop_reason"],
    }
    for name, cols in headers.items():
        (exp / f"{name}.csv").write_text(",".join(cols) + "\n", encoding="utf-8")
    out = tmp_path / "out"
    report = sol.analyze(exp, out)
    assert report["verdict"] == "EMPTY_NO_RELIABLE_POSITIVE_EXPECTANCY"
    assert report["live_changed"] is False
    assert (out / "preregistration.json").is_file()
    assert (out / "report.json").is_file()
    assert (out / "strategy_expectancy.csv").is_file()
