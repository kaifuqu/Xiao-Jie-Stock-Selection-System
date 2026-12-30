# -*- coding: utf-8 -*-
"""全模拟验证数据包一键导出（只读；9 张宽表 CSV + JSON + manifest）。

用法：
    python tools/export_validation_pack.py                       # 默认导出到 data/exports/<今日>
    python tools/export_validation_pack.py --out D:/tmp/exp      # 指定目录
    python tools/export_validation_pack.py --start 20261201      # 只看 20261201 起

DuckDB 单进程写锁：daemon 运行时可能无法 read_only 打开主库。
此时脚本自动降级为「运行时产物快照」导出（仍产出 8 张空表头 CSV + runtime_snapshot.json），
并在 manifest 中标记 db_locked=true；停机窗口重跑即可得到完整 8 张宽表。
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
import sys
from datetime import datetime
from typing import Any, Dict, List, Optional

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

DEFAULT_DB = os.path.join(ROOT, "data", "quant_data.duckdb")
DEFAULT_RUNTIME = os.path.join(ROOT, "data", "runtime")

TABLES = (
    "overview_daily",
    "signals_all",
    "orders_all",
    "trades_closed",
    "pending_queue",
    "entry_gate_shadow",
    "push_vs_fill",
    "attribution_by_strategy",
    "ab_gate_summary",
)

RETIRED_POOLS = frozenset({"p2", "p6", "p6_midterm", "p6_longterm", "p6l"})
CURRENT_POOLS = frozenset({"p1_high_pool", "p3", "p4", "p5", "panel", ""})

COLS = {
    "overview_daily": [
        "trade_date", "cash", "market_value", "total_asset", "daily_pnl", "daily_pnl_pct",
        "cum_pnl", "cum_return", "drawdown_pct", "position_count", "trade_count", "total_fee",
        "rule_version", "cohort_start", "cash_pct", "risk_heat_pct", "exit_mode",
        "bench_close", "bench_return", "excess_return", "bench2_close", "bench2_return",
        "excess2_return",
    ],
    "signals_all": [
        "signal_uid", "trade_date", "log_date", "ts_code", "name", "pool", "strategy",
        "strategy_ids", "strategies", "score", "pool_score", "burst_score", "regime",
        "push_price", "pre_close", "entry_basis", "rank_in_pool", "is_observation", "pushed",
        "exit_template", "suggested_position", "stop_loss_price", "stop_loss_pct",
        "take_profit_half_price", "take_profit_full_price", "max_hold_days",
        "red_card_blocked", "data_quality_flags",
    ],
    "orders_all": [
        "order_id", "client_order_id", "side", "order_ts", "entry_phase", "trade_date",
        "pool", "code", "name", "strategy_ids", "strategy_names", "signal_score",
        "exec_price", "shares", "gross_amount", "commission", "stamp_tax", "transfer_fee",
        "total_fee", "cash_delta", "buy_price_raw", "pnl", "pnl_pct", "holding_days",
        "exit_reason", "skip_reason", "note", "sizing_scheme", "mfe_pct", "mae_pct",
        "both_touched", "rule_version", "exit_leg", "exit_mode", "r_multiple",
        "peak_price", "mfe_capture_ratio", "sector", "regime_primary", "regime_sentiment",
        "position_key",
    ],
    "trades_closed": [
        "position_key", "code", "name", "signal_date", "buy_date", "sell_date", "pool",
        "strategy_ids", "strategy_names", "score", "buy_price_raw", "buy_price_exec",
        "sell_price", "shares", "holding_days", "net_pnl", "net_pnl_pct", "r_multiple",
        "exit_reason", "exit_leg", "hit_stop", "hit_take", "mfe_pct", "mae_pct",
        "entry_phase", "sector", "regime_primary", "regime_sentiment", "rule_version",
        "exit_mode",
    ],
    "pending_queue": [
        "pending_id", "signal_date", "pool", "code", "name", "price_raw", "score",
        "strategy_ids", "strategy_names", "is_obs", "status", "created_ts",
        "executed_trade_date", "executed_price", "drop_reason",
    ],
    "entry_gate_shadow": [
        "trade_date", "code", "pool", "gate", "status", "drop_reason", "limit_up_pct",
        "limit_down_pct", "t1_ret_pct", "t3_ret_pct", "source",
    ],
    "push_vs_fill": [
        "signal_date", "pool", "code", "pushed", "enqueued", "bought", "status",
        "drop_reason", "not_enq", "not_pushed", "score", "push_price",
        "executed_trade_date", "executed_price", "strategies",
    ],
    "attribution_by_strategy": [
        "rule_version", "pool", "strategy_id", "entry_phase", "regime_primary", "sector",
        "n_trades", "independent_days", "wins", "win_rate", "wilson_lo95", "payoff",
        "expectancy_pct", "avg_mdd_pct", "avg_excess_blend_pct", "pnl_share", "total_pnl",
    ],
    "ab_gate_summary": [
        "report", "group", "n", "outcome_n", "win_rate", "avg_ret_pct", "total_pnl", "note",
    ],
}


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _norm8(v: Any) -> str:
    return str(v or "").replace("-", "")[:8]


def _f(v: Any, d: float = 0.0) -> float:
    try:
        x = float(v)
        return x if math.isfinite(x) else d
    except (TypeError, ValueError):
        return d


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _wilson_lo95(wins: int, n: int, z: float = 1.96) -> float:
    if n <= 0:
        return 0.0
    p = wins / n
    denom = 1.0 + z * z / n
    center = p + z * z / (2.0 * n)
    margin = z * math.sqrt((p * (1.0 - p) + z * z / (4.0 * n)) / n)
    return max(0.0, (center - margin) / denom)


def _available_cols(con: Any, table: str, wanted: List[str]) -> List[str]:
    try:
        have = {str(r[0]) for r in con.execute(f"DESCRIBE {table}").fetchall()}
        return [c for c in wanted if c in have]
    except Exception:
        return []


def _safe_rows(con: Any, table: str, cols: List[str], start: str = "") -> List[Dict[str, Any]]:
    cols = _available_cols(con, table, cols)
    if not cols:
        return []
    sql = f"SELECT {', '.join(cols)} FROM {table}"
    params: List[Any] = []
    if start and _available_cols(con, table, ["trade_date"]):
        sql += " WHERE REPLACE(CAST(trade_date AS VARCHAR),'-','') >= ?"
        params.append(start)
    try:
        cur = con.execute(sql, params)
        names = [str(d[0]) for d in cur.description]
        return [dict(zip(names, row)) for row in cur.fetchall()]
    except Exception:
        return []


def _runtime_jsonl(path: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    if not os.path.isfile(path):
        return out
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        out.append(obj)
                except Exception:
                    continue
    except Exception:
        pass
    return out


def _load_runtime_snapshot(runtime_dir: str) -> Dict[str, Any]:
    names = (
        "state/go_live_gate.json",
        "state/sniper_pipeline_state.json",
        "state/data_passport_current.json",
        "state/market_context.json",
        "observability/daemon_task_matrix.json",
        "observability/daemon_daily_summary.json",
        "state/strategy_cards.json",
        "state/intraday_snapshots.json",
    )
    snap: Dict[str, Any] = {}
    for rel in names:
        p = os.path.join(runtime_dir, *rel.split("/"))
        if os.path.isfile(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    snap[rel.replace("/", "_")] = json.load(f)
            except Exception:
                pass
    rec_dir = os.path.join(runtime_dir, "reconcile")
    if os.path.isdir(rec_dir):
        files = sorted(x for x in os.listdir(rec_dir) if x.endswith(".json"))
        if files:
            try:
                with open(os.path.join(rec_dir, files[-1]), "r", encoding="utf-8") as f:
                    snap["latest_reconcile"] = json.load(f)
            except Exception:
                pass
    return snap


def _build_trades_closed(orders: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    buckets: Dict[str, Dict[str, Any]] = {}
    for o in orders:
        if str(o.get("side") or "").upper() != "SELL":
            continue
        key = str(o.get("position_key") or f"{o.get('code')}|{o.get('trade_date')}")
        b = buckets.setdefault(key, {"sells": [], "buy": None})
        b["sells"].append(o)
    for o in orders:
        if str(o.get("side") or "").upper() != "BUY":
            continue
        key = str(o.get("position_key") or f"{o.get('code')}|{o.get('trade_date')}")
        if key in buckets:
            buckets[key]["buy"] = o

    out: List[Dict[str, Any]] = []
    for key, b in buckets.items():
        sells = sorted(b["sells"], key=lambda x: str(x.get("order_ts") or ""))
        buy = b["buy"] or {}
        first = sells[0]
        last = sells[-1]
        pnl_sum = sum(_f(s.get("pnl")) for s in sells)
        net_cost = _f(buy.get("gross_amount")) + _f(buy.get("total_fee"))
        net_pnl_pct = (pnl_sum / net_cost * 100.0) if net_cost > 0 else 0.0
        shares_sum = sum(int(_f(s.get("shares"))) for s in sells)
        sell_px = (_f(last.get("exec_price")) if shares_sum <= 0 else
                   sum(_f(s.get("exec_price")) * int(_f(s.get("shares"))) for s in sells) / shares_sum)
        reasons = [str(s.get("exit_reason") or "") for s in sells]
        legs = [str(s.get("exit_leg") or "") for s in sells]
        hit_stop = int(any("STOP" in r.upper() for r in reasons))
        hit_take = int(any("TAKE" in r.upper() or l in ("LEG1", "LEG2", "TRAIL") for r, l in zip(reasons, legs)))
        mfes = [_f(s.get("mfe_pct")) for s in sells if s.get("mfe_pct") is not None]
        maes = [_f(s.get("mae_pct")) for s in sells if s.get("mae_pct") is not None]
        out.append({
            "position_key": key,
            "code": first.get("code") or buy.get("code"),
            "name": first.get("name") or buy.get("name"),
            "signal_date": _norm8(buy.get("trade_date")),
            "buy_date": _norm8(buy.get("trade_date")),
            "sell_date": _norm8(last.get("trade_date")),
            "pool": first.get("pool") or buy.get("pool"),
            "strategy_ids": first.get("strategy_ids") or buy.get("strategy_ids"),
            "strategy_names": first.get("strategy_names") or buy.get("strategy_names"),
            "score": first.get("signal_score") if first.get("signal_score") is not None else buy.get("signal_score"),
            "buy_price_raw": buy.get("buy_price_raw"),
            "buy_price_exec": buy.get("exec_price"),
            "sell_price": round(sell_px, 4) if sell_px else None,
            "shares": shares_sum,
            "holding_days": last.get("holding_days") if last.get("holding_days") is not None else first.get("holding_days"),
            "net_pnl": round(pnl_sum, 2),
            "net_pnl_pct": round(net_pnl_pct, 4),
            "r_multiple": round(sum(_f(s.get("r_multiple")) for s in sells), 4),
            "exit_reason": "|".join(dict.fromkeys(r for r in reasons if r)),
            "exit_leg": "|".join(dict.fromkeys(l for l in legs if l)),
            "hit_stop": hit_stop,
            "hit_take": hit_take,
            "mfe_pct": max(mfes) if mfes else None,
            "mae_pct": min(maes) if maes else None,
            "entry_phase": first.get("entry_phase") or buy.get("entry_phase"),
            "sector": first.get("sector") or buy.get("sector"),
            "regime_primary": first.get("regime_primary") or buy.get("regime_primary"),
            "regime_sentiment": first.get("regime_sentiment") or buy.get("regime_sentiment"),
            "rule_version": first.get("rule_version") or buy.get("rule_version"),
            "exit_mode": first.get("exit_mode") or buy.get("exit_mode"),
        })
    return sorted(out, key=lambda r: (str(r.get("sell_date") or ""), str(r.get("code") or "")))


def _forward_returns(con: Any, codes: List[str], signal_dates: List[str]) -> Dict[str, Dict[str, Any]]:
    """被拦票的事后收益：仅用于闸有效性评估，不参与任何交易决策。"""
    out: Dict[str, Dict[str, Any]] = {}
    if not codes or not signal_dates or "close" not in _available_cols(con, "daily_data", ["close"]):
        return out
    try:
        dates = [str(r[0]) for r in con.execute(
            "SELECT DISTINCT REPLACE(CAST(trade_date AS VARCHAR),'-','') FROM daily_data "
            "ORDER BY 1"
        ).fetchall() if r[0]]
        if not dates:
            return out
        pos = {d: i for i, d in enumerate(dates)}
        want = {_code6(c) for c in codes}
        rows = con.execute(
            "SELECT regexp_replace(CAST(ts_code AS VARCHAR),'\\.?[A-Z]+$',''), "
            "REPLACE(CAST(trade_date AS VARCHAR),'-',''), close FROM daily_data "
            "WHERE close > 0"
        ).fetchall()
        close_map: Dict[str, Dict[str, float]] = {}
        for c, d, px in rows:
            c6 = _code6(c)
            if c6 in want:
                close_map.setdefault(c6, {})[str(d)] = _f(px)
        for sd in {_shadow_date_key(s) for s in signal_dates}:
            if not sd:
                continue
            i = pos.get(sd)
            if i is None:
                continue
            d1 = dates[i + 1] if i + 1 < len(dates) else None
            d3 = dates[i + 3] if i + 3 < len(dates) else None
            for c6, m in close_map.items():
                base = m.get(sd)
                if not base:
                    continue
                out[f"{sd}|{c6}"] = {
                    "limit_up_pct": 20.0 if c6.startswith(("300", "301", "688", "689")) else 10.0,
                    "limit_down_pct": -20.0 if c6.startswith(("300", "301", "688", "689")) else -10.0,
                    "t1_ret_pct": round((m[d1] / base - 1.0) * 100.0, 4) if d1 and m.get(d1) else None,
                    "t3_ret_pct": round((m[d3] / base - 1.0) * 100.0, 4) if d3 and m.get(d3) else None,
                }
    except Exception:
        pass
    return out


def _code6(v: Any) -> str:
    return str(v or "").strip().split(".")[0][:6]


def _shadow_date_key(v: Any) -> str:
    s = str(v or "").strip()
    if not s:
        return ""
    if " " in s:
        s = s.split(" ")[0]
    s = s.replace("-", "")[:8]
    return s if len(s) == 8 and s.isdigit() else ""


def _shadow_fwd_key(date_v: Any, code_v: Any) -> str:
    return f"{_shadow_date_key(date_v)}|{_code6(code_v)}"


def _build_entry_gate_shadow(con: Any, pending: List[Dict[str, Any]], runtime_dir: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    runtime_records: List[tuple] = []
    for rel in (
        "observability/risk_gate_shadow.jsonl",
        "observability/day_line_shadow.jsonl",
        "observability/entry_intent_gate_shadow.jsonl",
        "observability/vwap_anomaly.jsonl",
        "observability/regime_brake_shadow.jsonl",
        "observability/signal_filter_decisions.jsonl",
    ):
        for rec in _runtime_jsonl(os.path.join(runtime_dir, *rel.split("/"))):
            date_v = rec.get("trade_date") or rec.get("date") or rec.get("ts")
            runtime_records.append((rel, rec, date_v))

    codes = [str(r.get("code") or "") for r in pending]
    dates = [str(r.get("signal_date") or "") for r in pending]
    for _rel, rec, date_v in runtime_records:
        codes.append(str(rec.get("code") or ""))
        dates.append(str(date_v or ""))
    fwd = _forward_returns(con, codes, dates)

    for r in pending:
        dr = str(r.get("drop_reason") or "")
        if not dr.startswith("ENTRY_"):
            continue
        f = fwd.get(_shadow_fwd_key(r.get("signal_date"), r.get("code")), {})
        out.append({
            "trade_date": r.get("signal_date"),
            "code": r.get("code"),
            "pool": r.get("pool"),
            "gate": "entry_price_gate",
            "status": "DROPPED",
            "drop_reason": dr,
            "limit_up_pct": f.get("limit_up_pct"),
            "limit_down_pct": f.get("limit_down_pct"),
            "t1_ret_pct": f.get("t1_ret_pct"),
            "t3_ret_pct": f.get("t3_ret_pct"),
            "source": "paper_pending_signal",
        })
    for rel, rec, date_v in runtime_records:
        f = fwd.get(_shadow_fwd_key(date_v, rec.get("code")), {})
        t1 = rec.get("t1_ret_pct") if rec.get("t1_ret_pct") is not None else f.get("t1_ret_pct")
        t3 = rec.get("t3_ret_pct") if rec.get("t3_ret_pct") is not None else f.get("t3_ret_pct")
        out.append({
            "trade_date": rec.get("trade_date") or rec.get("date") or _shadow_date_key(date_v),
            "code": rec.get("code"),
            "pool": rec.get("pool"),
            "gate": rec.get("gate") or rec.get("line"),
            "status": rec.get("mode") or "shadow",
            "drop_reason": rec.get("reason"),
            "limit_up_pct": rec.get("limit_up_pct") if rec.get("limit_up_pct") is not None else f.get("limit_up_pct"),
            "limit_down_pct": rec.get("limit_down_pct") if rec.get("limit_down_pct") is not None else f.get("limit_down_pct"),
            "t1_ret_pct": t1,
            "t3_ret_pct": t3,
            "source": str(rel).split("/")[-1],
        })
    return out


def _build_ab_gate_summary(
    runtime_dir: str,
    orders: List[Dict[str, Any]],
    trades: List[Dict[str, Any]],
    pending: List[Dict[str, Any]],
    equity: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """7 项优化 + q6a 判卷指标 + q4a 期望收益底座的只读汇总。"""
    out: List[Dict[str, Any]] = []

    def add(report: str, group: str, arr: List[Dict[str, Any]], note: str = "",
            key_pct: str = "net_pnl_pct", key_pnl: str = "net_pnl") -> None:
        rets = [float(x[key_pct]) for x in arr if x.get(key_pct) not in (None, "")]
        wins = sum(1 for r in rets if r > 0)
        pnls = [float(x[key_pnl]) for x in arr if x.get(key_pnl) not in (None, "")]
        out.append({
            "report": report, "group": group, "n": len(arr), "outcome_n": len(rets),
            "win_rate": round(wins / len(rets), 4) if rets else None,
            "avg_ret_pct": round(sum(rets) / len(rets), 4) if rets else None,
            "total_pnl": round(sum(pnls), 2) if pnls else None,
            "note": note,
        })

    trade_map: Dict[Any, List[Dict[str, Any]]] = {}
    for t in trades:
        k = (_norm8(t.get("signal_date") or t.get("buy_date")),
             str(t.get("code") or "").split(".")[0][:6])
        trade_map.setdefault(k, []).append(t)
    order_map: Dict[Any, List[Dict[str, Any]]] = {}
    for o in orders:
        k = (_norm8(o.get("trade_date")), str(o.get("code") or "").split(".")[0][:6])
        order_map.setdefault(k, []).append(o)

    sfd = _runtime_jsonl(os.path.join(runtime_dir, "observability", "signal_filter_decisions.jsonl"))
    for passed in (True, False):
        arr = [r for r in sfd if bool(r.get("passed")) is passed]
        outcomes: List[Dict[str, Any]] = []
        for r in arr:
            k = (_norm8(r.get("trade_date")), str(r.get("code") or "").split(".")[0][:6])
            outcomes.extend(trade_map.get(k, []) or order_map.get(k, []))
        add("S5_P2_1_signal_filter", "passed" if passed else "rejected", outcomes,
            f"shadow_decisions={len(arr)}; enforce 前先用 passed/rejected 后续收益差判误杀")

    rb = _runtime_jsonl(os.path.join(runtime_dir, "observability", "regime_brake_shadow.jsonl"))
    for level in ("normal", "half_size", "no_new_buy"):
        arr = [r for r in rb if str(r.get("level") or "") == level]
        outcomes = []
        for r in arr:
            k = (_norm8(r.get("trade_date") or r.get("date")),
                 str(r.get("code") or "").split(".")[0][:6])
            outcomes.extend(trade_map.get(k, []) or order_map.get(k, []))
        add("P2_2_regime_brake", level, outcomes,
            f"shadow_records={len(arr)}; enforce 前比较各收缩档实际成交收益")

    itg = _runtime_jsonl(os.path.join(runtime_dir, "observability", "entry_intent_gate_shadow.jsonl"))
    for relaxed in (True, False):
        for ib in (True, False):
            arr = [r for r in itg if bool(r.get("relaxed")) is relaxed and bool(r.get("intent_blocked")) is ib]
            outcomes = []
            for r in arr:
                k = (_norm8(r.get("ts") or r.get("trade_date")),
                     str(r.get("code") or "").split(".")[0][:6])
                outcomes.extend(trade_map.get(k, []) or order_map.get(k, []))
            add("E3_P1_1_intent_gate", f"relaxed={relaxed}|intent_blocked={ib}", outcomes,
                f"shadow_rows={len(arr)}; 对照逆势豁免策略是否应予 VWAP+0.5% 放宽")

    by_mode: Dict[str, List[Dict[str, Any]]] = {}
    for t in trades:
        by_mode.setdefault(f"{t.get('exit_mode') or 'unknown'}|{t.get('rule_version') or 'unknown'}", []).append(t)
    for grp, arr in sorted(by_mode.items()):
        add("P3_1_atr_ablation", grp, arr,
            "单变量消融：同一 rule_version 下仅切换 exit_mode=atr/legacy 后对照")

    vw = _runtime_jsonl(os.path.join(runtime_dir, "observability", "vwap_anomaly.jsonl"))
    add("D4_vwap_clamp", "dropped_vwap_ref", [],
        f"异常 VWAP 拒绝数={len(vw)}（单位错位/脏快照不入回踩闸）")

    # q6a 判卷口径：组合净收益 + PF + 最大回撤 + 独立信号日 + Wilson 下界（按 rule_version 分桶不混账）
    by_rv: Dict[str, List[Dict[str, Any]]] = {}
    for t in trades:
        by_rv.setdefault(str(t.get("rule_version") or "unknown"), []).append(t)
    eq_by_rv: Dict[str, List[float]] = {}
    for e in (equity or []):
        eq_by_rv.setdefault(str(e.get("rule_version") or "unknown"), []).append(_f(e.get("cum_return")))
    for rv, arr in sorted(by_rv.items()):
        rets = [_f(t.get("net_pnl_pct")) for t in arr if t.get("net_pnl_pct") not in (None, "")]
        wins = sum(1 for r in rets if r > 0)
        losses = sum(-r for r in rets if r <= 0)
        profits = sum(r for r in rets if r > 0)
        curve = eq_by_rv.get(rv) or []
        peak, mdd = 0.0, 0.0
        for x in curve:
            peak = max(peak, x)
            mdd = min(mdd, x - peak)
        indep = len({_norm8(t.get("signal_date") or t.get("buy_date")) for t in arr})
        out.append({
            "report": "Q6A_portfolio_outcome", "group": rv, "n": len(arr),
            "outcome_n": len(rets),
            "win_rate": round(wins / len(rets), 4) if rets else None,
            "avg_ret_pct": round(sum(rets) / len(rets), 4) if rets else None,
            "total_pnl": round(sum(_f(t.get("net_pnl")) for t in arr), 2),
            "note": (f"PF={round(profits / losses, 4) if losses > 0 else None}; "
                     f"max_dd={round(mdd, 4) if curve else None}; "
                     f"independent_days={indep}; wilson_lo95={round(_wilson_lo95(wins, len(rets)), 4) if rets else None}"),
        })

    # q4a 底座：按 strategy_id 聚合 T+N 期望收益 + Wilson 下界，供横截面期望收益影子模型与判卷使用
    by_sid: Dict[str, List[Dict[str, Any]]] = {}
    for t in trades:
        sids = str(t.get("strategy_ids") or "").strip("[]\"' ").replace('"', "")
        ids = [s.strip() for s in sids.split(",") if s.strip()] or ["UNKNOWN"]
        for sid in ids:
            by_sid.setdefault(sid, []).append(t)
    for sid, arr in sorted(by_sid.items()):
        rets = [_f(t.get("net_pnl_pct")) for t in arr if t.get("net_pnl_pct") not in (None, "")]
        wins = sum(1 for r in rets if r > 0)
        losses = sum(-r for r in rets if r <= 0)
        profits = sum(r for r in rets if r > 0)
        indep = len({_norm8(t.get("signal_date") or t.get("buy_date")) for t in arr})
        out.append({
            "report": "Q4A_strategy_expected_return", "group": sid, "n": len(arr),
            "outcome_n": len(rets),
            "win_rate": round(wins / len(rets), 4) if rets else None,
            "avg_ret_pct": round(sum(rets) / len(rets), 4) if rets else None,
            "total_pnl": round(sum(_f(t.get("net_pnl")) for t in arr), 2),
            "note": (f"wilson_lo95={round(_wilson_lo95(wins, len(rets)), 4) if rets else None}; "
                     f"PF={round(profits / losses, 4) if losses > 0 else None}; "
                     f"independent_days={indep}; reliable={'yes' if len(arr) >= 20 else 'no'}"),
        })
    return out


def _build_attribution(trades: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    groups: Dict[Any, List[Dict[str, Any]]] = {}
    for t in trades:
        sids = str(t.get("strategy_ids") or "").split(",")
        if not sids or sids == [""]:
            sids = ["UNKNOWN"]
        for sid in sids:
            sid = sid.strip()
            if not sid:
                continue
            key = (
                str(t.get("rule_version") or ""), str(t.get("pool") or ""), sid,
                str(t.get("entry_phase") or ""), str(t.get("regime_primary") or ""),
                str(t.get("sector") or ""),
            )
            groups.setdefault(key, []).append(t)
    total_pnl = sum(_f(t.get("net_pnl")) for t in trades)
    out: List[Dict[str, Any]] = []
    for key, arr in groups.items():
        wins = [t for t in arr if _f(t.get("net_pnl")) > 0]
        losses = [t for t in arr if _f(t.get("net_pnl")) <= 0]
        avg_win = sum(_f(t.get("net_pnl_pct")) for t in wins) / len(wins) if wins else 0.0
        avg_loss = sum(_f(t.get("net_pnl_pct")) for t in losses) / len(losses) if losses else 0.0
        payoff = abs(avg_win / avg_loss) if avg_loss else None
        pnl = sum(_f(t.get("net_pnl")) for t in arr)
        out.append({
            "rule_version": key[0], "pool": key[1], "strategy_id": key[2],
            "entry_phase": key[3], "regime_primary": key[4], "sector": key[5],
            "n_trades": len(arr),
            "independent_days": len({str(t.get("buy_date") or "") for t in arr}),
            "wins": len(wins),
            "win_rate": round(len(wins) / len(arr) * 100.0, 4),
            "wilson_lo95": round(_wilson_lo95(len(wins), len(arr)) * 100.0, 4),
            "payoff": round(payoff, 4) if payoff is not None else None,
            "expectancy_pct": round(sum(_f(t.get("net_pnl_pct")) for t in arr) / len(arr), 4),
            "avg_mdd_pct": round(sum(abs(_f(t.get("mae_pct"))) for t in arr if t.get("mae_pct") is not None) /
                                 max(1, len([t for t in arr if t.get("mae_pct") is not None])), 4),
            "avg_excess_blend_pct": None,
            "pnl_share": round(pnl / total_pnl * 100.0, 4) if total_pnl else 0.0,
            "total_pnl": round(pnl, 2),
        })
    return sorted(out, key=lambda r: (-r["n_trades"], str(r["strategy_id"])))


def _write_table(out_dir: str, name: str, rows: List[Dict[str, Any]], want_json: bool) -> Dict[str, Any]:
    cols = COLS[name]
    csv_path = os.path.join(out_dir, f"{name}.csv")
    with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)
    rec: Dict[str, Any] = {"rows": len(rows), "csv_sha256": _sha256(csv_path)}
    if want_json:
        json_path = os.path.join(out_dir, f"{name}.json")
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(rows, f, ensure_ascii=False, indent=1, default=str)
        rec["json_sha256"] = _sha256(json_path)
    return rec


def main() -> int:
    ap = argparse.ArgumentParser(description="全模拟验证数据包导出（只读）")
    ap.add_argument("--out", default="", help="输出目录，默认 data/exports/YYYYMMDD")
    ap.add_argument("--db", default=DEFAULT_DB, help="DuckDB 路径")
    ap.add_argument("--runtime", default=DEFAULT_RUNTIME, help="data/runtime 路径")
    ap.add_argument("--start", default="", help="起始交易日 YYYYMMDD（可选）")
    ap.add_argument("--include-legacy", action="store_true", help="保留退役池(P2/P6/P6L)历史行，默认过滤以免污染判卷")
    ap.add_argument("--no-json", action="store_true", help="只导出 CSV")
    a = ap.parse_args()

    out_dir = a.out or os.path.join(ROOT, "data", "exports", datetime.now().strftime("%Y%m%d"))
    os.makedirs(out_dir, exist_ok=True)
    want_json = not a.no_json
    runtime_snap = _load_runtime_snapshot(a.runtime)
    manifest: Dict[str, Any] = {
        "generated_at": _now_str(),
        "db": a.db,
        "out_dir": out_dir,
        "start": a.start,
        "db_locked": False,
        "db_error": "",
        "tables": {},
    }

    data: Dict[str, List[Dict[str, Any]]] = {name: [] for name in TABLES}
    con = None
    try:
        import duckdb
        con = duckdb.connect(a.db, read_only=True)
        con.execute("SELECT 1").fetchone()
    except Exception as e:
        manifest["db_locked"] = True
        manifest["db_error"] = str(e)[:400]
        print("[WARN] 主库不可读（daemon 可能持有独占写锁），降级为运行时快照导出：", manifest["db_error"])
        print("[HINT] 需要完整 9 张宽表时，请在停机窗口重跑本脚本。")

    if con is not None:
        try:
            data["overview_daily"] = _safe_rows(con, "paper_equity_daily", COLS["overview_daily"], a.start)
            data["signals_all"] = _safe_rows(con, "signal_log", COLS["signals_all"], a.start)
            orders = _safe_rows(con, "paper_order", COLS["orders_all"], a.start)
            data["orders_all"] = orders
            data["trades_closed"] = _build_trades_closed(orders)
            pending = _safe_rows(con, "paper_pending_signal", COLS["pending_queue"], a.start)
            for r in pending:
                r["signal_date"] = _norm8(r.get("signal_date"))
                r["executed_trade_date"] = _norm8(r.get("executed_trade_date"))
            data["pending_queue"] = pending
            data["entry_gate_shadow"] = _build_entry_gate_shadow(con, pending, a.runtime)

            try:
                from core.paper_trading import reconcile as _rec
                dates = _rec.recent_signal_dates(con, n=10)
                if a.start:
                    dates = [d for d in dates if d >= a.start]
                data["push_vs_fill"] = _rec.detail_rows(con, dates)
            except Exception as e:
                manifest["reconcile_error"] = str(e)[:200]

            data["attribution_by_strategy"] = _build_attribution(data["trades_closed"])
        finally:
            try:
                con.close()
            except Exception:
                pass

    if not a.include_legacy:
        excluded: Dict[str, int] = {}
        for name in ("signals_all", "orders_all", "trades_closed", "pending_queue",
                     "entry_gate_shadow", "push_vs_fill", "attribution_by_strategy"):
            before = len(data[name])
            data[name] = [r for r in data[name] if str(r.get("pool") or "") not in RETIRED_POOLS]
            excluded[name] = before - len(data[name])
        manifest["legacy_rows_excluded"] = excluded
        print(f"[INFO] 已过滤退役池历史行（--include-legacy 可保留）：{excluded}")

    data["ab_gate_summary"] = _build_ab_gate_summary(
        a.runtime, data["orders_all"], data["trades_closed"], data["pending_queue"],
        data["overview_daily"]
    )
    for name in TABLES:
        manifest["tables"][name] = _write_table(out_dir, name, data[name], want_json)
    with open(os.path.join(out_dir, "runtime_snapshot.json"), "w", encoding="utf-8") as f:
        json.dump(runtime_snap, f, ensure_ascii=False, indent=1, default=str)
    manifest["runtime_snapshot_keys"] = sorted(runtime_snap.keys())
    with open(os.path.join(out_dir, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1, default=str)

    print(f"[OK] 导出完成：{out_dir}")
    for name in TABLES:
        print(f"     {name:28s} {manifest['tables'][name]['rows']:6d} 行")
    print(f"     db_locked={manifest['db_locked']}  runtime_snapshot_keys={len(runtime_snap)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
