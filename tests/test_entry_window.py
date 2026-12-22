# -*- coding: utf-8 -*-
"""买入时间窗回归（2026-12-21B）。

口径：
  · P3：10:30–14:29
  · P4：14:30–14:56（14:57 起不追买）
  · P5：次日 09:35 验证后至 10:29；验证不可用 09:45 起兜底
  · P6：次日 09:26–10:29（中线必须已回踩触发，长线为因子选股）
  · 所有买入/卖出成交均走企微推送调用链
"""
import json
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


def _at(hh, mm, day=21):
    return datetime(2026, 12, day, hh, mm, tzinfo=BJ)


def _positions():
    from core.paper_trading import store

    return store.write_transaction(
        lambda c: store._rows(c, "SELECT * FROM paper_position ORDER BY code")
    )()


def _pending():
    from core.paper_trading import store

    return store.write_transaction(
        lambda c: store._rows(c, "SELECT * FROM paper_pending_signal ORDER BY code")
    )()


def _write_validation(path: Path, *, status="已确认", source_date="20261221"):
    today = "20261222"
    items = [{"code": "600900", "ts_code": "600900.SH", "status": status}]
    payload = {
        "validation_calendar_date": today,
        "source_p5_trade_date": source_date,
        "items": items,
        "confirmed_count": 1 if status == "已确认" else 0,
        "rejected_count": 1 if status == "已剔除" else 0,
        "rejected_codes": ["600900"] if status == "已剔除" else [],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def test_p3_before_1030_queues_then_executes_at_1030(iso_db):
    from core.paper_trading import engine

    cfg = _cfg()
    with patch("core.paper_trading.store.now_bj", lambda: _at(9, 45)):
        out = engine.on_signals("p3", [_sig()], cfg=cfg)
    assert out["reason"] == "QUEUED", out
    assert int(out.get("pending") or 0) == 1, out
    assert not _positions()

    with patch("core.paper_trading.store.now_bj", lambda: _at(10, 30)):
        out = engine._execute_pending_generic(
            cfg=cfg, price_map={"600900": 10.10}, now_bj=_at(10, 30)
        )
    assert int(out.get("executed") or 0) == 1, out
    pos = _positions()
    assert pos and pos[0]["entry_phase"] == "p3_1030_1429", pos


def test_p3_after_1429_is_not_bought_and_queue_is_cleared(iso_db):
    from core.paper_trading import engine

    cfg = _cfg()
    with patch("core.paper_trading.store.now_bj", lambda: _at(9, 45)):
        engine.on_signals("p3", [_sig()], cfg=cfg)
    # 当日 14:29 后窗口结束：P3 为日内信号，次日不再补买（只有 P5/P6 保留跨日重试）。
    with patch("core.paper_trading.store.now_bj", lambda: _at(14, 31)):
        out = engine._execute_pending_generic(
            cfg=cfg, price_map={"600900": 10.10}, now_bj=_at(14, 31)
        )
    assert int(out.get("executed") or 0) == 0, out
    assert not _positions()
    with patch("core.paper_trading.store.now_bj", lambda: _at(10, 31, day=22)):
        out = engine._execute_pending_generic(
            cfg=cfg, price_map={"600900": 10.10}, now_bj=_at(10, 31, day=22)
        )
    assert int(out.get("executed") or 0) == 0, out
    assert not _positions()


def test_p3_chase_guard_still_applies_inside_window(iso_db):
    from core.paper_trading import engine

    cfg = _cfg(entry_max_chase_pct=3.0)
    with patch("core.paper_trading.store.now_bj", lambda: _at(9, 26)):
        engine.on_signals("p3", [_sig()], cfg=cfg)

    with patch("core.paper_trading.store.now_bj", lambda: _at(14, 29)):
        out = engine._execute_pending_generic(
            cfg=cfg, price_map={"600900": 10.50}, now_bj=_at(14, 29)
        )
    assert int(out.get("dropped") or 0) == 1, out
    assert not _positions()


def test_p4_queues_before_1430_then_buys_in_tail_window(iso_db):
    from core.paper_trading import engine

    cfg = _cfg()
    with patch("core.paper_trading.store.now_bj", lambda: _at(14, 20)):
        out = engine.on_signals("p4", [_sig()], cfg=cfg)
    assert out["reason"] == "QUEUED", out

    with patch("core.paper_trading.store.now_bj", lambda: _at(14, 31)):
        out = engine._execute_pending_generic(
            cfg=cfg, price_map={"600900": 10.10}, now_bj=_at(14, 31)
        )
    assert int(out.get("executed") or 0) == 1, out
    pos = _positions()
    assert pos and pos[0]["entry_phase"] == "p4_1430_1457", pos


def test_p5_waits_for_validation_then_falls_back_after_0945(iso_db, monkeypatch):
    from core.paper_trading import engine
    from core import p5_morning_validation as p5v

    missing = Path(iso_db) / "missing_validation.json"
    monkeypatch.setattr(p5v, "_state_path", lambda name: str(missing))
    cfg = _cfg()
    with patch("core.paper_trading.store.now_bj", lambda: _at(20, 5)):
        out = engine._queue_pending_generic("p5", [engine.parse_signal_row(_sig())], cfg=cfg)
    assert int(out.get("pending") or 0) == 1, out

    with patch("core.paper_trading.store.now_bj", lambda: _at(9, 36, day=22)):
        out = engine._execute_pending_generic(
            cfg=cfg, price_map={"600900": 10.1}, now_bj=_at(9, 36, day=22)
        )
    assert int(out.get("executed") or 0) == 0, out
    assert int(out.get("dropped") or 0) == 0, out

    with patch("core.paper_trading.store.now_bj", lambda: _at(9, 46, day=22)):
        out = engine._execute_pending_generic(
            cfg=cfg, price_map={"600900": 10.1}, now_bj=_at(9, 46, day=22)
        )
    assert int(out.get("executed") or 0) == 1, out
    pos = _positions()
    assert pos and pos[0]["entry_phase"] == "p5_validation_0935_1029", pos


def test_p5_validation_rejected_drops_without_buy(iso_db, monkeypatch):
    from core.paper_trading import engine
    from core import p5_morning_validation as p5v

    path = _write_validation(Path(iso_db) / "p5v.json", status="已剔除")
    monkeypatch.setattr(p5v, "_state_path", lambda name: str(path))
    cfg = _cfg()
    with patch("core.paper_trading.store.now_bj", lambda: _at(20, 5)):
        engine._queue_pending_generic("p5", [engine.parse_signal_row(_sig())], cfg=cfg)

    with patch("core.paper_trading.store.now_bj", lambda: _at(9, 36, day=22)):
        out = engine._execute_pending_generic(
            cfg=cfg, price_map={"600900": 10.1}, now_bj=_at(9, 36, day=22)
        )
    assert int(out.get("executed") or 0) == 0, out
    assert int(out.get("validation_dropped") or 0) == 1, out
    assert _pending()[0]["drop_reason"] == "P5_MORNING_VALIDATION_REJECTED"


def test_p5_validation_confirmed_buys_at_0935_window(iso_db, monkeypatch):
    from core.paper_trading import engine
    from core import p5_morning_validation as p5v

    path = _write_validation(Path(iso_db) / "p5v_ok.json", status="已确认")
    monkeypatch.setattr(p5v, "_state_path", lambda name: str(path))
    cfg = _cfg()
    with patch("core.paper_trading.store.now_bj", lambda: _at(20, 5)):
        engine._queue_pending_generic("p5", [engine.parse_signal_row(_sig())], cfg=cfg)

    # 09:26 还没到 P5 的 09:35 验证买点，不成交。
    with patch("core.paper_trading.store.now_bj", lambda: _at(9, 26, day=22)):
        out = engine._execute_pending_generic(
            cfg=cfg, price_map={"600900": 10.1}, now_bj=_at(9, 26, day=22)
        )
    assert int(out.get("executed") or 0) == 0, out

    with patch("core.paper_trading.store.now_bj", lambda: _at(9, 36, day=22)):
        out = engine._execute_pending_generic(
            cfg=cfg, price_map={"600900": 10.1}, now_bj=_at(9, 36, day=22)
        )
    assert int(out.get("executed") or 0) == 1, out
    assert _positions()[0]["entry_phase"] == "p5_validation_0935_1029"


def test_p6_next_day_open_executes_before_1030(iso_db):
    from core.paper_trading import engine

    cfg = _cfg()
    with patch("core.paper_trading.store.now_bj", lambda: _at(20, 10)):
        out = engine._queue_pending_generic(
            "p6_midterm", [engine.parse_signal_row(_sig())], cfg=cfg
        )
    assert int(out.get("pending") or 0) == 1, out

    with patch("core.paper_trading.store.now_bj", lambda: _at(9, 26, day=22)):
        out = engine._execute_pending_generic(
            cfg=cfg, price_map={"600900": 10.15}, now_bj=_at(9, 26, day=22)
        )
    assert int(out.get("executed") or 0) == 1, out
    pos = _positions()
    assert pos and pos[0]["entry_phase"] == "open_0926_1029", pos


def test_p5_p6_missed_window_retries_next_trading_day_not_dropped(iso_db, monkeypatch):
    """错过首次次日窗口不丢队列：下一交易日同窗口继续等待/重试，直到买入或极端过期。"""
    from core.paper_trading import engine
    from core import p5_morning_validation as p5v

    missing = Path(iso_db) / "missing_validation.json"
    monkeypatch.setattr(p5v, "_state_path", lambda name: str(missing))
    cfg = _cfg()
    with patch("core.paper_trading.store.now_bj", lambda: _at(20, 5)):
        engine._queue_pending_generic("p5", [engine.parse_signal_row(_sig())], cfg=cfg)

    # 次日 10:30 窗口已过：不成交、也不丢弃（继续保留 PENDING）。
    with patch("core.paper_trading.store.now_bj", lambda: _at(10, 30, day=22)):
        out = engine._execute_pending_generic(
            cfg=cfg, price_map={"600900": 10.1}, now_bj=_at(10, 30, day=22)
        )
    assert int(out.get("executed") or 0) == 0, out
    assert int(out.get("dropped") or 0) == 0, out
    assert _pending()[0]["status"] == "PENDING", _pending()

    # 下一交易日（12-23）回到 09:45 窗口（验证不可用 → 09:45 兜底）应正常买入。
    with patch("core.paper_trading.store.now_bj", lambda: _at(9, 46, day=23)):
        out = engine._execute_pending_generic(
            cfg=cfg, price_map={"600900": 10.1}, now_bj=_at(9, 46, day=23)
        )
    assert int(out.get("executed") or 0) == 1, out
    assert _positions(), "应成交建仓"


def test_buy_and_sell_paths_invoke_wechat_notifiers(iso_db, monkeypatch):
    from core.paper_trading import engine, store

    calls_buy = []
    calls_sell = []
    monkeypatch.setattr(
        engine, "_notify_paper_buys_safe",
        lambda pk, details, cfg: calls_buy.append((pk, list(details))),
    )
    monkeypatch.setattr(
        engine, "_notify_paper_sells_from_out",
        lambda out, cfg: calls_sell.append(out),
    )
    cfg = _cfg()
    with patch("core.paper_trading.store.now_bj", lambda: _at(10, 30)):
        out = engine.on_signals("p3", [_sig()], cfg=cfg)
    assert int(out.get("bought") or 0) == 1, out
    assert calls_buy and calls_buy[-1][0] == "p3" and calls_buy[-1][1], calls_buy

    with patch("core.paper_trading.store.now_bj", lambda: _at(9, 33, day=22)):
        out = engine.on_tick(
            quotes={
                "600900": {
                    "price": 9.50, "pre_close": 10.00, "high": 10.00, "low": 9.40,
                    "open": 9.90, "volume": 1000.0,
                }
            },
            today="20261222",
            cfg=cfg,
            now_bj=_at(9, 33, day=22),
        )
    assert int(out.get("sold") or 0) == 1, out
    assert calls_sell and calls_sell[-1].get("sold_details"), calls_sell


def test_buy_and_sell_wechat_gateway_receives_markdown(iso_db, monkeypatch):
    """真实通知函数链路：开启通知总闸后，买入/卖出都应推给企微网关。"""
    from core.paper_trading import engine
    from core import config_manager, master_control
    from core.notification import gateway as ng

    pushed = []

    class _FakeGateway:
        def push_markdown_async(self, body):
            pushed.append(body)

    monkeypatch.setattr(config_manager, "get_notification_config", lambda: {
        "enabled": True, "wechat_webhook_url": "https://example.invalid/wechat",
    })
    monkeypatch.setattr(master_control, "is_wechat_push_master_enabled", lambda: True)
    monkeypatch.setattr(ng, "get_wechat_gateway", lambda url: _FakeGateway())

    cfg = _cfg()
    with patch("core.paper_trading.store.now_bj", lambda: _at(10, 30)):
        out = engine.on_signals("p3", [_sig()], cfg=cfg)
    assert int(out.get("bought") or 0) == 1, out
    with patch("core.paper_trading.store.now_bj", lambda: _at(9, 33, day=22)):
        out = engine.on_tick(
            quotes={
                "600900": {
                    "price": 9.50, "pre_close": 10.00, "high": 10.00, "low": 9.40,
                    "open": 9.90, "volume": 1000.0,
                }
            },
            today="20261222",
            cfg=cfg,
            now_bj=_at(9, 33, day=22),
        )
    assert int(out.get("sold") or 0) == 1, out
    assert len(pushed) == 2, pushed
    assert "模拟盘买入" in pushed[0] and "600900" in pushed[0]
    assert "模拟盘卖出" in pushed[1] and "600900" in pushed[1]
