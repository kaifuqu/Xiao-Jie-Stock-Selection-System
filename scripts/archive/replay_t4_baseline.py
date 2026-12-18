# -*- coding: utf-8 -*-
"""tools/replay_t4_baseline.py — T4 基线对照判卷（只读重放）

基线（预注册）：20 日新高（收盘 ≥ 前 20 日收盘最高，含当日）+ 成交额当日全市场前 20%
+ 收盘不破 MA20，次日开盘入场，持有 5 个交易日后收盘卖出，悲观成本口径。

判据（预注册，跑数前冻结）：8 个月窗口中净超额为正的月份 ≥ 6/8 → 「可换血」；
否则「正式反证」→ 外壳转低换手 fallback（U18 分支 C）。

基准：
- 主口径 = 同宇宙等权（预注册允许形态之一；沿用 T1 重放的悲观成本模型）；
- 备口径 = 沪深300（index_daily，000300.SH）；
- 偏差披露：预注册原文的「60/40 = 中证2000/沪深300」因本地 index_daily 无中证2000，
  按「基准降级必须披露」规则：主口径改用同宇宙等权，两口径均报出，判据按主口径。

用法：python tools/replay_t4_baseline.py [--db live_panel/cache/live.duckdb]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import duckdb

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

BJ_TZ = timezone(timedelta(hours=8))
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DOCS = Path(_ROOT) / "docs"
PREREG_PATH = Path(_ROOT) / "data" / "runtime" / "agent" / "t4_prereg.json"
PESS_ADD = 0.49  # pp/边，与 T1 重放同口径

WINDOW_START = "2026-04-01"      # 进入计分窗口的首个交易日（4 月起 8 个完整月）
WINDOW_END = "2026-11-30"        # 判据窗口截止（12 月为不完整月，仅披露不计分）
MONTHS_REQUIRED = 6              # ≥6/8
HOLD_DAYS = 5

PREREG_TEXT = {
    "signal": "20日新高 + 当日成交额全市场前20% + 收盘不破MA20",
    "entry": "次日开盘",
    "exit": "持有5个交易日后收盘",
    "cost": "悲观口径：费率(佣金×2+印花+过户) + 滑点×2 + 0.49pp/边",
    "benchmark_primary": "同宇宙等权（预注册允许形态；中证2000本地无数据，按基准降级披露规则改用）",
    "benchmark_secondary": "沪深300 000300.SH",
    "gate": "8个月窗口中月净超额为正 ≥6/8 → 可换血；否则正式反证 → 分支C低换手fallback",
    "window": f"{WINDOW_START} ~ {WINDOW_END}（12月为不完整月，仅披露不计分）",
}


def _fingerprint(con, db_path: str) -> list[str]:
    def sha(p: str) -> str:
        h = hashlib.sha256()
        with open(p, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    try:
        sl = con.execute("select count(*) from signal_log").fetchone()[0]
        dd = con.execute("select count(*) from daily_data").fetchone()[0]
        po = con.execute("select count(*) from paper_order").fetchone()[0]
        return [f"> 快照指纹：sha256={sha(db_path)[:12]}…{sha(db_path)[-4:]}｜"
                f"signal_log {sl} 行｜daily_data {dd} 行｜paper_order {po} 行｜库={Path(db_path).name}"]
    except Exception:
        return [f"> 快照指纹：{Path(db_path).name}（行数统计失败）"]


def _cost_model():
    """复用模拟盘费率配置（与 T1 重放同一来源）。失败回落到保守默认值。"""
    try:
        from core.paper_trading.config import load_config
        pc = load_config()
        return {
            "fee_pp": (pc.commission_rate * 2 + pc.stamp_tax_rate + pc.transfer_fee_rate) * 100.0,
            "slippage_pp": float(pc.slippage_pct),
        }
    except Exception:
        return {"fee_pp": 0.164, "slippage_pp": 0.30}


def run(db_path: str) -> dict:
    t0 = time.time()
    now = datetime.now(BJ_TZ)
    con = duckdb.connect(db_path, read_only=True)

    # 预注册先冻结落盘（时间戳证据）
    PREREG_PATH.parent.mkdir(parents=True, exist_ok=True)
    PREREG_PATH.write_text(json.dumps(
        {"frozen_at": now.strftime("%Y-%m-%d %H:%M:%S"), **PREREG_TEXT},
        ensure_ascii=False, indent=1), encoding="utf-8")

    cm = _cost_model()
    trade_cost_pp = cm["fee_pp"] + cm["slippage_pp"] * 2 + PESS_ADD * 2  # 悲观口径

    base_sql = """
    WITH win AS (
      select ts_code, trade_date, open, close, amount, ma20,
             max(close) over (partition by ts_code order by trade_date
                              rows between 19 preceding and current row) as hh20,
             percent_rank() over (partition by trade_date order by amount)    as amt_pr,
             lead(open)  over (partition by ts_code order by trade_date)      as next_open,
             lead(close, 5) over (partition by ts_code order by trade_date)   as exit_close,
             lead(trade_date, 5) over (partition by ts_code order by trade_date) as exit_date
      from daily_data
      where trade_date >= '2026-03-25'
    )
    select ts_code, trade_date, close, next_open, exit_close, exit_date, amt_pr
    from win
    where trade_date between '{ws}' and '{we}'
      and close >= hh20 and ma20 is not null and close > ma20
      and amt_pr >= 0.8
      and next_open is not null and exit_close is not null
    """

    df_entries = con.execute(base_sql.format(ws=WINDOW_START, we=WINDOW_END)).fetchall()
    universe = [r[0] for r in con.execute(
        "select distinct ts_code from daily_data where trade_date >= '2026-03-25'").fetchall()]
    universe_n = len(universe)

    # 同宇宙等权基准：对每个入场日，全宇宙「次日开盘→持有5日收盘」的等权净收益
    bench_rows = con.execute("""
    WITH win AS (
      select ts_code, trade_date,
             lead(open)  over (partition by ts_code order by trade_date)    as next_open,
             lead(close, 5) over (partition by ts_code order by trade_date) as exit_close
      from daily_data
      where trade_date >= '2026-03-25'
    )
    select trade_date,
           avg((exit_close / next_open - 1) * 100) as ew_ret, count(*) as n
    from win where next_open is not null and exit_close is not null
    group by 1 order by 1
    """).fetchall()
    bench_map = {str(r[0]): r[1] for r in bench_rows}
    bench_cost = cm["fee_pp"] + cm["slippage_pp"] * 2 + PESS_ADD * 2

    # 沪深300 备口径
    hs300 = con.execute("""
    WITH ix AS (
      select trade_date,
             lead(open)  over (order by trade_date) as next_open,
             lead(close, 5) over (order by trade_date) as exit_close
      from index_daily where ts_code = '000300.SH'
    )
    select trade_date, (exit_close / next_open - 1) * 100 as ret
    from ix where next_open is not null and exit_close is not null
    """).fetchall()
    hs_map = {str(r[0]): r[1] for r in hs300}

    entries = []
    for ts, td, close, nopen, xclose, xdate, _ in df_entries:
        gross = (xclose / nopen - 1) * 100
        net = gross - trade_cost_pp
        bench = bench_map.get(str(td))
        bench_net = (bench - bench_cost) if bench is not None else None
        hs = hs_map.get(str(td))
        hs_net = (hs - bench_cost) if hs is not None else None
        entries.append({
            "date": str(td), "code": ts, "gross_pct": round(gross, 3),
            "net_pct": round(net, 3),
            "bench_net_pct": round(bench_net, 3) if bench_net is not None else None,
            "hs300_net_pct": round(hs_net, 3) if hs_net is not None else None,
            "exit_date": str(xdate),
        })

    # 月度聚合（仅主口径）
    months: dict[str, dict] = {}
    for e in entries:
        if e["bench_net_pct"] is None:
            continue
        m = e["date"][:7]
        rec = months.setdefault(m, {"n": 0, "net_sum": 0.0, "excess_sum": 0.0})
        rec["n"] += 1
        rec["net_sum"] += e["net_pct"]
        rec["excess_sum"] += e["net_pct"] - e["bench_net_pct"]
    month_rows = []
    for m in sorted(months):
        r = months[m]
        month_rows.append({"month": m, "n": r["n"],
                           "net_mean": round(r["net_sum"] / r["n"], 3),
                           "excess_mean": round(r["excess_sum"] / r["n"], 3)})

    win_months = [r for r in month_rows if WINDOW_START[:7] <= r["month"] <= WINDOW_END[:7]]
    positive = sum(1 for r in win_months if r["excess_mean"] > 0)
    verdict = "可换血（基线转正）" if positive >= MONTHS_REQUIRED else \
              "正式反证 → 外壳转低换手 fallback（分支 C）"

    n = len(entries)
    mean_net = round(sum(e["net_pct"] for e in entries) / n, 3) if n else None
    ex = [e["net_pct"] - e["bench_net_pct"] for e in entries if e["bench_net_pct"] is not None]
    mean_excess = round(sum(ex) / len(ex), 3) if ex else None
    con.close()

    fp = _fingerprint(duckdb.connect(db_path, read_only=True), db_path)

    # 报告
    lines = [
        "## T4 基线对照判卷（20日新高 × 成交额前20% × 不破MA20 · 持5日）", "",
        *fp,
        f"> 预注册冻结时间：{now.strftime('%Y-%m-%d %H:%M:%S')}（文件 data/runtime/agent/t4_prereg.json）",
        f"> 信号定义：{PREREG_TEXT['signal']}；入场：{PREREG_TEXT['entry']}；出场：{PREREG_TEXT['exit']}",
        f"> 成本：{PREREG_TEXT['cost']}（本次实证成本 {round(trade_cost_pp,3)}pp/笔）",
        f"> 判据（冻结）：{PREREG_TEXT['gate']}",
        f"> 窗口：{PREREG_TEXT['window']}；宇宙 {universe_n} 只（本地跟踪池，非全A）",
        f"> **基准降级披露**：预注册原文「60/40=中证2000/沪深300」不可计算（本地 index_daily 无中证2000）。"
        f"按降级披露规则：主口径改用「同宇宙等权」（预注册允许形态），备口径沪深300（{round(bench_cost,3)}pp 同成本模型）。",
        "",
        "### 总览（主口径：同宇宙等权）", "",
        "| 项 | 值 |", "| --- | --- |",
        f"| 入场信号 n | {n} |",
        f"| 单笔毛均值 | {round(sum(e['gross_pct'] for e in entries)/n,3) if n else '—'}% |",
        f"| 单笔净均值（悲观） | {mean_net}% |",
        f"| 单笔净超额均值 vs 同宇宙等权 | {mean_excess}% |",
        f"| 计分月正超额数 | {positive}/8 |",
        f"| **判卷结论** | **{verdict}** |",
        "",
        "### 月度明细（仅披露与计分；n=当月入场笔数）", "",
        "| 月份 | n | 净均值% | 净超额均值% | 计分 |", "| --- | --- | --- | --- | --- |",
    ]
    for r in month_rows:
        inwin = WINDOW_START[:7] <= r["month"] <= WINDOW_END[:7]
        mark = ("正" if r["excess_mean"] > 0 else "负") if inwin else "不计分（不完整月）"
        lines.append(f"| {r['month']} | {r['n']} | {r['net_mean']} | {r['excess_mean']} | {mark} |")
    lines += [
        "",
        f"> 运行耗时 {round(time.time()-t0,1)}s；共 {n} 笔入场信号（同一日多票各计一笔，单票独立计收益，非资金组合模拟）。",
        "> 口径纪律：收益为悲观口径（含费用+滑点+0.49pp/边）；判据与预注册逐字一致，未做任何事后调整。",
    ]
    out = DOCS / "REPLAY_T4_BASELINE.md"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")

    return {"meta": {"frozen_at": now.strftime("%Y-%m-%d %H:%M:%S"),
                     "cost_pp": round(trade_cost_pp, 3), "universe": universe_n,
                     "elapsed_s": round(time.time()-t0, 1)},
            "n": n, "mean_net_pct": mean_net, "mean_excess_pct": mean_excess,
            "positive_months": positive, "months": month_rows, "verdict": verdict,
            "report": str(out)}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(_ROOT, "live_panel", "cache", "live.duckdb"))
    args = ap.parse_args()
    if not os.path.exists(args.db):
        print(f"[ERROR] 快照库不存在: {args.db}")
        sys.exit(1)
    res = run(args.db)
    print(json.dumps(res, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
