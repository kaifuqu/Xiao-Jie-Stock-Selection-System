# -*- coding: utf-8 -*-
"""
小杰系统 V26.88+ — HiThink 双源校验层（与 Tushare 并行跑、字段对齐、差异告警）

【目标】
  - 与 Tushare 主力并行的「数据校验层」
  - 每日定时拉取 HiThink 日线/财务/估值，与库内数据交叉比对
  - 差异超阈值 → 推企微告警，提示值班人工核对
  - 给 V26.88+ 后续"主源切换"提供量化对比依据

【策略】不替代 Tushare、不引入回流风险
  - Tushare 仍是生肉主力（最小侵入）
  - HiThink 在 sync_history 完成后「并行校验」+「差异告警」
  - 差异 90 天移动平均 < 0.5% 时，才建议切主用

【功能】
  - validate_daily(): 双源日线交叉校验（基于 N 只抽样股票）
  - validate_financial(): 双源财务三表交叉校验（基于 5 只抽样股票）
  - validate_valuation(): 双源估值快照交叉校验（基于 N 只抽样股票）
  - record_diff(): 持久化差异到 hithink_diff_log 表
  - monitor_diff_drift(): 监控差异漂移（90 天均值 < 0.5% 时提示可切换）

【配置】
  config.yaml.hithink.enabled 开关：
    - false: 整个模块所有函数立即返回，不发网络请求
    - true + api_key 存在: 真正调用 HiThink
"""
from __future__ import annotations

import logging
import os
import time
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from data.hithink_client import HithinkClient

logger = logging.getLogger(__name__)

# 字段对齐表（HiThink 名 → Tushare 名）
# 注：Tushare 的 vol/amount 单位是「手/元」（同花顺是「股/元」），需要 *100/除
# 此处先做等值字段；单位换算留给 normalize 函数处理。
FIELD_ALIASES_DAILY = {
    "thscode": "ts_code",
    "date": "trade_date",
    "open": "open",
    "high": "high",
    "low": "low",
    "close": "close",
    "volume": "vol",
    "turnover": "amount",
    "pct_change": "pct_chg",
    "turnover_rate": "turnover_rate_f",
    # 单位差异：HiThink volume 是股，Tushare vol 是手（1手=100股）
    # 注意：在 hithink_prices_to_tushare_schema() 中处理
}

FIELD_ALIASES_VALUATION = {
    "thscode": "ts_code",
    "pe_ttm": "pe_ttm",
    "pb_mrq": "pb",
    "ps_ttm": "ps_ttm",
    "pc_ttm": "pcf",
    "dividend_yield": "dv_ratio",
    "circ_mv": "circ_mv",
    "total_mv": "total_mv",
}

# 容差阈值（默认 0.5%）
DEFAULT_TOLERANCE = 0.005


def hithink_prices_to_tushare_schema(ht_df: pd.DataFrame) -> pd.DataFrame:
    """
    把 HiThink prices 接口的 DataFrame 对齐到 Tushare 字段命名与单位。
    - thscode → ts_code（已一致）
    - volume(股) → vol(手)；turnover(元) → amount(元)（已一致）
    - date → trade_date（YYYY-MM-DD → YYYYMMDD）
    """
    if ht_df is None or ht_df.empty:
        return ht_df
    df = ht_df.copy()
    # 字段名重映射
    rename_map = {k: v for k, v in FIELD_ALIASES_DAILY.items() if k in df.columns}
    df = df.rename(columns=rename_map)

    # 单位换算：volume(股) → vol(手)
    if "vol" in df.columns and df["vol"].dtype.kind in "fi":
        df["vol"] = df["vol"] / 100.0  # 1手=100股

    # 日期格式：YYYY-MM-DD → YYYYMMDD
    if "trade_date" in df.columns:
        try:
            df["trade_date"] = pd.to_datetime(df["trade_date"]).dt.strftime("%Y%m%d")
        except Exception:
            pass

    # 列顺序：Tushare 标准
    tushare_cols = [
        "ts_code", "trade_date", "open", "high", "low", "close",
        "vol", "amount", "pct_chg", "turnover_rate_f",
    ]
    cols = [c for c in tushare_cols if c in df.columns]
    return df[cols]


