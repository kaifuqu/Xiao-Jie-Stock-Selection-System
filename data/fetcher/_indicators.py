# -*- coding: utf-8 -*-
"""
data/fetcher/_indicators.py
原 data/data_fetcher.py L2089-L2523（V26.88 拆分）

【职责】
- 单日生肉提取（fetch_raw_day_data, partial-fail 隔离 9 接口）
- 指标补全 + 59 列强对齐（calc_indicators_in_memory, 资金共振/记忆/MACD/RSI/KDJ/Bollinger/CCI/ATR/均线/量比）

【公开 API】（2 个核心）
- fetch_raw_day_data(date_str)
- calc_indicators_in_memory(df)

【跨文件依赖】（顶层模块级 import 解决）
- _client.py: pro / retry_api / fetch_chunked / fetch_prefer_trade_date / _api_trade_date_str / _trade_date_for_sql / _normalize_ts_code_val / _normalize_ts_code_series / _existing_ts_codes_for_trade_date / DataFetchCriticalError / DataFetchSkippableError / ALL_55_COLS / _BJ_TZ
- _hithink_fallback.py: _attach_limit_list_features / _attach_kpl_features / _attach_resume_features
- _raw_day_data.py: _fetch_daily_basic_for_date / _map_forecast_type
- _health_record.py: CRITICAL_FETCH / _record_download_health
- _sync_entry.py: _consecutive_empty_alert（lazy 延迟 import, 防止循环依赖）
- data.capital_resonance_features: compute_capital_resonance_score
- data.fund_memory_score: compute_fund_memory_score
- _mv_gate.py: apply_mv_gate（120 亿入库底线，全项目唯一收口点）
"""
import logging
from typing import Any, Callable, Dict

import numpy as np
import pandas as pd

from data.capital_resonance_features import compute_capital_resonance_score
from data.fund_memory_score import compute_fund_memory_score

# ==================== 跨文件依赖（来自 _client.py） ====================
from data.fetcher._client import (
    ALL_55_COLS,
    DataFetchCriticalError,
    DataFetchSkippableError,
    _api_trade_date_str,
    _ensure_pro_initialized as _get_pro,
    _existing_ts_codes_for_trade_date,
    _normalize_ts_code_series,
    _trade_date_for_sql,
    fetch_chunked,
    fetch_prefer_trade_date,
    retry_api,
)

# ==================== 跨文件依赖（_hithink_fallback.py） ====================
from data.fetcher._hithink_fallback import (
    _attach_kpl_features,
    _attach_limit_list_features,
    _attach_resume_features,
)

# ==================== 跨文件依赖（_raw_day_data.py） ====================
from data.fetcher._raw_day_data import (
    _fetch_daily_basic_for_date,
    _map_forecast_type,
)

# ==================== 跨文件依赖（_health_record.py） ====================
from data.fetcher._health_record import (
    CRITICAL_FETCH,
    _record_download_health,
    assess_frame_quality,
)
# ==================== 跨文件依赖（_mv_gate.py） ====================
from data.fetcher._mv_gate import apply_mv_gate

logging.basicConfig(level=logging.INFO, format='%(asctime)s [数据管道] %(message)s')


