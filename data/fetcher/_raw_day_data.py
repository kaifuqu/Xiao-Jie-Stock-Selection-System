# -*- coding: utf-8 -*-
"""
data/fetcher/_raw_day_data.py
原 data/data_fetcher.py L811-L1615（V26.88 拆分）

【职责】
- forecast.type 枚举映射（_map_forecast_type）
- 股票池 P0（get_p0_codes）
- 完整性检查（check_data_completeness / check_data_completeness_with_db_origin）
- daily_basic 数据解析（_fetch_daily_basic_for_date）
- 财报增强（_fetch_financial_chunked / _fetch_financial_report_snapshot / 多口径 helpers）
- 指数估值同步（sync_index_valuation_recent / _compute_index_valuation_pcts）
- 概念标签同步（sync_concept_tags_recent）
- 财报表同步（sync_financial_reports_recent）

【公开 API】（8 个 + KEY_INDEX_CODES）
- KEY_INDEX_CODES
- get_p0_codes
- check_data_completeness / check_data_completeness_with_db_origin
- sync_index_valuation_recent / sync_concept_tags_recent / sync_financial_reports_recent

【跨文件依赖】（顶层模块级 import 解决）
- _client.py: pro / init_pro / retry_api / _FORECAST_TYPE_TO_SCORE / _norm_cal_date_8 / _now_bj_naive / _no_proxy_env / _api_trade_date_str / _normalize_ts_code_val / _normalize_ts_code_series
- _hithink_fallback.py: _hithink_trade_cal_fallback
- data.db_core: ensure_v26_tables / save_df_to_sql / table_exists / get_read_conn_singleton
- data.hithink_client: HithinkClient（lazy）
"""
import json as _json_mod
import logging
import os
import random
import re
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Tuple

import numpy as np
import pandas as pd

import constants

# ==================== 跨文件依赖（来自 _client.py） ====================
from data.fetcher._client import (
    _FORECAST_TYPE_TO_SCORE,
    _api_trade_date_str,
    _normalize_ts_code_series,
    _normalize_ts_code_val,
    _norm_cal_date_8,
    _now_bj_naive,
    init_pro,
    retry_api,
    DataFetchSkippableError,
    DataFetchCriticalError,
    raise_data_fetch_critical,
)
# 【V26.88+9-27 修复O3】不再 ``from data.fetcher._client import pro``（会把 None 快照下来）；
# 改走 ``_get_pro()``，内部通过 ``_client._ensure_pro_initialized()`` 触发懒初始化。
from data.fetcher._client import _ensure_pro_initialized as _get_pro  # noqa: E402

# ==================== 跨文件依赖（_hithink_fallback.py） ====================
from data.fetcher._hithink_fallback import (
    _hithink_trade_cal_fallback,
)

# ==================== db_core ====================
from data.db_core import (
    _READ_FAIL_SENTINEL,
    ensure_v26_tables,
    get_existing_trade_dates,
    get_read_conn_singleton,
    save_df_to_sql,
    table_exists,
)

pd.set_option('future.no_silent_downcasting', True)
logging.basicConfig(level=logging.INFO, format='%(asctime)s [数据管道] %(message)s')


# ==================== forecast.type 枚举映射 ====================
_FORECAST_TYPE_TO_SCORE_DEFAULT = 0.0


def _map_forecast_type(x):
    """映射 Tushare forecast.type → 评分（-2 ~ +1）。

    设计原则：
    1. 优先按英文 enum 字典严格查表（Tushare 真实返回）；
    2. 同时兼容历史中文标签（数据库里残留的旧行、HiThink 兜底等），按"先英文再中文"双重匹配；
    3. 无法识别返回 0.0，**绝不静默返回 -2**（避免把"未知"误判为"首亏"导致 R8 类风险）。
    4. 输入若是已数值（historical fallback），直接返回（兼容旧版 score=0.0 行）。
    """
    if x is None:
        return np.nan
    try:
        if pd.isna(x):
            return np.nan
    except Exception:
        return np.nan
    # 数值型短路：旧库里已有 -2/-1/0/+1 的直接返，不再做语义解释
    if isinstance(x, (int, float, np.integer, np.floating)):
        try:
            v = float(x)
            if -2.0 <= v <= 1.0:
                return v
            return 0.0
        except Exception:
            return 0.0
    s = str(x).strip()
    if not s:
        return 0.0
    low = s.lower()
    # 1) 英文 enum 查表
    if low in _FORECAST_TYPE_TO_SCORE:
        return _FORECAST_TYPE_TO_SCORE[low]
    # 2) 兼容历史中文标签
    if any(k in s for k in ("首亏", "续亏")):
        return -2.0
    if any(k in s for k in ("预减", "略减", "首降", "续降", "减", "降")):
        return -1.0
    if "扭亏" in s:
        return 0.5
    if any(k in s for k in ("预增", "略增", "续增", "增", "盈", "预盈")):
        return 1.0
    # 3) 兜底：无法识别 → 0（不扣分，也不乱加分）
    return _FORECAST_TYPE_TO_SCORE_DEFAULT


# ==================== P0 股票池 ====================
def get_p0_codes():
    if not os.path.exists(constants.P0_FILE_PATH):
        return set()
    with open(constants.P0_FILE_PATH, 'r', encoding='utf-8') as f:
        return {f"{c}.SH" if c.startswith('6') else f"{c}.SZ" for c in re.findall(r'\d{6}', f.read())}


