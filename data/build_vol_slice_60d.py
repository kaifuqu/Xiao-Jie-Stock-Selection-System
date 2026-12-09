# -*- coding: utf-8 -*-
"""
【V26.88+9-22 已废弃】build_vol_slice_60d.py
=============================================

请勿运行本脚本。

P3 战法分钟线 Z-Score 量化增强已从系统中完全移除（选项 A）。
移除原因：
  1. 依赖 Tushare pro.stk_mins，全量回填需 27 分钟/日，占 10000 积分配额约 50%
  2. HiThink 高频动向模块暂未开放
  3. vol_slice_60d 表从未落库，Z-Score 长期静默降级，对 P3 准确率贡献为 0

本文件保留供存档参考，未来 HiThink 开放分钟线后可重建。
"""

from __future__ import annotations

# 禁止执行：误运行时静默退出，不执行任何 Tushare 调用
import sys as _sys
if __name__ == "__main__":
    _sys.exit(0)

# ============================================================
# 以下为存档代码（永不执行）
# ============================================================

import argparse
import logging
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from typing import Iterable, List, Optional

# 时区锚定（与 auto_sniper_daemon 一致）
try:
    if os.name == "nt":
        BJ = timezone(timedelta(hours=8))
    else:
        os.environ.setdefault("TZ", "Asia/Shanghai")
        time.tzset()
except Exception:
    pass

import pandas as pd

_HERE = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.dirname(_HERE)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from data.db_core import get_conn, get_duckdb_path
# 【V26.88+10-14】直接用 data.fetcher 懒初始化（避免 init_pro() 创建多份独立实例）
from data.data_fetcher import _is_rate_or_network_backoff
from data.fetcher._client import _ensure_pro_initialized

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger("build_vol_slice_60d_ARCHIVED")

VOL_SLICE_DDL = """
CREATE TABLE IF NOT EXISTS vol_slice_60d (
    ts_code            VARCHAR       PRIMARY KEY,
    slice_1030_mean    DOUBLE,
    slice_1030_std     DOUBLE,
    slice_1300_mean    DOUBLE,
    slice_1300_std     DOUBLE,
    sample_size        INT,
    update_time        TIMESTAMP
);
""".strip()

def ensure_table() -> None:
    con = get_conn()
    con.execute(VOL_SLICE_DDL)
    con.commit()
    log.info("[Archived] vol_slice_60d table ready")

def _load_all_stock_codes(limit: Optional[int] = None) -> List[str]:
    con = get_conn()
    codes: List[str] = []
    try:
        tables = con.execute("SHOW TABLES").fetchdf()
        for tbl in ("bars_daily", "raw_daily_quotes", "stock_basic"):
            if tbl in tables["name"].values:
                df = con.execute(
                    f"SELECT DISTINCT ts_code FROM {tbl} WHERE ts_code IS NOT NULL"
                ).fetchdf()
                if not df.empty:
                    codes = sorted(set(df["ts_code"].astype(str).tolist()))
                    log.info("[Archived] Load %d codes from %s", len(codes), tbl)
                    break
    except Exception as e:
        log.warning("[Archived] Load codes failed: %s", e)
    if len(codes) < 1000:
        log.info("[Archived] Fallback to Tushare stock_basic")
        # 【V26.88+10-14】复用 data.fetcher 懒初始化单例（避免多份独立 DataApi 实例）
        pro = _ensure_pro_initialized()
        if pro is None:
            return codes
        try:
            merged = []
            for st in ("L", "D", "P"):
                df = pro.stock_basic(exchange="", list_status=st, fields="ts_code,name,industry")
                if df is not None and not df.empty:
                    merged.append(df)
            if merged:
                codes = sorted(set(pd.concat(merged, ignore_index=True)["ts_code"].astype(str).tolist()))
                log.info("[Archived] Tushare %d codes", len(codes))
        except Exception as e:
            log.warning("[Archived] stock_basic failed: %s", e)
    if limit and codes:
        codes = codes[: int(limit)]
    return codes

def _fetch_one_stock_mins(pro, ts_code: str, end_date_dash: str, lookback_days: int = 70) -> pd.DataFrame:
    start_dt = datetime.strptime(end_date_dash, "%Y-%m-%d") - timedelta(days=lookback_days)
    start_dash = start_dt.strftime("%Y-%m-%d")
    df = pro.stk_mins(
        ts_code=ts_code, freq="5min",
        start_date=f"{start_dash} 09:00:00",
        end_date=f"{end_date_dash} 15:00:00",
    )
    if df is None or df.empty:
        return pd.DataFrame(columns=["trade_time", "vol", "trade_date"])
    df["trade_time"] = pd.to_datetime(df["trade_time"])
    df["trade_date"] = df["trade_time"].dt.strftime("%Y%m%d")
    return df

