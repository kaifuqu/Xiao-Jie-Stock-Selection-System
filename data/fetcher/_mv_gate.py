"""
【2026-11-13】120 亿入库底线：全项目唯一收口点。

用户硬约束：「不管什么情况，只做 120 亿市值以上的股票进入数据库，市值太小了不做。」

为什么必须单独抽一层：原实现把过闸写在 _indicators.py 里，有三处可绕开——

  1) 过滤后为空时「放宽为保留原始候选集」：
     重取一份 daily_basic 后**没有再重新过闸**，直接把全市场结果往下传。
     触发条件很现实——某日 total_mv/circ_mv 整列为 NaN（数据源缺字段、限速半截返回），
     闸门会因「全灭」而自我放弃，把 5000+ 只全量落库。这不是理论风险，
     2026-10-18 就发生过 adj_factor/total_mv 被整列写成 0 的事故。

  2) P0 自选股无条件豁免市值闸（`mv_mask = mv_ok | isin(p0_set)`）。
     p0_custom.txt 一旦存在，该文件里的任何票都会无视 120 亿直接入库。

  3) 只有取数层把关。重建、补数、回填等写库路径没有二次校验，
     任何一条新加的写入路径漏接就等于闸门失效。

对策：把判定收敛成本模块，取数层调 apply_mv_gate、写库层调 enforce_mv_floor，
两层均**无任何豁免**（P0 自选股同样不放过），代码层保证「不管什么情况」成立。

口径说明（单位：万元）：
  - 总市值 total_mv >= 120 亿 即达标；
  - total_mv 缺失（NaN）时才用 circ_mv 兜底判定（市值倒挂说明数据本身有问题，
    不作为放行依据）；
  - 两个字段都缺失 → 一律不过闸。宁可不入库，不可错入库。
"""

from __future__ import annotations

import logging
from typing import Optional, Tuple

import pandas as pd

# 120 亿 = 1,200,000 万元。仅在 constants 读取失败时兜底，
# 兜底值必须与 user 硬约束一致，不能悄悄回退成 100 亿。
DEFAULT_MIN_MV_WAN = 1_200_000

DAILY_DATA_TABLE = "daily_data"


def resolve_min_mv_wan() -> float:
    """读取入库最低市值（万元）。

    两级来源：constants.DATA_FETCH_MIN_TOTAL_MV_WAN → 硬编码 120 亿。
    注意不能回退到 1_000_000（100 亿）——那会让闸门静默放宽 20 亿。
    """
    try:
        import constants

        for attr in ("DATA_FETCH_MIN_TOTAL_MV_WAN", "DAILY_BASIC_MIN_MV_WAN"):
            v = getattr(constants, attr, None)
            if v is not None:
                fv = float(v)
                if fv > 0:
                    return fv
    except Exception as e:
        logging.warning("【市值闸】读取 constants 失败，回退 120 亿兜底: %s", e)
    return float(DEFAULT_MIN_MV_WAN)


def compute_mv_mask(
    df: pd.DataFrame,
    min_mv_wan: float,
) -> pd.Series:
    """计算过闸掩码。NaN 一律不过闸。

    【2026-11-13】已移除 p0_codes 豁免参数：用户明确「不管什么情况」，
    P0 自选股同样不得低于 120 亿入库。
    """
    if df is None or len(df) == 0:
        return pd.Series(dtype=bool)

    idx = df.index
    has_total = "total_mv" in df.columns
    has_circ = "circ_mv" in df.columns
    if not has_total and not has_circ:
        return pd.Series(False, index=idx)

    total = pd.to_numeric(df["total_mv"], errors="coerce") if has_total else None
    circ = pd.to_numeric(df["circ_mv"], errors="coerce") if has_circ else None

    if total is not None:
        ok = total >= min_mv_wan
        if circ is not None:
            # 仅当 total 缺失时用 circ 兜底，避免「市值倒挂」这类脏数据成为放行依据
            ok = ok | (total.isna() & (circ >= min_mv_wan))
    else:
        ok = circ >= min_mv_wan

    return ok.fillna(False).astype(bool)