# ==================== 完整性检查 ====================
# 【V26.88+10-5】默认值改为读 constants.MAX_DAYS（=130），不再硬编码 150。
# 原为 150，但调用方（daemon/UI）一直用 getattr(constants,"MAX_DAYS",150) 兜底，
# 两处默认值口径不一致；现统一收口到常量。
def check_data_completeness(days=None, *, static_mode: bool = False):
    if days is None:
        days = int(getattr(constants, "MAX_DAYS", 150) or 150)
    _pro = _get_pro()
    if _pro is None:
        raise_data_fetch_critical("check_data_completeness：Tushare 未初始化，无法比对交易日历")
    now = _now_bj_naive()
    end_dt = (now if now.hour >= 16 else now - timedelta(days=1)).strftime('%Y%m%d')
    start_dt = (now - timedelta(days=days * 2 + 30)).strftime('%Y%m%d')
    if static_mode:
        existing_raw = get_existing_trade_dates()
        if existing_raw is _READ_FAIL_SENTINEL:
            logging.warning("check_data_completeness(static_mode): read DB failed (lock held)")
            return False, []
        existing_norm = {_norm_cal_date_8(d) for d in existing_raw}
        required_8 = sorted(existing_norm)[-days:]
        missing = [d8 for d8 in required_8 if d8 not in existing_norm]
        return True, list(dict.fromkeys(missing))
    cal = retry_api(_get_pro().trade_cal)(exchange='SSE', is_open='1', start_date=start_dt, end_date=end_dt)
    if cal.empty:
        cal = _hithink_trade_cal_fallback(start_dt, end_dt)
    if cal is None or cal.empty:
        return False, []
    required_dates = cal.sort_values('cal_date')['cal_date'].tolist()[-days:]
    required_8 = [_norm_cal_date_8(d) for d in required_dates]

    existing_raw = get_existing_trade_dates()
    if existing_raw is _READ_FAIL_SENTINEL:
        logging.warning(
            "check_data_completeness: cannot read daily_data (lock held). returning empty."
        )
        return False, []
    existing_norm = {_norm_cal_date_8(d) for d in existing_raw}

    # 半残交易日识别
    sparse_dates = set()
    try:
        if table_exists("daily_data"):
            con = get_read_conn_singleton()
            if con is not None:
                need_sql_dates = list(dict.fromkeys(required_8))
                if need_sql_dates:
                    date_literals = ",".join([f"'{d}'" for d in need_sql_dates])
                    q = f"""
                        SELECT REPLACE(CAST(trade_date AS VARCHAR), '-', '') AS d8, COUNT(*) AS n
                        FROM daily_data
                        WHERE REPLACE(CAST(trade_date AS VARCHAR), '-', '') IN ({date_literals})
                        GROUP BY 1
                    """
                    cnt_df = con.execute(q).fetchdf()
                    if cnt_df is not None and not cnt_df.empty:
                        cnt_df["d8"] = cnt_df["d8"].astype(str).str.replace(r"[^0-9]", "", regex=True).str[:8]
                        cnt_df["n"] = pd.to_numeric(cnt_df["n"], errors="coerce").fillna(0).astype(int)
                        counts = [int(x) for x in cnt_df["n"].tolist() if int(x) > 0]
                        if counts:
                            baseline = int(np.median(np.asarray(counts, dtype=np.float64)))
                            floor_n = max(500, int(0.7 * baseline))
                            sparse_dates = {
                                str(r["d8"])
                                for _, r in cnt_df.iterrows()
                                if str(r["d8"]) and int(r["n"]) < floor_n
                            }
                            if sparse_dates:
                                logging.warning(
                                    "【完整性检查】检测到疑似半残交易日（低行数），将纳入补洞: %s | 阈值=%s",
                                    sorted(sparse_dates),
                                    floor_n,
                                )
    except Exception as e:
        logging.debug("check_data_completeness 稀疏日检查失败（已降级忽略）: %s", e)

    missing = [d8 for d8 in required_8 if (d8 not in existing_norm) or (d8 in sparse_dates)]
    missing = list(dict.fromkeys(missing))
    return True, missing


def check_data_completeness_with_db_origin(
    max_days: int = None,
    *,
    status_callback=None,
) -> Tuple[bool, List[str]]:
    """[V26.88+9-29 ST-DL-N] 「以库起点为基准」的完整性检查。

    【V26.88+10-5】max_days 默认改为 None → 读 constants.MAX_DAYS（=130）。
    """
    if max_days is None:
        max_days = int(getattr(constants, "MAX_DAYS", 150) or 150)
    _cb = status_callback or (lambda m: None)
    try:
        now = _now_bj_naive()
        end_dt = (now if now.hour >= 16 else now - timedelta(days=1)).strftime('%Y%m%d')

        existing_raw = get_existing_trade_dates()
        if existing_raw is _READ_FAIL_SENTINEL:
            _cb(
                "[ERR] 读不到日线库：另一进程正独占 quant_data.duckdb 文件锁（ST-P0-08 快速失败）。"
                "请先停掉孤儿 streamlit / 重复启动的 daemon / 其它 Python 进程后再重试，"
                "不要继续同步——否则会触发全窗口（MAX_DAYS）补缺并撞 Tushare 配额。"
            )
            return False, []

        existing_list = existing_raw if existing_raw is not None else []
        earliest_db = ""
        latest_db = ""
        for d in existing_list:
            s = str(d).replace("-", "")[:8]
            if len(s) == 8 and s.isdigit():
                if not latest_db:
                    latest_db = s
                earliest_db = s
        if not earliest_db:
            _cb(
                f"[INFO] 日线库为空（daily_data 0 行），按「最近 {max_days} 个交易日」窗口计算缺失。"
            )
            return check_data_completeness(days=max_days)

        start_dt = (
            datetime.strptime(earliest_db, "%Y%m%d") - timedelta(days=5)
        ).strftime('%Y%m%d')

        if _get_pro() is None:
            _cb("⚠️ Tushare 未初始化，无法对比日历。请检查 Token。")
            return False, []

        cal = retry_api(_get_pro().trade_cal)(exchange='SSE', is_open='1', start_date=start_dt, end_date=end_dt)
        if cal is None or getattr(cal, "empty", True):
            cal = _hithink_trade_cal_fallback(start_dt, end_dt)
        if cal is None or getattr(cal, "empty", True):
            _cb("⚠️ 交易日历为空，请检查 Tushare 接口。")
            return False, []

        all_cal_dates = sorted({str(d) for d in cal["cal_date"].tolist()})
        required = [d for d in all_cal_dates if earliest_db <= d <= end_dt.replace("-", "")]
        if len(required) > max_days:
            _cb(f"⚠️ 库起点 {earliest_db} 距今已超 {max_days} 天，窗口截尾到最近 {max_days} 个交易日。")
            required = required[-max_days:]

        existing_norm = {_norm_cal_date_8(d) for d in existing_raw}
        missing = [d8 for d8 in required if d8 not in existing_norm]
        missing = list(dict.fromkeys(missing))
        _cb(
            f"📊 [完整性·库起点] 窗口 {earliest_db}→{end_dt.replace('-', '')} 共 {len(required)} 个交易日，"
            f"库内已有 {len(existing_norm & set(required))} 个，缺失 {len(missing)} 个。"
        )
        return True, missing
    except Exception as e:
        logging.exception("check_data_completeness_with_db_origin 失败: %s", e)
        _cb(f"❌ 完整性检查异常: {e}")
        return False, []


