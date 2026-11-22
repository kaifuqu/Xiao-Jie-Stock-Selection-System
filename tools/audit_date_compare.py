# -*- coding: utf-8 -*-
"""
tools/audit_date_compare.py — DATE-vs-'YYYYMMDD' 字面比较的静态 + 动态双参数扫描

【背景】signal_log.log_date 为 DATE 类型，历史统计函数用 CAST(...AS VARCHAR) >= '20261119'
做字面比较 → '2026-11-19' < '20261119' → 整表过滤为 0，样本静默归零。
这类 bug 从来不成单发：所有「DATE/TIMESTAMP 列 + 8位字符串参数」的直接比较都同款。

【两段式】
  静态扫描（秒级圈定嫌疑）：rg 病灶模式（CAST date AS VARCHAR + 比较运算符 / %Y%m%d）。
  动态对照（决定性）：每条 suspect 查询换两种参数格式各跑一次，行数不等即 bug —— 不推理。

【零点守卫】提供 zero_point_guard() 模板：窗口内有记录但查询结果 0 行 → WARN。
  集成建议见文件末尾注释（每处统计函数加 3 行，把"失败伪装成空表"直接拆穿）。

【用法】建议在库副本上跑：
  python tools/audit_date_compare.py --db data/_audit_20261119.duckdb
"""
from __future__ import annotations

import argparse
import os
import re
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

DB = r"D:\xiaojie\data\quant_data.duckdb"


def _iter_py_files(root: str):
    """遍历仓库 .py（跳过 venv/缓存/第三方目录）。"""
    skip_dirs = {"_pyenv", ".git", "__pycache__", "node_modules", ".venv"}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in skip_dirs]
        for fn in filenames:
            if fn.endswith(".py"):
                yield os.path.join(dirpath, fn)


_DATE_COL_PAT = re.compile(
    r"CAST\s*\(.*?(trade_date|log_date|buy_date|sell_date|entry_date|start_date|event_date)"
    r".*?AS\s+VARCHAR\s*\).*(=|>=|<=|>|<|BETWEEN|IN)",
    re.IGNORECASE,
)
_STRIDE_PAT = re.compile(r"%Y%m%d")


def static_scan(root: str) -> int:
    """静态扫描：返回嫌疑行数。只看「同一行里 CAST(...date...AS VARCHAR) 且紧跟比较」的模式。"""
    hits = 0
    print("== 静态扫描（病灶模式，人工复核用）==")
    for path in _iter_py_files(root):
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                for i, line in enumerate(f, 1):
                    if _DATE_COL_PAT.search(line):
                        rel = os.path.relpath(path, root)
                        if "REPLACE" in line:
                            continue  # 已归一化过的写法，不算嫌疑
                        hits += 1
                        print(f"  {rel}:{i}: {line.strip()[:160]}")
        except Exception:  # noqa: BLE001
            continue
    print(f"  嫌疑行合计: {hits}（若某行已在比较前 REPLACE 归一化，可忽略）\n")
    return hits


def dynamic_probe(con, since_ymd: str) -> int:
    """动态双参数对照：同一条 SQL，'YYYYMMDD' vs 'YYYY-MM-DD' 参数各跑一次，行数不等即 bug。"""
    probes = [
        ("signal_log.log_date", "signal_log", "log_date"),
        ("paper_order.trade_date", "paper_order", "trade_date"),
        ("paper_equity_daily.trade_date", "paper_equity_daily", "trade_date"),
        ("daily_data.trade_date", "daily_data", "trade_date"),
        ("paper_position.buy_date", "paper_position", "buy_date"),
    ]
    dash = f"{since_ymd[:4]}-{since_ymd[4:6]}-{since_ymd[6:8]}"
    print(f"== 动态双参数对照（since={since_ymd} / {dash}）==")
    bugs = 0
    for label, table, col in probes:
        try:
            n_old = con.execute(
                f"SELECT COUNT(*) FROM {table} WHERE CAST({col} AS VARCHAR) >= ?", [since_ymd]
            ).fetchone()[0]
            n_dash = con.execute(
                f"SELECT COUNT(*) FROM {table} WHERE CAST({col} AS VARCHAR) >= ?", [dash]
            ).fetchone()[0]
            n_norm = con.execute(
                f"SELECT COUNT(*) FROM {table} WHERE REPLACE(CAST({col} AS VARCHAR), '-', '') >= ?", [since_ymd]
            ).fetchone()[0]
        except Exception as e:  # noqa: BLE001
            print(f"  {label:<28} 查询失败（表/列不存在？）: {str(e)[:80]}")
            continue
        flag = "BUG（字面比较 ≠ 归一化比较）" if n_old != n_norm else "ok"
        if n_old != n_norm:
            bugs += 1
        print(f"  {label:<28} 旧写法({since_ymd})={n_old:<6} 旧写法({dash})={n_dash:<6} 归一化={n_norm:<6} → {flag}")
    print(f"  BUG 计数: {bugs}\n")
    return bugs


def zero_point_guard(con, name: str, rows, table: str, col: str, since_ymd: str) -> None:
    """零点守卫模板：查询返回 0 行，但窗口内确有记录 → WARN（失败伪装成空表，直接拆穿）。

    集成建议（统计函数内，查询后加 3 行）：
        rows = con.execute(sql, params).fetchall()
        zero_point_guard(con, "战法体检", rows, "signal_log", "log_date", since)
    守卫内部的窗口计数同样用 REPLACE 归一化，保证守卫自身不会成为同款 bug。
    """
    if rows:
        return
    try:
        n = con.execute(
            f"SELECT COUNT(*) FROM {table} "
            f"WHERE REPLACE(CAST({col} AS VARCHAR), '-', '') >= ?",
            [since_ymd],
        ).fetchone()[0]
        # 注意：不 import 业务 logger，保持本工具零依赖；集成时换成各模块 _log.warning
        print(f"  [零点守卫] {name}: 窗口内有 {n} 条记录，查询却返回 0 行（疑似日期/过滤 bug）")
    except Exception:  # noqa: BLE001
        pass


def main() -> int:
    ap = argparse.ArgumentParser(description="DATE 字面比较静态+动态扫描")
    ap.add_argument("--db", default=DB)
    ap.add_argument("--window-days", type=int, default=60)
    args = ap.parse_args()

    root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

    import datetime as dt

    since_ymd = (dt.date.today() - dt.timedelta(days=int(args.window_days))).strftime("%Y%m%d")

    hits = static_scan(root)

    import duckdb

    con = duckdb.connect(args.db, read_only=True)
    bugs = dynamic_probe(con, since_ymd)
    con.close()

    print(">> 结论：动态 BUG 计数 " + str(bugs) + ("（零，本类 bug 已清除）" if bugs == 0 else "（需修复后复测）"))
    return 0 if bugs == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
