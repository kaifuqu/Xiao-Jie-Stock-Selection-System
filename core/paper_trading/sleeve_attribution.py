# -*- coding: utf-8 -*-
"""四桶归因：new / legacy / mixed / long（不做 sleeve NAV，仅市值/胜率/持仓分红）。"""
from __future__ import annotations

import json
import logging
from typing import Any, Dict, Iterable, List

_log = logging.getLogger(__name__)

TABLE = "paper_sleeve_attribution"
BUCKETS = ("new", "legacy", "mixed", "long")
NEW_SIX = frozenset({"P4-18", "P4-19", "P4-20", "P5-29", "P5-30", "P5-31"})

_DDL = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    trade_date VARCHAR,
    sleeve VARCHAR,
    n_trades INTEGER,
    realized_pnl DOUBLE,
    unrealized_pnl DOUBLE,
    gross_exposure DOUBLE,
    avg_cost DOUBLE,
    win_rate DOUBLE,
    avg_hold_days DOUBLE,
    updated_at VARCHAR,
    PRIMARY KEY (trade_date, sleeve)
)
"""


def _ids(raw: Any) -> List[str]:
    if raw is None:
        return []
    if isinstance(raw, (list, tuple, set)):
        items = [str(x).strip().upper() for x in raw]
    else:
        s = str(raw).strip()
        if s.startswith("["):
            try:
                items = [str(x).strip().upper() for x in json.loads(s)]
            except Exception:
                items = []
        else:
            items = [x.strip().upper() for x in s.replace(";", ",").replace(" ", ",").split(",") if x.strip()]
    return [x for x in items if x and x != "P5-00"]


def classify_sleeve(raw_ids: Any, pool: str = "") -> str:
    p = str(pool or "").strip().lower()
    if p in ("p6_midterm", "p6_longterm", "p6", "p6l"):
        return "long"
    ids = _ids(raw_ids)
    if any(x.startswith("P6L-") or x.startswith("P6-") for x in ids):
        return "long"
    if not ids:
        return "legacy"
    new_hit = any(x in NEW_SIX for x in ids)
    old_hit = any(x not in NEW_SIX for x in ids)
    if new_hit and old_hit:
        return "mixed"
    if new_hit:
        return "new"
    return "legacy"


def ensure_table(con: Any) -> None:
    con.execute(_DDL)


def _f(v: Any) -> float:
    try:
        return float(v or 0.0)
    except Exception:
        return 0.0


def _i(v: Any) -> int:
    try:
        return int(float(v or 0.0))
    except Exception:
        return 0


def build_rows_for_day(con: Any, trade_date: str) -> List[Dict[str, Any]]:
    """按当日已有持仓/订单汇总四桶指标。"""
    td = str(trade_date or "").replace("-", "")[:8]
    iso = f"{td[:4]}-{td[4:6]}-{td[6:8]}" if len(td) == 8 else td
    out: Dict[str, Dict[str, Any]] = {}
    # 当日已实现：SELL 流水；但只取当日平仓（按 position_key 聚合 trade 级）
    try:
        sells = con.execute(
            "SELECT pool, strategy_ids, position_key, pnl, holding_days FROM paper_order "
            "WHERE trade_date = ? AND side = 'SELL'", [td]
        ).fetchall()
    except Exception:
        sells = []
    seen_keys = set()
    for pool, sid, pk, pnl, hd in sells:
        sleeve = classify_sleeve(sid, pool)
        r = out.setdefault(sleeve, {"realized_pnl": 0.0, "wins": 0, "n_closed": 0,
                                    "hold_sum": 0.0, "hold_n": 0})
        r["realized_pnl"] += _f(pnl)
        r["n_closed"] += 1
        if _f(pnl) > 0:
            r["wins"] += 1
        if hd is not None:
            r["hold_sum"] += _f(hd)
            r["hold_n"] += 1
    # 持仓快照
    try:
        poss = con.execute(
            "SELECT pool, strategy_ids, shares, last_price, net_cost, unrealized_pnl "
            "FROM paper_position"
        ).fetchall()
    except Exception:
        poss = []
    for pool, sid, shares, price, cost, upnl in poss:
        sleeve = classify_sleeve(sid, pool)
        r = out.setdefault(sleeve, {"realized_pnl": 0.0, "wins": 0, "n_closed": 0,
                                    "hold_sum": 0.0, "hold_n": 0, "gross": 0.0,
                                    "cost_sum": 0.0, "cost_n": 0, "unreal": 0.0})
        px = _f(price)
        sh = _i(shares)
        r["gross"] = r.get("gross", 0.0) + (px * sh if px > 0 else _f(cost))
        r["unreal"] = r.get("unreal", 0.0) + _f(upnl)
        r["cost_sum"] = r.get("cost_sum", 0.0) + _f(cost)
        r["cost_n"] = r.get("cost_n", 0) + 1
    rows = []
    for sleeve in BUCKETS:
        r = out.get(sleeve)
        if not r:
            continue
        nc = int(r.get("n_closed", 0))
        rows.append({
            "trade_date": td, "sleeve": sleeve,
            "n_trades": nc,
            "realized_pnl": round(_f(r.get("realized_pnl")), 2),
            "unrealized_pnl": round(_f(r.get("unreal")), 2),
            "gross_exposure": round(_f(r.get("gross")), 2),
            "avg_cost": round(_f(r.get("cost_sum")) / max(1, int(r.get("cost_n") or 0)), 2) if r.get("cost_n") else None,
            "win_rate": round(int(r.get("wins", 0)) / nc, 4) if nc else None,
            "avg_hold_days": round(_f(r.get("hold_sum")) / max(1, int(r.get("hold_n") or 0)), 2) if r.get("hold_n") else None,
            "updated_at": td,
        })
    return rows


def settle_sleeve_attribution(con: Any, trade_date: str) -> int:
    """写入当日四桶归因行（幂等；只写有数据的桶）。"""
    try:
        ensure_table(con)
    except Exception:
        pass
    rows = build_rows_for_day(con, trade_date)
    for r in rows:
        con.execute(
            f"INSERT OR REPLACE INTO {TABLE} VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [r["trade_date"], r["sleeve"], r["n_trades"], r["realized_pnl"],
             r["unrealized_pnl"], r["gross_exposure"], r["avg_cost"],
             r["win_rate"], r["avg_hold_days"], r["updated_at"]],
        )
    return len(rows)
