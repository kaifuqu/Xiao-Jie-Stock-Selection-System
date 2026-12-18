# -*- coding: utf-8 -*-
"""core/p6_longterm/build.py — P6 中长期低换手池：只读取数 → 组装 4 子池产物 JSON

流程：get_read_conn（只读）→ 取最新交易日截面（daily_data 预计算列）+ LEFT JOIN stock_basic
（名称/行业）→ 调 screener.screen_all → 写 data/runtime/p6_longterm/YYYYMMDD.json。

红线：只读主库、不写库；缺列自动跳过（不抛）；任何单池异常不影响其它池；尊重 DuckDB 单写者。
产物是只读快照，供桥接（桥 → on_signals("p6_longterm")）与只读页面渲染。
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from typing import Any, Dict, List, Optional

from . import screener

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DEFAULT_OUT_DIR = os.path.join(ROOT, "data", "runtime", "p6_longterm")

# daily_data 里要取的列（缺列自动剔除）
_NEEDED_COLS = [
    "ts_code", "trade_date", "open", "high", "low", "close", "pre_close", "pct_chg",
    "vol", "amount", "turnover_rate_f", "vol_ratio", "pe_ttm", "pb", "ps_ttm", "dv_ratio",
    "total_mv", "circ_mv", "ma5", "ma10", "ma20", "ma60", "ma120", "ma250",
    "ma20_slope_5", "atr_pct", "bias_20", "rsi_14", "high_20", "low_60",
    "net_main_amount", "net_elg_amount",
]


def _table_cols(con, table: str) -> set:
    try:
        rows = con.execute(
            "select column_name from information_schema.columns where table_name = ?", [table]
        ).fetchall()
        return {str(r[0]) for r in rows}
    except Exception:
        return set()


def load_snapshot(con, asof: Optional[str] = None):
    """取最新交易日（或 asof）截面 DataFrame，LEFT JOIN stock_basic 名称/行业。"""
    import pandas as pd

    latest = asof
    if not latest:
        latest = con.execute("select max(trade_date) from daily_data").fetchone()[0]
    cols = _table_cols(con, "daily_data")
    use = [c for c in _NEEDED_COLS if c in cols]
    if "ts_code" not in use or "close" not in use:
        return None, None
    sql = "select " + ", ".join(use) + " from daily_data where trade_date = ?"
    df = con.execute(sql, [latest]).fetchdf()
    df["trade_date"] = str(latest)

    # 名称/行业（stock_basic: ts_code, name, industry）
    sb = _table_cols(con, "stock_basic")
    name_cols = [c for c in ("ts_code", "name", "industry") if c in sb]
    if "ts_code" in name_cols and ("name" in name_cols or "industry" in name_cols):
        try:
            basic = con.execute("select " + ", ".join(name_cols) + " from stock_basic").fetchdf()
            df = df.merge(basic, on="ts_code", how="left", suffixes=("", "_sb"))
        except Exception:
            pass
    return df, str(latest)


def build(con=None, *, asof: Optional[str] = None, cfg: Optional[Dict[str, Any]] = None,
          out_dir: Optional[str] = None) -> Dict[str, Any]:
    """组装 4 子池产物 dict（不写盘）。con 缺省则自建只读连接。"""
    own = con is None
    if own:
        from data.db_core import get_read_conn
        cm = get_read_conn(read_only=True, max_wait_sec=10.0)
        con = cm.__enter__()
    try:
        df, latest = load_snapshot(con, asof=asof)
    finally:
        if own:
            try:
                cm.__exit__(None, None, None)
            except Exception:
                pass
    if df is None or len(df) == 0:
        return {"as_of": asof, "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "count": 0, "count_total": 0, "sub_pools": {}, "advisory_only": True,
                "reason": "NO_DATA"}

    base_cfg = {**screener.DEFAULT_CFG, **(cfg or {})}
    sub = screener.screen_all(df, base_cfg)

    pools: Dict[str, Any] = {}
    count_total = 0
    for sid, items in sub.items():
        pools[sid] = {"label": screener.SUB_POOLS.get(sid, ""), "count": len(items), "items": items}
        count_total += len(items)

    return {
        "as_of": latest,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "universe": int(len(df)),
        "count_total": int(count_total),
        "sub_pools": pools,
        "config": {k: base_cfg.get(k) for k in (
            "top_n", "min_top_n", "min_amount_k", "min_circ_mv_wan", "max_turnover",
            "max_atr_pct", "max_per_industry")},
        "advisory_only": True,
        "not_trade_advice": True,
        "disclaimer": "P6 中长期池仅为候选/风险参考，不构成买卖建议；默认停用+影子先行。",
    }


def write_artifact(report: Dict[str, Any], out_dir: Optional[str] = None) -> str:
    out_dir = out_dir or DEFAULT_OUT_DIR
    os.makedirs(out_dir, exist_ok=True)
    tag = str(report.get("as_of") or datetime.now().strftime("%Y%m%d")).replace("-", "")
    path = os.path.join(out_dir, f"{tag}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1, default=str)
    return path


__all__ = ["DEFAULT_OUT_DIR", "load_snapshot", "build", "write_artifact"]