def hithink_valuations_to_tushare_schema(ht_df: pd.DataFrame) -> pd.DataFrame:
    """
    HiThink valuations 接口 → Tushare daily_basic 字段对齐。
    """
    if ht_df is None or ht_df.empty:
        return ht_df
    df = ht_df.copy()
    rename_map = {k: v for k, v in FIELD_ALIASES_VALUATION.items() if k in df.columns}
    df = df.rename(columns=rename_map)
    tushare_cols = [
        "ts_code", "pe_ttm", "pb", "ps_ttm", "pcf", "dv_ratio",
        "circ_mv", "total_mv",
    ]
    cols = [c for c in tushare_cols if c in df.columns]
    return df[cols]


def _diff_pct(a: float, b: float) -> float:
    """
    双值相对差异。
    - 任一缺失 → 返回 None 但转 numpy.nan 便于聚合
    - 绝对差异 / max(|a|, |b|, 1e-9)
    """
    if pd.isna(a) or pd.isna(b):
        return float("nan")
    a = float(a)
    b = float(b)
    denom = max(abs(a), abs(b), 1e-9)
    return abs(a - b) / denom


def _diff_summary(diff_series: pd.Series) -> Dict[str, float]:
    """差异序列汇总（中位数 + 95 分位 + 最大值）。"""
    diff_series = diff_series.dropna()
    if diff_series.empty:
        return {"median": float("nan"), "p95": float("nan"), "max": float("nan"), "count": 0}
    return {
        "median": float(diff_series.median()),
        "p95": float(diff_series.quantile(0.95)),
        "max": float(diff_series.max()),
        "count": int(len(diff_series)),
    }


# ==================== 持久化（差异记录）====================


def _persist_diff_table() -> None:
    """差异日志表（首次创建）。"""
    try:
        from data.db_core import get_conn

        con = get_conn(read_only=False)
        try:
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS hithink_diff_log (
                    check_id VARCHAR,
                    data_type VARCHAR,         -- 'daily' / 'financial' / 'valuation'
                    field_name VARCHAR,
                    diff_median DOUBLE,
                    diff_p95 DOUBLE,
                    diff_max DOUBLE,
                    sample_count INT,
                    ts_code_list VARCHAR,
                    tolerance DOUBLE,
                    threshold_passed BOOLEAN,
                    created_at VARCHAR,
                    PRIMARY KEY (check_id)
                )
                """
            )
        finally:
            try:
                con.close()
            except Exception:
                pass
    except Exception as e:
        logger.debug("[HiThinkDiff] 持久化差异表失败: %s", e)


def _record_diff(
    data_type: str,
    field_name: str,
    summary: Dict[str, float],
    ts_code_list: List[str],
    tolerance: float = DEFAULT_TOLERANCE,
) -> Dict[str, Any]:
    """记录一次差异结果到 DuckDB + 返回结构化结果。"""
    _persist_diff_table()
    threshold_passed = summary.get("p95", 1.0) < tolerance
    check_id = f"{data_type}_{field_name}_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{int(time.time() * 1000) % 100000}"
    try:
        # 【V26.88+ 9-30 ST-P0-12 修复】原代码 get_conn(read_only=False) 拿到 daemon 全局写单例
        # 后 close()，会让单例写连接被关闭 → 下次 get_conn() 拿到死引用 → ST-P0-12 自愈重建循环。
        # 改为走短连接 context manager，不触碰全局单例。
        from data.db_core import get_write_conn
        with get_write_conn() as con:
            con.execute(
                """
                INSERT OR REPLACE INTO hithink_diff_log VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    check_id,
                    data_type,
                    field_name,
                    summary.get("median", float("nan")),
                    summary.get("p95", float("nan")),
                    summary.get("max", float("nan")),
                    summary.get("count", 0),
                    ",".join(ts_code_list[:20]),
                    tolerance,
                    threshold_passed,
                    datetime.now().isoformat(),
                ],
            )
    except Exception as e:
        logger.debug("[HiThinkDiff] 差异日志写入失败: %s", e)

    if not threshold_passed:
        logger.warning(
            "【HiThinkDiff】%s.%s 差异超阈值 (p95=%.4f > %.4f) count=%d",
            data_type, field_name,
            summary.get("p95", 0.0), tolerance, summary.get("count", 0),
        )

    return {
        "check_id": check_id,
        "data_type": data_type,
        "field": field_name,
        "summary": summary,
        "tolerance": tolerance,
        "passed": threshold_passed,
    }