def _compute_slice_stats(df: pd.DataFrame) -> Optional[dict]:
    if df is None or df.empty:
        return None
    df = df.sort_values("trade_time")
    grouped = df.groupby("trade_date", sort=True)
    by_day = []
    for trade_date, g in grouped:
        g_morning = g[g["trade_time"].dt.strftime("%H:%M:%S") <= "10:30:00"]
        if g_morning.empty:
            continue
        vol_1030 = float(g_morning["vol"].sum())
        g_all_morning = g[g["trade_time"].dt.strftime("%H:%M:%S") <= "11:30:00"]
        g_afternoon_pre = g[g["trade_time"].dt.strftime("%H:%M:%S") == "13:05:00"]
        vol_1300_approx = float(g_all_morning["vol"].sum() + g_afternoon_pre["vol"].sum())
        vol_1300 = vol_1300_approx
        by_day.append({"trade_date": trade_date, "vol_1030": vol_1030, "vol_1300": vol_1300})
    if not by_day:
        return None
    day_df = pd.DataFrame(by_day).sort_values("trade_date")
    day_df = day_df.tail(60)
    if len(day_df) < 5:
        return None
    v1030 = day_df["vol_1030"].astype(float).values
    v1300 = day_df["vol_1300"].astype(float).values
    v1030_eff = v1030[v1030 > 0]
    v1300_eff = v1300[v1300 > 0]
    if len(v1030_eff) < 5 or len(v1300_eff) < 5:
        return None
    return {
        "slice_1030_mean": float(pd.Series(v1030_eff).mean()),
        "slice_1030_std": float(pd.Series(v1030_eff).std(ddof=0)),
        "slice_1300_mean": float(pd.Series(v1300_eff).mean()),
        "slice_1300_std": float(pd.Series(v1300_eff).std(ddof=0)),
        "sample_size": int(min(len(v1030_eff), len(v1300_eff))),
    }

def _upsert_one(ts_code: str, stats: dict) -> None:
    con = get_conn()
    con.execute("DELETE FROM vol_slice_60d WHERE ts_code = ?", [ts_code])
    con.execute(
        "INSERT INTO vol_slice_60d "
        "(ts_code, slice_1030_mean, slice_1030_std, slice_1300_mean, slice_1300_std, sample_size, update_time) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            ts_code,
            stats["slice_1030_mean"],
            stats["slice_1030_std"],
            stats["slice_1300_mean"],
            stats["slice_1300_std"],
            stats["sample_size"],
            datetime.utcnow(),
        ],
    )
    con.commit()

def run(
    end_date: Optional[str] = None,
    codes: Optional[Iterable[str]] = None,
    limit: Optional[int] = None,
    lookback_days: int = 70,
    sleep_sec: float = 0.3,
    progress_every: int = 50,
) -> dict:
    ensure_table()
    # 【V26.88+10-14】复用 data.fetcher 懒初始化单例
    pro = _ensure_pro_initialized()
    if pro is None:
        log.error("[Archived] Tushare unavailable, abort")
        return {"ok": 0, "fail": 0, "skip": 0, "aborted": True}
    if not end_date:
        end_date = (datetime.utcnow() + timedelta(hours=8)).strftime("%Y-%m-%d")
    if codes is None:
        codes = _load_all_stock_codes(limit=limit)
    else:
        codes = list(codes)
    log.info("[Archived] ETL start | end=%s | codes=%d", end_date, len(codes))
    ok, fail, skip = 0, 0, 0
    t0 = time.time()
    last_commit = 0
    for idx, ts_code in enumerate(codes, 1):
        try:
            df = _fetch_one_stock_mins(pro, ts_code, end_date_dash=end_date, lookback_days=lookback_days)
        except Exception as e:
            fail += 1
            if _is_rate_or_network_backoff(e):
                time.sleep(5.0)
            continue
        if df is None or df.empty:
            skip += 1
            continue
        stats = _compute_slice_stats(df)
        if stats is None:
            skip += 1
            continue
        try:
            _upsert_one(ts_code, stats)
            ok += 1
        except Exception as e:
            fail += 1
            continue
        if sleep_sec > 0:
            time.sleep(sleep_sec)
        if idx % progress_every == 0:
            cost = time.time() - t0
            log.info("Progress %d/%d ok=%d fail=%d skip=%d | %.1fs", idx, len(codes), ok, fail, skip, cost)
        if idx - last_commit >= 200:
            last_commit = idx
            try:
                get_conn().commit()
            except Exception:
                pass
    try:
        get_conn().commit()
    except Exception:
        pass
    cost = time.time() - t0
    log.info("[Archived] ETL done | ok=%d fail=%d skip=%d | %.1fs", ok, fail, skip, cost)
    return {"ok": ok, "fail": fail, "skip": skip, "aborted": False, "cost_sec": cost}

def job_vol_slice_60d_daily(force_full: bool = False) -> dict:
    try:
        from core.master_control import is_maintenance_mode_enabled
    except Exception:
        is_maintenance_mode_enabled = None
    if is_maintenance_mode_enabled is not None and is_maintenance_mode_enabled():
        log.warning("[Archived] maintenance mode, abort")
        return {"aborted": True, "reason": "maintenance_mode"}
    return run(end_date=None, force_full=force_full)

def _parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="[Archived] vol_slice_60d ETL")
    p.add_argument("--once", action="store_true", help="execute once")
    p.add_argument("--lookback", type=int, default=70, help="lookback days")
    p.add_argument("--limit", type=int, default=None, help="limit N codes")
    p.add_argument("--codes", type=str, default=None, help="codes")
    p.add_argument("--end-date", type=str, default=None, help="end date YYYY-MM-DD")
    p.add_argument("--sleep-sec", type=float, default=0.3, help="sleep sec")
    return p.parse_args()

if __name__ == "__main__":
    args = _parse_args()
    custom_codes = [s.strip() for s in args.codes.split(",")] if args.codes else None
    run(
        end_date=args.end_date,
        codes=custom_codes,
        limit=args.limit,
        lookback_days=args.lookback,
        sleep_sec=args.sleep_sec,
    )
