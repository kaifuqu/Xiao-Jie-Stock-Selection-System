# -*- coding: utf-8 -*-
"""全链决策账本：信号 → 官方 → 影子官方 → 队列 → 入场闸 → 成交 → 出场。

只读追加 JSONL，异常全吞，绝不改变任何交易行为。
统一 signal_uid 格式与 data/signal_logger.py 一致：{YYYYMMDD}-{pool}-{code6}。
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime
from typing import Any, Dict, Optional

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
LEDGER_PATH = os.path.join(ROOT, "data", "runtime", "observability", "decision_ledger.jsonl")
_LOCK = threading.Lock()


def signal_uid(trade_date: Any, pool: Any, code: Any) -> str:
    d = "".join(ch for ch in str(trade_date or "") if ch.isdigit())[:8]
    p = str(pool or "").strip().lower()
    c6 = str(code or "").split(".")[0][:6]
    return f"{d}-{p}-{c6}" if d and p and c6 else ""


def _now_bj() -> str:
    try:
        from core.paper_trading.store import now_bj
        return now_bj().strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def emit(stage: str, **fields: Any) -> None:
    """追加一条决策记录；任何异常都不得影响主链。"""
    rec: Dict[str, Any] = {"ts": _now_bj(), "stage": str(stage)}
    for k, v in fields.items():
        if v is not None:
            rec[k] = v
    try:
        os.makedirs(os.path.dirname(LEDGER_PATH), exist_ok=True)
        line = json.dumps(rec, ensure_ascii=False, default=str) + "\n"
        with _LOCK:
            with open(LEDGER_PATH, "a", encoding="utf-8") as f:
                f.write(line)
    except Exception:
        pass


def read_all(limit: Optional[int] = None) -> list:
    try:
        with open(LEDGER_PATH, "r", encoding="utf-8") as f:
            lines = f.readlines()
        out = [json.loads(x) for x in lines if x.strip()]
        return out[-limit:] if limit else out
    except Exception:
        return []


if __name__ == "__main__":
    emit("self_test", signal_uid=signal_uid("20261229", "p4", "600000.SH"),
         pool="p4", code="600000", shadow_pass=True, live_pass=False)
    print("[decision_ledger] self-test OK |", len(read_all(1)), "record")
