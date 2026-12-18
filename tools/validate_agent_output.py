# -*- coding: utf-8 -*-
"""tools/validate_agent_output.py — 校验 agent 产出（JSON 文件）是否符合契约

用法：
  python tools\\validate_agent_output.py --file card.json --schema review_card --evidence-file ev.txt
  python tools\\validate_agent_output.py --file brief.json --schema ai_brief

校验内容（与 core/agent/contracts.py 一致）：schema + 数字可溯源 + 拒绝买卖词 + 拒绝 prompt injection。
退出码：0=通过；2=未通过；3=读取失败。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import List, Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.agent.contracts import validate_agent_output  # noqa: E402


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="校验 agent 产出（JSON 文件）是否符合契约")
    ap.add_argument("--file", required=True, help="待校验的 JSON 文件")
    ap.add_argument("--schema", default="ai_brief",
                    choices=["ai_brief", "news_event", "review_card"], help="契约名")
    ap.add_argument("--evidence-file", default="", help="证据包文本文件（数字需能在其中找到）")
    ap.add_argument("--advisory-word", action="append", default=[], help="追加的买卖建议词（可多次）")
    args = ap.parse_args(argv)

    try:
        with open(args.file, encoding="utf-8") as f:
            payload = json.load(f)
    except Exception as e:  # noqa: BLE001
        print(f"[validate_agent_output] 读取 JSON 失败: {e}", file=sys.stderr)
        return 3

    evidence = ""
    if args.evidence_file:
        try:
            with open(args.evidence_file, encoding="utf-8") as f:
                evidence = f.read()
        except OSError as e:
            print(f"[validate_agent_output] 读取证据失败: {e}", file=sys.stderr)
            return 3

    res = validate_agent_output(payload, schema_name=args.schema, evidence_text=evidence,
                                advisory_words=(args.advisory_word or None))
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 2


if __name__ == "__main__":
    raise SystemExit(main())
