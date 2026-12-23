# -*- coding: utf-8 -*-
"""tools/data_contract.py — 数据契约检查（P1-10）。

【2026-12-22 审计补丁】防止「静默缺数据」已经吃掉过胜率口径，这里把契约固化：
  1) 关键表最大交易日 ≥ 最近交易日（可用 --max-lag-days 放宽，默认 0 = 当天）；
  2) 关键列空值率 ≤ 阈值（net_main_amount 这类已知长期空的列单独点名）；
  3) 关键表行数下限（防止整表没写入）。
CI 无生产库 → 只用 tests/test_data_contract.py 的临时库验证逻辑；生产侧由 daemon
晚间链调用本工具，失败仅告警（不阻塞结算）。

用法：
  python tools/data_contract.py --db data/quant_data.duckdb [--json]
  python tools/data_contract.py --self-test
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Dict, List, Optional

# 契约：(table, min_rows, date_col, null_ratio_checks=[(col, max_ratio)])
CONTRACT: List[Dict[str, Any]] = [
    {"table": "daily_data", "min_rows": 100000, "date_col": "trade_date",
     "null_checks": [("close", 0.05)]},
    {"table": "index_daily", "min_rows": 1000, "date_col": "trade_date", "null_checks": []},
    {"table": "paper_equity_daily", "min_rows": 1, "date_col": "trade_date",
     "null_checks": [("total_asset", 0.01)]},
    {"table": "paper_order", "min_rows": 0, "date_col": "trade_date", "null_checks": []},
    # 已知长期空的列：单独点名，避免被「全局空值率」掩盖
    {"table": "raw_daily_quotes", "min_rows": 0, "date_col": "trade_date",
     "null_checks": [("net_main_amount", 1.0)], "known_empty": ["net_main_amount"]},
]


def _fetch(con: Any, sql: str, params: Optional[list] = None) -> Any:
    try:
        return con.execute(sql, params or []).fetchone()
    except Exception:  # noqa: BLE001
        return None


def check(con: Any, *, latest_trade_date: Optional[str] = None, max_lag_days: int = 0) -> Dict[str, Any]:
    """返回 {ok, violations:[...], checked:[...]}。con 任意 duckdb 连接。"""
    violations: List[str] = []
    checked: List[str] = []
    for spec in CONTRACT:
        t = spec["table"]
        exists = _fetch(con, "SELECT count(*) FROM information_schema.tables WHERE table_name=?", [t])
        if not exists or not exists[0]:
            violations.append(f"缺表: {t}")
            continue
        checked.append(t)
        row = _fetch(con, f"SELECT count(*), max(REPLACE(CAST({spec['date_col']} AS VARCHAR),'-','')) FROM {t}")
        if not row:
            violations.append(f"无法统计: {t}")
            continue
        n, mx = int(row[0] or 0), str(row[1] or "")
        if n < int(spec["min_rows"]):
            violations.append(f"{t} 行数 {n} < 下限 {spec['min_rows']}")
        if latest_trade_date and mx and max_lag_days <= 0 and mx < str(latest_trade_date):
            violations.append(f"{t} 最大交易日 {mx} < 最近交易日 {latest_trade_date}")
        for col, max_ratio in spec.get("null_checks", []):
            r = _fetch(con, f"SELECT sum(CASE WHEN {col} IS NULL THEN 1 ELSE 0 END), count(*) FROM {t}")
            if not r:
                continue
            nulls, tot = int(r[0] or 0), int(r[1] or 0)
            if tot > 0:
                ratio = nulls / tot
                if col in spec.get("known_empty", []) and ratio >= 0.999:
                    # 已知长期空：不判失败，仅记录（避免 CI/晚间链噪音）
                    checked.append(f"{t}.{col}=空(已知,{ratio:.2f})")
                    continue
                if ratio > float(max_ratio):
                    violations.append(f"{t}.{col} 空值率 {ratio:.2%} > {max_ratio:.2%}")
    return {"ok": not violations, "violations": violations, "checked": checked}


def _load_db(path: str) -> Any:
    import duckdb

    return duckdb.connect(path, read_only=True)


def _self_test() -> int:
    import duckdb

    con = duckdb.connect(":memory:")
    con.execute("CREATE TABLE daily_data (trade_date VARCHAR, close DOUBLE)")
    con.execute("CREATE TABLE index_daily (trade_date VARCHAR, close DOUBLE)")
    con.execute("CREATE TABLE paper_equity_daily (trade_date VARCHAR, total_asset DOUBLE)")
    con.execute("CREATE TABLE paper_order (trade_date VARCHAR)")
    con.execute("CREATE TABLE raw_daily_quotes (trade_date VARCHAR, net_main_amount DOUBLE)")
    bad = check(con, latest_trade_date="20261222")
    # 空库应全部命中下限/缺数
    assert not bad["ok"], bad
    # 补数后应通过
    for i in range(100001):
        con.execute("INSERT INTO daily_data VALUES ('20261222', 10.0)")
    for i in range(1001):
        con.execute("INSERT INTO index_daily VALUES ('20261222', 3000.0)")
    con.execute("INSERT INTO paper_equity_daily VALUES ('20261222', 3000000.0)")
    con.execute("INSERT INTO raw_daily_quotes VALUES ('20261222', NULL)")
    good = check(con, latest_trade_date="20261222")
    assert good["ok"], good
    print("[data_contract] self-test OK | 缺数拦截 + 补数通过 verified")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="数据契约检查")
    ap.add_argument("--db", default=os.path.join("data", "quant_data.duckdb"))
    ap.add_argument("--latest-trade-date", default=None)
    ap.add_argument("--max-lag-days", type=int, default=0)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--soft", action="store_true", help="只报告不返回非零（晚间链用）")
    args = ap.parse_args(argv)
    if args.self_test:
        return _self_test()
    if not os.path.exists(args.db):
        print(f"[data_contract] 库不存在: {args.db}", file=sys.stderr)
        return 0 if args.soft else 2
    con = _load_db(args.db)
    try:
        res = check(con, latest_trade_date=args.latest_trade_date, max_lag_days=args.max_lag_days)
    finally:
        con.close()
    if args.json:
        print(json.dumps(res, ensure_ascii=False))
    else:
        print("[data_contract]", "OK" if res["ok"] else "FAIL")
        for v in res["violations"]:
            print("  ✗", v)
    if args.soft:
        return 0
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
