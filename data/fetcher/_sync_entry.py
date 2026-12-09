# -*- coding: utf-8 -*-
"""
data/fetcher/_sync_entry.py
原 data/data_fetcher.py L2524-L3501（V26.88 拆分）

【职责】
- 核心生肉提取（_core_pipeline）
- 历史库读取（_load_existing_daily_data）
- 主键规范化（_normalize_daily_merge_keys）
- 轻量单日/批量 UPSERT（_upsert_incremental_single_day / _upsert_incremental_days）
- V26 分层表 upsert（_upsert_v26_layer / _upsert_v26_layer_safe）
- 全量重铸（_merge_daily_full / _drop_daily_data_rebuild_backup_tables / _compact_duckdb_after_rebuild / _rebuild_daily_table_from_full_df）
- DuckDB 锁重试（_is_duckdb_windows_file_lock_error / _exec_with_db_lock_retry）
- 增量特征修补（_sync_daily_features_capital_resonance / _sync_daily_features_fund_memory / _sync_daily_features）

【公开 API】
- _core_pipeline（30 行胶水）
- _sync_daily_features（对外入口）

【跨文件依赖】（顶层模块级 import 解决）
- _client.py: ALL_55_COLS / pro / DataFetchCriticalError
- _indicators.py: fetch_raw_day_data / calc_indicators_in_memory
- _post_fetch_verification.py: _consecutive_empty_alert / _notify_data_sync_alert（lazy 延迟 import, 防循环依赖）
- data.db_core: save_df_to_sql / ensure_v26_tables / ensure_v26_compat_view / table_exists / get_read_conn_singleton / get_duckdb_path / duckdb_storage_snapshot / duckdb_storage_snapshot_text / duckdb_checkpoint / duckdb_drop_table_if_exists_resolved / duckdb_resolve_table_sql_id / get_conn / get_write_conn / _ensure_table_schema / _infer_pk_cols_for_df / verify_v26_consistency
- data.capital_resonance_features: compute_capital_resonance_score
- data.fund_memory_score: compute_fund_memory_score
"""
import logging
import os
import random
import time
from datetime import datetime
from typing import Any, Dict, List

import numpy as np
import pandas as pd

import constants

# ==================== 跨文件依赖（来自 _client.py） ====================
from data.fetcher._client import (
    ALL_55_COLS,
    DataFetchCriticalError,
    _api_trade_date_str,
    _ensure_pro_initialized as _get_pro,
)

# ==================== 跨文件依赖（_indicators.py） ====================
from data.fetcher._indicators import (
    calc_indicators_in_memory,
    fetch_raw_day_data,
)

# ==================== db_core ====================
from data.db_core import (
    _ensure_table_schema,
    _infer_pk_cols_for_df,
    duckdb_checkpoint,
    duckdb_drop_table_if_exists_resolved,
    duckdb_resolve_table_sql_id,
    duckdb_storage_snapshot,
    duckdb_storage_snapshot_text,
    ensure_v26_compat_view,
    ensure_v26_tables,
    get_conn,
    get_duckdb_path,
    get_read_conn_singleton,
    get_write_conn,
    save_df_to_sql,
    table_exists,
    verify_v26_consistency,
)

# ==================== 算法模块 ====================
from data.capital_resonance_features import compute_capital_resonance_score
from data.fund_memory_score import compute_fund_memory_score

logging.basicConfig(level=logging.INFO, format='%(asctime)s [数据管道] %(message)s')


# ==================== V26.88+10-18 派生列常量（增量同步持久化闭环） ====================
# 【根因】fetch_raw_day_data 只返回生肉（原始行情/估值/资金），不计算任何滚动指标；
# 而 _upsert_incremental_single_day / _upsert_incremental_days 直接把生肉 UPSERT 进
# daily_data，于是每日增量落库后 ma5/ma10/ma20/ma60/ma120/ma250/vol_ma*/macd/rsi/kdj/
# boll/cci/atr_pct/high_20/low_60/bias_20/ma20_slope_5/capital_resonance_score/
# fund_memory_score 全部为 NULL——而 daily_data 的读取方（P1 池 / P5 盘后 / 各战法 /
# vw_daily_data_compat）全都按这些列存在来算分，NULL 会退化成 0 分或直接 KeyError。
# 【口径】只有从「历史 close/high/low/vol/pre_close」可以确定性重算的列才在此修补；
# 筹码列（cost_*/avg_cost/winner_rate/cyq_concentration）与资金流列（rz_net_buy/
# rzmre）来自独立数据源，禁止在此用 0 覆盖（那是伪造数据，不是修复）。
_DERIVED_FEATURE_COLS = [
    "ma5", "ma10", "ma20", "ma60", "ma120", "ma250",
    "vol_ma5", "vol_ma10", "vol_ma20",
    "ma20_slope_5", "high_20", "low_60",
    "macd", "macd_signal", "macd_hist", "rsi_14", "kdj_k", "kdj_d",
    "boll_upper", "boll_lower", "cci", "bias_20", "atr_pct",
    "capital_resonance_score", "fund_memory_score",
]

# 计算上述滚动指标所需的原始输入列（只读，不写回）
_DERIVED_INPUT_COLS = [
    "ts_code", "trade_date",
    "open", "high", "low", "close", "pre_close", "vol",
    "circ_mv", "net_main_amount", "rzmre", "turnover_rate_f", "vol_ratio",
    "pct_chg", "limit_times",
]

# 滚动指标最长回看窗口（ma250）。多取 40 天安全余量，避免 EMA/rolling 首值偏差。
_DERIVED_LOOKBACK_EXTRA_DAYS = 60


# ==================== 核心生肉提取器 ====================
def _core_pipeline(date_str, status_callback=print):
    """核心生肉提取器：仅抓取，不计算滚动指标。"""
    d8 = _api_trade_date_str(date_str)
    try:
        raw_df = fetch_raw_day_data(d8)
    except DataFetchCriticalError:
        raise
    except Exception as e:
        logging.exception("【平滑降级】%s 生肉提取异常，已跳过本日", d8)
        status_callback(f"! {d8} 抓取失败已跳过: {e}")
        return pd.DataFrame()
    if raw_df.empty:
        status_callback(
            f"⚠️ {d8} 生肉为空（daily_basic 无数据/限速/市值过滤后无标的；"
            f"本地已齐的交易日会在上层被判定为成功并跳过，不会走到这里）。"
            f"请查看控制台 [daily_basic] 日志。"
        )
        return pd.DataFrame()
    status_callback(f"[OK] {d8} 生肉提取完成: {len(raw_df)} 只")
    return raw_df


# ==================== 历史库读取 + 主键规范化 ====================
def _load_existing_daily_data():
    con = get_conn()
    try:
        tables = con.execute("SHOW TABLES").fetchdf()
        has_daily = 'daily_data' in tables['name'].tolist() if not tables.empty else False
        if not has_daily:
            return pd.DataFrame(columns=['ts_code', 'trade_date'] + ALL_55_COLS)
        df_old = con.execute("SELECT * FROM daily_data").fetchdf()
        if df_old is None or df_old.empty:
            return pd.DataFrame(columns=['ts_code', 'trade_date'] + ALL_55_COLS)
        # 【P0-20261018 V30.5】禁止 reindex(...).fillna(0.0)。
        # 事故：reindex 会把库里根本没有的列补成 NaN，紧接着 fillna(0.0)
        # 会把 total_mv / adj_factor / pe_ttm / pb / ps_ttm / dv_ratio 等
        # 源字段伪造成 0；adj_factor=0 直接破坏前复权口径。
        # 现在只做「补齐列名 + 数值类型规范化」，缺失一律保留 NaN(NULL)。
        df_old = df_old.reindex(columns=['ts_code', 'trade_date'] + ALL_55_COLS)
        for _c in ALL_55_COLS:
            if _c in df_old.columns:
                try:
                    df_old[_c] = pd.to_numeric(df_old[_c], errors='coerce')
                except (TypeError, ValueError):
                    pass
        return df_old
    except Exception as e:
        logging.warning(f"读取历史 daily_data 失败，按空库处理: {e}")
        return pd.DataFrame(columns=['ts_code', 'trade_date'] + ALL_55_COLS)