def fetch_raw_day_data(date_str):
    """【V26.88+10-1 ST-DL-N2】partial-fail 隔离：单接口失败不再让整日生肉为 0。"""
    if _get_pro() is None:
        raise DataFetchCriticalError("fetch_raw_day_data：Tushare 未初始化")

    td = _api_trade_date_str(date_str)

    fetch_results: Dict[str, Any] = {}
    fetch_errors: Dict[str, str] = {}

    def _safe_fetch(name: str, fn: Callable, *args, **kw) -> pd.DataFrame:
        try:
            df = fn(*args, **kw)
            if df is None:
                return pd.DataFrame()
            return df
        except DataFetchSkippableError as e:
            logging.warning("【%s】业务级错误（无 HiThink 替代），跳过: %s", name, e)
            fetch_errors[name] = f"skippable: {e}"
            return pd.DataFrame()
        except DataFetchCriticalError:
            raise
        except Exception as e:
            logging.warning("【%s】接口失败（partial-fail 隔离），跳过: %s", name, e, exc_info=False)
            fetch_errors[name] = str(e)[:200]
            return pd.DataFrame()

    try:
        df_basic = _fetch_daily_basic_for_date(td)
    except DataFetchSkippableError as e:
        logging.warning("【daily_basic】业务级错误（无 HiThink 替代），跳过本日: %s", e)
        return pd.DataFrame()
    if df_basic.empty:
        return pd.DataFrame()
    df_basic = df_basic.rename(columns={'volume_ratio': 'vol_ratio'})
    fetch_results["daily_basic"] = df_basic

    df_basic['ts_code'] = _normalize_ts_code_series(df_basic['ts_code'])
    for _mv_col in ('total_mv', 'circ_mv'):
        if _mv_col in df_basic.columns:
            df_basic[_mv_col] = pd.to_numeric(df_basic[_mv_col], errors='coerce')

    # 【2026-11-13 硬约束】120 亿入库底线，口径与防线统一收口到 _mv_gate.py。
    # 旧实现在过滤结果为空时会「放宽为保留原始候选集」并重取全市场后**不再过闸**，
    # 等于某日市值字段整列 NaN 就把 5000+ 只全量落库——直接违背硬约束。此处改为：
    # 过闸后为空就是空，当日按 failed 处理，绝不回退到原始候选集。
    # 同时不再传 p0_codes：用户明确「不管什么情况」，P0 自选股也不得绕过 120 亿门槛。
    n_mv_before = int(len(df_basic))
    df_basic = apply_mv_gate(df_basic, td=td)
    if df_basic is None or df_basic.empty:
        fetch_errors["mv_gate"] = f"all dropped by mv gate (input={n_mv_before})"
        return pd.DataFrame()

    codes = df_basic['ts_code'].unique().tolist()
    if not codes:
        return pd.DataFrame()

    already = _existing_ts_codes_for_trade_date(td)
    need_codes = [c for c in codes if str(c) not in already]
    if not need_codes:
        logging.info("【断点续传】%s 共 %s 只候选已在库，跳过重复下载", td, len(codes))
        return pd.DataFrame()
    if len(need_codes) < len(codes):
        logging.info(
            "【断点续传】%s 需补票 %s / %s 只，仅拉取缺失代码",
            td, len(need_codes), len(codes),
        )
    codes = need_codes
    df_basic = df_basic[df_basic['ts_code'].isin(codes)].copy()

    df_daily = _safe_fetch("daily", lambda: fetch_chunked(_get_pro().daily, codes, td, chunk_size=800))
    fetch_results["daily"] = df_daily
    # 【V30.16 2026-11-05 结构性修复】Tushare daily 已不再支持「多 ts_code + trade_date」组合查询。
    # 实测同一交易日：单票 trade_date 拉取 1 行、10 只逗号分隔 0 行、800 只 0 行，
    # 而纯 trade_date 全市场 5571 行。fetch_chunked 正是按 ts_code 分片 → 每片全空
    # → 整日「生肉为空」→ 新交易日永远补不进库（历史日期因断点续传「已齐」被跳过，
    # 所以这个缺陷长期被掩盖，只在需要拉新数据时爆发）。
    # 对策：分片结果为空或明显缺票时，回退按 trade_date 拉全市场，再按 need_codes 过滤。
    _n_need = len(codes)
    _need_fallback = df_daily.empty or len(df_daily) < max(1, int(_n_need * 0.9))
    if _need_fallback:
        logging.warning(
            "【daily】%s 按代码分片仅得 %s 行（需 %s 只），判定分片口径失效，回退按 trade_date 全市场拉取",
            td, 0 if df_daily is None else len(df_daily), _n_need,
        )
        df_daily = _safe_fetch(
            "daily_by_date", lambda: retry_api(_get_pro().daily)(trade_date=td)
        )
        fetch_results["daily_by_date"] = df_daily
        if df_daily is not None and not df_daily.empty:
            df_daily['ts_code'] = _normalize_ts_code_series(df_daily['ts_code'])
            try:
                df_daily = df_daily[df_daily['ts_code'].isin(codes)].copy()
            except Exception as _e_f:
                logging.warning("【daily】全市场回退后按 codes 过滤失败: %s", _e_f)
            logging.info("【daily】%s 全市场回退成功，过滤后 %s 行", td, len(df_daily))
    if df_daily.empty:
        return pd.DataFrame()
    if 'ts_code' in df_daily.columns:
        df_daily['ts_code'] = _normalize_ts_code_series(df_daily['ts_code'])
    if 'trade_date' not in df_daily.columns:
        df_daily['trade_date'] = td

    df_daily['trade_date'] = pd.to_datetime(df_daily['trade_date'].astype(str)).dt.strftime('%Y-%m-%d')
    df_basic['trade_date'] = _trade_date_for_sql(td)

    basic_keep = ['ts_code', 'trade_date', 'pe_ttm', 'pb', 'ps_ttm', 'dv_ratio', 'total_mv', 'circ_mv', 'turnover_rate_f', 'vol_ratio']
    basic_keep = [c for c in basic_keep if c in df_basic.columns]
    df_basic = df_basic[basic_keep].copy()
    df = pd.merge(df_daily, df_basic, on=['ts_code', 'trade_date'], how='left')

    _dt_merge = _trade_date_for_sql(td)

    adj_df = _safe_fetch("adj_factor", lambda: retry_api(_get_pro().adj_factor)(trade_date=td))
    fetch_results["adj_factor"] = adj_df
    if not adj_df.empty:
        if 'ts_code' in adj_df.columns:
            adj_df['ts_code'] = _normalize_ts_code_series(adj_df['ts_code'])
        adj_df['trade_date'] = _dt_merge
        adj_df = adj_df[adj_df['ts_code'].isin(codes)].drop_duplicates('ts_code')[['ts_code', 'adj_factor']]
        adj_df['trade_date'] = _dt_merge
        df = pd.merge(df, adj_df, on=['ts_code', 'trade_date'], how='left')

    # 【2026-11-19 结构性修复】cyq_perf（筹码分布）是辅助维度：Tushare 盘后回补常有 T+1 延迟
    # （典型报错「指定数据不存在」）。原实现与核心接口同级 critical → 重试 4 次失败即整日同步失败，
    # 2026-11-18 晚间链（daily 全市场 1326 行已拉通）因此整日报废、连锁跳过 P1/P5。
    # 降级为：失败 → 当日筹码列写 NULL（与 margin_detail 同一哲学：缺数据 ≠ 同步失败）；
    # daily / daily_basic / adj_factor 等核心接口的 critical 语义保持不变。
    try:
        cyq_df = _safe_fetch("cyq_perf", lambda: fetch_prefer_trade_date(_get_pro().cyq_perf, codes, td, chunk_size=500))
    except Exception as _e_cyq:
        logging.warning("【cyq_perf】%s 获取失败（辅助维度降级为 NULL，不阻塞整日同步）: %s", td, _e_cyq)
        cyq_df = pd.DataFrame()
    if cyq_df is None:
        cyq_df = pd.DataFrame()
    fetch_results["cyq_perf"] = cyq_df
    logging.info(f"获取cyq_perf数据: {len(cyq_df)}条")
    if not cyq_df.empty:
        if 'ts_code' in cyq_df.columns:
            cyq_df['ts_code'] = _normalize_ts_code_series(cyq_df['ts_code'])
        rename_map = {'cost_5pct': 'cost_5th', 'cost_50pct': 'cost_50th', 'cost_95pct': 'cost_95th', 'weight_avg': 'avg_cost'}
        cyq_df = cyq_df.rename(columns={k: v for k, v in rename_map.items() if k in cyq_df.columns}).drop_duplicates('ts_code')
        if {'cost_95th', 'cost_5th'}.issubset(set(cyq_df.columns)):
            # 【V30.5 2026-10-18】分母为 0（源数据缺列/全 0）时必须写 NaN → 入库为 NULL，
            # 原实现 np.where(..., 0.0) 会伪造一个「筹码集中度正好 0%」的真实值，
            # 让下游把「没有筹码数据」误判成「筹码极度分散」。
            _sum_c = cyq_df['cost_95th'] + cyq_df['cost_5th']
            cyq_df['cyq_concentration'] = np.divide(
                cyq_df['cost_95th'] - cyq_df['cost_5th'],
                _sum_c.where(_sum_c > 0),
            ) * 100.0
        keep = ['ts_code', 'cost_5th', 'cost_50th', 'cost_95th', 'avg_cost', 'winner_rate', 'cyq_concentration']
        keep = [c for c in keep if c in cyq_df.columns]
        cyq_df = cyq_df[keep].copy()
        cyq_df['trade_date'] = _dt_merge
        df = pd.merge(df, cyq_df, on=['ts_code', 'trade_date'], how='left')

    margin_df = _safe_fetch("margin_detail", lambda: fetch_prefer_trade_date(_get_pro().margin_detail, codes, td, chunk_size=500))
    fetch_results["margin_detail"] = margin_df
    if margin_df is None or margin_df.empty:
        logging.warning(
            "【margin_detail】%s 当日返回空表：Tushare 融资融券明细偶尔在交易日盘后未及时更新。"
            "属于数据源问题，不视为代码异常；下一轮 sync 会自然补齐。",
            td,
        )
        # 延迟 import 避免循环依赖（_consecutive_empty_alert 实际定义在 _sync_entry.py）
        from data.fetcher._sync_entry import _consecutive_empty_alert
        _consecutive_empty_alert(
            "margin_detail",
            td,
            threshold=3,
            explain=(
                "Tushare 融资融券明细盘后未就绪或 API 异常。"
                "本系统不因此阻断其它管道，但连续多日空表会阻塞 P2/P3 融资标签。"
            ),
        )
    else:
        logging.info(f"获取margin_detail数据: {len(margin_df)}条")
        from data.fetcher._sync_entry import _consecutive_empty_alert
        _consecutive_empty_alert("margin_detail", td, threshold=3, hit=True)
    if not margin_df.empty and {'rzmre', 'rzche'}.issubset(set(margin_df.columns)):
        if 'ts_code' in margin_df.columns:
            margin_df['ts_code'] = _normalize_ts_code_series(margin_df['ts_code'])
        margin_df = margin_df.drop_duplicates('ts_code')
        margin_df['rz_net_buy'] = margin_df['rzmre'] - margin_df['rzche']
        margin_df = margin_df[['ts_code', 'rz_net_buy', 'rzmre']].copy()
        margin_df['trade_date'] = _dt_merge
        df = pd.merge(df, margin_df, on=['ts_code', 'trade_date'], how='left')

    mf_df = _safe_fetch("moneyflow", lambda: fetch_chunked(_get_pro().moneyflow, codes, td, chunk_size=800))
    fetch_results["moneyflow"] = mf_df
    if not mf_df.empty and {'buy_elg_amount', 'sell_elg_amount', 'buy_lg_amount', 'sell_lg_amount'}.issubset(set(mf_df.columns)):
        if 'ts_code' in mf_df.columns:
            mf_df['ts_code'] = _normalize_ts_code_series(mf_df['ts_code'])
        mf_df = mf_df.drop_duplicates('ts_code')
        mf_df['net_elg_amount'] = (mf_df['buy_elg_amount'] - mf_df['sell_elg_amount']) * 10000.0
        mf_df['net_main_amount'] = ((mf_df['buy_elg_amount'] + mf_df['buy_lg_amount']) - (mf_df['sell_elg_amount'] + mf_df['sell_lg_amount'])) * 10000.0
        mf_df = mf_df[['ts_code', 'net_elg_amount', 'net_main_amount']].copy()
        mf_df['trade_date'] = _dt_merge
        df = pd.merge(df, mf_df, on=['ts_code', 'trade_date'], how='left')

    inst_df = _safe_fetch("top_inst", lambda: retry_api(_get_pro().top_inst)(trade_date=td))
    fetch_results["top_inst"] = inst_df
    if not inst_df.empty and 'net_buy' in inst_df.columns:
        if 'ts_code' in inst_df.columns:
            inst_df['ts_code'] = _normalize_ts_code_series(inst_df['ts_code'])
        inst_df['inst_net_buy'] = inst_df['net_buy'] * 10000.0
        inst_df = inst_df.groupby('ts_code', as_index=False)['inst_net_buy'].sum()
        inst_df['trade_date'] = _dt_merge
        inst_df = inst_df[inst_df['ts_code'].isin(codes)]
        df = pd.merge(df, inst_df, on=['ts_code', 'trade_date'], how='left')

    # 【2026-11-19】limit_list_d（涨停/跌停/连板列表）属市场状态辅助项：缺一日只丢当日
    # 涨停标记列（NULL，三态质量账本会记录 partial-fail），不应否决整日同步。
    # 原「重试耗尽 → 向上抛 critical」会让代理失联窗口把整日打成失败
    # （2026-11-18 两次补数均被此接口卡死），现降级为 partial-fail 隔离（与 kpl/resume 同哲学）。
    try:
        df = _attach_limit_list_features(df, codes, td, _dt_merge)
        fetch_results["limit_list"] = pd.DataFrame({"att": [1]})
    except Exception as _le:
        logging.warning("【limit_list】获取/合并失败（辅助维度 partial-fail 隔离，已跳过）: %s", _le)
        fetch_errors["limit_list"] = str(_le)[:200]

    fc_df = _safe_fetch("forecast", lambda: retry_api(_get_pro().forecast)(ann_date=td))
    fetch_results["forecast"] = fc_df
    if not fc_df.empty and 'type' in fc_df.columns:
        if 'ts_code' in fc_df.columns:
            fc_df['ts_code'] = _normalize_ts_code_series(fc_df['ts_code'])
        fc_df['forecast_type'] = fc_df['type'].apply(_map_forecast_type)
        fc_df = fc_df[['ts_code', 'forecast_type']].drop_duplicates('ts_code').copy()
        fc_df['trade_date'] = _dt_merge
        fc_df = fc_df[fc_df['ts_code'].isin(codes)]
        df = pd.merge(df, fc_df, on=['ts_code', 'trade_date'], how='left')

    try:
        df = _attach_kpl_features(df, codes, td, _dt_merge)
        fetch_results["kpl_list"] = pd.DataFrame({"att": [1]})
    except DataFetchCriticalError:
        raise
    except Exception as _ke:
        logging.warning("【kpl_list】合并异常（partial-fail 隔离，已跳过）: %s", _ke)
        fetch_errors["kpl_list"] = str(_ke)[:200]

    try:
        df = _attach_resume_features(df, codes, td, _dt_merge)
        fetch_results["resume"] = pd.DataFrame({"att": [1]})
    except DataFetchCriticalError:
        raise
    except Exception as _re:
        logging.warning("【resume】合并异常（partial-fail 隔离，已跳过）: %s", _re)
        fetch_errors["resume"] = str(_re)[:200]

    if fetch_errors:
        non_critical_fails = {k: v for k, v in fetch_errors.items() if k not in CRITICAL_FETCH}
        if non_critical_fails:
            logging.warning(
                "fetch_raw_day_data(%s)：%d 个非关键接口失败（partial-fail 隔离，已用空表替代）: %s",
                td, len(non_critical_fails), list(non_critical_fails.keys()),
            )

    # 【2026-11-13】三态判定必须在任何「缺失填 0」之前算：一旦填过 0，
    # 整组为 NULL 与「真实为 0」就无法区分了。
    try:
        _quality = assess_frame_quality(td, df, fetch_errors)
    except Exception as _q_exc:
        logging.debug("三态质量判定失败（非阻塞）: %s", _q_exc)
        _quality = None
    if _quality and _quality.get("status") != "ok":
        logging.warning(
            "fetch_raw_day_data(%s)：数据质量 %s —— %s",
            td, _quality.get("status"), "；".join(_quality.get("reasons") or [])[:500],
        )

    try:
        _record_download_health(td, fetch_results, fetch_errors, quality=_quality)
    except Exception as _dh_exc:
        logging.debug("下载健康账本落盘失败（非阻塞）: %s", _dh_exc)

    df['trade_date'] = pd.to_datetime(df['trade_date'].astype(str)).dt.strftime('%Y-%m-%d')
    return df.drop_duplicates(subset=['ts_code', 'trade_date'])


