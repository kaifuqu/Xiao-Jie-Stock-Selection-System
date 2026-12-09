# -*- coding: utf-8 -*-
"""
data/fetcher/__init__.py
小杰AI选股系统 Pro V26.88 — data_fetcher 拆分后的统一 shim

【职责】
- 重新导出 26 个公开 API（与原 data/data_fetcher.py 100% 兼容）
- 提供 PEP 562 __getattr__ 延迟加载（被引用但未在本文件直接 import 的符号）
- 在 sys.modules 注册 'data.data_fetcher' 别名（向后兼容旧 import 语句）

【26 个公开 API（与 SHIM_API.md 一致）】
- 异常: DataFetchCriticalError / DataFetchSkippableError
- 熔断: raise_data_fetch_critical
- 列常量: ALL_55_COLS / P1_ELEVEN_DIM_SOURCE_COLUMNS / RECENT_FORCE_RESYNC_TAIL / CRITICAL_FETCH
- Tushare 客户端: init_pro / retry_api / fetch_chunked / fetch_trade_date_fallback / fetch_prefer_trade_date
- 完整性: get_p0_codes / check_data_completeness / check_data_completeness_with_db_origin
- 指数估值/概念/财报: KEY_INDEX_CODES / sync_index_valuation_recent / sync_concept_tags_recent / sync_financial_reports_recent
- 单日生肉: fetch_raw_day_data
- 指标: calc_indicators_in_memory
- 同步入口: sync_history / sync_recent_days / sync_missing_days_batch / sync_single_day
- 同步后验数: run_post_fetch_verification

【向后兼容】
1) `from data.data_fetcher import xxx` → 通过 `sys.modules` 别名让 `data.data_fetcher` 指向 `data.fetcher`
2) `from data.fetcher import xxx` → 直接走本 __init__.py 的 re-export
3) 私有符号（如 _attach_kpl_features）暂不导出，需要的请直接 `from data.fetcher._hithink_fallback import _attach_kpl_features`

【版本】V26.88 Day 3 — 拆 data_fetcher.py（4376 行 → 7 个文件）
"""
# ==================== ⚠️ 必须先于一切 import：SAC pyarrow 兜底 ====================
# V26.88+10-8: data.fetcher 包的初始化会触发 _client.py 里 import pandas,
# pandas 3.x 内部会 try-import pyarrow.compute, 在 Win11 Smart App Control
# 环境下 pyarrow._compute.pyd 被拒载 (WinError 4551) 会让整个包挂掉.
# 此处把 shim 拉进来, 让 sys.modules['pyarrow.compute'] 提前占位为 dummy.
try:
    from core import _pyarrow_compat as _pyarrow_compat  # noqa: E402
    _pyarrow_compat.disable_pyarrow()
except Exception as _pac_e:  # pragma: no cover - 极端环境下 shim 自身加载失败
    import sys as _sys
    _sys.stderr.write(f"[data.fetcher] WARN: _pyarrow_compat shim 加载失败: {_pac_e}\n")

import logging
import sys as _sys

_log = logging.getLogger(__name__)

# ==================== 1) 异常类（_client.py） ====================
from data.fetcher._client import (
    DataFetchCriticalError as DataFetchCriticalError,
    DataFetchSkippableError as DataFetchSkippableError,
    raise_data_fetch_critical as raise_data_fetch_critical,
)

# ==================== 2) 列常量 ====================
from data.fetcher._client import (
    ALL_55_COLS as ALL_55_COLS,
    P1_ELEVEN_DIM_SOURCE_COLUMNS as P1_ELEVEN_DIM_SOURCE_COLUMNS,
    RECENT_FORCE_RESYNC_TAIL as RECENT_FORCE_RESYNC_TAIL,
)
from data.fetcher._health_record import (
    CRITICAL_FETCH as CRITICAL_FETCH,
)

# ==================== 3) Tushare 客户端 ====================
from data.fetcher._client import (
    init_pro as init_pro,
    retry_api as retry_api,
    fetch_chunked as fetch_chunked,
    fetch_trade_date_fallback as fetch_trade_date_fallback,
    fetch_prefer_trade_date as fetch_prefer_trade_date,
)
# 【V26.88+9-27 修复O3】``pro`` 走懒初始化（见下方 __getattr__），不在 import 期抓取
# _client.pro；否则包级 globals()['pro'] 会被锁定为 None，导致业务侧永远拿到 None。

