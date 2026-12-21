# -*- coding: utf-8 -*-
"""买入时间窗回归：11:00 前只入队、14:30 后优先成交。"""
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

BJ = timezone(timedelta(hours=8))


@pytest.fixture()
def iso_db(tmp_path, monkeypatch):
    import data.db_core._connection as conn

    monkeypatch.setattr(conn, "db_path", str(tmp_path / "quant_data.duckdb"))
    monkeypatch.setattr(conn, "_write_con", None)
    monkeypatch.setattr(conn, "_read_con", None)
    from core.paper_trading import store
    from core.paper_trading.store import ensure_account, ensure_tables

    store.write_transaction(lambda c: ensure_tables(c, migrate=True))()
    store.write_transaction(lambda c: ensure_account(c, initial_capital=1_000_000.0))()
    return tmp_path


def _cfg(**kw):
    from core.paper_trading.config import PaperTradingConfig

    c = PaperTradingConfig()
    c.enabled = True
    c.entry_window_enabled = True
    c.exit_mode = "legacy"
    c.rebuy_cooldown_days = 0
    c.circuit_breaker_enabled = False
    c.max_per_sector = 0
    c.portfolio_risk_pct = 0.0
    for k, v in kw.items():
        setattr(c, k, v)
    c.__post_init__()
    return c


def _sig(code="600900", price="10.00"):
    return {
        "代码": code, "名称": "测试股", "现价": price, "综合分": 80.0,
        "战法": "P3-01·测试战法", "pool_tier": "main", "执行层级": "A",
        "建议仓位": "主仓候选: 20%-30%（分批）",
    }


def _at(hh, mm):
    return datetime(2026, 12, 21, hh, mm, tzinfo=BJ)


def _positions():
    from core.paper_trading import store

    return store.write_transaction(
        lambda c: store._rows(c, "SELECT * FROM paper_position ORDER BY code")
    )()


def test_before_1100_queues_then_executes_regular(iso_db):
    from core.paper_trading import engine, store

    cfg = _cfg()
    with patch("core.paper_trading.store.now_bj", lambda: _at(9, 26)):
        out = engine.on_signals("p3", [_sig()], cfg=cfg)
    assert out["reason"] == "QUEUED", out
    assert int(out.get("pending") or 0) == 1, out
    assert not _positions()

    with patch("core.paper_trading.store.now_bj", lambda: _at(11, 0)):
        out = engine._execute_pending_generic(
            cfg=cfg, price_map={"600900": 10.10}, now_bj=_at(11, 0)
        )
    assert int(out.get("executed") or 0) == 1, out
    pos = _positions()
    assert pos and pos[0]["entry_phase"] == "regular", pos


def test_priority_window_and_chase_rejection(iso_db):
    from core.paper_trading import engine

    cfg = _cfg(entry_max_chase_pct=3.0)
    with patch("core.paper_trading.store.now_bj", lambda: _at(9, 26)):
        engine.on_signals("p3", [_sig()], cfg=cfg)

    # 14:30–14:57 是优先窗口；但相对 09:26 信号价追高超过 3% → 丢弃，不追。
    with patch("core.paper_trading.store.now_bj", lambda: _at(14, 31)):
        out = engine._execute_pending_generic(
            cfg=cfg, price_map={"600900": 10.50}, now_bj=_at(14, 31)
        )
    assert int(out.get("dropped") or 0) == 1, out
    assert not _positions()


def test_p5_next_day_waits_for_priority_window(iso_db):
    from core.paper_trading import engine, store
    from core.paper_trading.store import ensure_tables

    cfg = _cfg()
    # 手工入队一只 P5，信号日为 20261221；次日 11:00 不应成交，14:30 才成交。
    with patch("core.paper_trading.store.now_bj", lambda: _at(20, 5)):
        out = engine._queue_pending_generic("p5", [engine.parse_signal_row(_sig())], cfg=cfg)
    assert int(out.get("pending") or 0) == 1, out

    with patch("core.paper_trading.store.now_bj", lambda: datetime(2026, 12, 22, 11, 0, tzinfo=BJ)):
        out = engine._execute_pending_generic(
            cfg=cfg, price_map={"600900": 10.1},
            now_bj=datetime(2026, 12, 22, 11, 0, tzinfo=BJ),
        )
    assert int(out.get("executed") or 0) == 0, out
    assert int(out.get("dropped") or 0) == 0, out

    with patch("core.paper_trading.store.now_bj", lambda: datetime(2026, 12, 22, 14, 30, tzinfo=BJ)):
        out = engine._execute_pending_generic(
            cfg=cfg, price_map={"600900": 10.1},
            now_bj=datetime(2026, 12, 22, 14, 30, tzinfo=BJ),
        )
    assert int(out.get("executed") or 0) == 1, out