# ==================== 指标补全与 59 列强对齐 ====================
# 【V30.5 2026-10-18 P0】允许「缺失时填 0」的列白名单。
#
# 判定标准：这些列由 calc_indicators_in_memory 自身用历史窗口算出，
#           当某行是序列首行、或分母 / 窗口不足时，业务含义就是 0 或中性值，
#           填 0 不会伪造「本来有值但丢了」的信息。
#
# 反之，下列列**必须**在缺失时保留 NULL，绝不能填 0：
#   行情原始：    open/high/low/close/pre_close/pct_chg/vol/amount
#   估值（daily_basic）： turnover_rate_f/vol_ratio/pe_ttm/pb/ps_ttm/dv_ratio/total_mv/circ_mv
#   复权（adj_factor）：  adj_factor                <- 填 0 会直接破坏前复权口径
#   资金流：       net_elg_amount/net_main_amount/inst_net_buy/rz_net_buy/rzmre
#   筹码（cyq_perf）： cost_5th/cost_50th/cost_95th/avg_cost/winner_rate/cyq_concentration
#   情绪：         nineturn_signal/limit_times/strth/forecast_type
_NEUTRAL_FILL_DERIVED_COLS = (
    "ma5", "ma10", "ma20", "ma60", "ma120", "ma250",
    "vol_ma5", "vol_ma10", "vol_ma20",
    "ma20_slope_5", "high_20", "low_60",
    "macd", "macd_signal", "macd_hist", "rsi_14", "kdj_k", "kdj_d",
    "boll_upper", "boll_lower", "cci", "bias_20", "atr_pct",
    "capital_resonance_score", "fund_memory_score",
)


