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

POOLS = ("p5", "p3", "p4")

# 当日信号、当日成交（隔夜池 P5 的成交日 ≠ 信号日，已由 pending.signal_date 关联）
_INTRADAY_POOLS = frozenset({"p3", "p4"})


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

    # 实际买入成交 = 待执行队列 EXECUTED（覆盖隔夜池）∪ 当日成交 BUY 流水（覆盖盘中直买池）
    bought = {code6(c) for c, s, _ in rows if s == "EXECUTED"}
    if pool in _INTRADAY_POOLS:
        for (c,) in con.execute(
            "SELECT code FROM paper_order WHERE side='BUY' AND pool=? "
            "AND REPLACE(CAST(trade_date AS VARCHAR),'-','')=?",
            [pool, d],
        ).fetchall():
            if c:
                bought.add(code6(c))
    not_enq_codes = sorted(pushed - pending_codes) if pushed else []
    not_pushed_codes = sorted(bought - pushed)

    if not pushed and not rows and not bought:
        return None
    return {
        "signal_date": d,
        "pool": pool,
        "n_pushed": len(pushed),
        "n_pending": len(rows),
        "n_exe": n_exe,
        "n_drop": n_drop,
        "n_open": n_open,
        "n_bought": len(bought),
        "not_enq": len(not_enq_codes),
        "not_enq_codes": not_enq_codes[:20],
        "not_pushed": len(not_pushed_codes),
        "not_pushed_codes": not_pushed_codes[:20],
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
    tot_not_enq = tot_open = tot_not_pushed = 0
    for it in items:
        d = str(it.get("signal_date") or "")
        ds = f"{d[:4]}-{d[4:6]}-{d[6:]}" if len(d) == 8 else d
        parts = [f"推{it['n_pushed']}", f"入队{it['n_pending']}", f"成交{it['n_exe']}",
                 f"买入{it.get('n_bought', it['n_exe'])}", f"跳过{it['n_drop']}", f"未决{it['n_open']}"]
        flags = []
        if it.get("n_pushed") and it.get("not_enq"):
            flags.append(f"⚠推了没入队{it['not_enq']}")
            tot_not_enq += int(it["not_enq"])
        if it.get("not_pushed"):
            flags.append(f"⚠买了没推{it['not_pushed']}")
            tot_not_pushed += int(it["not_pushed"])
        if it.get("n_open"):
            flags.append(f"⚠未决{it['n_open']}")
            tot_open += int(it["n_open"])
        tail = (" | " + " ".join(flags)) if flags else ""
        lines.append(f"- {ds}·{it['pool']}: " + "/".join(parts) + tail)
    lines.append("")
    lines.append(f"偏差合计：推了没入队 {tot_not_enq} · 买了没推 {tot_not_pushed} · 未决堆积 {tot_open}")
    return "\n".join(lines)


def detail_rows(con: Any, signal_dates: List[str], pools=POOLS) -> List[Dict[str, Any]]:
    """逐票对账明细（推送 / 入队 / 实际成交 / 跳过原因），供 CSV 导出与看板。"""
    import csv
    from datetime import datetime as _dt

    out: List[Dict[str, Any]] = []
    for d in signal_dates:
        d = str(d or "").replace("-", "")
        for pool in pools:
            pushed: Dict[str, Dict[str, Any]] = {}
            for c, sc, px, sids in con.execute(
                "SELECT regexp_replace(CAST(ts_code AS VARCHAR),'\\.?[A-Z]+$',''), "
                "score, push_price, strategies "
                "FROM signal_log WHERE pushed=1 AND pool=? "
                "AND REPLACE(CAST(trade_date AS VARCHAR),'-','')=?",
                [pool, d],
            ).fetchall():
                if c:
                    pushed[code6(c)] = {"score": sc, "push_price": px, "strategies": sids}

            pending: Dict[str, Dict[str, Any]] = {}
            for c, st, dr, exe_d, exe_px in con.execute(
                "SELECT code, status, drop_reason, executed_trade_date, executed_price "
                "FROM paper_pending_signal WHERE signal_date=? AND pool=?",
                [d, pool],
            ).fetchall():
                if c:
                    pending[code6(c)] = {
                        "status": st, "drop_reason": dr,
                        "executed_trade_date": exe_d, "executed_price": exe_px,
                    }

            bought: Dict[str, Dict[str, Any]] = {}
            for c, info in pending.items():
                if info.get("status") == "EXECUTED":
                    bought[c] = {
                        "executed_trade_date": info.get("executed_trade_date"),
                        "executed_price": info.get("executed_price"),
                    }
            if pool in _INTRADAY_POOLS:
                for c, px, bd in con.execute(
                    "SELECT code, exec_price, trade_date FROM paper_order "
                    "WHERE side='BUY' AND pool=? "
                    "AND REPLACE(CAST(trade_date AS VARCHAR),'-','')=?",
                    [pool, d],
                ).fetchall():
                    if c:
                        bought.setdefault(code6(c), {"executed_trade_date": bd, "executed_price": px})

            for code in sorted(set(pushed) | set(pending) | set(bought)):
                p = pushed.get(code)
                q = pending.get(code)
                b = bought.get(code)
                not_enq = bool(p) and not q
                not_pushed = bool(b) and not p
                reason = str((q or {}).get("drop_reason") or "")
                if not_enq and not reason:
                    reason = "PUSHED_NOT_ENQUEUED"
                if not_pushed and not reason:
                    reason = "BOUGHT_NOT_PUSHED"
                out.append({
                    "signal_date": d,
                    "pool": pool,
                    "code": code,
                    "pushed": 1 if p else 0,
                    "enqueued": 1 if q else 0,
                    "bought": 1 if b else 0,
                    "status": str((q or {}).get("status") or ("BOUGHT" if b else "")),
                    "drop_reason": reason,
                    "not_enq": 1 if not_enq else 0,
                    "not_pushed": 1 if not_pushed else 0,
                    "score": (p or {}).get("score"),
                    "push_price": (p or {}).get("push_price"),
                    "executed_trade_date": (b or {}).get("executed_trade_date"),
                    "executed_price": (b or {}).get("executed_price"),
                    "strategies": (p or {}).get("strategies"),
                })
    return out


def write_detail_csv(rows: List[Dict[str, Any]], path: str) -> str:
    """把逐票对账明细写成 UTF-8-SIG CSV（不写库、不联网）。"""
    import csv
    import os

    fields = [
        "signal_date", "pool", "code", "pushed", "enqueued", "bought",
        "status", "drop_reason", "not_enq", "not_pushed",
        "score", "push_price", "executed_trade_date", "executed_price", "strategies",
    ]
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)
    return path
