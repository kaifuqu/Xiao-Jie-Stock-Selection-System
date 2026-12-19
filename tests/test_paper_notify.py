# -*- coding: utf-8 -*-
"""tests/test_paper_notify.py — 模拟盘买入/卖出企微推送格式与 P6/P6L 标签单测（不碰 DuckDB / 不发网络）。

覆盖：
  · strategy_labels 已登记 P6 中线池与 P6L 中长期 4 子池中文标签
  · config.notify_sells 默认开启
  · 卖出消息格式（标题/价格/股数/金额/盈亏/出场原因/持有天数/战法/剩余现金）
  · P6L 专属出场原因中文（P6L_MA60_BREAK / MA60_P6L）
  · P6L_MA60_BREAK 与 STOP_LOSS 区分；未知原因安全回落
"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from core.paper_trading import engine  # noqa: E402
from core.paper_trading.config import load_config  # noqa: E402
from core.paper_trading.strategy_labels import format_strategy_line, strategy_label  # noqa: E402


def test_strategy_labels_cover_p6_and_p6l():
    assert strategy_label("P6-01") == "中线趋势A档"
    assert strategy_label("P6-02") == "中线趋势B档"
    assert strategy_label("P6-03") == "中线趋势C档"
    assert strategy_label("P6L-01") == "质量红利低波"
    assert strategy_label("P6L-02") == "低换手低波反转"
    assert strategy_label("P6L-03") == "趋势质量"
    assert strategy_label("P6L-04") == "均线趋势跟随"
    txt = format_strategy_line(["P6L-01"])
    assert "P6L-01" in txt and "质量红利低波" in txt


def test_notify_sells_default_on():
    c = load_config()
    assert bool(getattr(c, "notify_sells", True)) is True
    assert bool(getattr(c, "notify_buys", True)) is True


def test_sell_message_p6l_ma60():
    body = engine._format_paper_sell_message(
        "p6_longterm",
        [{
            "pool": "p6_longterm", "code": "600098", "name": "测试股",
            "price": 9.9, "shares": 1000, "amount": 9900.0,
            "pnl": -120.0, "pnl_pct": -0.012,
            "reason": engine.EXIT_P6L_MA60_BREAK, "holding_days": 26,
            "strategies": ["P6L-01"], "cash_after": 123456.0,
        }],
        ts="10:00:00",
    )
    assert "模拟盘卖出" in body and "p6_longterm" in body
    assert "600098" in body
    for key in ("卖出价", "卖出股数", "卖出金额", "盈亏", "出场原因", "持有天数", "战法", "剩余现金"):
        assert key in body, key
    assert "公差" not in body  # 防错字/乱码（应为「盈亏」）
    assert engine.EXIT_P6L_MA60_BREAK in body or "P6L" in body
    assert "P6L 破 MA60" in body
    assert "质量红利低波" in body


def test_sell_message_standard_and_unknown_reason():
    body = engine._format_paper_sell_message(
        "p3",
        [{
            "code": "600000", "name": "浦发银行", "price": 10.0, "shares": 100,
            "amount": 1000.0, "pnl": -30.0, "pnl_pct": -0.03,
            "reason": engine.EXIT_STOP_LOSS, "holding_days": 2,
            "strategies": ["P3-08"], "cash_after": 9999.0,
        }],
    )
    assert "止损" in body
    assert "模拟盘卖出" in body

    body2 = engine._format_paper_sell_message(
        "p3",
        [{"code": "600000", "name": "X", "price": 10.0, "shares": 100, "reason": "UNKNOWN_XYZ"}],
    )
    assert "UNKNOWN_XYZ" in body2  # 未知原因安全回落原值
    # 空列表不抛异常
    assert "模拟盘卖出" in engine._format_paper_sell_message("p3", [])


def test_exit_reason_cn_p6l():
    assert engine._EXIT_REASON_CN[engine.EXIT_P6L_MA60_BREAK] == "P6L 破 MA60（专属出场）"
    assert engine._EXIT_REASON_CN["MA60_P6L"] == "P6L 破 MA60（专属出场）"
    assert engine._EXIT_REASON_CN[engine.EXIT_STOP_LOSS] == "止损"
