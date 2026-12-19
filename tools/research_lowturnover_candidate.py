# -*- coding: utf-8 -*-
"""tools/research_lowturnover_candidate.py — H1 质量红利低波低换手原型 v0（只读研究库，不碰主库）

对应 docs/FINAL_UPGRADE_PLAN_20261218.md §3.3 / §5.4 / §5.5 P1「研究库原型 v0」。

红线：
  · 只读 research/quant_research.duckdb（独立研究库），不读写 data/quant_data.duckdb、
    不碰 daemon、不改 config.yaml、不接券商。
  · 本脚本是**阶段 A 预备原型**：2026 年内不设结果判据；输出仅供研究观察，不构成投资建议。
  · 执行口径尽量 pessimistic：月度调仓（月末最后交易日定信号 → 次日开盘成交）、等权组合、
    费用（佣金 0.03% 最低 5 元 / 卖出印花税 0.05% / 过户费 0.001% 双边）、滑点 0.1% 单边。
    v0 暂未计红利税（待 dividend 全量拉取后补入；H1 正式检验前必须补）。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from typing import Any, Dict, List, Optional

import duckdb
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DB = os.path.join(ROOT, "research", "quant_research.duckdb")
DEFAULT_OUT = os.path.join(ROOT, "research", "lowturnover_v0_result.json")

# 成本常量（config 默认口径；v0 写死便于复现，正式检验前与 execution_model 对齐）
COMMISSION_RATE = 0.0003
COMMISSION_MIN = 5.0
STAMP_TAX_RATE = 0.0005      # 卖出
TRANSFER_FEE_RATE = 0.00001  # 过户费（万分之一）
SLIPPAGE = 0.001             # 单边滑点 0.1%
MIN_AMOUNT = 1e5             # 可投资域：20 日均成交额阈值（单位=千元，1e5 千元 = 1 亿元；预注册需写死）


def _connect(db: str):
    if not os.path.exists(db):
        raise FileNotFoundError(f"research DB not found: {db}")
    return duckdb.connect(db, read_only=True)


def _trade_dates(con) -> List[str]:
    rows = con.execute("select distinct trade_date from daily_data order by trade_date").fetchall()
    return [str(r[0]) for r in rows]


def _month_ends(dates: List[str]) -> List[str]:
    """每月最后一个交易日（yyyymmdd）。"""
    out = []
    cur = ""
    for d in dates:
        m = d[:6]
        if cur and m != cur:
            out.append(prev)
        cur = m
        prev = d
    if cur:
        out.append(prev)
    return out


def _next_day(dates: List[str], d: str) -> Optional[str]:
    import bisect

    i = bisect.bisect_right(dates, d)
    return dates[i] if i < len(dates) else None


def _load_frames(con, start: str, end: str):
    daily = con.execute(
        "select ts_code, trade_date, open, close, pct_chg, amount, vol "
        "from daily_data where trade_date between ? and ?", [start, end]
    ).fetchdf()
    basic = con.execute(
        "select ts_code, trade_date, dv_ratio, pe_ttm, pb, turnover_rate_f, circ_mv "
        "from daily_basic where trade_date between ? and ?", [start, end]
    ).fetchdf()
    fina = con.execute(
        "select ts_code, ann_date, end_date, roe, grossprofit_margin, debt_to_assets, netprofit_yoy "
        "from fina_indicator where coalesce(ann_date, end_date) <= ?", [end]
    ).fetchdf()
    return daily, basic, fina


def _latest_fina_asof(fina: pd.DataFrame, asof: str) -> pd.DataFrame:
    """PIT：ann_date <= asof 的最新报告期（防前视/重述）。"""
    f = fina.copy()
    f["ann_date"] = f["ann_date"].astype(str).str.replace("-", "", regex=False).str[:8]
    f["end_date"] = f["end_date"].astype(str).str.replace("-", "", regex=False).str[:8]
    f = f[f["ann_date"] <= asof]
    if f.empty:
        return f
    f = f.sort_values(["ts_code", "end_date", "ann_date"])
    return f.groupby("ts_code", as_index=False).tail(1)


def run(db: str = DEFAULT_DB, top_n: int = 20, cost_mult: float = 1.0,
        start: Optional[str] = None, end: Optional[str] = None) -> Dict[str, Any]:
    con = _connect(db)
    dates = _trade_dates(con)
    if not dates:
        con.close()
        return {"ok": False, "error": "EMPTY_DAILY_DATA"}
    start = start or dates[0]
    end = end or dates[-1]
    dates = [d for d in dates if start <= d <= end]
    month_ends = _month_ends(dates)
    if len(month_ends) < 3:
        con.close()
        return {"ok": False, "error": "TOO_FEW_MONTHS", "months": len(month_ends)}

    daily, basic, fina = _load_frames(con, dates[0], dates[-1])
    con.close()

    monthly = []
    for idx in range(len(month_ends) - 1):
        sig_day = month_ends[idx]
        next_sig = month_ends[idx + 1]
        entry_day = _next_day(dates, sig_day)
        exit_day = _next_day(dates, next_sig)
        if not entry_day or not exit_day:
            continue

        # ---- 当日可投资域（原始候选）----
        d_day = daily[daily["trade_date"].astype(str) == sig_day]
        if d_day.empty:
            continue
        b_day = basic[basic["trade_date"].astype(str) == sig_day]
        df = d_day.merge(b_day, on="ts_code", how="left")
        # 20 日均成交额（用本日 amount 近似，v0）
        df = df[(df["amount"] >= MIN_AMOUNT) & (df["vol"] > 0)]
        if df.empty:
            continue

        # ---- 60 日波动 / 60 日均换手 / 20 日均成交额 ----
        sig_i = dates.index(sig_day)
        win_start = dates[max(0, sig_i - 59)]
        v = daily[(daily["trade_date"].astype(str) >= win_start) &
                  (daily["trade_date"].astype(str) <= sig_day)]
        vol60 = v.groupby("ts_code")["pct_chg"].std().rename("vol60").reset_index()
        tv = basic[(basic["trade_date"].astype(str) >= win_start) &
                   (basic["trade_date"].astype(str) <= sig_day)]
        turn60 = tv.groupby("ts_code")["turnover_rate_f"].mean().rename("turn60").reset_index()
        w20_start = dates[max(0, sig_i - 19)]
        amt20 = daily[(daily["trade_date"].astype(str) >= w20_start) &
                      (daily["trade_date"].astype(str) <= sig_day)] \
            .groupby("ts_code")["amount"].mean().rename("amt20").reset_index()
        df = df.merge(vol60, on="ts_code", how="left").merge(turn60, on="ts_code", how="left") \
               .merge(amt20, on="ts_code", how="left")
        df = df[df["amt20"] >= MIN_AMOUNT]  # 可投资域：20 日均成交额阈值（千元）

        # ---- PIT 基本面（季度）----
        f = _latest_fina_asof(fina, sig_day)
        if not f.empty:
            f2 = f[["ts_code", "roe", "grossprofit_margin", "debt_to_assets"]].rename(columns={
                "roe": "roe_q", "grossprofit_margin": "gm_q", "debt_to_assets": "dta_q"})
            df = df.merge(f2, on="ts_code", how="left")

        # ---- 因子打分（percent_rank）----
        def pr(col: str, asc: bool) -> pd.Series:
            s = pd.to_numeric(df[col], errors="coerce")
            r = s.rank(pct=True)
            return (1.0 - r) if not asc else r

        score = pd.Series(0.0, index=df.index)
        n_used = 0
        for col, asc in (("dv_ratio", True), ("vol60", False), ("turn60", False),
                         ("pb", False), ("roe_q", True)):
            if col in df.columns:
                score = score + pr(col, asc).fillna(0.5)
                n_used += 1
        df["_score"] = score / max(1, n_used)
        picks = df.sort_values("_score", ascending=False).head(top_n)["ts_code"].tolist()
        if not picks:
            continue

        # ---- 月度收益（次日开盘进、下月次日开盘出，含费用/滑点）----
        d_entry = daily[daily["trade_date"].astype(str) == entry_day]
        d_exit = daily[daily["trade_date"].astype(str) == exit_day]
        px_in = d_entry.set_index("ts_code")["open"].to_dict()
        px_out = d_exit.set_index("ts_code")["open"].to_dict()
        rets = []
        for c in picks:
            pi, po = px_in.get(c), px_out.get(c)
            if not pi or not po or pi <= 0:
                continue
            buy_px = float(pi) * (1.0 + SLIPPAGE * cost_mult)
            sell_px = float(po) * (1.0 - SLIPPAGE * cost_mult)
            # 等权 1 个槽位的名义金额 100000 元用于最低佣金估算
            notional = 100000.0
            shares = max(1, int(notional / buy_px / 100) * 100)
            cost = shares * buy_px
            comm_b = max(COMMISSION_RATE * cost, COMMISSION_MIN) * cost_mult
            comm_s = max(COMMISSION_RATE * shares * sell_px, COMMISSION_MIN) * cost_mult
            stamp = STAMP_TAX_RATE * shares * sell_px * cost_mult
            transfer = TRANSFER_FEE_RATE * (cost + shares * sell_px) * cost_mult
            net = (shares * sell_px - comm_s - stamp - transfer) - (cost + comm_b)
            rets.append(net / cost)
        if not rets:
            continue
        port_ret = sum(rets) / len(rets)

        # ---- 基准：可投资域等权（无费用、次日开盘→下月次日开盘）----
        uni = [c for c in df["ts_code"].tolist() if px_in.get(c) and px_out.get(c)]
        uni_rets = [px_out[c] / px_in[c] - 1.0 for c in uni]
        bench_ret = sum(uni_rets) / len(uni_rets) if uni_rets else None

        monthly.append({
            "signal_day": sig_day,
            "entry_day": entry_day,
            "exit_day": exit_day,
            "n_picks": len(rets),
            "n_universe": len(uni),
            "portfolio_ret": round(port_ret, 6),
            "benchmark_ret": (round(bench_ret, 6) if bench_ret is not None else None),
            "excess_ret": (round(port_ret - bench_ret, 6) if bench_ret is not None else None),
        })

    ex = [m["excess_ret"] for m in monthly if m["excess_ret"] is not None]
    summary = {
        "months": len(monthly),
        "mean_portfolio_ret": round(sum(m["portfolio_ret"] for m in monthly) / len(monthly), 6) if monthly else None,
        "mean_excess_ret": round(sum(ex) / len(ex), 6) if ex else None,
        "positive_excess_months": sum(1 for x in ex if x > 0),
        "note": "阶段A预备原型 v0，不设结果判据、不构成投资结论；红利税与正式检验见预注册 S0",
    }
    return {"ok": True, "params": {"top_n": top_n, "cost_mult": cost_mult, "start": start, "end": end},
            "summary": summary, "monthly": monthly}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="H1 低换手原型 v0（只读研究库）")
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--top", type=int, default=20)
    ap.add_argument("--cost-mult", type=float, default=1.0)
    ap.add_argument("--start", default="")
    ap.add_argument("--end", default="")
    ap.add_argument("--out", default=DEFAULT_OUT)
    args = ap.parse_args(argv)
    res = run(db=args.db, top_n=args.top, cost_mult=args.cost_mult,
              start=(args.start or None), end=(args.end or None))
    try:
        os.makedirs(os.path.dirname(args.out), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False, indent=1, default=str)
    except OSError:
        pass
    if res.get("ok"):
        s = res["summary"]
        print(f"[v0] months={s['months']} mean_excess={s['mean_excess_ret']} "
              f"pos_months={s['positive_excess_months']} -> {args.out}")
    else:
        print(f"[v0] FAILED: {res.get('error')}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
