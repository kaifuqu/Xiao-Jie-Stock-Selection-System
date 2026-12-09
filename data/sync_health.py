# -*- coding: utf-8 -*-
"""
同步健康度日志（V26.88 鲁棒性加固）

设计目的：
- 让操盘手/运维在 UI 侧一眼看到「最近同步速度/接口成功率/库体积变化」；
- 给自动告警阈值（连续 N 次失败、库体积异常放大）提供数据源；
- 文件格式：JSONL（每行一个 JSON 对象），追加写、原子 rename；
- 文件位置：data/runtime/health/sync_health.jsonl（保留最近 HEALTH_LOG_KEEP_LINES 行）。

调用约定：
- 写入：append_sync_health(event)  —— 由 sync_* / _sync_daily_features / 备份函数等调用；
- 读取：read_recent_sync_health(limit=50) —— 由 UI 侧边栏读取展示；
- 清理：trim_sync_health_log() —— 每次写入后异步执行，避免日志无限增长。
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

# 日志路径：与 config/项目根解耦，固定到 data/runtime/health/
# 注意：data/runtime 在不同机器上可能是符号链接；此处仅以本文件所在目录的 sibling 解析。
_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_RUNTIME_HEALTH_DIR = os.path.join(_THIS_DIR, "runtime", "health")
os.makedirs(_RUNTIME_HEALTH_DIR, exist_ok=True)
HEALTH_LOG_PATH = os.path.join(_RUNTIME_HEALTH_DIR, "sync_health.jsonl")
HEALTH_LOG_TMP = HEALTH_LOG_PATH + ".tmp"
HEALTH_LOG_KEEP_LINES = 200  # 保留最近 200 条
_WRITE_LOCK = threading.Lock()


def _now_iso() -> str:
    """北京时间 ISO 字符串（带时区）。"""
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S%z")
    except Exception:
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _safe_json_dumps(obj: Any) -> str:
    """尽量保证可序列化；不可序列化字段降级为 str()."""
    def _default(o):
        try:
            return str(o)
        except Exception:
            return None
    return json.dumps(obj, ensure_ascii=False, default=_default, separators=(",", ":"))


def append_sync_health(event: Dict[str, Any]) -> None:
    """
    追加一条同步健康度事件。

    event 期望字段（不强制，仅记录）：
    - kind: 'sync_history' / 'sync_recent' / 'sync_single_day' / 'feature_only' / 'backup' / 'critical' 等
    - status: 'ok' / 'noop' / 'failed' / 'critical'
    - duration_sec: float
    - rows_added: int
    - missing_days: int
    - storage: dict (来自 duckdb_storage_snapshot)
    - note: str
    """
    if not isinstance(event, dict):
        return
    rec = dict(event)
    rec.setdefault("ts", _now_iso())
    rec.setdefault("kind", "unknown")
    rec.setdefault("status", "ok")
    line = _safe_json_dumps(rec) + "\n"
    with _WRITE_LOCK:
        # 【V29 修复】原实现是「以 "a" 打开 HEALTH_LOG_TMP 却什么都没写，
        # 紧接着 os.replace(TMP, PATH)」：每条事件都把正式日志替换成一个空文件，
        # 导致 sync_health.jsonl 长期 0 字节、UI 健康度面板永远读不到任何记录。
        # 现改为：真正把 line 追加写进正式文件（同一进程内用锁 + 原子追加保证完整行）。
        try:
            os.makedirs(os.path.dirname(HEALTH_LOG_PATH), exist_ok=True)
            with open(HEALTH_LOG_PATH, "a", encoding="utf-8") as f:
                f.write(line)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError:
                    pass
        except Exception:
            # 健康日志写入失败不应阻断主流程；静默吞掉即可。
            return


def read_recent_sync_health(limit: int = 50) -> List[Dict[str, Any]]:
    """从文件末尾读取最近 N 条；解析失败行降级为 {"_parse_error": raw}。"""
    out: List[Dict[str, Any]] = []
    if not os.path.isfile(HEALTH_LOG_PATH):
        return out
    try:
        with open(HEALTH_LOG_PATH, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except OSError:
        return out
    for raw in lines[-max(1, int(limit)):]:
        try:
            rec = json.loads(raw)
            if isinstance(rec, dict):
                out.append(rec)
        except Exception:
            out.append({"_parse_error": raw[:200]})
    return out


def read_sync_health_summary(limit: int = 30) -> Dict[str, Any]:
    """
    聚合摘要：成功率 / 平均耗时 / 最近一次同步时间 / 最近一次备份时间。
    供 UI 侧边栏单行展示。
    """
    recs = read_recent_sync_health(limit=limit)
    if not recs:
        return {
            "total": 0,
            "ok": 0,
            "failed": 0,
            "critical": 0,
            "avg_duration_sec": None,
            "last_sync_ts": None,
            "last_status": None,
            "last_kind": None,
            "last_backup_ts": None,
        }
    ok = sum(1 for r in recs if r.get("status") == "ok")
    failed = sum(1 for r in recs if r.get("status") == "failed")
    critical = sum(1 for r in recs if r.get("status") == "critical")
    durations = [float(r["duration_sec"]) for r in recs if isinstance(r.get("duration_sec"), (int, float))]
    avg_dur = sum(durations) / len(durations) if durations else None
    # 找出最近一次「同步类」(kind 以 sync_ 开头) 与「备份类」(kind=backup)
    last_sync = None
    last_status = None
    last_kind = None
    last_backup = None
    for r in reversed(recs):
        k = r.get("kind", "")
        if last_sync is None and isinstance(k, str) and k.startswith("sync_"):
            last_sync = r.get("ts")
            last_status = r.get("status")
            last_kind = k
        if last_backup is None and k == "backup":
            last_backup = r.get("ts")
        if last_sync and last_backup:
            break
    return {
        "total": len(recs),
        "ok": ok,
        "failed": failed,
        "critical": critical,
        "avg_duration_sec": round(avg_dur, 2) if avg_dur is not None else None,
        "last_sync_ts": last_sync,
        "last_status": last_status,
        "last_kind": last_kind,
        "last_backup_ts": last_backup,
    }


def trim_sync_health_log() -> None:
    """异步裁剪：保留最近 HEALTH_LOG_KEEP_LINES 行。"""
    if not os.path.isfile(HEALTH_LOG_PATH):
        return
    with _WRITE_LOCK:
        try:
            with open(HEALTH_LOG_PATH, "r", encoding="utf-8") as f:
                lines = f.readlines()
            if len(lines) <= HEALTH_LOG_KEEP_LINES:
                return
            keep = lines[-HEALTH_LOG_KEEP_LINES:]
            tmp = HEALTH_LOG_PATH + ".trim"
            with open(tmp, "w", encoding="utf-8") as f:
                f.writelines(keep)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError:
                    pass
            os.replace(tmp, HEALTH_LOG_PATH)
        except Exception:
            try:
                if os.path.isfile(HEALTH_LOG_PATH + ".trim"):
                    os.remove(HEALTH_LOG_PATH + ".trim")
            except OSError:
                pass


def trim_sync_health_log_async() -> None:
    """异步执行 trim，避免阻塞主线程。"""
    try:
        threading.Thread(target=trim_sync_health_log, daemon=True).start()
    except Exception:
        pass


def measure(func, *args, **kwargs):
    """
    装饰器/上下文：测量函数耗时并自动写入健康日志。
    用法：
        with measure(kind="sync_history", extra_meta={"days": 150}):
            sync_history(...)
    """
    class _Measurer:
        def __enter__(self):
            self._t0 = time.perf_counter()
            self._extra = kwargs.get("extra_meta", {}) if kwargs else {}
            self._kind = kwargs.get("kind", "unknown") if kwargs else "unknown"
            return self

        def __exit__(self, exc_type, exc, tb):
            dur = time.perf_counter() - getattr(self, "_t0", time.perf_counter())
            status = "ok" if exc is None else ("critical" if exc_type and "DataFetch" in exc_type.__name__ else "failed")
            try:
                from data.db_core import duckdb_storage_snapshot
                storage = duckdb_storage_snapshot()
            except Exception:
                storage = None
            event = {
                "kind": getattr(self, "_kind", "unknown"),
                "status": status,
                "duration_sec": round(dur, 3),
                "storage": storage,
            }
            if getattr(self, "_extra", None):
                event.update(self._extra)
            if exc is not None:
                event["error"] = f"{exc_type.__name__}: {str(exc)[:240]}"
            append_sync_health(event)
            trim_sync_health_log_async()
            # 不吞掉异常，继续向外抛
            return False

    return _Measurer()
