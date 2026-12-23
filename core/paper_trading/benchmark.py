# -*- coding: utf-8 -*-
"""core/paper_trading/benchmark.py — 净值基准对比（沪深300 + 中证500）。

【2026-12-22 P0-3 审计补丁】此前 equity 只有绝对收益，没有基准，无法区分
alpha 与 beta。本模块把 index_daily 的沪深300 / 中证500 收盘价对齐到
paper_equity_daily，写入：
  · bench_close / bench_return / excess_return        —— 沪深300
  · bench2_close / bench2_return / excess2_return      —— 中证500
口径（钉死）：
  · bench_return = 当日收盘 / 上一交易日收盘 − 1（交易日取自 index_daily 自身序列）；
  · excess_return = equity.daily_pnl_pct − bench_return（同口径均为小数）；
  · 指数当日尚未入库（结算早于晚间同步）时留空，由 backfill 幂等补齐。

纯函数 + 幂等 UPDATE，可重复调用；失败不抛给调用方（best-effort）。
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Tuple

_log = logging.getLogger(__name__)

BENCH_HS300 = "000300.SH"
BENCH_CSI500 = "000905.SH"


def _close_series(con: Any, ts_code: str) -> Tuple[Dict[str, float], List[str]]:
    """返回 (date->close, 升序日期列表)。日期统一去横杠 8 位。"""
    rows = con.execute(
        "SELECT REPLACE(CAST(trade_date AS VARCHAR),'-','') AS d, close FROM index_daily "
        "WHERE CAST(ts_code AS VARCHAR)=? ORDER BY d",
        [ts_code],
    ).fetchall()
    m: Dict[str, float] = {}
    dates: List[str] = []
    for d, c in rows:
        ds = str(d or "").strip()
        if not ds or c is None:
            continue
        m[ds] = float(c)
        dates.append(ds)
    return m, dates


def _prev_map(closes: Dict[str, float], dates: List[str]) -> Dict[str, float]:
    """date -> 上一交易日收盘价（首日无前值不记录）。"""
    prev: Dict[str, float] = {}
    for i in range(1, len(dates)):
        prev[dates[i]] = closes[dates[i - 1]]
    return prev


def _bench_return(closes: Dict[str, float], prev: Dict[str, float], d: str) -> Optional[float]:
    c = closes.get(d)
    p = prev.get(d)
    if c is None or not p or p <= 0:
        return None
    return c / p - 1.0


def values_for_date(con: Any, trade_date: str) -> Dict[str, Any]:
    """用只读连接读取某交易日的基准收盘与当日收益（缺失留 None）。

    【安全】务必传入**只读连接**：本函数会在表/列缺失时抛异常，
    在写事务里执行会污染整条事务（DuckDB 语义），故引擎侧用 get_read_conn 调用。
    """
    d = str(trade_date or "").replace("-", "")
    out: Dict[str, Any] = {
        "bench_close": None, "bench_return": None,
        "bench2_close": None, "bench2_return": None,
    }
    if not d:
        return out
    try:
        hs_m, hs_d = _close_series(con, BENCH_HS300)
        c5_m, c5_d = _close_series(con, BENCH_CSI500)
    except Exception:  # noqa: BLE001
        return out
    hs_prev = _prev_map(hs_m, hs_d)
    c5_prev = _prev_map(c5_m, c5_d)
    out["bench_close"] = hs_m.get(d)
    out["bench_return"] = _bench_return(hs_m, hs_prev, d)
    out["bench2_close"] = c5_m.get(d)
    out["bench2_return"] = _bench_return(c5_m, c5_prev, d)
    return out


def backfill(con: Any, *, limit: int = 10000) -> Dict[str, Any]:
    """幂等补齐 equity 的基准列。返回 {updated, skipped, error}。"""
    out: Dict[str, Any] = {"updated": 0, "skipped": 0, "error": None}
    try:
        rows = con.execute(
            "SELECT trade_date, daily_pnl_pct FROM paper_equity_daily ORDER BY trade_date DESC LIMIT ?",
            [int(limit)],
        ).fetchall()
    except Exception as e:  # noqa: BLE001
        out["error"] = str(e)[:200]
        return out
    try:
        hs_m, hs_d = _close_series(con, BENCH_HS300)
        c5_m, c5_d = _close_series(con, BENCH_CSI500)
    except Exception as e:  # noqa: BLE001
        out["error"] = f"读取 index_daily 失败: {str(e)[:150]}"
        return out
    hs_prev = _prev_map(hs_m, hs_d)
    c5_prev = _prev_map(c5_m, c5_d)
    for trade_date, daily_pct in rows:
        d = str(trade_date or "").replace("-", "")
        if not d:
            continue
        try:
            eq = float(daily_pct) if daily_pct is not None else 0.0
        except (TypeError, ValueError):
            eq = 0.0
        br = _bench_return(hs_m, hs_prev, d)
        br2 = _bench_return(c5_m, c5_prev, d)
        if br is None and br2 is None:
            out["skipped"] += 1
            continue
        hs_close = hs_m.get(d)
        c5_close = c5_m.get(d)
        excess = (eq - br) if br is not None else None
        excess2 = (eq - br2) if br2 is not None else None
        try:
            con.execute(
                "UPDATE paper_equity_daily SET bench_close=?, bench_return=?, excess_return=?, "
                "bench2_close=?, bench2_return=?, excess2_return=? "
                "WHERE account_id='PAPER_MAIN' AND trade_date=?",
                [hs_close, br, excess, c5_close, br2, excess2, str(trade_date)],
            )
            out["updated"] += 1
        except Exception as e:  # noqa: BLE001
            out["error"] = str(e)[:200]
            break
    return out


def view(con: Any, *, limit: int = 500) -> List[Dict[str, Any]]:
    """给面板：净值 + 基准 + 累计超额（升序返回）。"""
    try:
        rows = con.execute(
            "SELECT trade_date, total_asset, cum_return, bench_close, bench_return, "
            "bench2_close, bench2_return FROM paper_equity_daily "
            "WHERE account_id='PAPER_MAIN' ORDER BY trade_date DESC LIMIT ?",
            [int(limit)],
        ).fetchall()
    except Exception:  # noqa: BLE001
        return []
    rows = list(reversed(rows))
    out: List[Dict[str, Any]] = []
    cum_hs = 1.0
    cum_c5 = 1.0
    hit_hs = False
    hit_c5 = False
    for r in rows:
        d = str(r[0] or "")
        ta = r[1]
        cr = r[2]
        br = r[4]
        br2 = r[6]
        if br is not None:
            cum_hs *= (1.0 + float(br))
            hit_hs = True
        if br2 is not None:
            cum_c5 *= (1.0 + float(br2))
            hit_c5 = True
        out.append({
            "date": d,
            "total_asset": ta,
            "cum_return": cr,
            "bench_hs300_cum": (cum_hs - 1.0) if hit_hs else None,
            "bench_csi500_cum": (cum_c5 - 1.0) if hit_c5 else None,
        })
    return out


def _self_test() -> None:
    import duckdb

    con = duckdb.connect(":memory:")
    con.execute("CREATE TABLE index_daily (ts_code VARCHAR, trade_date VARCHAR, close DOUBLE)")
    con.execute("CREATE TABLE paper_equity_daily (account_id VARCHAR, trade_date VARCHAR, "
                "daily_pnl_pct DOUBLE, bench_close DOUBLE, bench_return DOUBLE, excess_return DOUBLE, "
                "bench2_close DOUBLE, bench2_return DOUBLE, excess2_return DOUBLE, cum_return DOUBLE, total_asset DOUBLE)")
    for d, c in [("20261218", 100.0), ("20261221", 101.0), ("20261222", 100.0)]:
        con.execute("INSERT INTO index_daily VALUES ('000300.SH', ?, ?)", [d, c])
        con.execute("INSERT INTO index_daily VALUES ('000905.SH', ?, ?)", [d, c * 2])
    con.execute("INSERT INTO paper_equity_daily (account_id, trade_date, daily_pnl_pct, total_asset, cum_return) VALUES "
                "('PAPER_MAIN','20261222',0.01,3000000,0.01)")
    r = backfill(con)
    row = con.execute("SELECT bench_return, excess_return, bench2_return FROM paper_equity_daily").fetchone()
    assert r["updated"] == 1, r
    assert abs(row[0] - (100.0 / 101.0 - 1.0)) < 1e-9, row
    assert abs(row[1] - (0.01 - row[0])) < 1e-9, row
    print("[benchmark] self-test OK | HS300/CSI500 return + excess verified")


if __name__ == "__main__":
    _self_test()
