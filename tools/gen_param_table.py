"""从 config.yaml 自动生成 Markdown 参数表（杜绝手册与代码漂移）。

- 递归展开嵌套配置为「节.键 → 值」；
- 跳过疑似密钥/凭据键（token/key/secret/webhook/url/password 等）；
- --write 写入 docs/PARAM_TABLE.md；--check 与现有文件比对，漂移则退出码 1。
"""

from __future__ import annotations

import argparse
import os
import sys
from typing import Any, Dict, List, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_SECRET_HINTS = ("token", "key", "secret", "webhook", "url", "password", "passwd", "credential", "appid")


def _is_secret(key: str) -> bool:
    k = str(key or "").lower()
    return any(h in k for h in _SECRET_HINTS)


def flatten(d: Any, prefix: str = "") -> List[Tuple[str, str]]:
    rows: List[Tuple[str, str]] = []
    if isinstance(d, dict):
        for k, v in d.items():
            if _is_secret(k):
                continue
            path = f"{prefix}.{k}" if prefix else str(k)
            if isinstance(v, dict):
                rows.extend(flatten(v, path))
            elif isinstance(v, list):
                rows.append((path, f"[列表 {len(v)} 项]"))
            else:
                rows.append((path, str(v)))
    return rows


def build_table(cfg: Dict[str, Any], title: str = "小杰系统参数字典（自动生成）") -> str:
    rows = flatten(cfg or {})
    lines = [f"# {title}", "",
             "> 本文件由 `tools/gen_param_table.py` 从 `config.yaml` 自动生成，**不要手工编辑**。"
             "改了 `config.yaml` 重跑一次即可。", "",
             "| 配置键 | 值 |", "|---|---|"]
    for path, val in rows:
        lines.append(f"| `{path}` | `{val}` |")
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="从 config.yaml 生成 Markdown 参数表")
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--out", default=os.path.join("docs", "PARAM_TABLE.md"))
    ap.add_argument("--write", action="store_true", help="写入 out 文件")
    ap.add_argument("--check", action="store_true", help="与现有 out 文件比对，漂移退出码 1")
    args = ap.parse_args(argv)

    try:
        import yaml

        with open(args.config, encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
    except Exception as e:  # noqa: BLE001
        print(f"[gen_param_table] 读取配置失败: {e}", file=sys.stderr)
        return 3

    table = build_table(cfg)

    if args.check:
        if not os.path.exists(args.out):
            print(f"[gen_param_table] 缺少 {args.out}，请先 --write")
            return 1
        with open(args.out, encoding="utf-8") as f:
            old = f.read()
        if old.strip() != table.strip():
            print(f"[gen_param_table] {args.out} 落后于 config.yaml（参数表已漂移）")
            return 1
        print(f"[gen_param_table] {args.out} 与 config.yaml 一致")
        return 0

    if args.write:
        os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(table)
        print(f"[gen_param_table] 已写入 {args.out}（{len(flatten(cfg))} 项）")
        return 0

    print(table)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
