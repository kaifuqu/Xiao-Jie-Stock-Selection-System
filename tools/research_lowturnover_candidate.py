# -*- coding: utf-8 -*-
"""tools/research_lowturnover_candidate.py — H1 质量红利低波低换手原型 v1（只读研究库，不碰主库）

对应 docs/FINAL_UPGRADE_PLAN_20261218.md §3.3 / §5.4 / §5.5 P1「研究库原型」。

v1 相比 v0 补齐（正式检验口径，仍属阶段 A 预备研究）：
  · ST 过滤：namechange 历史名称按信号日 PIT 判定（ST/*ST/退 → 剔除）
  · 可交易性：停牌剔除；入场日一字涨停买不到 → 跳过顺延下一候选；出场日跌停/停牌卖不出 → 顺延至可卖日
  · 红利税：持有期内除权除息（ex_date）按差股息率档（≤30 自然日 20%，≤365 日 10%）补扣
  · 口径：月度调仓（月末最后交易日信号 → 次日开盘成交）、等权 top_n、20 日均成交额 ≥ 1 亿元
  · 统计：block bootstrap 单侧 95% 下界、单侧 p 值、DSR（deflated Sharpe，含 N 次试验）、BH-FDR/Holm
  · walk-forward：样本内（≤2024-12-31）/ 样本外（≥2025-01-01）分段报告
  · 所有输出仍为阶段 A 预备结果：**不设结果判据、不构成投资结论、不上真钱**

红线：只读 research/quant_research.duckdb；不写主库、不碰 daemon、不改 config.yaml、不接券商。
"""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import sys
from datetime import datetime
from typing import Any, Dict, List, Optional

import duckdb
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DB = os.path.join(ROOT, "research", "quant_research.duckdb")
DEFAULT_OUT = os.path.join(ROOT, "research", "lowturnover_v1_result.json")

# 成本常量（config 默认口径；写死便于复现，正式检验前与 execution_model 对齐）
COMMISSION_RATE = 0.0003
COMMISSION_MIN = 5.0
STAMP_TAX_RATE = 0.0005      # 卖出
TRANSFER_FEE_RATE = 0.00001  # 过户费（万分之一）
SLIPPAGE = 0.001             # 单边滑点 0.1%
MIN_AMOUNT = 1e5             # 可投资域：20 日均成交额阈值（千元；1e5 千元 = 1 亿元）
DIV_TAX_NEAR = 0.20          # 持股 <= 30 自然日 20%
DIV_TAX_FAR = 0.10           # 30 < 持股 <= 365 自然日 10%
WF_IS_END = "20241231"       # walk-forward 样本内截止日（样本外 = > 该日）
TRIAL_N = 1                  # 本假设（H1）试验次数（trial log 当前 1 次）


def _connect(db: str):
    if not os.path.exists(db):
        raise FileNotFoundError(f"research DB not found: {db}")
    return duckdb.connect(db, read_only=True)


def _norm_date(s) -> str:
    return str(s or "").replace("-", "")[:8]


def _trade_dates(con) -> List[str]:
    rows = con.execute("select distinct trade_date from daily_data order by trade_date").fetchall()
    return [_norm_date(r[0]) for r in rows]


def _month_ends(dates: List[str]) -> List[str]:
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
        "select ts_code, trade_date, open, high, low, close, pre_close, pct_chg, amount, vol "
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
    nc = con.execute("select ts_code, name, start_date, end_date from namechange").fetchdf()
    sus = con.execute("select ts_code, trade_date from suspend_d").fetchdf()
    div = con.execute(
        "select ts_code, ex_date, cash_div_tax from dividend "
        "where div_proc = '实施' and ex_date is not null"
    ).fetchdf()
    for f in (daily, basic, fina, nc, sus, div):
        for c in f.columns:
            if c in ("trade_date", "ann_date", "end_date", "start_date", "ex_date"):
                f[c] = f[c].map(_norm_date)
    return daily, basic, fina, nc, sus, div


def _latest_fina_asof(fina: pd.DataFrame, asof: str) -> pd.DataFrame:
    """PIT：ann_date <= asof 的最新报告期（防前视/重述）。"""
    f = fina[fina["ann_date"] <= asof]
    if f.empty:
        return f
    f = f.sort_values(["ts_code", "end_date", "ann_date"])
    return f.groupby("ts_code", as_index=False).tail(1)


