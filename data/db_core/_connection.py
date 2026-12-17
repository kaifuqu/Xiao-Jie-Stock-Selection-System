# -*- coding: utf-8 -*-
"""
data/db_core/_connection.py
原 data/db_core.py L1-L122 + L508-L1272（V26.88 拆分合并而成）

【职责】
- 配置加载与项目根解析
- DuckDB 主库绝对路径 / 探活 / 关闭
- 全局 DuckDB 连接池（写/只读单例 + 短时独占）
- 锁重试与死单例自愈（ST-P0-02 / ST-P0-03 / ST-P0-07 / ST-P0-12）
- Tushare Pro 初始化入口
- 表存在性检查 / DROP TABLE IF EXISTS 解析

【公开 API】（14 个，全 SHIM_API.md 锁住）
- get_duckdb_path / duckdb_checkpoint / duckdb_disk_bytes_total
- probe_duckdb_lock / init_tushare_pro
- get_conn / get_read_conn_singleton / get_write_conn / get_read_conn
- table_exists / duckdb_resolve_table_sql_id / duckdb_drop_table_if_exists_resolved
- close_db / release_write_conn_for_yield
- get_project_root（同时被 _trade_dates 依赖，向上提升到本文件）
"""
from contextlib import contextmanager
import os
import sys
import logging
import threading
import time
import random
import re
from typing import Any, Dict, List, Optional, Tuple

import duckdb
import tushare as ts
import yaml

# ---------------------------------------------------------------------------
# 动态导入：保证从任意工作目录启动时均可找到 core 包
# ---------------------------------------------------------------------------
try:
    from core.indicator_calc import precompute_indicators
except ImportError:
    current_dir = os.path.dirname(os.path.abspath(__file__))
    project_root = os.path.dirname(os.path.dirname(current_dir))
    if project_root not in sys.path:
        sys.path.append(project_root)
    try:
        from core.indicator_calc import precompute_indicators
    except ImportError:
        logging.warning("⚠️ 无法导入 precompute_indicators，请确保 core/indicator_calc.py 存在。")
        precompute_indicators = lambda x: x

try:
    from core.stock_name_utils import normalize_stock_display_name
except ImportError:
    def normalize_stock_display_name(name):
        return str(name or "").strip()

# ---------------------------------------------------------------------------
# 配置加载
# ---------------------------------------------------------------------------
_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT_HINT = os.path.dirname(os.path.dirname(_THIS_DIR))  # data/db_core/_connection.py -> data -> project_root


def _resolve_project_root():
    """自 data/db_core/ 所在目录向上查找包含 config.yaml 的目录，作为项目根。"""
    d = _PROJECT_ROOT_HINT
    for _ in range(16):
        cfg = os.path.join(d, "config.yaml")
        if os.path.isfile(cfg):
            return d
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    fallback = _PROJECT_ROOT_HINT
    logging.warning("未在父目录链上找到 config.yaml，回退项目根（旧逻辑）: %s", fallback)
    return fallback


_PROJECT_ROOT = os.path.abspath(_resolve_project_root())
_CONFIG_PATH = os.path.join(_PROJECT_ROOT, "config.yaml")
_SECTOR_RANK_LAST_SB_SYNC_TRY_TS = 0.0
_SECTOR_RANK_LAST_SB_WARN_TS = 0.0
_SECTOR_RANK_SB_SYNC_COOLDOWN_SEC = 15 * 60
_SECTOR_RANK_WARN_COOLDOWN_SEC = 10 * 60

try:
    with open(_CONFIG_PATH, "r", encoding="utf-8") as f:
        config = yaml.safe_load(f)
except FileNotFoundError:
    logging.error(f"❌ 未找到配置文件: {_CONFIG_PATH}，将使用内置默认数据库路径。")
    config = {}
except Exception as e:
    logging.error(f"❌ 读取 config.yaml 失败: {e}，将使用内置默认数据库路径。")
    config = {}

# DuckDB 主库绝对路径（项目根 / data / 文件名）
_raw_db = (config.get("database") or {}).get("file") or "quant_data.duckdb"
_db_name = os.path.basename(str(_raw_db).replace("\\", "/"))
if not _db_name.lower().endswith(".duckdb"):
    _db_name = "quant_data.duckdb"
db_path = os.path.abspath(os.path.join(_PROJECT_ROOT, "data", _db_name))
os.makedirs(os.path.dirname(db_path), exist_ok=True)
logging.info(
    "DuckDB 主库绝对路径（请在此路径查找 quant_data.duckdb）: %s | pid=%s",
    db_path,
    os.getpid(),
)


def get_project_root():
    """与主库路径一致的项目根目录（绝对路径），供诊断与其它模块复用。"""
    return _PROJECT_ROOT


# ---------------------------------------------------------------------------
# 全局连接（写 / 只读）
# ---------------------------------------------------------------------------
_conn_lock = threading.RLock()
_write_con = None
_read_con = None
_save_in_progress = False

