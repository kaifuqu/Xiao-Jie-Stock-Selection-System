# -*- coding: utf-8 -*-
"""横截面期望收益影子模型（q4a）：只读历史 T+N / 已平仓收益 + Wilson 收缩，绝不改 live。

E[ret] = wr_shrunk * avg_win_pct - (1 - wr_shrunk) * avg_loss_pct
wr_shrunk = (wins + z^2/2) / (n + z^2)  （Wilson 中心，小样本自动向 0.5 收缩）
数据源（只读导出包，不碰 DuckDB）：
  1) trades_closed.csv: net_pnl_pct（已扣费用，权重 1.0）
  2) entry_gate_shadow.csv: t3_ret_pct / t1_ret_pct（T+N 毛收益，扣估计成本 0.15%）
     通过 (trade_date, code) 关联 pending_queue.csv / signals_all.csv 取 strategy_ids
所有结果仅写 decision_ledger 的 expected_return_shadow 事件，不改任何评分/交易字段。
"""
from __future__ import annotations

import csv
import math
import os
from collections import defaultdict
from typing import Any, Dict, List, Optional, Set

from core.observation import decision_ledger as _dl

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
OUT_PATH = os.path.join(ROOT, "data", "runtime", "observability", "expected_return_shadow.jsonl")
Z = 1.96
MIN_SAMPLES = 3
MIN_RELIABLE = 10
COST_BPS = 0.15  # 估计双边成本 0.15%（佣金+印花税+滑点）


def _f(v: Any, d: float = 0.0) -> float:
    try:
        x = float(v)
        return x if math.isfinite(x) else d
    except (TypeError, ValueError):
        return d


def _d8(v: Any) -> str:
    return "".join(ch for ch in str(v or "") if ch.isdigit())[:8]


def _c6(v: Any) -> str:
    return str(v or "").split(".")[0][:6]


def _sids(v: Any) -> List[str]:
    s = str(v or "").strip("[]\"' ").replace('"', "")
    return [x.strip() for x in s.split(",") if x.strip()]


def shrink_win_rate(wins: int, n: int, z: float = Z) -> float:
    if n <= 0:
        return 0.0
    return (wins + z * z / 2.0) / (n + z * z)


def _latest_export_dir() -> str:
    base = os.path.join(ROOT, "data", "exports")
    dirs = [d for d in os.listdir(base) if d.isdigit() and os.path.isfile(os.path.join(base, d, "trades_closed.csv"))]
    return os.path.join(base, max(dirs)) if dirs else ""


def _csv_rows(directory: str, name: str) -> List[Dict[str, Any]]:
    path = os.path.join(directory, name + ".csv")
    if not directory or not os.path.isfile(path):
        return []
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def _sid_map(rows: List[Dict[str, Any]], date_key: str, code_key: str) -> Dict[Any, List[str]]:
    out: Dict[Any, List[str]] = {}
    for r in rows:
        k = (_d8(r.get(date_key)), _c6(r.get(code_key)))
        if k[0] and k[1]:
            out[k] = _sids(r.get("strategy_ids") or r.get("strategies"))
    return out


