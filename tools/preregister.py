"""tools/preregister.py — 预注册账本 CLI（登记 / 列表 / 校验）。

用法：
  # 登记（先写死假设+判据+样本区间，再跑评估）
  python tools\\preregister.py --register --hypothesis "P4-06 在趋势向上 regime 有效" ^
      --criteria '{"min_trades":80,"min_independent_days":30}' --strategy P4-06 ^
      --sample-start 2026-09-01 --sample-end 2026-12-17 --rule-version v2026-12-01A

  # 列表
  python tools\\preregister.py --list

  # 校验：是否存在覆盖本策略/样本区间的预注册记录
  python tools\\preregister.py --verify --strategy P4-06 --sample-start 2026-09-01 --sample-end 2026-12-17
"""

from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.validation import preregistration as pr  # noqa: E402


def _parse_json(s: str, name: str):
    if not s:
        return None
    try:
        return json.loads(s)
    except ValueError as e:
        print(f"[preregister] {name} 不是合法 JSON: {e}", file=sys.stderr)
        raise SystemExit(3)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="预注册账本 CLI")
    ap.add_argument("--register", action="store_true")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--verify", action="store_true")
    ap.add_argument("--hypothesis", default="")
    ap.add_argument("--criteria", default="{}")
    ap.add_argument("--strategy", default="")
    ap.add_argument("--params", default="")
    ap.add_argument("--config-hash", default="")
    ap.add_argument("--rule-version", default="")
    ap.add_argument("--sample-start", default="")
    ap.add_argument("--sample-end", default="")
    ap.add_argument("--notes", default="")
    ap.add_argument("--created-by", default="cli")
    ap.add_argument("--ledger", default="", help="账本路径（默认 data/runtime/validation/preregistrations.jsonl）")
    ap.add_argument("--limit", type=int, default=20)
    args = ap.parse_args(argv)

    if args.register:
        criteria = _parse_json(args.criteria, "--criteria") or {}
        params = _parse_json(args.params, "--params") if args.params else {}
        rec = pr.register(
            args.hypothesis, criteria, strategy=args.strategy, params=params,
            config_hash=args.config_hash, rule_version=args.rule_version,
            sample_start=args.sample_start, sample_end=args.sample_end,
            notes=args.notes, created_by=args.created_by,
            path=args.ledger or None,
        )
        print(json.dumps({"registered": rec}, ensure_ascii=False, indent=2))
        return 0

    if args.verify:
        res = pr.check_preregistered(
            strategy=args.strategy, params=(_parse_json(args.params, "--params") if args.params else None),
            config_hash=args.config_hash, rule_version=args.rule_version,
            sample_start=args.sample_start, sample_end=args.sample_end,
            path=args.ledger or None,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("preregistered") else 2

    if args.list or True:  # 默认列出
        recs = pr.load_ledger(args.ledger or None)
        for r in recs[-int(args.limit or 20):]:
            print(json.dumps({k: r.get(k) for k in ("id", "created_at", "strategy", "hypothesis",
                                                     "sample_start", "sample_end", "config_hash",
                                                     "rule_version")}, ensure_ascii=False))
        print(f"[preregister] 共 {len(recs)} 条记录，账本={pr.ledger_path(args.ledger or None)}")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
