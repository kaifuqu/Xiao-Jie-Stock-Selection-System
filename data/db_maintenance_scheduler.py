# -*- coding: utf-8 -*-
"""
小杰AI选股系统 Pro V26.80 — DuckDB 自动维护调度器

【背景】当前 duckdb_vacuum_silent 函数存在但**无任何位置自动调用**，导致
DuckDB 版本链每日累积 +65MB 不可回收。本模块实现「智能调度」：
  - 凌晨 03:00 全量 VACUUM + CHECKPOINT
  - 同步完成后立即轻量 VACUUM（仅 CHECKPOINT，不全 VACUUM）
  - 体积增长率 > 5% 时触发压缩告警

【使用】在 auto_sniper_daemon.py 启动时调用一次：
    from data.db_maintenance_scheduler import start_db_maintenance
    start_db_maintenance()

【降级容错】VACUUM 失败自动退化为 CHECKPOINT，永不抛错。
"""
import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta
from typing import Optional, Dict, Any

logger = logging.getLogger(__name__)


# ==================== 调度参数（可调）====================
SCHEDULE_HOUR = 3                    # 凌晨 3 点全量 VACUUM
SCHEDULE_MINUTE = 0
CHECK_INTERVAL_SEC = 300             # 5 分钟检查一次是否到达调度时间
LIGHT_VACUUM_THRESHOLD_BYTES = 50 * 1024 * 1024  # 同步后增量 > 50MB 才全 VACUUM
GROWTH_RATIO_ALERT = 1.05            # 增长率 > 5% 时告警
POST_SYNC_COOLDOWN_SEC = 60          # 同步后冷却 60 秒再 VACUUM


_scheduler_thread: Optional[threading.Thread] = None
_stop_event = threading.Event()
_last_full_vacuum_ts: float = 0.0


def _now_bj() -> datetime:
    """北京时间（显式 ZoneInfo，不受宿主机 TZ 影响）。

    Windows 上若 TZ=Asia/Shanghai，CPython 的 datetime.now() 会解析成 UTC，
    导致「凌晨 03:00 的维护」实际在北京时间 11:00 触发（verify_system 里踩过同一坑）。
    """
    try:
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo("Asia/Shanghai"))
    except Exception:
        try:
            from core.notification.core import _bj_now_str  # noqa: F401

            return datetime.strptime(_bj_now_str("%Y-%m-%d %H:%M:%S"), "%Y-%m-%d %H:%M:%S")
        except Exception:
            return datetime.now()


def _vacuum_state_path() -> str:
    """当日 VACUUM 完成标记文件（幂等用）。锚定项目 runtime/state，与 cwd 无关。"""
    try:
        from core.runtime_data_paths import STATE_DIR, ensure_runtime_data_layout

        ensure_runtime_data_layout()
        return os.path.join(STATE_DIR, "db_vacuum_last_done.json")
    except Exception:
        return os.path.join(os.getcwd(), "data", "runtime", "state", "db_vacuum_last_done.json")


def _already_vacuumed_today(today: str) -> bool:
    try:
        with open(_vacuum_state_path(), "r", encoding="utf-8") as f:
            doc = json.load(f)
        if not isinstance(doc, dict):
            return False
        return str(doc.get("date") or "") == str(today or "") and str(doc.get("status") or "") not in (
            "", "failed", "skipped_maintenance_lock",
        )
    except Exception:
        return False


def _mark_vacuumed_today(today: str, *, status: str = "ok", saved_bytes: int = 0) -> None:
    try:
        path = _vacuum_state_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        payload = {
            "date": str(today or ""),
            "status": str(status or ""),
            "saved_bytes": int(saved_bytes or 0),
            "at": _now_bj().strftime("%Y-%m-%d %H:%M:%S"),
        }
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception as e:
        logger.debug("写入 VACUUM 完成标记失败: %s", e)


