# -*- coding: utf-8 -*-
"""tools/upgrade_weekly_digits.py — 周志数字段自动生成（只读；人只填「本周有没有念头」）

对应 docs/FINAL_UPGRADE_PLAN_20261218.md §0.1 / §6.3：
  · 前进样本：paper_equity_daily 行数 + 最新净值日期（read-only 连接，主库被占时自动回落快照）
  · 红牌：go_live_gate.json 的 allowed / red_cards 数量 / 核心 metrics
  · 冻结 hash：当前 config.yaml sha256 vs docs/UPGRADE_FREEZE_20261218.md 冻结 hash

用法：
  python tools\\upgrade_weekly_digits.py            # 打印周志 Markdown 一行（可粘贴到 docs/UPGRADE_WEEKLY_LOG.md）
  python tools\\upgrade_weekly_digits.py --json     # 机读输出
  python tools\\upgrade_weekly_digits.py --append   # 追加一行到 docs/UPGRADE_WEEKLY_LOG.md（自动加日期）
红线：只读；不写主库；不改 config.yaml；不碰交易逻辑。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from typing import Any, Dict, Optional

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

FREEZE_DOC = os.path.join(ROOT, "docs", "UPGRADE_FREEZE_20261218.md")
CONFIG_PATH = os.path.join(ROOT, "config.yaml")
GATE_PATH = os.path.join(ROOT, "data", "runtime", "state", "go_live_gate.json")
WEEKLY_LOG = os.path.join(ROOT, "docs", "UPGRADE_WEEKLY_LOG.md")


def _sha256(path: str) -> Optional[str]:
    try:
        from tools.upgrade_guard import sha256_file

        return sha256_file(path)
    except Exception:  # noqa: BLE001
        return None


def _frozen_hash() -> Optional[str]:
    try:
        from tools.upgrade_guard import parse_frozen_hash

        return parse_frozen_hash(FREEZE_DOC)
    except Exception:  # noqa: BLE001
        return None


def _gate() -> Dict[str, Any]:
    try:
        with open(GATE_PATH, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _paper_samples() -> Dict[str, Any]:
    """只读取 paper_equity_daily / paper_order 的样本统计；失败返回 ok=False。"""
    try:
        from data.db_core import get_read_conn

        with get_read_conn(read_only=True, max_wait_sec=5.0) as con:
            out: Dict[str, Any] = {"ok": True}
            for key, sql in (
                ("equity_rows", "select count(*) from paper_equity_daily"),
                ("equity_latest", "select max(trade_date) from paper_equity_daily"),
                ("order_latest", "select max(trade_date) from paper_order"),
                ("position_count", "select count(*) from paper_position"),
            ):
                try:
                    r = con.execute(sql).fetchone()
                    out[key] = r[0] if r else None
                except Exception:  # noqa: BLE001
                    out[key] = None
            return out
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:120]}"}


def collect() -> Dict[str, Any]:
    gate = _gate()
    metrics = gate.get("metrics") if isinstance(gate.get("metrics"), dict) else {}
    red_cards = gate.get("red_cards")
    frozen = _frozen_hash()
    actual = _sha256(CONFIG_PATH)
    hash_ok = bool(frozen and actual and frozen == actual)
    return {
        "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "gate": {
            "allowed": gate.get("allowed"),
            "checked_at": gate.get("checked_at"),
            "sample_ok": gate.get("sample_ok"),
            "red_cards_count": len(red_cards) if isinstance(red_cards, (list, tuple)) else None,
            "n_trades": metrics.get("n_trades"),
            "independent_days": metrics.get("independent_days"),
            "avg_pnl_pct": metrics.get("avg_pnl_pct"),
            "profit_factor": metrics.get("profit_factor"),
        },
        "samples": _paper_samples(),
        "hash": {"config_sha256": actual, "frozen_sha256": frozen,
                 "hash_ok": hash_ok, "hash_status": "一致" if hash_ok else "不一致/缺冻结"},
    }


def to_markdown(d: Dict[str, Any]) -> str:
    g = d.get("gate") or {}
    s = d.get("samples") or {}
    h = d.get("hash") or {}
    date_s = datetime.now().strftime("%Y-%m-%d")
    return (
        f"| {date_s} | {s.get('equity_rows')} | {s.get('equity_latest')} | "
        f"{s.get('order_latest')} | {s.get('position_count')} | "
        f"{g.get('red_cards_count')} | {g.get('allowed')} | {h.get('hash_status')} | "
        f"{g.get('n_trades')}/{g.get('independent_days')}/{g.get('profit_factor')} | 待填（本周有没有念头） |"
    )


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="周志数字段自动生成（只读）")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--append", action="store_true", help="追加一行到 docs/UPGRADE_WEEKLY_LOG.md")
    args = ap.parse_args(argv)
    d = collect()
    line = to_markdown(d)
    if args.json:
        print(json.dumps({"digits": d, "row": line}, ensure_ascii=False, indent=1, default=str))
    else:
        print(line)
    if args.append:
        try:
            if not os.path.exists(WEEKLY_LOG):
                print(f"[weekly_digits] 找不到 {WEEKLY_LOG}", file=sys.stderr)
                return 2
            with open(WEEKLY_LOG, "a", encoding="utf-8") as f:
                f.write(line + "\n")
            print(f"[weekly_digits] 已追加一行 -> {WEEKLY_LOG}", file=sys.stderr)
        except OSError as e:
            print(f"[weekly_digits] 追加失败: {e}", file=sys.stderr)
            return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