def _normalize_daily_merge_keys(df):
    if df is None or df.empty:
        return df
    out = df.copy()
    if "ts_code" in out.columns:
        out["ts_code"] = out["ts_code"].astype(str).str.strip()
    if "trade_date" in out.columns:
        out["trade_date"] = pd.to_datetime(
            out["trade_date"].astype(str).str.replace(r"[^0-9]", "", regex=True).str[:8],
            format="%Y%m%d",
            errors="coerce",
        ).dt.strftime("%Y-%m-%d")
        out = out[out["trade_date"].notna()]
    return out


# ==================== 轻量单日 UPSERT ====================
def _upsert_incremental_single_day(raw_df, trade_date_str, status_callback=print) -> bool:
    if raw_df is None or raw_df.empty:
        status_callback(f"! _upsert_incremental: {trade_date_str} 生肉为空，跳过")
        return False

    df_norm = raw_df.copy()
    if "ts_code" in df_norm.columns:
        df_norm["ts_code"] = df_norm["ts_code"].astype(str).str.strip()
    if "trade_date" in df_norm.columns:
        df_norm["trade_date"] = pd.to_datetime(
            df_norm["trade_date"].astype(str).str.replace(r"[^0-9]", "", regex=True).str[:8],
            format="%Y%m%d", errors="coerce"
        ).dt.strftime("%Y-%m-%d")
        df_norm = df_norm[df_norm["trade_date"].notna()]
    df_norm = df_norm[df_norm["trade_date"] == trade_date_str]

    if df_norm.empty:
        status_callback(f"! 规范化后 {trade_date_str} 无有效数据，跳过 UPSERT")
        return False

    n_rows = len(df_norm)
    status_callback(f"📝 [轻量 UPSERT] {trade_date_str} → {n_rows} 行写入 daily_data...")

    try:
        save_df_to_sql(df_norm, "daily_data", if_exists="append")
        status_callback(f"[OK] [轻量 UPSERT] {trade_date_str} 已写入 {n_rows} 行")
    except Exception as e:
        status_callback(f"❌ [轻量 UPSERT] {trade_date_str} 落库失败: {e}")
        logging.error("[轻量单日 UPSERT] daily_data 落库异常: %s", e)
        return False

    try:
        if table_exists("raw_daily_quotes"):
            _upsert_v26_layer("raw_daily_quotes", df_norm,
                               ["ts_code", "trade_date", "open", "high", "low", "close",
                                "pre_close", "pct_chg", "vol", "amount"], status_callback)
        if table_exists("bars_daily"):
            _upsert_v26_layer("bars_daily", df_norm,
                               ["ts_code", "trade_date", "open", "high", "low", "close",
                                "pre_close", "pct_chg", "vol", "amount"], status_callback)
    except Exception as e:
        logging.debug("[轻量 UPSERT] V26 分层同步跳过: %s", e)

    # 【V26.88+10-18 P0-F1】生肉不含滚动指标：写入成功后立即按历史窗口重算派生列。
    # 否则当日 ma20/macd/rsi/kdj/... 全为 NULL，P1/P5/各战法读到 NULL 会退化成 0 分。
    _derived_ok = _recompute_daily_derived_features_for_dates(
        [trade_date_str], status_callback=status_callback
    )
    if not _derived_ok:
        logging.warning(
            "[轻量单日 UPSERT] %s 派生列修补失败 -> 本日按失败处理（P1/P5 不应放行）",
            trade_date_str,
        )
        status_callback(
            f"❌ [轻量 UPSERT] {trade_date_str} 派生列修补失败，今日数据不完整"
        )
        return False

    try:
        _sync_v26_feature_layers(
            ["feat_daily_core", "feat_daily_capital", "feat_daily_memory"],
            status_callback,
            target_dates=[trade_date_str],
        )
    except Exception as e:
        logging.warning("[轻量单日 UPSERT] feat_daily_* 同步失败（不阻塞原行走库）: %s", e)

    return True


def _upsert_v26_layer(table_name, df_norm, cols, status_callback):
    """将 df_norm 中指定列覆盖写入 V26 分层表（按 ts_code+trade_date）。"""
    sub = df_norm[[c for c in cols if c in df_norm.columns]].copy()
    if sub.empty:
        return
    save_df_to_sql(sub, table_name, if_exists="append")
    status_callback(f"  └─ V26 层 {table_name} 已同步 {len(sub)} 行")