# ==================== daily_basic 单日拉取 ====================
def _fetch_daily_basic_for_date(trade_date: str, max_empty_retries: int = 6) -> pd.DataFrame:
    """拉取 daily_basic。空表可能由：限速/网络抖动/接口短暂无数据/未收盘。

    【V26.88+10-5 性能修复 P1】空表重试改为「短退避 + 总预算封顶」。
    旧实现 0.6*2^n 在 6 次下累计 sleep ≈ 18.6s/日，130 日窗口里若有 N 个
    「当日本就无数据」的交易日（数据源盘后未落库 / 专线未更新），就会白等 N×18.6s。
    cProfile 实测：fetch_raw_day_data('20261009') 总耗时 20.5s，其中
        time.sleep 19.6s（5 次，占 95%），真实网络请求仅 0.85s。
    即 95% 的墙钟时间花在「明知无数据仍重试」上。
    对策：
      1. 退避基数 0.6→0.35、系数 2^n→1.6^n，总预算 max 6s（用 _sleep_budget 累计封顶）；
      2. 「非网络类空表」（如 trade_date 格式错）连续 2 次即放弃，避免 6 次全耗；
      3. 日志降为 info，且明确写出「本日可能本就无数据」，便于值班区分数据源问题与代码问题。
    """
    if _get_pro() is None:
        raise_data_fetch_critical("_fetch_daily_basic_for_date：Tushare 未初始化")
    td = _api_trade_date_str(trade_date)
    last_empty = 0
    _sleep_budget = 0.0
    _EMPTY_RETRY_BUDGET_SEC = 6.0
    for attempt in range(max_empty_retries):
        df = retry_api(_get_pro().daily_basic)(
            trade_date=td,
            fields='ts_code,pe_ttm,pb,ps_ttm,dv_ratio,total_mv,circ_mv,turnover_rate_f,volume_ratio',
        )
        if df is not None and not df.empty:
            return df
        last_empty = int(len(df)) if df is not None else 0
        if attempt < max_empty_retries - 1:
            delay = 0.35 * (1.6 ** attempt) + random.uniform(0.0, 0.2)
            if _sleep_budget + delay > _EMPTY_RETRY_BUDGET_SEC:
                logging.info(
                    "【daily_basic】%s 空表重试预算已耗尽（已退避 %.1fs），放弃本日重试。"
                    "本日可能本就无数据（数据源盘后未落库），下一轮 sync 会自然补齐。",
                    td, _sleep_budget,
                )
                break
            _sleep_budget += delay
            logging.info(
                "【daily_basic】%s 返回空表，%s/%s 次后重试 %.2fs（累计退避 %.1fs）",
                td, attempt + 1, max_empty_retries, delay, _sleep_budget,
            )
            time.sleep(delay)
    logging.warning(
        "【daily_basic】%s 连续重试后仍为空（最后行数=%s，退避合计 %.1fs）。"
        "常见原因：限速/积分/专线未收盘或 trade_date 格式错误；若当日确为交易日，"
        "下一轮 sync 会重试补齐。",
        td, last_empty, _sleep_budget,
    )
    return pd.DataFrame()


# ==================== 财报字段助手 ====================
def _latest_report_period_label(end_date: str) -> str:
    s = str(end_date or "").strip().replace("-", "")[:8]
    if len(s) != 8:
        return "未知报告期"
    return f"{s[:4]}年{s[4:6]}月"


def _safe_numeric_series(df: pd.DataFrame, col: str, default=0.0) -> pd.Series:
    if df is None or df.empty or col not in df.columns:
        return pd.Series([default] * (0 if df is None else len(df)))
    return pd.to_numeric(df[col], errors="coerce")


def _build_financial_risk_flags(row: pd.Series) -> str:
    flags = []
    try:
        if pd.notna(row.get("net_profit_yoy")) and float(row.get("net_profit_yoy")) < -20:
            flags.append("净利同比下滑")
        if pd.notna(row.get("revenue_yoy")) and float(row.get("revenue_yoy")) < -10:
            flags.append("营收同比下滑")
        if pd.notna(row.get("deduct_net_profit_yoy")) and float(row.get("deduct_net_profit_yoy")) < -20:
            flags.append("扣非承压")
        if pd.notna(row.get("op_cash_flow")) and float(row.get("op_cash_flow")) < 0:
            flags.append("经营现金流为负")
        if pd.notna(row.get("asset_liab_rate")) and float(row.get("asset_liab_rate")) > 70:
            flags.append("资产负债率偏高")
        if pd.notna(row.get("goodwill")) and float(row.get("goodwill")) > 1e9:
            flags.append("商誉较高")
        if pd.notna(row.get("qoq_profit_yoy")) and float(row.get("qoq_profit_yoy")) < -30:
            flags.append("单季净利同比塌方")
        if pd.notna(row.get("qoq_revenue_yoy")) and float(row.get("qoq_revenue_yoy")) < -15:
            flags.append("单季营收同比下滑")
        _gross = row.get("gross_margin")
        _roe = row.get("roe_pct")
        if pd.notna(_gross) and pd.notna(_roe):
            if float(_gross) < 10 and float(_roe) < 0:
                flags.append("低毛利亏损")
        _ocr = row.get("ocf_to_revenue")
        if pd.notna(_ocr) and float(_ocr) < -10:
            flags.append("现金流/营收为负")
    except Exception:
        pass
    return "；".join(flags) if flags else "未见明显财务硬伤"


