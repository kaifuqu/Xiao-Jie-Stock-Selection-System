# -*- coding: utf-8 -*-
"""
data/fetcher/_hithink_fallback.py
原 data/data_fetcher.py L1407-L2016（V26.88 拆分）

【职责】
- HiThink 交易日历兜底（_hithink_trade_cal_fallback）
- HiThink 涨停池兜底（_hithink_limit_up_pool_fallback）
- KPL 板块/涨停原因挂载（_attach_kpl_features）
- 复牌首日标记（_attach_resume_features）
- 连板高度/涨停强度挂载（_attach_limit_list_features）

【公开 API】
- 无（仅私有 _attach_kpl_features / _attach_resume_features / _attach_limit_list_features）

【跨文件依赖】（顶层模块级 import 解决）
- _client.py: pro / init_pro / retry_api / _FORECAST_TYPE_TO_SCORE / _norm_cal_date_8 / _normalize_ts_code_val / _normalize_ts_code_series / DataFetchSkippableError / DataFetchCriticalError
- data.hithink_client: HithinkClient（lazy）
- data.db_core: save_df_to_sql / table_exists
"""
import logging
from datetime import datetime
from typing import Tuple

import numpy as np
import pandas as pd

# ==================== 跨文件依赖（来自 _client.py） ====================
from data.fetcher._client import (
    DataFetchCriticalError,
    DataFetchSkippableError,
    _ensure_pro_initialized as _get_pro,
    _normalize_ts_code_series,
    _normalize_ts_code_val,
    init_pro,
    retry_api,
)

# ==================== db_core ====================
from data.db_core import (
    save_df_to_sql,
    table_exists,
)

logging.basicConfig(level=logging.INFO, format='%(asctime)s [数据管道] %(message)s')


def _hithink_trade_cal_fallback(start_dt: str, end_dt: str) -> pd.DataFrame:
    """HiThink 交易日历兜底（Tushare 业务级错误时调用）。"""
    try:
        from data.hithink_client import HithinkClient
    except Exception:
        return pd.DataFrame()
    try:
        ht = HithinkClient()
        if not ht.is_enabled:
            return pd.DataFrame()
        df = ht.calendar_trading_days()
        if df is None or df.empty or "date" not in df.columns:
            return pd.DataFrame()
        df["date"] = df["date"].astype(str).str.replace("-", "")
        df = df[(df["date"] >= str(start_dt)) & (df["date"] <= str(end_dt))]
        out = pd.DataFrame()
        out["cal_date"] = df["date"].astype(str)
        out["is_open"] = "1"
        out = out.sort_values("cal_date").reset_index(drop=True)
        logging.info("[HiThink] trade_cal 兜底成功，%s 个交易日", len(out))
        return out
    except Exception as e:
        logging.warning("[HiThink] trade_cal 兜底失败: %s", e)
        return pd.DataFrame()


def _hithink_limit_up_pool_fallback(td: str) -> Tuple[pd.DataFrame, str]:
    """HiThink 涨停池兜底（Tushare 业务级错误时调用）。"""
    try:
        from data.hithink_client import HithinkClient
    except Exception:
        return pd.DataFrame(), ""

    try:
        ht = HithinkClient()
        if not ht.is_enabled:
            return pd.DataFrame(), ""

        try:
            dt_obj = datetime.strptime(str(td), "%Y%m%d")
            date_ms = int(dt_obj.timestamp() * 1000)
        except Exception:
            date_ms = None

        all_rows = []
        for page in range(1, 20):
            df_page = ht.special_data_limit_up_pool(
                date_ms=date_ms,
                page=page,
                size=50,
                sort_field="limit_up_time",
                sort_dir="desc",
            )
            if df_page is None or df_page.empty:
                break
            all_rows.append(df_page)
            if len(df_page) < 50:
                break

        if not all_rows:
            return pd.DataFrame(), "HiThink_limit_up_pool"

        raw = pd.concat(all_rows, ignore_index=True)

        ts_code_col = None
        for col in ("stock_code", "stockCode", "code", "thscode", "ths_code"):
            if col in raw.columns:
                ts_code_col = col
                break

        if ts_code_col is None:
            for col in raw.columns:
                sample = str(raw[col].dropna().iloc[0]) if not raw[col].dropna().empty else ""
                if "." in sample and ("SH" in sample or "SZ" in sample):
                    ts_code_col = col
                    break

        if ts_code_col is None:
            logging.warning("[HiThink] limit_up_pool 未找到 ts_code 列，可用列: %s", list(raw.columns))
            return pd.DataFrame(), "HiThink_limit_up_pool"

        out = pd.DataFrame()
        out["ts_code"] = raw[ts_code_col].astype(str)

        lt_col = next((c for c in ("limit_times", "lu_times", "limitTimes",
                                    "continuous_times", "l_times") if c in raw.columns), None)
        if lt_col:
            lt = pd.to_numeric(raw[lt_col], errors="coerce")
            n_total = len(lt)
            n_nan = int(lt.isna().sum())
            if n_nan == n_total:
                out["limit_times"] = -1
            else:
                out["limit_times"] = lt.fillna(0).astype(int)
        else:
            out["limit_times"] = -1

        fa_col = next((c for c in ("fd_amount", "fdAmount", "seal_amount",
                                    "sealAmount", "fdAmt") if c in raw.columns), None)
        if fa_col:
            out["fd_amount"] = pd.to_numeric(raw[fa_col], errors="coerce").fillna(0)
        else:
            if "amount" in raw.columns:
                out["fd_amount"] = pd.to_numeric(raw["amount"], errors="coerce").fillna(0)
            else:
                out["fd_amount"] = 0.0

        logging.info("[HiThink] limit_up_pool 兜底成功，%s 条", len(out))
        return out, "HiThink_limit_up_pool"

    except Exception as e:
        logging.warning("[HiThink] limit_up_pool 兜底失败: %s", e)
        return pd.DataFrame(), ""