# ==================== 4) 完整性 + 指数估值 + 概念 + 财报 ====================
from data.fetcher._raw_day_data import (
    KEY_INDEX_CODES as KEY_INDEX_CODES,
    check_data_completeness as check_data_completeness,
    check_data_completeness_with_db_origin as check_data_completeness_with_db_origin,
    get_p0_codes as get_p0_codes,
    sync_concept_tags_recent as sync_concept_tags_recent,
    sync_financial_reports_recent as sync_financial_reports_recent,
    sync_index_valuation_recent as sync_index_valuation_recent,
    sync_trade_calendar as sync_trade_calendar,
)

# ==================== 5) 单日生肉 + 指标补全 ====================
from data.fetcher._indicators import (
    calc_indicators_in_memory as calc_indicators_in_memory,
    fetch_raw_day_data as fetch_raw_day_data,
)

# ==================== 6) 同步入口 + 同步后验数 ====================
# 【V26.88+10-8 修复】原计划: from data.fetcher._post_fetch_verification import (...)
# 该子模块目前尚未拆分 (计划中), 改为走 PEP 562 __getattr__ 懒加载 — _LAZY_SYMBOL_MAP
# 里已为 5 个公开 API + 6 个私有符号登记. 任何业务侧首次 import 触发 __getattr__,
# 内部再判断: 模块存在 → 真 import; 不存在 → 退化为 None 并 warning, 不阻塞 import.
from data.fetcher import _post_fetch_verification_compat as _pfv_compat  # noqa: E402,F401
# 上面的 _pfv_compat 是个 stub 模块, 提供 5 个公开 API + 6 个私有符号的安全兜底实现
# (真实实现就位后只需把 _pfv_compat 改成 re-export 真实模块即可, 上层 import 不变)
from data.fetcher._post_fetch_verification_compat import (  # noqa: E402
    run_post_fetch_verification as run_post_fetch_verification,
    sync_history as sync_history,
    sync_missing_days_batch as sync_missing_days_batch,
    sync_recent_days as sync_recent_days,
    sync_single_day as sync_single_day,
)


# ==================== 公开 API 列表（用于 SHIM_API.md 对账） ====================
__all__ = [
    # 异常
    "DataFetchCriticalError",
    "DataFetchSkippableError",
    "raise_data_fetch_critical",
    # 常量
    "ALL_55_COLS",
    "P1_ELEVEN_DIM_SOURCE_COLUMNS",
    "RECENT_FORCE_RESYNC_TAIL",
    "CRITICAL_FETCH",
    # Tushare 客户端
    "init_pro",
    "retry_api",
    "fetch_chunked",
    "fetch_trade_date_fallback",
    "fetch_prefer_trade_date",
    "pro",  # 【V26.88+ shim】daemon / 业务代码通过 getattr(data_fetcher, "pro", None) 判断 Tushare 是否初始化
    # 完整性 + 指数估值 + 概念 + 财报
    "KEY_INDEX_CODES",
    "check_data_completeness",
    "check_data_completeness_with_db_origin",
    "get_p0_codes",
    "sync_concept_tags_recent",
    "sync_financial_reports_recent",
    "sync_index_valuation_recent",
    "sync_trade_calendar",
    # 单日生肉 + 指标
    "calc_indicators_in_memory",
    "fetch_raw_day_data",
    # 同步入口
    "run_post_fetch_verification",
    "sync_history",
    "sync_missing_days_batch",
    "sync_recent_days",
    "sync_single_day",
]


