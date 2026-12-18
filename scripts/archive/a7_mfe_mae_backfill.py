# -*- coding: utf-8 -*-
"""tools/a7_mfe_mae_backfill.py — A7：历史平仓的 MFE/MAE 回填（施工图 §3 第 5 步，2026-11-20）

口径（写死，勿改）：
  · 样本 = paper_order.side='SELL' 且 pnl 非空、mfe_pct/mae_pct 为空的行（11-19 时点 = 12 笔）
  · 基准价 = buy_price_raw；持有窗口 = 该票 daily_data 中**卖出日之前**最后 holding_days 根 bar
    （卖出当日 bar 不计入：当日 high/low 不属于"持有期兑现"）；holding_days 缺失时按 10 根并告警
  · mfe_pct = max(high)/entry − 1；mae_pct = min(low)/entry − 1；单位 = fraction（与 pnl_pct 一致）
  · 只写 mfe_pct/mae_pct 两列，不动其它字段；已存在非空即跳过（--force 重算）
  · 同时生成对照页 docs/A7_MFE_MAE_<stamp>.md："买点烂 vs 卖点烂" 的 12 样本判决

用法：
  python tools/a7_mfe_mae_backfill.py            # 主库（仅 W1 无写者窗口内执行）
  python tools/a7_mfe_mae_backfill.py --db <copy> --doc <tmp.md>   # 演练
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

DEFAULT_DB = r"D:\xiaojie\data\quant_data.duckdb"


def _cols(con, table: str):
    return [r[0] for r in con.execute(
        "select column_name from information_schema.columns where table_name = ?", [table]
    ).fetchall()]


def _pick(cands, cols, table):
    for c in cands:
        if c in cols:
            return c
    raise SystemExit(f"[A7] {table} 缺少预期列之一: {cands}")


def run(db_path: str, doc_out: str, force: bool = False) -> int:
    import duckdb

    con = duckdb.connect(db_path)
    po = _cols(con, "paper_order")
    dd = _cols(con, "daily_data")
    code_c = _pick(["code", "ts_code"], po, "paper_order")
    hd_c = "holding_days" if "holding_days" in po else None
    entry_c = _pick(["buy_price_raw", "buy_price_exec"], po, "paper_order")
    d_code = _pick(["ts_code", "code"], dd, "daily_data")
    d_date = _pick(["trade_date", "date", "trade_date_norm", "dt"], dd, "daily_data")
    d_high = _pick(["high", "high_norm"], dd, "daily_data")
    d_low = _pick(["low", "low_norm"], dd, "daily_data")

    where = "side='SELL' AND pnl IS NOT NULL"
    if not force:
        where += " AND (mfe_pct IS NULL OR mae_pct IS NULL)"
    sel = f"SELECT {code_c}, trade_date, {hd_c or 'NULL'} AS hd, {entry_c} FROM paper_order WHERE {where}"
    rows = con.execute(sel).fetchall()
    print(f"[A7] 待回填样本: {len(rows)} 笔（force={force}）")

    filled, missed = [], []
    for code, exit_d, hd, entry in rows:
        n = int(hd) if hd else 10
        xd = str(exit_d).replace("-", "")
        q = (f"SELECT REPLACE(CAST({d_date} AS VARCHAR),'-','') AS dd, {d_high}, {d_low} "
             f"FROM daily_data WHERE {d_code} = ? "
             f"AND REPLACE(CAST({d_date} AS VARCHAR),'-','') < ? ORDER BY dd DESC LIMIT ?")
        bars = con.execute(q, [code, xd, n]).fetchall()
        if not bars:
            # paper_order.code 可能不带交易所后缀（如 '301015' vs '301015.SZ'）→ 前缀匹配兜底
            bars = con.execute(q.replace(f"{d_code} = ?", f"{d_code} LIKE ? || '%'"),
                               [code, xd, n]).fetchall()
        if not bars or not entry or float(entry) <= 0:
            missed.append((code, exit_d, "无 bar 或无入场价"))
            continue
        hi = max(float(b[1] or 0) for b in bars)
        lo = min(float(b[2] or 1e9) for b in bars)
        entry_f = float(entry)
        mfe = hi / entry_f - 1.0
        mae = lo / entry_f - 1.0
        con.execute(
            f"UPDATE paper_order SET mfe_pct = ?, mae_pct = ? "
            f"WHERE {code_c} = ? AND trade_date = ? AND side = 'SELL'",
            [round(mfe, 6), round(mae, 6), code, exit_d],
        )
        pnl = con.execute(
            f"SELECT pnl_pct FROM paper_order WHERE {code_c}=? AND trade_date=? AND side='SELL'",
            [code, exit_d],
        ).fetchone()
        pnl_f = float(pnl[0]) if pnl and pnl[0] is not None else 0.0
        filled.append({"code": code, "exit": str(exit_d), "bars": len(bars),
                       "entry": entry_f, "mfe": mfe, "mae": mae, "pnl": pnl_f})

    left = con.execute(
        "SELECT COUNT(*) FROM paper_order WHERE side='SELL' AND pnl IS NOT NULL AND mfe_pct IS NULL"
    ).fetchone()[0]
    print(f"[A7] 回填完成 {len(filled)} 笔；异常 {len(missed)} 笔；剩余空 mfe {left} 笔")
    for m in missed:
        print("  [miss]", m)

    # ---- 对照页：买点烂 vs 卖点烂 ----
    lines = [f"# A7 · 历史平仓 MFE/MAE 回填对照页（{datetime.now():%Y-%m-%d %H:%M}）", "",
             "口径：窗口=卖出日前最后 holding_days 根日线；基准=buy_price_raw；单位=fraction。",
             "", "| 代码 | 卖出日 | 入场价 | MFE | MAE | 实际PnL | 判决 |", "|---|---|---|---|---|---|---|"]
    for f in sorted(filled, key=lambda x: x["pnl"]):
        verdict = []
        if f["mfe"] >= 0.03 and f["pnl"] < 0:
            verdict.append("卖点偏早(MFE≥+3%却亏损)")
        if f["mae"] <= -0.05:
            verdict.append("买点偏弱(浮亏≤-5%)")
        if not verdict:
            verdict.append("窗口内正常")
        lines.append(
            f"| {f['code']} | {f['exit']} | {f['entry']:.2f} | {f['mfe']*100:+.2f}% | "
            f"{f['mae']*100:+.2f}% | {f['pnl']*100:+.2f}% | {' / '.join(verdict)} |")
    n_early = sum(1 for f in filled if f["mfe"] >= 0.03 and f["pnl"] < 0)
    lines += ["", f"- 样本 {len(filled)} 笔；『MFE≥+3% 却亏损（卖点偏早）』= {n_early} 笔。",
              f"- 剩余空 mfe 行 = {left}（必须为 0 才 PASS）。",
              "- 注意：n<30，本页只作方向性参考，不给战法/池级裁决。"]
    os.makedirs(os.path.dirname(doc_out) or ".", exist_ok=True)
    with open(doc_out, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    print(f"[A7] 对照页已写: {doc_out}")
    con.close()
    return 0 if left == 0 else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--doc", default="docs/A7_MFE_MAE_W1.md")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()
    return run(a.db, a.doc, a.force)


if __name__ == "__main__":
    raise SystemExit(main())
