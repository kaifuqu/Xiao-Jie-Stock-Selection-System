# -*- coding: utf-8 -*-
"""
小杰AI选股系统 Pro V26.80 — 数据下载状态监控中心

【作用】统一管理数据下载全链路的状态查询、健康度评分、即时维护。
提供 1 个 API 给 UI（Streamlit）调用，UI 不需要直接接触内部模块。

【使用示例】
    from data.data_status_center import get_full_status, trigger_maintenance_now

    # UI 看板
    status = get_full_status()
    print(f"主库体积: {status['db']['total_mb']} MB")
    print(f"今日健康度: {status['health']['overall_score']}")

    # 手动触发维护
    result = trigger_maintenance_now(force_vacuum=True)
"""
import logging
import os
import json
from datetime import datetime
from typing import Dict, Any, Optional

logger = logging.getLogger(__name__)


def _safe_call(fn, default=None, *args, **kwargs):
    """安全调用内部函数（捕获所有异常）。"""
    try:
        return fn(*args, **kwargs)
    except Exception as e:
        logger.debug("安全调用失败: %s", e)
        return default


def get_storage_status() -> Dict[str, Any]:
    """获取主库存储状态。"""
    try:
        from data.db_core import duckdb_storage_snapshot, get_duckdb_path
        snap = duckdb_storage_snapshot()
        return {
            "db_path": get_duckdb_path(),
            "db_mb": round(snap.get("db_bytes", 0) / 1024 / 1024, 2),
            "wal_mb": round(snap.get("wal_bytes", 0) / 1024 / 1024, 2),
            "tmp_mb": round(snap.get("tmp_bytes", 0) / 1024 / 1024, 2),
            "total_mb": round(snap.get("total_bytes", 0) / 1024 / 1024, 2),
            "backup_tables": snap.get("backup_tables", 0),
            "level": _storage_level(snap.get("total_bytes", 0)),
        }
    except Exception as e:
        return {"error": str(e)}


def _storage_level(bytes_total: int) -> str:
    """根据体积评定健康等级。"""
    gb = bytes_total / 1024 / 1024 / 1024
    if gb < 0.5:
        return "优秀"
    elif gb < 1.0:
        return "良好"
    elif gb < 2.0:
        return "正常"
    elif gb < 3.0:
        return "偏大"
    else:
        return "需清理"


def get_backup_status() -> Dict[str, Any]:
    """获取备份状态。"""
    try:
        from data.db_core import list_available_backups
        backups = list_available_backups()
        total_size = sum(b.get("size_bytes", 0) for b in backups)
        latest = backups[0] if backups else None
        return {
            "count": len(backups),
            "total_mb": round(total_size / 1024 / 1024, 2),
            "latest": {
                "path": latest["path"],
                "size_mb": round(latest["size_bytes"] / 1024 / 1024, 2),
                "timestamp": latest["timestamp"],
            } if latest else None,
        }
    except Exception as e:
        return {"error": str(e)}


def get_download_diagnostics() -> Dict[str, Any]:
    """获取下载诊断。"""
    try:
        from data.download_stability import get_download_diagnostics as _gd
        return _gd()
    except Exception as e:
        return {"error": str(e)}


def get_data_health() -> Dict[str, Any]:
    """获取最新数据健康度。"""
    try:
        # 扫描 runtime 目录的最新健康度报告
        runtime_dir = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "data",
            "runtime",
        )
        reports = []
        if os.path.isdir(runtime_dir):
            for f in os.listdir(runtime_dir):
                if f.startswith("data_health_") and f.endswith(".json"):
                    full = os.path.join(runtime_dir, f)
                    reports.append((os.path.getmtime(full), full))
            reports.sort(reverse=True)
            if reports:
                with open(reports[0][1], "r", encoding="utf-8") as fp:
                    data = json.load(fp)
                    return {
                        "report_file": os.path.basename(reports[0][1]),
                        "overall_score": data.get("validation", {}).get("overall_health", 0),
                        "missing_dates": data.get("validation", {}).get("missing_dates", []),
                    }
        return {"report_file": None, "overall_score": None}
    except Exception as e:
        return {"error": str(e)}


