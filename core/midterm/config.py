# -*- coding: utf-8 -*-
"""core/midterm/config.py — P6 中线/波段持仓池的默认参数（单点口径来源）。

设计取向（与 AIStock4A 生产口径对齐，但按小杰「保守、可回放」原则收紧）：
- 阶段：只允许 S2 家族做多（stage_require_s2=True）；
- 关键点：前 60 日最高收盘突破，量能 ≥ 1.3×MA50，质量分 A/B 档才入选；
- 入场：信号日后 5 个交易日内回踩 MA(5/10/20) 首日以均线价买入（不追高）；
- 止损：成本 8% / 峰值回撤 8pp（峰值收益 >8pp 才启用）/ 时间止损 10 日且收益<3% / 平台破位（买入前60日最低收盘）。

红线：本模块只提供默认值，不读库、不写库；`from_dict` 对未知键静默忽略、类型不符回落默认，
绝不影响调用方既有配置。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, fields
from typing import Any, Dict, Optional

GRADE_ORDER: Dict[str, int] = {"A": 4, "B": 3, "C": 2, "D": 1}


def grade_rank(grade: Any) -> int:
    """A/B/C/D → 4/3/2/1；未知 → 0。"""
    return GRADE_ORDER.get(str(grade or "").strip().upper(), 0)


@dataclass
class P6Config:
    # ---- 股票池 / 取数 ----
    universe_limit: int = 500
    bars_lookback: int = 300
    bench_code: str = "000300.SH"

    # ---- 入选门槛 ----
    min_grade: str = "B"          # A=>=80 / B=65-79 / C=50-64 / D=<50
    signal_lookback_days: int = 5  # 最近多少根日线内的买点视为「新鲜」
    stage_require_s2: bool = True  # 只在 S2 家族做多

    # ---- 回踩入场 ----
    pullback_ma_days: tuple = (5, 10, 20)
    pullback_window: int = 5

    # ---- 四合一止损 ----
    cost_stop_pct: float = 8.0
    peak_trail_start_pct: float = 8.0
    peak_trail_dd_pct: float = 8.0
    time_stop_days: int = 10
    time_stop_min_gain_pct: float = 3.0
    platform_lookback: int = 60
    atr_stop_k: float = 1.5
    atr_win: int = 20

    # ---- 异动观测 ----
    anomaly_vr_min: float = 2.0

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["pullback_ma_days"] = list(self.pullback_ma_days)
        return d


def from_dict(raw: Optional[Dict[str, Any]], base: Optional[P6Config] = None) -> P6Config:
    """从（可能不完整的）字典构造配置；未知键忽略、类型不符回落默认。"""
    base = base or P6Config()
    if not raw:
        return base
    kwargs: Dict[str, Any] = {}
    known = {f.name: f for f in fields(P6Config)}
    for k, v in raw.items():
        if k not in known or v is None:
            continue
        if k == "pullback_ma_days":
            try:
                kwargs[k] = tuple(int(x) for x in (v or ()))
            except (TypeError, ValueError):
                kwargs[k] = base.pullback_ma_days
        else:
            kwargs[k] = v
    try:
        return P6Config(**{**base.to_dict(), **kwargs})
    except Exception:
        return base


__all__ = ["P6Config", "from_dict", "GRADE_ORDER", "grade_rank"]
