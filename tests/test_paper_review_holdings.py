# -*- coding: utf-8 -*-
"""回归：每日盘后复盘推送必须展示 P2–P6（含 P6 中线 / P6 长线）全部持仓。"""
from core.notification.paper_review import build_payload, format_paper_review


def _position(code, name, pool, pnl, pct):
    return {
        "code": code,
        "name": name,
        "pool": pool,
        "shares": 1000,
        "buy_price": 10.0,
        "price": 11.0,
        "market_value": 11000.0,
        "unrealized_pnl": pnl,
        "unrealized_pnl_pct": pct,
    }


def test_daily_review_contains_p2_to_p6_holdings():
    snap = {
        "account": {
            "total_asset": 3000000.0,
            "total_pnl": 0.0,
            "total_return": 0.0,
            "day_pnl": 0.0,
            "position_count": 6,
        },
        "positions": [
            _position("600001", "P2样本", "p2", 100.0, 0.01),
            _position("600002", "P3样本", "p3", 200.0, 0.02),
            _position("600003", "P4样本", "p4", 300.0, 0.03),
            _position("600004", "P5样本", "p5", 400.0, 0.04),
            _position("600005", "P6中线样本", "p6_midterm", 500.0, 0.05),
            _position("600006", "P6长线样本", "p6_longterm", -600.0, -0.06),
        ],
        "today": {"date": "20261221"},
        "progress": {"day_index": 0, "cohort_days": 100},
    }

    payload = build_payload(snap)
    assert payload["n_positions"] == 6
    assert [p["pool"] for p in payload["positions"]] == [
        "p2", "p3", "p4", "p5", "p6_midterm", "p6_longterm",
    ]
    assert payload["positions"][0]["unrealized_pnl_pct"] == 1.0
    assert payload["positions"][-1]["unrealized_pnl_pct"] == -6.0

    body = format_paper_review(payload)
    assert "当前持仓（P2–P6，6 只）" in body
    for pool_label in ("**P2竞价**（1只）", "**P3盘中**（1只）", "**P4尾盘**（1只）",
                       "**P5盘后**（1只）", "**P6中线**（1只）", "**P6长线**（1只）"):
        assert pool_label in body
    assert "600001 P2样本" in body
    assert "600006 P6长线样本" in body
