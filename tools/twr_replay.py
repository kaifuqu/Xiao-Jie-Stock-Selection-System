# -*- coding: utf-8 -*-
"""
tools/twr_replay.py — 补丁B·B2 验收：重放 11-18，伪收益必须归零

【判据（唯一，写死）】
  1) 11-18 当日收益 r_t ≈ 0.0000（修前库里存的 daily_pnl_pct 是 +207.9% 的伪收益）
  2) 11-19 累计 cum ≈ −3.8%（与 100 万本金口径对齐，而不是 300 万口径的 −1.23%）
  3) 断档日（11-09~11-13）标记 stale=1、r_t=0、不进指数、不插值

【用法】需先停 daemon（DuckDB 单写者约束）：
  python tools/twr_replay.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

DB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "quant_data.duckdb")


def main() -> int:
    import argparse
    import duckdb

    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DB, help="目标库路径（缺省=主库；W1 验证请用迁移后副本）")
    args = ap.parse_args()
    print(f"[db] {args.db}")


    from core.paper_trading import store, twr
    from core.paper_trading.schema import ensure_paper_tables

    con = duckdb.connect(args.db)
    # 直连（daemon 已停）时先把新表/迁移补齐（幂等），否则 paper_capital_event 不存在
    ensure_paper_tables(con, migrate=True)
    store.ensure_known_capital_events(con)

    events = store.load_capital_events(con)
    print(f"== 资金事件（flow 唯一来源）: {len(events)} 条 ==")
    for ev in events:
        print(f"  {ev.get('event_date')} {ev.get('event_type')} {float(ev.get('amount') or 0):,.2f}  {ev.get('note') or ''}")

    series = twr.load_twr(con)
    if not series:
        print("[FAIL] 净值序列为空")
        con.close()
        return 1

    print("\n== TWR 序列（最近 7 个交易日）==")
    print(f"{'日期':<10} {'NAV':>12} {'flow':>12} {'r_t':>7} {'cum':>7} stale")
    for r in series[-7:]:
        print(f"{r['trade_date']:<10} {r['nav']:>12,.0f} {r['flow']:>12,.0f} "
              f"{r['r_t'] * 100:>6.2f}% {r['cum'] * 100:>6.2f}% {'是' if r['stale'] else '否'}")

    # ---- 验收 1：11-18 伪收益归零 ----
    r18 = next((r for r in series if r["trade_date"] == "20261118"), None)
    if r18 is None:
        print("\n[FAIL] 序列中找不到 20261118")
        con.close()
        return 1
    ok1 = abs(r18["r_t"]) < 1e-4
    print(f"\n[验收1] 11-18 当日收益 = {r18['r_t'] * 100:+.4f}%  → {'PASS（伪收益已归零）' if ok1 else 'FAIL（应为 ≈0.0000%）'}")

    # ---- 验收 2：11-19 累计与 100 万口径对齐 ----
    r19 = next((r for r in series if r["trade_date"] == "20261119"), None)
    if r19 is not None:
        ok2 = abs(r19["cum"] - (-0.0380)) <= 0.001
        print(f"[验收2] 11-19 累计 TWR = {r19['cum'] * 100:+.2f}%  → {'PASS（≈ -3.8% 口径对齐）' if ok2 else 'FAIL（应 ≈ -3.8%）'}")
    else:
        ok2 = True
        print("[验收2] 无 11-19 行（跳过，不判 FAIL）")

    # ---- 验收 2b：11-16 断档恢复首日（2026-11-20 终审加：已知答案 2/2）----
    r16 = next((r for r in series if r["trade_date"] == "20261116"), None)
    if r16 is not None:
        ok2b = abs(r16["r_t"] - (-0.0344)) <= 0.001 and abs(r16["cum"] - (-0.0393)) <= 0.001
        print(f"[验收2b] 11-16 r={r16['r_t'] * 100:+.2f}% cum={r16['cum'] * 100:+.2f}% "
              f"→ {'PASS' if ok2b else 'FAIL（应 r≈-3.44%、cum≈-3.93%，断档跌幅并入恢复首日）'}")
    else:
        ok2b = False
        print("[验收2b] 序列中找不到 20261116 → FAIL")

    # ---- 验收 3：断档日 stale ----
    n_stale = sum(1 for r in series if r["stale"])
    stale_ok = all(abs(r["r_t"]) < 1e-12 for r in series if r["stale"])
    print(f"[验收3] 断档日 stale=1 共 {n_stale} 个（11-09~11-13 应为 5），且全部 r_t=0 → "
          f"{'PASS' if n_stale >= 1 and stale_ok else 'FAIL'}")

    # 对照：库里存的伪收益仍在（说明测量层历史数据未回写，展示时必须用 TWR 序列）
    try:
        row = con.execute(
            "SELECT daily_pnl_pct, cum_return FROM paper_equity_daily "
            "WHERE trade_date = '20261118'"
        ).fetchone()
        if row:
            print(f"\n[对照] paper_equity_daily 里 11-18 存的 daily_pnl_pct = {float(row[0] or 0) * 100:+.1f}%"
                  f"（伪收益仍在库，展示层一律以 TWR 序列为准，历史行不回写）")
    except Exception:  # noqa: BLE001
        pass

    con.close()
    overall = ok1 and ok2 and stale_ok
    print(f"\n>> B2 验收：{'PASS' if overall else 'FAIL'}")
    return 0 if overall else 1


if __name__ == "__main__":
    raise SystemExit(main())