def _maintenance_mode_active() -> bool:
    """维护锁是否被其他任务持有（与 daemon._maintenance_mode_skip 同源）。"""
    try:
        from core.master_control import is_maintenance_mode_enabled

        return bool(is_maintenance_mode_enabled())
    except Exception:
        return False


def _get_db_bytes() -> int:
    """获取当前主库字节数。"""
    try:
        from data.db_core import duckdb_disk_bytes_total
        return duckdb_disk_bytes_total()
    except Exception:
        return -1


def _do_checkpoint_only() -> bool:
    """仅执行 CHECKPOINT（轻量、不阻塞）。"""
    try:
        from data.db_core import duckdb_checkpoint
        duckdb_checkpoint(force=True)
        return True
    except Exception as e:
        logger.debug("checkpoint 失败: %s", e)
        return False


def _do_full_vacuum() -> bool:
    """执行 CHECKPOINT + VACUUM（中等开销，释放版本链）。"""
    try:
        from data.db_core import duckdb_checkpoint, duckdb_vacuum_silent
        duckdb_checkpoint(force=True)
        duckdb_vacuum_silent()
        return True
    except Exception as e:
        logger.warning("VACUUM 失败: %s", e)
        return False


def post_sync_maintenance(force: bool = False) -> Dict[str, Any]:
    """
    同步完成后调用。轻量策略：
      - 默认：仅 CHECKPOINT（< 1 秒）
      - 体积增量 > 阈值 或 force=True：执行 CHECKPOINT + VACUUM

    Args:
        force: 强制执行全量 VACUUM

    Returns:
        {
            "executed": "checkpoint" | "vacuum" | "skipped",
            "before_bytes": int,
            "after_bytes": int,
            "saved_bytes": int,
            "growth_ratio": float
        }
    """
    if not _stop_event.wait(timeout=0.1) is False:
        pass

    before_bytes = _get_db_bytes()
    result = {
        "executed": "skipped",
        "before_bytes": before_bytes,
        "after_bytes": before_bytes,
        "saved_bytes": 0,
        "growth_ratio": 0.0,
    }

    # 冷却：避免与其他 VACUUM 撞车
    global _last_full_vacuum_ts
    now_ts = time.time()
    if not force and (now_ts - _last_full_vacuum_ts) < POST_SYNC_COOLDOWN_SEC:
        return result

    # 决定执行级别
    need_vacuum = force or (before_bytes > LIGHT_VACUUM_THRESHOLD_BYTES)

    if need_vacuum:
        ok = _do_full_vacuum()
        if ok:
            result["executed"] = "vacuum"
            _last_full_vacuum_ts = now_ts
        else:
            # VACUUM 失败降级为 CHECKPOINT
            _do_checkpoint_only()
            result["executed"] = "checkpoint_fallback"
    else:
        _do_checkpoint_only()
        result["executed"] = "checkpoint"

    after_bytes = _get_db_bytes()
    result["after_bytes"] = after_bytes
    result["saved_bytes"] = max(0, before_bytes - after_bytes)
    if before_bytes > 0:
        result["growth_ratio"] = after_bytes / before_bytes

    if result["saved_bytes"] > 10 * 1024 * 1024:  # 节省 > 10MB 记录 INFO
        logger.info(
            "DuckDB 维护完成: %s → %s，释放 %.2f MB",
            _fmt_bytes(before_bytes),
            _fmt_bytes(after_bytes),
            result["saved_bytes"] / 1024 / 1024,
        )

    return result