# 【首屏提速 2026-12-17】跨进程占库命令冷却：
# 主库被另一进程（daemon / 看板服务）独占时，只读连接会以「另一个程序正在使用此文件」失败。
# 旧实现每次调用都重新尝试连接并刷一条 ST-P0-08 warning —— UI 首屏会打出上百条 warning、
# 并叠加几十次失败的 open（每次约 0.07s + 日志 IO）。这里加一个很短的冷却窗口：
#   · 冷却期内直接返回（不重新 open、不刷 warning）；
#   · 首次判负记一条 warning，窗口内重复只记 debug；
#   · 连接一旦成功立即清零冷却。
# 可用环境变量 XJ_READ_LOCK_COOLDOWN_SEC 覆盖（默认 3.0s；设 0 关闭该行为）。
def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        return default


_READ_LOCK_COOLDOWN_SEC = max(0.0, _env_float("XJ_READ_LOCK_COOLDOWN_SEC", 3.0))
_READ_LOCK_BLOCK_UNTIL_MONO = 0.0
_READ_LOCK_LAST_LOG_MONO = 0.0

# 跨进程占库的错误文本（DuckDB 在不同系统/版本下措辞不同，全部兜住）
_READ_LOCK_PATTERNS = (
    "another program is using",   # 英文
    "另一个程序正在使用",          # 中文 Windows
    "conflicting lock",           # Conflicting lock is held in ...
    "could not set lock",         # Could not set lock on file
    "file is already open in",    # File is already open in <pid>
    "database is locked",
)


def _read_lock_error_text(err: BaseException) -> bool:
    """是否为「主库被另一进程独占」类错误。"""
    try:
        txt = str(err or "").lower()
        return any(p in txt for p in _READ_LOCK_PATTERNS)
    except Exception:  # noqa: BLE001
        return False


def _note_read_lock_blocked(err: BaseException) -> None:
    """记录跨进程占库事件：设冷却窗口 + 按窗口节流日志。"""
    global _READ_LOCK_BLOCK_UNTIL_MONO, _READ_LOCK_LAST_LOG_MONO
    now = time.monotonic()
    if _READ_LOCK_COOLDOWN_SEC > 0:
        _READ_LOCK_BLOCK_UNTIL_MONO = now + _READ_LOCK_COOLDOWN_SEC
    if (now - float(_READ_LOCK_LAST_LOG_MONO or 0.0)) >= max(1.0, _READ_LOCK_COOLDOWN_SEC):
        _READ_LOCK_LAST_LOG_MONO = now
        logging.warning(
            "【ST-P0-08】只读连接 IO 冲突：主库被其他进程独占，%.1fs 内走退路不重试（%s）",
            _READ_LOCK_COOLDOWN_SEC, str(err)[:160],
        )
    else:
        logging.debug("[ST-P0-08] 只读连接仍在冷却窗口内，跳过重连尝试: %s", str(err)[:120])
_write_con_last_ok_monotonic: float = 0.0
_WRITE_CON_PING_COOLDOWN_SEC: float = 30.0

# =====================================================================================
# 【2026-12-17】主库被外部进程独占时，只读回退到 live_panel 的 VSS 快照库
# -------------------------------------------------------------------------------------
# 背景：daemon 以独占锁持有 data/quant_data.duckdb，任何进程（含只读）在 daemon 运行时
# 都无法打开主库。live_panel 每 60s 用 VSS 卷影副本把主库导出为 live_panel/cache/live.duckdb
# （与 8787 看板同源）。这里让 data 层在「主库只读连接失败（另一进程占库）」时自动回退到该
# 快照库，使 Streamlit UI 在 daemon 运行时也能读到（最多约 60s 旧的）只读数据。
#
# 安全设计（关键）：
#   1. 只读：快照库一律 read_only=True 打开，绝不写入；
#   2. 不长期持句柄：快照连接按「空闲 N 秒释放 + 每 M 秒轮换」管理，避免长期占用句柄
#      导致 live_panel 每 60s 的 os.replace 反复失败（Windows 下打开的文件无法被替换）；
#   3. 陈旧保护：快照文件 mtime 超过上限（默认 600s）则判定不可用，回退为「无数据」；
#   4. 可一键关闭：XJ_READ_SNAPSHOT_FALLBACK=0；
#   5. 可观测：get_read_source() 暴露当前读源（main/snapshot/none）与快照年龄，供 UI 明示。
# =====================================================================================


def _env_flag(name: str, default: bool = True) -> bool:
    raw = os.environ.get(name, "")
    if raw == "":
        return default
    return str(raw).strip().lower() not in ("0", "false", "off", "no", "disabled")


_READ_SNAPSHOT_FALLBACK = _env_flag("XJ_READ_SNAPSHOT_FALLBACK", True)
_SNAPSHOT_MAX_AGE_SEC = max(0.0, _env_float("XJ_SNAPSHOT_MAX_AGE_SEC", 600.0))
_SNAPSHOT_IDLE_CLOSE_SEC = max(0.0, _env_float("XJ_SNAPSHOT_IDLE_CLOSE_SEC", 5.0))
_SNAPSHOT_ROTATE_SEC = max(0.0, _env_float("XJ_SNAPSHOT_ROTATE_SEC", 8.0))
_SNAPSHOT_MAIN_PROBE_SEC = max(0.0, _env_float("XJ_SNAPSHOT_MAIN_PROBE_SEC", 30.0))

_SNAPSHOT_DB = (
    os.environ.get("XJ_SNAPSHOT_DB")
    or os.path.abspath(os.path.join(_PROJECT_ROOT, "live_panel", "cache", "live.duckdb"))
)

