# -*- coding: utf-8 -*-
"""分数下限买入闸集成测试（隔离 DuckDB）。"""
import os
import tempfile

import pytest


@pytest.fixture()
def iso_db(tmp_path, monkeypatch):
    import data.db_core._connection as conn

    monkeypatch.setattr(conn, "db_path", str(tmp_path / "quant_data.duckdb"))
    monkeypatch.setattr(conn, "_write_con", None)
    monkeypatch.setattr(conn, "_read_con", None)
    import core.observation.passport as _pp
    from core.paper_trading import store
    monkeypatch.setattr(
        _pp, "load_current_passport",
        lambda: _pp.make_passport(source="daily_data", trade_date=store.today_yyyymmdd(), coverage_ratio=1.0),
    )
    yield tmp_path


def _sig(code="600900", score=80.0):
    return {
        "代码": code, "名称": "测试股", "现价": "10.00", "综合分": score,
        "战法": "P3-01·测试战法", "pool_tier": "main", "执行层级": "A",
        "建议仓位": "主仓候选: 20%-30%（分批）",
    }


def _cfg(**kw):
    from core.paper_trading.config import PaperTradingConfig

    c = PaperTradingConfig()
    c.enabled = True
    c.entry_window_enabled = False
    c.exit_mode = "legacy"
    c.rebuy_cooldown_days = 0
    c.circuit_breaker_enabled = False
    c.max_per_sector = 0
    c.portfolio_risk_pct = 0.0
    for k, v in kw.items():
        setattr(c, k, v)
    c.__post_init__()
    return c


def test_min_score_enforce_blocks_low_score(iso_db):
    from core.paper_trading import store
    from core.paper_trading.engine import on_signals
    from core.paper_trading.store import ensure_account, ensure_tables

    store.write_transaction(lambda con: ensure_tables(con))()
    store.write_transaction(lambda con: ensure_account(con, initial_capital=1_000_000.0))()

    cfg = _cfg(min_signal_score=60.0, min_signal_score_mode="enforce")
    out = on_signals("p3", [_sig(score=45.0)], cfg=cfg)
    assert int(out.get("bought") or 0) == 0, out
    rows = store.write_transaction(
        lambda con: store._rows(con, "SELECT skip_reason FROM paper_order WHERE side='SKIP'")
    )()
    assert any("MIN_SCORE" in str(r.get("skip_reason") or "") for r in rows), rows


def test_min_score_shadow_does_not_block(iso_db):
    from core.paper_trading import store
    from core.paper_trading.engine import on_signals
    from core.paper_trading.store import ensure_account, ensure_tables

    store.write_transaction(lambda con: ensure_tables(con))()
    store.write_transaction(lambda con: ensure_account(con, initial_capital=1_000_000.0))()

    cfg = _cfg(min_signal_score=60.0, min_signal_score_mode="shadow")
    out = on_signals("p3", [_sig(score=45.0)], cfg=cfg)
    assert int(out.get("bought") or 0) == 1, out


def test_min_score_zero_disabled(iso_db):
    from core.paper_trading import store
    from core.paper_trading.engine import on_signals
    from core.paper_trading.store import ensure_account, ensure_tables

    store.write_transaction(lambda con: ensure_tables(con))()
    store.write_transaction(lambda con: ensure_account(con, initial_capital=1_000_000.0))()

    cfg = _cfg(min_signal_score=0.0, min_signal_score_mode="enforce")
    out = on_signals("p3", [_sig(score=1.0)], cfg=cfg)
    assert int(out.get("bought") or 0) == 1, out