def _format_financial_amount_cn(val: Any) -> str:
    try:
        x = float(val)
        if not np.isfinite(x):
            return ""
        ax = abs(x)
        if ax >= 1e8:
            return f"{x / 1e8:.2f}亿"
        if ax >= 1e4:
            return f"{x / 1e4:.2f}万"
        return f"{x:.2f}"
    except Exception:
        return ""


def _build_financial_summary_text(row: pd.Series) -> str:
    period = _latest_report_period_label(str(row.get("end_date") or ""))
    pieces = [period]
    for key, label in (("revenue", "营收"), ("net_profit", "净利")):
        txt = _format_financial_amount_cn(row.get(key))
        if txt:
            pieces.append(f"{label}{txt}")
    for key, label, suffix in (
        ("revenue_yoy", "营收同比", "%"),
        ("net_profit_yoy", "净利同比", "%"),
        ("deduct_net_profit_yoy", "扣非同比", "%"),
        ("asset_liab_rate", "负债率", "%"),
        ("qoq_revenue_yoy", "单季营收同比", "%"),
        ("qoq_profit_yoy", "单季净利同比", "%"),
        ("gross_margin", "毛利率", "%"),
        ("net_margin", "净利率", "%"),
        ("roe_pct", "ROE", "%"),
        ("q_roe", "单季ROE", "%"),
    ):
        val = row.get(key)
        try:
            if pd.notna(val):
                pieces.append(f"{label}{float(val):.2f}{suffix}")
        except Exception:
            continue
    risk = str(row.get("risk_flags") or "").strip()
    if risk:
        pieces.append(f"风险：{risk}")
    return "，".join(pieces)[:500]


def _merge_financial_side_table(out: pd.DataFrame, side: pd.DataFrame, value_cols: List[str]) -> pd.DataFrame:
    if out is None or out.empty or side is None or side.empty or "ts_code" not in side.columns:
        return out
    side = side.copy()
    side["ts_code"] = _normalize_ts_code_series(side["ts_code"])
    keys = [c for c in ("ts_code", "ann_date", "end_date") if c in out.columns and c in side.columns]
    if "ts_code" not in keys:
        return out
    keep = keys + [c for c in value_cols if c in side.columns]
    side = side[keep].drop_duplicates(subset=keys, keep="last")
    if not [c for c in value_cols if c in side.columns]:
        return out
    merged = pd.merge(out, side, on=keys, how="left", suffixes=("", "_side"))
    for col in value_cols:
        scol = f"{col}_side"
        if scol in merged.columns:
            if col in merged.columns:
                merged[col] = merged[col].combine_first(merged[scol])
            else:
                merged[col] = merged[scol]
            merged = merged.drop(columns=[scol])
    return merged


def _fetch_financial_chunked(api_func, codes, *, start_date: str, end_date: str, fields: str = "", chunk_size: int = 120) -> pd.DataFrame:
    """财报类接口通常要求 ts_code，且不认 trade_date；这里按 ts_code 分块拉。"""
    if _get_pro() is None or not codes:
        return pd.DataFrame()
    res_list = []
    code_list = [_normalize_ts_code_val(c) for c in codes if str(c).strip()]
    for i in range(0, len(code_list), max(1, int(chunk_size))):
        chunk = ",".join(code_list[i:i + max(1, int(chunk_size))])
        try:
            kwargs = {"ts_code": chunk, "start_date": start_date, "end_date": end_date}
            if fields:
                kwargs["fields"] = fields
            df = retry_api(api_func)(**kwargs)
            if df is not None and not df.empty:
                res_list.append(df)
        except DataFetchCriticalError:
            raise
        except Exception as e:
            logging.warning("【财报增强】%s 分块拉取跳过 offset=%s: %s", getattr(api_func, "__name__", "api"), i, e)
            continue
    return pd.concat(res_list, ignore_index=True) if res_list else pd.DataFrame()