_snapshot_con = None
_snapshot_open_mono = 0.0
_snapshot_last_use_mono = 0.0
_snapshot_last_warn_mono = 0.0
_read_source = "main"  # "main" | "snapshot" | "none"


def snapshot_db_path() -> str:
    """当前配置的回退快照库路径。"""
    return _SNAPSHOT_DB


def _snapshot_age_sec() -> Optional[float]:
    try:
        return max(0.0, time.time() - os.path.getmtime(_SNAPSHOT_DB))
    except Exception:  # noqa: BLE001
        return None


def _close_snapshot_con(reason: str = "") -> None:
    global _snapshot_con, _snapshot_open_mono, _snapshot_last_use_mono
    if _snapshot_con is not None:
        try:
            _snapshot_con.close()
        except Exception:  # noqa: BLE001
            pass
    _snapshot_con = None
    _snapshot_open_mono = 0.0
    _snapshot_last_use_mono = 0.0
    if reason:
        logging.debug("[snapshot] closed (%s)", reason)


def _acquire_snapshot_con(*_args, **_kwargs):
    """在 _conn_lock 持有下调用：取（或按空闲/轮换策略重建）快照只读连接。

    返回连接或 None（不可用/过期/被关闭）。绝不抛异常。
    """
    global _snapshot_con, _snapshot_open_mono, _snapshot_last_use_mono, _snapshot_last_warn_mono, _read_source

    if not _READ_SNAPSHOT_FALLBACK:
        return None
    now = time.monotonic()
    if not os.path.exists(_SNAPSHOT_DB):
        _read_source = "none"
        return None
    age = _snapshot_age_sec()
    if age is None:
        _read_source = "none"
        return None
    if _SNAPSHOT_MAX_AGE_SEC > 0 and age > _SNAPSHOT_MAX_AGE_SEC:
        _close_snapshot_con("stale")
        _read_source = "none"
        if (now - float(_snapshot_last_warn_mono or 0.0)) >= 60.0:
            _snapshot_last_warn_mono = now
            logging.warning(
                "[snapshot] 快照库陈旧（%.0fs > %.0fs 上限），不用于只读回退；请确认 live_panel 在运行",
                age, _SNAPSHOT_MAX_AGE_SEC,
            )
        return None

    # 轮换/空闲检查：长期持句柄会阻塞 live_panel 的 os.replace
    if _snapshot_con is not None:
        open_for = now - float(_snapshot_open_mono or 0.0)
        idle_for = now - float(_snapshot_last_use_mono or 0.0)
        if (_SNAPSHOT_ROTATE_SEC > 0 and open_for > _SNAPSHOT_ROTATE_SEC) or (
            _SNAPSHOT_IDLE_CLOSE_SEC > 0 and idle_for > _SNAPSHOT_IDLE_CLOSE_SEC
        ):
            _close_snapshot_con("rotate_idle")

    if _snapshot_con is not None:
        _snapshot_last_use_mono = now
        _read_source = "snapshot"
        return _snapshot_con

    try:
        con = duckdb.connect(_SNAPSHOT_DB, read_only=True)
        con.execute("SELECT 1").fetchall()
        _snapshot_con = con
        _snapshot_open_mono = now
        _snapshot_last_use_mono = now
        _read_source = "snapshot"
        logging.info(
            "[snapshot] 只读回退到 live_panel 快照库：%s（age=%.0fs）",
            _SNAPSHOT_DB, age,
        )
        return con
    except Exception as e:  # noqa: BLE001
        _read_source = "none"
        if (now - float(_snapshot_last_warn_mono or 0.0)) >= 60.0:
            _snapshot_last_warn_mono = now
            logging.warning("[snapshot] 打开快照库失败，暂不可用: %s", str(e)[:160])
        return None


def get_read_source() -> Dict[str, Any]:
    """当前只读数据来源（供 UI 明示：「主库」还是「快照」，以及快照年龄）。

    返回 dict：{source, path, age_sec, fallback_enabled}
    """
    try:
        src = _read_source
        # 实际以连接是否存在为准，避免状态陈旧
        if _snapshot_con is not None:
            src = "snapshot"
        elif _read_con is not None or _write_con is not None:
            src = "main" if src == "main" else src
        return {
            "source": src,
            "path": _SNAPSHOT_DB if src == "snapshot" else db_path,
            "age_sec": _snapshot_age_sec(),
            "fallback_enabled": bool(_READ_SNAPSHOT_FALLBACK),
        }
    except Exception as e:  # noqa: BLE001
        return {"source": "none", "path": "", "age_sec": None, "fallback_enabled": False, "error": str(e)[:120]}


def _duckdb_connect_write():
    """统一写连接创建入口，便于后续收口连接策略。

    【V26.88+ shim 修复】duckdb-python 要求**同一数据库文件的所有连接** ``config`` 完全一致，
    否则会抛 ``Connection Error: Can't open a connection to same database file with a different
    configuration than existing connections``。这里显式传 ``config={}`` 与
    ``_duckdb_connect_readonly`` 保持完全一致，避免 ``duckdb_vacuum_silent`` 在只读连接已
    存在时再次打开写连接被拒。
    """
    return duckdb.connect(db_path, config={})