# ==================== V26.88+10-18 增量落库后的派生列持久化闭环 ====================
def _recompute_daily_derived_features_for_dates(trade_dates, status_callback=print) -> bool:
    """【V26.88+10-18 P0】把目标日期的滚动指标按「历史窗口 + 当日行」重算并写回 daily_data。

    根因：见文件顶部 _DERIVED_FEATURE_COLS 注释——生肉不含指标，UPSERT 后派生列全 NULL。

    实现要点（为什么不直接全表回写）：
      1. 只取目标日涉及的 ts_code，避免每日重算全库 20+ 万行；
      2. 每只股票只取「目标日 + 之前 250+N 个交易日」的历史窗口，保证 MA250/EMA 有足够样本；
      3. 只 UPDATE 派生列，原始列（行情/估值/筹码/资金流）绝不被覆盖；
      4. 回写用 (ts_code, trade_date) 精确匹配，幂等——同一天重跑结果一致；
      5. 写完立刻 checkpoint，避免 WAL 长期不合并。

    返回：True 表示全部目标日修补成功（或目标为空）；False 表示有任何一天失败。
    """
    try:
        dates = []
        for raw in (trade_dates or []):
            txt = str(raw or "").strip().replace("-", "")
            if len(txt) == 8 and txt.isdigit():
                dates.append(txt)
        dates = sorted(set(dates))
        if not dates:
            return True

        def _inner() -> bool:
            con_local = get_conn()
            if not table_exists("daily_data"):
                status_callback("【派生列修补】daily_data 不存在，跳过")
                return False

            ph = ", ".join(["'" + d + "'" for d in dates])
            codes_df = con_local.execute(
                "SELECT DISTINCT CAST(ts_code AS VARCHAR) AS ts_code FROM daily_data "
                "WHERE REPLACE(CAST(trade_date AS VARCHAR), '-', '') IN (" + ph + ")"
            ).fetchdf()
            codes = [] if codes_df is None else [
                str(c) for c in codes_df["ts_code"].tolist() if str(c).strip()
            ]
            if not codes:
                status_callback("【派生列修补】目标日 " + ", ".join(dates) + " 在库内无任何 ts_code，跳过")
                return False

            win = 250 + _DERIVED_LOOKBACK_EXTRA_DAYS
            probe = con_local.execute("PRAGMA table_info('daily_data')").fetchdf()
            _pk = (
                "name" if probe is not None and "name" in getattr(probe, "columns", [])
                else ("column_name" if probe is not None and "column_name" in getattr(probe, "columns", []) else None)
            )
            have = (
                set(probe[_pk].astype(str).str.lower().tolist())
                if _pk and probe is not None and not getattr(probe, "empty", True) else set()
            )
            sel_cols = list(dict.fromkeys(
                [c for c in _DERIVED_INPUT_COLS if c in ("ts_code", "trade_date") or c.lower() in have]
            ))
            sel_sql = ", ".join(['"' + c + '"' for c in sel_cols])
            win_df = con_local.execute(
                "SELECT " + sel_sql + " FROM ("
                "SELECT " + sel_sql + ", ROW_NUMBER() OVER ("
                "PARTITION BY ts_code ORDER BY trade_date DESC"
                ") AS rn FROM daily_data WHERE REPLACE(CAST(trade_date AS VARCHAR), '-', '') <= '"
                + max(dates) + "' AND CAST(ts_code AS VARCHAR) IN ("
                "SELECT DISTINCT CAST(ts_code AS VARCHAR) FROM daily_data "
                "WHERE REPLACE(CAST(trade_date AS VARCHAR), '-', '') IN (" + ph + ")"
                ")"
                ") w WHERE w.rn <= " + str(win)
            ).fetchdf()
            if win_df is None or win_df.empty:
                status_callback("【派生列修补】目标日历史窗口读取为空，跳过")
                return False

            enriched = calc_indicators_in_memory(win_df)
            if enriched is None or enriched.empty:
                status_callback("【派生列修补】指标重算返回空，跳过")
                return False
            target_iso = {d[:4] + "-" + d[4:6] + "-" + d[6:] for d in dates}
            _ed = enriched["trade_date"].astype(str).str.slice(0, 10)
            patch = enriched.loc[
                _ed.isin(target_iso), ["ts_code", "trade_date"] + _DERIVED_FEATURE_COLS
            ].copy()
            patch = patch.drop_duplicates(subset=["ts_code", "trade_date"], keep="last")
            if patch.empty:
                status_callback("【派生列修补】重算结果里找不到目标日，跳过")
                return False

            try:
                con_local.unregister("derived_patch")
            except Exception:
                pass
            patch["ts_code"] = patch["ts_code"].astype(str)
            patch["trade_date"] = pd.to_datetime(patch["trade_date"], errors="coerce").dt.strftime("%Y-%m-%d")
            patch = patch[patch["trade_date"].notna()]
            con_local.register("derived_patch", patch)
            set_sql = ", ".join(['"' + c + '" = CAST(p."' + c + '" AS DOUBLE)' for c in _DERIVED_FEATURE_COLS])
            con_local.execute(
                "UPDATE daily_data AS d SET " + set_sql + " FROM derived_patch AS p "
                "WHERE CAST(d.ts_code AS VARCHAR) = p.ts_code "
                "AND REPLACE(CAST(d.trade_date AS VARCHAR), '-', '') = REPLACE(p.trade_date, '-', '')"
            )
            try:
                con_local.unregister("derived_patch")
            except Exception:
                pass
            status_callback(
                "【派生列修补】" + ", ".join(dates) + " 已按历史窗口重算 " + format(len(patch), ",")
                + " 行 × " + str(len(_DERIVED_FEATURE_COLS)) + " 个派生列"
            )
            return True

        ok = _exec_with_db_lock_retry(_inner, label="derived_patch")
        if not ok:
            return False
        try:
            duckdb_checkpoint(force=True)
        except Exception as _ck:
            logging.warning("[派生列修补] checkpoint 异常: %s", _ck)
        return True
    except Exception as e:
        logging.exception("_recompute_daily_derived_features_for_dates: %s", e)
        status_callback("! 【派生列修补】失败: " + str(e))
        return False


def _upsert_incremental_days(raw_frames, status_callback=print) -> pd.DataFrame:
    """将多个交易日生肉合并后一次性 UPSERT。"""
    frames = [
        _normalize_daily_merge_keys(df)
        for df in (raw_frames or [])
        if df is not None and not df.empty
    ]
    if not frames:
        return pd.DataFrame()

    batch = pd.concat(frames, ignore_index=True)
    batch = batch.dropna(subset=["ts_code", "trade_date"])
    batch = batch.drop_duplicates(subset=["ts_code", "trade_date"], keep="last")
    if batch.empty:
        return pd.DataFrame()

    dates = sorted(batch["trade_date"].astype(str).unique().tolist())
    status_callback(
        f"📝 [批量轻量 UPSERT] {len(dates)} 个交易日、{len(batch):,} 行统一写入 daily_data..."
    )

    _BATCH = 100_000
    n_total = len(batch)
    try:
        if n_total <= _BATCH:
            save_df_to_sql(batch, "daily_data", if_exists="append")
            try:
                duckdb_checkpoint(force=False)
            except Exception as e:
                logging.warning("[批量轻量 UPSERT] batch-end checkpoint 异常: %s", e)
        else:
            for off in range(0, n_total, _BATCH):
                chunk = batch.iloc[off:off + _BATCH]
                if chunk.empty:
                    continue
                try:
                    save_df_to_sql(chunk, "daily_data", if_exists="append")
                except Exception as e:
                    logging.error("[批量轻量 UPSERT] offset=%d 写入失败: %s", off, e)
                    status_callback(f"❌ [批量轻量 UPSERT] offset={off} 写入失败: {e}")
                    return pd.DataFrame()
                try:
                    duckdb_checkpoint(force=False)
                except Exception as e:
                    logging.warning("[批量轻量 UPSERT] batch %d checkpoint 异常: %s", off, e)
    except Exception as e:
        logging.error("[批量轻量 UPSERT] daily_data 落库异常: %s", e)
        status_callback(f"❌ [批量轻量 UPSERT] 落库失败: {e}")
        return pd.DataFrame()

    status_callback(
        f"✅ [批量轻量 UPSERT] 已统一写入 {len(batch):,} 行（{dates[0]} 至 {dates[-1]}）"
    )
    try:
        if table_exists("raw_daily_quotes"):
            _upsert_v26_layer(
                "raw_daily_quotes",
                batch,
                [
                    "ts_code", "trade_date", "open", "high", "low", "close", "pre_close",
                    "pct_chg", "vol", "amount", "adj_factor", "turnover_rate_f", "vol_ratio",
                    "pe_ttm", "pb", "ps_ttm", "dv_ratio", "total_mv", "circ_mv",
                    "net_elg_amount", "net_main_amount", "inst_net_buy", "rz_net_buy", "rzmre",
                    "limit_times", "strth", "forecast_type",
                ],
                status_callback,
            )
        if table_exists("bars_daily"):
            _upsert_v26_layer(
                "bars_daily",
                batch,
                [
                    "ts_code", "trade_date", "open", "high", "low", "close", "pre_close",
                    "pct_chg", "vol", "amount", "adj_factor", "turnover_rate_f", "vol_ratio",
                    "pe_ttm", "pb", "ps_ttm", "dv_ratio", "total_mv", "circ_mv",
                ],
                status_callback,
            )
        feat_core_cols = [
            "ts_code", "trade_date",
            "ma5", "ma10", "ma20", "ma60", "ma120",
            "vma5", "vma10", "vma20",
            "high_20", "low_60", "ma20_slope_5", "bias_20",
            "macd", "macd_signal", "macd_hist", "rsi_14",
            "kdj_k", "kdj_d", "boll_upper", "boll_lower", "cci", "atr_pct",
            "capital_resonance_score", "fund_memory_score",
        ]
        feat_cap_cols = [
            "ts_code", "trade_date", "capital_resonance_score",
            "net_elg_amount", "net_main_amount", "inst_net_buy",
            "rz_net_buy",
        ]
        feat_mem_cols = [
            "ts_code", "trade_date", "fund_memory_score",
            "limit_times", "strth",
        ]
        if table_exists("feat_daily_core"):
            _upsert_feat_layer_safe("feat_daily_core", batch, feat_core_cols, status_callback)
        if table_exists("feat_daily_capital"):
            _upsert_feat_layer_safe("feat_daily_capital", batch, feat_cap_cols, status_callback)
        if table_exists("feat_daily_memory"):
            _upsert_feat_layer_safe("feat_daily_memory", batch, feat_mem_cols, status_callback)
    except Exception as e:
        logging.warning("[批量轻量 UPSERT] V26 原始分层同步失败: %s", e)
        status_callback(f"! V26 原始分层同步未完成: {e}")
    # 【V26.88+10-18 P0-F1】批量路径统一在最后做一次派生列重算（每日期各算一次很慢）。
    if not batch.empty and "trade_date" in batch.columns:
        _derived_ok = _recompute_daily_derived_features_for_dates(
            batch["trade_date"].astype(str).tolist(), status_callback=status_callback
        )
        if not _derived_ok:
            logging.warning("[批量轻量 UPSERT] 派生列修补失败（原始行已落库，特征列待下轮补齐）")
        # 派生列补齐后再刷一次 feat_daily_*：上面对分层表的写入用的是还没重算的 batch，
        # 若两者在同一次调用里完成，本次分层表拿到的是重算后的真实值。
        try:
            if not batch.empty and "trade_date" in batch.columns and _derived_ok:
                _sync_v26_feature_layers(
                    ["feat_daily_core", "feat_daily_capital", "feat_daily_memory"],
                    status_callback,
                    target_dates=batch["trade_date"].astype(str).tolist(),
                )
        except Exception as _fe:
            logging.warning("[批量轻量 UPSERT] feat_daily_* 派生后复刷失败: %s", _fe)
    return batch


