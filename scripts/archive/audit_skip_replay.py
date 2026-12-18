# -*- coding: utf-8 -*-
"""
tools/audit_skip_replay.py — 一次性的两项审计（朋友第二轮审计的"5 分钟查询"）：
  1) ST 嫌疑：检查 11-17~11-19 的 BUY 流水里是否有 ST/*ST/退 名称（疑似巡检路径绕过 ST 前闸）
  2) ALREADY_HELD 重放：537 条"已持有被跳过"的信号，按信号日收盘为基准算 T+1/3/5 收益，
     与首次进场 BUY cohort 同口径对比 —— 判断"信号持续性"是不是 alpha。

【口径说明】skip 行没有成交价，用「信号日收盘」作为两组的统一基准（close-to-close），
两组用完全相同的方法计算，只有样本群体不同。需先停 daemon（DuckDB 单写者）。

用法：python tools/audit_skip_replay.py
"""
from __future__ import annotations

import sys

DB = r"D:\xiaojie\data\quant_data.duckdb"


def main() -> int:
    import duckdb

    con = duckdb.connect(DB)

    # ---------- 1) ST 嫌疑 ----------
    print("== 1) ST 嫌疑：11-17~11-19 的 BUY 流水 ==")
    rows = con.execute(
        "SELECT CAST(trade_date AS VARCHAR), code, name, exec_price "
        "FROM paper_order WHERE side='BUY' "
        "AND CAST(trade_date AS VARCHAR) BETWEEN '20261117' AND '20261119' "
        "ORDER BY trade_date, code"
    ).fetchall()
    hits = 0
    for r in rows:
        nm = str(r[2] or "")
        tag = "  <== ST/退 嫌疑" if ("ST" in nm.upper() or "退" in nm) else ""
        if tag:
            hits += 1
        print(f"  {r[0]} {r[1]} {nm} @{r[3]}{tag}")
    print(f"  BUY 合计 {len(rows)} 笔，ST/退 命中 {hits} 笔")

    # ---------- 2) ALREADY_HELD 重放 ----------
    print("\n== 2) ALREADY_HELD 重放 ==")
    n_skip = con.execute(
        "SELECT COUNT(*) FROM paper_order WHERE skip_reason='ALREADY_HELD'"
    ).fetchone()[0]
    print(f"  ALREADY_HELD 跳过记录 {n_skip} 条")

    closes: dict = {}
    for ts_code, d, close in con.execute(
        "SELECT ts_code, REPLACE(CAST(trade_date AS VARCHAR),'-',''), close "
        "FROM daily_data WHERE REPLACE(CAST(trade_date AS VARCHAR),'-','') >= '20261020'"
    ).fetchall():
        code = str(ts_code).split(".")[0]
        try:
            v = float(close or 0.0)
        except (TypeError, ValueError):
            v = 0.0
        if v > 0:
            closes.setdefault(code, {})[str(d)] = v
    dates = sorted({d for m in closes.values() for d in m})
    if not dates:
        print("  [WARN] daily_data 无数据，跳过重放")
        con.close()
        return 0

    def fwd(code: str, d0: str):
        m = closes.get(str(code).split(".")[0]) or {}
        if not m:
            return None
        base_d = d0 if d0 in m else next((d for d in dates if d >= d0 and d in m), None)
        if base_d is None:
            return None
        base = m[base_d]
        idx = dates.index(base_d)
        out = {}
        for k in (1, 3, 5):
            j = idx + k
            if j < len(dates) and dates[j] in m:
                out[k] = (m[dates[j]] / base - 1.0) * 100.0
        return out

    skip_rows = con.execute(
        "SELECT code, CAST(trade_date AS VARCHAR) FROM paper_order "
        "WHERE skip_reason='ALREADY_HELD' GROUP BY 1,2"
    ).fetchall()
    buy_rows = con.execute(
        "SELECT code, CAST(trade_date AS VARCHAR) FROM paper_order WHERE side='BUY'"
    ).fetchall()

    def summarize(name: str, rows) -> None:
        acc = {1: [], 3: [], 5: []}
        for code, d0 in rows:
            fr = fwd(str(code), str(d0))
            if not fr:
                continue
            for k, v in fr.items():
                acc[k].append(v)
        print(f"-- {name}（有效样本 {len(acc[1])}）")
        for k in (1, 3, 5):
            v = acc[k]
            if not v:
                continue
            wr = sum(1 for x in v if x > 0) / len(v) * 100.0
            med = sorted(v)[len(v) // 2]
            print(f"   T+{k}: 均值 {sum(v) / len(v):+.2f}% | 胜率 {wr:.1f}% | 中位 {med:+.2f}%")

    summarize("ALREADY_HELD 被跳过信号（若买入，信号日收盘为基准）", skip_rows)
    summarize("首次进场 BUY cohort（买入日收盘为基准）", buy_rows)
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
