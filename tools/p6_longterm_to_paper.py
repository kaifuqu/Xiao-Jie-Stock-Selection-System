# -*- coding: utf-8 -*-
"""tools/p6_longterm_to_paper.py — 把 P6 中长期 4 子池喂进模拟盘（买入）

用法：
  python tools\\p6_longterm_to_paper.py                 # 用最新产物喂入模拟盘（买入）
  python tools\\p6_longterm_to_paper.py --dry-run       # 只预览将买入什么，不落库
  python tools\\p6_longterm_to_paper.py --build         # 先只读取数生成最新产物再喂入
  python tools\\p6_longterm_to_paper.py --build --asof 2026-12-17 --top-n 20
  python tools\\p6_longterm_to_paper.py --json

红线：本工具只读主库生成产物、调用模拟盘 on_signals("p6_longterm") 走既有买入/门禁链路；
不写主库、不改策略参数；卖出沿用 engine 既有出场引擎。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import List, Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.paper_trading import p6_longterm_bridge  # noqa: E402
from core.p6_longterm.screener import DEFAULT_CFG  # noqa: E402


def _build_report(args) -> Optional[dict]:
    from core.p6_longterm.build import build, write_artifact

    cfg = dict(DEFAULT_CFG)
    if args.top_n is not None:
        cfg["top_n"] = max(1, int(args.top_n))
    try:
        report = build(asof=(args.asof or None), cfg=cfg, out_dir=(args.out_dir or None))
        try:
            path = write_artifact(report, out_dir=(args.out_dir or None))
            print(f"[p6_longterm] 已生成产物: {path}", file=sys.stderr)
        except Exception as e:  # noqa: BLE001
            print(f"[p6_longterm] 写产物失败（用内存 report 继续）: {e}", file=sys.stderr)
        return report
    except Exception as e:  # noqa: BLE001
        print(f"[p6_longterm] 取数失败: {e}", file=sys.stderr)
        return None


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="P6 中长期 4 子池 → 模拟盘买入（命中率按 P6L-0x 统计）")
    ap.add_argument("--dry-run", action="store_true", help="只预览，不落库")
    ap.add_argument("--build", action="store_true", help="先只读取数生成产物再喂入")
    ap.add_argument("--asof", default="", help="截止交易日（--build 时用）")
    ap.add_argument("--top-n", type=int, default=None, help="每子池最多候选数（--build 时用）")
    ap.add_argument("--out-dir", default="", help="产物目录")
    ap.add_argument("--json", action="store_true", help="机读输出")
    args = ap.parse_args(argv)

    report = _build_report(args) if args.build else None
    out_dir = args.out_dir or None
    res = p6_longterm_bridge.feed(report, out_dir=out_dir, dry_run=bool(args.dry_run))

    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=1, default=str))
    elif args.dry_run:
        prev = res.get("preview") or []
        print(f"[dry-run] pool={res.get('pool')} 候选={res.get('rows')} as_of={res.get('as_of')}")
        for p in prev[:40]:
            print(f"  {p.get('code')}  价 {p.get('price')}  战法 {p.get('战法')}")
    else:
        print(f"[买入] pool={res.get('pool')} 买入={res.get('bought')} 跳过={res.get('skipped')} "
              f"reason={res.get('reason')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