def _attach_kpl_features(df: pd.DataFrame, codes, td: str, _dt_merge: str) -> pd.DataFrame:
    """【V26.88+ 9-26 字段扩展】挂载 kpl_list 板块/涨停原因数据。"""
    out_df = df.copy() if df is not None else pd.DataFrame()
    if df is None or df.empty or not codes:
        return out_df

    pro_local = _get_pro()
    if pro_local is None or not hasattr(pro_local, "kpl_list"):
        return out_df

    try:
        kpl_df = retry_api(pro_local.kpl_list)(trade_date=td, tag='涨停')
    except DataFetchSkippableError as e:
        logging.debug("【kpl_list】业务级错误（积分不足/接口下线），跳过: %s", e)
        return out_df
    except DataFetchCriticalError:
        return out_df
    except Exception as e:
        logging.debug("【kpl_list】拉取失败: %s", e)
        return out_df

    if kpl_df is None or kpl_df.empty:
        return out_df

    if 'ts_code' not in kpl_df.columns:
        return out_df
    kpl_df = kpl_df.copy()
    kpl_df['ts_code'] = _normalize_ts_code_series(kpl_df['ts_code'])
    code_set = {_normalize_ts_code_val(c) for c in codes}
    kpl_df = kpl_df[kpl_df['ts_code'].isin(code_set)]

    cols_keep = ['ts_code', 'trade_date', 'theme', 'lu_desc', 'status', 'net_change']
    missing = [c for c in cols_keep if c not in kpl_df.columns]
    if missing:
        for c in missing:
            kpl_df[c] = None
    kpl_df['trade_date'] = _dt_merge
    if 'net_change' in kpl_df.columns:
        try:
            nc = pd.to_numeric(kpl_df['net_change'], errors='coerce')
            kpl_df['net_change'] = nc / 10000.0
        except Exception:
            pass

    sub = kpl_df[cols_keep].copy()
    try:
        if table_exists("fact_limit_theme"):
            save_df_to_sql(sub, "fact_limit_theme", if_exists="ignore")
        else:
            logging.info("【kpl_list】fact_limit_theme 表尚未建立，由 save_df_to_sql 自动建表")
            save_df_to_sql(sub, "fact_limit_theme", if_exists="ignore")
        logging.info("【kpl_list】%s 涨停主题=%s条（写入 fact_limit_theme）", td, len(sub))
    except Exception as e:
        logging.debug("【kpl_list】fact_limit_theme 落库失败（不影响主流程）: %s", e)
    return out_df


def _attach_resume_features(df: pd.DataFrame, codes, td: str, _dt_merge: str) -> pd.DataFrame:
    """复牌首日标记：从 HiThink 涨停池或 daily_data 上游 None 补齐。"""
    if df is None or df.empty or not codes:
        return df

    rows = []

    if not rows:
        try:
            sus = retry_api(_get_pro().suspend_d)(
                trade_date=td.replace('-', ''),
                suspend_type='R',
                fields='ts_code,trade_date,suspend_type,ann_date,resume_date',
            )
            if sus is not None and not sus.empty:
                for _, r in sus.iterrows():
                    rows.append({
                        'ts_code': _normalize_ts_code_val(r.get('ts_code') or ''),
                        'trade_date': _dt_merge,
                        'is_resume_first_day': True,
                        'suspend_reason': 'suspend_type=R',
                    })
                logging.info("[resume_facts] Tushare suspend_d 命中 %s 条复牌", len(rows))
        except Exception as e:
            logging.debug("[resume_facts] Tushare suspend_d 兜底失败（正常可不接）: %s", e)

    if not rows:
        return df

    resume_df = pd.DataFrame(rows)
    resume_df = resume_df[resume_df['ts_code'].isin({_normalize_ts_code_val(c) for c in codes})]
    if resume_df.empty:
        return df
    try:
        if table_exists("fact_resume_schedule"):
            save_df_to_sql(resume_df, "fact_resume_schedule", if_exists="ignore")
        else:
            logging.info("[resume_facts] fact_resume_schedule 表尚未建立，由 save_df_to_sql 自动建表")
            save_df_to_sql(resume_df, "fact_resume_schedule", if_exists="ignore")
        logging.info("【resume_facts】%s 标记复牌=%s条", td, len(resume_df))
    except Exception as e:
        logging.debug("[resume_facts] 落库失败（不影响）: %s", e)
    return df