def _invalidate_write_con(reason: str = "") -> None:
    """写连接失效统一处理：清空引用 + 重置 ping 冷却时间戳。"""
    global _write_con, _write_con_last_ok_monotonic
    _write_con = None
    _write_con_last_ok_monotonic = 0.0


def _duckdb_connect_readonly():
    """统一只读连接创建入口（读写同配置模式）。

    【V30.1 连接模型统一 2026-10-16】DuckDB 1.5.x 要求同一数据库文件的所有连接配置
    完全一致，read_only=True 与读写连接被视为两种不同配置，进程内混用会抛
    "Can't open a connection to same database file with a different configuration"。

    旧实现里只读单例（_read_con）与写单例/短写连接在同一进程内无法共存（先只读后写、
    先只读后写两种顺序都失败）。结果是 core.scan.pipeline 扫描成功后调
    save_signal_log 取写连接必失败，异常又被 intraday_snapshots.save_signal_log 以
    logging.debug 吞掉，于是 P2~P5 选了票却从不写 signal_log，战法有效性与事后回看
    全部无数据。

    统一为「进程内只保留 read-write 配置的连接」后，多个连接可自由并存
    （只读语义仍由调用方保证：只读路径只执行 SELECT），实测 8 并发读 + 5 并发短写
    0 失败。跨进程排他语义不变：DuckDB 仍只允许一个进程持有写连接。
    """
    return duckdb.connect(db_path, config={})


def _duckdb_is_lock_error(exc: BaseException) -> bool:
    """识别 DuckDB 文件锁 / 并发写导致的可重试错误。"""
    msg = str(exc).lower()
    if "database is locked" in msg:
        return True
    if "could not set lock" in msg:
        return True
    if "serialization conflict" in msg and "transaction" in msg:
        return True
    if "another program" in msg or "进程无法访问" in msg:
        return True
    if "cannot open file" in msg and "io error" in msg:
        return True
    if "connection already closed" in msg or "connection is closed" in msg:
        return True
    return False


def _duckdb_is_closed_connection_error(exc: BaseException) -> bool:
    """识别 DuckDB 连接对象已死的错误（不是文件锁，但同样可重试）。"""
    low = str(exc or "").lower()
    needles = (
        "connection already closed",
        "connection is closed",
        "connection object is closed",
    )
    return any(n in low for n in needles)


def _duckdb_drop_dead_singletons():
    """检测到连接对象已死时，清空全局单例，让下一次 get_conn() 走 lazy 重建路径。"""
    global _write_con, _read_con
    cleared = []
    skip_drop = bool(_save_in_progress)

    for slot_name, slot_obj in (("_write_con", _write_con), ("_read_con", _read_con)):
        con = slot_obj
        if con is None:
            continue
        try:
            con.execute("SELECT 1").fetchone()
        except Exception as e:
            msg = str(e).lower()
            is_dead = (
                "connection already closed" in msg
                or "connection is closed" in msg
                or "connection object is closed" in msg
            )
            if is_dead:
                if skip_drop:
                    cleared.append(f"{slot_name}(skip_drop, save_in_progress)")
                    continue
                if slot_name == "_write_con":
                    _invalidate_write_con("drop_dead_singletons")
                else:
                    _read_con = None
                cleared.append(slot_name)
                try:
                    con.close()
                except Exception:
                    pass
    return cleared


def force_close_read_singleton() -> bool:
    """【V26.88+ shim 修复】强制关闭并清空只读连接单例，供 ``_backup.duckdb_vacuum_silent``
    等「需要独占写连接」的临界区使用。

    与仅 ``_read_con.close()`` 不同：必须把模块级单例引用也置 ``None``，否则下次 ``duckdb.connect``
    打开相同 db_path 时仍会因 duckdb-python 内部「同库不同 read_only 配置」检查报
    ``Connection Error: Can't open a connection to same database file with a different
    configuration than existing connections``。"""
    global _read_con
    if _read_con is None:
        return False
    try:
        try:
            _read_con.close()
        except Exception:
            pass
    finally:
        _read_con = None
    return True


def _duckdb_transient_connect_error(exc: BaseException) -> bool:
    """只读 connect 阶段的瞬时可重试错误识别。"""
    raw = str(exc or "")
    low = raw.lower()
    if "different configuration" in low and "same database file" in low:
        return False
    needles = (
        "cannot open file",
        "io error",
        "already open",
        "another program",
        "being used by another",
        "进程无法访问",
        "database is locked",
        "could not set lock",
        "conflicting lock",
        "could not obtain",
        "latch",
        "temporarily unavailable",
    )
    if any(x in low for x in needles):
        return True
    if "quant_data.duckdb" in low and ("lock" in low or "error" in low or "busy" in low):
        return True
    return False


