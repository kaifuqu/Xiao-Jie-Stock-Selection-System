# -*- coding: utf-8 -*-
"""core.paper_trading.panel_bridge — 多模型面板共识买入 → 接入现有模拟盘

链路（ADR-20 不破）：agent 层「多模型共识面板」达 buy 时，只写交接队列文件
  data/runtime/agent/panel_paper_queue.jsonl（不写主库）；
本模块运行在**主进程 daemon**（持有 DuckDB 写连接）内，由收盘/早盘结算挂钩调用，
读取队列 → 用实时价近似成交 → 调用引擎 on_signals("panel", rows) 进模拟盘，
从而复用现有 `paper_order/paper_position` 与出场阶梯做长期跟踪。

本模块纯文件读取，不 import 任何 core.agent 代码（守住 daemon 不 import agent 的红线）。
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any, Callable, Dict, List, Optional

_log = logging.getLogger(__name__)

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PANEL_QUEUE_PATH = os.path.join(_ROOT, "data", "runtime", "agent", "panel_paper_queue.jsonl")
PROCESSED_PATH = os.path.join(_ROOT, "data", "runtime", "agent", "panel_paper_queue.processed.jsonl")


def load_queue() -> List[dict]:
    if not os.path.exists(PANEL_QUEUE_PATH):
        return []
    out = []
    try:
        with open(PANEL_QUEUE_PATH, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        return []
    return out


def _archive(rows: List[dict]) -> None:
    """把已消费的行追加到 processed 文件，再删除交接队列（防重复消费）。"""
    if not rows:
        return
    try:
        os.makedirs(os.path.dirname(PROCESSED_PATH), exist_ok=True)
        with open(PROCESSED_PATH, "a", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False, default=str) + "\n")
    except Exception as e:  # noqa: BLE001
        _log.debug("[面板→纸盘] processed 归档失败（继续删除原队列）: %s", e)
    try:
        os.remove(PANEL_QUEUE_PATH)
    except OSError:
        pass


def _realtime_price_lookup() -> Callable[[List[str]], Dict[str, float]]:
    def _lookup(codes: List[str]) -> Dict[str, float]:
        try:
            from data.api_fetcher import fetch_realtime_batch

            rt = fetch_realtime_batch(codes) or {}
            out = {}
            for code, q in rt.items():
                try:
                    px = float((q or {}).get("price") or 0.0)
                except (TypeError, ValueError):
                    px = 0.0
                if px > 0:
                    out[str(code)] = px
            return out
        except Exception as e:  # noqa: BLE001
            _log.warning("[面板→纸盘] 实时报价补齐失败（用交接价）: %s", e)
            return {}
    return _lookup


def consume_panel_queue(price_lookup: Callable = None, *, enabled_check: Callable = None) -> Optional[Dict[str, Any]]:
    """消费面板交接队列并进模拟盘。返回汇总；未启用/空队列返回 None。永不抛出。"""
    try:
        if enabled_check is None:
            from core.paper_trading.config import is_enabled as _is_en

            enabled_check = _is_en
        if not enabled_check():
            return None
    except Exception:  # noqa: BLE001
        return None
    rows = load_queue()
    if not rows:
        return None
    # 用实时价近似成交（次日开盘/竞价），失败用交接价
    price_lookup = price_lookup or _realtime_price_lookup()
    codes = [str(r.get("代码") or "") for r in rows if r.get("代码")]
    try:
        pmap = price_lookup([c for c in codes if c]) or {}
    except Exception:  # noqa: BLE001
        pmap = {}
    for r in rows:
        code = str(r.get("代码") or "")
        px = pmap.get(code)
        if px and px > 0:
            r["现价"] = px
    # 归档（先归档再执行：即使引擎异常也不会重复消费）
    _archive(rows)
    try:
        from core.paper_trading.engine import on_signals

        out = on_signals("panel", rows)
    except Exception as e:  # noqa: BLE001
        _log.warning("[面板→纸盘] on_signals 异常（已吞）: %s", e, exc_info=True)
        return {"rows": len(rows), "bought": 0, "skipped": 0, "reason": "EXCEPTION"}
    bought = int((out or {}).get("bought") or 0)
    skipped = int((out or {}).get("skipped") or 0)
    if bought or skipped:
        _log.info("[面板→纸盘] 交接 %d 只 → 买入=%d 跳过=%d", len(rows), bought, skipped)
    return {"rows": len(rows), "bought": bought, "skipped": skipped,
            "reason": (out or {}).get("reason"), "detail": out}


__all__ = ["PANEL_QUEUE_PATH", "PROCESSED_PATH", "load_queue", "consume_panel_queue"]