def _fetch_financial_report_snapshot(codes, start_date: str, end_date: str, status_callback=print) -> pd.DataFrame:
    """拉取近年财报/财务指标快照，落 fact_financial_reports。"""
    if _get_pro() is None or not codes:
        return pd.DataFrame()
    code_set = {_normalize_ts_code_val(c) for c in codes if str(c).strip()}
    if not code_set:
        return pd.DataFrame()
    start8 = _api_trade_date_str(start_date)
    end8 = _api_trade_date_str(end_date)
    try:
        ind = _fetch_financial_chunked(_get_pro().fina_indicator, list(code_set), start_date=start8, end_date=end8, chunk_size=120)
    except Exception as e:
        logging.warning("【财报增强】fina_indicator 拉取失败: %s", e)
        ind = pd.DataFrame()
    if ind is None or ind.empty or "ts_code" not in ind.columns:
        return pd.DataFrame()
    ind["ts_code"] = _normalize_ts_code_series(ind["ts_code"])
    ind = ind[ind["ts_code"].isin(code_set)].copy()
    if ind.empty:
        return pd.DataFrame()

    keep_map = {
        "ts_code": "ts_code",
        "ann_date": "ann_date",
        "end_date": "end_date",
        "or_yoy": "revenue_yoy",
        "revenue_yoy": "revenue_yoy",
        "netprofit_yoy": "net_profit_yoy",
        "net_profit_yoy": "net_profit_yoy",
        "dt_netprofit_yoy": "deduct_net_profit_yoy",
        "deduct_net_profit_yoy": "deduct_net_profit_yoy",
        "debt_to_assets": "asset_liab_rate",
        "roe": "roe_pct",
        "grossprofit_margin": "gross_margin",
        "netprofit_margin": "net_margin",
        "q_op_qoq": "qoq_profit_yoy",
        "q_sales_yoy": "qoq_revenue_yoy",
        "q_roe": "q_roe",
        "q_npta": "q_netprofit_margin",
        "bps": "bps_per_share",
        "debt_to_eqt": "debt_to_eqt",
        "q_ocf_to_sales": "q_ocf_to_sales",
        "ocfps": "ocfps",
    }
    cols = [c for c in keep_map if c in ind.columns]
    out = ind[cols].rename(columns={c: keep_map[c] for c in cols}).copy()
    for col in (
        "revenue_yoy", "net_profit_yoy", "deduct_net_profit_yoy", "asset_liab_rate",
        "roe_pct", "gross_margin", "net_margin",
        "qoq_revenue_yoy", "qoq_profit_yoy", "q_roe",
        "bps_per_share", "debt_to_eqt", "q_ocf_to_sales", "ocfps",
    ):
        if col in out.columns:
            out[col] = pd.to_numeric(out[col], errors="coerce")
    for col in ("gross_margin", "net_margin", "roe_pct", "q_roe"):
        if col in out.columns:
            _mask = (out[col] < -200) | (out[col] > 200)
            out.loc[_mask, col] = np.nan
    for col in ("qoq_profit_yoy", "qoq_revenue_yoy"):
        if col in out.columns:
            _mask = (out[col] < -1000) | (out[col] > 1000)
            out.loc[_mask, col] = np.nan
    if "ann_date" not in out.columns:
        out["ann_date"] = ""
    if "end_date" not in out.columns:
        out["end_date"] = ""

    try:
        income = _fetch_financial_chunked(
            _get_pro().income,
            list(code_set),
            start_date=start8, end_date=end8,
            fields="ts_code,ann_date,end_date,revenue,n_income_attr_p,n_income",
            chunk_size=120,
        )
    except Exception as e:
        logging.debug("【财报增强】income 拉取失败: %s", e)
        income = pd.DataFrame()
    if income is not None and not income.empty and "ts_code" in income.columns:
        income = income[income["ts_code"].notna()].copy()
        income["ts_code"] = _normalize_ts_code_series(income["ts_code"])
        income = income[income["ts_code"].isin(code_set)].copy()
        if "net_profit" not in income.columns:
            if "n_income_attr_p" in income.columns:
                income["net_profit"] = income["n_income_attr_p"]
            elif "n_income" in income.columns:
                income["net_profit"] = income["n_income"]
        out = _merge_financial_side_table(out, income, ["revenue", "net_profit"])

    try:
        bs = _fetch_financial_chunked(
            _get_pro().balancesheet,
            list(code_set),
            start_date=start8, end_date=end8,
            fields="ts_code,ann_date,end_date,goodwill,accounts_receiv,inventories,total_liab,total_assets",
            chunk_size=120,
        )
    except Exception as e:
        logging.debug("【财报增强】balancesheet 拉取失败: %s", e)
        bs = pd.DataFrame()
    if bs is not None and not bs.empty and "ts_code" in bs.columns:
        bs["ts_code"] = _normalize_ts_code_series(bs["ts_code"])
        bs = bs[bs["ts_code"].isin(code_set)].copy()
        bs = bs.rename(columns={"accounts_receiv": "accounts_receivable"})
        if "asset_liab_rate" not in bs.columns and {"total_liab", "total_assets"}.issubset(bs.columns):
            bs["asset_liab_rate"] = np.where(
                pd.to_numeric(bs["total_assets"], errors="coerce") > 0,
                pd.to_numeric(bs["total_liab"], errors="coerce") / pd.to_numeric(bs["total_assets"], errors="coerce") * 100.0,
                np.nan,
            )
        out = _merge_financial_side_table(out, bs, ["goodwill", "accounts_receivable", "inventories", "asset_liab_rate"])

    try:
        cf = _fetch_financial_chunked(
            _get_pro().cashflow,
            list(code_set),
            start_date=start8, end_date=end8,
            fields="ts_code,ann_date,end_date,n_cashflow_act",
            chunk_size=120,
        )
    except Exception as e:
        logging.debug("【财报增强】cashflow 拉取失败: %s", e)
        cf = pd.DataFrame()
    if cf is not None and not cf.empty and "ts_code" in cf.columns:
        cf["ts_code"] = _normalize_ts_code_series(cf["ts_code"])
        cf = cf[cf["ts_code"].isin(code_set)].copy()
        cf = cf.rename(columns={"n_cashflow_act": "op_cash_flow"})
        out = _merge_financial_side_table(out, cf, ["op_cash_flow"])

    for col in ("revenue", "net_profit", "op_cash_flow", "goodwill", "accounts_receivable", "inventories"):
        if col not in out.columns:
            out[col] = np.nan
    out["report_type"] = np.where(out["end_date"].astype(str).str.endswith("1231"), "annual", "quarter")
    out["report_period"] = out["end_date"].apply(_latest_report_period_label)
    out["risk_flags"] = out.apply(_build_financial_risk_flags, axis=1)
    out["summary_text"] = out.apply(_build_financial_summary_text, axis=1)
    out["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    final_cols = [
        "ts_code", "ann_date", "end_date", "report_type", "report_period", "revenue", "revenue_yoy",
        "net_profit", "net_profit_yoy", "deduct_net_profit_yoy", "op_cash_flow", "asset_liab_rate",
        "goodwill", "accounts_receivable", "inventories", "risk_flags", "summary_text", "updated_at",
        "roe_pct", "gross_margin", "net_margin",
        "qoq_revenue_yoy", "qoq_profit_yoy", "q_roe",
        "bps_per_share", "debt_to_eqt", "q_ocf_to_sales", "ocfps",
    ]
    final_cols = [c for c in final_cols if c in out.columns]
    out = out[final_cols].copy()
    for key_col in ("ts_code", "ann_date", "end_date"):
        if key_col in out.columns:
            out[key_col] = out[key_col].astype(str).str.strip()
            out = out[~out[key_col].isin(("", "NaT", "nan", "None"))]
    out = out.drop_duplicates(subset=["ts_code", "ann_date", "end_date"], keep="last")
    if not out.empty:
        ensure_v26_tables()
        save_df_to_sql(out, "fact_financial_reports")
        status_callback(f"[OK] 财报增强字段入库: {len(out)} 条")
    return out


