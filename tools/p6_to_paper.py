# -*- coding: utf-8 -*-
"""tools/p6_to_paper.py — 把 P6 中线池候选喂进模拟盘（买入），并可选现生成产物

用法：
  python tools\\p6_to_paper.py                 # 用最新 P6 产物喂入模拟盘（买入）
  python tools\\p6_to_paper.py --dry-run       # 只预览将买入什么，不落库
  python tools\\p6_to_paper.py --build         # 产物缺失/需刷新时，先只读取数生成再喂入
  python tools\\p6_to_paper.py --build --asof 2026-12-17 --limit 500
  python tools\\p6_to_paper.py --json          # 机读输出

红线：本工具只读主库生成产物、调用模拟盘 on_signals("p6_midterm", rows) 走既有买入/门禁链路；
不写主库、不改任何策略参数；卖出沿用 engine 既有出场引擎。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import List, Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.paper_trading import p6_bridge  # noqa: E402


def _build_artifact(args) -> Optional[dict]:
    from core.midterm.config import P6Config
    from core.midterm.p6 import build_p6_candidates, write_artifact

    cfg = P6Config(universe_limit=max(1, int(args.limit)), min_grade=str(args.min_grade).upper(),
                   stage_require_s2=(not bool(args.no_s2_only)))
    codes = [c.strip() for c in str(args.codes or "").split(",") if c.strip()] or None
    try:
        from data.db_core import get_read_conn

        with get_read_conn(read_only=True, max_wait_sec=10.0) as con:
            report = build_p6_candidates(con, cfg=cfg, codes=codes, asof=(args.asof or None))
    except Exception as e:  # noqa: BLE001
        print(f"[p6_to_paper] 取数失败: {e}", file=sys.stderr)
        return None
    try:
        path = write_artifact(report, out_dir=(args.out_dir or None))
        print(f"[p6_to_paper] 已生成产物: {path}（candidates={report.get('count')}）", file=sys.stderr)
    except Exception as e:  # noqa: BLE001
        print(f"[p6_to_paper] 写产物失败（继续用内存 report 喂入）: {e}", file=sys.stderr)
    return report


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="P6 中线池 → 模拟盘买入（命中率由 attribution 按 P6-xx 统计）")
    ap.add_argument("--dry-run", action="store_true", help="只预览将买入什么，不落库")
    ap.add_argument("--build", action="store_true", help="先只读取数生成最新 P6 产物，再喂入")
    ap.add_argument("--asof", default="", help="截止日期（--build 时用）")
    ap.add_argument("--limit", type=int, default=500, help="股票池上限（--build 时用）")
    ap.add_argument("--codes", default="", help="逗号分隔 ts_code（--build 时用）")
    ap.add_argument("--min-grade", default="B", choices=["A", "B", "C", "D"], help="最低质量档（--build 时用）")
    ap.add_argument("--no-s2-only", action="store_true", help="关闭『只在 S2 家族做多』（--build 时用）")
    ap.add_argument("--out-dir", default="", help="产物目录（默认 data/runtime/p6_midterm）")
    ap.add_argument("--json", action="store_true", help="机读输出")
    args = ap.parse_args(argv)

    report = _build_artifact(args) if args.build else None
    out_dir = args.out_dir or None
    res = p6_bridge.feed(report, out_dir=out_dir, dry_run=bool(args.dry_run))

    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=1, default=str))
    elif args.dry_run:
        prev = res.get("preview") or []
        print(f"[dry-run] pool={res.get('pool')} 候选={res.get('rows')} as_of={res.get('as_of')}")
        for p in prev[:30]:
            print(f"  {p.get('code')}  价 {p.get('price')}  战法 {p.get('战法')}")
    else:
        print(f"[买入] pool={res.get('pool')} 买入={res.get('bought')} 跳过={res.get('skipped')} "
              f"reason={res.get('reason')}")

    # 命中率提示：正确率由 attribution 按 P6-01/02/03 聚合，可用 paper 归因命令/页面查看
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
