# -*- coding: utf-8 -*-
"""core/midterm — 中线（波段）持仓方法论：温斯坦阶段 + 利弗莫尔关键点 + 回踩均线 + 四合一止损。

本包借鉴 imdodd/AIStock4A（温斯坦四阶段 + 利弗莫尔关键点）的核心方法，按小杰口径重写为
**纯函数、只读、无记忆、可逐日回放** 的日线级研究辅助模块（P6 中线池已退役，p6.py 已删除；本包当前无调度/喂入入口，仅保留底层方法学与 P5 门控复用）：

    stage.py     温斯坦阶段引擎（10 细分态 + 3 日确认，可做环境/阶段标签）
    pivot.py     利弗莫尔关键点 + 六维质量分（A/B/C/D 分档）
    pullback.py  回踩 MA(5/10/20) 入场纪律（不追高）
    stops.py     四合一止损/止盈（成本8% / 峰值回撤8pp / 时间止损10日 / 平台破位）
    anomaly.py   量能异动扫描（含「高位放量滞涨」风险标签，只做情绪观测）
    bars.py      日线取数（只读 DuckDB，列自适应，列缺失降级）
    p5_gate.py   P5「只在 S2 家族做多」过滤（可选开关，默认不改变现有行为）
    p6.py        P6 中线候选组装（把以上模块合成只读候选清单）

红线：本包只产出「候选/标签/风险提示」，不进现有评分/扫描/下单主链路，
不写主库、不改策略参数；任何异常一律降级为空结果，绝不影响主流程。
"""
from __future__ import annotations

from . import stage, pivot, pullback, stops, anomaly  # noqa: F401

__all__ = [
    "stage", "pivot", "pullback", "stops", "anomaly",
    "S2_SET", "SUB_TO_STAGE", "STAGE_NAME", "POSITION_BAND",
]

# 常量再导出，方便调用方直接 `from core.midterm import S2_SET`
from .stage import S2_SET, SUB_TO_STAGE, STAGE_NAME, POSITION_BAND  # noqa: E402,F401