def _upsert_v26_layer_safe(table_name, df_norm, cols, status_callback=print) -> None:
    """【V26.88+9-27 E5】轻量容错版 _upsert_v26_layer：df_norm 缺列时静默跳过。"""
    available = [c for c in cols if c in df_norm.columns]
    if len(available) < 2:
        logging.debug("[V26 safe] %s 缺关键主键(ts_code/trade_date)，跳过", table_name)
        return
    sub = df_norm[available].copy()
    sub = sub.drop_duplicates(subset=["ts_code", "trade_date"], keep="last")
    if sub.empty:
        return
    try:
        save_df_to_sql(sub, table_name, if_exists="append")
        status_callback(f"  [V26] {table_name} 已同步 {len(sub)} 行")
    except Exception as e:
        logging.debug("[V26 safe] %s 同步失败（继续运行）: %s", table_name, e)


# ==================== V26.88+10-18 feat_daily_* 分层表同步 ====================
# 【根因 F3】原 _upsert_incremental_days 里的 feat_core_cols 用了 ma30 / vma5 / vma10 / vma20，
# 而 daily_data 的真实列是 ma5/ma10/ma20/ma60/ma120 + vol_ma5/vol_ma10/vol_ma20，
# calc_indicators_in_memory 也不产 ma30 —— _upsert_v26_layer_safe 会静默丢掉这几列，
# 于是 feat_daily_core 从 2026-09-30 起就再也没有新数据。
_FEAT_LAYER_COLS = {
    "feat_daily_core": [
        "ts_code", "trade_date",
        "ma5", "ma10", "ma20", "ma60", "ma120",
        "vma5", "vma10", "vma20",
        "high_20", "low_60", "ma20_slope_5", "bias_20",
        "macd", "macd_signal", "macd_hist", "rsi_14",
        "kdj_k", "kdj_d", "boll_upper", "boll_lower", "cci", "atr_pct",
        "capital_resonance_score", "fund_memory_score",
    ],
    "feat_daily_capital": [
        "ts_code", "trade_date", "capital_resonance_score",
        "net_elg_amount", "net_main_amount", "inst_net_buy",
        "rz_net_buy",
    ],
    "feat_daily_memory": [
        "ts_code", "trade_date", "fund_memory_score",
        "limit_times", "strth",
    ],
}


# 【V26.88+10-18 P0-D】daily_data 的成交量均线列名是 vol_ma5/vol_ma10/vol_ma20，
# 而 feat_daily_core 的骨架列名是 vma5/vma10/vma20。缺这张映射表时，
# vma* 三列会在同步时被静默丢弃，feat_daily_core 的量能均线长期为 NULL。
_FEAT_LAYER_SRC_ALIAS = {"vma5": "vol_ma5", "vma10": "vol_ma10", "vma20": "vol_ma20"}


def _upsert_feat_layer_safe(table_name, df_norm, cols=None, status_callback=print) -> None:
    """写 feat_daily_* 分层表：列名做 daily_data -> 分层表 的别名映射后 UPSERT。"""
    cols = cols or _FEAT_LAYER_COLS.get(table_name, [])
    if not cols:
        return
    # daily_data 用 vol_ma5/vol_ma10/vol_ma20，分层表骨架列名是 vma5/vma10/vma20
    alias = dict(_FEAT_LAYER_SRC_ALIAS)
    src_cols = {tgt: alias.get(tgt, tgt) for tgt in cols}
    available = [tgt for tgt, src in src_cols.items() if src in df_norm.columns]
    if "ts_code" not in available or "trade_date" not in available:
        logging.debug("[feat layer] %s 缺主键，跳过", table_name)
        return
    rename_back = {v: k for k, v in src_cols.items()}
    sub = df_norm[[src_cols[tgt] for tgt in available]].copy()
    sub.columns = [src_cols[tgt] for tgt in available]
    sub = sub.rename(columns=rename_back)
    sub = sub.drop_duplicates(subset=["ts_code", "trade_date"], keep="last")
    if sub.empty:
        return
    try:
        save_df_to_sql(sub, table_name, if_exists="append")
        status_callback(f"  [V26] {table_name} 已同步 {len(sub)} 行")
    except Exception as e:
        logging.warning("[feat layer] %s 同步失败: %s", table_name, e)


