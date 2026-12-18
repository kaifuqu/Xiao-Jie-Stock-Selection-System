# -*- coding: utf-8 -*-
"""tests/test_p6l_exit.py — P6 中长期 MA60 破位专属出场（按 strategy_id 生效，只影响 P6L 仓位）。

纯函数单测，不碰 DuckDB：
  - _is_p6l_position：只认 P6L-0x（P6-01 / P3-01 / P5-07 等其它池一律 False）
  - _p6l_ma60_break：现价 < MA60 才触发；MA60 缺失/<=0 不误杀
  - _LEGACY_LEG_MAP：EXIT_P6L_MA60_BREAK → MA60_P6L（归因腿标签唯一口径）
  - config 默认：p6l_ma60_exit_enabled=True、p6l_ma60_period=60
"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from core.paper_trading import engine  # noqa: E402
from core.paper_trading.config import load_config  # noqa: E402


def test_only_p6l_positions_match():
    assert engine._is_p6l_position({"strategy_ids": "P6L-01"}) is True
    assert engine._is_p6l_position({"strategy_ids": "P6L-04"}) is True
    assert engine._is_p6l_position({"strategy_ids": ["P6L-02"]}) is True
    assert engine._is_p6l_position({"strategy_ids": "P6L-01,P6L-03"}) is True
    # 其它池 / 旧 P6 中线（P6-01/02/03）绝不能命中
    for other in ("P6-01", "P6-02", "P6-03", "P5-07", "P3-01", "P4-08",
                  "P2-01", "P1-07", "", None):
        assert engine._is_p6l_position({"strategy_ids": other}) is False, other
    assert engine._is_p6l_position({}) is False


def test_ma60_break_condition():
    assert engine._p6l_ma60_break(9.9, 10.0) is True    # 现价跌破 MA60 → 清仓
    assert engine._p6l_ma60_break(10.0, 10.0) is False   # 恰好等于不触发
    assert engine._p6l_ma60_break(10.1, 10.0) is False   # 在均线上方不动
    assert engine._p6l_ma60_break(9.9, 0.0) is False     # MA60 缺失 → 不误杀
    assert engine._p6l_ma60_break(9.9, None) is False
    assert engine._p6l_ma60_break(None, 10.0) is False


def test_exit_reason_and_leg_label():
    assert engine.EXIT_P6L_MA60_BREAK == "P6L_MA60_BREAK"
    assert engine._legacy_leg_label(engine.EXIT_P6L_MA60_BREAK) == "MA60_P6L"
    # 既有腿标签不受影响
    assert engine._legacy_leg_label(engine.EXIT_STOP_LOSS) == "STOP"
    assert engine._legacy_leg_label(engine.EXIT_MA20_BREAK) == "MA20"


def test_config_defaults():
    c = load_config()
    assert bool(c.p6l_ma60_exit_enabled) is True
    assert int(c.p6l_ma60_period) == 60
