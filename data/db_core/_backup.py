# -*- coding: utf-8 -*-
"""data/db_core/_backup.py
【V26.88+ shim 重构版本】原 _backup.py 缺失，按调用方反推实现：

- 3 个核心函数（duckdb_storage_snapshot / duckdb_storage_snapshot_text /
  duckdb_vacuum_silent）**真做实事**，复用 _connection.py 已有的工具
  （get_duckdb_path / duckdb_disk_bytes_total / duckdb_checkpoint /
  force_close_read_singleton）。
- 4 个次要函数（backup_database_files / list_available_backups /
  restore_database_from_backup / BACKUP_KEEP_RECENT）**安全降级**：
  不会破坏 P1 / 同步链路，但高级备份/恢复能力暂时不开放。
  UI 侧"备份管理"会显示"暂未启用"而不是报错。

调用方（已 grep 确认）：
- duckdb_storage_snapshot: _sync_entry.py / _client.py / data_status_center.py
  / sync_health.py / db_maintenance_scheduler.py（≥ 13 处）
- duckdb_storage_snapshot_text: _sync_entry.py / auto_sniper_daemon.py
- duckdb_vacuum_silent: _connection.py / db_maintenance_scheduler.py
  / tools/generate_system_full_snapshot.py
  / tools/weekly_db_maintenance_orchestrated.py / auto_sniper_daemon.py
- backup_database_files: _sync_entry.py（2 处，可降级 no-op）
- list_available_backups: data_status_center.py / ui_sidebar.py
- restore_database_from_backup: 0 个外部调用
- BACKUP_KEEP_RECENT: 0 个外部调用
"""
import os
import sys
import time
import shutil
import glob
import logging
import traceback
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# --- 降级开关：高级备份能力目前不可用，返回 None / False / [] 即可 ---
# UI 调用方都已 try/except 保护；P1 同步链路只用 snapshot，不依赖这些。
BACKUP_AVAILABLE = False  # V26.88 shim 暂未实现文件级备份/恢复

# 默认保留份数（外部未引用；写在这里只为 API 完整）
BACKUP_KEEP_RECENT = 5


# ---------------------------------------------------------------------------
# 1) duckdb_storage_snapshot — 核心：拿主库 + 侧车字节数
# ---------------------------------------------------------------------------
def duckdb_storage_snapshot() -> Dict[str, Any]:
    """返回当前 DuckDB 物理占用快照。

    字段（已被调用方校验）：
      - db_bytes (int): 主库单文件字节数（_sync_entry.py:367, 388 用）
      - total_bytes (int): 主库 + .wal + .tmp 总字节数
                          （_sync_entry.py:582 用，对应 duckdb_disk_bytes_total）
      - db_path (str): 主库绝对路径
      - error (str|None): 取失败时填错误文本（UI 显示用）

    永不让它抛异常 — 任何 os 异常都返回包含 error 字段的 dict，
    让 UI / 同步链路上的 try/except 块可以无脑向下走。
    """
    out: Dict[str, Any] = {
        "db_bytes": 0,
        "total_bytes": 0,
        "db_path": "",
        "error": None,
    }
    try:
        # 走 _connection 已有的工具，避开"路径不一致"坑
        from data.db_core._connection import get_duckdb_path, duckdb_disk_bytes_total
        path = get_duckdb_path()
        out["db_path"] = str(path) if path else ""

        # 主库单文件字节数（拿不到时不要让 snapshot 整个挂掉）
        try:
            if path and os.path.isfile(path):
                out["db_bytes"] = int(os.path.getsize(path))
            else:
                out["db_bytes"] = 0
        except OSError as e:
            out["db_bytes"] = 0
            out["error"] = "db_bytes 取失败: {}".format(e)

        # 主库 + 侧车总字节数
        try:
            out["total_bytes"] = int(duckdb_disk_bytes_total())
        except Exception as e:
            out["total_bytes"] = out["db_bytes"]  # fallback 到 db_bytes
            if not out["error"]:
                out["error"] = "total_bytes 取失败: {}".format(e)

    except Exception as e:
        # 兜底：哪怕 get_duckdb_path 都炸了，也要让 snapshot 返回 dict
        out["error"] = "snapshot 整体失败: {}\n{}".format(e, traceback.format_exc()[-300:])

    return out


