# -*- coding: utf-8 -*-
"""tools/p6_midterm.py — P6 中线/波段持仓池：盘后生成只读候选产物（不改评分/不下单）

用法：
  python tools\\p6_midterm.py                       # 默认最近交易日成交额前 500 只
  python tools\\p6_midterm.py --limit 200
  python tools\\p6_midterm.py --codes 600000.SH,000300.SH
  python tools\\p6_midterm.py --file codes.txt --min-grade A
  python tools\\p6_midterm.py --asof 2026-12-17 --no-s2-only

产物：data/runtime/p6_midterm/YYYY-MM-DD.json（只读；由 ui/pages/4_中线池.py 渲染）
红线：只读主库（get_read_conn），不写库、不改策略参数、不进入下单路径。
"""
from __future__ import annotations

import argparse
import os
import sys
from typing import List, Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.midterm.config import P6Config  # noqa: E402
from core.midterm.p6 import build_p6_candidates, write_artifact  # noqa: E402


def _read_codes(args) -> List[str]:
    codes: List[str] = []
    if args.codes:
        codes = [c.strip() for c in str(args.codes).split(",") if c.strip()]
    if args.file and not codes:
        try:
            with open(args.file, encoding="utf-8") as f:
                for line in f:
                    codes.extend([c.strip() for c in line.replace(",", " ").split() if c.strip()])
        except OSError as e:
            print(f"[p6_midterm] 读取 codes 文件失败: {e}", file=sys.stderr)
    return codes


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="P6 中线池候选生成（只读产物）")
    ap.add_argument("--codes", default="", help="逗号分隔 ts_code 列表（可选）")
    ap.add_argument("--file", default="", help="从文件读取 ts_code（每行一个或逗号分隔）")
    ap.add_argument("--limit", type=int, default=500, help="默认股票池上限（成交额降序）")
    ap.add_argument("--asof", default="", help="截止日期（YYYY-MM-DD 或 YYYYMMDD）")
    ap.add_argument("--min-grade", default="B", choices=["A", "B", "C", "D"], help="最低质量档")
    ap.add_argument("--no-s2-only", action="store_true", help="关闭『只在 S2 家族做多』阶段闸")
    ap.add_argument("--out-dir", default="", help="产物输出目录（默认 data/runtime/p6_midterm）")
    args = ap.parse_args(argv)

    codes = _read_codes(args)
    cfg = P6Config(universe_limit=max(1, int(args.limit)), min_grade=str(args.min_grade).upper(),
                   stage_require_s2=(not bool(args.no_s2_only)))

    try:
        from data.db_core import get_read_conn

        with get_read_conn(read_only=True, max_wait_sec=10.0) as con:
            report = build_p6_candidates(con, cfg=cfg, codes=(codes or None),
                                         asof=(args.asof or None))
    except Exception as e:  # noqa: BLE001
        print(f"[p6_midterm] 取数失败: {e}", file=sys.stderr)
        return 3

    path = write_artifact(report, out_dir=(args.out_dir or None))
    print(f"[p6_midterm] as_of={report.get('as_of')} scanned={report.get('scanned')} "
          f"candidates={report.get('count')} -> {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