def _attach_limit_list_features(df: pd.DataFrame, codes, td: str, _dt_merge: str) -> pd.DataFrame:
    """连板高度 limit_times、涨停强度 strth（万元口径）。"""
    if df is None or df.empty or not codes:
        return df

    limit_df = pd.DataFrame()
    api_label = ""

    if _get_pro() is not None and hasattr(_get_pro(), "limit_list_d"):
        try:
            limit_df = retry_api(_get_pro().limit_list_d)(trade_date=td, limit_type="U")
            api_label = "limit_list_d(U)"
        except DataFetchSkippableError:
            logging.warning("【limit_list】limit_list_d 业务级错误，改走 HiThink 兜底")
            limit_df, api_label = _hithink_limit_up_pool_fallback(td)
        except DataFetchCriticalError:
            raise
        except Exception as e:
            logging.warning("【limit_list】limit_list_d 失败，将回退 limit_list: %s", e)
            limit_df = pd.DataFrame()

    if limit_df is None or limit_df.empty:
        try:
            limit_df = retry_api(_get_pro().limit_list)(trade_date=td)
            api_label = "limit_list"
        except DataFetchSkippableError:
            logging.warning("【limit_list】limit_list 业务级错误，改走 HiThink 兜底")
            limit_df, api_label = _hithink_limit_up_pool_fallback(td)
        except DataFetchCriticalError:
            raise
        except Exception as e:
            logging.debug("【limit_list】limit_list 拉取失败: %s", e)
            return df

    if limit_df.empty:
        return df

    if "ts_code" not in limit_df.columns:
        logging.warning("【limit_list】%s 返回无 ts_code 列，跳过合并", api_label or "unknown")
        return df

    work = limit_df.copy()
    work["ts_code"] = _normalize_ts_code_series(work["ts_code"])

    rename_map = {
        "lu_times": "limit_times",
        "continuous_times": "limit_times",
        "l_times": "limit_times",
        "limit_up_times": "limit_times",
        "seal_amount": "strth",
        "fd_amt": "strth",
        "first_time_amount": "strth",
    }
    for old, new in rename_map.items():
        if old in work.columns and new not in work.columns:
            work = work.rename(columns={old: new})

    if "limit_times" in work.columns:
        lt_raw = pd.to_numeric(work["limit_times"], errors="coerce")
        if int(lt_raw.notna().sum()) == 0:
            lt = pd.Series(-1.0, index=work.index)
        else:
            lt = lt_raw.fillna(0)
    else:
        lt = pd.Series(-1.0, index=work.index)

    if "strth" in work.columns:
        st = pd.to_numeric(work["strth"], errors="coerce").fillna(0)
    elif "fd_amount" in work.columns:
        st = pd.to_numeric(work["fd_amount"], errors="coerce").fillna(0) / 10000.0
    elif "limit_amount" in work.columns:
        st = pd.to_numeric(work["limit_amount"], errors="coerce").fillna(0) / 10000.0
    elif "amount" in work.columns and api_label.startswith("limit_list_d"):
        st = pd.to_numeric(work["amount"], errors="coerce").fillna(0) / 10000.0
    else:
        st = pd.Series(0.0, index=work.index)

    agg = (
        pd.DataFrame({"ts_code": work["ts_code"].astype(str), "limit_times": lt, "strth": st})
        .groupby("ts_code", as_index=False)
        .agg({"limit_times": "max", "strth": "max"})
    )
    agg["trade_date"] = _dt_merge
    code_set = {_normalize_ts_code_val(c) for c in codes}
    agg = agg[agg["ts_code"].isin(code_set)]
    logging.info("【limit_list】%s 原始=%s条 合并涨停=%s只", api_label, len(work), len(agg))
    return pd.merge(df, agg, on=["ts_code", "trade_date"], how="left")