def _st_set_asof(nc: pd.DataFrame, asof: str) -> set:
    """PIT：截至 asof 当日名称含 ST / *ST / 退 的股票集合（namechange 历史名）。"""
    out = set()
    if nc.empty:
        return out
    for ts, name, sd, ed in zip(nc["ts_code"], nc["name"], nc["start_date"], nc["end_date"]):
        sd = str(sd or "")
        ed = str(ed or "") if (ed and str(ed) != "nan") else ""
        if sd and sd > asof:
            continue
        if ed and ed < asof:
            continue
        nm = str(name or "").upper()
        if "ST" in nm or "退" in nm:
            out.add(str(ts))
    return out


def _limit_pct(ts_code: str, is_st: bool) -> float:
    c = str(ts_code or "")
    if is_st:
        return 5.0
    if c.startswith(("300", "301", "688")):
        return 20.0
    if c.startswith(("8", "4", "9")):
        return 30.0
    return 10.0


def _limit_px(pre_close: float, pct: float, up: bool = True) -> float:
    if pre_close <= 0:
        return float("inf") if up else 0.0
    raw = pre_close * (1.0 + pct / 100.0 if up else 1.0 - pct / 100.0)
    return math.floor(raw * 100 + 0.5) / 100.0


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_inv(p: float) -> float:
    """标准正态分位（Acklam 近似，够用）。"""
    if p <= 0 or p >= 1:
        return 0.0
    a = [-3.969683028665376e+01, 2.209460984245205e+02, -2.759285104469687e+02,
         1.383577518672690e+02, -3.066479806614716e+01, 2.506628277459239e+00]
    b = [-5.447609879822406e+01, 1.615858368580409e+02, -1.556989798598866e+02,
         6.680131188771972e+01, -1.328068155288572e+01]
    c = [-7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e+00,
         -2.549732539343734e+00, 4.374664141464968e+00, 2.938163982698783e+00]
    d = [7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e+00,
         3.754408661907416e+00]
    pl, ph = 0.02425, 1 - 0.02425
    if p < pl:
        q = math.sqrt(-2 * math.log(p))
        return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / \
               ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1)
    if p > ph:
        q = math.sqrt(-2 * math.log(1 - p))
        return -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / \
                ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1)
    q = p - 0.5
    r = q * q
    return (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q / \
           (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1)


def _block_bootstrap_ci(x: List[float], block_len: int = 3, n_boot: int = 5000,
                        seed: int = 42) -> Dict[str, Any]:
    """移动块 bootstrap：mean(x) 的单侧 95% 下界（5% 分位）与双侧 95% CI。"""
    n = len(x)
    if n < 3:
        return {"ok": False, "reason": "TOO_FEW_MONTHS"}
    rng = random.Random(seed)
    means = []
    for _ in range(n_boot):
        s = 0.0
        cnt = 0
        while cnt < n:
            start = rng.randrange(n)
            for j in range(block_len):
                if cnt >= n:
                    break
                s += x[(start + j) % n]
                cnt += 1
        means.append(s / n)
    means.sort()
    return {
        "ok": True, "n_months": n, "block_len": block_len, "n_boot": n_boot,
        "mean": round(sum(x) / n, 6),
        "ci_95_two_sided": [round(means[int(0.025 * n_boot)], 6), round(means[int(0.975 * n_boot) - 1], 6)],
        "lower_95_one_sided": round(means[int(0.05 * n_boot)], 6),
    }


def _one_sided_p(x: List[float]) -> Optional[float]:
    """H0: mean<=0 的单侧 p 值（正态近似）。"""
    n = len(x)
    if n < 3:
        return None
    m = sum(x) / n
    var = sum((v - m) ** 2 for v in x) / (n - 1)
    if var <= 0:
        return 0.0 if m > 0 else 1.0
    t = m / math.sqrt(var / n)
    return round(1.0 - _norm_cdf(t), 6)


def _deflated_sharpe(x: List[float], n_trials: int = 1) -> Optional[float]:
    """DSR（deflated Sharpe）近似：月度超额 Sharpe，按 N 次试验期望最大值扣减。"""
    n = len(x)
    if n < 3:
        return None
    m = sum(x) / n
    var = sum((v - m) ** 2 for v in x) / (n - 1)
    if var <= 0:
        return None
    sr = m / math.sqrt(var)
    gamma = 0.5772156649
    if n_trials and n_trials > 1:
        emc = (1 - gamma) * _norm_inv(1 - 1.0 / n_trials) + gamma * _norm_inv(1 - 1.0 / (n_trials * math.e))
    else:
        emc = 0.0
    z = (sr - emc / math.sqrt(n)) * math.sqrt(n - 1)
    return round(_norm_cdf(z), 6)


def _holm_fdr(pvals: Dict[str, Optional[float]]) -> Dict[str, Any]:
    """假设族多重检验：Holm 与 BH-FDR（小规模精确）。"""
    items = [(k, v) for k, v in pvals.items() if v is not None]
    m = len(items)
    if m == 0:
        return {"holm": {}, "fdr": {}, "n": 0}
    items.sort(key=lambda kv: kv[1])
    holm = {}
    prev = 0.0
    for i, (k, p) in enumerate(items):
        adj = min(1.0, max(prev, (m - i) * p))
        prev = adj
        holm[k] = round(adj, 6)
    fdr = {}
    prev = 1.0
    for i in range(m - 1, -1, -1):
        k, p = items[i]
        adj = min(prev, p * m / (i + 1))
        prev = adj
        fdr[k] = round(min(1.0, adj), 6)
    return {"holm": holm, "fdr": fdr, "n": m}


def _stats(monthly: List[Dict[str, Any]]) -> Dict[str, Any]:
    ex = [m["excess_ret"] for m in monthly if m.get("excess_ret") is not None]
    pr = [m["portfolio_ret"] for m in monthly]
    if not ex:
        return {"months": len(monthly)}
    mean = sum(ex) / len(ex)
    var = sum((v - mean) ** 2 for v in ex) / (len(ex) - 1) if len(ex) > 1 else 0.0
    return {
        "months": len(ex),
        "mean_portfolio_ret": round(sum(pr) / len(pr), 6),
        "mean_excess_ret": round(mean, 6),
        "std_excess_ret": round(math.sqrt(var), 6),
        "positive_excess_months": sum(1 for v in ex if v > 0),
        "p_value_one_sided": _one_sided_p(ex),
        "dsr": _deflated_sharpe(ex, TRIAL_N),
    }


def run(db: str = DEFAULT_DB, top_n: int = 20, cost_mult: float = 1.0,
        start: Optional[str] = None, end: Optional[str] = None,
        include_trades: bool = False) -> Dict[str, Any]:
    con = _connect(db)
    dates = _trade_dates(con)
    if not dates:
        con.close()
        return {"ok": False, "error": "EMPTY_DAILY_DATA"}
    start = _norm_date(start or dates[0])
    end = _norm_date(end or dates[-1])
    dates = [d for d in dates if start <= d <= end]
    month_ends = _month_ends(dates)
    if len(month_ends) < 4:
        con.close()
        return {"ok": False, "error": "TOO_FEW_MONTHS", "months": len(month_ends)}

    daily, basic, fina, nc, sus, div = _load_frames(con, dates[0], dates[-1])
    con.close()

    sus_set = set(zip(sus["ts_code"].astype(str), sus["trade_date"].astype(str)))
    div_by_code: Dict[str, List[Any]] = {}
    for ts, exd, cd in zip(div["ts_code"], div["ex_date"], div["cash_div_tax"]):
        if exd:
            div_by_code.setdefault(str(ts), []).append((str(exd), float(cd or 0.0)))

    monthly = []
    for idx in range(len(month_ends) - 1):
        sig_day = month_ends[idx]
        entry_day = _next_day(dates, sig_day)
        exit_day = _next_day(dates, month_ends[idx + 1])
        if not entry_day or not exit_day:
            continue

        d_day = daily[daily["trade_date"] == sig_day]
        if d_day.empty:
            continue
        b_day = basic[basic["trade_date"] == sig_day]
        df = d_day.merge(b_day, on="ts_code", how="left")

        sig_i = dates.index(sig_day)
        win_start = dates[max(0, sig_i - 59)]
        v = daily[(daily["trade_date"] >= win_start) & (daily["trade_date"] <= sig_day)]
        vol60 = v.groupby("ts_code")["pct_chg"].std().rename("vol60").reset_index()
        tv = basic[(basic["trade_date"] >= win_start) & (basic["trade_date"] <= sig_day)]
        turn60 = tv.groupby("ts_code")["turnover_rate_f"].mean().rename("turn60").reset_index()
        w20_start = dates[max(0, sig_i - 19)]
        amt20 = daily[(daily["trade_date"] >= w20_start) & (daily["trade_date"] <= sig_day)] \
            .groupby("ts_code")["amount"].mean().rename("amt20").reset_index()
        df = df.merge(vol60, on="ts_code", how="left").merge(turn60, on="ts_code", how="left") \
               .merge(amt20, on="ts_code", how="left")

        # 可投资域：20 日均成交额阈值 + 剔除 ST（PIT）
        st_set = _st_set_asof(nc, sig_day)
        df = df[(df["amt20"] >= MIN_AMOUNT) & (~df["ts_code"].isin(st_set))]
        if df.empty:
            continue
        df = df[df["vol"] > 0]

        # ---- PIT 基本面（季度）----
        f = _latest_fina_asof(fina, sig_day)
        if not f.empty:
            f2 = f[["ts_code", "roe", "grossprofit_margin", "debt_to_assets"]].rename(columns={
                "roe": "roe_q", "grossprofit_margin": "gm_q", "debt_to_assets": "dta_q"})
            df = df.merge(f2, on="ts_code", how="left")

        # ---- 因子打分（percent_rank 等权）----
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
        df = df.sort_values("_score", ascending=False)

        # ---- 入场可交易性：停牌/一字涨停买不到 → 跳过顺延下一候选 ----
        d_entry = daily[daily["trade_date"] == entry_day].set_index("ts_code")
        end_row = {}
        picks = []
        skipped_limit = 0
        skipped_suspend = 0
        for c in df["ts_code"].tolist():
            if len(picks) >= top_n:
                break
            if not b_day[b_day["ts_code"] == c].empty:
                pass
            if (c, entry_day) in sus_set:
                skipped_suspend += 1
                continue
            if c not in d_entry.index:
                continue
            row = d_entry.loc[c]
            if isinstance(row, pd.DataFrame):
                row = row.iloc[0]
            pc = float(row.get("pre_close") or 0.0)
            op = float(row.get("open") or 0.0)
            if pc <= 0 or op <= 0:
                continue
            lim_pct = _limit_pct(c, c in st_set)
            if op >= _limit_px(pc, lim_pct, True) - 1e-6:
                skipped_limit += 1
                continue
            picks.append(c)
            end_row[c] = (op, pc, lim_pct)
        if not picks:
            continue

        # ---- 出场可交易性：跌停/停牌卖不出 → 顺延至下一可卖日（最多 10 交易日） ----
        exit_idx = dates.index(exit_day)
        lookahead = dates[exit_idx:min(len(dates), exit_idx + 11)]
        px_out: Dict[str, float] = {}
        exit_actual: Dict[str, str] = {}
        sub = daily[daily["ts_code"].isin(picks) & daily["trade_date"].isin(lookahead)]
        for c in picks:
            got = None
            rows_c = sub[sub["ts_code"] == c].sort_values("trade_date")
            for _, r in rows_c.iterrows():
                dd = str(r["trade_date"])
                if (c, dd) in sus_set:
                    continue
                pc = float(r.get("pre_close") or 0.0)
                op = float(r.get("open") or 0.0)
                if op <= 0 or pc <= 0:
                    continue
                if op <= _limit_px(pc, _limit_pct(c, False), False) + 1e-6:
                    continue  # 跌停卖不出
                got = op
                exit_actual[c] = dd
                break
            if got is not None:
                px_out[c] = got
        picks = [c for c in picks if c in px_out]
        if not picks:
            continue

        # ---- 月度收益（含费用/滑点/红利税）----
        rets = []
        div_tax_total = 0.0
        trade_recs = []
        for c in picks:
            pi = end_row[c][0]
            po = px_out[c]
            buy_px = pi * (1.0 + SLIPPAGE * cost_mult)
            sell_px = po * (1.0 - SLIPPAGE * cost_mult)
            notional = 100000.0
            shares = max(1, int(notional / buy_px / 100) * 100)
            cost = shares * buy_px
            comm_b = max(COMMISSION_RATE * cost, COMMISSION_MIN) * cost_mult
            comm_s = max(COMMISSION_RATE * shares * sell_px, COMMISSION_MIN) * cost_mult
            stamp = STAMP_TAX_RATE * shares * sell_px * cost_mult
            transfer = TRANSFER_FEE_RATE * (cost + shares * sell_px) * cost_mult
            # 红利税：持有期内 ex_date，按持股期计税档
            tax = 0.0
            exd_actual = exit_actual.get(c) or exit_day
            for ex_date, cash_div_tax in div_by_code.get(c, []):
                if entry_day < ex_date <= exd_actual and cash_div_tax > 0:
                    try:
                        days = (datetime.strptime(ex_date, "%Y%m%d") -
                                datetime.strptime(entry_day, "%Y%m%d")).days
                    except ValueError:
                        days = 999
                    rate = DIV_TAX_NEAR if days <= 30 else (DIV_TAX_FAR if days <= 365 else 0.0)
                    tax += rate * cash_div_tax * shares
            div_tax_total += tax
            net = (shares * sell_px - comm_s - stamp - transfer - tax) - (cost + comm_b)
            rets.append(net / cost)
            if include_trades:
                trade_recs.append({
                    "code": str(c),
                    "entry_date": entry_day,
                    "exit_date": exd_actual,
                    "pnl_pct": round((net / cost) * 100.0, 4),
                })
        if not rets:
            continue
        port_ret = sum(rets) / len(rets)

        # ---- 基准：可投资域等权（同过滤；无费用；用全量 daily 的出场日开盘）----
        d_exit_full = daily[daily["trade_date"] == exit_day].set_index("ts_code")
        uni = [c for c in df["ts_code"].tolist()
               if c in d_entry.index and (c, entry_day) not in sus_set]
        uni_rets = []
        for c in uni:
            row_in = d_entry.loc[c]
            if isinstance(row_in, pd.DataFrame):
                row_in = row_in.iloc[0]
            pc_i = float(row_in.get("pre_close") or 0.0)
            op_i = float(row_in.get("open") or 0.0)
            if pc_i <= 0 or op_i <= 0 or op_i >= _limit_px(pc_i, _limit_pct(c, False), True) - 1e-6:
                continue
            if c not in d_exit_full.index or (c, exit_day) in sus_set:
                continue
            row_o = d_exit_full.loc[c]
            if isinstance(row_o, pd.DataFrame):
                row_o = row_o.iloc[0]
            op_o = float(row_o.get("open") or 0.0)
            pc_o = float(row_o.get("pre_close") or 0.0)
            if op_o > 0 and op_o > _limit_px(pc_o, _limit_pct(c, False), False) + 1e-6:
                uni_rets.append(op_o / op_i - 1.0)
        bench_ret = sum(uni_rets) / len(uni_rets) if uni_rets else None

        monthly.append({
            "signal_day": sig_day,
            "entry_day": entry_day,
            "exit_day": exit_day,
            "n_picks": len(rets),
            "n_universe": len(uni_rets),
            "portfolio_ret": round(port_ret, 6),
            "benchmark_ret": (round(bench_ret, 6) if bench_ret is not None else None),
            "excess_ret": (round(port_ret - bench_ret, 6) if bench_ret is not None else None),
            **({"trades": trade_recs} if include_trades else {}),
            "skipped_limit_up": skipped_limit,
            "skipped_suspend": skipped_suspend,
            "dividend_tax_total": round(div_tax_total, 2),
        })

    full_months = monthly
    is_months = [m for m in monthly if m["signal_day"] <= WF_IS_END]
    oos_months = [m for m in monthly if m["signal_day"] > WF_IS_END]
    ex = [m["excess_ret"] for m in monthly if m["excess_ret"] is not None]
    summary = _stats(full_months)
    summary["note"] = ("阶段A预备原型 v1（含ST/涨跌停/停牌/红利税/CI/DSR）——"
                       "未预注册签字、不设结果判据、不构成投资结论")
    return {
        "ok": True,
        "params": {"top_n": top_n, "cost_mult": cost_mult, "start": start, "end": end,
                   "min_amount_kyuan": MIN_AMOUNT, "wf_is_end": WF_IS_END, "trial_n": TRIAL_N},
        "summary": summary,
        "summary_is": _stats(is_months),
        "summary_oos": _stats(oos_months),
        "block_bootstrap": _block_bootstrap_ci(ex),
        "multiple_testing": _holm_fdr({"H1": summary.get("p_value_one_sided")}),
        "monthly": monthly,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="H1 低换手原型 v1（只读研究库）")
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--top", type=int, default=20)
    ap.add_argument("--cost-mult", type=float, default=1.0)
    ap.add_argument("--start", default="")
    ap.add_argument("--end", default="")
    ap.add_argument("--out", default=DEFAULT_OUT)
    ap.add_argument("--include-trades", action="store_true", help="月度结果附带逐笔交易明细")
    args = ap.parse_args(argv)
    res = run(db=args.db, top_n=args.top, cost_mult=args.cost_mult,
              start=(args.start or None), end=(args.end or None),
              include_trades=bool(args.include_trades))
    try:
        os.makedirs(os.path.dirname(args.out), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False, indent=1, default=str)
    except OSError:
        pass
    if res.get("ok"):
        s = res["summary"]
        print(f"[v1] months={s.get('months')} mean_excess={s.get('mean_excess_ret')} "
              f"pos={s.get('positive_excess_months')} p={s.get('p_value_one_sided')} "
              f"dsr={s.get('dsr')} ci_low={res['block_bootstrap'].get('lower_95_one_sided')} "
              f"oos_excess={(res['summary_oos'] or {}).get('mean_excess_ret')} -> {args.out}")
    else:
        print(f"[v1] FAILED: {res.get('error')}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
