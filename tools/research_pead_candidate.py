# -*- coding: utf-8 -*-
"""tools/research_pead_candidate.py — H2 业绩超预期（PEAD）预备原型 v0（只读研究库）

对应 docs/FINAL_UPGRADE_PLAN_20261218.md §5.4 H2 / §3.3。

数据：research/quant_research.duckdb 的 forecast / express / fina_indicator（5 年）+ daily_data。
思路（v0 简化）：
  · 每月最后一个交易日为信号日；取信号日前 45 个自然日内公告的「正向业绩超预期」事件：
    业绩预告 type ∈ (预增,略增,扭亏,续盈) 且 p_change_min ≥ 30 或扭亏；
    业绩快报 n_income/yoy_net_profit − 1 ≥ 30%（上年同期正）；
    财务指标 netprofit_yoy ≥ 30。
  · 按最新公告强度取前 top_n，次日开盘买入、下月次日开盘卖出（等权，费用/滑点同行）。
  · 基准：当日可投资域（20 日均成交额 ≥ 1 亿元，剔 ST）等权（开盘→开盘、无费用）。

红线：只读研究库；不写主库 / 不碰 daemon / config、不接券商；**预备原型 v0，未预注册，不构成结论**。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from typing import Any, Dict, List, Optional

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import duckdb  # noqa: E402
import pandas as pd  # noqa: E402

from tools import research_lowturnover_candidate as h1  # noqa: E402

DEFAULT_DB = os.path.join(ROOT, "research", "quant_research.duckdb")
DEFAULT_OUT = os.path.join(ROOT, "research", "pead_v0_result.json")
LOOKBACK_CAL_DAYS = 45


def _nd(v) -> str:
    return str(v or "").replace("-", "")[:8]


def _date(v):
    s = _nd(v)
    try:
        return datetime.strptime(s, "%Y%m%d").date()
    except ValueError:
        return None


def _surprise_map(con, sig_day: str) -> Dict[str, float]:
    """信号日前 45 自然日内的正向业绩超预期事件 → {ts_code: strength}。"""
    sig = _date(sig_day)
    if sig is None:
        return {}
    lo = sig.toordinal() - LOOKBACK_CAL_DAYS
    lo8 = datetime.fromordinal(lo).strftime("%Y%m%d")

    out: Dict[str, float] = {}

    def put(code: str, strength: float):
        if not code:
            return
        c = str(code).strip()
        if c and (c not in out or strength > out[c]):
            out[c] = float(strength)

    # 预告
    for ts, d8, typ, pmin, pmax, nmin in con.execute(
        "select ts_code, ann_date, type, p_change_min, p_change_max, net_profit_min "
        "from forecast where ann_date between ? and ?", [lo8, sig_day]
    ).fetchall():
        t = str(typ or "")
        if t not in ("预增", "略增", "扭亏", "续盈"):
            continue
        try:
            p = float(pmin if pmin is not None else (pmax if pmax is not None else 0.0))
        except (TypeError, ValueError):
            p = 0.0
        if t == "扭亏":
            try:
                n = float(nmin or 0.0)
            except (TypeError, ValueError):
                n = 0.0
            if n > 0:
                put(ts, max(30.0, p))
        elif p >= 30.0:
            put(ts, p)

    # 快报：n_income / yoy_net_profit − 1（上年同期净利润）
    for ts, d8, ni, yoy in con.execute(
        "select ts_code, ann_date, n_income, yoy_net_profit from express "
        "where ann_date between ? and ?", [lo8, sig_day]
    ).fetchall():
        try:
            ni_f, y_f = float(ni), float(yoy)
        except (TypeError, ValueError):
            continue
        if y_f > 0:
            g = (ni_f / y_f - 1.0) * 100.0
            if g >= 30.0:
                put(ts, g)

    # 财务指标：netprofit_yoy
    for ts, d8, yoy in con.execute(
        "select ts_code, ann_date, netprofit_yoy from fina_indicator "
        "where ann_date between ? and ? and netprofit_yoy is not null", [lo8, sig_day]
    ).fetchall():
        try:
            g = float(yoy)
        except (TypeError, ValueError):
            continue
        if g >= 30.0:
            put(ts, g)

    return out


def run(db: str = DEFAULT_DB, top_n: int = 20, cost_mult: float = 1.0,
        start: Optional[str] = None, end: Optional[str] = None) -> Dict[str, Any]:
    con = duckdb.connect(db, read_only=True)
    dates = [_nd(r[0]) for r in con.execute(
        "select distinct trade_date from daily_data order by trade_date").fetchall()]
    if not dates:
        con.close()
        return {"ok": False, "error": "EMPTY_DAILY_DATA"}
    start = _nd(start or dates[0])
    end = _nd(end or dates[-1])
    dates = [d for d in dates if start <= d <= end]
    month_ends = h1._month_ends(dates)

    daily = con.execute(
        "select ts_code, trade_date, open, close, pre_close, pct_chg, amount, vol "
        "from daily_data where trade_date between ? and ?", [dates[0], dates[-1]]
    ).fetchdf()
    daily["trade_date"] = daily["trade_date"].map(_nd)
    nc = con.execute("select ts_code, name, start_date, end_date from namechange").fetchdf()
    for c in ("start_date", "end_date"):
        nc[c] = nc[c].map(_nd)
    con.close()
    con_ev = duckdb.connect(db, read_only=True)

    monthly: List[Dict[str, Any]] = []
    for idx in range(len(month_ends) - 1):
        sig_day = month_ends[idx]
        entry_day = h1._next_day(dates, sig_day)
        exit_day = h1._next_day(dates, month_ends[idx + 1])
        if not entry_day or not exit_day:
            continue

        surprises = _surprise_map(con_ev, sig_day)
        if not surprises:
            continue

        d_day = daily[daily["trade_date"] == sig_day]
        if d_day.empty:
            continue
        st_set = h1._st_set_asof(nc, sig_day)
        uni = d_day[(~d_day["ts_code"].isin(st_set)) & (d_day["vol"] > 0) & (d_day["amount"] >= h1.MIN_AMOUNT)]
        if uni.empty:
            continue

        # 20 日均成交额过滤（近 20 交易日）
        sig_i = dates.index(sig_day)
        w20 = dates[max(0, sig_i - 19)]
        amt20 = daily[(daily["trade_date"] >= w20) & (daily["trade_date"] <= sig_day)] \
            .groupby("ts_code")["amount"].mean().rename("amt20").reset_index()
        uni = uni.merge(amt20, on="ts_code", how="left")
        uni = uni[uni["amt20"] >= h1.MIN_AMOUNT]
        if uni.empty:
            continue

        uni["_str"] = uni["ts_code"].map(lambda c: surprises.get(str(c), 0.0))
        cand = uni[uni["_str"] > 0].sort_values(["_str", "ts_code"], ascending=[False, True])
        if cand.empty:
            continue

        sus = con.execute("select ts_code, trade_date from suspend_d").fetchdf() if False else None
        # 入场可交易性：直接取当日行 open / pre_close（限制一字涨停）
        d_entry = daily[daily["trade_date"] == entry_day].set_index("ts_code")
        d_exit = daily[daily["trade_date"] == exit_day].set_index("ts_code")
        picks = []
        for c in cand["ts_code"].tolist():
            if len(picks) >= top_n:
                break
            if c not in d_entry.index or c not in d_exit.index:
                continue
            row = d_entry.loc[c]
            if isinstance(row, pd.DataFrame):
                row = row.iloc[0]
            try:
                pi = float(row.get("open") or 0.0)
                pc = float(row.get("pre_close") or 0.0)
            except (TypeError, ValueError):
                continue
            if pi <= 0 or pc <= 0:
                continue
            if pi >= h1._limit_px(pc, h1._limit_pct(c, c in st_set), True) - 1e-6:
                continue
            picks.append(c)
        if not picks:
            continue

        rets = []
        for c in picks:
            r_in = d_entry.loc[c]
            r_in = r_in.iloc[0] if isinstance(r_in, pd.DataFrame) else r_in
            r_out = d_exit.loc[c]
            r_out = r_out.iloc[0] if isinstance(r_out, pd.DataFrame) else r_out
            op_i = float(r_in.get("open") or 0.0)
            op_o = float(r_out.get("open") or 0.0)
            if op_i <= 0 or op_o <= 0:
                continue
            buy_px = op_i * (1.0 + h1.SLIPPAGE * cost_mult)
            sell_px = op_o * (1.0 - h1.SLIPPAGE * cost_mult)
            shares = max(1, int(100000.0 / buy_px / 100) * 100)
            cost = shares * buy_px
            comm_b = max(h1.COMMISSION_RATE * cost, h1.COMMISSION_MIN) * cost_mult
            comm_s = max(h1.COMMISSION_RATE * shares * sell_px, h1.COMMISSION_MIN) * cost_mult
            stamp = h1.STAMP_TAX_RATE * shares * sell_px * cost_mult
            transfer = h1.TRANSFER_FEE_RATE * (cost + shares * sell_px) * cost_mult
            net = (shares * sell_px - comm_s - stamp - transfer) - (cost + comm_b)
            rets.append(net / cost)
        if not rets:
            continue
        port_ret = sum(rets) / len(rets)

        # 基准：可投资域等权（同过滤；无费用）
        bench_rets = []
        for c in uni["ts_code"].tolist():
            if c not in d_entry.index or c not in d_exit.index:
                continue
            r_in = d_entry.loc[c]
            r_in = r_in.iloc[0] if isinstance(r_in, pd.DataFrame) else r_in
            r_out = d_exit.loc[c]
            r_out = r_out.iloc[0] if isinstance(r_out, pd.DataFrame) else r_out
            op_i = float(r_in.get("open") or 0.0)
            op_o = float(r_out.get("open") or 0.0)
            if op_i > 0 and op_o > 0:
                bench_rets.append(op_o / op_i - 1.0)
        bench_ret = sum(bench_rets) / len(bench_rets) if bench_rets else None

        monthly.append({
            "signal_day": sig_day, "entry_day": entry_day, "exit_day": exit_day,
            "n_candidates": int(len(cand)), "n_picks": len(rets), "n_universe": len(bench_rets),
            "portfolio_ret": round(port_ret, 6),
            "benchmark_ret": (round(bench_ret, 6) if bench_ret is not None else None),
            "excess_ret": (round(port_ret - bench_ret, 6) if bench_ret is not None else None),
        })

    ex = [m["excess_ret"] for m in monthly if m["excess_ret"] is not None]
    summary = h1._stats(monthly)
    summary["note"] = "H2 PEAD 预备原型 v0（未预注册、无结果判据、不构成投资结论）"
    is_end = h1.WF_IS_END
    return {
        "ok": True,
        "params": {"top_n": top_n, "cost_mult": cost_mult, "start": start, "end": end,
                   "lookback_cal_days": LOOKBACK_CAL_DAYS},
        "summary": summary,
        "summary_is": h1._stats([m for m in monthly if m["signal_day"] <= is_end]),
        "summary_oos": h1._stats([m for m in monthly if m["signal_day"] > is_end]),
        "block_bootstrap": h1._block_bootstrap_ci(ex),
        "monthly": monthly,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="H2 业绩超预期 PEAD 预备原型 v0（只读研究库）")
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
        print(f"[pead-v0] months={s.get('months')} mean_excess={s.get('mean_excess_ret')} "
              f"pos={s.get('positive_excess_months')} p={s.get('p_value_one_sided')} "
              f"ci_low={res['block_bootstrap'].get('lower_95_one_sided')} "
              f"oos={res['summary_oos'].get('mean_excess_ret')} -> {args.out}")
    else:
        print(f"[pead-v0] FAILED: {res.get('error')}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