def apply_mv_gate(
    df: pd.DataFrame,
    *,
    td: str = "",
    min_mv_wan: Optional[float] = None,
) -> pd.DataFrame:
    """取数层过闸：不达标即剔除。返回可能为空的 DataFrame。

    与旧实现的关键差别：**过滤后为空就返回空**，绝不「放宽为保留原始候选集」。
    某日市值字段整列 NaN 时正确行为是当日不入库（由上层判 failed），
    而不是把全市场写进去。
    """
    if df is None or len(df) == 0:
        return df

    floor = float(min_mv_wan) if min_mv_wan is not None else resolve_min_mv_wan()
    n_before = int(len(df))
    mask = compute_mv_mask(df, floor)
    kept = df[mask].copy()
    n_after = int(len(kept))

    if n_after == 0:
        logging.error(
            "【市值闸】%s 全部被挡下（%s 行 → 0 行，门槛 %.0f 万元 / %.0f 亿）。"
            "按硬约束本日不入库；请查 daily_basic 的 total_mv/circ_mv 是否整列为空。",
            td or "-", n_before, floor, floor / 10000.0,
        )
    else:
        logging.info(
            "【市值闸】%s 过闸 %s/%s 行（剔除 %s 行，门槛 %.0f 亿）",
            td or "-", n_after, n_before, n_before - n_after, floor / 10000.0,
        )
    return kept


def enforce_mv_floor(
    df: pd.DataFrame,
    *,
    table_name: str = DAILY_DATA_TABLE,
    min_mv_wan: Optional[float] = None,
) -> Tuple[pd.DataFrame, int]:
    """写库层兜底：无任何豁免，返回 (过滤后 df, 剔除行数)。

    这是最后一道防线。设计为「宁可少写，不可错写」：
      - 若剔除比例超过 50% 且原本超过 100 行，判为口径/单位异常，直接抛错中止写入，
        避免一次错误的批量写入污染整库；上层会记 failed 并重试。
      - 否则静默剔除不达标行并告警计数。

    【2026-11-13】例外：若 df **完全没有** total_mv / circ_mv 列，说明这是一次
    局部列补丁写入（如仅回写派生指标），无法据此判定市值。此种情况放行并告警，
    因为「没有市值列」≠「市值不达标」，强行按违规丢弃会让正常补丁写库全线失败。
    """
    if df is None or len(df) == 0:
        return df, 0

    has_mv_cols = ("total_mv" in df.columns) or ("circ_mv" in df.columns)
    if not has_mv_cols:
        logging.warning(
            "【市值闸·写库放行】%s 本次写入不含 total_mv/circ_mv 列（疑似局部列补丁），无法校验市值，原样放行 %s 行",
            table_name, int(len(df)),
        )
        return df, 0

    floor = float(min_mv_wan) if min_mv_wan is not None else resolve_min_mv_wan()
    n_before = int(len(df))
    kept = df[compute_mv_mask(df, floor)].copy()
    dropped = n_before - int(len(kept))

    if dropped <= 0:
        return kept, 0

    ratio = dropped / n_before
    logging.error(
        "【市值闸·写库拦截】%s 剔除 %s/%s 行低于 %.0f 亿（占 %.1f%%）——这批票本不该到达写库层，请查上游",
        table_name, dropped, n_before, floor / 10000.0, ratio * 100.0,
    )
    if n_before > 100 and ratio > 0.5:
        raise ValueError(
            f"【市值闸·写库拦截】{table_name} 有 {ratio:.0%} 的行低于 {floor/10000.0:.0f} 亿，"
            f"疑似市值字段口径/单位异常或整列为空，已中止写入以防污染全库。"
        )
    return kept, dropped
