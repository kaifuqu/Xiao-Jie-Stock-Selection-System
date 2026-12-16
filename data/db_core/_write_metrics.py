# -*- coding: utf-8 -*-
"""data.db_core._write_metrics — 单写者写路径的轻量指标（排队 / 时长 / 重试 / 慢写）

背景：DuckDB 是"单写进程"，全系统写都收敛到一个写入口（store.write_transaction +
get_write_conn）。本模块就在这条**唯一写路径**上量出"写到底排队多久、每个事务多长、
有没有慢写、跨进程撞锁重试了几次"，把"写会不会拖慢盘中"从感觉变成数字。

设计：线程安全、纯内存计数、零重依赖、**任何对外函数都不抛异常**（内部全部 try/except），
因此可以无脑插进热路径。指标节流（默认每 5 秒一次）落盘到
`data/runtime/state/db_write_metrics.json`，由网页端只读展示。

不持久化到主库、不 import 任何交易/扫描模块，纯观测。
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone

BJ_TZ = timezone(timedelta(hours=8))
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
STATE_DIR = os.path.join(_ROOT, "data", "runtime", "state")
METRICS_PATH = os.path.join(STATE_DIR, "db_write_metrics.json")

pf = time.perf_counter  # 供热路径复用的计时器

try:
    _SLOW_TX_MS = float(os.environ.get("DB_SLOW_TX_MS", "3000") or 3000)
except (TypeError, ValueError):
    _SLOW_TX_MS = 3000.0

_lock = threading.Lock()
_state = {
    "lock_wait": {"count": 0, "sum_ms": 0.0, "max_ms": 0.0, "last_ms": 0.0, "pending": 0},
    "tx": {"count": 0, "sum_ms": 0.0, "max_ms": 0.0, "last_ms": 0.0,
           "slow_count": 0, "last_slow_ms": 0.0, "last_label": ""},
    "conn_open": {"count": 0, "sum_ms": 0.0, "max_ms": 0.0, "last_ms": 0.0},
    "lock_retry": {"count": 0},
    "slow_threshold_ms": _SLOW_TX_MS,
    "since": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S"),
    "updated_at": None,
}
_last_flush = 0.0


def _now() -> str:
    return datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")


def ms_since(t0: float) -> float:
    """距离 t0 的毫秒数（t0 来自 pf()）。"""
    try:
        return (time.perf_counter() - float(t0)) * 1000.0
    except Exception:
        return 0.0


# ---------- 记录（全部吞异常） ----------

def note_lock_request() -> None:
    try:
        with _lock:
            _state["lock_wait"]["pending"] += 1
    except Exception:
        pass


def record_lock_wait(wait_ms: float) -> None:
    try:
        ms = max(0.0, float(wait_ms))
        with _lock:
            lw = _state["lock_wait"]
            lw["pending"] = max(0, lw["pending"] - 1)
            lw["count"] += 1
            lw["sum_ms"] += ms
            lw["last_ms"] = round(ms, 2)
            if ms > lw["max_ms"]:
                lw["max_ms"] = round(ms, 2)
    except Exception:
        pass


def record_tx(dur_ms: float, label: str = "") -> None:
    try:
        ms = max(0.0, float(dur_ms))
        slow = ms >= _SLOW_TX_MS
        with _lock:
            tx = _state["tx"]
            tx["count"] += 1
            tx["sum_ms"] += ms
            tx["last_ms"] = round(ms, 2)
            tx["last_label"] = str(label or "")
            if ms > tx["max_ms"]:
                tx["max_ms"] = round(ms, 2)
            if slow:
                tx["slow_count"] += 1
                tx["last_slow_ms"] = round(ms, 2)
    except Exception:
        pass


def record_conn_open(dur_ms: float) -> None:
    try:
        ms = max(0.0, float(dur_ms))
        with _lock:
            co = _state["conn_open"]
            co["count"] += 1
            co["sum_ms"] += ms
            co["last_ms"] = round(ms, 2)
            if ms > co["max_ms"]:
                co["max_ms"] = round(ms, 2)
    except Exception:
        pass


def record_lock_retry() -> None:
    try:
        with _lock:
            _state["lock_retry"]["count"] += 1
    except Exception:
        pass


# ---------- 快照 / 落盘 ----------

def togglable_snapshot() -> dict:  # 兼容旧名占位（无副作用）
    return snapshot()


def snapshot() -> dict:
    """返回只读快照（不做 IO）。"""
    try:
        with _lock:
            s = json.loads(json.dumps(_state, default=str))  # 深拷贝
    except Exception:
        s = dict(_state)
    for k in ("lock_wait", "tx", "conn_open"):
        blk = s.get(k) or {}
        cnt = blk.get("count") or 0
        blk["avg_ms"] = round(blk["sum_ms"] / cnt, 2) if cnt else 0.0
    s["updated_at"] = _now()
    return s


def flush(force: bool = False, *, min_interval: float = 5.0) -> None:
    """节流写盘（默认 5 秒一次），落 data/runtime/state/db_write_metrics.json。"""
    global _last_flush
    try:
        now = time.monotonic()
        if not force and (now - _last_flush) < float(min_interval):
            return
        _last_flush = now
        snap = snapshot()
        os.makedirs(STATE_DIR, exist_ok=True)
        tmp = METRICS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(snap, f, ensure_ascii=False, indent=1, default=str)
        os.replace(tmp, METRICS_PATH)
    except Exception:
        pass


def maybe_flush() -> None:
    flush(force=False)


def reset() -> None:
    """测试用：清零计数。"""
    try:
        with _lock:
            for k in ("lock_wait", "tx", "conn_open"):
                _state[k]["count"] = 0
                _state[k]["sum_ms"] = 0.0
                _state[k]["max_ms"] = 0.0
                _state[k]["last_ms"] = 0.0
            _state["lock_retry"]["count"] = 0
    except Exception:
        pass


__all__ = [
    "METRICS_PATH", "pf", "ms_since", "note_lock_request", "record_lock_wait",
    "record_tx", "record_conn_open", "record_lock_retry", "snapshot", "flush",
    "maybe_flush", "reset",
]