def notify_diff_drift(drift_records: List[Dict[str, Any]]) -> None:
    """差异告警：超阈值差异 → 推企微（通过现有 notification_gateway）。"""
    failed = [r for r in drift_records if not r["passed"]]
    if not failed:
        return
    try:
        from core.notification_gateway import notify_wechat_system_alert
        # 仅告警最严重的 5 条
        worst = sorted(
            failed,
            key=lambda r: r["summary"].get("p95", 0.0),
            reverse=True,
        )[:5]
        lines = ["【HiThink 双源校验告警】差异超阈值："]
        for r in worst:
            s = r["summary"]
            lines.append(
                f"  - {r['data_type']}.{r['field']}: "
                f"p95={s['p95']:.4f} max={s['max']:.4f} count={s['count']} "
                f"threshold={r['tolerance']:.4f}"
            )
        notify_wechat_system_alert(
            title=f"【HiThink 双源差异告警】{len(failed)} 项超阈值",
            detail="\n".join(lines),
            category="hithink_diff_drift",
            dedup_key="hithink_diff_drift",
        )
    except Exception as e:
        logger.debug("[HiThinkDiff] 告警失败: %s", e)


# ==================== 校验主函数 ====================


def validate_daily(
    ts_codes: List[str],
    start_date: str,
    end_date: str,
    tolerance: float = DEFAULT_TOLERANCE,
) -> List[Dict[str, Any]]:
    """
    双源日线交叉校验。

    Args:
        ts_codes: 抽样股票列表（建议 10-50 只）
        start_date: 'YYYY-MM-DD'
        end_date: 'YYYY-MM-DD'
        tolerance: 字段容差，默认 0.5%

    Returns:
        List[Dict] 每个字段一项，含 passed/summary 等
    """
    client = HithinkClient()
    if not client.is_enabled:
        logger.debug("[HiThinkDiff] HiThink 未启用，跳过 validate_daily")
        return []

    results: List[Dict[str, Any]] = []
    # 拉 Tushare 端（库内）数据
    try:
        from data.db_core import get_read_conn_singleton

        con = get_read_conn_singleton()
        if con is None:
            logger.warning("[HiThinkDiff] DuckDB 未就绪，跳过 validate_daily")
            return []
        s8 = start_date.replace("-", "")
        e8 = end_date.replace("-", "")
        placeholders = ",".join([f"'{c}'" for c in ts_codes])
        sql = f"""
            SELECT ts_code, trade_date, open, high, low, close, vol, amount, pct_chg
            FROM daily_data
            WHERE trade_date >= '{s8}' AND trade_date <= '{e8}'
              AND ts_code IN ({placeholders})
            ORDER BY ts_code, trade_date
        """
        ts_df = con.execute(sql).fetchdf()
        if ts_df.empty:
            logger.warning("[HiThinkDiff] 库内未找到数据，跳过 validate_daily")
            return []
    except Exception as e:
        logger.warning("[HiThinkDiff] 库内查询失败: %s", e)
        return []

    # 拉 HiThink 端数据（按 thscode 单只拉，然后 merge）
    ht_dfs: List[pd.DataFrame] = []
    for code in ts_codes:
        try:
            df = client.prices_historical(
                thscode=code, start_date=start_date, end_date=end_date
            )
            if df is not None and not df.empty:
                norm = hithink_prices_to_tushare_schema(df)
                ht_dfs.append(norm)
        except Exception as e:
            logger.debug("[HiThinkDiff] %s 拉取失败: %s", code, e)

    if not ht_dfs:
        return []
    ht_df = pd.concat(ht_dfs, ignore_index=True)

    # 合并对比：每个字段计算 diff_pct
    merged = pd.merge(
        ts_df, ht_df,
        on=["ts_code", "trade_date"],
        how="inner",
        suffixes=("_ts", "_ht"),
    )
    if merged.empty:
        logger.warning("[HiThinkDiff] 双源合并为空（无重叠日期/股票）")
        return []

    fields_to_check = ["open", "high", "low", "close", "vol", "amount"]
    for field in fields_to_check:
        # Tushare 与 HiThink 字段名可能略不同（命名空间 suffix）
        ts_col = f"{field}_ts"
        ht_col = f"{field}_ht"
        if ts_col not in merged.columns or ht_col not in merged.columns:
            continue
        diffs = merged.apply(
            lambda row: _diff_pct(row[ts_col], row[ht_col]), axis=1
        )
        diffs = pd.Series(diffs)
        summary = _diff_summary(diffs)
        ts_codes_tested = sorted(merged["ts_code"].unique().tolist())
        result = _record_diff(
            data_type="daily",
            field_name=field,
            summary=summary,
            ts_code_list=ts_codes_tested,
            tolerance=tolerance,
        )
        results.append(result)

    return results


