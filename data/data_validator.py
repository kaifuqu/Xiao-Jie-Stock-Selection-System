# -*- coding: utf-8 -*-
"""
小杰AI选股系统 Pro V26.80 — 数据完整性校验器

【背景】下载准确性是「数据稳准」的核心。本模块在 sync 完成后对每日数据做
7 项完整性检查，确保进入打分引擎的数据零瑕疵：

  1. 缺失交易日补全检测（与交易日历对比）
  2. 单日股票数合理性（A股≈5300，不应 < 4500）
  3. 价格异常值（涨跌幅 > 30% 或 < -30% 应剔除）
  4. 主键唯一性（(ts_code, trade_date) 无重复）
  5. 关键字段非空（close, pct_chg, amount, circ_mv 不应为 NULL）
  6. 成交量流动性异常（amount < 10 万的标的标记）
  7. T+1 跳变检测（单日涨跌幅 > 20% 且量比 < 1 标记为「异动」）

【效果】
  - 提前捕获数据漂移（接口返回脏数据）
  - 提供「数据健康度评分」供 UI 展示
  - 不合格的交易日自动重新入队拉取
"""
import logging
import os
import json
from datetime import datetime, timedelta
from typing import Dict, Any, List, Tuple, Optional

import pandas as pd

logger = logging.getLogger(__name__)


# ==================== 校验阈值 ====================
VALIDATION_THRESHOLDS = {
    "min_stocks_per_day": 4500,         # A股每日标的数下限
    "max_stocks_per_day": 5800,
    "max_pct_chg_abs": 30.0,            # 涨跌幅绝对值上限
    "max_pct_chg_abs_st": 15.0,         # ST 股涨跌幅上限
    "min_amount_wan": 10.0,             # 成交额下限（万）
    "key_fields": ["close", "pct_chg", "amount", "circ_mv", "turnover_rate_f"],
}


def validate_trade_date(
    trade_date_str: str,
    df: pd.DataFrame,
    strict: bool = False,
) -> Dict[str, Any]:
    """
    单日数据完整性校验。

    Args:
        trade_date_str: 交易日 YYYY-MM-DD
        df: 当日全市场 DataFrame
        strict: 严格模式（任何一项失败均视为不合格）

    Returns:
        {
            "passed": 是否通过,
            "health_score": 0~100 健康度,
            "issues": 问题列表,
            "abnormal_codes": 异常标的代码列表,
            "stats": 关键统计
        }
    """
    issues = []
    abnormal_codes = []
    health_score = 100.0

    if df is None or df.empty:
        return {
            "passed": False,
            "health_score": 0.0,
            "issues": ["当日数据为空"],
            "abnormal_codes": [],
            "stats": {},
        }

    stats = {
        "trade_date": trade_date_str,
        "total_rows": len(df),
        "unique_codes": df["ts_code"].nunique() if "ts_code" in df.columns else 0,
    }

    # === 1. 标的数量合理性 ===
    min_n = VALIDATION_THRESHOLDS["min_stocks_per_day"]
    max_n = VALIDATION_THRESHOLDS["max_stocks_per_day"]
    n = stats["unique_codes"]
    if n < min_n:
        issues.append(f"标的数{n}<{min_n}，疑似缺失")
        health_score -= 30
    elif n > max_n:
        issues.append(f"标的数{n}>{max_n}，疑似多源")
        health_score -= 15

    # === 2. 主键唯一性 ===
    if "ts_code" in df.columns and "trade_date" in df.columns:
        keys = df["ts_code"].astype(str) + "_" + df["trade_date"].astype(str)
        dup_n = len(keys) - keys.nunique()
        if dup_n > 0:
            issues.append(f"主键重复{dup_n}条")
            health_score -= 20

    # === 3. 涨跌幅异常 ===
    # 【V26.88+9-27 修复 H1】daily_data 主表本身无 name 列（name 来自 dim_security/industry 维表）；
    # 之前 if 守卫了 name 缺则整个 ③ 跳过，等于忽略涨跌幅校验；改为：
    #   - name 缺失 → 跳过 ST 子分类，所有股票统一用 max_pct_chg_abs（30%）判断
    #   - name 正常 → 保留 ST 子分类（15%）
    if "pct_chg" in df.columns:
        pct = pd.to_numeric(df["pct_chg"], errors="coerce")
        max_pct = VALIDATION_THRESHOLDS["max_pct_chg_abs"]
        if "name" in df.columns:
            # 有 name：识别 ST 子分类，非 ST 用 30%/ST 用 15%
            names = df["name"].astype(str)
            is_st = names.str.contains("ST", na=False)
            non_st_mask = ~is_st
            abnormal_over = (pct.abs() > max_pct) & non_st_mask
            # ST 股 15% 阈值（同时落在异常池中以便上报）
            abnormal_st = (pct.abs() > VALIDATION_THRESHOLDS["max_pct_chg_abs_st"]) & is_st
            abnormal = abnormal_over | abnormal_st
        else:
            # 无 name：所有票按非 ST 30% 兜底（不苛求 ST 15% 因为没名）。
            logging.debug(
                "data_validator H1: '%s' 缺 name 列，降级为非 ST 30% 上限",
                trade_date_str,
            )
            abnormal = (pct.abs() > max_pct)

        n_abn = int(abnormal.sum())
        if n_abn > 0:
            abnormal_codes.extend(
                df.loc[abnormal, "ts_code"].astype(str).tolist()[:50]
            )
        if n_abn > 10:
            label = "非ST/降级" if "name" not in df.columns else "非ST"
            issues.append(f"{label}异常涨跌幅{n_abn}只")
            health_score -= min(20, n_abn / 5)

    # === 4. 关键字段非空 ===
    for col in VALIDATION_THRESHOLDS["key_fields"]:
        if col in df.columns:
            null_n = int(df[col].isna().sum())
            if null_n > 0:
                null_pct = null_n / len(df) * 100
                if null_pct > 5:
                    issues.append(f"关键字段{col}缺失率{null_pct:.1f}%")
                    health_score -= 10
                elif null_pct > 1:
                    issues.append(f"关键字段{col}缺失率{null_pct:.1f}%（轻微）")
                    health_score -= 3

    # === 5. 成交额异常 ===
    if "amount" in df.columns:
        amt = pd.to_numeric(df["amount"], errors="coerce").fillna(0)
        if amt.max() > 0:
            low_liq = (amt < VALIDATION_THRESHOLDS["min_amount_wan"] * 1e4).sum()
            if low_liq > 2000:  # 超过 2000 只成交额异常低
                issues.append(f"成交额异常低标的{low_liq}只")
                health_score -= 5

    # === 6. T+1 跳变 ===
    if "pct_chg" in df.columns and "vol_ratio" in df.columns:
        pct = pd.to_numeric(df["pct_chg"], errors="coerce")
        vr = pd.to_numeric(df["vol_ratio"], errors="coerce").fillna(1.0)
        suspicious = ((pct.abs() > 20) & (vr < 1.0)).sum()
        if suspicious > 50:
            issues.append(f"低量大幅跳变{suspicious}只")
            health_score -= 5

    # === 7. close vs pre_close 一致性 ===
    if "close" in df.columns and "pre_close" in df.columns:
        close = pd.to_numeric(df["close"], errors="coerce")
        pre = pd.to_numeric(df["pre_close"], errors="coerce")
        # close 与 pre_close 相同占比（停牌日）
        same_ratio = ((close - pre).abs() < 1e-6).sum() / max(len(df), 1)
        if same_ratio > 0.7:  # 70% 停牌不合理
            issues.append(f"疑似大量停牌{ same_ratio * 100:.0f}%")
            health_score -= 10

    health_score = max(0, health_score)
    passed = health_score >= 70 if strict else health_score >= 50

    stats["health_score"] = round(health_score, 1)
    stats["passed"] = passed

    return {
        "passed": passed,
        "health_score": round(health_score, 1),
        "issues": issues,
        "abnormal_codes": abnormal_codes,
        "stats": stats,
    }