def calc_indicators_in_memory(df):
    if df is None or df.empty:
        final_cols = ['ts_code', 'trade_date'] + ALL_55_COLS
        return pd.DataFrame(columns=final_cols)

    df = df.copy()
    if 'trade_date' in df.columns:
        df['trade_date'] = pd.to_datetime(df['trade_date'])
    df = df.sort_values(['ts_code', 'trade_date'])

    if 'rzmre' not in df.columns:
        df['rzmre'] = 0.0
    else:
        df['rzmre'] = pd.to_numeric(df['rzmre'], errors='coerce').fillna(0.0)

    # 资金共振
    crs_series = compute_capital_resonance_score(df)
    if not isinstance(crs_series, pd.Series):
        crs_series = pd.Series([crs_series] * len(df), index=df.index)
    else:
        crs_series = crs_series.reindex(df.index)
    df['capital_resonance_score'] = pd.to_numeric(crs_series, errors='coerce').fillna(0.0).astype('float64')

    for c in ['open', 'high', 'low', 'close', 'pre_close', 'vol']:
        if c not in df.columns:
            df[c] = 0.0

    for n in [5, 10, 20, 60, 120, 250]:
        df[f'ma{n}'] = df.groupby('ts_code')['close'].transform(lambda s: s.rolling(n, min_periods=1).mean())

    df['vol_ma5'] = df.groupby('ts_code')['vol'].transform(lambda s: s.rolling(5, min_periods=1).mean())
    df['vol_ma10'] = df.groupby('ts_code')['vol'].transform(lambda s: s.rolling(10, min_periods=1).mean())
    df['vol_ma20'] = df.groupby('ts_code')['vol'].transform(lambda s: s.rolling(20, min_periods=1).mean())

    df['_vol_ma_max'] = df[['vol_ma5', 'vol_ma20']].max(axis=1)
    df['vol_spike_ratio'] = np.where(df['_vol_ma_max'] > 0, df['vol'] / df['_vol_ma_max'], 0.0)
    df['vol_spike_ratio'] = pd.to_numeric(df['vol_spike_ratio'], errors='coerce').fillna(0.0)
    df.drop(columns=['_vol_ma_max'], inplace=True, errors='ignore')

    # 资金活跃度记忆
    cam_series = compute_fund_memory_score(df)
    if not isinstance(cam_series, pd.Series):
        cam_series = pd.Series([cam_series] * len(df), index=df.index)
    else:
        cam_series = cam_series.reindex(df.index)
    df["fund_memory_score"] = pd.to_numeric(cam_series, errors="coerce").fillna(0.0).astype("float64")

    ma20_prev5 = df.groupby('ts_code')['ma20'].shift(5)
    df['ma20_slope_5'] = np.where(ma20_prev5 > 0, (df['ma20'] - ma20_prev5) / ma20_prev5 * 100.0, 0.0)
    df['high_20'] = df.groupby('ts_code')['high'].transform(lambda s: s.rolling(20, min_periods=1).max())
    df['low_60'] = df.groupby('ts_code')['low'].transform(lambda s: s.rolling(60, min_periods=1).min())
    df['bias_20'] = np.where(df['ma20'] > 0, (df['close'] - df['ma20']) / df['ma20'] * 100.0, 0.0)

    if 'pct_chg' not in df.columns:
        df['pct_chg'] = np.where(df['pre_close'] > 0, (df['close'] - df['pre_close']) / df['pre_close'] * 100.0, 0.0)

    def _calc_group_ind(g: pd.DataFrame) -> pd.DataFrame:
        g = g.sort_values("trade_date").copy()
        close = g['close'].astype(float)
        high = g['high'].astype(float)
        low = g['low'].astype(float)
        pre_close = g['pre_close'].astype(float)

        ema12 = close.ewm(span=12, adjust=False).mean()
        ema26 = close.ewm(span=26, adjust=False).mean()
        dif = ema12 - ema26
        dea = dif.ewm(span=9, adjust=False).mean()
        hist = dif - dea
        g['macd'] = dif
        g['macd_signal'] = dea
        g['macd_hist'] = hist

        delta = close.diff()
        gain = delta.clip(lower=0.0)
        loss = -delta.clip(upper=0.0)
        avg_gain = gain.ewm(alpha=1/14, adjust=False, min_periods=14).mean()
        avg_loss = loss.ewm(alpha=1/14, adjust=False, min_periods=14).mean()
        rs = avg_gain / avg_loss.replace(0, np.nan)
        g['rsi_14'] = (100 - (100 / (1 + rs))).fillna(50.0)

        llv = low.rolling(9, min_periods=1).min()
        hhv = high.rolling(9, min_periods=1).max()
        rsv = np.where((hhv - llv) > 0, (close - llv) / (hhv - llv) * 100, 50.0)
        k = pd.Series(rsv, index=g.index).ewm(alpha=1/3, adjust=False).mean()
        d = k.ewm(alpha=1/3, adjust=False).mean()
        g['kdj_k'] = k
        g['kdj_d'] = d

        mid = close.rolling(20, min_periods=1).mean()
        std = close.rolling(20, min_periods=1).std(ddof=0).fillna(0.0)
        g['boll_upper'] = mid + 2 * std
        g['boll_lower'] = mid - 2 * std

        tp = (high + low + close) / 3.0
        tp_ma = tp.rolling(14, min_periods=1).mean()
        md = (tp - tp_ma).abs().rolling(14, min_periods=1).mean()
        g['cci'] = np.where(md > 0, (tp - tp_ma) / (0.015 * md), 0.0)

        tr1 = high - low
        tr2 = (high - pre_close).abs()
        tr3 = (low - pre_close).abs()
        tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
        atr14 = tr.ewm(alpha=1/14, adjust=False, min_periods=14).mean()
        g['atr_pct'] = np.where(close > 0, atr14 / close * 100.0, 0.0)
        return g

    _chunks = []
    for _code, _g in df.groupby("ts_code", sort=False):
        _g = _g.copy()
        _g["ts_code"] = str(_code)
        _chunks.append(_calc_group_ind(_g))
    if not _chunks:
        final_cols = ["ts_code", "trade_date"] + ALL_55_COLS
        return pd.DataFrame(columns=final_cols)
    df = pd.concat(_chunks, ignore_index=True)

    if 'nineturn_signal' not in df.columns:
        df['nineturn_signal'] = 0.0

    final_cols = ['ts_code', 'trade_date'] + ALL_55_COLS
    df = df.reindex(columns=final_cols)
    if "ts_code" in df.columns:
        df["ts_code"] = df["ts_code"].astype(str).str.strip()
        df = df[df["ts_code"].notna() & (df["ts_code"] != "") & (df["ts_code"].str.lower() != "nan")]
    if "trade_date" in df.columns:
        td_local = pd.to_datetime(df["trade_date"], errors="coerce")
        keep = td_local.notna()
        df = df.loc[keep].copy()
        df["trade_date"] = td_local.loc[keep].dt.strftime("%Y-%m-%d")
    # 【V30.5 2026-10-18 P0】禁止再对 ALL_55_COLS 做全列 fillna(0.0)。
    #
    # 历史事故：df.reindex(columns=['ts_code','trade_date'] + ALL_55_COLS) 会把
    # 「输入 DataFrame 里根本不存在的列」补成 NaN，一旦紧接着 fillna(0.0)，
    # 调用方只要少 SELECT 几列，就会把 daily_basic / adj_factor 提供的
    # total_mv / adj_factor / pe_ttm / pb / ps_ttm / dv_ratio 整体写成 0。
    # 实测事故：2026-10-18 一次性回填脚本只取了 25 列，事后全列 UPDATE 回 daily_data，
    # 导致 222,834 行 total_mv 与 adj_factor 全部变成 0（adj_factor=0 破坏前复权），
    # pe_ttm 195,744 行真值丢失。
    #
    # 现在的口径：
    #   1) 只有本函数自己算出来的派生列，才允许用 0 做中性填充（首行 / 分母为 0）；
    #   2) 其余源字段（行情 / 估值 / 复权 / 资金流 / 筹码 / 情绪）缺失一律保留 NULL；
    #   3) daily_data 的下游读法已把 NULL 与 0 都当「无数据」处理，不会因此退化。
    derived_num_cols = [c for c in _NEUTRAL_FILL_DERIVED_COLS if c in df.columns]
    if derived_num_cols:
        df[derived_num_cols] = df[derived_num_cols].fillna(0.0)
    # 源字段列：只做数值化，不做任何填充
    source_num_cols = [
        c for c in ALL_55_COLS
        if c in df.columns and c not in _NEUTRAL_FILL_DERIVED_COLS
    ]
    if source_num_cols:
        for _c in source_num_cols:
            df[_c] = pd.to_numeric(df[_c], errors="coerce")
    return df
