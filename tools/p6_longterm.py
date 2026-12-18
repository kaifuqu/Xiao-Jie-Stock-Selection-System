# -*- coding: utf-8 -*-
"""tools/p6_longterm.py — P6 中长期 4 子池：盘后生成只读候选产物（不改评分/不下单）

用法：
  python tools\\p6_longterm.py                 # 最新交易日、默认门槛
  python tools\\p6_longterm.py --asof 2026-12-17
  python tools\\p6_longterm.py --top-n 20 --min-amount-k 80000
产物：data/runtime/p6_longterm/YYYY-MM-DD.json（只读；仅供桥接/页面渲染）
红线：只读主库（get_read_conn），不写主库、不改策略参数、不进入下单路径。
"""
from __future__ import annotations

import argparse
import os
import sys
from typing import List, Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.p6_longterm.build import build, write_artifact, DEFAULT_OUT_DIR  # noqa: E402
from core.p6_longterm.screener import DEFAULT_CFG  # noqa: E402


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="P6 中长期 4 子池产物生成（只读）")
    ap.add_argument("--asof", default="", help="截止交易日（缺省最新）")
    ap.add_argument("--top-n", type=int, default=None, help="每子池最多候选数")
    ap.add_argument("--min-amount-k", type=float, default=None, help="成交额门槛（千元）")
    ap.add_argument("--min-circ-mv-wan", type=float, default=None, help="流通市值门槛（万元）")
    ap.add_argument("--out-dir", default="", help="产物目录")
    args = ap.parse_args(argv)

    cfg = dict(DEFAULT_CFG)
    if args.top_n is not None:
        cfg["top_n"] = max(1, int(args.top_n))
    if args.min_amount_k is not None:
        cfg["min_amount_k"] = float(args.min_amount_k)
    if args.min_circ_mv_wan is not None:
        cfg["min_circ_mv_wan"] = float(args.min_circ_mv_wan)

    try:
        report = build(asof=(args.asof or None), cfg=cfg, out_dir=(args.out_dir or None))
    except Exception as e:  # noqa: BLE001
        print(f"[p6_longterm] 取数/组装失败: {e}", file=sys.stderr)
        return 3

    try:
        path = write_artifact(report, out_dir=(args.out_dir or None))
    except Exception as e:  # noqa: BLE001
        print(f"[p6_longterm] 写产物失败: {e}", file=sys.stderr)
        return 4

    pools = report.get("sub_pools") or {}
    counts = {k: v.get("count") for k, v in pools.items()}
    print(f"[p6_longterm] as_of={report.get('as_of')} universe={report.get('universe')} "
          f"total={report.get('count_total')} pools={counts} -> {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