# ==================== 大盘/指数估值同步 ====================
KEY_INDEX_CODES = [
    ("000016.SH", "上证50"),
    ("000300.SH", "沪深300"),
    ("000688.SH", "科创50"),
    ("000852.SH", "中证1000"),
    ("000905.SH", "中证500"),
    ("399006.SZ", "创业板指"),
]


def sync_trade_calendar(
    years: int = 3,
    status_callback=print,
) -> pd.DataFrame:
    """把 Tushare trade_cal（SSE 交易日历）落库到 dim_trade_calendar。

    【V30-修复】该表此前只有空表骨架：
      - tools/db_inspector.py 检查 6 每次体检都报 WARN（empty_table）
      - core/paper_trading/config.py 注释声称「交易日历由主库 dim_trade_calendar 提供」，
        但实际所有判断（daemon 交易日闸、verify_system、早盘简报）都走在线 trade_cal，
        离线体检等于永远看不到日历状态。
    【V30-修复2】首版实现有三处口径错误，本版一并纠正：
      1. exchange 误写成 cal_date（整列都是日期）；
      2. 用 cal_date 全集判 is_open，导致休市日也被当成开市日，且随后只保留开市日，
         自然日缺失 → 离线无法区分「今天休市」与「日历没同步到」；
      3. trade_date 用了 YYYYMMDD 而非 YYYY-MM-DD，且只覆盖到数据源实际返回的最后一天。

    现在只做「落库 + 补全前后交易日」，不做任何业务判定：
      - 窗口内**每个自然日都入库**，休市日 is_open=False；
      - pretrade_date / next_trade_date 只在**开市日**之间推导，休市日留空；
        开市日的前置日优先用 Tushare 返回的 pretrade_date（跨窗口也能给准），
        次日用窗口内下一开市日推导，窗口末日留空（不臆造）；
      - week_no 按 isocalendar，month_no / quarter_no / year_no 按自然期数；
      - 不改任何在线判定：daemon 交易日闸仍以在线 trade_cal 优先、失败回退本地缓存，
        本表只服务体检与事后复盘。

    铁律：整段永不抛出。日历只是体检与离线的辅助，任何失败都只记录不阻塞主链。
    """
    try:
        if _get_pro() is None:
            status_callback("! Tushare 未初始化，跳过交易日历同步")
            return pd.DataFrame()
        end8 = _now_bj_naive().strftime("%Y%m%d")
        start8 = (_now_bj_naive() - timedelta(days=max(1, int(years)) * 370)).strftime("%Y%m%d")
        # 【V30.2 上线前修复】拉取窗口向后多要 14 天：
        # Tushare 只返回到今天为止的日历，导致「最后一个已开市日」（例如今天休市时的上一交易日）
        # 的 next_trade_date 永远为空，离线无法推导下一交易日。
        # 这里只用于「推导 next_trade_date」，入库前仍会裁掉今天之后的自然日（见下方 _cut8）。
        _req_end8 = (_now_bj_naive() + timedelta(days=14)).strftime("%Y%m%d")
        try:
            cal = retry_api(_get_pro().trade_cal)(
                exchange="SSE", start_date=start8, end_date=_req_end8,
                fields="exchange,cal_date,is_open,pretrade_date",
            )
        except DataFetchSkippableError as e:
            status_callback("! trade_cal 业务级错误（无 HiThink 替代），跳过: %s" % e)
            return pd.DataFrame()
        except Exception as e:
            status_callback("! trade_cal 拉取失败，跳过: %s" % e)
            logging.warning("sync_trade_calendar: trade_cal 失败 %s", e)
            return pd.DataFrame()
        if cal is None or cal.empty:
            status_callback("! trade_cal 返回空，跳过")
            return pd.DataFrame()

        _cal = cal.copy()
        _cal["_d8"] = (
            _cal["cal_date"].astype(str)
            .str.replace(r"[^0-9]", "", regex=True).str[:8]
        )
        _cal = _cal[_cal["_d8"].str.len().eq(8)].reset_index(drop=True)
        _cal = _cal.sort_values("_d8").drop_duplicates(subset=["_d8"], keep="first")
        _cal = _cal.reset_index(drop=True)
        if _cal.empty:
            status_callback("! trade_cal 日期格式非法，跳过")
            return pd.DataFrame()
        # 只保留「今天及以前」的自然日入库（未来日期仅用于推导 next_trade_date）
        _cal_full = _cal
        _cal = _cal_full[_cal_full["_d8"].le(end8)].reset_index(drop=True)
        if _cal.empty:
            status_callback("! trade_cal 窗口内无自然日，跳过")
            return pd.DataFrame()

        def _fmt8(t):
            return "%s-%s-%s" % (t[:4], t[4:6], t[6:8])

        out = pd.DataFrame()
        _ex = (
            _cal["exchange"].astype(str).str.strip().replace(
                {"": "SSE", "None": "SSE", "nan": "SSE", "NaN": "SSE"}
            )
            if "exchange" in _cal.columns
            else pd.Series(["SSE"] * len(_cal), dtype="object")
        )
        out["exchange"] = _ex.values
        out["trade_date"] = _cal["_d8"].map(_fmt8)
        out["is_open"] = (
            pd.to_numeric(_cal["is_open"], errors="coerce").fillna(0).astype("int64") == 1
        ).values
        out = out.reset_index(drop=True)

        _open_dates = out["trade_date"][out["is_open"]].tolist()
        if not _open_dates:
            status_callback("! trade_cal 窗口内无开市日，跳过")
            return pd.DataFrame()

        # 【V30.2】下一开市日从「含未来的窗口」推导，
        # 这样最后一个已入库开市日也能拿到真实的 next_trade_date（今天休市时尤其重要）。
        _is_open_full = (
            pd.to_numeric(_cal_full["is_open"], errors="coerce").fillna(0).astype("int64") == 1
        )
        _open_dates_full = [_fmt8(_d8) for _d8, _op in
                            zip(_cal_full["_d8"].tolist(), _is_open_full.tolist()) if _op]

        _pre_map = {}
        if "pretrade_date" in _cal.columns:
            _pre_raw = (
                _cal["pretrade_date"].astype(str)
                .str.replace(r"[^0-9]", "", regex=True).str[:8].tolist()
            )
            for _d, _p in zip(_cal["_d8"].tolist(), _pre_raw):
                if len(_p) == 8:
                    _pre_map[_d] = _fmt8(_p)
        _next_map = {}
        for _i in range(len(_open_dates_full) - 1):
            _next_map[_open_dates_full[_i]] = _open_dates_full[_i + 1]

        _key8 = out["trade_date"].str.replace("-", "", regex=False)
        _pre_final = _key8.map(_pre_map).fillna("")
        _pre_final = _pre_final.where(out["is_open"], "")
        _nxt_final = out["trade_date"].map(_next_map).fillna("")
        _nxt_final = _nxt_final.where(out["is_open"], "")
        out["pretrade_date"] = _pre_final
        out["next_trade_date"] = _nxt_final

        _dt = pd.to_datetime(out["trade_date"], errors="coerce")
        _iso = _dt.dt.isocalendar()
        out["week_no"] = _iso["week"].astype("Int64")
        out["month_no"] = _dt.dt.month.astype("Int64")
        out["quarter_no"] = _dt.dt.quarter.astype("Int64")
        out["year_no"] = _dt.dt.year.astype("Int64")
        out["updated_at"] = pd.Timestamp.now()
        out = out[[
            "exchange", "trade_date", "is_open", "pretrade_date", "next_trade_date",
            "week_no", "month_no", "quarter_no", "year_no", "updated_at",
        ]]
        ensure_v26_tables()
        # 【V30-修复3】必须 replace：主键是 (exchange, trade_date)，首版错误实现
        # 写入过 exchange='20250516' 这类脏行，append/upsert 无法覆盖它们，
        # 会出现「脏行 + 正确行」并存（实测 1844 行）。
        # 日历是窗口全覆盖的维表，全量重写语义正确，不存在增量合并需求。
        save_df_to_sql(out, "dim_trade_calendar", if_exists="replace")
        status_callback("[OK] 交易日历入库: %d 天（开市 %d / 休市 %d, %s ~ %s)" % (
            len(out), int(out["is_open"].sum()), int((~out["is_open"]).sum()),
            out["trade_date"].iloc[0], out["trade_date"].iloc[-1],
        ))
        return out
    except Exception as e:
        logging.warning("sync_trade_calendar 失败: %s", e, exc_info=True)
        status_callback("! 交易日历同步异常（已忽略，不影响主链）: %s" % e)
        return pd.DataFrame()


