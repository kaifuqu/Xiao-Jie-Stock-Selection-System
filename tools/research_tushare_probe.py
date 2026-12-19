# -*- coding: utf-8 -*-
"""tools/research_tushare_probe.py — 独立研究库 Tushare 探针（只读 API → 写 research/，不碰主库）

用途（对应 docs/FINAL_UPGRADE_PLAN_20261218.md §3.1 / §5.5 P0「独立研究库」）：
  1) 逐接口探针：确认 H1/H2/H3 所需接口是否可得（日线/基础指标/分红/财务/预告/快报/解禁/减持/停牌/指数）。
  2) --fetch-index：拉主要指数（沪深300/中证500/中证1000/中证红利）最近 --years 年到
     research/quant_research.duckdb（断点续传，幂等去重）。
  3) --fetch-daily-max-dates N：按交易日拉全 A 日线（先 N 个最近交易日验证；5 年全量建议后台跑）。

红线：
  · token 只从环境变量 XJ_TUSHARE_TOKEN / TUSHARE_TOKEN 或仓库根 .env 读取；绝不读 config.yaml、
    绝不打印/写入 token 值到任何输出/文件。
  · 只写 research/ 目录；不写主库 data/quant_data.duckdb、不碰 daemon、不改 config.yaml。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timedelta
from typing import Any, Dict, Optional

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RESEARCH_DIR = os.path.join(ROOT, "research")


def _load_token():
    """返回 (token, source)；source 只写来源名，不写值。找不到返回 (None, 'none')。"""
    for k in ("XJ_TUSHARE_TOKEN", "TUSHARE_TOKEN"):
        v = os.environ.get(k)
        if v and str(v).strip():
            return str(v).strip(), f"env:{k}"
    envp = os.path.join(ROOT, ".env")
    if os.path.isfile(envp):
        try:
            with open(envp, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    s = line.strip()
                    if not s or s.startswith("#") or "=" not in s:
                        continue
                    k, v = s.split("=", 1)
                    if k.strip() in ("XJ_TUSHARE_TOKEN", "TUSHARE_TOKEN") and v.strip():
                        return v.strip().strip('"').strip("'"), f".env:{k.strip()}"
        except OSError:
            pass
    return None, "none"


def _probe_one(fn) -> Dict[str, Any]:
    try:
        df = fn()
        rows = int(len(df)) if df is not None else 0
        out: Dict[str, Any] = {"ok": True, "rows": rows}
        try:
            cols = [str(c) for c in df.columns]
            out["columns"] = cols[:20]
            for c in ("trade_date", "cal_date", "ann_date", "list_date"):
                if c in df.columns and len(df) > 0:
                    vals = df[c].astype(str)
                    out["earliest_date"] = str(vals.min())
                    out["latest_date"] = str(vals.max())
                    break
        except Exception:  # noqa: BLE001
            pass
        return out
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}


def run_probe(pro, years: int = 5) -> Dict[str, Any]:
    end = datetime.now().strftime("%Y%m%d")
    start = (datetime.now() - timedelta(days=365 * max(1, int(years)))).strftime("%Y%m%d")
    specs = {
        "trade_cal": lambda: pro.trade_cal(exchange="SSE", start_date=start, end_date=end),
        "stock_basic": lambda: pro.stock_basic(
            exchange="", list_status="L", fields="ts_code,name,industry,list_date"
        ),
        "daily": lambda: pro.daily(ts_code="000001.SZ", start_date=start, end_date=end),
        "daily_basic": lambda: pro.daily_basic(
            ts_code="000001.SZ", start_date=start, end_date=end,
            fields="ts_code,trade_date,turnover_rate_f,dv_ratio,pe_ttm,pb,circ_mv,total_mv",
        ),
        "index_daily_000300": lambda: pro.index_daily(ts_code="000300.SH", start_date=start, end_date=end),
        "index_daily_000922": lambda: pro.index_daily(ts_code="000922.SH", start_date=start, end_date=end),
        "index_daily_000922_csi": lambda: pro.index_daily(ts_code="000922.CSI", start_date=start, end_date=end),
        "dividend": lambda: pro.dividend(ts_code="000001.SZ"),
        "fina_indicator": lambda: pro.fina_indicator(
            ts_code="000001.SZ", start_date=start, end_date=end,
            fields="ts_code,ann_date,end_date,roe,debt_to_assets,grossprofit_margin",
        ),
        "forecast": lambda: pro.forecast(ts_code="000001.SZ", start_date=start, end_date=end),
        "express": lambda: pro.express(ts_code="000001.SZ", start_date=start, end_date=end),
        "share_float": lambda: pro.share_float(ts_code="000001.SZ"),
        "stk_holdertrade": lambda: pro.stk_holdertrade(ts_code="000001.SZ"),
        "suspend_d": lambda: pro.suspend_d(ts_code="000001.SZ", start_date=start, end_date=end),
    }
    return {name: _probe_one(fn) for name, fn in specs.items()}


def _research_con():
    import duckdb

    os.makedirs(RESEARCH_DIR, exist_ok=True)
    return duckdb.connect(os.path.join(RESEARCH_DIR, "quant_research.duckdb"))


_INDEX_COLS = ["ts_code", "trade_date", "open", "high", "low", "close", "pre_close", "pct_chg", "vol", "amount"]
_DAILY_COLS = ["ts_code", "trade_date", "open", "high", "low", "close", "pre_close", "pct_chg", "vol", "amount"]


def fetch_index(pro, years: int = 5, codes=("000300.SH", "000905.SH", "000852.SH", "000922.CSI")) -> Dict[str, Any]:
    end = datetime.now().strftime("%Y%m%d")
    start = (datetime.now() - timedelta(days=365 * max(1, int(years)))).strftime("%Y%m%d")
    con = _research_con()
    con.execute(
        "CREATE TABLE IF NOT EXISTS index_daily ("
        "ts_code VARCHAR, trade_date VARCHAR, open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE, "
        "pre_close DOUBLE, pct_chg DOUBLE, vol DOUBLE, amount DOUBLE, PRIMARY KEY (ts_code, trade_date))"
    )
    summary: Dict[str, Any] = {}
    for code in codes:
        try:
            df = pro.index_daily(ts_code=code, start_date=start, end_date=end)
            if df is None or len(df) == 0:
                summary[code] = {"ok": True, "rows": 0}
                continue
            df = df.copy()
            df["trade_date"] = df["trade_date"].astype(str)
            for c in _INDEX_COLS:
                if c not in df.columns:
                    df[c] = None
            df = df[_INDEX_COLS]
            con.execute("DELETE FROM index_daily WHERE ts_code = ?", [code])
            con.register("_idx_df", df)
            con.execute("INSERT INTO index_daily SELECT * FROM _idx_df")
            con.unregister("_idx_df")
            summary[code] = {
                "ok": True, "rows": int(len(df)),
                "min": str(df["trade_date"].min()), "max": str(df["trade_date"].max()),
            }
        except Exception as e:  # noqa: BLE001
            summary[code] = {"ok": False, "error": f"{type(e).__name__}: {str(e)[:150]}"}
    con.close()
    return summary


def fetch_daily(pro, max_dates: int = 0, years: int = 5) -> Dict[str, Any]:
    """按交易日拉全 A 日线（断点续传）。max_dates>0 时只拉「最近的」未完成 N 个交易日。"""
    end = datetime.now().strftime("%Y%m%d")
    start = (datetime.now() - timedelta(days=365 * max(1, int(years)))).strftime("%Y%m%d")
    cal = pro.trade_cal(exchange="SSE", start_date=start, end_date=end)
    try:
        open_mask = cal["is_open"].astype(int) == 1
        dates = sorted(set(str(x) for x in cal.loc[open_mask, "cal_date"].astype(str)))
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"trade_cal parse: {type(e).__name__}: {str(e)[:150]}"}
    con = _research_con()
    con.execute(
        "CREATE TABLE IF NOT EXISTS daily_data ("
        "ts_code VARCHAR, trade_date VARCHAR, open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE, "
        "pre_close DOUBLE, pct_chg DOUBLE, vol DOUBLE, amount DOUBLE, PRIMARY KEY (ts_code, trade_date))"
    )
    con.execute(
        "CREATE TABLE IF NOT EXISTS research_fetch_log ("
        "sheet VARCHAR, key VARCHAR, fetched_at VARCHAR, rows BIGINT, PRIMARY KEY (sheet, key))"
    )
    done = {str(r[0]) for r in con.execute("select key from research_fetch_log where sheet='daily'").fetchall()}
    todo = [d for d in dates if d not in done]
    if max_dates and max_dates > 0:
        todo = todo[-int(max_dates):]
    out = {"total_dates": len(dates), "pending": len(todo), "fetched": 0, "rows": 0, "errors": 0}
    err_log = os.path.join(RESEARCH_DIR, "fetch_errors.log")
    for d in todo:
        df = None
        last_err: Optional[Exception] = None
        for attempt in range(3):
            try:
                df = pro.daily(trade_date=d)
                last_err = None
                break
            except Exception as e:  # noqa: BLE001 — 限流/网络抖动：退避后重试
                last_err = e
                time.sleep(1.0 * (attempt + 1))
        if df is None and last_err is not None:
            out["errors"] += 1
            try:
                with open(err_log, "a", encoding="utf-8") as f:
                    f.write(f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {d} "
                            f"{type(last_err).__name__}: {str(last_err)[:150]}\n")
            except OSError:
                pass
            continue
        try:
            n = int(len(df)) if df is not None else 0
            if n:
                df = df.copy()
                df["trade_date"] = df["trade_date"].astype(str)
                for c in _DAILY_COLS:
                    if c not in df.columns:
                        df[c] = None
                df = df[_DAILY_COLS]
                con.execute("DELETE FROM daily_data WHERE trade_date = ?", [d])
                con.register("_d_df", df)
                con.execute("INSERT INTO daily_data SELECT * FROM _d_df")
                con.unregister("_d_df")
                out["rows"] += n
            con.execute(
                "INSERT OR REPLACE INTO research_fetch_log VALUES ('daily', ?, ?, ?)",
                [d, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), n],
            )
            out["fetched"] += 1
            time.sleep(0.25)
        except Exception as e:  # noqa: BLE001
            out["errors"] += 1
            try:
                with open(err_log, "a", encoding="utf-8") as f:
                    f.write(f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {d} db: "
                            f"{type(e).__name__}: {str(e)[:150]}\n")
            except OSError:
                pass
    con.close()
    return out


_BASIC_COLS = [
    "ts_code", "trade_date", "close", "turnover_rate", "turnover_rate_f", "volume_ratio",
    "pe", "pe_ttm", "pb", "ps", "ps_ttm", "dv_ratio", "dv_ttm",
    "total_share", "float_share", "free_share", "total_mv", "circ_mv",
]


def fetch_daily_basic(pro, max_dates: int = 0, years: int = 5) -> Dict[str, Any]:
    """按交易日拉全 A daily_basic（估值/股息/换手/市值；断点续传，失败退避重试）。"""
    end = datetime.now().strftime("%Y%m%d")
    start = (datetime.now() - timedelta(days=365 * max(1, int(years)))).strftime("%Y%m%d")
    cal = pro.trade_cal(exchange="SSE", start_date=start, end_date=end)
    try:
        open_mask = cal["is_open"].astype(int) == 1
        dates = sorted(set(str(x) for x in cal.loc[open_mask, "cal_date"].astype(str)))
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"trade_cal parse: {type(e).__name__}: {str(e)[:150]}"}
    con = _research_con()
    con.execute(
        "CREATE TABLE IF NOT EXISTS daily_basic ("
        "ts_code VARCHAR, trade_date VARCHAR, close DOUBLE, turnover_rate DOUBLE, turnover_rate_f DOUBLE, "
        "volume_ratio DOUBLE, pe DOUBLE, pe_ttm DOUBLE, pb DOUBLE, ps DOUBLE, ps_ttm DOUBLE, "
        "dv_ratio DOUBLE, dv_ttm DOUBLE, total_share DOUBLE, float_share DOUBLE, free_share DOUBLE, "
        "total_mv DOUBLE, circ_mv DOUBLE, PRIMARY KEY (ts_code, trade_date))"
    )
    con.execute(
        "CREATE TABLE IF NOT EXISTS research_fetch_log ("
        "sheet VARCHAR, key VARCHAR, fetched_at VARCHAR, rows BIGINT, PRIMARY KEY (sheet, key))"
    )
    done = {str(r[0]) for r in con.execute(
        "select key from research_fetch_log where sheet='daily_basic'").fetchall()}
    todo = [d for d in dates if d not in done]
    if max_dates and max_dates > 0:
        todo = todo[-int(max_dates):]
    out = {"total_dates": len(dates), "pending": len(todo), "fetched": 0, "rows": 0, "errors": 0}
    err_log = os.path.join(RESEARCH_DIR, "fetch_errors.log")
    for d in todo:
        df = None
        last_err: Optional[Exception] = None
        for attempt in range(3):
            try:
                df = pro.daily_basic(trade_date=d)
                last_err = None
                break
            except Exception as e:  # noqa: BLE001
                last_err = e
                time.sleep(1.0 * (attempt + 1))
        if df is None and last_err is not None:
            out["errors"] += 1
            try:
                with open(err_log, "a", encoding="utf-8") as f:
                    f.write(f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} basic {d} "
                            f"{type(last_err).__name__}: {str(last_err)[:150]}\n")
            except OSError:
                pass
            continue
        try:
            n = int(len(df)) if df is not None else 0
            if n:
                df = df.copy()
                df["trade_date"] = df["trade_date"].astype(str)
                for c in _BASIC_COLS:
                    if c not in df.columns:
                        df[c] = None
                df = df[_BASIC_COLS]
                con.execute("DELETE FROM daily_basic WHERE trade_date = ?", [d])
                con.register("_b_df", df)
                con.execute("INSERT INTO daily_basic SELECT * FROM _b_df")
                con.unregister("_b_df")
                out["rows"] += n
            con.execute(
                "INSERT OR REPLACE INTO research_fetch_log VALUES ('daily_basic', ?, ?, ?)",
                [d, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), n],
            )
            out["fetched"] += 1
            time.sleep(0.25)
        except Exception as e:  # noqa: BLE001
            out["errors"] += 1
            try:
                with open(err_log, "a", encoding="utf-8") as f:
                    f.write(f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} basic-db {d} "
                            f"{type(e).__name__}: {str(e)[:150]}\n")
            except OSError:
                pass
    con.close()
    return out


def _call_retry(fn, tries: int = 3):
    """API 调用的退避重试包装。"""
    last: Optional[Exception] = None
    for a in range(max(1, tries)):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1.0 * (a + 1))
    raise last  # type: ignore[misc]


def _period_ends(years: int = 5):
    """5 年内的季报报告期列表（YYYYMMDD，<= 今天）。"""
    end_year = datetime.now().year
    start_year = end_year - max(1, int(years))
    today = datetime.now().strftime("%Y%m%d")
    out = []
    for y in range(start_year, end_year + 1):
        for mmdd in ("0331", "0630", "0930", "1231"):
            d = f"{y}{mmdd}"
            if d <= today:
                out.append(d)
    return out


def fetch_fin_events(pro, years: int = 5) -> Dict[str, Any]:
    """按报告期批量拉财务指标 / 业绩预告 / 业绩快报（VIP 批量接口，全 A）。

    覆盖 H1 质量因子（ROE/毛利率/资产负债率等）与 H2 超预期（预告/快报）。
    写 research/quant_research.duckdb 的 fina_indicator / forecast / express 表（幂等重建）。
    """
    import pandas as pd

    periods = _period_ends(years)
    con = _research_con()
    con.execute(
        "CREATE TABLE IF NOT EXISTS research_fetch_log ("
        "sheet VARCHAR, key VARCHAR, fetched_at VARCHAR, rows BIGINT, PRIMARY KEY (sheet, key))"
    )
    out: Dict[str, Any] = {}
    endpoints = {
        "fina_indicator_vip": "fina_indicator",
        "forecast_vip": "forecast",
        "express_vip": "express",
    }
    for ep, tbl in endpoints.items():
        dfs = []
        errs = []
        for p in periods:
            try:
                df = _call_retry(lambda p=p, ep=ep: getattr(pro, ep)(period=p))
                if df is not None and len(df):
                    df = df.copy()
                    df["period"] = str(p)
                    dfs.append(df)
            except Exception as e:  # noqa: BLE001
                errs.append(f"{p}: {type(e).__name__}: {str(e)[:80]}")
        if dfs:
            all_df = pd.concat(dfs, ignore_index=True, sort=False).drop_duplicates()
            con.register("_allf", all_df)
            con.execute(f"CREATE OR REPLACE TABLE {tbl} AS SELECT * FROM _allf")
            con.unregister("_allf")
            con.execute(
                "INSERT OR REPLACE INTO research_fetch_log VALUES (?, 'all', ?, ?)",
                [tbl, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), int(len(all_df))],
            )
            out[tbl] = {"ok": True, "rows": int(len(all_df)), "periods": len(dfs),
                        "errors": errs[:3]}
        else:
            out[tbl] = {"ok": False, "rows": 0, "error": errs[:3]}
    con.close()
    return out


def _month_ranges(years: int = 5):
    """最近 years 年的按月区间（YYYYMMDD, YYYYMMDD），用于事件/分红分片拉取避免行数上限。"""
    import calendar

    today = datetime.now()
    y0 = today.year - max(1, int(years))
    out = []
    for y in range(y0, today.year + 1):
        for m in range(1, 13):
            if (y, m) > (today.year, today.month):
                break
            start = f"{y}{m:02d}01"
            end = f"{y}{m:02d}{calendar.monthrange(y, m)[1]:02d}"
            out.append((start, end))
    return out


def fetch_etf(pro, years: int = 5, codes=("510880.SH", "515080.SH")) -> Dict[str, Any]:
    """拉红利 ETF 日线（fund_daily）到研究库 etf_daily 表（对称基准）。"""
    import pandas as pd

    end = datetime.now().strftime("%Y%m%d")
    start = (datetime.now() - timedelta(days=365 * max(1, int(years)))).strftime("%Y%m%d")
    con = _research_con()
    con.execute(
        "CREATE TABLE IF NOT EXISTS research_fetch_log ("
        "sheet VARCHAR, key VARCHAR, fetched_at VARCHAR, rows BIGINT, PRIMARY KEY (sheet, key))"
    )
    out: Dict[str, Any] = {}
    first = True
    for code in codes:
        try:
            df = _call_retry(lambda code=code: pro.fund_daily(ts_code=code, start_date=start, end_date=end))
            if df is None or len(df) == 0:
                out[code] = {"ok": True, "rows": 0}
                continue
            df = df.copy()
            df["trade_date"] = df["trade_date"].astype(str)
            con.register("_etf_df", df)
            if first:
                con.execute("CREATE OR REPLACE TABLE etf_daily AS SELECT * FROM _etf_df")
                first = False
            else:
                con.execute("DELETE FROM etf_daily WHERE ts_code = ?", [code])
                con.execute("INSERT INTO etf_daily BY NAME SELECT * FROM _etf_df")
            con.unregister("_etf_df")
            con.execute(
                "INSERT OR REPLACE INTO research_fetch_log VALUES (?, ?, ?, ?)",
                ["etf_daily", code, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), int(len(df))],
            )
            out[code] = {"ok": True, "rows": int(len(df))}
        except Exception as e:  # noqa: BLE001
            out[code] = {"ok": False, "error": f"{type(e).__name__}: {str(e)[:150]}"}
    con.close()
    return out


def fetch_events(pro, years: int = 5) -> Dict[str, Any]:
    """拉 H3 事件/分红/ST 名称历史到研究库（按月分片，幂等重建表）。

    - share_float   解禁          （单季有 10000 行上限 → 按月分片）
    - stk_holdertrade 股东增减持   （按月分片）
    - suspend_d     停复牌        （按月分片）
    - namechange    名称历史(ST)  （按月分片）
    - dividend      分红送配      （单年 2000 行上限 → 按月分片）
    """
    import pandas as pd

    ranges = _month_ranges(years)
    con = _research_con()
    endpoints = {
        "share_float": lambda s, e: pro.share_float(start_date=s, end_date=e),
        "stk_holdertrade": lambda s, e: pro.stk_holdertrade(start_date=s, end_date=e),
        "suspend_d": lambda s, e: pro.suspend_d(start_date=s, end_date=e),
        "namechange": lambda s, e: pro.namechange(start_date=s, end_date=e),
        "dividend": lambda s, e: pro.dividend(start_date=s, end_date=e),
    }
    out: Dict[str, Any] = {}
    for tbl, call in endpoints.items():
        dfs = []
        errs = []
        for s, e in ranges:
            try:
                df = _call_retry(lambda s=s, e=e, call=call: call(s, e))
                if df is not None and len(df):
                    dfs.append(df)
            except Exception as ex:  # noqa: BLE001
                errs.append(f"{s}: {type(ex).__name__}: {str(ex)[:80]}")
        if dfs:
            try:
                all_df = pd.concat(dfs, ignore_index=True, sort=False).drop_duplicates()
                con.register("_evt_df", all_df)
                con.execute(f"CREATE OR REPLACE TABLE {tbl} AS SELECT * FROM _evt_df")
                con.unregister("_evt_df")
                con.execute(
                    "INSERT OR REPLACE INTO research_fetch_log VALUES (?, 'all', ?, ?)",
                    [tbl, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), int(len(all_df))],
                )
                out[tbl] = {"ok": True, "rows": int(len(all_df)), "errors": errs[:3]}
            except Exception as ex:  # noqa: BLE001
                out[tbl] = {"ok": False, "error": f"{type(ex).__name__}: {str(ex)[:150]}"}
        else:
            out[tbl] = {"ok": False, "rows": 0, "errors": errs[:3]}
    con.close()
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="独立研究库 Tushare 探针（只读 API，不碰主库）")
    ap.add_argument("--years", type=int, default=5)
    ap.add_argument("--fetch-index", action="store_true", help="拉主要指数到 research/quant_research.duckdb")
    ap.add_argument("--fetch-etf", action="store_true", help="拉红利 ETF（510880/515080）日线")
    ap.add_argument("--fetch-events", action="store_true",
                    help="拉 H3 事件/分红/名称历史（share_float/stk_holdertrade/suspend_d/namechange/dividend）")
    ap.add_argument("--fetch-daily-max-dates", type=int, default=0, help="按交易日拉全A日线（0=不拉）")
    ap.add_argument("--fetch-daily-basic-max-dates", type=int, default=0,
                    help="按交易日拉全A daily_basic（估值/股息/换手/市值；0=不拉）")
    ap.add_argument("--fetch-fin-events", action="store_true",
                    help="按报告期批量拉财务指标/业绩预告/业绩快报（VIP 批量接口）")
    ap.add_argument("--out-dir", default=RESEARCH_DIR)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--no-probe", action="store_true", help="跳过 13 个接口探针（仅拉数时更快）")
    args = ap.parse_args(argv)

    token, src = _load_token()
    tag = datetime.now().strftime("%Y%m%d")
    report: Dict[str, Any] = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "token_present": bool(token),
        "token_source": src if token else "none",
        "years": args.years,
    }
    if not token:
        report["status"] = "BLOCKED"
        report["reason"] = "TUSHARE_TOKEN / XJ_TUSHARE_TOKEN not found (env or .env)"
        try:
            os.makedirs(args.out_dir, exist_ok=True)
            path = os.path.join(args.out_dir, f"probe_{tag}.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(report, f, ensure_ascii=False, indent=1)
            print(f"[research] BLOCKED 无 token -> {path}")
        except OSError:
            pass
        return 2
    try:
        import tushare as ts
    except Exception as e:  # noqa: BLE001
        report["status"] = "BLOCKED"
        report["reason"] = f"tushare import failed: {type(e).__name__}: {e}"
        print(f"[research] BLOCKED {report['reason']}")
        return 2
    try:
        pro = ts.pro_api(token)
        report["probe"] = {"skipped": True} if args.no_probe else run_probe(pro, years=args.years)
        if args.fetch_index:
            report["fetch_index"] = fetch_index(pro, years=args.years)
        if args.fetch_etf:
            report["fetch_etf"] = fetch_etf(pro, years=args.years)
        if args.fetch_events:
            report["fetch_events"] = fetch_events(pro, years=args.years)
        if args.fetch_daily_max_dates and args.fetch_daily_max_dates > 0:
            report["fetch_daily"] = fetch_daily(pro, max_dates=args.fetch_daily_max_dates, years=args.years)
        if args.fetch_daily_basic_max_dates and args.fetch_daily_basic_max_dates > 0:
            report["fetch_daily_basic"] = fetch_daily_basic(
                pro, max_dates=args.fetch_daily_basic_max_dates, years=args.years)
        if args.fetch_fin_events:
            report["fetch_fin_events"] = fetch_fin_events(pro, years=args.years)
        report["status"] = "OK"
    except Exception as e:  # noqa: BLE001
        report["status"] = "ERROR"
        report["error"] = f"{type(e).__name__}: {str(e)[:300]}"
    try:
        os.makedirs(args.out_dir, exist_ok=True)
        path = os.path.join(args.out_dir, f"probe_{tag}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=1, default=str)
        report["_path"] = path
    except OSError:
        path = ""
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=1, default=str))
    else:
        print(f"[research] status={report.get('status')} token_source={src} -> {path}")
        p = report.get("probe") or {}
        ok_n = sum(1 for v in p.values() if isinstance(v, dict) and v.get("ok"))
        print(f"[research] probe interfaces ok={ok_n}/{len(p)}")
        for k, v in p.items():
            if isinstance(v, dict) and not v.get("ok"):
                print(f"  FAIL {k}: {str(v.get('error'))[:120]}")
    return 0 if report.get("status") == "OK" else 1


if __name__ == "__main__":
    raise SystemExit(main())