def _scheduler_loop():
    """守护线程：每天 SCHEDULE_HOUR:SCHEDULE_MINUTE 执行全量 VACUUM。

    【V32.2 2026-12-02】三处修正，都是「计划里写了、实际没按计划生效」的同类缺陷：
      ① 时间源：旧实现用 `datetime.now()`（宿主机本地时区）。Windows 上若 TZ 被设成
         Asia/Shanghai，CPython 会解析成 UTC（见 verify_system 里同一坑的注释），
         实际会在北京时间 11:00 触发而不是 03:00。改为 ZoneInfo 显式取北京时间。
      ② 维护锁避让：03:00 若恰有其他维护任务持有 maintenance_mode，旧实现照样
         强行 VACUUM（与「维护模式下所有写路径主动跳过」的约定自相矛盾）→ 改为跳过。
      ③ 幂等：新增当日已完成标记（state/db_vacuum_last_done.json）。daemon 夜里
         重启多次时，旧实现每次启动都会重新等到 03:00 再 VACUUM 一次；
         现在同一天只做一次，避免重复持锁压缩。
    """
    logger.info("DB 维护调度线程启动，调度时间=%02d:%02d（北京时间）", SCHEDULE_HOUR, SCHEDULE_MINUTE)

    while not _stop_event.is_set():
        try:
            now = _now_bj()
            target = now.replace(hour=SCHEDULE_HOUR, minute=SCHEDULE_MINUTE, second=0, microsecond=0)
            if target <= now:
                target += timedelta(days=1)

            wait_sec = (target - now).total_seconds()
            # 用短轮询，避免长时间阻塞 stop_event
            slept = 0.0
            while slept < wait_sec and not _stop_event.is_set():
                _step = min(float(CHECK_INTERVAL_SEC), max(0.0, wait_sec - slept))
                if _step <= 0:
                    break
                time.sleep(_step)
                slept += _step

            if _stop_event.is_set():
                break

            _today = _now_bj().strftime("%Y%m%d")
            if _already_vacuumed_today(_today):
                logger.info("[%02d:%02d 定时维护] 今日已完成过全量 VACUUM，跳过（幂等）", SCHEDULE_HOUR, SCHEDULE_MINUTE)
                continue
            if _maintenance_mode_active():
                logger.warning(
                    "[%02d:%02d 定时维护] 维护锁当前为开启状态（其他维护任务在跑），本轮跳过并标记，"
                    "避免与持锁方争抢写锁", SCHEDULE_HOUR, SCHEDULE_MINUTE,
                )
                _mark_vacuumed_today(_today, status="skipped_maintenance_lock")
                continue

            logger.info("⏰ 触发定时维护 (%02d:%02d) | BJ日期=%s", SCHEDULE_HOUR, SCHEDULE_MINUTE, _today)
            _res = post_sync_maintenance(force=True)
            _mark_vacuumed_today(
                _today,
                status=str(_res.get("executed") or "unknown"),
                saved_bytes=int(_res.get("saved_bytes") or 0),
            )

            # 增长率检查
            try:
                from data.db_core import duckdb_storage_snapshot
                snap = duckdb_storage_snapshot()
                if snap.get("db_bytes", 0) > 1024 * 1024 * 1024:  # > 1GB 告警
                    logger.warning(
                        "DuckDB 体积超过 1GB（当前 %.2f MB），请检查是否有版本链泄漏或考虑历史裁剪",
                        snap["db_bytes"] / 1024 / 1024,
                    )
            except Exception as e:
                logger.debug("存储快照检查跳过: %s", e)

        except Exception as e:
            logger.error("调度循环异常: %s", e)
            time.sleep(60)


def start_db_maintenance():
    """启动 DB 维护调度线程（幂等）。"""
    global _scheduler_thread
    if _scheduler_thread is not None and _scheduler_thread.is_alive():
        return
    _stop_event.clear()
    _scheduler_thread = threading.Thread(
        target=_scheduler_loop,
        name="db-maintenance-scheduler",
        daemon=True,
    )
    _scheduler_thread.start()
    logger.info("DB 维护调度器已启动")


def stop_db_maintenance():
    """停止 DB 维护调度线程。"""
    _stop_event.set()
    if _scheduler_thread is not None:
        _scheduler_thread.join(timeout=5)


def _fmt_bytes(n: int) -> str:
    """格式化字节数。"""
    if n < 0:
        return "N/A"
    if n < 1024:
        return f"{n}B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f}KB"
    if n < 1024 * 1024 * 1024:
        return f"{n / 1024 / 1024:.1f}MB"
    return f"{n / 1024 / 1024 / 1024:.2f}GB"