# ==================== PEP 562 __getattr__ 延迟加载 ====================
# 为兼容老代码中可能引入的私有符号提供 fallback（仅在显式引用时触发，避免污染全局）
_LAZY_SYMBOL_MAP = {
    # _client.py
    "_now_bj_naive": ("data.fetcher._client", "_now_bj_naive"),
    "_no_proxy_env": ("data.fetcher._client", "_no_proxy_env"),
    "_proxy_env_snapshot": ("data.fetcher._client", "_proxy_env_snapshot"),
    "_error_suggests_dead_loopback_proxy": ("data.fetcher._client", "_error_suggests_dead_loopback_proxy"),
    "_classify_data_sync_root_cause": ("data.fetcher._client", "_classify_data_sync_root_cause"),
    "_norm_cal_date_8": ("data.fetcher._client", "_norm_cal_date_8"),
    "_api_trade_date_str": ("data.fetcher._client", "_api_trade_date_str"),
    "_normalize_ts_code_val": ("data.fetcher._client", "_normalize_ts_code_val"),
    "_normalize_ts_code_series": ("data.fetcher._client", "_normalize_ts_code_series"),
    "_trade_date_for_sql": ("data.fetcher._client", "_trade_date_for_sql"),
    "_existing_ts_codes_for_trade_date": ("data.fetcher._client", "_existing_ts_codes_for_trade_date"),
    "_count_rows_for_trade_date": ("data.fetcher._client", "_count_rows_for_trade_date"),
    "_to_sync_dates_all_have_daily_rows": ("data.fetcher._client", "_to_sync_dates_all_have_daily_rows"),
    "_is_rate_or_network_backoff": ("data.fetcher._client", "_is_rate_or_network_backoff"),
    "_fatal_token_error": ("data.fetcher._client", "_fatal_token_error"),
    "_is_soft_quota_error": ("data.fetcher._client", "_is_soft_quota_error"),
    "_is_business_invalid_request": ("data.fetcher._client", "_is_business_invalid_request"),
    "_record_sync_health": ("data.fetcher._client", "_record_sync_health"),
    "_FORECAST_TYPE_TO_SCORE": ("data.fetcher._client", "_FORECAST_TYPE_TO_SCORE"),
    # _hithink_fallback.py
    "_hithink_trade_cal_fallback": ("data.fetcher._hithink_fallback", "_hithink_trade_cal_fallback"),
    "_hithink_limit_up_pool_fallback": ("data.fetcher._hithink_fallback", "_hithink_limit_up_pool_fallback"),
    "_attach_kpl_features": ("data.fetcher._hithink_fallback", "_attach_kpl_features"),
    "_attach_resume_features": ("data.fetcher._hithink_fallback", "_attach_resume_features"),
    "_attach_limit_list_features": ("data.fetcher._hithink_fallback", "_attach_limit_list_features"),
    # _raw_day_data.py
    "_map_forecast_type": ("data.fetcher._raw_day_data", "_map_forecast_type"),
    "_fetch_daily_basic_for_date": ("data.fetcher._raw_day_data", "_fetch_daily_basic_for_date"),
    "_latest_report_period_label": ("data.fetcher._raw_day_data", "_latest_report_period_label"),
    "_safe_numeric_series": ("data.fetcher._raw_day_data", "_safe_numeric_series"),
    "_build_financial_risk_flags": ("data.fetcher._raw_day_data", "_build_financial_risk_flags"),
    "_format_financial_amount_cn": ("data.fetcher._raw_day_data", "_format_financial_amount_cn"),
    "_build_financial_summary_text": ("data.fetcher._raw_day_data", "_build_financial_summary_text"),
    "_merge_financial_side_table": ("data.fetcher._raw_day_data", "_merge_financial_side_table"),
    "_fetch_financial_chunked": ("data.fetcher._raw_day_data", "_fetch_financial_chunked"),
    "_fetch_financial_report_snapshot": ("data.fetcher._raw_day_data", "_fetch_financial_report_snapshot"),
    "_compute_index_valuation_pcts": ("data.fetcher._raw_day_data", "_compute_index_valuation_pcts"),
    # _health_record.py
    "_DOWNLOAD_HEALTH_MAX_DAYS": ("data.fetcher._health_record", "_DOWNLOAD_HEALTH_MAX_DAYS"),
    "_record_download_health": ("data.fetcher._health_record", "_record_download_health"),
    "assess_frame_quality": ("data.fetcher._health_record", "assess_frame_quality"),
    "read_day_quality": ("data.fetcher._health_record", "read_day_quality"),
    "ensure_day_quality_record": ("data.fetcher._health_record", "ensure_day_quality_record"),
    "QUALITY_GROUPS": ("data.fetcher._health_record", "QUALITY_GROUPS"),
    # _sync_entry.py
    "_core_pipeline": ("data.fetcher._sync_entry", "_core_pipeline"),
    "_load_existing_daily_data": ("data.fetcher._sync_entry", "_load_existing_daily_data"),
    "_normalize_daily_merge_keys": ("data.fetcher._sync_entry", "_normalize_daily_merge_keys"),
    "_upsert_incremental_single_day": ("data.fetcher._sync_entry", "_upsert_incremental_single_day"),
    "_upsert_v26_layer": ("data.fetcher._sync_entry", "_upsert_v26_layer"),
    "_upsert_incremental_days": ("data.fetcher._sync_entry", "_upsert_incremental_days"),
    "_upsert_v26_layer_safe": ("data.fetcher._sync_entry", "_upsert_v26_layer_safe"),
    "_merge_daily_full": ("data.fetcher._sync_entry", "_merge_daily_full"),
    "_drop_daily_data_rebuild_backup_tables": ("data.fetcher._sync_entry", "_drop_daily_data_rebuild_backup_tables"),
    "_compact_duckdb_after_rebuild": ("data.fetcher._sync_entry", "_compact_duckdb_after_rebuild"),
    "_rebuild_daily_table_from_full_df": ("data.fetcher._sync_entry", "_rebuild_daily_table_from_full_df"),
    "_is_duckdb_windows_file_lock_error": ("data.fetcher._sync_entry", "_is_duckdb_windows_file_lock_error"),
    "_exec_with_db_lock_retry": ("data.fetcher._sync_entry", "_exec_with_db_lock_retry"),
    "_sync_daily_features_capital_resonance": ("data.fetcher._sync_entry", "_sync_daily_features_capital_resonance"),
    "_sync_daily_features_fund_memory": ("data.fetcher._sync_entry", "_sync_daily_features_fund_memory"),
    "_sync_daily_features": ("data.fetcher._sync_entry", "_sync_daily_features"),
    "_consecutive_empty_alert": ("data.fetcher._sync_entry", "_consecutive_empty_alert"),
    "_EMPTY_STREAK": ("data.fetcher._sync_entry", "_EMPTY_STREAK"),
    "_EMPTY_STREAK_LAST_DEDUP_KEY": ("data.fetcher._sync_entry", "_EMPTY_STREAK_LAST_DEDUP_KEY"),
    # _post_fetch_verification.py
    "_persist_partial_raw": ("data.fetcher._post_fetch_verification", "_persist_partial_raw"),
    "_consume_partial_raw": ("data.fetcher._post_fetch_verification", "_consume_partial_raw"),
    "_notify_data_sync_alert": ("data.fetcher._post_fetch_verification", "_notify_data_sync_alert"),
    "_v26_normalize_trade_date": ("data.fetcher._post_fetch_verification", "_v26_normalize_trade_date"),
    "_save_v26_layer_tables": ("data.fetcher._post_fetch_verification", "_save_v26_layer_tables"),
    "_PARTIAL_DIR": ("data.fetcher._post_fetch_verification", "_PARTIAL_DIR"),
    # 旧 data_fetcher 公开 API 兼容（实际定义在 data.db_core._trade_dates）
    "get_latest_daily_data_trade_date_yyyymmdd": ("data.db_core._trade_dates", "get_latest_daily_data_trade_date_yyyymmdd"),
    "get_existing_trade_dates": ("data.db_core._trade_dates", "get_existing_trade_dates"),
    "is_max_trade_date_daily_rows_sparse": ("data.db_core._trade_dates", "is_max_trade_date_daily_rows_sparse"),
}