def get_maintenance_status() -> Dict[str, Any]:
    """获取调度器状态。"""
    try:
        from data.db_maintenance_scheduler import _last_full_vacuum_ts
        if _last_full_vacuum_ts > 0:
            last_vacuum = datetime.fromtimestamp(_last_full_vacuum_ts).isoformat()
            ago_sec = (datetime.now().timestamp() - _last_full_vacuum_ts)
            return {
                "scheduler_running": True,
                "last_vacuum_at": last_vacuum,
                "last_vacuum_ago_hours": round(ago_sec / 3600, 1),
            }
        return {"scheduler_running": False}
    except Exception as e:
        return {"error": str(e)}


def get_tushare_status() -> Dict[str, Any]:
    """获取 Tushare 状态（已有 Tushare 限流器的熔断查询 + 单测调用）。"""
    try:
        from data.tushare_rate_limiter import get_limiter, TushareRateLimiter
        limiter = get_limiter()
        is_open, cooldown = limiter._is_circuit_open()
        # 跨进程熔断检查
        persisted = TushareRateLimiter.read_persisted_circuit() or {}
        circuit_persisted = persisted.get("circuit_open") == "1"
        circuit_state = "open" if (is_open or circuit_persisted) else "closed"
        return {
            "circuit_state": circuit_state,
            "cooldown_remaining_sec": round(cooldown, 1),
            "ok": not (is_open or circuit_persisted),
        }
    except Exception as e:
        return {"error": str(e)}


def get_hithink_status() -> Dict[str, Any]:
    """
    获取 HiThink 同花顺金融数据服务状态（V26.88+ 新增）。

    返回示例：
        {
            "enabled": True/False,             # 是否启用
            "configured": True/False,          # 是否配置 API Key
            "ok": True/False,                  # 健康检查通过
            "latency_ms": 12.3,                # 健康检查延迟
            "mode": "http",                    # http/cli/mcp
            "circuit_state": "closed",         # 限流熔断：closed/open
            "cooldown_remaining_sec": 0.0,
            "message": "ok",                   # 错误时的描述
        }
    """
    try:
        from data.hithink_client import HithinkClient
        client = HithinkClient()
        result = client.health_check()

        # 限流熔断器状态（独立查询，不发网络请求）
        circuit_state = "closed"
        cooldown_remaining = 0.0
        try:
            from data.hithink_client import get_limiter
            limiter = get_limiter()
            is_open, cooldown = limiter._is_circuit_open()
            circuit_state = "open" if is_open else "closed"
            cooldown_remaining = round(cooldown, 1)
        except Exception:
            pass

        return {
            "enabled": client.is_enabled,
            "configured": bool(client._config.get("api_key")),
            "ok": bool(result.get("ok")),
            "latency_ms": result.get("latency_ms", 0.0),
            "mode": result.get("mode", client.mode),
            "circuit_state": circuit_state,
            "cooldown_remaining_sec": cooldown_remaining,
            "message": result.get("message", ""),
        }
    except Exception as e:
        return {
            "enabled": False,
            "configured": False,
            "ok": False,
            "mode": "http",
            "circuit_state": "unknown",
            "error": str(e)[:200],
            "message": f"{type(e).__name__}: {str(e)[:200]}",
        }


def get_full_status() -> Dict[str, Any]:
    """一键获取完整状态（供 UI 看板使用）。"""
    return {
        "timestamp": datetime.now().isoformat(),
        "db": get_storage_status(),
        "backups": get_backup_status(),
        "download": get_download_diagnostics(),
        "health": get_data_health(),
        "maintenance": get_maintenance_status(),
        "data_sources": {
            # V26.88+ 9-21 多数据源状态（UI 数据健康看板使用）
            "tushare": get_tushare_status(),
            "hithink": get_hithink_status(),
        },
    }


def trigger_maintenance_now(force_vacuum: bool = False) -> Dict[str, Any]:
    """手动触发维护。"""
    try:
        from data.db_maintenance_scheduler import post_sync_maintenance
        result = post_sync_maintenance(force=force_vacuum)
        return result
    except Exception as e:
        return {"error": str(e)}


def start_scheduler() -> Dict[str, Any]:
    """启动调度器。"""
    try:
        from data.db_maintenance_scheduler import start_db_maintenance
        start_db_maintenance()
        return {"scheduler_started": True}
    except Exception as e:
        return {"error": str(e)}
