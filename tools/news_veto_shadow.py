"""tools/news_veto_shadow.py — 负面事件避雷 veto 影子回放（只读）。

从 signal_log+signal_pnl（或模拟盘平仓成交）取历史成交，从 news.duckdb 取事件，
对每笔成交检查「建仓日前 lookback 天内、该代码是否有负面事件」，量化：
- 避免了多少钱的亏损（vetoed 且实际亏损）vs 错过了多少钱的收益（vetoed 且实际盈利）；
- veto 精度（vetoed 中实际亏损占比）对比基线（未 veto 的亏损率）。

只读、只输出报告；**不改变任何交易 / 门禁 / 配置行为**。是否 enforce 由人 + 门禁决定。
"""

from __future__ import annotations

import argparse
import json
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)
sys.path.insert(0, os.path.join(_ROOT, "tools"))

from core.validation.veto_shadow import evaluate_veto  # noqa: E402
from core.agent import event_ontology  # noqa: E402


def _news_db_default() -> str:
    return os.path.join(_ROOT, "data", "runtime", "agent", "news.duckdb")


def load_events(news_db: str, *, direction: str = "negative", min_strength: int = 1) -> list:
    """从 news.duckdb 的 news_events 读事件；缺列用 event_ontology 现算补齐。"""
    if not news_db or not os.path.exists(news_db):
        return []
    import duckdb

    con = duckdb.connect(news_db, read_only=True)
    try:
        try:
            cols = {r[1] for r in con.execute(
                "select table_name, column_name from information_schema.columns "
                "where table_name = 'news_events'").fetchall()}
        except Exception:
            cols = set()
        if not cols:
            return []
        sel = ["code", "title"]
        for c in ("published_at", "first_seen_at", "event_type", "direction", "strength", "url"):
            if c in cols:
                sel.append(c)
        rows = con.execute(f"select {', '.join(sel)} from news_events").fetchall()
        out = []
        for r in rows:
            d = dict(zip(sel, r))
            code = str(d.get("code") or "").strip().split(".")[0]
            if not code:
                continue
            cls = event_ontology.classify(str(d.get("title") or ""), "")
            direction_v = str(d.get("direction") or cls.get("direction") or "neutral").lower()
            ev_type = str(d.get("event_type") or cls.get("event_type") or "")
            try:
                strength_v = int(d.get("strength") if d.get("strength") is not None else cls.get("strength") or 0)
            except (TypeError, ValueError):
                strength_v = 0
            if direction_v != str(direction).lower() or strength_v < int(min_strength):
                continue
            out.append({
                "code": code, "title": str(d.get("title") or ""),
                "published_at": str(d.get("published_at") or ""),
                "first_seen_at": str(d.get("first_seen_at") or ""),
                "event_type": ev_type, "direction": direction_v, "strength": strength_v,
                "url": d.get("url") or "",
            })
        return out
    finally:
        try:
            con.close()
        except Exception:
            pass


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="负面事件避雷 veto 影子回放（只读）")
    ap.add_argument("--source", choices=["signal_pnl", "paper"], default="signal_pnl")
    ap.add_argument("--strategy", default="")
    ap.add_argument("--pool", default="")
    ap.add_argument("--start", default="")
    ap.add_argument("--end", default="")
    ap.add_argument("--lookback-days", type=int, default=5)
    ap.add_argument("--min-strength", type=int, default=1)
    ap.add_argument("--direction", default="negative")
    ap.add_argument("--news-db", default=_news_db_default())
    ap.add_argument("--out", default="", help="可选：把结果 JSON 写到该路径")
    args = ap.parse_args(argv)

    from validate_release import load_trades_from_signal_pnl, load_trades_from_paper

    try:
        from data.db_core import get_read_conn

        with get_read_conn(read_only=True, max_wait_sec=10.0) as con:
            trades = (load_trades_from_paper(con) if args.source == "paper"
                      else load_trades_from_signal_pnl(con, strategy=args.strategy, pool=args.pool,
                                                       start=args.start, end=args.end))
    except Exception as e:  # noqa: BLE001
        print(f"[news_veto_shadow] 读取成交失败: {e}", file=sys.stderr)
        return 3

    events = load_events(args.news_db, direction=args.direction, min_strength=args.min_strength)
    res = evaluate_veto(trades, events, policy={"directions": (args.direction,),
                                                "min_strength": args.min_strength},
                        lookback_days=args.lookback_days)
    res["inputs"] = {"source": args.source, "strategy": args.strategy, "pool": args.pool,
                     "start": args.start, "end": args.end, "events": len(events), "trades": len(trades)}

    print(json.dumps(res, ensure_ascii=False, indent=2))
    if args.out:
        os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False, indent=2)
        print(f"[news_veto_shadow] 已写 {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