def _sync_v26_feature_layers(table_names, status_callback=print, target_dates=None) -> bool:
    """从已落库的 daily_data 直接重建 feat_daily_*（派生列重算之后调用）。

    【V26.88+10-18 P0-C/D/E】原实现只取 MAX(trade_date) 一天，且异常被整体吞掉返回 None，
    导致：
      1) 批量补历史日期时，那几天的 feat_daily_* 仍是 NULL；
      2) 调用方 `_sync_daily_features` 的 ok_layers 永远为 True，分层失败无法反馈。
    现在：按目标日期列表逐日 UPSERT，全部目标表成功才返回 True。
    """
    dates = []
    for raw in (target_dates or []):
        txt = str(raw or "").strip().replace("-", "")
        if len(txt) == 8 and txt.isdigit():
            dates.append(txt)
    dates = sorted(set(dates))
    if not dates:
        try:
            con_probe = get_conn()
            row = con_probe.execute(
                "SELECT MAX(REPLACE(CAST(trade_date AS VARCHAR), '-', '')) FROM daily_data"
            ).fetchone()
            latest = str(row[0])[:8] if row and row[0] is not None else ""
            if len(latest) == 8 and latest.isdigit():
                dates = [latest]
        except Exception as e:
            logging.warning("[feat layer] 读取最新交易日失败: %s", e)
    if not dates:
        status_callback("[feat layer] 无目标交易日，跳过")
        return False

    ph = ", ".join(["'" + d + "'" for d in dates])
    all_ok = True
    for table_name in (table_names or []):
        cols = _FEAT_LAYER_COLS.get(table_name)
        if not cols:
            logging.warning("[feat layer] %s 无列清单，跳过", table_name)
            all_ok = False
            continue
        try:
            if not table_exists(table_name):
                logging.warning("[feat layer] %s 不存在，跳过", table_name)
                all_ok = False
                continue
        except Exception as e:
            logging.warning("[feat layer] %s 存在性检查失败: %s", table_name, e)
            all_ok = False
            continue

        def _inner(tbl=table_name, cols=cols, ph=ph):
            c2 = get_conn()
            src_cols = list(dict.fromkeys(
                [_FEAT_LAYER_SRC_ALIAS.get(c, c) for c in cols]
            ))
            sql_cols = ", ".join(['"' + c + '"' for c in src_cols])
            df = c2.execute(
                "SELECT " + sql_cols + " FROM daily_data WHERE REPLACE("
                "CAST(trade_date AS VARCHAR), '-', '') IN (" + ph + ")"
            ).fetchdf()
            if df is None or df.empty:
                logging.warning("[feat layer] %s 目标日无数据: %s", tbl, ph)
                return False
            # 必须用「反向」映射把 daily_data 的 vol_ma* 改名为分层表的 vma*。
            # 直接用正向映射 rename 不会命中任何列，vma* 会在下面的列过滤里被丢掉。
            df = df.rename(columns={v: k for k, v in _FEAT_LAYER_SRC_ALIAS.items()})
            df = df[[c for c in cols if c in df.columns]]
            df = df.drop_duplicates(subset=["ts_code", "trade_date"], keep="last")
            save_df_to_sql(df, tbl, if_exists="append")
            return True

        try:
            ok_one = _exec_with_db_lock_retry(_inner, label="feat_layer_" + table_name)
        except Exception as e:
            logging.warning("[feat layer] %s 重建失败: %s", table_name, e)
            ok_one = False
        if ok_one:
            status_callback(f"  [V26] {table_name} 已按 {', '.join(dates)} 重建")
        else:
            logging.warning("[feat layer] %s 重建未成功（分层特征可能不完整）", table_name)
            all_ok = False
    return all_ok


# ==================== 全量重铸辅助 ====================
def _merge_daily_full(df_old, raw_frames):
    """合并历史 + 多段生肉，主键规范化后去重。"""
    df_old = _normalize_daily_merge_keys(df_old)
    frames = []
    if df_old is not None and not df_old.empty:
        frames.append(df_old)
    for rf in raw_frames:
        if rf is not None and not rf.empty:
            frames.append(_normalize_daily_merge_keys(rf))
    if not frames:
        return pd.DataFrame(columns=["ts_code", "trade_date"] + ALL_55_COLS)
    if len(frames) == 1:
        full_df = frames[0]
    else:
        full_df = pd.concat(frames, ignore_index=True)
    full_df = _normalize_daily_merge_keys(full_df)
    full_df = full_df.drop_duplicates(subset=["ts_code", "trade_date"], keep="last")
    return full_df


def _drop_daily_data_rebuild_backup_tables(con) -> int:
    """删除所有 daily_data__backup_* 备份表，腾出磁盘。"""
    rows = None
    for sql in (
        "SELECT database_name, schema_name, table_name FROM duckdb_tables() WHERE table_name LIKE 'daily_data__backup_%'",
        "SELECT database_name, schema_name, name AS table_name FROM duckdb_tables() WHERE name LIKE 'daily_data__backup_%'",
    ):
        try:
            rows = con.execute(sql).fetchall()
            if rows is not None:
                break
        except Exception:
            rows = None
    if not rows:
        return 0
    deleted = 0
    for db, sch, tbl in rows:
        try:
            tid = f'"{db}"."{sch}"."{tbl}"'
            con.execute(f"DROP TABLE {tid}")
            deleted += 1
            logging.info("已删除重铸备份表以回收空间: %s", tbl)
        except Exception as e:
            logging.warning("删除重铸备份表失败 %s: %s", tbl, e)
    return deleted


def _compact_duckdb_after_rebuild(status_callback=print, max_attempts: int = 3) -> None:
    """重铸后立即做空间整理，抑制「单日补齐后物理体积翻倍」。"""
    dbp = get_duckdb_path()
    snap_before = duckdb_storage_snapshot()
    before = int(snap_before.get("db_bytes", 0) or 0)
    last_err = None
    for i in range(max_attempts):
        try:
            con = get_conn()
            duckdb_checkpoint(force=True)
            con.execute("VACUUM")
            duckdb_checkpoint(force=True)
            last_err = None
            break
        except Exception as e:
            last_err = e
            time.sleep(0.6 * (i + 1))

    if last_err is not None:
        logging.warning("重铸后 VACUUM 未完成（不中断业务）: %s", last_err)
        status_callback(f"! 重铸后空间整理(VACUUM)未完成：{last_err}")
        return

    snap_after = duckdb_storage_snapshot()
    after = int(snap_after.get("db_bytes", 0) or 0)
    saved = before - after
    pct = (saved / before * 100.0) if before > 0 else 0.0
    msg = (
        "🧹 重铸后空间整理完成（CHECKPOINT+VACUUM）："
        f"{before / 1024 / 1024:.2f}MB -> {after / 1024 / 1024:.2f}MB"
        f"（回收 {saved / 1024 / 1024:+.2f}MB，{pct:+.1f}%）| {duckdb_storage_snapshot_text()}"
    )
    status_callback(msg)
    logging.info(msg)
    if saved > 1024 * 1024:
        logging.info("✅ VACUUM 已回收 %.2fMB 物理空间", saved / 1024 / 1024)
    elif before > 0 and after == before:
        logging.info("ℹ️ VACUUM 后体积未变")
    try:
        if before > 0 and after > int(before * 1.6):
            from data.fetcher._post_fetch_verification import _notify_data_sync_alert
            _notify_data_sync_alert(
                "数据库体积异常放大（已自动维护）",
                (
                    "本次重铸后已执行 CHECKPOINT+VACUUM，但库体积仍显著增长。\n"
                    f"before={before / 1024 / 1024:.2f}MB, after={after / 1024 / 1024:.2f}MB。\n"
                    f"storage={duckdb_storage_snapshot_text()}\n"
                    "已保持业务继续运行（未做离线替换/删数据）。建议在低峰期观察下一次维护是否回落。"
                ),
                dedup_key="data_sync_db_growth_after_rebuild",
            )
    except Exception:
        pass


