# -*- coding: utf-8 -*-
"""core/midterm/bars.py — 只读日线取数（列自适应，缺列降级）

小杰主库是 DuckDB 单写者的 daily_data 表。P6 只读它做事后分析，绝不写库、不抢写锁。

容错设计（比「写死 SELECT 列名」更耐脏）：
- 先读 information_schema 拿到真实列名，据此拼 SELECT（open 缺则回退 close，vol 与 volume 皆可）；
- ts_code / 日期两端做归一化，兼容 'YYYY-MM-DD' 与 'YYYYMMDD' 混存；
- 任何异常一律返回空结果，绝不把异常抛给主流程。

红线：只有 read 语义；调用方负责传入只读连接（data.db_core.get_read_conn）。
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Sequence


def normalize_date(d: Any) -> str:
    """统一为 'YYYY-MM-DD'（与 stage/bench 映射键一致）；未知格式原样返回。"""
    s = str(d or "").replace("-", "").split(" ")[0].strip()
    if len(s) >= 8 and s[:8].isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return str(d or "")


def _f(v: Any) -> Optional[float]:
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def table_columns(con, table: str = "daily_data") -> set:
    try:
        rows = con.execute(
            "select column_name from information_schema.columns where table_name = ?", [table]
        ).fetchall()
        return {str(r[0]).lower() for r in rows}
    except Exception:  # noqa: BLE001
        return set()


def _pick(cols: set, *names: str) -> Optional[str]:
    for n in names:
        if n in cols:
            return n
    return None


def latest_trade_date(con) -> Optional[str]:
    try:
        row = con.execute("select max(trade_date) from daily_data").fetchone()
        return str(row[0]) if row and row[0] is not None else None
    except Exception:  # noqa: BLE001
        return None


def load_bars(con, ts_code: str, lookback: int = 300) -> List[Dict[str, Any]]:
    """取某票最近 lookback 根日线（升序）。列缺失自动降级；失败返回 []。"""
    if not ts_code:
        return []
    cols = table_columns(con)
    if not cols:
        return []
    open_expr = "open" if "open" in cols else "close"
    vol_col = _pick(cols, "vol", "volume")
    if vol_col is None:
        return []
    select = (
        f"select trade_date as d, {open_expr} as o, high as h, low as l, close as c, {vol_col} as v "
        "from daily_data where ts_code = ? order by trade_date desc limit ?"
    )
    try:
        rows = con.execute(select, [ts_code, int(lookback)]).fetchall()
    except Exception:  # noqa: BLE001
        return []
    rows = rows[::-1]  # 升序
    out: List[Dict[str, Any]] = []
    for r in rows:
        close = _f(r[4])
        if close is None:
            continue
        out.append({
            "date": normalize_date(r[0]),
            "open": _f(r[1]),
            "high": _f(r[2]),
            "low": _f(r[3]),
            "close": close,
            "volume": _f(r[5]) or 0.0,
        })
    return out


def load_universe_codes(con, limit: int = 500) -> List[str]:
    """默认股票池：最近交易日按成交额（amount）从高到低的 N 只（限流、控制耗时）。"""
    last = latest_trade_date(con)
    if not last:
        return []
    try:
        rows = con.execute(
            "select ts_code, amount from daily_data where trade_date = ? order by amount desc limit ?",
            [last, int(limit)],
        ).fetchall()
        return [str(r[0]) for r in rows if r and r[0]]
    except Exception:  # noqa: BLE001
        try:
            rows = con.execute(
                "select distinct ts_code from daily_data where trade_date = ? limit ?",
                [last, int(limit)],
            ).fetchall()
            return [str(r[0]) for r in rows if r and r[0]]
        except Exception:  # noqa: BLE001
            return []


def load_index_bars(con, ts_code: str, lookback: int = 300) -> List[Dict[str, Any]]:
    """从 index_daily 表取指数日线（daily_data 里没有指数时用）；列缺失/异常返回 []。"""
    if not ts_code:
        return []
    cols = table_columns(con, "index_daily")
    if not cols or "trade_date" not in cols or "close" not in cols:
        return []
    code_col = "ts_code" if "ts_code" in cols else ("index_code" if "index_code" in cols else None)
    if not code_col:
        return []
    open_expr = "open" if "open" in cols else "close"
    high_expr = "high" if "high" in cols else "close"
    low_expr = "low" if "low" in cols else "close"
    vol_col = _pick(cols, "vol", "volume")
    vol_expr = vol_col if vol_col else "NULL"
    select = (
        f"select trade_date as d, {open_expr} as o, {high_expr} as h, {low_expr} as l, close as c, {vol_expr} as v "
        f"from index_daily where {code_col} = ? order by trade_date desc limit ?"
    )
    try:
        rows = con.execute(select, [ts_code, int(lookback)]).fetchall()
    except Exception:  # noqa: BLE001
        return []
    rows = rows[::-1]
    out: List[Dict[str, Any]] = []
    for r in rows:
        close = _f(r[4])
        if close is None:
            continue
        out.append({
            "date": normalize_date(r[0]),
            "open": _f(r[1]),
            "high": _f(r[2]),
            "low": _f(r[3]),
            "close": close,
            "volume": _f(r[5]) or 0.0,
        })
    return out


def load_bench(con, bench_code: str = "000300.SH", lookback: int = 300) -> Dict[str, float]:
    """基准（默认沪深300）date→close 映射；先查 daily_data，空则回落 index_daily；都没有返回 {}。"""
    bars = load_bars(con, bench_code, lookback)
    if not bars:
        bars = load_index_bars(con, bench_code, lookback)
    return {b["date"]: b["close"] for b in bars}


__all__ = [
    "normalize_date", "table_columns", "latest_trade_date", "load_bars", "load_index_bars",
    "load_universe_codes", "load_bench",
]
