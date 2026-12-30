# -*- coding: utf-8 -*-
"""P1/P3/P4/P5 只读影子优化实验室（不改 config、不读/写生产库、不下单）。

输入是 tools/export_validation_pack.py 导出的只读 CSV 包。输出落在
data/runtime/observability/shadow_lab/<export_dir>/，包含：
  - preregistration.json          预注册判据（2–3 个月模拟期冻结）
  - evidence_summary.json         证据缺口与口径冲突
  - strategy_expectancy.csv/json  战法级净期望 / PF / Wilson / 独立日
  - gate_ab.csv/json              拦截原因与放行/拦截事后收益对照
  - p34_funnel.csv/json           P3/P4/P5 转化漏斗
  - p1_score_monotonicity.*       P1 分数代理单调性（明确标注非真 P1 分）
  - mfe_mae_capture.json          MFE/MAE/STOP/GAP 捕获归因
  - shortlist.json                仅在存在可靠正期望时输出候选股
  - recommendations.json          按证据排序的影子优化动作

用法：
    python tools/shadow_optimization_lab.py
    python tools/shadow_optimization_lab.py --export-dir data/exports/20261229
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import statistics
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_EXPORT_ROOT = ROOT / "data" / "exports"
DEFAULT_OUT_ROOT = ROOT / "data" / "runtime" / "observability" / "shadow_lab"

COST_PCT = 0.15
GAP_RESERVE_PCT = 0.49
FWD_DEDUCT_PCT = COST_PCT + GAP_RESERVE_PCT

MIN_RELIABLE_N = 60
MIN_RELIABLE_DAYS = 20
MIN_WATCH_N = 20
MIN_WATCH_DAYS = 10
KEEP_EXPECT_PCT = 0.15
KEEP_PF = 1.2
RED_EXPECT_PCT = -1.0
WILSON_Z = 1.96
CI_Z = 1.645

REQUIRED_FILES = ("trades_closed", "signals_all", "orders_all", "pending_queue", "entry_gate_shadow", "push_vs_fill")


def fnum(v: Any, default: Optional[float] = None) -> Optional[float]:
    try:
        x = float(v)
        return x if math.isfinite(x) else default
    except (TypeError, ValueError):
        return default


def norm8(v: Any) -> str:
    s = str(v or "").strip()
    if " " in s:
        s = s.split(" ")[0]
    s = s.replace("-", "")[:8]
    return s if len(s) == 8 and s.isdigit() else ""


def c6(v: Any) -> str:
    return str(v or "").strip().split(".")[0][:6]


def sids(v: Any) -> List[str]:
    s = str(v or "").strip("[]\"' ")
    return [x.strip() for x in s.replace('"', "").split(",") if x.strip()]


def read_csv(path: Path) -> List[Dict[str, Any]]:
    if not path.is_file():
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def write_csv(path: Path, rows: List[Dict[str, Any]], fields: Optional[List[str]] = None) -> None:
    if not rows:
        path.write_text("", encoding="utf-8")
        return
    cols = fields or list(rows[0].keys())
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)


def write_json(path: Path, obj: Any) -> None:
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


def pick_latest_export(root: Path) -> Path:
    dirs = [p for p in root.iterdir() if p.is_dir() and p.name.isdigit() and (p / "trades_closed.csv").is_file()]
    if not dirs:
        raise FileNotFoundError(f"no numeric export dir with trades_closed.csv under {root}")
    return max(dirs, key=lambda p: p.name)


def wilson_lo95(wins: int, n: int, z: float = WILSON_Z) -> float:
    if n <= 0:
        return 0.0
    p = wins / n
    denom = 1.0 + z * z / n
    center = p + z * z / (2.0 * n)
    margin = z * math.sqrt((p * (1.0 - p) + z * z / (4.0 * n)) / n)
    return max(0.0, (center - margin) / denom)


def mean_ci_lo95(vals: List[float], z: float = CI_Z) -> Optional[float]:
    if len(vals) < 2:
        return None
    mean = statistics.mean(vals)
    sd = statistics.stdev(vals)
    return mean - z * sd / math.sqrt(len(vals))


def summarize_returns(vals: List[float], dates: Optional[List[str]] = None) -> Dict[str, Any]:
    clean = [round(v, 6) for v in vals if v is not None and math.isfinite(v)]
    n = len(clean)
    wins = sum(1 for v in clean if v > 0)
    losses = sum(1 for v in clean if v <= 0)
    gp = sum(v for v in clean if v > 0)
    gl = abs(sum(v for v in clean if v <= 0))
    avg_win = gp / wins if wins else 0.0
    avg_loss = gl / losses if losses else 0.0
    exp = statistics.mean(clean) if n else 0.0
    ci = mean_ci_lo95(clean)
    ind_days = len({d for d in (dates or []) if d})
    wilson = wilson_lo95(wins, n)
    return {
        "n": n,
        "independent_days": ind_days,
        "wins": wins,
        "win_rate": round(wins / n, 4) if n else None,
        "wilson_lo95_winrate": round(wilson, 4) if n else None,
        "avg_ret_pct": round(exp, 4) if n else None,
        "expectancy_pct": round(exp, 4) if n else None,
        "expectancy_ci_lo95": round(ci, 4) if ci is not None else None,
        "avg_win_pct": round(avg_win, 4) if wins else None,
        "avg_loss_pct": round(avg_loss, 4) if losses else None,
        "payoff": round(avg_win / avg_loss, 4) if avg_loss > 0 else None,
        "pf": round(gp / gl, 4) if gl > 0 else None,
        "total_pct": round(sum(clean), 4),
    }


def classify_strategy(s: Dict[str, Any]) -> str:
    n = int(s.get("n") or 0)
    ind = int(s.get("independent_days") or 0)
    exp = s.get("expectancy_pct")
    pf = s.get("pf")
    ci = s.get("expectancy_ci_lo95")
    if n < MIN_WATCH_N or ind < MIN_WATCH_DAYS:
        return "INSUFFICIENT"
    if exp is None or pf is None:
        return "INSUFFICIENT"
    if n >= MIN_RELIABLE_N and ind >= MIN_RELIABLE_DAYS:
        if exp >= KEEP_EXPECT_PCT and pf >= KEEP_PF and (ci is not None and ci > 0):
            return "RELIABLE_POSITIVE"
        if exp <= RED_EXPECT_PCT and pf < 1.0:
            return "RELIABLE_NEGATIVE"
    if exp > 0 and pf >= 1.0:
        return "WATCH_POSITIVE"
    if exp < 0 or pf < 1.0:
        return "WATCH_NEGATIVE"
    return "WATCH"


def bucket_reason(reason: Any, gate: Any = "") -> str:
    r = str(reason or "").upper()
    g = str(gate or "").upper()
    if "PASSPORT_DATE_MISMATCH" in r or g == "DATA_PASSPORT":
        return "PASSPORT_DATE_MISMATCH"
    if "DATA_INSUFFICIENT" in r or "MISSING_DATA" in r:
        return "DATA_INSUFFICIENT"
    if "NOT_OFFICIAL" in r:
        return "NOT_OFFICIAL"
    if "OUT_OF_DOMAIN" in r:
        return "OUT_OF_DOMAIN"
    if "H1_ALL_BLOCK" in r or "H1_P5_BLOCK" in r:
        return "H1_SENTIMENT_BLOCK"
    if "REGIME_BLOCK" in r:
        return "REGIME_BLOCK"
    if "SECTOR_CAP" in r:
        return "SECTOR_CAP"
    if "MIN_SCORE" in r or "H1_ALL_BLOCK:SCORE" in r or "H1_P5_BLOCK:SCORE" in r:
        return "MIN_SCORE"
    if "ENTRY_" in r or g == "ENTRY_PRICE_GATE":
        return "ENTRY_PRICE_GATE"
    if "DAY_DROP" in r or g == "DAY_DROP":
        return "DAY_DROP"
    if "DAY_RISE" in r or g == "DAY_RISE":
        return "DAY_RISE"
    if "ENTRY_CHASE" in r:
        return "ENTRY_CHASE"
    if "REBUY_COOLDOWN" in r:
        return "REBUY_COOLDOWN"
    if "ALREADY_HELD" in r:
        return "ALREADY_HELD"
    if "PUSHED_NOT_ENQUEUED" in r:
        return "PUSHED_NOT_ENQUEUED"
    return (r or g or "UNKNOWN").split("(")[0].split(":")[0][:32]


def build_sid_map(pack: Dict[str, List[Dict[str, Any]]]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for row in pack.get("signals_all", []):
        key = f"{norm8(row.get('trade_date'))}|{c6(row.get('ts_code'))}"
        if key.strip("|"):
            out[key] = {
                "strategy_ids": sids(row.get("strategy_ids") or row.get("strategies")),
                "pool": str(row.get("pool") or ""),
                "score": fnum(row.get("score")),
                "regime": str(row.get("regime") or ""),
            }
    for row in pack.get("pending_queue", []):
        key = f"{norm8(row.get('signal_date'))}|{c6(row.get('code'))}"
        if key.strip("|"):
            out.setdefault(key, {})
            out[key].setdefault("strategy_ids", sids(row.get("strategy_ids") or row.get("strategies")))
            out[key].setdefault("pool", str(row.get("pool") or ""))
            out[key].setdefault("score", fnum(row.get("score")))
    for row in pack.get("push_vs_fill", []):
        key = f"{norm8(row.get('signal_date'))}|{c6(row.get('code'))}"
        if key.strip("|") and key not in out:
            out[key] = {
                "strategy_ids": sids(row.get("strategies")),
                "pool": str(row.get("pool") or ""),
                "score": fnum(row.get("score")),
                "regime": "",
            }
    return out


def collect_strategy_records(pack: Dict[str, List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """合并已平仓净收益与影子前向收益；按 (date, code, sid) 去重，closed 优先。"""
    sid_map = build_sid_map(pack)
    records: List[Dict[str, Any]] = []
    for r in pack.get("trades_closed", []):
        ret = fnum(r.get("net_pnl_pct"))
        if ret is None:
            continue
        for sid in sids(r.get("strategy_ids")) or ["UNKNOWN"]:
            records.append({
                "date": norm8(r.get("signal_date") or r.get("buy_date")),
                "code": c6(r.get("code")),
                "sid": sid,
                "pool": str(r.get("pool") or ""),
                "ret": ret,
                "gross_ret": ret,
                "source": "closed",
                "priority": 0,
                "regime": str(r.get("regime_primary") or ""),
                "sentiment": str(r.get("regime_sentiment") or ""),
                "sector": str(r.get("sector") or ""),
                "score": fnum(r.get("score")),
                "rule_version": str(r.get("rule_version") or ""),
                "gate": "EXECUTED",
                "reason": "",
                "status": "EXECUTED",
            })
    for r in pack.get("entry_gate_shadow", []):
        raw_t3 = fnum(r.get("t3_ret_pct"))
        raw_t1 = fnum(r.get("t1_ret_pct"))
        raw = raw_t3 if raw_t3 is not None else raw_t1
        if raw is None:
            continue
        date = norm8(r.get("trade_date"))
        code = c6(r.get("code"))
        key = f"{date}|{code}"
        meta = sid_map.get(key, {})
        ids = meta.get("strategy_ids") or []
        if not ids:
            continue
        gate = bucket_reason(r.get("drop_reason"), r.get("gate"))
        source = str(r.get("source") or "shadow")
        priority = 1 if gate == "ENTRY_PRICE_GATE" else 2
        status = str(r.get("status") or "shadow")
        for sid in ids:
            records.append({
                "date": date,
                "code": code,
                "sid": sid,
                "pool": str(r.get("pool") or meta.get("pool") or ""),
                "ret": raw - FWD_DEDUCT_PCT,
                "gross_ret": raw,
                "source": source,
                "priority": priority,
                "regime": str(meta.get("regime") or ""),
                "sentiment": "",
                "sector": "",
                "score": meta.get("score"),
                "rule_version": "",
                "gate": gate,
                "reason": str(r.get("drop_reason") or ""),
                "status": status,
            })
    by_key: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    for rec in records:
        k = (rec["date"], rec["code"], rec["sid"])
        cur = by_key.get(k)
        if cur is None or rec["priority"] < cur["priority"]:
            by_key[k] = rec
    return list(by_key.values())


def strategy_expectancy(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    buckets: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for r in records:
        if r["sid"]:
            buckets[r["sid"]].append(r)
    out: List[Dict[str, Any]] = []
    for sid, arr in sorted(buckets.items()):
        st = summarize_returns([x["ret"] for x in arr], [x["date"] for x in arr])
        st["strategy_id"] = sid
        st["pool"] = ",".join(sorted({x["pool"] for x in arr if x["pool"]}))
        st["sources"] = ",".join(sorted({x["source"] for x in arr if x["source"]}))
        st["n_closed"] = sum(1 for x in arr if x["source"] == "closed")
        st["n_forward"] = sum(1 for x in arr if x["source"] != "closed")
        st["status"] = classify_strategy(st)
        out.append(st)
    return out


def gate_ab(pack: Dict[str, List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    seen = set()
    for r in pack.get("entry_gate_shadow", []):
        date = norm8(r.get("trade_date"))
        code = c6(r.get("code"))
        gate = bucket_reason(r.get("drop_reason"), r.get("gate"))
        status = str(r.get("status") or "shadow")
        source = str(r.get("source") or "shadow")
        dedup_key = (date, code, gate, status, source, str(r.get("drop_reason") or ""))
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        raw_t3 = fnum(r.get("t3_ret_pct"))
        raw_t1 = fnum(r.get("t1_ret_pct"))
        raw = raw_t3 if raw_t3 is not None else raw_t1
        out.append({
            "gate": gate,
            "status": status,
            "source": source,
            "date": date,
            "code": code,
            "pool": str(r.get("pool") or ""),
            "raw_t1": raw_t1,
            "raw_t3": raw_t3,
            "raw": raw,
            "net_pessimistic": (raw - FWD_DEDUCT_PCT) if raw is not None else None,
            "horizon": "t3" if raw_t3 is not None else ("t1" if raw_t1 is not None else ""),
            "drop_reason": str(r.get("drop_reason") or ""),
        })
    groups: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)
    for r in out:
        groups[(r["gate"], r["status"])].append(r)
    rows: List[Dict[str, Any]] = []
    for (gate, status), arr in sorted(groups.items()):
        rets = [x["net_pessimistic"] for x in arr if x["net_pessimistic"] is not None]
        raws = [x["raw"] for x in arr if x["raw"] is not None]
        st = summarize_returns(rets, [x["date"] for x in arr if x["net_pessimistic"] is not None])
        st.update({
            "gate": gate,
            "status": status,
            "outcome_n": len(rets),
            "raw_avg_pct": round(statistics.mean(raws), 4) if raws else None,
            "horizons": ",".join(sorted({x["horizon"] for x in arr if x["horizon"]})),
            "interpretation": ("NO_FORWARD_LABELS" if not rets else
                               ("BLOCKED_COHORT_NEGATIVE" if (st["expectancy_pct"] or 0) < 0 else
                                "BLOCKED_COHORT_NONNEGATIVE")),
        })
        rows.append(st)
    return rows


def funnel(pack: Dict[str, List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    pools = ("p3", "p4", "p5")
    out: List[Dict[str, Any]] = []
    for pool in pools:
        sig = [r for r in pack.get("signals_all", []) if r.get("pool") == pool]
        pv = [r for r in pack.get("push_vs_fill", []) if r.get("pool") == pool]
        orders = [r for r in pack.get("orders_all", []) if r.get("pool") == pool]
        pend = [r for r in pack.get("pending_queue", []) if r.get("pool") == pool]
        closed = [r for r in pack.get("trades_closed", []) if r.get("pool") == pool]
        skip = defaultdict(int)
        for r in orders:
            if str(r.get("side") or "").upper() == "SKIP":
                skip[bucket_reason(r.get("skip_reason"))] += 1
        pend_drop = defaultdict(int)
        for r in pend:
            if str(r.get("status") or "").upper() == "DROPPED":
                pend_drop[bucket_reason(r.get("drop_reason"))] += 1
        pv_drop = defaultdict(int)
        for r in pv:
            if r.get("drop_reason"):
                pv_drop[bucket_reason(r.get("drop_reason"))] += 1
        buys = sum(1 for r in orders if str(r.get("side") or "").upper() == "BUY")
        out.append({
            "pool": pool,
            "signals": len(sig),
            "pushed": sum(1 for r in pv if str(r.get("pushed") or "") == "1"),
            "enqueued": sum(1 for r in pv if str(r.get("enqueued") or "") == "1"),
            "bought": sum(1 for r in pv if str(r.get("bought") or "") == "1"),
            "orders_total": len(orders),
            "orders_buy": buys,
            "orders_sell": sum(1 for r in orders if str(r.get("side") or "").upper() == "SELL"),
            "orders_skip": sum(1 for r in orders if str(r.get("side") or "").upper() == "SKIP"),
            "pending_executed": sum(1 for r in pend if str(r.get("status") or "").upper() == "EXECUTED"),
            "pending_dropped": sum(1 for r in pend if str(r.get("status") or "").upper() == "DROPPED"),
            "pending_expired": sum(1 for r in pend if str(r.get("status") or "").upper() == "EXPIRED"),
            "closed_trades": len(closed),
            "buy_per_signal_pct": round(buys / len(sig) * 100.0, 2) if sig else None,
            "order_skip_reasons": dict(sorted(skip.items(), key=lambda kv: -kv[1])[:6]),
            "pending_drop_reasons": dict(sorted(pend_drop.items(), key=lambda kv: -kv[1])[:6]),
            "push_drop_reasons": dict(sorted(pv_drop.items(), key=lambda kv: -kv[1])[:6]),
        })
    return out


def score_band(score: Optional[float]) -> str:
    if score is None:
        return "UNKNOWN"
    if score < 40:
        return "<40"
    if score < 50:
        return "40-49"
    if score < 60:
        return "50-59"
    if score < 70:
        return "60-69"
    if score < 80:
        return "70-79"
    return ">=80"


def p1_score_monotonicity(records: List[Dict[str, Any]]) -> Dict[str, Any]:
    """用 signals_all.score 作为代理做单调性检查；导出包不含真 p1_score，故不冒充 P1 分。"""
    by_band: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for r in records:
        if r["score"] is None:
            continue
        by_band[score_band(r["score"])].append(r)
    order = ["<40", "40-49", "50-59", "60-69", "70-79", ">=80"]
    rows = []
    for band in order:
        arr = by_band.get(band, [])
        st = summarize_returns([x["ret"] for x in arr], [x["date"] for x in arr])
        st["score_band"] = band
        rows.append(st)
    usable = [r for r in rows if (r["n"] or 0) >= 3 and r["expectancy_pct"] is not None]
    direction = "INSUFFICIENT"
    if len(usable) >= 3:
        xs = [{"<40": 35, "40-49": 45, "50-59": 55, "60-69": 65, "70-79": 75, ">=80": 90}[r["score_band"]] for r in usable]
        ys = [float(r["expectancy_pct"]) for r in usable]
        mx, my = statistics.mean(xs), statistics.mean(ys)
        cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
        vx = sum((x - mx) ** 2 for x in xs)
        vy = sum((y - my) ** 2 for y in ys)
        corr = cov / math.sqrt(vx * vy) if vx > 0 and vy > 0 else 0.0
        direction = "POSITIVE" if corr > 0.2 else ("NEGATIVE" if corr < -0.2 else "FLAT")
    return {
        "score_field": "signals_all.score_proxy",
        "p1_score_present_in_export": False,
        "direction": direction,
        "caveat": "导出包无 p1_cache.p1_score；本表仅用信号综合分代理，不代表真实 P1 分数单调性",
        "bands": rows,
    }


def mfe_mae_capture(trades: List[Dict[str, Any]]) -> Dict[str, Any]:
    mfes = [fnum(r.get("mfe_pct")) for r in trades]
    maes = [fnum(r.get("mae_pct")) for r in trades]
    nets = [fnum(r.get("net_pnl_pct")) for r in trades]
    mfes = [x for x in mfes if x is not None]
    maes = [x for x in maes if x is not None]
    nets = [x for x in nets if x is not None]
    avg_mfe = statistics.mean(mfes) if mfes else 0.0
    avg_mae = statistics.mean(maes) if maes else 0.0
    avg_net = statistics.mean(nets) if nets else 0.0
    stop_rows = [r for r in trades if "STOP_LOSS" in str(r.get("exit_reason") or "")]
    gap_rows = [r for r in stop_rows
                if (fnum(r.get("net_pnl_pct")) is not None and fnum(r.get("mae_pct")) is not None
                    and abs(float(r["net_pnl_pct"])) > abs(float(r["mae_pct"])) + 0.05)]
    gap_excess = [abs(float(r["net_pnl_pct"])) - abs(float(r["mae_pct"])) for r in gap_rows]
    wasted = [r for r in trades if (fnum(r.get("mfe_pct")) or 0) > 1.0 and (fnum(r.get("net_pnl_pct")) or 0) < 0]
    return {
        "n": len(trades),
        "avg_mfe_pct": round(avg_mfe, 4),
        "avg_mae_pct": round(avg_mae, 4),
        "avg_net_pct": round(avg_net, 4),
        "capture_ratio": round((avg_net + COST_PCT) / avg_mfe, 4) if avg_mfe > 0 else None,
        "stop_share": round(len(stop_rows) / len(trades), 4) if trades else None,
        "take_any_share": round(sum(1 for r in trades if "TAKE_PROFIT" in str(r.get("exit_reason") or "")) / len(trades), 4) if trades else None,
        "mfe_gt1_but_net_neg_share": round(len(wasted) / len(trades), 4) if trades else None,
        "gap_proxy_share_of_stops": round(len(gap_rows) / len(stop_rows), 4) if stop_rows else None,
        "avg_gap_proxy_excess_pct": round(statistics.mean(gap_excess), 4) if gap_excess else None,
        "caveat": "gap_proxy 用 |net_pnl| 超过 |MAE| 近似，不等于逐笔开盘跳空；出场参数未改",
    }


def evidence_summary(pack: Dict[str, List[Dict[str, Any]]], exp_rows: List[Dict[str, Any]],
                     gate_rows: List[Dict[str, Any]], fn_rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    gate = pack.get("entry_gate_shadow", [])
    labeled = sum(1 for r in gate if fnum(r.get("t1_ret_pct")) is not None or fnum(r.get("t3_ret_pct")) is not None)
    orders = pack.get("orders_all", [])
    all_reasons = " | ".join(str(r.get("drop_reason") or r.get("skip_reason") or "") for r in gate + orders)
    runtime = json.loads((pack["_export_dir"] / "runtime_snapshot.json").read_text(encoding="utf-8")) if (pack["_export_dir"] / "runtime_snapshot.json").is_file() else {}
    live = runtime.get("state_go_live_gate.json", {}) if isinstance(runtime, dict) else {}
    live_m = live.get("metrics", {}) if isinstance(live, dict) else {}
    closed = pack.get("trades_closed", [])
    closed_rets = [fnum(r.get("net_pnl_pct")) or 0.0 for r in closed]
    closed_st = summarize_returns(closed_rets, [norm8(r.get("signal_date")) for r in closed])
    by_pool = {r["pool"]: r for r in fn_rows}
    return {
        "export_dir": str(pack["_export_dir"]),
        "rule_version": str(live.get("rule_version") or (closed[0].get("rule_version") if closed else "")),
        "go_live_gate_checked_at": live.get("checked_at"),
        "go_live_gate_allowed": live.get("allowed"),
        "go_live_gate_metrics": live_m,
        "trades_closed_summary": closed_st,
        "source_of_truth_conflict": {
            "go_live_gate_n": live_m.get("n_trades"),
            "trades_closed_n": closed_st["n"],
            "go_live_gate_avg_pct": live_m.get("avg_pnl_pct"),
            "trades_closed_avg_pct": closed_st["expectancy_pct"],
            "sign_disagree": bool(live_m.get("avg_pnl_pct") is not None and closed_st["expectancy_pct"] is not None
                                  and (float(live_m["avg_pnl_pct"]) > 0) != (float(closed_st["expectancy_pct"]) > 0)),
        },
        "forward_label_coverage": {
            "gate_rows": len(gate),
            "labeled_rows": labeled,
            "coverage_pct": round(labeled / len(gate) * 100.0, 2) if gate else None,
        },
        "expected_return_shadow_jsonl_exists": (ROOT / "data" / "runtime" / "observability" / "expected_return_shadow.jsonl").is_file(),
        "passport_date_mismatch_mentions": all_reasons.count("PASSPORT_DATE_MISMATCH"),
        "passport_coverage_misleading_mentions": all_reasons.count("coverage=1.0000<0.9500"),
        "p4_buy_orders": by_pool.get("p4", {}).get("orders_buy", 0),
        "p5_buy_orders": by_pool.get("p5", {}).get("orders_buy", 0),
        "p3_buy_orders": by_pool.get("p3", {}).get("orders_buy", 0),
        "reliable_positive_strategies": sum(1 for r in exp_rows if r["status"] == "RELIABLE_POSITIVE"),
        "reliable_negative_strategies": sum(1 for r in exp_rows if r["status"] == "RELIABLE_NEGATIVE"),
        "gate_outcome_rows_with_labels": sum(1 for r in gate_rows if r.get("outcome_n")),
    }


def build_shortlist(exp_rows: List[Dict[str, Any]], pack: Dict[str, List[Dict[str, Any]]]) -> Dict[str, Any]:
    positive = {r["strategy_id"] for r in exp_rows if r["status"] == "RELIABLE_POSITIVE"}
    if not positive:
        return {
            "candidates": [],
            "status": "EMPTY_NO_RELIABLE_POSITIVE_EXPECTANCY",
            "reason": f"当前没有同时满足 n>={MIN_RELIABLE_N}、独立日>={MIN_RELIABLE_DAYS}、期望>={KEEP_EXPECT_PCT}%、PF>={KEEP_PF}、95%CI下界>0 的战法；禁止输出无盈利预期的股票清单",
            "thresholds": {"min_n": MIN_RELIABLE_N, "min_independent_days": MIN_RELIABLE_DAYS,
                           "min_expectancy_pct": KEEP_EXPECT_PCT, "min_pf": KEEP_PF, "ci_lo95_gt": 0},
        }
    candidates = []
    seen = set()
    for r in pack.get("signals_all", []):
        ids = sids(r.get("strategy_ids") or r.get("strategies"))
        if not ids or not set(ids).issubset(positive):
            continue
        key = (norm8(r.get("trade_date")), c6(r.get("ts_code")))
        if key in seen:
            continue
        seen.add(key)
        candidates.append({
            "date": key[0], "code": key[1], "pool": r.get("pool"),
            "strategy_ids": ids, "score": fnum(r.get("score")),
            "expectation_basis": "strategy_level_reliable_positive",
            "watchlist_only": True,
        })
    return {"candidates": candidates[:50], "status": "SHADOW_CANDIDATES_READY", "watchlist_only": True}


def recommendations(evidence: Dict[str, Any], fn_rows: List[Dict[str, Any]],
                    mono: Dict[str, Any], mfe: Dict[str, Any], shortlist: Dict[str, Any]) -> List[Dict[str, Any]]:
    actions: List[Dict[str, Any]] = []
    cov = evidence["forward_label_coverage"]["coverage_pct"] or 0.0
    if cov < 50.0:
        actions.append({"priority": "P0", "id": "BACKFILL_FORWARD_LABELS",
                        "evidence": f"entry_gate_shadow 前向收益覆盖 {cov:.2f}%",
                        "action": "修复导出器 runtime JSONL 前向收益回填；daemon 停机窗口重跑 export_validation_pack",
                        "live_change": False})
    if evidence["p4_buy_orders"] == 0:
        actions.append({"priority": "P0", "id": "P4_FUNNEL_REPAIR",
                        "evidence": "P4 0 笔买入订单",
                        "action": "逐层审计 P4 官方行/入队/H1/护照，先修样本转化，不调 P4 条件",
                        "live_change": False})
    if evidence["passport_date_mismatch_mentions"] > 0:
        actions.append({"priority": "P0", "id": "PASSPORT_DATE_CONTRACT",
                        "evidence": f"护照日期不匹配提及 {evidence['passport_date_mismatch_mentions']} 次；错误覆盖文案 {evidence['passport_coverage_misleading_mentions']} 次",
                        "action": "拆分 DATE_MISMATCH 与 DATA_INSUFFICIENT，核对 expected_trade_date 应为信号业务日",
                        "live_change": False})
    if evidence["source_of_truth_conflict"]["sign_disagree"]:
        actions.append({"priority": "P0", "id": "UNIFY_JUDGEMENT_CALIBER",
                        "evidence": "go_live_gate 与 trades_closed 收益符号相反/样本不同",
                        "action": "固定以 paper_order/trades_closed 为主判卷口径，signal_pnl 仅作对照",
                        "live_change": False})
    by_pool = {r["pool"]: r for r in fn_rows}
    if evidence["p5_buy_orders"] <= 1:
        actions.append({"priority": "P1", "id": "P5_H1_SHADOW_AUDIT",
                        "evidence": f"P5 买入订单仅 {evidence['p5_buy_orders']} 笔，H1 拦截显著",
                        "action": "用 T+1/T+3 对照评估 H1 35/45 阈值是否误杀；只影子不改执行",
                        "live_change": False})
    if mono["direction"] in ("NEGATIVE", "FLAT", "INSUFFICIENT"):
        actions.append({"priority": "P1", "id": "P1_SCORE_RECALIBRATION",
                        "evidence": f"分数代理单调性={mono['direction']}；导出包无真 p1_score",
                        "action": "P1 降级为票源底座+软基因，离线重标定并强制单调性检验后再考虑硬闸",
                        "live_change": False})
    if (mfe.get("stop_share") or 0) > 0.6:
        actions.append({"priority": "P1", "id": "ENTRY_CAPTURE_AB",
                        "evidence": f"STOP 占比 {mfe['stop_share']:.1%}，MFE>1% 但净亏占比 {mfe.get('mfe_gt1_but_net_neg_share')}",
                        "action": "P3 VWAP/MA5 回踩确认、不追高与 ALREADY_HELD 去重影子 A/B；出场参数不动",
                        "live_change": False})
    actions.append({"priority": "HOLD", "id": shortlist["status"],
                    "evidence": "短名单判据",
                    "action": shortlist["reason"],
                    "live_change": False})
    return actions


def preregistration() -> Dict[str, Any]:
    return {
        "schema": "shadow_optimization_prereg.v1",
        "rule_version_baseline": "v2026-12-28B",
        "live_change": False,
        "delete_strategies": False,
        "objective": ["positive_expectancy_pct", "profit_factor", "expectancy_ci_lo95", "wilson_lo95_winrate",
                      "independent_days", "push_vs_fill_conversion"],
        "thresholds": {
            "min_watch_n": MIN_WATCH_N, "min_watch_independent_days": MIN_WATCH_DAYS,
            "min_reliable_n": MIN_RELIABLE_N, "min_reliable_independent_days": MIN_RELIABLE_DAYS,
            "keep_expectancy_pct": KEEP_EXPECT_PCT, "keep_pf": KEEP_PF,
            "red_expectancy_pct": RED_EXPECT_PCT, "ci_lo95_gt": 0, "wilson_z": WILSON_Z,
            "cost_pct": COST_PCT, "gap_reserve_pct": GAP_RESERVE_PCT, "forward_deduct_pct": FWD_DEDUCT_PCT,
        },
        "hypotheses": [
            "H1: 补齐影子前向收益后，可量化 P1/护照/H1/入场价闸的真实误杀成本",
            "H2: P1 由硬闸降级为软基因后，P3–P5 样本转化提升且不降低净期望",
            "H3: P3 入场回踩确认与去重降低 STOP 占比、提高 MFE 捕获率",
            "H4: P4 先修官方行/入队漏斗，再评估 20 条 P4 战法",
            "H5: H1 35/45 阈值用被拦样本 T+1/T+3 证据复核，而非主观放松",
            "H6: 出场参数冻结，仅做 MFE/MAE/GAP 归因，不为止损宽度调参",
        ],
    }


def analyze(export_dir: Path, out_dir: Path) -> Dict[str, Any]:
    pack: Dict[str, List[Dict[str, Any]]] = {name: read_csv(export_dir / f"{name}.csv") for name in REQUIRED_FILES}
    pack["_export_dir"] = export_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    records = collect_strategy_records(pack)
    exp_rows = strategy_expectancy(records)
    gate_rows = gate_ab(pack)
    fn_rows = funnel(pack)
    mono = p1_score_monotonicity(records)
    mfe = mfe_mae_capture(pack.get("trades_closed", []))
    evidence = evidence_summary(pack, exp_rows, gate_rows, fn_rows)
    shortlist = build_shortlist(exp_rows, pack)
    recs = recommendations(evidence, fn_rows, mono, mfe, shortlist)
    report = {
        "schema": "shadow_optimization_report.v1",
        "verdict": shortlist["status"],
        "export_dir": str(export_dir),
        "out_dir": str(out_dir),
        "evidence": evidence,
        "shortlist": shortlist,
        "mfe_mae_capture": mfe,
        "p1_score_monotonicity": mono,
        "top_strategies": sorted(exp_rows, key=lambda r: -(r.get("expectancy_pct") or -999))[:10],
        "recommendations": recs,
        "live_changed": False,
    }
    write_json(out_dir / "preregistration.json", preregistration())
    write_json(out_dir / "evidence_summary.json", evidence)
    write_csv(out_dir / "strategy_expectancy.csv", exp_rows)
    write_json(out_dir / "strategy_expectancy.json", exp_rows)
    write_csv(out_dir / "gate_ab.csv", gate_rows)
    write_json(out_dir / "gate_ab.json", gate_rows)
    write_csv(out_dir / "p34_funnel.csv", fn_rows)
    write_json(out_dir / "p34_funnel.json", fn_rows)
    write_json(out_dir / "p1_score_monotonicity.json", mono)
    write_csv(out_dir / "p1_score_monotonicity.csv", mono["bands"])
    write_json(out_dir / "mfe_mae_capture.json", mfe)
    write_json(out_dir / "shortlist.json", shortlist)
    write_json(out_dir / "recommendations.json", recs)
    write_json(out_dir / "report.json", report)
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description="P1/P3/P4/P5 只读影子优化实验室")
    ap.add_argument("--export-dir", default="", help="export_validation_pack 导出目录；默认取最新数字目录")
    ap.add_argument("--out", default="", help="输出目录；默认 data/runtime/observability/shadow_lab/<export_dir>")
    args = ap.parse_args()
    export_dir = Path(args.export_dir) if args.export_dir else pick_latest_export(DEFAULT_EXPORT_ROOT)
    if not export_dir.is_absolute():
        export_dir = ROOT / export_dir
    out_dir = Path(args.out) if args.out else DEFAULT_OUT_ROOT / export_dir.name
    if not out_dir.is_absolute():
        out_dir = ROOT / out_dir
    report = analyze(export_dir, out_dir)
    print(json.dumps({
        "verdict": report["verdict"],
        "export_dir": report["export_dir"],
        "out_dir": report["out_dir"],
        "forward_label_coverage_pct": report["evidence"]["forward_label_coverage"]["coverage_pct"],
        "reliable_positive_strategies": report["evidence"]["reliable_positive_strategies"],
        "p4_buy_orders": report["evidence"]["p4_buy_orders"],
        "p5_buy_orders": report["evidence"]["p5_buy_orders"],
        "live_changed": False,
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
