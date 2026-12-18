# -*- coding: utf-8 -*-
"""core/midterm/p5_gate.py — P5「只在 S2 家族做多」过滤（可选开关，默认不改变现有行为）

为什么不默认强制：小杰 P5 现有 33 条战法各有独立样本与期望，贸然在 P5 上叠加阶段闸会改写
历史判卷口径。本模块只提供 **纯函数 + 建议接口**，由 P5 侧在「预注册实验」里显式
`use_s2_gate=True` 再接线；**默认关闭**，运行现状一字不改。

用法（默认关闭，不影响现状）：
    from core.midterm.p5_gate import evaluate_stage_gate
    gate = evaluate_stage_gate(bars, bench_by_date)
    gate["allow"]   # True=阶段允许做多（S2 家族）；False=建议拦截并记录原因

红线：纯函数，只给建议，不写库、不改评分、不进下单路径。
"""
from __future__ import annotations

from typing import Any, Dict, Mapping, Optional, Sequence

from . import stage


def evaluate_stage_gate(bars: Sequence[Mapping[str, Any]],
                        bench_by_date: Optional[Mapping[str, float]] = None,
                        allow_s2_only: bool = True) -> Dict[str, Any]:
    """给出「该票当前阶段是否允许做多」的建议（不影响任何现有链路）。"""
    series = stage.compute_series(bars, bench_by_date)
    summ = stage.stage_summary(series)
    allow = True if not allow_s2_only else bool(summ.get("s2_family"))
    return {
        "allow": allow,
        "sub": summ.get("sub"),
        "stage": summ.get("stage"),
        "stage_name": summ.get("stage_name"),
        "s2_family": bool(summ.get("s2_family")),
        "note": "阶段闸仅建议；是否接线到 P5 由预注册实验显式开启（默认关闭）。",
    }


__all__ = ["evaluate_stage_gate"]