def _rebuild_daily_table_from_full_df(full_df, status_callback=print):
    """全量重算后重铸落库：1) 计算全部指标 2) DROP TABLE daily_data 3) 全量写回。"""
    if full_df is None or full_df.empty:
        logging.error("❌ 全量重铸收到空 full_df，已跳过落库")
        status_callback("❌ 合并数据为空，无法重铸 daily_data（请检查生肉与历史合并）。")
        return pd.DataFrame()

    logging.info(f"全量 full_df 形状: {full_df.shape}，准备开始计算指标...")
    logging.info("⏳ 开始执行 57 维指标的全量向量化计算，请耐心等待...")
    out_df = calc_indicators_in_memory(full_df)
    if out_df is None or out_df.empty:
        logging.error(
            "❌ 指标重算后 out_df 为空，合并行数=%s；已中止写入",
            len(full_df),
        )
        status_callback(
            "❌ 指标重算结果为空，无法写入 daily_data。"
        )
        return pd.DataFrame()

    try:
        n_rows = int(len(out_df))
        n_codes = int(out_df["ts_code"].nunique()) if ("ts_code" in out_df.columns and n_rows > 0) else 0
        if n_rows > 0 and n_codes <= 1:
            raise RuntimeError(f"重铸产物异常：ts_code 去重={n_codes}，将拒绝覆盖 daily_data")
    except Exception as e:
        logging.error("❌ daily_data 重铸验数失败: %s", e)
        status_callback(f"❌ 重铸验数失败: {e}")
        return pd.DataFrame()

    from data.db_core import get_write_conn as _get_write_conn_ctx
    new_table = "daily_data__rebuild_new"
    import os as _os
    _rand4 = _os.urandom(2).hex()
    backup_table = (
        f"daily_data__backup_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}_{_rand4}"
    )

    try:
        from data.db_core import backup_database_files
        backup_dst = backup_database_files(reason="before_rebuild_daily")
        if backup_dst:
            status_callback(f"💾 重铸前文件备份完成: {os.path.basename(backup_dst)}")
    except Exception as e:
        logging.warning("[DB备份] 重铸前备份异常（继续重铸）: %s", e)

    with _get_write_conn_ctx() as _drop_con:
        try:
            duckdb_drop_table_if_exists_resolved(_drop_con, new_table)
        except Exception:
            pass

    snap_before = duckdb_storage_snapshot()
    status_callback(f"📦 重铸前存储快照：{duckdb_storage_snapshot_text()}")

    out_table_name = new_table
    out_df_local = out_df
    save_ok = False
    save_err = None
    with _get_write_conn_ctx() as _con:
        df_local = out_df_local.copy()
        pk_cols = _infer_pk_cols_for_df(df_local)
        _ensure_table_schema(out_table_name, df_local, pk_cols)
        cols_str = ", ".join([f'"{c}"' for c in df_local.columns])
        try:
            _con.execute("BEGIN TRANSACTION")
            _con.register('temp_df', df_local)
            update_cols = [c for c in df_local.columns if c not in pk_cols]
            pk_str = ", ".join(pk_cols)
            if update_cols:
                update_set = ", ".join([f'"{c}" = EXCLUDED."{c}"' for c in update_cols])
                conflict_clause = f" ON CONFLICT ({pk_str}) DO UPDATE SET {update_set}"
            else:
                conflict_clause = f" ON CONFLICT ({pk_str}) DO NOTHING"
            _con.execute(f'INSERT INTO "{out_table_name}" ({cols_str}) SELECT * FROM temp_df{conflict_clause}')
            _con.execute("COMMIT")
            try:
                _con.execute("FORCE CHECKPOINT")
            except Exception:
                _con.execute("CHECKPOINT")
            save_ok = True
        except Exception as _se:
            try:
                _con.execute("ROLLBACK")
            except Exception:
                pass
            save_err = _se
        finally:
            try:
                _con.unregister('temp_df')
            except Exception:
                pass
    write_ok = save_ok

    with _get_write_conn_ctx() as _ckp_con:
        try:
            _ckp_con.execute("FORCE CHECKPOINT")
        except Exception:
            try:
                _ckp_con.execute("CHECKPOINT")
            except Exception:
                pass

    if not write_ok:
        logging.error("❌ %s 写入失败: %s", new_table, save_err)
        status_callback(f"❌ {new_table} 写入失败，请检查日志。")
        return pd.DataFrame()

    if not table_exists(new_table):
        logging.error("❌ save_df_to_sql 后仍检测不到表 %s", new_table)
        status_callback("❌ 新表 daily_data__rebuild_new 未创建。")
        return pd.DataFrame()

    try:
        with _get_write_conn_ctx() as _swap_con:
            qnew = duckdb_resolve_table_sql_id(_swap_con, new_table)
            new_rows = int(_swap_con.execute(f"SELECT COUNT(*) FROM {qnew}").fetchone()[0] or 0)
            new_codes = int(
                _swap_con.execute(f"SELECT COUNT(DISTINCT ts_code) FROM {qnew}").fetchone()[0] or 0
            )
            if new_rows <= 0 or new_codes <= 1:
                raise RuntimeError(f"新表验数失败：rows={new_rows}, codes={new_codes}")

            if table_exists("daily_data"):
                qdaily = duckdb_resolve_table_sql_id(_swap_con, "daily_data")
                _swap_con.execute(f'ALTER TABLE {qdaily} RENAME TO "{backup_table}"')
            _swap_con.execute(f'ALTER TABLE {qnew} RENAME TO "daily_data"')
            deleted = _drop_daily_data_rebuild_backup_tables(_swap_con)
            try:
                _swap_con.execute("FORCE CHECKPOINT")
            except Exception:
                try:
                    _swap_con.execute("CHECKPOINT")
                except Exception:
                    pass
            status_callback(f"🧹 重铸替换完成，已清理备份表 {deleted} 个。")
    except Exception as e:
        logging.error("❌ daily_data 原子替换失败: %s", e)
        status_callback(f"❌ daily_data 替换失败：{e}")
        try:
            with _get_write_conn_ctx() as _cleanup_con:
                duckdb_drop_table_if_exists_resolved(_cleanup_con, new_table)
        except Exception:
            pass
        return pd.DataFrame()

    try:
        with _get_write_conn_ctx() as _verify_con:
            total = _verify_con.execute("SELECT COUNT(*) FROM daily_data").fetchone()[0]
            distinct = _verify_con.execute(
                "SELECT COUNT(*) FROM (SELECT DISTINCT ts_code, trade_date FROM daily_data) t"
            ).fetchone()[0]
            if total != distinct:
                logging.warning(
                    "daily_data 存在重复 (ts_code, trade_date): 行数=%s 去重键=%s",
                    total, distinct,
                )
    except Exception as e:
        logging.debug("daily_data 去重校验: %s", e)

    _compact_duckdb_after_rebuild(status_callback=status_callback)
    snap_after_daily = duckdb_storage_snapshot()
    daily_db_mb = float(snap_after_daily.get("db_bytes", 0) or 0) / 1024 / 1024
    daily_total_mb = float(snap_after_daily.get("total_bytes", 0) or 0) / 1024 / 1024
    status_callback(
        f"✅ daily_data 重铸完成: {len(out_df)} 行 | 固定列数: {out_df.shape[1]} | "
        f"主库={daily_db_mb:.2f}MB | 总占用={daily_total_mb:.2f}MB | {duckdb_storage_snapshot_text()}"
    )
    try:
        ensure_v26_tables()
        ensure_v26_compat_view(force=True)
        from data.fetcher._post_fetch_verification import _save_v26_layer_tables
        _save_v26_layer_tables(out_df, status_callback=status_callback)
        duckdb_checkpoint(force=True)
        v26_check = verify_v26_consistency(sample_rows=200)
        v26_view_ok = bool(v26_check.get("coverage", {}).get("ok", False)) and bool(v26_check.get("ok", False))
        status_callback(
            f"🔎 最终自检：vw_daily_data_compat={'存在' if table_exists('vw_daily_data_compat') else '不存在'} | "
            f"V26闭环={'通过' if v26_view_ok else '未通过'}"
        )
    except Exception as e:
        logging.warning("重铸后 V26 兜底同步失败: %s", e)

    return out_df


# ==================== DuckDB 锁重试 ====================
def _is_duckdb_windows_file_lock_error(exc: BaseException) -> bool:
    """识别 Windows 下 DuckDB 主库被其它进程占用的典型报错。"""
    msg = str(exc or "").lower()
    if not msg:
        return False
    return (
        ("quant_data.duckdb" in msg and "cannot open file" in msg)
        or ("file is already open in" in msg)
        or ("另一个程序正在使用此文件" in msg)
    )