def validate_date_range(
    df: pd.DataFrame,
    expected_dates: List[str],
) -> Dict[str, Any]:
    """
    多日数据范围校验。

    Args:
        df: 多日全市场 DataFrame
        expected_dates: 期望交易日列表

    Returns:
        {
            "passed": 是否通过,
            "missing_dates": 缺失的交易日,
            "per_date_health": {date: health_score},
            "overall_health": 整体健康度
        }
    """
    if df is None or df.empty:
        return {
            "passed": False,
            "missing_dates": expected_dates,
            "per_date_health": {},
            "overall_health": 0.0,
        }

    actual_dates = sorted(df["trade_date"].astype(str).unique()) if "trade_date" in df.columns else []
    expected_set = set(expected_dates)
    actual_set = set(actual_dates)
    missing = sorted(expected_set - actual_set)

    per_date = {}
    total_score = 0.0
    n_validated = 0
    for d in expected_dates:
        sub = df[df["trade_date"].astype(str) == d]
        if sub.empty:
            per_date[d] = {"health_score": 0.0, "issues": ["缺失"], "passed": False}
        else:
            r = validate_trade_date(d, sub)
            per_date[d] = r
            total_score += r["health_score"]
            n_validated += 1

    overall = total_score / n_validated if n_validated > 0 else 0.0

    return {
        "passed": len(missing) == 0 and overall >= 70,
        "missing_dates": missing,
        "per_date_health": per_date,
        "overall_health": round(overall, 1),
    }


# ==================== 健康度报告导出 ====================
def export_health_report(
    validation_result: Dict[str, Any],
    output_path: Optional[str] = None,
) -> str:
    """
    导出数据健康度 JSON 报告。
    """
    if output_path is None:
        runtime_dir = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "data",
            "runtime",
        )
        os.makedirs(runtime_dir, exist_ok=True)
        output_path = os.path.join(
            runtime_dir,
            f"data_health_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json",
        )

    report = {
        "timestamp": datetime.now().isoformat(),
        "validation": validation_result,
    }
    try:
        with open(output_path, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
        return output_path
    except Exception as e:
        logger.warning("健康度报告导出失败: %s", e)
        return ""
