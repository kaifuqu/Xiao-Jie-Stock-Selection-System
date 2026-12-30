# -*- coding: utf-8 -*-
"""regime 闸门 shadow/enforce 双模式契约测试（隔离 DuckDB）。

背景：出场阶梯 v3 计划第⑥步要求「shadow 观察 3–5 个交易日后单独把
regime_gate_mode 切 enforce」。切换前必须有测试锁定两种模式的行为差异：

  shadow  = 命中只写 risk_gate_shadow.jsonl（mode=shadow），照常买入；
  enforce = 命中写 shadow 记录（mode=enforce）+ SKIP 流水，不买入。

若这两个用例失败，说明切换 enforce 会改变执行语义 —— 禁止切换。
"""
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


@pytest.fixture()
def gate_env(iso_db, monkeypatch):
    """把 regime 快照钉死为「退潮防守」，其余闸门全部放开，影子记录改写到内存。"""
    from core.paper_trading import risk_gate

    monkeypatch.setattr(
        risk_gate, "get_regime_snapshot",
        lambda **kw: {"primary": "📉 退潮防守", "sentiment": "平稳"},
    )
    # H1 情绪硬闸 / 红牌闸：与 regime 闸正交，测试中固定放行，避免读真实状态文件
    import core.sentiment_shadow as _ss

    monkeypatch.setattr(_ss, "entry_gate", lambda pool_key="": {"level": "ok", "score": None, "state": "", "reason": ""})
    import core.red_card_gate as _rc

    monkeypatch.setattr(_rc, "match_red_card", lambda *a, **kw: None)

    from core.paper_trading import engine

    shadow_records = []
    monkeypatch.setattr(engine, "_record_gate_shadow", lambda rec: shadow_records.append(dict(rec)))

    from core.paper_trading import store
    from core.paper_trading.store import ensure_account, ensure_tables

    store.write_transaction(lambda con: ensure_tables(con))()
    store.write_transaction(lambda con: ensure_account(con, initial_capital=1_000_000.0))()
    return shadow_records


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
    c.min_signal_score = 0.0
    c.regime_block_sentiment = ["冰点"]
    c.regime_block_primary = ["退潮防守"]
    for k, v in kw.items():
        setattr(c, k, v)
    c.__post_init__()
    return c


def test_regime_gate_enforce_blocks_and_logs(gate_env):
    from core.paper_trading import store
    from core.paper_trading.engine import on_signals

    cfg = _cfg(regime_gate_mode="enforce")
    out = on_signals("p3", [_sig()], cfg=cfg)
    assert int(out.get("bought") or 0) == 0, out

    rows = store.write_transaction(
        lambda con: store._rows(con, "SELECT skip_reason FROM paper_order WHERE side='SKIP'")
    )()
    assert any("REGIME_BLOCK" in str(r.get("skip_reason") or "") for r in rows), rows

    regime_recs = [r for r in gate_env if r.get("gate") == "regime"]
    assert regime_recs, "enforce 模式也必须写影子记录（供复盘）"
    assert all(r.get("mode") == "enforce" for r in regime_recs), regime_recs
    assert "退潮防守" in str(regime_recs[0].get("primary") or "")


def test_regime_gate_shadow_does_not_block(gate_env):
    from core.paper_trading import store
    from core.paper_trading.engine import on_signals

    cfg = _cfg(regime_gate_mode="shadow")
    out = on_signals("p3", [_sig()], cfg=cfg)
    assert int(out.get("bought") or 0) == 1, out

    rows = store.write_transaction(
        lambda con: store._rows(con, "SELECT skip_reason FROM paper_order WHERE side='SKIP'")
    )()
    assert not any("REGIME_BLOCK" in str(r.get("skip_reason") or "") for r in rows), rows

    regime_recs = [r for r in gate_env if r.get("gate") == "regime"]
    assert regime_recs, "shadow 模式必须写影子记录"
    assert all(r.get("mode") == "shadow" for r in regime_recs), regime_recs


def test_regime_gate_enforce_allows_when_regime_ok(iso_db, monkeypatch):
    """enforce 模式下环境正常时不得误拦 —— 切换后正常行情的成交路径不变。"""
    from core.paper_trading import risk_gate

    monkeypatch.setattr(
        risk_gate, "get_regime_snapshot",
        lambda **kw: {"primary": "🔥 情绪高潮", "sentiment": "平稳"},
    )
    import core.sentiment_shadow as _ss

    monkeypatch.setattr(_ss, "entry_gate", lambda pool_key="": {"level": "ok", "score": None, "state": "", "reason": ""})
    import core.red_card_gate as _rc

    monkeypatch.setattr(_rc, "match_red_card", lambda *a, **kw: None)

    from core.paper_trading import engine, store
    from core.paper_trading.store import ensure_account, ensure_tables

    monkeypatch.setattr(engine, "_record_gate_shadow", lambda rec: None)
    store.write_transaction(lambda con: ensure_tables(con))()
    store.write_transaction(lambda con: ensure_account(con, initial_capital=1_000_000.0))()

    cfg = _cfg(regime_gate_mode="enforce")
    out = engine.on_signals("p3", [_sig()], cfg=cfg)
    assert int(out.get("bought") or 0) == 1, out


def test_regime_gate_block_pattern_is_contains_match():
    """闸门判定必须是「包含」匹配（status 带 emoji 前缀），不是等值。"""
    from core.paper_trading.risk_gate import regime_gate

    hit = regime_gate(
        regime={"primary": "📉 退潮防守", "sentiment": "❄️ 冰点"},
        block_sentiment=["冰点"], block_primary=["退潮防守"],
    )
    assert hit["allowed"] is False
    ok = regime_gate(
        regime={"primary": "🔥 情绪高潮", "sentiment": "平稳"},
        block_sentiment=["冰点"], block_primary=["退潮防守"],
    )
    assert ok["allowed"] is True
    empty = regime_gate(regime=None, block_sentiment=["冰点"], block_primary=["退潮防守"])
    assert empty["allowed"] is True, "快照缺失必须放行（fail-open，与读取失败同口径）"
