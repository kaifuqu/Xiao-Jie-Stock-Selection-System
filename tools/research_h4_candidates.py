# -*- coding: utf-8 -*-
"""tools/research_h4_candidates.py — H4a 多因子等权 / H4b 指数动量轮动 预备原型 v0（只读研究库）

对应 docs/FINAL_UPGRADE_PLAN_20261218.md §5.4 H4a/H4b（Plan B，不计入主假设数，与 H1–H3 分开计数）。
红线：只读 research/quant_research.duckdb；不写主库/daemon/config、不接券商；**预备原型 v0，未预注册，不构成结论**。

H4a（截面多因子等权）：
  · 月度调仓（月末最后交易日信号 → 次日开盘买入 → 下月次日开盘卖出），等权 top_n；
  · 因子（截面 percentile rank，等权）：质量 roe（PIT `ann_date<=asof` 最新报告期）、
    价值 pb 与 pe_ttm（低者优）、中期动量 120 交易日涨幅（高者优）、低波 60 日 pct_chg 标准差（低者优）；
  · 可投资域：信号日 20 日均成交额 ≥ 1 亿元（千元口径 1e5）、非 ST（namechange PIT）、有开盘价；
  · 费用：佣金 0.03%（最低 5 元）/ 卖出印花税 0.05% / 过户费 0.001% / 单边滑点 0.1%（2× 成本可测）。
H4b（指数动量轮动）：
  · 候选 000300.SH / 000905.SH / 000852.SH / 000922.CSI（index_daily，5 年）；
  · 月末用过去 120 交易日涨幅选最强 1 个（动量 ≤0 则空仓/现金），次日开盘至下月次日开盘；
  · 费用：单边滑点 0.1% + 佣金 0.03%×2（无印花税）；对照 = 4 指数等权。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Dict, List, Optional

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import duckdb  # noqa: E402
import pandas as pd  # noqa: E402

from tools import research_lowturnover_candidate as h1  # noqa: E402

DEFAULT_DB = os.path.join(ROOT, "research", "quant_research.duckdb")
OUT_H4A = os.path.join(ROOT, "research", "h4a_v0_result.json")
OUT_H4B = os.path.join(ROOT, "research", "h4b_v0_result.json")
IDX_CODES = ("000300.SH", "000905.SH", "000852.SH", "000922.CSI")


def _nd(v) -> str:
    return str(v or "").replace("-", "")[:8]


def _stats_block(monthly: List[Dict[str, Any]], key: str = "excess_ret") -> Dict[str, Any]:
    s = h1._stats(monthly)
    ex = [m[key] for m in monthly if m.get(key) is not None]
    s["block_bootstrap"] = h1._block_bootstrap_ci(ex)
    s["note"] = "Plan B 预备原型 v0（未预注册、无结果判据、不构成投资结论）"
    return s


def run_h4a(db: str = DEFAULT_DB, top_n: int = 20, cost_mult: float = 1.0) -> Dict[str, Any]:
    con = duckdb.connect(db, read_only=True)
    daily = con.execute(
        "select ts_code, trade_date, open, close, pct_chg, amount, vol from daily_data"
    ).fetchdf()
    daily["trade_date"] = daily["trade_date"].map(_nd)
    basic = con.execute(
        "select ts_code, trade_date, pb, pe_ttm from daily_basic"
    ).fetchdf()
    basic["trade_date"] = basic["trade_date"].map(_nd)
    fina = con.execute(
        "select ts_code, ann_date, end_date, roe from fina_indicator"
    ).fetchdf()
    fina["ann_date"] = fina["ann_date"].map(_nd)
    fina["end_date"] = fina["end_date"].map(_nd)
    nc = con.execute("select ts_code, name, start_date, end_date from namechange").fetchdf()
    nc["start_date"] = nc["start_date"].map(_nd)
    nc["end_date"] = nc["end_date"].map(_nd)
    sus = con.execute("select ts_code, trade_date from suspend_d").fetchdf()
    con.close()
    sus["trade_date"] = sus["trade_date"].map(_nd)
    sus_set = set(zip(sus["ts_code"].astype(str), sus["trade_date"].astype(str)))

    dates = sorted(daily["trade_date"].unique().tolist())
    month_ends = h1._month_ends(dates)

    close_p = daily.pivot_table(index="trade_date", columns="ts_code", values="close", aggfunc="last").sort_index()
    open_p = daily.pivot_table(index="trade_date", columns="ts_code", values="open", aggfunc="last").sort_index()
    pct_p = daily.pivot_table(index="trade_date", columns="ts_code", values="pct_chg", aggfunc="last").sort_index()
    amt_p = daily.pivot_table(index="trade_date", columns="ts_code", values="amount", aggfunc="last").sort_index()
    vol_p = daily.pivot_table(index="trade_date", columns="ts_code", values="vol", aggfunc="last").sort_index()
    pb_p = basic.pivot_table(index="trade_date", columns="ts_code", values="pb", aggfunc="last").sort_index()
    pe_p = basic.pivot_table(index="trade_date", columns="ts_code", values="pe_ttm", aggfunc="last").sort_index()

    monthly: List[Dict[str, Any]] = []
    for idx in range(len(month_ends) - 1):
        sig = month_ends[idx]
        entry = h1._next_day(dates, sig)
        exit_ = h1._next_day(dates, month_ends[idx + 1])
        if not entry or not exit_ or sig not in open_p.index or entry not in open_p.index or exit_ not in open_p.index:
            continue
        i = dates.index(sig)
        if i < 120:
            continue  # 需要 120 日动量
        w20 = dates[max(0, i - 19)]
        amt20 = amt_p.loc[w20:sig].mean()
        st_set = h1._st_set_asof(nc, sig)

        # 因子 1：质量 roe（PIT 最新报告期）
        f = fina[fina["ann_date"] <= sig]
        roe = pd.Series(dtype=float)
        if not f.empty:
            f = f.sort_values(["ts_code", "end_date", "ann_date"]).groupby("ts_code", as_index=False).tail(1)
            roe = pd.to_numeric(f.set_index("ts_code")["roe"], errors="coerce")

        # 因子 2§3：价值（低 pb、低 pe 好）
        pb_s = pd.to_numeric(pb_p.loc[sig], errors="coerce")
        pe_s = pd.to_numeric(pe_p.loc[sig], errors="coerce")
        # 因子 4：120 日动量
        mom = close_p.loc[sig] / close_p.iloc[i - 120] - 1.0
        # 因子 5：60 日低波（std pct，低好）
        vol60 = pct_p.loc[dates[max(0, i - 59)]:sig].std()

        base = pd.DataFrame({
            "close": close_p.loc[sig], "open_e": open_p.loc[entry], "open_x": open_p.loc[exit_],
            "amt20": amt20, "vol": vol_p.loc[sig], "pb": pb_s, "pe": pe_s,
            "mom120": mom, "vol60": vol60, "roe": roe,
        })
        base = base[(base["amt20"] >= h1.MIN_AMOUNT) & (base["vol"].fillna(0) > 0)
                    & (~base.index.isin(st_set))]
        base = base[base["open_e"].notna() & base["open_x"].notna()]
        if base.empty:
            continue

        def prk(s: pd.Series, asc: bool) -> pd.Series:
            r = pd.to_numeric(s, errors="coerce").rank(pct=True)
            return r if asc else (1.0 - r)

        score = (prk(base["roe"], True).fillna(0.5) + prk(base["pb"], False).fillna(0.5)
                 + prk(base["pe"], False).fillna(0.5) + prk(base["mom120"], True).fillna(0.5)
                 + prk(base["vol60"], False).fillna(0.5)) / 5.0
        base["_score"] = score

        picks = []
        for c in base.sort_values("_score", ascending=False).index.tolist():
            if len(picks) >= top_n:
                break
            if (c, entry) in sus_set:
                continue
            # 一字涨停买不到（用前一交易日 close 近似 pre_close）
            try:
                pc = float(base.loc[c, "close"])
                op = float(base.loc[c, "open_e"])
            except Exception:  # noqa: BLE001
                continue
            if pc > 0 and op >= h1._limit_px(pc, h1._limit_pct(c, False), True) - 1e-6:
                continue
            picks.append(c)
        if not picks:
            continue

        rets = []
        for c in picks:
            pi = float(base.loc[c, "open_e"])
            po = float(base.loc[c, "open_x"])
            if pi <= 0 or po <= 0:
                continue
            buy = pi * (1.0 + h1.SLIPPAGE * cost_mult)
            sell = po * (1.0 - h1.SLIPPAGE * cost_mult)
            shares = max(1, int(100000.0 / buy / 100) * 100)
            cost = shares * buy
            cb = max(h1.COMMISSION_RATE * cost, h1.COMMISSION_MIN) * cost_mult
            cs = max(h1.COMMISSION_RATE * shares * sell, h1.COMMISSION_MIN) * cost_mult
            stamp = h1.STAMP_TAX_RATE * shares * sell * cost_mult
            tf = h1.TRANSFER_FEE_RATE * (cost + shares * sell) * cost_mult
            rets.append((shares * sell - cs - stamp - tf - cost - cb) / cost)
        if not rets:
            continue
        port = sum(rets) / len(rets)
        b_rets = (base["open_x"] / base["open_e"] - 1.0).dropna()
        bench = float(b_rets.mean()) if len(b_rets) else None
        monthly.append({
            "signal_day": sig, "entry_day": entry, "exit_day": exit_,
            "n_picks": len(rets), "n_universe": int(len(base)),
            "portfolio_ret": round(port, 6),
            "benchmark_ret": (round(bench, 6) if bench is not None else None),
            "excess_ret": (round(port - bench, 6) if bench is not None else None),
        })

    ex = [m["excess_ret"] for m in monthly if m["excess_ret"] is not None]
    s = _stats_block(monthly)
    return {"ok": True, "variant": "H4a_multifactor",
            "params": {"top_n": top_n, "cost_mult": cost_mult,
                       "factors": ["roe", "pb", "pe_ttm", "mom120", "vol60"]},
            "summary": s,
            "summary_is": h1._stats([m for m in monthly if m["signal_day"] <= h1.WF_IS_END]),
            "summary_oos": h1._stats([m for m in monthly if m["signal_day"] > h1.WF_IS_END]),
            "block_bootstrap": h1._block_bootstrap_ci(ex),
            "monthly": monthly}


def run_h4b(db: str = DEFAULT_DB, cost_mult: float = 1.0) -> Dict[str, Any]:
    con = duckdb.connect(db, read_only=True)
    idx = con.execute(
        "select ts_code, trade_date, open, close from index_daily where ts_code in "
        "(?,?,?,?)", list(IDX_CODES)
    ).fetchdf()
    con.close()
    idx["trade_date"] = idx["trade_date"].map(_nd)
    close_p = idx.pivot_table(index="trade_date", columns="ts_code", values="close", aggfunc="last").sort_index()
    open_p = idx.pivot_table(index="trade_date", columns="ts_code", values="open", aggfunc="last").sort_index()
    dates = sorted(close_p.index.tolist())
    month_ends = h1._month_ends(dates)

    monthly: List[Dict[str, Any]] = []
    picks_count: Dict[str, int] = {}
    for j in range(len(month_ends) - 1):
        sig = month_ends[j]
        entry = h1._next_day(dates, sig)
        exit_ = h1._next_day(dates, month_ends[j + 1])
        if not entry or not exit_:
            continue
        i = dates.index(sig)
        if i < 120 or sig not in open_p.index or entry not in open_p.index or exit_ not in open_p.index:
            continue
        mom = close_p.loc[sig] / close_p.iloc[i - 120] - 1.0
        mom = pd.to_numeric(mom, errors="coerce").dropna()
        if mom.empty:
            continue
        best = str(mom.idxmax())
        best_mom = float(mom.max())
        if best_mom <= 0:
            port = 0.0
            chosen = "CASH"
        else:
            op_e = float(open_p.loc[entry, best])
            op_x = float(open_p.loc[exit_, best])
            buy = op_e * (1.0 + h1.SLIPPAGE * cost_mult)
            sell = op_x * (1.0 - h1.SLIPPAGE * cost_mult)
            cost = h1.COMMISSION_RATE * 2.0 * cost_mult
            port = (sell / buy - 1.0) - cost
            chosen = best
            picks_count[best] = picks_count.get(best, 0) + 1
        br = (open_p.loc[exit_] / open_p.loc[entry] - 1.0).dropna()
        bench = float(br.mean()) if len(br) else None
        monthly.append({
            "signal_day": sig, "entry_day": entry, "exit_day": exit_, "pick": chosen,
            "pick_mom120": round(best_mom, 4),
            "portfolio_ret": round(port, 6),
            "benchmark_ret": (round(bench, 6) if bench is not None else None),
            "excess_ret": (round(port - bench, 6) if bench is not None else None),
        })
    ex = [m["excess_ret"] for m in monthly if m["excess_ret"] is not None]
    return {"ok": True, "variant": "H4b_index_momentum",
            "params": {"indices": list(IDX_CODES), "lookback_days": 120, "cost_mult": cost_mult},
            "summary": _stats_block(monthly),
            "summary_is": h1._stats([m for m in monthly if m["signal_day"] <= h1.WF_IS_END]),
            "summary_oos": h1._stats([m for m in monthly if m["signal_day"] > h1.WF_IS_END]),
            "block_bootstrap": h1._block_bootstrap_ci(ex),
            "picks_count": picks_count, "monthly": monthly}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="H4a 多因子等权 / H4b 指数动量轮动 预备原型 v0")
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--variant", choices=("h4a", "h4b", "both"), default="both")
    ap.add_argument("--top", type=int, default=20)
    ap.add_argument("--cost-mult", type=float, default=1.0)
    ap.add_argument("--out-h4a", default=OUT_H4A)
    ap.add_argument("--out-h4b", default=OUT_H4B)
    args = ap.parse_args(argv)
    rc = 0
    if args.variant in ("h4a", "both"):
        res = run_h4a(db=args.db, top_n=args.top, cost_mult=args.cost_mult)
        try:
            with open(args.out_h4a, "w", encoding="utf-8") as f:
                json.dump(res, f, ensure_ascii=False, indent=1, default=str)
        except OSError:
            pass
        s = res["summary"]
        print(f"[h4a-v0] months={s.get('months')} mean_excess={s.get('mean_excess_ret')} "
              f"pos={s.get('positive_excess_months')} p={s.get('p_value_one_sided')} "
              f"ci_low={res['block_bootstrap'].get('lower_95_one_sided')} -> {args.out_h4a}")
    if args.variant in ("h4b", "both"):
        res = run_h4b(db=args.db, cost_mult=args.cost_mult)
        try:
            with open(args.out_h4b, "w", encoding="utf-8") as f:
                json.dump(res, f, ensure_ascii=False, indent=1, default=str)
        except OSError:
            pass
        s = res["summary"]
        print(f"[h4b-v0] months={s.get('months')} mean_excess={s.get('mean_excess_ret')} "
              f"pos={s.get('positive_excess_months')} p={s.get('p_value_one_sided')} "
              f"ci_low={res['block_bootstrap'].get('lower_95_one_sided')} -> {args.out_h4b}")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
