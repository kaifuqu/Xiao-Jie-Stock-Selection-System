# -*- coding: utf-8 -*-
"""tools/research_forward_paper.py — H1/H4 前进样本虚拟组合净值（阶段 B 机制，只读研究库）

对应 docs/FINAL_UPGRADE_PLAN_20261218.md §4.7「新线 forward-test 机制」：
  · 每月最后一个交易日收盘后运行，按预注册规则生成虚拟组合净值序列一行；
  · 只写 research/quant_research.duckdb 的独立表 `forward_paper_nav`（与主库 paper_equity_daily 完全分开）；
  · 只读研究库、不下单、不接券商、不碰 daemon / config.yaml；
  · 2027-01 起逐月落一行，不足 32 个独立月 → NOT-TESTABLE（不得用阶段 A 历史结论顶替）。

用法：
  python tools\\research_forward_paper.py            # 写/更新最近一个完整月的行
  python tools\\research_forward_paper.py --json
  python tools\\research_forward_paper.py --top 20 --cost-mult 2
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from typing import Any, Dict, Optional

import duckdb

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

DEFAULT_DB = os.path.join(ROOT, "research", "quant_research.duckdb")
TABLE = "forward_paper_nav"


def _connect_rw(db: str):
    if not os.path.exists(db):
        raise FileNotFoundError(f"research DB not found: {db}")
    return duckdb.connect(db)


def _ensure_table(con) -> None:
    con.execute(
        f"CREATE TABLE IF NOT EXISTS {TABLE} ("
        "month VARCHAR, strategy VARCHAR, month_end_date VARCHAR, nav DOUBLE, "
        "monthly_return DOUBLE, monthly_benchmark DOUBLE, monthly_excess DOUBLE, "
        "created_at VARCHAR, note VARCHAR, PRIMARY KEY (month, strategy))"
    )


def run_forward(db: str = DEFAULT_DB, strategy: str = "H1", top_n: int = 20,
                cost_mult: float = 1.0, dry_run: bool = False) -> Dict[str, Any]:
    from tools import research_lowturnover_candidate as h1

    res = h1.run(db=db, top_n=top_n, cost_mult=cost_mult)
    if not res.get("ok"):
        return {"ok": False, "error": res.get("error")}
    monthly = res.get("monthly") or []
    if not monthly:
        return {"ok": False, "error": "NO_MONTHLY"}
    # 只取「完整月」：需要下一个交易日的入场与下一月末的出场（h1.run 已保证）
    last = monthly[-1]
    month = str(last["signal_day"])[:6]
    mret = float(last.get("portfolio_ret") or 0.0)
    mbench = last.get("benchmark_ret")
    mexc = last.get("excess_ret")
    con = _connect_rw(db)
    _ensure_table(con)
    prev = con.execute(
        f"select nav from {TABLE} where strategy = ? and month < ? order by month desc limit 1",
        [strategy, month],
    ).fetchone()
    prev_nav = float(prev[0]) if prev else 1.0
    nav = round(prev_nav * (1.0 + mret), 6)
    out = {
        "ok": True, "month": month, "strategy": strategy, "month_end_date": last["signal_day"],
        "nav": nav, "monthly_return": round(mret, 6),
        "monthly_benchmark": mbench, "monthly_excess": mexc,
        "note": "阶段B前进虚拟组合（只读研究库，不构成投资建议）；H1 尚未预注册签字前为观察值",
    }
    if not dry_run:
        con.execute(
            f"INSERT OR REPLACE INTO {TABLE} VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [month, strategy, str(last["signal_day"]), nav, round(mret, 6),
             (round(float(mbench), 6) if mbench is not None else None),
             (round(float(mexc), 6) if mexc is not None else None),
             datetime.now().strftime("%Y-%m-%d %H:%M:%S"), out["note"]],
        )
        n = con.execute(
            f"select count(*), min(month), max(month) from {TABLE} where strategy = ?", [strategy]
        ).fetchone()
        out["rows"] = int(n[0]) if n else 0
        out["min_month"] = n[1] if n else None
        out["max_month"] = n[2] if n else None
    con.close()
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="前进样本虚拟组合净值（只读研究库，写 research 独立表）")
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--strategy", default="H1")
    ap.add_argument("--top", type=int, default=20)
    ap.add_argument("--cost-mult", type=float, default=1.0)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    out = run_forward(db=args.db, strategy=args.strategy, top_n=args.top,
                      cost_mult=args.cost_mult, dry_run=args.dry_run)
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=1, default=str))
    elif out.get("ok"):
        print(f"[forward] month={out['month']} strategy={out['strategy']} nav={out['nav']} "
              f"mret={out['monthly_return']} mexc={out['monthly_excess']} rows={out.get('rows')}")
    else:
        print(f"[forward] FAILED: {out.get('error')}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