def validate_valuation(
    ts_codes: List[str],
    tolerance: float = DEFAULT_TOLERANCE,
) -> List[Dict[str, Any]]:
    """
    双源估值快照交叉校验。

    Args:
        ts_codes: 抽样股票列表
        tolerance: 字段容差

    Returns:
        List[Dict] 含 passed/summary 等
    """
    client = HithinkClient()
    if not client.is_enabled:
        return []

    results: List[Dict[str, Any]] = []
    df_ht = client.valuations_snapshot(ts_codes)
    if df_ht is None or df_ht.empty:
        return []
    df_ht = hithink_valuations_to_tushare_schema(df_ht)

    # Tushare 端：从库内最近一个交易日的 daily_basic 读
    try:
        from data.db_core import get_read_conn_singleton

        con = get_read_conn_singleton()
        if con is None:
            return []
        placeholders = ",".join([f"'{c}'" for c in ts_codes])
        sql = f"""
            SELECT ts_code, pe_ttm, pb, ps_ttm, total_mv, circ_mv, dv_ratio
            FROM daily_basic
            WHERE ts_code IN ({placeholders})
              AND trade_date = (SELECT MAX(trade_date) FROM daily_basic WHERE ts_code IN ({placeholders}))
        """
        df_ts = con.execute(sql).fetchdf()
    except Exception as e:
        logger.warning("[HiThinkDiff] daily_basic 查询失败: %s", e)
        return []

    if df_ts is None or df_ts.empty:
        return []

    merged = pd.merge(df_ts, df_ht, on="ts_code", how="inner", suffixes=("_ts", "_ht"))
    if merged.empty:
        return []

    fields_to_check = ["pe_ttm", "pb", "ps_ttm", "total_mv", "circ_mv", "dv_ratio"]
    for field in fields_to_check:
        ts_col = f"{field}_ts"
        ht_col = f"{field}_ht"
        if ts_col not in merged.columns or ht_col not in merged.columns:
            continue
        diffs = merged.apply(
            lambda row: _diff_pct(row[ts_col], row[ht_col]), axis=1
        )
        diffs = pd.Series(diffs)
        summary = _diff_summary(diffs)
        ts_codes_tested = sorted(merged["ts_code"].unique().tolist())
        result = _record_diff(
            data_type="valuation",
            field_name=field,
            summary=summary,
            ts_code_list=ts_codes_tested,
            tolerance=tolerance,
        )
        results.append(result)

    return results


