# -*- coding: utf-8 -*-
"""第二批 A/B 契约测试（2026-12）。

A. 悲观口径补 ATR：诚实报告悲观回测必须与正向回测共用同一份出场参数
   （修复前 pess_cfg 漏传 exit_mode → 引擎跑 ATR、悲观口径按 legacy 算）。
B. 分数下限：paper_trading.min_signal_score 配置存在、可解析、非法值回落。
"""


def test_exit_cfg_kwargs_follows_paper_config():
    from core.stop_rule_backtest import StopRuleConfig, exit_cfg_kwargs_from_paper

    class P:
        exit_mode = "atr"
        atr_period = 20
        atr_k_stop = 1.5
        stop_cap_ratio = 0.04
        atr_min_bars = 25
        leg1_r = 1.0
        leg2_r = 2.0
        leg1_frac = 0.4
        leg2_frac = 0.3
        breakeven_fee_ratio = 0.006
        trail_k_atr = 2.0
        time_stop_days = 5
        time_stop_min_r = 0.6
        ma_after_breakeven_only = False

    kw = exit_cfg_kwargs_from_paper(P())
    assert kw["exit_mode"] == "atr"
    assert kw["atr_period"] == 20 and kw["atr_min_bars"] == 25
    assert abs(kw["atr_k_stop"] - 1.5) < 1e-9
    assert kw["ma_after_breakeven_only"] is False
    assert StopRuleConfig(**kw).exit_mode == "atr"


def test_exit_cfg_kwargs_defaults_when_none():
    from core.stop_rule_backtest import StopRuleConfig, exit_cfg_kwargs_from_paper

    kw = exit_cfg_kwargs_from_paper(None)
    assert StopRuleConfig(**kw).exit_mode == "legacy"


def test_honest_report_pessimistic_carries_exit_mode(monkeypatch):
    """悲观口径的 StopRuleConfig 必须与正向回测同源（唯一变量 = 滑点）。"""
    from core.paper_trading import honest_report as hr
    from core import stop_rule_backtest as srb

    class P:
        exit_mode = "atr"
        atr_period = 20
        atr_k_stop = 1.5
        stop_cap_ratio = 0.04
        atr_min_bars = 25
        leg1_r = 1.0
        leg2_r = 2.0
        leg1_frac = 0.4
        leg2_frac = 0.3
        breakeven_fee_ratio = 0.006
        trail_k_atr = 2.0
        time_stop_days = 5
        time_stop_min_r = 0.6
        ma_after_breakeven_only = False
        take_profit_pct = 6.0
        stop_loss_pct = -3.0
        slippage_pct = 0.1
        max_hold_days = 0
        day_drop_exit_pct = -3.0
        day_rise_exit_pct = 6.0
        day_exit_mode = "shadow"

    captured = []

    def _fake_run(con, *, cfg=None, pool=None, lookback_days=180, use_paper_config=True):
        captured.append(cfg)
        return {
            "available": True,
            "rows": [{"strategy_id": "P5-01", "n": 25, "avg_pnl_pct": 1.0,
                      "win_rate": 50.0, "profit_factor": 1.5, "sample_ok": True,
                      "sample_label": "样本中等"}],
            "summary": {"n_trades": 25, "win_rate": 50.0, "avg_pnl_pct": 1.0,
                        "profit_factor": 1.5, "total_pnl_amt": 100.0},
            "trades": [{"status": "ok", "net_pnl_pct": 1.0}],
            "pending_count": 0,
        }

    monkeypatch.setattr(srb, "run_stop_rule_backtest", _fake_run)
    monkeypatch.setattr("core.paper_trading.config.load_config", lambda **kw: P())
    rep = hr.build_honest_report(None)
    assert rep.get("available") is True, rep
    assert len(captured) == 2, captured
    pos_cfg, pess_cfg = captured
    assert pos_cfg.exit_mode == "atr" and pess_cfg.exit_mode == "atr"
    assert pess_cfg.atr_k_stop == pos_cfg.atr_k_stop
    assert pess_cfg.slippage_pct > pos_cfg.slippage_pct
    assert rep.get("trade_pcts") == [1.0]
    assert rep["pessimistic"].get("trade_pcts") == [1.0]


def test_min_signal_score_config_contract():
    from core.paper_trading.config import PaperTradingConfig

    c = PaperTradingConfig()
    assert float(c.min_signal_score) == 0.0
    assert c.min_signal_score_mode == "shadow"

    c2 = PaperTradingConfig()
    c2.min_signal_score = -5.0
    c2.__post_init__()
    assert float(c2.min_signal_score) == 0.0

    c3 = PaperTradingConfig()
    c3.min_signal_score_mode = "YES"
    c3.__post_init__()
    assert c3.min_signal_score_mode == "shadow"