def sync_index_valuation_recent(years: int = 3, status_callback=print) -> pd.DataFrame:
    """同步主要指数的 daily_basic 估值（pe/pe_ttm/pb/total_mv）近 N 年。"""
    if _get_pro() is None:
        raise_data_fetch_critical("sync_index_valuation_recent：Tushare 未初始化（pro is None）")
    try:
        ensure_v26_tables()
        end8 = _now_bj_naive().strftime("%Y%m%d")
        start8 = (_now_bj_naive() - timedelta(days=max(1, int(years)) * 370)).strftime("%Y%m%d")
        all_df = []
        for ts_code, name in KEY_INDEX_CODES:
            try:
                df = retry_api(_get_pro().index_dailybasic)(
                    ts_code=ts_code,
                    start_date=start8, end_date=end8,
                    fields="ts_code,trade_date,pe,pe_ttm,pb,total_mv,float_mv",
                )
                if df is None or df.empty:
                    status_callback(f"! 指数 {name}({ts_code}) 无数据，跳过")
                    continue
                df["name"] = name
                df["trade_date"] = df["trade_date"].astype(str)
                all_df.append(df)
                status_callback(f"[OK] 指数 {name}({ts_code}) 拉取 {len(df)} 条")
            except DataFetchSkippableError as e:
                status_callback(f"! 指数 {name}({ts_code}) 业务级错误（无 HiThink 替代），跳过: {e}")
            except Exception as e:
                status_callback(f"! 指数 {name}({ts_code}) 拉取失败: {e}")
        if not all_df:
            return pd.DataFrame()
        out = pd.concat(all_df, ignore_index=True)
        for col in ("pe", "pe_ttm", "pb", "total_mv", "float_mv"):
            if col in out.columns:
                out[col] = pd.to_numeric(out[col], errors="coerce")
        for col in ("pe", "pe_ttm", "pb"):
            if col in out.columns:
                _mask = (out[col] < 0) | (out[col] > 1000)
                out.loc[_mask, col] = np.nan

        out = _compute_index_valuation_pcts(out, lookback_days=720)

        ensure_v26_tables()
        try:
            save_df_to_sql(out, "dim_index_valuation")
            status_callback(f"[OK] 大盘估值入库: {len(out)} 行 ({len(KEY_INDEX_CODES)} 个指数, 含分位)")
        except Exception as e:
            status_callback(f"! 大盘估值入库失败: {e}")
            logging.exception(e)
        return out
    except Exception as e:
        logging.warning(f"sync_index_valuation_recent 失败: {e}", exc_info=True)
        return pd.DataFrame()


