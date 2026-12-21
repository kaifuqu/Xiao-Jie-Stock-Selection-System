# -*- coding: utf-8 -*-
"""数据源健康只读 CLI：输出配置状态与脱敏健康状态，不显示密钥明文。"""
from __future__ import annotations

import argparse
import json
import sys

from core.observation.data_sources import format_health_report, get_source_health


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="数据源健康状态（只读、脱敏）")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args(argv)
    payload = get_source_health()
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
    else:
        print(format_health_report(payload))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