def _duckdb_write_with_lock_retry(operation_label, write_fn, max_attempts=5):
    """写库自适应避让：捕获 database is locked 等锁冲突时退避重试。

    【V26.88+10-14】最终失败时，从 DuckDB 错误信息中解析占用锁的 PID 并明确告警，
    提示用户去停掉对应进程（Streamlit/daemon 残留或 IDE 调试 Python）。
    """
    for attempt in range(max_attempts):
        try:
            return write_fn()
        except Exception as e:
            if attempt < max_attempts - 1 and _duckdb_is_lock_error(e):
                msg_low = str(e).lower()
                if "connection already closed" in msg_low or "connection is closed" in msg_low:
                    with _conn_lock:
                        cleared = _duckdb_drop_dead_singletons()
                    if cleared:
                        logging.warning(
                            "【写库】%s 检测到死连接单例 %s，已清空待 lazy 重建 (attempt %s/%s): %s",
                            operation_label, cleared, attempt + 1, max_attempts, e,
                        )
                        continue
                delay = 0.15 * (2 ** attempt) + random.uniform(0, 0.12)
                try:
                    from . import _write_metrics as _wm2
                    _wm2.record_lock_retry()
                except Exception:  # noqa: BLE001
                    pass
                logging.warning(
                    "【写库避让】%s 遇锁 (%s/%s)，等待 %.2fs 后重试: %s",
                    operation_label, attempt + 1, max_attempts, delay, e,
                )
                time.sleep(delay)
                continue
            # 最终失败：解析占锁 PID 并给出明确指引（仅对锁错误）
            if _duckdb_is_lock_error(e):
                pid = _duckdb_err_pid(str(e))
                hint = (
                    f"⚠️ DuckDB 写入彻底失败：另有 Python 进程{f' (PID {pid})' if pid else ''} 长期独占"
                    f" quant_data.duckdb。\n"
                    "   请先在任务管理器结束该进程（Streamlit/daemon 残留/IDE 调试 Python），"
                    "再重新触发同步。\n"
                    "   （PowerShell 杀进程：Stop-Process -Id <PID> -Force）"
                )
                logging.error(hint)
            raise


def _duckdb_err_pid(err: str):
    m = re.search(r"PID\s+(\d+)", err, flags=re.IGNORECASE)
    return m.group(1) if m else None


def _duckdb_sanitize_orphan_wal():
    """若主库 .duckdb 不存在但存在同名 .wal，删除孤立侧车文件。"""
    if os.path.isfile(db_path):
        return
    for _ in range(15):
        if os.path.isfile(db_path):
            return
        time.sleep(0.05)
    for suffix in (".wal", ".tmp"):
        side = db_path + suffix
        if not os.path.isfile(side):
            continue
        logging.warning(
            "检测到无主库文件的孤立侧车文件（期望主库: %s），将删除: %s",
            db_path, side,
        )
        try:
            os.remove(side)
        except OSError as e:
            logging.error("无法删除孤立文件 %s: %s", side, e)


def _duckdb_recover_from_corrupt_wal_connect_error(err: BaseException) -> bool:
    """DuckDB 在重放损坏 WAL 时可能抛出 INTERNAL Error。"""
    msg = str(err)
    if "Failure while replaying WAL file" not in msg:
        return False

    m = re.search(r'replaying WAL file\s+"([^"]+\.wal)"', msg)
    wal_path = m.group(1) if m else (db_path + ".wal")
    wal_path = wal_path.replace("\\\\?\\", "").replace("\\\\?", "")

    if not wal_path.lower().endswith(".wal"):
        wal_path = db_path + ".wal"

    ts_int = int(time.time())
    if os.path.isfile(wal_path):
        bak_path = f"{wal_path}.bak_corrupt_{ts_int}"
        try:
            os.replace(wal_path, bak_path)
            logging.warning(
                "DuckDB WAL 重放失败已恢复：已备份并丢弃损坏 WAL（%s -> %s），错误: %s",
                wal_path, bak_path, err,
            )
        except OSError as e:
            logging.error("无法备份损坏 WAL（%s）：%s", wal_path, e)
            return False
    else:
        logging.warning(
            "DuckDB WAL 重放失败但未找到待恢复的 WAL 文件: %s（仍将尝试重连）。错误: %s",
            wal_path, err,
        )

    tmp_path = db_path + ".tmp"
    if os.path.isfile(tmp_path):
        try:
            os.replace(tmp_path, f"{tmp_path}.bak_corrupt_{ts_int}")
        except OSError:
            pass

    return True


# 模块加载时尽早清理孤立 WAL
_duckdb_sanitize_orphan_wal()


# ---------------------------------------------------------------------------
# 公开 API：连接入口
# ---------------------------------------------------------------------------
def get_conn(read_only: bool = False):
    """获取（懒创建）全局写连接。read_only=True 转发到 get_read_conn()。"""
    if read_only:
        return get_read_conn()
    global _write_con, _read_con, _write_con_last_ok_monotonic
    with _conn_lock:
        if _write_con is not None and not _save_in_progress:
            _now_mono = time.monotonic()
            _need_ping = (
                _write_con_last_ok_monotonic == 0.0
                or (_now_mono - _write_con_last_ok_monotonic) >= _WRITE_CON_PING_COOLDOWN_SEC
            )
            if _need_ping:
                try:
                    # 【V29.1 DuckDB 2.0 修复】必须 fetchall() 排空结果集：
                    # 只 fetchone() 会让连接残留 pending result，
                    # 后续对同一连接 register()/unregister() 会抛
                    # 「Resource In Use Error: connection has an unfinished result」。
                    _write_con.execute("SELECT 1").fetchall()
                    _write_con_last_ok_monotonic = _now_mono
                except Exception as _e_ping_w:
                    _write_con_last_ok_monotonic = 0.0
                    if _duckdb_is_closed_connection_error(_e_ping_w):
                        logging.warning(
                            "【ST-P0-12】get_conn 检测到 _write_con 已死，清空并 lazy 重建: %s", _e_ping_w
                        )
                        try:
                            _write_con.close()
                        except Exception:
                            pass
                        _invalidate_write_con("ping_dead_in_get_conn")
                        if _read_con is not None:
                            try:
                                _read_con.close()
                            except Exception:
                                pass
                            _read_con = None
        if _write_con is None:
            if _read_con is not None:
                try:
                    _read_con.close()
                except Exception:
                    pass
                _read_con = None
            _duckdb_sanitize_orphan_wal()
            try:
                _write_con = _duckdb_connect_write()
            except Exception as e:
                if _duckdb_recover_from_corrupt_wal_connect_error(e):
                    _write_con = _duckdb_connect_write()
                else:
                    raise
            try:
                _write_con.execute("PRAGMA wal_autocheckpoint='64 MB'")
            except Exception:
                pass
            _write_con_last_ok_monotonic = time.monotonic()
            logging.info(f"DuckDB 写连接已创建: {db_path}")
        return _write_con


