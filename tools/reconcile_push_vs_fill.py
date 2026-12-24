# -*- coding: utf-8 -*-
"""推送名单 vs 实际成交/跳过 对账（只读，不写库）。

对账口径：
  · 推送名单 = signal_log 里 pushed=1 的票（真正推到企微的，经 push_history 回填）。
  · 待执行队列 = paper_pending_signal（signal_date=信号日），含 status：
      EXECUTED=已成交 / DROPPED|EXPIRED=跳过(带 drop_reason) / PENDING=未决。
  · 成交/跳过订单 = paper_order（side=BUY 成交 / side=SKIP 跳过+skip_reason）。
  · 偏差：
      - 「推送未入队」= 推送了但没进待执行队列（推了没买）
      - 「未决」= 入队了但一直 PENDING、既没成交也没跳过（可能是执行链没跑到）
      - 「成交未推」= 成交了但不在当日推送名单（买了没推）

用法：
  python tools/reconcile_push_vs_fill.py            # 最近 8 个信号日概览
  python tools/reconcile_push_vs_fill.py 20261223   # 追加指定日逐票明细
"""
from __future__ import annotations

import sys

import duckdb

DB_PATH = r"live_panel/cache/live.duckdb"
POOLS = ("p5", "p3", "p4", "p6_midterm", "p6_longterm")


def _dash(d: str) -> str:
    d = str(d or "").strip()
    if len(d) == 8 and d.isdigit():
        return f"{d[:4]}-{d[4:6]}-{d[6:]}"
    return d


def _code6(x) -> str:
    return str(x or "").split(".")[0][:6]


def _recent_dates(con, n: int = 8):
    ds = set()
    for (r,) in con.execute("SELECT DISTINCT signal_date FROM paper_pending_signal WHERE signal_date IS NOT NULL").fetchall():
        if r:
            ds.add(str(r))
    for (r,) in con.execute("SELECT DISTINCT trade_date FROM signal_log WHERE pushed=1").fetchall():
        if r:
            ds.add(str(r).replace("-", ""))
    ds = sorted(ds)
    return ds[-n:]


def _pool_stats(con, d: str, pool: str):
    pushed = {
        _code6(r[0])
        for r in con.execute(
            "SELECT regexp_replace(CAST(ts_code AS VARCHAR),'\\.?[A-Z]+$','') "
            "FROM signal_log WHERE pushed=1 AND pool=? AND REPLACE(CAST(trade_date AS VARCHAR),'-','')=?",
            [pool, d],
        ).fetchall()
    }
    rows = con.execute(
        "SELECT code, status, drop_reason FROM paper_pending_signal WHERE signal_date=? AND pool=?",
        [d, pool],
    ).fetchall()
    st = {str(c): (s, dr) for c, s, dr in rows}
    n_exe = sum(1 for _, s, _ in rows if s == "EXECUTED")
    n_drop = sum(1 for _, s, _ in rows if s in ("DROPPED", "EXPIRED"))
    n_open = sum(1 for _, s, _ in rows if s == "PENDING")
    reasons = {}
    for _, s, dr in rows:
        if s in ("DROPPED", "EXPIRED") and dr:
            reasons[str(dr)] = reasons.get(str(dr), 0) + 1
    not_enq = len(pushed - set(st.keys())) if pushed else 0
    return {
        "pushed": pushed, "pending": rows, "st": st,
        "n_pushed": len(pushed), "n_pending": len(rows),
        "n_exe": n_exe, "n_drop": n_drop, "n_open": n_open,
        "not_enq": not_enq, "reasons": reasons,
    }


def _detail(con, d: str, pool: str):
    s = _pool_stats(con, d, pool)
    if not (s["pushed"] or s["pending"]):
        return
    print(f"\n--- 明细 {d} · {pool}（推送{s['n_pushed']} / 入队{s['n_pending']} / 成交{s['n_exe']} / 跳过{s['n_drop']} / 未决{s['n_open']}）---")
    codes = sorted(set(s["pushed"]) | set(s["st"].keys()))
    for c in codes:
        tag = "推" if c in s["pushed"] else "  "
        pst = s["st"].get(c)
        if pst:
            status, dr = pst
            verdict = {"EXECUTED": "成交", "DROPPED": f"跳过[{dr}]", "EXPIRED": f"过期[{dr}]", "PENDING": "未决"}.get(status, status)
        elif c in s["pushed"]:
            verdict = "推送未入队"
        else:
            verdict = "?"
        print(f"    {tag} {c}  ->  {verdict}")


def main(argv):
    con = duckdb.connect(DB_PATH, read_only=True)
    dates = _recent_dates(con, 8)
    print("== 推送 vs 实际成交/跳过 对账（只读）==")
    print("口径：推送=signal_log.pushed=1；入队=paper_pending_signal；成交/跳过/未决=pending.status\n")
    for d in dates:
        any_row = False
        lines = []
        for pool in POOLS:
            s = _pool_stats(con, d, pool)
            if not (s["pushed"] or s["pending"]):
                continue
            any_row = True
            head = f"  {pool:12s} 推送{s['n_pushed']:>3}  入队{s['n_pending']:>4}  成交{s['n_exe']:>3}  跳过{s['n_drop']:>3}  未决{s['n_open']:>4}"
            extra = []
            if s["pushed"] and s["not_enq"]:
                extra.append(f"推送未入队{s['not_enq']}")
            if s["reasons"]:
                top = sorted(s["reasons"].items(), key=lambda kv: -kv[1])[:3]
                extra.append("主因:" + ",".join(f"{k}×{v}" for k, v in top))
            if extra:
                head += "  | " + " · ".join(extra)
            lines.append(head)
        if any_row:
            print(f"=== 信号日 {d} ===")
            for ln in lines:
                print(ln)
            print("")
    # 指定日明细
    if len(argv) > 1:
        dd = str(argv[1]).replace("-", "")
        for pool in POOLS:
            _detail(con, dd, pool)


if __name__ == "__main__":
    main(sys.argv)
