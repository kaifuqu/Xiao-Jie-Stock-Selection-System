# -*- coding: utf-8 -*-
"""tools/secret_scan.py — 明文密钥扫描守卫（只读；不打印任何密钥原文）

用途：防止 token / api_key / webhook 明文再次混进仓库与 git 历史。可用于人工自查或 CI 门禁。

检查项：
  1) 当前被 git 跟踪的文件（git ls-files）里是否有疑似密钥明文；
  2) 工作区 config.yaml（虽被 .gitignore，仍可能在本地被误提交前自查）；
  3) git 历史里 config.yaml 是否出现过（= 可能已泄露，需轮换 + 清史）。

红线：只读；命中时**只打印文件:行与掩码**（如 `sk-ab…（已掩码）`），绝不回显完整密钥。
返回码：0=未发现；1=发现高危明文（可用于 CI 拦截）。

用法：
  python tools\\secret_scan.py
  python tools\\secret_scan.py --history      # 额外检查 git 历史是否泄露过 config.yaml
"""
from __future__ import annotations

import sys as _sys
for _stream in (_sys.stdout, _sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

import argparse
import re
import subprocess
import sys
from typing import List, Tuple

# 高危明文模式（尽量保守，减少误报）
PATTERNS: List[Tuple[str, "re.Pattern[str]"]] = [
    ("generic_sk", re.compile(r"sk-[A-Za-z0-9_-]{12,}")),
    ("wechat_webhook", re.compile(r"qyapi\.weixin\.qq\.com/cgi-bin/webhook/send\?key=[A-Za-z0-9-]{8,}")),
    ("tushare_token", re.compile(r"\btoken:\s*['\"]?[0-9a-f]{30,}")),
    ("api_key_assign", re.compile(r"\bapi_key:\s*['\"]?[A-Za-z0-9._-]{12,}")),
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("aws_key", re.compile(r"AKIA[0-9A-Z]{16}")),
]


def _mask(s: str) -> str:
    s = s.strip()
    if len(s) <= 6:
        return "***"
    return s[:4] + "***（已掩码）"


def _git_ls_files() -> List[str]:
    try:
        out = subprocess.run(["git", "ls-files"], capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
        return [line.strip() for line in out.stdout.splitlines() if line.strip()]
    except Exception:
        return []


def _scan_text(path: str, text: str) -> List[str]:
    hits: List[str] = []
    for i, line in enumerate(text.splitlines(), 1):
        for name, pat in PATTERNS:
            m = pat.search(line)
            if m:
                hits.append(f"  [{name}] {path}:{i}  -> {_mask(m.group(0))}")
                break
    return hits


def _read(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            return f.read()
    except Exception:
        return ""


def scan_tracked() -> List[str]:
    hits: List[str] = []
    for path in _git_ls_files():
        # 跳过明显二进制/依赖/自身
        if any(path.startswith(x) for x in ("_pyenv/", "_ext_repos/", "node_modules/")):
            continue
        if path.endswith((".png", ".jpg", ".pdf", ".duckdb", ".pyd", ".so", ".dll", ".exe", ".gz", ".zip")):
            continue
        if path == "tools/secret_scan.py":
            continue
        hits.extend(_scan_text(path, _read(path)))
    return hits


def scan_current_config() -> List[str]:
    hits: List[str] = []
    for path in ("config.yaml",):
        if path:
            hits.extend(_scan_text(path, _read(path)))
    return hits


def scan_history() -> List[str]:
    """只报 config.yaml 是否进过历史（可能泄露），不回显历史内容。"""
    notes: List[str] = []
    try:
        out = subprocess.run(["git", "log", "--all", "--oneline", "--", "config.yaml"],
                             capture_output=True, text=True, encoding="utf-8",
                             errors="replace", check=False)
        lines = [l for l in out.stdout.splitlines() if l.strip()]
        if lines:
            notes.append(f"  [history] config.yaml 在 {len(lines)} 个历史提交中出现过（可能已泄露，需轮换+清史）：")
            for l in lines[:8]:
                notes.append(f"     {l}")
    except Exception:
        pass
    return notes


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="明文密钥扫描守卫（只读，掩码输出）")
    ap.add_argument("--history", action="store_true", help="额外检查 git 历史是否泄露过 config.yaml")
    args = ap.parse_args(argv)

    print("== 密钥扫描 ==")
    tracked = scan_tracked()
    cfg = scan_current_config()
    print(f"[被跟踪文件] 命中高危明文: {len(tracked)} 处")
    for h in tracked[:40]:
        print(h)
    print(f"[工作区 config.yaml] 命中疑似密钥: {len(cfg)} 处（此文件已被 .gitignore，勿提交）")
    for h in cfg[:12]:
        print(h)
    if args.history:
        hist = scan_history()
        if hist:
            print("[git 历史]")
            for h in hist:
                print(h)

    high = len(tracked) > 0
    if high:
        print("\n[结论] 跟踪文件存在明文密钥 → 必须轮换并移出仓库（见 docs/SECURITY_KEY_ROTATION.md）")
        return 1
    print("\n[结论] 跟踪文件未发现明文密钥明文（config.yaml 已忽略）。建议定期跑本工具。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
