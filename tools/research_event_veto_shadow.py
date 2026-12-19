# -*- coding: utf-8 -*-
"""tools/research_event_veto_shadow.py — H3 负面事件避雷 veto 影子回放（只读研究库）

对应 docs/FINAL_UPGRADE_PLAN_20261218.md §3.3 12-30 任务 / §5.4 H3 / `docs/UPGRADE_EVENT_DICT_V1.md`。

做什么：
  · 事件源：research 库 share_float / stk_holdertrade / namechange / dividend / forecast
    → 按事件字典 v1 构造负向事件（date=ann_date 公告日 PIT，direction=negative，strength）。
  · 交易样本：`tools/research_lowturnover_candidate.py`（H1 v1）逐笔交易（含 costs/红利税）。
  · 回放：复用 `core.validation.veto_shadow.evaluate_veto(trades, events, lookback_days=30)`。
  · 输出：`research/event_veto_shadow_result.json`（只写研究库目录，不碰主库/daemon/config）。

红线：只研究 shadow，不自动进交易路径、不构成投资建议、不上真钱。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Dict, List

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import duckdb  # noqa: E402

from core.validation.veto_shadow import evaluate_veto  # noqa: E402

DEFAULT_DB = os.path.join(ROOT, "research", "quant_research.duckdb")
DEFAULT_OUT = os.path.join(ROOT, "research", "event_veto_shadow_result.json")
LOOKBACK_DAYS = 30


def _nd(v) -> str:
    return str(v or "").replace("-", "")[:8]


def _ev(code: str, date8: str, etype: str, strength: int) -> Dict[str, Any]:
    return {
        "code": str(code or ""),
        "first_seen_at": date8,
        "direction": "negative",
        "event_type": etype,
        "strength": int(strength),
    }


def build_events(con) -> List[Dict[str, Any]]:
    """按事件字典 v1 从研究库构造负向事件（事件日=公告日 PIT）。"""
    events: List[Dict[str, Any]] = []

    # 1) namechange：ST/*ST/退（ann_date 兜底 start_date）
    for ts, name, d in con.execute(
        "select ts_code, name, coalesce(nullif(ann_date, ''), start_date) d from namechange"
    ).fetchall():
        nm = str(name or "").upper()
        if "ST" in nm or "退" in nm:
            events.append(_ev(ts, _nd(d), "name_st", 3))

    # 2) share_float：解禁（float_ratio 为小数比例；>=5% 负向，>=10% 强度3）
    for ts, d, r in con.execute(
        "select ts_code, ann_date, float_ratio from share_float "
        "where float_ratio is not null and float_ratio >= 0.05"
    ).fetchall():
        try:
            fr = float(r)
        except (TypeError, ValueError):
            continue
        events.append(_ev(ts, _nd(d), "unlock_share_float", 3 if fr >= 0.10 else 2))

    # 3) stk_holdertrade：减持（in_de='DE' 且 change_ratio >= 1.0%，百分比）
    for ts, d, r in con.execute(
        "select ts_code, ann_date, change_ratio from stk_holdertrade "
        "where in_de = 'DE' and change_ratio is not null and change_ratio >= 1.0"
    ).fetchall():
        try:
            cr = float(r)
        except (TypeError, ValueError):
            continue
        events.append(_ev(ts, _nd(d), "holder_reduce", 3 if cr >= 3.0 else 2))

    # 4) forecast：负向业绩预告
    for ts, d, t in con.execute(
        "select ts_code, ann_date, type from forecast "
        "where type in ('首亏','续亏','预减','略减','增亏')"
    ).fetchall():
        events.append(_ev(ts, _nd(d), "earnings_warning_negative", 3 if t in ("首亏", "续亏") else 2))

    # 5) dividend：停止实施 / 未通过（极稀疏）
    for ts, d in con.execute(
        "select ts_code, ann_date from dividend where div_proc in ('停止实施','未通过')"
    ).fetchall():
        events.append(_ev(ts, _nd(d), "dividend_cancel", 1))

    return [e for e in events if e["code"] and len(e["first_seen_at"]) == 8]


def _h1_trades(db: str) -> List[Dict[str, Any]]:
    from tools import research_lowturnover_candidate as h1

    res = h1.run(db=db, top_n=20, cost_mult=1.0, include_trades=True)
    if not res.get("ok"):
        raise RuntimeError(f"H1 run failed: {res.get('error')}")
    trades: List[Dict[str, Any]] = []
    for m in res.get("monthly") or []:
        for t in m.get("trades") or []:
            trades.append({
                "code": t.get("code"),
                "entry_date": t.get("entry_date"),
                "exit_date": t.get("exit_date"),
                "pnl_pct": t.get("pnl_pct"),
            })
    return trades


def run(db: str = DEFAULT_DB, out: str = DEFAULT_OUT, lookback_days: int = LOOKBACK_DAYS) -> Dict[str, Any]:
    con = duckdb.connect(db, read_only=True)
    events = build_events(con)
    con.close()
    trades = _h1_trades(db)
    veto = evaluate_veto(trades, events, lookback_days=lookback_days)

    # 事件类型计数（供字典对齐）
    by_type_cnt: Dict[str, int] = {}
    for e in events:
        by_type_cnt[e["event_type"]] = by_type_cnt.get(e["event_type"], 0) + 1

    result: Dict[str, Any] = {
        "ok": True,
        "generated_at": __import__("datetime").datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "lookback_days": int(lookback_days),
        "n_trades": len(trades),
        "n_events": len(events),
        "event_type_counts": by_type_cnt,
        "veto": veto,
        "dict_version": "EVENT_DICT_V1",
        "note": "影子回放（shadow）；不自动进交易路径、不构成结论；enforce 需预注册+影子差集显著(FDR/DSR)后由人决定",
    }
    try:
        with open(out, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=1, default=str)
    except OSError:
        pass
    return result


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="H3 负面事件 veto 影子回放（只读研究库）")
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--out", default=DEFAULT_OUT)
    ap.add_argument("--lookback-days", type=int, default=LOOKBACK_DAYS)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    try:
        res = run(db=args.db, out=args.out, lookback_days=args.lookback_days)
    except Exception as e:  # noqa: BLE001
        print(f"[veto-shadow] FAILED: {type(e).__name__}: {e}")
        return 1
    v = res["veto"]
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=1, default=str))
    else:
        print(f"[veto-shadow] trades={res['n_trades']} events={res['n_events']} "
              f"vetoed={v.get('n_vetoed')} precision={v.get('veto_precision')} "
              f"base_loss={v.get('baseline_loss_rate_kept')} net_avoided={v.get('net_avoided_pct')}")
        print(f"[veto-shadow] types={res['event_type_counts']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