def get_read_conn_singleton(*, max_wait_sec: float = 0.0):
    """只读查询用连接（进程内单例；主库被独占时回退到 live_panel 快照库）。"""
    global _read_con, _write_con, _READ_LOCK_BLOCK_UNTIL_MONO, _read_source
    budget = float(max_wait_sec) if float(max_wait_sec) > 0 else 18.0
    deadline = time.time() + budget
    last_err: Optional[BaseException] = None
    attempt = 0
    while time.time() < deadline:
        with _conn_lock:
            if _write_con is not None and not _save_in_progress:
                try:
                    # 【V29.1 DuckDB 2.0 修复】同上：排空 pending result，
                    # 否则本次 ping 会让随后在本连接上的 register() 失败。
                    _write_con.execute("SELECT 1").fetchall()
                    return _write_con
                except Exception:
                    _invalidate_write_con("read_path_defensive_ping")
            elif _write_con is not None:
                _read_source = "main"
                return _write_con
            if _read_con is not None:
                _read_source = "main"
                return _read_con
            # 【首屏提速 2026-12-17】跨进程占库冷却：窗口内不重连、不刷 warning，
            # 优先回退到 live_panel 快照库（只读、近似实时），否则走退路。
            if _READ_LOCK_COOLDOWN_SEC > 0 and time.monotonic() < _READ_LOCK_BLOCK_UNTIL_MONO:
                _snap = _acquire_snapshot_con()
                if _snap is not None:
                    return _snap
                return _write_con if _write_con is not None else None
            if not os.path.exists(db_path):
                return get_conn()
            try:
                _read_con = _duckdb_connect_readonly()
                _READ_LOCK_BLOCK_UNTIL_MONO = 0.0
                _read_source = "main"
                _close_snapshot_con("main_recovered")
                logging.info(f"DuckDB 只读连接已创建: {db_path}")
                return _read_con
            except Exception as e:
                last_err = e
                if _read_lock_error_text(last_err):
                    _note_read_lock_blocked(last_err)
                    # 主库被外部进程独占 → 回退到 live_panel 快照库（只读）
                    _snap = _acquire_snapshot_con()
                    if _snap is not None:
                        return _snap
                    if _write_con is not None:
                        _read_source = "main"
                        return _write_con
                    _read_source = "none"
                    return None
                if _duckdb_recover_from_corrupt_wal_connect_error(e):
                    try:
                        _read_con = _duckdb_connect_readonly()
                        _READ_LOCK_BLOCK_UNTIL_MONO = 0.0
                        _read_source = "main"
                        _close_snapshot_con("main_recovered")
                        logging.info(f"DuckDB 只读连接已恢复: {db_path}")
                        return _read_con
                    except Exception as e2:
                        last_err = e2
                if not _duckdb_transient_connect_error(last_err):
                    logging.error("DuckDB 只读连接失败（非占锁类，不重试）: %s", last_err)
                    return None
        attempt += 1
        if attempt == 1 or attempt % 8 == 0:
            logging.warning(
                "DuckDB 只读连接受阻（另一进程可能占库），退避中 attempt=%s: %s",
                attempt, last_err,
            )
        time.sleep(min(8.0, 0.4 * (1.45 ** min(attempt, 14))))
    logging.error("DuckDB 只读在 %.0fs 窗口内仍无法连接，返回空连接: %s", budget, last_err)
    return None


@contextmanager
def get_write_conn():
    """read_only=False 的独占短连接 contextmanager。"""
    con = None
    try:
        from . import _write_metrics as _wm
    except Exception:  # noqa: BLE001
        _wm = None
    t0 = _wm.pf() if _wm else 0.0
    try:
        _duckdb_sanitize_orphan_wal()
        try:
            con = _duckdb_connect_write()
        except Exception as e:
            if _duckdb_recover_from_corrupt_wal_connect_error(e):
                con = _duckdb_connect_write()
            else:
                raise
        if _wm:
            try:
                _wm.record_conn_open(_wm.ms_since(t0))
            except Exception:  # noqa: BLE001
                pass
        yield con
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass


@contextmanager
def get_read_conn(read_only: bool = True, *, max_wait_sec: float = 0.0):
    """只读（或显式 read_only=False 的直连）连接 contextmanager。

    max_wait_sec：只读单例连接的最长等待秒数（0=默认 18s）。
    轻量展示型查询（如侧栏健康快照）应传小值，避免守护进程占库时 UI 长时间卡顿。
    """
    con = None
    try:
        if read_only:
            con = get_read_conn_singleton(max_wait_sec=max_wait_sec)
            if con is None:
                if not os.path.exists(db_path):
                    with get_write_conn() as wc:
                        yield wc
                    return
                # 【2026-11-23 修复】单例已明确返回 None（通常是另一进程占库），
                # 此处再裸调 _duckdb_connect_readonly() 必然重复撞同一个锁，
                # 且异常会直接穿透给调用方 —— 与「优雅降级」的语义相反。
                # 改为：尝试一次直连，失败则 yield None 让调用方按「无数据」处理。
                try:
                    con = _duckdb_connect_readonly()
                except Exception as _e_ro:
                    logging.debug("只读直连失败，降级为无连接返回: %s", _e_ro)
                    yield None
                    return
            # 【2026-12-09 并发修复】单例是进程内共享连接，多线程同时 .execute
            # 会触发 "connection is busy with another call; use a separate
            # connection from cursor()"。cursor() 子连接共享同一 DB 实例、
            # 开销极小、事务独立，彻底消除跨线程争用（今日 71 条 Resource
            # In Use ERROR 与盘中阀门/均线瞬时失明均源于此）。
            try:
                child = con.cursor()
            except Exception as _e_cur:  # noqa: BLE001
                logging.debug("cursor 子连接创建失败，回退共享单例: %s", _e_cur)
                child = con
            try:
                yield child
            finally:
                if child is not con:
                    try:
                        child.close()
                    except Exception:  # noqa: BLE001
                        pass
            return
        if not os.path.exists(db_path):
            with get_write_conn() as wc:
                yield wc
            return
        con = _duckdb_connect_write()
        yield con
    finally:
        if con is not None and not read_only:
            try:
                con.close()
            except Exception:
                pass


def get_duckdb_path():
    """与 get_conn 使用同一解析后的绝对路径，供热成像等直连 DuckDB 的模块复用。"""
    return db_path


def duckdb_checkpoint(force: bool = False, max_attempts: int = 5):
    """
    大事务（如全表 DROP + 全量 INSERT）后执行，将 WAL 落盘合并，抑制 .duckdb + .wal 体积无谓翻倍。
    - 默认使用 `CHECKPOINT`（尽量不阻塞）。
    - 若外部仍有活跃连接导致 checkpoint 不能及时完成，可传 `force=True` 使用 `FORCE CHECKPOINT`。
    """
    last_err = None
    for attempt in range(max_attempts):
        try:
            con = get_conn()
            con.execute("FORCE CHECKPOINT" if force else "CHECKPOINT")
            return
        except Exception as e:
            last_err = e
            emsg = str(e).lower()
            is_dead = (
                "connection already closed" in emsg
                or "connection is closed" in emsg
                or "connection object is closed" in emsg
            )
            if is_dead:
                with _conn_lock:
                    if _write_con is not None:
                        try:
                            _write_con.close()
                        except Exception:
                            pass
                        _invalidate_write_con("checkpoint_dead")
                if attempt < max_attempts - 1:
                    time.sleep(0.05 + random.uniform(0, 0.05))
                    continue
                break
            if attempt < max_attempts - 1 and _duckdb_is_lock_error(e):
                delay = 0.2 * (2 ** attempt) + random.uniform(0, 0.1)
                time.sleep(delay)
                continue
            break
    if last_err is not None:
        logging.warning("V26 duckdb_checkpoint(%s) 失败（%s/%s）: %s", force, attempt + 1, max_attempts, last_err)


def duckdb_disk_bytes_total():
    """主库文件 + 可能存在的侧车文件（.wal / .tmp）字节数，供 UI 展示「真实占用」。"""
    total = 0
    base = db_path
    for p in (base, base + ".wal", base + ".tmp"):
        try:
            if os.path.isfile(p):
                total += os.path.getsize(p)
        except OSError:
            continue
    return total


def duckdb_probe_writable(timeout_sec: float = 2.0) -> Tuple[bool, Optional[str], Optional[str]]:
    """快速探测当前进程能否拿到 DuckDB 写连接。

    返回 (ok, error_short, pid_holder)
        - ok=True：可以直接写库
        - ok=False：另有进程占锁，pid_holder 为占用方 PID（若能从错误中解析出来）

    用法：在 sync_missing_days_batch 等长链路操作入口先调一次，
    若 ok=False，立刻向用户报错并退出，避免白白下载 1532 行生肉后才发现写不进。

    【V26.88+10-14】
    """
    deadline = time.monotonic() + timeout_sec
    last_err: Optional[str] = None
    while time.monotonic() < deadline:
        try:
            con = _duckdb_connect_write()
            try:
                con.execute("PRAGMA wal_autocheckpoint='64 MB'")
                con.execute("SELECT 1").fetchone()
            finally:
                try:
                    con.close()
                except Exception:
                    pass
            return True, None, None
        except Exception as e:
            last_err = str(e)
            if not _duckdb_is_lock_error(e):
                return False, last_err, None
            pid = _duckdb_err_pid(last_err) if last_err else None
            return False, last_err, pid
    return False, last_err, _duckdb_err_pid(last_err) if last_err else None