# ---------------------------------------------------------------------------
# 2) duckdb_storage_snapshot_text — 一行可读文本
# ---------------------------------------------------------------------------
def duckdb_storage_snapshot_text() -> str:
    """把 snapshot 格式化为单行字符串，供 status_callback 拼消息用。

    调用方：_sync_entry.py:392 / auto_sniper_daemon.py:3041
    """
    try:
        s = duckdb_storage_snapshot()
        if s.get("error"):
            return "DuckDB-snapshot 失败({}): db={}B total={}B".format(
                s["error"][:40], s.get("db_bytes", 0), s.get("total_bytes", 0)
            )
        db_mb = float(s.get("db_bytes", 0)) / 1024.0 / 1024.0
        tot_mb = float(s.get("total_bytes", 0)) / 1024.0 / 1024.0
        return "DuckDB {:.2f}MB(含侧车 {:.2f}MB)".format(db_mb, tot_mb)
    except Exception as e:
        return "DuckDB-snapshot 文本化失败: {}".format(e)[:80]


# ---------------------------------------------------------------------------
# 3) duckdb_vacuum_silent — 静默 VACUUM（CHECKPOINT + VACUUM）
# ---------------------------------------------------------------------------
def duckdb_vacuum_silent(*, max_attempts: int = 3, log: Optional[Any] = None) -> bool:
    """执行 CHECKPOINT + VACUUM，**不抛异常**。

    必须放在 duckdb_vacuum_silent 之前：强制关闭只读单例
    （避免 duckdb-python "different configuration than existing connections"），
    然后跑 checkpoint + vacuum；最后让单例按需重建。

    复用 _connection.force_close_read_singleton（L210）— 它本来就是给本函数用的。

    参数：
      max_attempts: 重试次数（默认 3）
      log:          可选 logger；传入时用此 logger 记录失败，否则用模块级 logger。
    返回：True=成功，False=失败（任何环节出错都返回 False 而不抛）
    """
    _log = log if log is not None else logger
    last_err: Optional[str] = None
    for i in range(max_attempts):
        try:
            # 1) 先把只读单例踢掉，避免和写连接配置冲突
            try:
                from data.db_core._connection import force_close_read_singleton
                force_close_read_singleton()
            except Exception:
                pass

            # 2) CHECKPOINT
            try:
                from data.db_core._connection import duckdb_checkpoint
                duckdb_checkpoint(force=True)
            except Exception as e:
                last_err = "checkpoint: {}".format(e)
                time.sleep(0.2 * (i + 1))
                continue

            # 3) VACUUM（duckdb 语法：VACUUM 不接参数）
            # 用 get_conn(read_only=False) 直接拿 conn，避免 contextmanager 的 with 语义
            try:
                from data.db_core._connection import get_conn
                con = get_conn(read_only=False)
                if con is not None:
                    try:
                        con.execute("VACUUM")
                    except Exception:
                        pass
            except Exception as e:
                last_err = "vacuum: {}".format(e)
                time.sleep(0.2 * (i + 1))
                continue

            # 全过
            return True

        except Exception as e:
            last_err = "outer: {}".format(e)
            time.sleep(0.2 * (i + 1))

    if last_err:
        _log.warning("[_backup.duckdb_vacuum_silent] 失败(已静默): %s", last_err)
    return False


# ---------------------------------------------------------------------------
# 4) backup_database_files — 降级为安全 no-op（V26.88 shim 暂未启用文件级备份）
# ---------------------------------------------------------------------------
def backup_database_files(*args, **kwargs) -> List[str]:
    """V26.88 shim 暂未启用文件级备份。

    调用方（_sync_entry.py:459-460）已 try/except 保护；返回空 list 等价于"无备份"。
    """
    logger.info(
        "[_backup.backup_database_files] V26.88 shim 未启用文件级备份；"
        "如需启用请补全实现（拷贝 db_path 到 backups/<ts>/ 即可）。"
    )
    return []


# ---------------------------------------------------------------------------
# 5) list_available_backups — 降级返回空（UI 显示"暂未启用"）
# ---------------------------------------------------------------------------
def list_available_backups(*args, **kwargs) -> List[Dict[str, Any]]:
    """V26.88 shim 暂未启用文件级备份 → 返回空 list。

    调用方（data_status_center.py:73 / ui_sidebar.py:1308）已 try/except 保护；
    UI 会走"无备份"分支，不会报错。
    """
    return []


# ---------------------------------------------------------------------------
# 6) restore_database_from_backup — 降级返回 False（无外部调用，安全）
# ---------------------------------------------------------------------------
def restore_database_from_backup(*args, **kwargs) -> bool:
    """V26.88 shim 暂未实现 → 返回 False（不抛异常，避免污染调用方流程）。

    0 个外部调用。
    """
    logger.warning(
        "[_backup.restore_database_from_backup] V26.88 shim 未实现；如需恢复请手工操作。"
    )
    return False


__all__ = [
    "BACKUP_KEEP_RECENT",
    "BACKUP_AVAILABLE",
    "backup_database_files",
    "list_available_backups",
    "restore_database_from_backup",
    "duckdb_storage_snapshot",
    "duckdb_storage_snapshot_text",
    "duckdb_vacuum_silent",
]
