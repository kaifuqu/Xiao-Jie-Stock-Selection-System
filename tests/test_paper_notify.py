# -*- coding: utf-8 -*-
"""tests/test_paper_notify.py — 模拟盘买入/卖出企微推送格式与战法标签单测（不碰 DuckDB / 不发网络）。

覆盖：
  · strategy_labels 已登记 P3/P4/P5 战法中文标签；已退役池标签安全回落
  · config.notify_sells 默认开启
  · 卖出消息格式（标题/价格/股数/金额/盈亏/出场原因/持有天数/战法/剩余现金）
  · 出场原因中文与未知原因安全回落
"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from core.paper_trading import engine  # noqa: E402
from core.paper_trading.config import load_config  # noqa: E402
from core.paper_trading.strategy_labels import format_strategy_line, strategy_label  # noqa: E402


def test_strategy_labels_cover_active_pools_and_retired_fallback():
    assert strategy_label("P3-01") == "右侧放量起爆，追强势突破"
    assert strategy_label("P5-31") == "低波趋势稳步向上"
    txt = format_strategy_line(["P3-01"])
    assert "P3-01" in txt and "右侧放量起爆" in txt
    # 已退役池标签安全回落（历史数据只读过滤，不展示专属白话标签）
    assert strategy_label("P6L-01").startswith("策略信号触发")
    assert "P6L-01" in format_strategy_line(["P6L-01"])


def test_notify_sells_default_on():
    c = load_config()
    assert bool(getattr(c, "notify_sells", True)) is True
    assert bool(getattr(c, "notify_buys", True)) is True


def test_sell_message_standard_and_unknown_reason():
    body = engine._format_paper_sell_message(
        "p3",
        [{
            "code": "600000", "name": "浦发银行", "price": 10.0, "shares": 100,
            "amount": 1000.0, "pnl": -30.0, "pnl_pct": -0.03,
            "reason": engine.EXIT_STOP_LOSS, "holding_days": 2,
            "strategies": ["P3-09"], "cash_after": 9999.0,
        }],
    )
    assert "止损" in body
    assert "模拟盘卖出" in body
    for key in ("卖出价", "卖出股数", "卖出金额", "盈亏", "出场原因", "持有天数", "战法", "剩余现金"):
        assert key in body, key
    assert "公差" not in body  # 防错字/乱码（应为「盈亏」）

    body2 = engine._format_paper_sell_message(
        "p3",
        [{"code": "600000", "name": "X", "price": 10.0, "shares": 100, "reason": "UNKNOWN_XYZ"}],
    )
    assert "UNKNOWN_XYZ" in body2  # 未知原因安全回落原值
    # 空列表不抛异常
    assert "模拟盘卖出" in engine._format_paper_sell_message("p3", [])


def test_exit_reason_cn():
    assert engine._EXIT_REASON_CN[engine.EXIT_STOP_LOSS] == "止损"
    assert engine._EXIT_REASON_CN[engine.EXIT_TAKE_PROFIT] == "止盈"
    assert engine._EXIT_REASON_CN[engine.EXIT_TIMEOUT] == "持有时长到期"
    assert "P6L_MA60_BREAK" not in engine._EXIT_REASON_CN
