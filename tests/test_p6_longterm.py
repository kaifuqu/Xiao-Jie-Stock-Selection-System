# -*- coding: utf-8 -*-
"""tests/test_p6_longterm.py — P6 中长期低换手池 4 子池纯函数 golden 单测（不碰 DuckDB）。

用合成截面验证：各子池能选出符合闸门的票、ST 被排除、缺列自动降级不抛异常、screen_all 返回 4 键。
"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from core.p6_longterm import screener  # noqa: E402


def _df():
    base = {
        "ma20_slope_5": 0.2, "atr_pct": 2.0, "bias_20": 0.0, "dv_ratio": 0.0,
        "pe_ttm": 20.0, "pb": 2.0, "turnover_rate_f": 3.0, "amount": 200000.0,
        "circ_mv": 300000.0, "rsi_14": 60.0,
    }
    rows = []
    # 1) 红利低波：高股息 + 低波 + close≈ma60 + 不深破位
    rows.append(dict(base, ts_code="600001.SH", name="红利银行", industry="银行",
                     close=10.2, ma20=10.1, ma60=10.0, ma120=9.5,
                     ma20_slope_5=0.1, atr_pct=1.6, dv_ratio=4.5, pe_ttm=8.0, pb=1.0,
                     turnover_rate_f=2.0, bias_20=1.0))
    # 2) 低换手低波反转：bias≈-4、换手低、波动低
    rows.append(dict(base, ts_code="000002.SZ", name="低换手股", industry="食品饮料",
                     close=11.5, ma20=12.0, ma60=12.5, ma120=12.2,
                     ma20_slope_5=-0.1, atr_pct=2.4, turnover_rate_f=2.6, bias_20=-4.2))
    # 3) 趋势质量：斜率>0、ma60>ma120、close 回踩 ma20、RSI 适中
    rows.append(dict(base, ts_code="600003.SH", name="趋势质量股", industry="电子",
                     close=10.3, ma20=10.2, ma60=10.5, ma120=10.0,
                     ma20_slope_5=0.6, rsi_14=62.0, pe_ttm=15.0, pb=2.2, bias_20=1.0))
    # 4) 均线趋势跟随：ma20>ma60>ma120 多头、close 回踩 ma60 附近
    rows.append(dict(base, ts_code="000004.SZ", name="多头排列股", industry="机械",
                     close=10.6, ma20=11.0, ma60=10.5, ma120=10.0,
                     ma20_slope_5=0.4, bias_20=-3.6))
    # 5) ST：应被排除
    rows.append(dict(base, ts_code="600005.SH", name="ST某股", industry="银行",
                     close=10.0, ma20=10.1, ma60=10.0, ma120=9.5, dv_ratio=5.0, atr_pct=1.5))
    # 6) 缺列(全 NaN)：应被通用闸/中性降级安全处理，不抛异常
    rows.append({"ts_code": "600006.SH", "name": "缺列股", "close": 5.0})
    return pd.DataFrame(rows)


def test_screen_all_keys():
    out = screener.screen_all(_df())
    assert set(out.keys()) == {"P6L-01", "P6L-02", "P6L-03", "P6L-04"}


def test_ql_vol_picks_dividend():
    out = screener.select_ql_vol(_df())
    codes = [c["code"] for c in out]
    assert "600001.SH" in codes
    assert "600005.SH" not in codes  # ST 被排除
    assert out[0]["strategy_id"] == "P6L-01"
    assert out[0]["score"] > 0


def test_lt_reversal_picks_pullback():
    out = screener.select_lt_reversal(_df())
    codes = [c["code"] for c in out]
    assert "000002.SZ" in codes
    assert out[0]["strategy_id"] == "P6L-02"


def test_quality_momentum():
    out = screener.select_quality_momentum(_df())
    codes = [c["code"] for c in out]
    assert "600003.SH" in codes
    assert out[0]["strategy_id"] == "P6L-03"


def test_trend_follow():
    out = screener.select_trend_follow(_df())
    codes = [c["code"] for c in out]
    assert "000004.SZ" in codes
    assert out[0]["strategy_id"] == "P6L-04"


def test_candidate_shape():
    out = screener.select_ql_vol(_df())
    cand = out[0]
    for k in ("code", "name", "price", "score", "strategy_id", "sub_pool", "reason", "factors"):
        assert k in cand
    assert 0 <= cand["score"] <= 100


def test_empty_no_crash():
    empty = pd.DataFrame({"ts_code": [], "close": []})
    out = screener.screen_all(empty)
    assert all(isinstance(v, list) and v == [] for v in out.values())


def test_registry_parses_p6l():
    from core.strategy_id_registry import parse_atomic_strategy_ids, parse_labeled_atomic_strategies, pool_of, canonical_id
    ids = parse_atomic_strategy_ids("P6L-01·★质量红利低波 P6L-04·★均线趋势跟随")
    assert ids == ["P6L-01", "P6L-04"]
    lab = parse_labeled_atomic_strategies("P6L-01·★质量红利低波")
    assert lab and lab[0][0] == "P6L-01" and "质量红利低波" in lab[0][1]
    assert pool_of("P6L-01") == "p6"
    assert canonical_id("p6l-02") == "P6L-02"
    # 既有写法不受影响
    assert canonical_id("P6-01") == "P6-01"
    assert canonical_id("P5-05B") == "P5-05B"
    assert pool_of("P5-07") == "p5"


def test_build_module_imports():
    from core.p6_longterm import build  # noqa: F401


def test_bridge_to_signal_rows():
    from core.paper_trading import p6_longterm_bridge as br
    report = {
        "as_of": "2026-12-17",
        "sub_pools": {
            "P6L-01": {"label": "质量红利低波", "count": 1, "items": [
                {"code": "600098", "strategy_id": "P6L-01", "sub_pool": "质量红利低波",
                 "price": 6.65, "score": 88.0, "industry": "公用事业", "reason": "股息率"}
            ]},
            "P6L-02": {"label": "低换手低波反转", "count": 1, "items": [
                {"code": "600098", "strategy_id": "P6L-02", "sub_pool": "低换手低波反转",
                 "price": 6.65, "score": 70.0, "industry": "公用事业", "reason": "换手低"}
            ]},
        },
    }
    rows = br.to_signal_rows(report)
    assert len(rows) == 1  # 同 code 去重，保留最高分子池
    row = rows[0]
    assert row["代码"] == "600098"
    assert abs(row["现价"] - 6.65) < 1e-6
    assert "P6L-01" in row["战法"]
    from core.paper_trading.engine import parse_signal_row
    sig = parse_signal_row(row)
    assert sig is not None and "P6L-01" in sig["strategy_ids"]


def test_industry_cap():
    # 造 6 只同行业且都满足 P6L-01 闸门 → 行业上限 4 只
    rows = []
    for i in range(6):
        rows.append({"ts_code": f"60010{i}.SH", "name": f"银行{i}", "industry": "银行",
                     "close": 10.2, "ma20": 10.1, "ma60": 10.0, "ma120": 9.5,
                     "ma20_slope_5": 0.1, "atr_pct": 1.6, "bias_20": 1.0, "dv_ratio": 4.5,
                     "pe_ttm": 8.0, "pb": 1.0, "turnover_rate_f": 2.0, "amount": 200000.0,
                     "circ_mv": 300000.0, "rsi_14": 60.0})
    out = screener.select_ql_vol(pd.DataFrame(rows), {"max_per_industry": 4})
    assert len(out) <= 4