def probe_duckdb_lock():
    """启动前锁检测：复用本进程已有连接执行 SELECT 1。"""
    last_err: Optional[BaseException] = None

    def _try_once():
        con = get_read_conn_singleton()
        if con is None:
            con = get_conn()
        con.execute("SELECT 1").fetchone()
        return con

    for attempt in range(2):
        try:
            con = _try_once()
            return {"ok": True, "msg": f"DuckDB 可用: {db_path}", "pid": None}
        except duckdb.IOException as e:
            last_err = e
            err = str(e)
            if _duckdb_is_closed_connection_error(e):
                with _conn_lock:
                    cleared = _duckdb_drop_dead_singletons()
                if cleared:
                    logging.warning(
                        "【ST-P0-09】probe_duckdb_lock 检测到死连接单例 %s，已清空待 lazy 重建", cleared
                    )
                    continue
                return {
                    "ok": False,
                    "msg": "DuckDB 单例连接已死且当前 SAVE 期间无法重建，请稍候重试。" + err,
                    "pid": None,
                }
            return {"ok": False, "msg": err, "pid": _duckdb_err_pid(err)}
        except duckdb.CatalogException as e:
            err = str(e)
            return {"ok": False, "msg": err, "pid": _duckdb_err_pid(err)}
        except Exception as e:
            last_err = e
            err = str(e)
            if _duckdb_is_closed_connection_error(e):
                with _conn_lock:
                    cleared = _duckdb_drop_dead_singletons()
                if cleared:
                    logging.warning(
                        "【ST-P0-09】probe_duckdb_lock 检测到死连接单例 %s，已清空待 lazy 重建", cleared
                    )
                    continue
                return {
                    "ok": False,
                    "msg": "DuckDB 单例连接已死且当前 SAVE 期间无法重建，请稍候重试。" + err,
                    "pid": None,
                }
            logging.debug("probe_duckdb_lock 未分类异常: %s", e, exc_info=True)
            return {"ok": False, "msg": err, "pid": _duckdb_err_pid(err)}

    if last_err is not None:
        err = str(last_err)
        return {"ok": False, "msg": err, "pid": _duckdb_err_pid(err)}
    return {"ok": False, "msg": "DuckDB 仍不可用", "pid": None}


def init_tushare_pro():
    """初始化 Tushare Pro 接口。

    【V26.88+10-1】改为薄壳，委托 ``data.fetcher._client._ensure_pro_initialized()``：
    共享同一份 token 配置 / 自定义端点 / 失败节流，避免任务拆分后产生多份相互独立的 pro 实例。
    """
    from data.fetcher._client import _ensure_pro_initialized
    return _ensure_pro_initialized()


def table_exists(table_name):
    """表是否存在（主库 + 视图均算存在）。"""
    try:
        con = get_read_conn_singleton()
        if con is None:
            return False
        rows = con.execute(
            "SELECT 1 FROM duckdb_tables() WHERE table_name = ? LIMIT 1",
            [table_name],
        ).fetchone()
        if rows:
            return True
        rows = con.execute(
            "SELECT 1 FROM duckdb_views() WHERE view_name = ? LIMIT 1",
            [table_name],
        ).fetchone()
        return bool(rows)
    except Exception:
        return False


def duckdb_resolve_table_sql_id(con, table_name: str) -> str:
    """解析表/视图的 SQL 标识（带引号），区分视图与表。"""
    try:
        row = con.execute(
            "SELECT table_name FROM duckdb_tables() WHERE table_name = ? LIMIT 1",
            [table_name],
        ).fetchone()
        if row:
            return '"' + table_name.replace('"', '""') + '"'
        row = con.execute(
            "SELECT view_name FROM duckdb_views() WHERE view_name = ? LIMIT 1",
            [table_name],
        ).fetchone()
        if row:
            return '"' + table_name.replace('"', '""') + '"'
    except Exception:
        pass
    return '"' + table_name.replace('"', '""') + '"'


def duckdb_drop_table_if_exists_resolved(con, table_name: str) -> None:
    """DROP TABLE IF EXISTS（含视图）。"""
    try:
        ident = duckdb_resolve_table_sql_id(con, table_name)
        con.execute(f"DROP TABLE IF EXISTS {ident}")
    except Exception:
        try:
            ident = '"' + table_name.replace('"', '""') + '"'
            con.execute(f"DROP VIEW IF EXISTS {ident}")
        except Exception:
            pass


def close_db():
    """关闭所有 DuckDB 单例连接。"""
    global _write_con, _read_con
    with _conn_lock:
        if _write_con is not None:
            try:
                _write_con.close()
            except Exception:
                pass
            _write_con = None
        if _read_con is not None:
            try:
                _read_con.close()
            except Exception:
                pass
            _read_con = None


def release_write_conn_for_yield() -> bool:
    """长事务主动让出写单例（极少使用，主要给批处理 yield 切点）。"""
    global _write_con
    with _conn_lock:
        if _write_con is None:
            return False
        try:
            _write_con.close()
        except Exception:
            pass
        _invalidate_write_con("release_for_yield")
        return True