def _exec_with_db_lock_retry(do_one, *, label: str, max_attempts: int = 4):
    """DuckDB 写锁冲突时短退避重试。

    【V26.88+10-14】最终失败时解析占锁 PID 并向用户清晰告警。
    """
    last_err = None
    for attempt in range(max_attempts):
        try:
            return do_one()
        except Exception as e:
            last_err = e
            is_lock = _is_duckdb_windows_file_lock_error(e)
            if not is_lock or attempt >= max_attempts - 1:
                if is_lock:
                    # 最终锁失败：解析 PID 并给出明确指引
                    import re as _re
                    m = _re.search(r"PID\s+(\d+)", str(e), flags=_re.IGNORECASE)
                    pid = m.group(1) if m else None
                    logging.error(
                        "[%s] DuckDB 锁冲突最终失败：另有 Python 进程%s长期独占 quant_data.duckdb。"
                        "请在任务管理器结束该进程（Streamlit/daemon 残留/IDE 调试 Python）后重试。"
                        "（PowerShell: Stop-Process -Id %s -Force）",
                        label,
                        f" (PID {pid}) " if pid else " ",
                        pid or "<PID>",
                    )
                raise
            delay = 0.6 * (2 ** attempt) + random.uniform(0.0, 0.3)
            logging.debug(
                "[%s] 第 %s/%s 次撞锁，%.2fs 后重试: %s",
                label, attempt + 1, max_attempts, delay, str(e)[:180],
            )
            time.sleep(delay)
    raise last_err


# ==================== 增量特征修补 ====================
def _sync_daily_features_capital_resonance(status_callback=print) -> bool:
    """增量特征修补（零 Tushare 流量）：capital_resonance_score。"""
    def _crs_inner() -> bool:
        con_local = get_conn()
        try:
            pragma = con_local.execute("PRAGMA table_info('daily_data')").fetchdf()
            _pk = (
                "name"
                if pragma is not None and "name" in getattr(pragma, "columns", [])
                else (
                    "column_name"
                    if pragma is not None and "column_name" in getattr(pragma, "columns", [])
                    else None
                )
            )
            colnames = (
                set(pragma[_pk].astype(str).str.lower().tolist())
                if _pk and pragma is not None and not getattr(pragma, "empty", True)
                else set()
            )
        except Exception:
            colnames = set()
        if "capital_resonance_score" not in colnames:
            try:
                con_local.execute("ALTER TABLE daily_data ADD COLUMN capital_resonance_score DOUBLE")
                status_callback("【特征增量】已 ADD COLUMN capital_resonance_score")
            except Exception as _ae:
                logging.warning("ADD COLUMN capital_resonance_score: %s", _ae)

        _needed_cols = ["ts_code", "trade_date", "cyq_concentration", "net_main_amount", "circ_mv", "rzmre"]
        _sql_cols = ", ".join([f'"{c}"' for c in _needed_cols])
        df = con_local.execute(f"SELECT {_sql_cols} FROM daily_data").fetchdf()
        if df is None or df.empty:
            status_callback("【特征增量】daily_data 为空，跳过。")
            return False

        work = _normalize_daily_merge_keys(df.copy())
        work = work.sort_values(["ts_code", "trade_date"])
        if "rzmre" not in work.columns:
            work["rzmre"] = 0.0
        else:
            work["rzmre"] = pd.to_numeric(work["rzmre"], errors="coerce").fillna(0.0)

        work["trade_date"] = pd.to_datetime(work["trade_date"], errors="coerce")
        work = work.loc[work["trade_date"].notna()].copy()
        work["trade_date"] = work["trade_date"].dt.strftime("%Y-%m-%d")

        crs_series = compute_capital_resonance_score(work)
        if not isinstance(crs_series, pd.Series):
            crs_series = pd.Series([crs_series] * len(work), index=work.index)
        patch = pd.DataFrame(
            {
                "ts_code": work["ts_code"].astype(str),
                "trade_date": work["trade_date"].astype(str),
                "capital_resonance_score": pd.to_numeric(crs_series, errors="coerce").fillna(0.0).astype("float64"),
            }
        )

        try:
            con_local.unregister("crs_patch")
        except Exception:
            pass
        con_local.register("crs_patch", patch)
        con_local.execute(
            """
            UPDATE daily_data AS d
            SET capital_resonance_score = CAST(p.capital_resonance_score AS DOUBLE)
            FROM crs_patch AS p
            WHERE CAST(d.ts_code AS VARCHAR) = CAST(p.ts_code AS VARCHAR)
              AND CAST(d.trade_date AS DATE) = CAST(p.trade_date AS DATE)
            """
        )
        try:
            con_local.unregister("crs_patch")
        except Exception:
            pass
        return True

    try:
        result = _exec_with_db_lock_retry(_crs_inner, label="crs_patch")
        if result is False:
            return False
        duckdb_checkpoint(force=True)
        status_callback(
            "【特征增量】capital_resonance_score 已就地重算并写回。"
        )
        return True
    except Exception as e:
        logging.exception("_sync_daily_features_capital_resonance: %s", e)
        if _is_duckdb_windows_file_lock_error(e):
            status_callback(
                "【特征增量】capital_resonance_score 修补遇到 DuckDB 锁冲突，建议稍后由 sync 重试。"
            )
        else:
            status_callback(f"【特征增量】capital_resonance_score 修补失败: {e}")
        return False


def _sync_daily_features_fund_memory(status_callback=print) -> bool:
    """增量特征修补（零 Tushare 流量）：fund_memory_score。"""
    def _cam_inner() -> int:
        con_local = get_conn()
        if not table_exists("daily_data"):
            status_callback("【特征增量·资金记忆】daily_data 不存在，跳过。")
            return -1
        try:
            pragma = con_local.execute("PRAGMA table_info('daily_data')").fetchdf()
            _pk = (
                "name"
                if pragma is not None and "name" in getattr(pragma, "columns", [])
                else (
                    "column_name"
                    if pragma is not None and "column_name" in getattr(pragma, "columns", [])
                    else None
                )
            )
            colnames = (
                set(pragma[_pk].astype(str).str.lower().tolist())
                if _pk and pragma is not None and not getattr(pragma, "empty", True)
                else set()
            )
        except Exception:
            colnames = set()
        col_name = "fund_memory_score"
        if col_name not in colnames:
            try:
                con_local.execute(f'ALTER TABLE daily_data ADD COLUMN "{col_name}" DOUBLE')
                status_callback(f"【特征增量·资金记忆】已 ADD COLUMN {col_name}")
            except Exception as _ae:
                logging.warning("ADD COLUMN %s: %s", col_name, _ae)

        _needed_cols = [
            "ts_code", "trade_date",
            "circ_mv", "vol", "vol_ma20", "vol_ratio", "turnover_rate_f", "pct_chg", "limit_times",
        ]
        _present = colnames
        _sel_parts = []
        for c in _needed_cols:
            if c in ("ts_code", "trade_date"):
                _sel_parts.append(f'"{c}"')
            elif c in _present:
                _sel_parts.append(f'COALESCE("{c}", 0.0) AS "{c}"')
            else:
                _sel_parts.append(f'CAST(0.0 AS DOUBLE) AS "{c}"')
        _sql_cols = ", ".join(_sel_parts)
        df = con_local.execute(f"SELECT {_sql_cols} FROM daily_data").fetchdf()
        if df is None or df.empty:
            status_callback("【特征增量·资金记忆】daily_data 为空，跳过。")
            return -1

        work = _normalize_daily_merge_keys(df.copy())
        work = work.sort_values(["ts_code", "trade_date"])
        if "trade_date" in work.columns:
            work["trade_date"] = pd.to_datetime(work["trade_date"], errors="coerce")
            work = work.loc[work["trade_date"].notna()].copy()
            work["trade_date"] = work["trade_date"].dt.strftime("%Y-%m-%d")

        cam_series = compute_fund_memory_score(work)
        if not isinstance(cam_series, pd.Series):
            cam_series = pd.Series([cam_series] * len(work), index=work.index)
        patch = pd.DataFrame(
            {
                "ts_code": work["ts_code"].astype(str),
                "trade_date": work["trade_date"].astype(str),
                col_name: pd.to_numeric(cam_series, errors="coerce").fillna(0.0).astype("float64"),
            }
        )

        try:
            con_local.unregister("cam_patch")
        except Exception:
            pass
        con_local.register("cam_patch", patch)
        con_local.execute(
            f"""
            UPDATE daily_data AS d
            SET "{col_name}" = CAST(p.{col_name} AS DOUBLE)
            FROM cam_patch AS p
            WHERE CAST(d.ts_code AS VARCHAR) = CAST(p.ts_code AS VARCHAR)
              AND CAST(d.trade_date AS DATE) = CAST(p.trade_date AS DATE)
            """
        )
        try:
            con_local.unregister("cam_patch")
        except Exception:
            pass
        return len(patch)

    try:
        result = _exec_with_db_lock_retry(_cam_inner, label="fund_memory_patch")
        if result < 0:
            return False
        duckdb_checkpoint(force=True)
        status_callback(
            f"【特征增量·资金记忆】fund_memory_score 已全表重算并写回（{result} 行补丁键）。"
        )
        return True
    except Exception as e:
        logging.exception("_sync_daily_features_fund_memory: %s", e)
        if _is_duckdb_windows_file_lock_error(e):
            status_callback(
                "【特征增量·资金记忆】修补遇到 DuckDB 锁冲突，建议稍后由 sync 重试。"
            )
        else:
            status_callback(f"【特征增量·资金记忆】修补失败: {e}")
        return False


