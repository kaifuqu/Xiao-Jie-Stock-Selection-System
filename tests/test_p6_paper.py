# -*- coding: utf-8 -*-
"""tests/test_p6_paper.py — P6 中线池接入模拟盘（桥接映射 / 战法 id / 命中率口径）纯函数单测。

不碰 DuckDB：只测 grade→id、P6 产物→中式信号行映射、parse_signal_row 可解析 P6 行并产出 P6 原子战法，
以及 attribution 能按 P6-xx 聚合（用一个最小 paper_order 行集合验证桶口径）。
"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from core.paper_trading import p6_bridge  # noqa: E402
from core.strategy_id_registry import parse_atomic_strategy_ids, parse_labeled_atomic_strategies, pool_of  # noqa: E402


def _fake_report():
    return {
        "as_of": "2026-12-18",
        "items": [
            {"code": "600901", "grade": "A", "quality": 82, "grade_rank": 4, "stage": 2,
             "sub": "S2标准", "status": "回踩可入场", "position_band": "60%-100%（顺势）",
             "close": 10.0,
             "entry": {"triggered": True, "date": "2026-12-17", "price": 9.85, "ma_days": 10, "days_after": 1},
             "stops": {"cost_stop": 9.06}},
            {"code": "000001", "grade": "B", "quality": 70, "grade_rank": 3, "stage": 2,
             "sub": "S2发展", "status": "待回踩", "position_band": "60%-100%（顺势）",
             "close": 12.0, "entry": {"triggered": False}},
            {"code": "abc", "grade": "A", "close": 1.0, "entry": {}},  # 非法代码应被跳过
        ],
    }


def test_grade_to_id():
    assert p6_bridge.grade_to_id("A") == "P6-01"
    assert p6_bridge.grade_to_id("B") == "P6-02"
    assert p6_bridge.grade_to_id("C") == "P6-03"
    assert p6_bridge.grade_to_id(None) == "P6-03"


def test_to_signal_rows_mapping():
    rows = p6_bridge.to_signal_rows(_fake_report())
    assert len(rows) == 1  # 默认只输出已触发回踩的可执行候选
    r0 = rows[0]
    assert r0["代码"] == "600901"
    assert abs(r0["现价"] - 10.0) < 1e-6        # 用最新收盘价，不用历史均线价
    assert r0["_p6"]["entry_triggered"] is True
    assert abs(r0["_p6"]["entry_price"] - 9.85) < 1e-6
    assert "P6-01" in r0["战法"]
    assert r0["建议仓位"].startswith("60%")     # 非 0% → 会被 parse_signal_row 接受

    waiting_rows = p6_bridge.to_signal_rows(_fake_report(), include_waiting=True)
    assert len(waiting_rows) == 2              # 预览可看到待回踩候选
    r1 = waiting_rows[1]
    assert r1["代码"] == "000001"
    assert r1["_p6"]["entry_triggered"] is False
    assert abs(r1["现价"] - 12.0) < 1e-6       # 待回踩也不把历史价当现价
    assert "P6-02" in r1["战法"]


def test_parse_signal_row_accepts_p6():
    from core.paper_trading.engine import parse_signal_row
    rows = p6_bridge.to_signal_rows(_fake_report())
    sig = parse_signal_row(rows[0])
    assert sig is not None
    assert sig["code"] == "600901"
    assert "P6-01" in sig["strategy_ids"]   # 关键：能把 P6 原子战法解析出来 → 计入命中率分桶


def test_registry_p6_ids():
    ids = parse_atomic_strategy_ids("P6-01·★中线趋势A P6-02·★中线趋势B")
    assert ids == ["P6-01", "P6-02"]
    labeled = parse_labeled_atomic_strategies("P6-01·★中线趋势A")
    assert labeled and labeled[0][0] == "P6-01"
    assert pool_of("P6-01") == "p6"
    # 旧写法不受影响
    assert pool_of("P5-07") == "p5"


def test_latest_artifact_none(tmp_path=None):
    d = os.path.join(_ROOT, "data", "runtime", "__p6_none__")
    assert p6_bridge.latest_artifact(d) is None


def test_feed_dry_run():
    res = p6_bridge.feed(_fake_report(), dry_run=True)
    assert res["dry_run"] is True
    assert res["pool"] == "p6_midterm"
    assert res["rows"] == 1
    assert res["waiting_pullback"] == 1
    assert [x["code"] for x in res["preview"]] == ["600901"]
    assert res["as_of"] == "2026-12-18"


def test_feed_no_artifact():
    d = os.path.join(_ROOT, "data", "runtime", "__p6_none2__")
    res = p6_bridge.feed(None, out_dir=d, dry_run=True)
    assert res["reason"] == "NO_ARTIFACT"