def fit(rows: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Dict[str, Any]]:
    """按 strategy_id 拟合期望收益；显式传 rows 时只按该样本拟合（便于自测）。"""
    buckets: Dict[str, List[float]] = defaultdict(list)
    sources: Dict[str, Set[str]] = defaultdict(set)
    if rows is not None:
        for r in rows:
            pct = r.get("net_pnl_pct")
            if pct in (None, ""):
                continue
            v = _f(pct)
            for sid in _sids(r.get("strategy_ids")) or ["UNKNOWN"]:
                buckets[sid].append(v)
                sources[sid].add("closed_trades")
    else:
        exp_dir = _latest_export_dir()
        closed = _csv_rows(exp_dir, "trades_closed")
        for r in closed:
            pct = r.get("net_pnl_pct")
            if pct in (None, ""):
                continue
            v = _f(pct)
            for sid in _sids(r.get("strategy_ids")) or ["UNKNOWN"]:
                buckets[sid].append(v)
                sources[sid].add("closed_trades")
        # T+N 前向收益（含被入场闸拦下的样本，避免幸存者偏差）
        sid_map: Dict[Any, List[str]] = {}
        sid_map.update(_sid_map(_csv_rows(exp_dir, "pending_queue"), "signal_date", "code"))
        sid_map.update(_sid_map(_csv_rows(exp_dir, "signals_all"), "trade_date", "ts_code"))
        for g in _csv_rows(exp_dir, "entry_gate_shadow"):
            raw = g.get("t3_ret_pct") if g.get("t3_ret_pct") not in (None, "") else g.get("t1_ret_pct")
            if raw in (None, ""):
                continue
            k = (_d8(g.get("trade_date")), _c6(g.get("code")))
            ids = sid_map.get(k) or []
            if not ids:
                continue
            v = _f(raw) - COST_BPS
            for sid in ids:
                buckets[sid].append(v)
                sources[sid].add("forward_tn")
    out: Dict[str, Dict[str, Any]] = {}
    for sid, arr in buckets.items():
        n = len(arr)
        wins = sum(1 for x in arr if x > 0)
        avg_win = sum(x for x in arr if x > 0) / wins if wins else 0.0
        avg_loss = sum(-x for x in arr if x <= 0) / (n - wins) if n > wins else 0.0
        wr = shrink_win_rate(wins, n)
        exp = wr * avg_win - (1.0 - wr) * avg_loss if n >= MIN_SAMPLES else 0.0
        out[sid] = {
            "n": n, "wins": wins, "win_rate_shrunk": round(wr, 4),
            "avg_win_pct": round(avg_win, 4), "avg_loss_pct": round(avg_loss, 4),
            "expected_ret_pct": round(exp, 4),
            "pf": round((wins * avg_win) / ((n - wins) * avg_loss), 4)
            if (n - wins) and avg_loss > 0 else None,
            "reliable": n >= MIN_RELIABLE,
            "sources": sorted(sources[sid]),
        }
    return out


def shadow_score_rows(pool_key: str, rows: List[Dict[str, Any]],
                      model: Optional[Dict[str, Dict[str, Any]]] = None) -> int:
    """为一批扫描正式行打影子期望分，落 decision_ledger；不改 live 任何字段。"""
    model = model if model is not None else fit()
    if not model or not rows:
        return 0
    n = 0
    for r in rows:
        if not isinstance(r, dict):
            continue
        code = str(r.get("代码") or r.get("code") or "")
        ids = _sids(r.get("strategy_ids"))
        vals = [float(model[s]["expected_ret_pct"]) for s in ids if s in model and model[s]["n"] >= MIN_SAMPLES]
        exp = sum(vals) / len(vals) if vals else None
        _dl.emit("expected_return_shadow", pool=pool_key, code=_c6(code),
                 signal_uid=_dl.signal_uid(r.get("trade_date") or r.get("date"), pool_key, code),
                 strategy_ids=ids, expected_ret_pct=exp,
                 n_models=len(vals), shadow_only=True)
        n += 1
    return n


def _self_test() -> None:
    sample = [
        {"strategy_ids": "P3-07", "net_pnl_pct": 2.0},
        {"strategy_ids": "P3-07", "net_pnl_pct": -5.0},
        {"strategy_ids": "P3-07", "net_pnl_pct": 4.0},
        {"strategy_ids": "P3-07", "net_pnl_pct": -4.5},
    ]
    m = fit(sample)
    assert "P3-07" in m and m["P3-07"]["n"] == 4 and not m["P3-07"]["reliable"]
    assert 0.0 < shrink_win_rate(5, 10) < 1.0
    full = fit()
    print(f"[expected_return_shadow] self-test OK | strategies={len(full)} | "
          f"reliable={sum(1 for x in full.values() if x['reliable'])}")


if __name__ == "__main__":
    _self_test()
