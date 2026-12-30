# -*- coding: utf-8 -*-
"""
data/daemon_observability.py
守护进程可观测性（V29）

【解决什么】
此前系统有「心跳」但只有两种：
  1) daily_open_heartbeat_routine：早盘 09:18 一次性推送（错过即无记录）
  2) _weekly_alive_heartbeat：每周一次
两者都回答不了三个最关键的问题：
  - 守护进程昨晚 2 点在不在跑？
  - 今天 09:25 的 P2 竞价有几条命中？
  - DuckDB 上次压缩是什么时候、占多少磁盘？
所以「不知道」本身就是最大的成本。

【本模块职责（只观测，不改任何业务行为）】
1. write_heartbeat()      周期性写入细粒度心跳（时间/pid/RSS/各档位最近成功时间/锁状态/最近错误）
2. mark_task_result()     各档位任务执行后回报成功/失败（供 24h 任务完成矩阵）
3. build_daily_summary()  聚合过去 24h 心跳，形成早间告警摘要
4. read_heartbeats()      读取心跳（UI / 诊断复用）
5. notify_if_unhealthy()  关键路径异常走独立告警通道（不复用普通推送流）

【红线】
- 不修改任何策略、阈值、推送内容
- 不新增推送通道：告警统一复用 auto_sniper_daemon._notify_daemon_alert
- 任何异常都不得抛出（可观测性挂掉绝不能影响扫描）
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

BJ_TZ = timezone(timedelta(hours=8))

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_RUNTIME_DIR = os.path.join(_THIS_DIR, "runtime", "observability")
os.makedirs(_RUNTIME_DIR, exist_ok=True)

HEARTBEAT_PATH = os.path.join(_RUNTIME_DIR, "daemon_heartbeat.jsonl")
HEARTBEAT_KEEP_LINES = 2000
TASK_MATRIX_PATH = os.path.join(_RUNTIME_DIR, "daemon_task_matrix.json")
SUMMARY_PATH = os.path.join(_RUNTIME_DIR, "daemon_daily_summary.json")

HEALTHY_WINDOW_MIN = 30
TASK_WATCHDOG = (
    "P1", "P2", "P3", "P4", "P5",
    "EVENING_SYNC", "EVENING_P1", "EVENING_P5", "SIGNAL_BACKFILL",
)

_write_lock = threading.Lock()


def _now_bj_str() -> str:
    try:
        return datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _rss_mb() -> Optional[float]:
    try:
        import psutil

        return round(psutil.Process(os.getpid()).memory_info().rss / (1024 * 1024), 1)
    except Exception:
        return None


def _duckdb_bytes() -> Optional[int]:
    try:
        from data.db_core import duckdb_disk_bytes_total

        return int(duckdb_disk_bytes_total())
    except Exception:
        return None


def _pipeline_state() -> Dict[str, Any]:
    try:
        p = os.path.join(_THIS_DIR, "runtime", "state", "sniper_pipeline_state.json")
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def read_task_matrix() -> Dict[str, Any]:
    try:
        with open(TASK_MATRIX_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def mark_task_result(task_name, ok, note="") -> None:
    """档位任务执行后回报（成功/失败），仅更新 JSON，不发推送。"""
    try:
        task = str(task_name or "UNKNOWN")
        with _write_lock:
            data = read_task_matrix()
            prev = data.get(task) if isinstance(data.get(task), dict) else {}
            data[task] = {
                "last_ok_bj": _now_bj_str() if ok else prev.get("last_ok_bj"),
                "last_fail_bj": None if ok else _now_bj_str(),
                "last_status": "ok" if ok else "failed",
                "last_note": str(note or "")[:200],
                "last_pid": os.getpid(),
            }
            tmp = TASK_MATRIX_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, TASK_MATRIX_PATH)
    except Exception as e:
        logger.debug("[obs] mark_task_result 失败（忽略）: %s", e)


def mark_task_skip(task_name, note="") -> None:
    """任务因非交易日 / 维护模式 / 巡航关闭而主动跳过：只记跳过，不污染 last_ok_bj。"""
    try:
        task = str(task_name or "UNKNOWN")
        with _write_lock:
            data = read_task_matrix()
            prev = data.get(task) if isinstance(data.get(task), dict) else {}
            data[task] = {
                "last_ok_bj": prev.get("last_ok_bj"),
                "last_fail_bj": prev.get("last_fail_bj"),
                "last_skip_bj": _now_bj_str(),
                "last_status": "skipped",
                "last_note": str(note or "")[:200],
                "last_pid": os.getpid(),
            }
            tmp = TASK_MATRIX_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, TASK_MATRIX_PATH)
    except Exception as e:
        logger.debug("[obs] mark_task_skip 失败（忽略）: %s", e)


def write_heartbeat(extra=None) -> bool:
    """写入一行细粒度心跳。返回是否成功（失败只 debug 日志）。"""
    try:
        rec = {
            "ts": _now_bj_str(),
            "epoch": time.time(),
            "pid": os.getpid(),
            "rss_mb": _rss_mb(),
            "duckdb_bytes": _duckdb_bytes(),
            "task_matrix": read_task_matrix(),
            "pipeline": _pipeline_state(),
        }
        if isinstance(extra, dict):
            rec.update(extra)
        line = json.dumps(rec, ensure_ascii=False, default=str)
        with _write_lock:
            with open(HEARTBEAT_PATH, "a", encoding="utf-8") as f:
                f.write(line + "\n")
            _trim_heartbeat()
        return True
    except Exception as e:
        logger.debug("[obs] write_heartbeat 失败（忽略）: %s", e)
        return False


def _trim_heartbeat() -> None:
    try:
        with open(HEARTBEAT_PATH, "r", encoding="utf-8") as f:
            lines = f.readlines()
        if len(lines) <= HEARTBEAT_KEEP_LINES:
            return
        tmp = HEARTBEAT_PATH + ".trim"
        with open(tmp, "w", encoding="utf-8") as f:
            f.writelines(lines[-HEARTBEAT_KEEP_LINES:])
        os.replace(tmp, HEARTBEAT_PATH)
    except Exception:
        pass


def read_heartbeats(limit=200) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    try:
        if not os.path.isfile(HEARTBEAT_PATH):
            return out
        with open(HEARTBEAT_PATH, "r", encoding="utf-8") as f:
            lines = f.readlines()
        for raw in lines[-max(1, int(limit)):]:
            try:
                rec = json.loads(raw)
                if isinstance(rec, dict):
                    out.append(rec)
            except Exception:
                continue
    except Exception:
        return out
    return out


def build_daily_summary() -> Dict[str, Any]:
    """聚合最近一次心跳与 24h 任务矩阵。"""
    summary: Dict[str, Any] = {
        "generated_bj": _now_bj_str(),
        "pid": os.getpid(),
        "rss_mb": None,
        "duckdb_mb": None,
        "duckdb_bytes": None,
        "last_heartbeat_bj": "--",
        "heartbeat_age_min": None,
        "heartbeats_24h": 0,
        "tasks": {},
        "alerts": [],
    }
    beats = read_heartbeats(limit=HEARTBEAT_KEEP_LINES)
    if not beats:
        summary["alerts"].append("NO_HEARTBEAT：从未写入心跳，daemon 可能未运行或未接入观测层")
        return summary
    last = beats[-1]
    summary["last_heartbeat_bj"] = str(last.get("ts", "--"))
    summary["pid"] = last.get("pid", summary["pid"])
    summary["rss_mb"] = last.get("rss_mb")
    summary["duckdb_bytes"] = last.get("duckdb_bytes")
    if isinstance(summary["duckdb_bytes"], int):
        summary["duckdb_mb"] = round(summary["duckdb_bytes"] / (1024 * 1024), 1)
    now_epoch = time.time()
    try:
        age = now_epoch - float(last.get("epoch") or now_epoch)
        summary["heartbeat_age_min"] = round(age / 60.0, 1)
        if age > HEALTHY_WINDOW_MIN * 60:
            summary["alerts"].append(
                "HEARTBEAT_STALE：最近心跳距今 %.0f 分钟，超过 %d 分钟阈值"
                % (age / 60.0, HEALTHY_WINDOW_MIN)
            )
    except Exception:
        pass
    try:
        cutoff = now_epoch - 24 * 3600
        summary["heartbeats_24h"] = sum(
            1 for b in beats if float(b.get("epoch") or 0) >= cutoff
        )
        if summary["heartbeats_24h"] <= 0:
            summary["alerts"].append("NO_HEARTBEAT_24H：过去 24h 无心跳")
    except Exception:
        pass
    tm = read_task_matrix()
    for task in TASK_WATCHDOG:
        rec = tm.get(task) if isinstance(tm.get(task), dict) else {}
        summary["tasks"][task] = {
            "last_ok_bj": rec.get("last_ok_bj") or "--",
            "last_fail_bj": rec.get("last_fail_bj") or "--",
            "last_status": rec.get("last_status") or "--",
            "last_note": rec.get("last_note") or "",
        }
    return summary


def format_summary(summary: Dict[str, Any]) -> str:
    """把摘要格式化成企微可读的纯文本（不含任何密钥/配置明文）。"""
    tasks = summary.get("tasks") or {}
    lines = [
        "时间: %s" % summary.get("generated_bj"),
        "守护PID: %s  内存RSS: %s MB  DuckDB: %s MB"
        % (summary.get("pid"), summary.get("rss_mb"), summary.get("duckdb_mb")),
        "心跳: 最近=%s（%s 分钟前）  24h条数=%s"
        % (
            summary.get("last_heartbeat_bj"),
            summary.get("heartbeat_age_min"),
            summary.get("heartbeats_24h"),
        ),
        "--- 24h 任务完成矩阵 ---",
    ]
    for task in TASK_WATCHDOG:
        rec = tasks.get(task) or {}
        lines.append(
            "%-15s 成功=%s  失败=%s  状态=%s"
            % (
                task,
                rec.get("last_ok_bj", "--"),
                rec.get("last_fail_bj", "--"),
                rec.get("last_status", "--"),
            )
        )
    alerts = summary.get("alerts") or []
    if alerts:
        lines.append("--- 异常 ---")
        for a in alerts:
            lines.append("! " + str(a))
    return "\n".join(lines)


def _default_notify():
    from auto_sniper_daemon import _notify_daemon_alert

    return _notify_daemon_alert


def push_daily_summary(notify_fn=None) -> bool:
    """推送每日摘要（独立于普通信号流）。"""
    try:
        summary = build_daily_summary()
        try:
            with open(SUMMARY_PATH, "w", encoding="utf-8") as f:
                json.dump(summary, f, ensure_ascii=False, indent=2, default=str)
        except Exception:
            pass
        notify = notify_fn or _default_notify()
        notify(
            "【每日系统体检】守护进程 24h 摘要",
            format_summary(summary),
            category="daemon",
            dedup_key="daemon_daily_summary_" + datetime.now(BJ_TZ).strftime("%Y%m%d"),
        )
        return True
    except Exception as e:
        logger.debug("[obs] push_daily_summary 失败（忽略）: %s", e)
        return False


def notify_if_unhealthy(notify_fn=None) -> bool:
    """只在有异常时推送（正常时保持安静），避免每日噪声。

    【2026-11-05 去重口径修正】原名 dedup_key 用的是 `%Y%m%d%H`（精确到小时），
    配合每 60 分钟跑一次的健康检查，只要异常条件持续存在，就会**每小时推一条**
    内容几乎相同的告警 —— 属于「同一问题反复刷屏」。
    现改为按自然日去重：同一问题一天最多提醒一次（问题消失后再出现才会重新提醒）。
    """
    try:
        summary = build_daily_summary()
        alerts = summary.get("alerts") or []
        if not alerts:
            return False
        notify = notify_fn or _default_notify()
        notify(
            "【守护告警】心跳/任务异常",
            format_summary(summary),
            category="daemon",
            dedup_key="daemon_unhealthy_" + datetime.now(BJ_TZ).strftime("%Y%m%d"),
        )
        return True
    except Exception as e:
        logger.debug("[obs] notify_if_unhealthy 失败（忽略）: %s", e)
        return False


__all__ = [
    "HEARTBEAT_PATH",
    "TASK_MATRIX_PATH",
    "SUMMARY_PATH",
    "TASK_WATCHDOG",
    "mark_task_result",
    "write_heartbeat",
    "read_heartbeats",
    "read_task_matrix",
    "build_daily_summary",
    "format_summary",
    "push_daily_summary",
    "notify_if_unhealthy",
]