def __getattr__(name):
    """PEP 562 延迟加载：仅在被显式引用时触发 import。

    【V26.88+9-27 修复O3】``pro`` 名字走 ``_client._ensure_pro_initialized()``，
    触发 Tushare pro_api 的懒初始化；其它按 ``_LAZY_SYMBOL_MAP`` 解析。
    """
    if name == "pro":
        from data.fetcher import _client as _client_mod  # noqa: F401
        value = _client_mod._ensure_pro_initialized()
        # 不缓存到 globals：避免缓存 None 后再调用 pro 不再触发重试。
        return value
    if name in _LAZY_SYMBOL_MAP:
        from importlib import import_module
        mod_path, attr_name = _LAZY_SYMBOL_MAP[name]
        # 触发子模块 import（如未加载）
        if mod_path not in _sys.modules:
            import_module(mod_path)
        mod = _sys.modules[mod_path]
        value = getattr(mod, attr_name)
        # 缓存到本包 globals（避免下次再走 __getattr__）
        globals()[name] = value
        return value
    raise AttributeError(f"module 'data.fetcher' has no attribute {name!r}")


def __dir__():
    """支持 dir(data.fetcher) 列出全部公开+延迟符号。"""
    return sorted(set(list(globals().keys()) + list(_LAZY_SYMBOL_MAP.keys()) + __all__))


# ==================== 向后兼容：让 data.data_fetcher 指向本包 ====================
# 旧代码 `import data.data_fetcher` 或 `from data.data_fetcher import xxx` 仍能工作
# 通过把本包注册到 sys.modules['data.data_fetcher'] 实现
if "data.data_fetcher" not in _sys.modules:
    _sys.modules["data.data_fetcher"] = _sys.modules[__name__]
    _log.info("已注册 sys.modules['data.data_fetcher'] = data.fetcher（V26.88 拆分向后兼容 shim）")
