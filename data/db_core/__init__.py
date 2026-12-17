# -*- coding: utf-8 -*-
"""
data/db_core/__init__.py — V26.88 拆分 shim 兼容层

【职责】
将原 data/db_core.py 的全部公开 API 重新导出，供旧调用方无感切换。
shim 保留 2 个版本周期（~4 周），期间任何 `from data.db_core import X` 都会
从这里拿到 X。2 周后清理本文件，旧调用方改为精确 import 子模块。

【公开 API 全清单】（57 个，按 SHIM_API.md 锁住）
- _connection.py: 14 个
- _backup.py: 7 个
- _trade_dates.py: 11 个
- _save.py: 1 个
- _schema_v26.py: 13 个
- _sw_industry.py: 11 个
"""
import warnings
import sys

# ---------------------------------------------------------------------------
# 显式 re-export 列表（禁止 from . import *）
# 私有符号（_ 前缀）一律不在此暴露，旧代码硬性引用 → shim 跑 2 周后清理。
# ---------------------------------------------------------------------------

# _config.py（V26.88+ shim 修复：拆分前 data/db_core.py 顶层有 config = yaml.safe_load(...),
# core/regime_analyzer 仍依赖 from data.db_core import config，拆包后补回）
from data.db_core._config import (
    config as config,
)

# _connection.py (14 个 + V26.88+ shim 修复：VACUUM 独占写连接前重置只读单例)
from data.db_core._connection import (
    db_path,
    get_duckdb_path,
    duckdb_checkpoint,
    duckdb_disk_bytes_total,
    probe_duckdb_lock,
    init_tushare_pro,
    get_conn,
    get_read_conn_singleton,
    get_read_source,
    get_write_conn,
    get_read_conn,
    table_exists,
    duckdb_resolve_table_sql_id,
    duckdb_drop_table_if_exists_resolved,
    close_db,
    release_write_conn_for_yield,
    get_project_root,
    force_close_read_singleton,  # V26.88+ shim 修复：duckdb_vacuum_silent 用
)

# _backup.py (V26.88+10-8 补回)
# 2 周前的 shim 清理以为"零外部调用方"→ 删除；实际 V26.88+ 后续迭代
# (_sync_entry / _client / sync_health / data_status_center / db_maintenance_scheduler
#  / ui_sidebar) 重新引入了这些函数，调用方都加了 try/except 兜底，
# 一直隐式 fail-back 到 None 而不崩。10-8 显式补回 _backup.py shim 让日志可见。
from data.db_core._backup import (
    BACKUP_KEEP_RECENT,
    backup_database_files,
    list_available_backups,
    restore_database_from_backup,
    duckdb_storage_snapshot,
    duckdb_storage_snapshot_text,
    duckdb_vacuum_silent,
)

# _trade_dates.py (11 个 + 1 个临时私有符号兼容)
from data.db_core._trade_dates import (
    get_existing_trade_dates,
    get_all_stock_codes,
    get_latest_daily_data_trade_date_yyyymmdd,
    is_max_trade_date_daily_rows_sparse,
    get_p1_candidate_codes,
    get_stock_data_qfq,
    get_name_map,
    get_stock_names,
    sql_date_norm,
    to_sql_date_param,
    is_trade_date_local,
    _READ_FAIL_SENTINEL,  # 临时兼容：data_fetcher.py 第 88/875/987 行引用，data_fetcher 拆分时移除
)

# _save.py (1 个；2 个临时私有符号兼容)
from data.db_core._save import (
    save_df_to_sql,
    _ensure_table_schema,  # 临时兼容：data_fetcher.py 第 2988 行引用
    _infer_pk_cols_for_df,  # 临时兼容：data_fetcher.py 第 2988 行引用
)

# _schema_v26.py (11 个)
from data.db_core._schema_v26 import (
    save_p1_cache,
    ensure_v26_tables,
    ensure_v26_compat_view,
    verify_v26_coverage,
    verify_dim_security_consistency,
    get_ai_analysis_debug_rows,
    get_latest_ai_analysis_payload_pretty,
    verify_v26_consistency,
    load_p1_cache,
    list_p1_cache_trade_dates_desc,
    sync_stock_basic,
)

# _sw_industry.py (13 个)
from data.db_core._sw_industry import (
    sync_sw_sector_basic,
    sync_sw_sector_daily,
    get_sw_sector_daily,
    get_sw_sector_trend_context,
    suggest_sw_industry_name_mapping,
    save_sw_industry_name_mapping,
    get_saved_sw_industry_name_mapping,
    diagnose_sw_sector_coverage,
    sync_and_diagnose_sw_sector,
    get_latest_sector_ranking,
    get_stock_industry,
    get_all_basic_industry,
    map_ts_codes_to_names_local,
    get_index_latest_from_daily_data,
)


