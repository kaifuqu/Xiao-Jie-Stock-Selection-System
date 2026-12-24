# -*- coding: utf-8 -*-
"""core/paper_trading/reconcile.py — 「推送名单 vs 实际成交/跳过」对账（只读，可复用）。

对账口径：
  · 推送 = signal_log.pushed=1（真正推企微的票，经 push_history 回填）
  · 入队 = paper_pending_signal(signal_date=信号日)，status：
      EXECUTED=成交 / DROPPED|EXPIRED=跳过(带 drop_reason) / PENDING=未决
  · 偏差：推送未入队(推了没买) / 未决(入队了没成交也没跳过) / 成交未推(买了没推)

供 tools/reconcile_push_vs_fill.py 与守护进程每日摘要共用。全部只读，不写库。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

POOLS = ("p5", "p3", "p4", "p6_midterm", "p6_longterm")


def code6(x: Any) -> str:
    return str(x or "").split(".")[0][:6]


def recent_signal_dates(con: Any, n: int = 3) -> List[str]:
    """最近 n 个信号日（yyyymmdd，去横线）：取 pending 与 pushed 的并集，升序取尾。"""
    ds = set()
    for (r,) in con.execute(
        "SELECT DISTINCT signal_date FROM paper_pending_signal WHERE signal_date IS NOT NULL"
    ).fetchall():
        if r:
            ds.add(str(r).replace("-", ""))
    for (r,) in con.execute("SELECT DISTINCT trade_date FROM signal_log WHERE pushed=1").fetchall():
        if r:
            ds.add(str(r).replace("-", ""))
    return sorted(ds)[-n:]


def pool_stats(con: Any, d: str, pool: str) -> Optional[Dict[str, Any]]:
    """统计单 (信号日, 池) 的 推送/入队/成交/跳过/未决 明细。空则返回 None。"""
    d = str(d or "").replace("-", "")
    pushed = set()
    for (c,) in con.execute(
        "SELECT regexp_replace(CAST(ts_code AS VARCHAR),'\\.?[A-Z]+$','') "
        "FROM signal_log WHERE pushed=1 AND pool=? AND REPLACE(CAST(trade_date AS VARCHAR),'-','')=?",
        [pool, d],
    ).fetchall():
        if c:
            pushed.add(code6(c))

    rows = con.execute(
        "SELECT code, status, drop_reason FROM paper_pending_signal WHERE signal_date=? AND pool=?",
        [d, pool],
    ).fetchall()
    pending_codes = {code6(c) for c, _, _ in rows}
    n_exe = sum(1 for _, s, _ in rows if s == "EXECUTED")
    n_drop = sum(1 for _, s, _ in rows if s in ("DROPPED", "EXPIRED"))
    n_open = sum(1 for _, s, _ in rows if s == "PENDING")
    reasons: Dict[str, int] = {}
    for _, s, dr in rows:
        if s in ("DROPPED", "EXPIRED") and dr:
            reasons[str(dr)] = reasons.get(str(dr), 0) + 1

    if not pushed and not rows:
        return None
    return {
        "signal_date": d,
        "pool": pool,
        "n_pushed": len(pushed),
        "n_pending": len(rows),
        "n_exe": n_exe,
        "n_drop": n_drop,
        "n_open": n_open,
        "not_enq": (len(pushed - pending_codes) if pushed else 0),
        "reasons": reasons,
    }


def compute(con: Any, signal_dates: List[str], pools=POOLS) -> List[Dict[str, Any]]:
    """对给定信号日列表，逐 (日期, 池) 计算对账行。"""
    out: List[Dict[str, Any]] = []
    for d in signal_dates:
        for pool in pools:
            s = pool_stats(con, d, pool)
            if s:
                out.append(s)
    return out


def to_markdown(items: List[Dict[str, Any]], title: str = "推送 vs 成交 对账（偏差摘要）") -> str:
    """生成给企微的简洁 markdown（只突出计数与偏差，不铺逐票明细）。"""
    lines = [f"## {title}"]
    if not items:
        lines.append("（无可对账数据）")
        return "\n".join(lines)
    tot_not_enq = tot_open = 0
    for it in items:
        d = str(it.get("signal_date") or "")
        ds = f"{d[:4]}-{d[4:6]}-{d[6:]}" if len(d) == 8 else d
        parts = [f"推{it['n_pushed']}", f"入队{it['n_pending']}", f"成交{it['n_exe']}", f"跳过{it['n_drop']}", f"未决{it['n_open']}"]
        flags = []
        if it.get("n_pushed") and it.get("not_enq"):
            flags.append(f"⚠推送未入队{it['not_enq']}")
            tot_not_enq += int(it["not_enq"])
        if it.get("n_open"):
            flags.append(f"⚠未决{it['n_open']}")
            tot_open += int(it["n_open"])
        tail = (" | " + " ".join(flags)) if flags else ""
        lines.append(f"- {ds}·{it['pool']}: " + "/".join(parts) + tail)
    lines.append("")
    lines.append(f"偏差合计：推送未入队 {tot_not_enq} · 未决堆积 {tot_open}")
    return "\n".join(lines)