def _compute_index_valuation_pcts(df: pd.DataFrame, lookback_days: int = 720) -> pd.DataFrame:
    """为 dim_index_valuation 数据预计算 pe_ttm_pct_3y / pb_pct_3y 分位（0~1，越高越贵）。"""
    if df is None or df.empty or "ts_code" not in df.columns:
        return df
    out = df.copy()
    if "pe_ttm_pct_3y" not in out.columns:
        out["pe_ttm_pct_3y"] = np.nan
    if "pb_pct_3y" not in out.columns:
        out["pb_pct_3y"] = np.nan
    try:
        for code, group in out.groupby("ts_code"):
            g = group.sort_values("trade_date", ascending=True).reset_index(drop=True)
            pe_series = pd.to_numeric(g["pe_ttm"], errors="coerce")
            pb_series = pd.to_numeric(g["pb"], errors="coerce")
            n = len(g)
            pe_pct = np.full(n, np.nan)
            pb_pct = np.full(n, np.nan)
            for i in range(n):
                start = max(0, i - lookback_days + 1)
                window = pe_series.iloc[start:i + 1].dropna()
                if len(window) >= 5:
                    cur = pe_series.iloc[i]
                    if pd.notna(cur) and cur > 0:
                        lower = (window < cur).sum()
                        total = len(window)
                        pe_pct[i] = lower / max(total - 1, 1)
                window_pb = pb_series.iloc[start:i + 1].dropna()
                if len(window_pb) >= 5:
                    cur = pb_series.iloc[i]
                    if pd.notna(cur) and cur > 0:
                        lower = (window_pb < cur).sum()
                        total = len(window_pb)
                        pb_pct[i] = lower / max(total - 1, 1)
            idxs = g["trade_date"].tolist()
            for i, td in enumerate(idxs):
                mask = (out["ts_code"] == code) & (out["trade_date"] == td)
                if pe_pct[i] is not None and not np.isnan(pe_pct[i]):
                    out.loc[mask, "pe_ttm_pct_3y"] = pe_pct[i]
                if pb_pct[i] is not None and not np.isnan(pb_pct[i]):
                    out.loc[mask, "pb_pct_3y"] = pb_pct[i]
        return out
    except Exception as e:
        logging.debug(f"_compute_index_valuation_pcts 异常: {e}")
        return df


def sync_concept_tags_recent(status_callback=print) -> int:
    """题材标签同步：用 stock_basic.industry 字段作为单一题材标签。"""
    if _get_pro() is None:
        raise_data_fetch_critical("sync_concept_tags_recent：Tushare 未初始化（pro is None）")
    try:
        ensure_v26_tables()
        try:
            df = retry_api(_get_pro().stock_basic)(exchange="", list_status="L", fields="ts_code,industry,name")
        except DataFetchSkippableError as e:
            logging.warning("sync_concept_tags_recent：stock_basic 业务级错误（无 HiThink 替代），跳过: %s", e)
            status_callback("! stock_basic 业务级错误，跳过概念标签同步")
            return 0
        if df is None or df.empty:
            status_callback("! stock_basic 返回空")
            return 0
        df["concept_tags_json"] = df["industry"].apply(
            lambda x: _json_mod.dumps([str(x).strip()], ensure_ascii=False) if pd.notna(x) and str(x).strip() else "[]"
        )
        keep_cols = ["ts_code", "concept_tags_json"]
        out = df[keep_cols].copy()
        out["ts_code"] = out["ts_code"].astype(str).str.strip()
        try:
            save_df_to_sql(out, "dim_security")
            status_callback(f"[OK] 概念标签入库: {len(out)} 行 (用 industry 包装)")
        except Exception as e:
            status_callback(f"! 概念标签入库失败: {e}")
            logging.exception(e)
            return 0
        return len(out)
    except Exception as e:
        logging.warning(f"sync_concept_tags_recent 失败: {e}", exc_info=True)
        return 0


def sync_financial_reports_recent(years: int = 3, status_callback=print) -> pd.DataFrame:
    """独立同步近 N 年财报增强表；重下数据库后可先跑此函数补齐 DeepSeek 财报字段。"""
    if _get_pro() is None:
        raise_data_fetch_critical("sync_financial_reports_recent：Tushare 未初始化（pro is None）")
    try:
        ensure_v26_tables()
        codes = []
        try:
            if table_exists("daily_data"):
                con = get_read_conn_singleton(max_wait_sec=30.0)
                if con is not None:
                    dfc = con.execute("SELECT DISTINCT ts_code FROM daily_data").fetchdf()
                    codes = dfc["ts_code"].astype(str).tolist() if dfc is not None and not dfc.empty else []
        except Exception:
            codes = []
        if not codes:
            try:
                dfb = retry_api(_get_pro().stock_basic)(exchange="", list_status="L", fields="ts_code")
                codes = dfb["ts_code"].astype(str).tolist() if dfb is not None and not dfb.empty else []
            except DataFetchSkippableError as e:
                logging.warning("sync_financial_reports_recent：stock_basic 业务级错误，无法获取全市场股票列表: %s", e)
            except Exception:
                codes = []
        end8 = _now_bj_naive().strftime("%Y%m%d")
        start8 = (_now_bj_naive() - timedelta(days=max(1, int(years)) * 370)).strftime("%Y%m%d")
        return _fetch_financial_report_snapshot(codes, start8, end8, status_callback=status_callback)
    except Exception as e:
        logging.warning("sync_financial_reports_recent 失败: %s", e, exc_info=True)
        return pd.DataFrame()