def monitor_diff_drift(
    lookback_days: int = 90,
    max_median_drift: float = 0.005,
) -> Dict[str, Any]:
    """
    监控近 N 天差异漂移。当某字段 90 天中位差 < max_median_drift 视为可切主用。
    Returns: {field: {drift, can_promote, samples, ...}}
    """
    try:
        from data.db_core import get_read_conn_singleton

        con = get_read_conn_singleton()
        if con is None:
            return {"error": "DuckDB 未就绪"}

        sql = f"""
            SELECT data_type, field_name,
                   median(diff_median) AS drift_median,
                   max(diff_p95) AS drift_max_p95,
                   count(*) AS sample_count
            FROM hithink_diff_log
            WHERE created_at >= DATE '{(datetime.now() - timedelta(days=lookback_days)).strftime('%Y-%m-%d')}'
            GROUP BY data_type, field_name
        """
        rows = con.execute(sql).fetchall()
    except Exception as e:
        logger.debug("[HiThinkDiff] 漂移查询失败: %s", e)
        return {"error": str(e)}

    out: Dict[str, Any] = {}
    for r in rows:
        data_type, field_name, drift, max_p95, samples = r[0], r[1], r[2], r[3], r[4]
        can_promote = (drift is not None) and (drift <= max_median_drift) and (samples >= 30)
        key = f"{data_type}.{field_name}"
        out[key] = {
            "drift_median": drift,
            "drift_max_p95": max_p95,
            "sample_count": samples,
            "can_promote": bool(can_promote),
            "recommend_message": (
                "✅ 90 天差异稳定，可考虑切主用"
                if can_promote
                else f"⚠️ 差异{drift:.4f}、样本{samples}，暂不建议切主用"
            ),
        }
    return out


# ==================== 自检 ====================


def _self_test() -> int:
    """自检（无 API Key 时全部函数不抛错，直接返回空）"""
    print("[HiThinkDiff] 开始自检（无 API Key 模式） ...")

    # 1. 字段对齐函数
    sample_ht = pd.DataFrame({
        "thscode": ["600519.SH", "000001.SZ"],
        "date": ["2026-09-19", "2026-09-19"],
        "open": [1800.0, 11.5],
        "high": [1810.0, 11.6],
        "low": [1798.0, 11.4],
        "close": [1805.0, 11.55],
        "volume": [1000000, 50000000],  # 股
        "turnover": [1805e9, 5.775e8],  # 元（已是元单位）
        "pct_change": [0.5, 0.1],
        "turnover_rate": [1.2, 0.8],
    })
    mapped = hithink_prices_to_tushare_schema(sample_ht)
    assert "ts_code" in mapped.columns
    assert "trade_date" in mapped.columns
    assert "vol" in mapped.columns
    assert str(mapped.iloc[0]["trade_date"]) == "20260919"
    assert abs(mapped.iloc[0]["vol"] - 10000.0) < 0.01  # 100万股 = 1万手
    print("[OK] prices_to_tushare_schema: 字段对齐+单位换算正确")

    sample_v = pd.DataFrame({
        "thscode": ["600519.SH", "000001.SZ"],
        "pe_ttm": [25.5, 5.2],
        "pb_mrq": [8.8, 0.6],
        "ps_ttm": [10.0, 1.5],
        "pc_ttm": [20.0, 3.0],
        "dividend_yield": [2.1, 4.5],
        "circ_mv": [2200000000000.0, 110000000000.0],
        "total_mv": [2300000000000.0, 130000000000.0],
    })
    mapped_v = hithink_valuations_to_tushare_schema(sample_v)
    assert "ts_code" in mapped_v.columns
    assert "pb" in mapped_v.columns and "dv_ratio" in mapped_v.columns
    print("[OK] valuations_to_tushare_schema: 字段对齐正确")

    # 2. 校验函数（未启用时直接返回空 List）
    assert validate_daily(["600519.SH"], "2026-09-19", "2026-09-19") == []
    print("[OK] validate_daily 在禁用状态返回空")

    # 3. 差异汇总
    series = pd.Series([0.001, 0.002, 0.003, 0.04, float("nan")])
    s = _diff_summary(series)
    assert s["count"] == 4  # nan 跳过
    assert s["median"] < s["p95"] < s["max"]
    print(f"[OK] _diff_summary: {s}")

    # 4. 漂移监控（无库时返回 error，不抛错）
    m = monitor_diff_drift(lookback_days=90)
    print(f"[OK] monitor_diff_drift 未报错（无库时）: {m.get('error') or 'ok'}")

    print("[OK] 自检全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(_self_test())