# ---------------------------------------------------------------------------
# shim deprecation 警告：让所有 from data.db_core import X 调用方暴露在日志里
# 2 周后删 shim 时，grep 一次找全。
# ---------------------------------------------------------------------------
_DEPRECATION_MSG = (
    "[V26.88 shim] from data.db_core import X 已弃用，请改为：\n"
    "  from data.db_core._xxx import X  # 例如 _save / _connection / _sw_industry\n"
    "  或保留兼容：本 shim 兼容层保留 2 个版本周期（~4 周）。\n"
    "  详见 ./SHIM_API.md 与 Day 5 校验清单。"
)


def __getattr__(name):
    """PEP 562 模块级 __getattr__：未在显式 re-export 列表的属性 → 走 __getattr__。

    命中警告：让"忘记迁移的下划线私有符号引用"在日志里立刻可见。
    """
    if name.startswith("_"):
        raise AttributeError(f"data.db_core: 私有符号 {name!r} 不在 shim 暴露范围，请改为精确 import 子模块。")
    raise AttributeError(f"data.db_core: 未公开符号 {name!r}。已迁移符号请见 SHIM_API.md。")


# 注册 import 钩子：仅打一次警告，避免每个 import 都刷屏
_warned = False


def _warn_once():
    global _warned
    if not _warned:
        warnings.warn(_DEPRECATION_MSG, DeprecationWarning, stacklevel=2)
        _warned = True


# 在模块加载完毕后注册 import 钩子
import builtins
_orig_import = builtins.__import__


def _wrapped_import(name, globals=None, locals=None, fromlist=(), level=0):
    """PEP 302 import hook 包装器：仅在直接 import data.db_core（不带下划线子模块）时打 warning。"""
    if name == "data.db_core":
        is_explicit_submodule = False
        if fromlist:
            for f in fromlist:
                if isinstance(f, str) and f.startswith("_"):
                    is_explicit_submodule = True
                    break
        if not is_explicit_submodule:
            _warn_once()
    return _orig_import(name, globals, locals, fromlist, level)


# 仅在第一次访问 data.db_core 时启用钩子
if not getattr(builtins, "_DATA_DB_CORE_SHIM_HOOK_INSTALLED", False):
    builtins.__import__ = _wrapped_import
    builtins._DATA_DB_CORE_SHIM_HOOK_INSTALLED = True


__all__ = [
    # _config.py
    "config",  # V26.88+ shim 修复：regime_analyzer 等仍依赖 from data.db_core import config
    # _connection.py
    "db_path", "get_duckdb_path", "duckdb_checkpoint", "duckdb_disk_bytes_total",
    "probe_duckdb_lock", "init_tushare_pro", "get_conn", "get_read_conn_singleton", "get_read_source",
    "get_write_conn", "get_read_conn", "table_exists", "duckdb_resolve_table_sql_id",
    "duckdb_drop_table_if_exists_resolved", "close_db", "release_write_conn_for_yield",
    "get_project_root",     "force_close_read_singleton",  # V26.88+ shim
    # _backup.py（V26.88+10-8 补回：3 个核心函数真做实事，4 个降级为 no-op）
    "BACKUP_KEEP_RECENT", "backup_database_files", "list_available_backups",
    "restore_database_from_backup", "duckdb_storage_snapshot",
    "duckdb_storage_snapshot_text", "duckdb_vacuum_silent",
    # _trade_dates.py
    "get_existing_trade_dates", "get_all_stock_codes",
    "get_latest_daily_data_trade_date_yyyymmdd", "is_max_trade_date_daily_rows_sparse",
    "get_p1_candidate_codes", "get_stock_data_qfq", "get_name_map", "get_stock_names",
    "sql_date_norm", "to_sql_date_param", "is_trade_date_local",
    "_READ_FAIL_SENTINEL",  # 临时兼容
    # _save.py
    "save_df_to_sql",
    "_ensure_table_schema",  # 临时兼容
    "_infer_pk_cols_for_df",  # 临时兼容
    # _schema_v26.py
    "save_p1_cache", "ensure_v26_tables", "ensure_v26_compat_view",
    "verify_v26_coverage", "verify_dim_security_consistency",
    "get_ai_analysis_debug_rows", "get_latest_ai_analysis_payload_pretty",
    "verify_v26_consistency", "load_p1_cache", "list_p1_cache_trade_dates_desc",
    "sync_stock_basic", "get_stock_industry",
    # _sw_industry.py
    "sync_sw_sector_basic", "sync_sw_sector_daily", "get_sw_sector_daily",
    "get_sw_sector_trend_context", "suggest_sw_industry_name_mapping",
    "save_sw_industry_name_mapping", "get_saved_sw_industry_name_mapping",
    "diagnose_sw_sector_coverage", "sync_and_diagnose_sw_sector",
    "get_latest_sector_ranking",
    "get_stock_industry", "get_all_basic_industry", "map_ts_codes_to_names_local", "get_index_latest_from_daily_data",
]