def _sync_daily_features(status_callback=print) -> bool:
    """对外统一入口：完整派生列 + 分层表同步。

    【V26.88+10-18 P0-F2】原实现只补 capital_resonance_score / fund_memory_score 两列，
    且 `return bool(a or b)` —— 只要其中一边成功就算整体成功，另一边失败被静默吞掉。
    现在语义改为「全成功才算成功」，并把滚动指标重算 + feat_daily_* 分层同步纳入同一入口，
    使 daemon 只需调用这一个函数即可保证派生列闭环。
    """
    # 【P0-20261018 V30.5】滚动指标重算与 feat_daily_* 分层同步必须覆盖「同一批日期」。
    # 原实现里 _recompute_latest_daily_derived_features 重算最近 10 个交易日，
    # 而 _sync_v26_feature_layers 不传 target_dates、只探 MAX(trade_date) 重建 1 天，
    # 于是 10-14/10-15 这类日期的 daily_data 是新值、feat_daily_capital 是旧值，
    # vw_daily_data_compat 用 COALESCE(feat, daily) 读到旧值 → db_inspector 报
    # view_compat sample_diff（capital_resonance_score 对不上）。
    # 现在统一取一次日期列表，两处共用。
    feature_dates = _latest_daily_feature_dates()
    ok_derived = _recompute_latest_daily_derived_features(status_callback)
    ok_cap = _sync_daily_features_capital_resonance(status_callback)
    ok_mem = _sync_daily_features_fund_memory(status_callback)
    ok_layers = _sync_v26_feature_layers(
        ["feat_daily_core", "feat_daily_capital", "feat_daily_memory"],
        status_callback,
        target_dates=feature_dates,
    )
    all_ok = bool(ok_derived and ok_cap and ok_mem and ok_layers)
    if not all_ok:
        status_callback(
            "⚠️ 【派生列同步】部分环节未全部成功"
            f"（滚动指标={ok_derived} 资金共振={ok_cap} 资金记忆={ok_mem} 分层表={ok_layers}）"
        )
    return all_ok


def _latest_daily_feature_dates(limit: int = 10) -> list:
    """返回 daily_data 最近 N 个交易日（YYYYMMDD），供派生列与分层表共用同一批日期。"""
    try:
        con_local = get_conn()
        if not table_exists("daily_data"):
            return []
        rows = con_local.execute(
            "SELECT DISTINCT REPLACE(CAST(trade_date AS VARCHAR), '-', '') AS d FROM daily_data "
            "ORDER BY d DESC LIMIT " + str(int(limit))
        ).fetchall()
        dates = [str(r[0])[:8] for r in (rows or []) if str(r[0])[:8].isdigit()]
        return sorted(set(dates))
    except Exception as e:
        logging.warning("_latest_daily_feature_dates 失败: %s", e)
        return []


def _recompute_latest_daily_derived_features(status_callback=print) -> bool:
    """把 daily_data 最新若干交易日的滚动指标重算回写（零 Tushare 流量）。"""
    try:
        if not table_exists("daily_data"):
            return False
        dates = _latest_daily_feature_dates()
        if not dates:
            status_callback("【派生列同步】daily_data 无交易日，跳过")
            return False
        return _recompute_daily_derived_features_for_dates(dates, status_callback=status_callback)
    except Exception as e:
        logging.exception("_recompute_latest_daily_derived_features: %s", e)
        status_callback(f"! 【派生列同步】失败: {e}")
        return False


# ==================== 连续空表告警（_sync_daily_features 配套） ====================
_EMPTY_STREAK: Dict[str, int] = {}
_EMPTY_STREAK_LAST_DEDUP_KEY: Dict[str, str] = {}


def _consecutive_empty_alert(
    tag: str,
    trade_date_str: str,
    *,
    threshold: int = 3,
    hit: bool = False,
    explain: str = "",
) -> None:
    """维护每个 tag 的连续空表计数器。"""
    try:
        global _EMPTY_STREAK, _EMPTY_STREAK_LAST_DEDUP_KEY
        if hit:
            if _EMPTY_STREAK.get(tag, 0) > 0:
                logging.info("【连续空表】%s 今日已恢复（连续空 %d 日后首次拿到数据）", tag, _EMPTY_STREAK[tag])
            _EMPTY_STREAK[tag] = 0
            return
        streak = _EMPTY_STREAK.get(tag, 0) + 1
        _EMPTY_STREAK[tag] = streak
        if streak < threshold:
            logging.debug("【连续空表】%s %s 连续空表 %d 日（阈值 %d），暂不告警", tag, trade_date_str, streak, threshold)
            return
        dedup_key = f"data_sync_consecutive_empty_{tag}_{streak}d"
        last = _EMPTY_STREAK_LAST_DEDUP_KEY.get(tag, "")
        if last != dedup_key:
            _EMPTY_STREAK_LAST_DEDUP_KEY[tag] = dedup_key
            logging.warning("【连续空表】%s 已连续 %d 日空表（threshold=%d），升级为企微告警", tag, streak, threshold)
            try:
                from data.fetcher._post_fetch_verification import _notify_data_sync_alert
                _notify_data_sync_alert(
                    title=f"数据源连续空表：{tag}",
                    detail=(
                        f"{tag} 接口已连续 {streak} 个交易日返回空表。"
                        f"日期={trade_date_str}。\n"
                        f"{explain}\n"
                        "Tushare 数据源问题、非代码异常；下一轮 sync 会自然补齐。"
                    ),
                    category="data_sync",
                    dedup_key=dedup_key,
                )
            except Exception as e:
                logging.debug("连续空表企微告警投递失败: %s", e)
    except Exception as e:
        logging.debug("_consecutive_empty_alert 自身异常: %s", e)
