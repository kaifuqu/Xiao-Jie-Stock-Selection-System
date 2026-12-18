"""验证层阈值配置：放行门禁的唯一阈值来源（可被 config.yaml 的 validation 段覆盖）。

单位约定：所有 ``*_pct`` 阈值与 ``trades.pnl_pct`` 一脉相承，单位为「百分点」（2.5 表示 2.5%），
与 signal_pnl.net_return_pct、paper pnl_pct 一致。
"""

from __future__ import annotations

from dataclasses import dataclass, fields
from typing import Any, Dict, Optional, TypeVar

T = TypeVar("T", bound="ValidationConfig")


@dataclass
class ValidationConfig:
    min_trades: int = 80
    min_independent_days: int = 30
    min_sample_years: float = 2.0
    yearly_min_trades: int = 10
    yearly_min_expectancy: float = 0.0
    pessimistic_extra_cost_pct: float = 0.3
    min_profit_factor: float = 1.30
    bootstrap_iters: int = 2000
    bootstrap_seed: int = 42
    clustered_bootstrap: bool = True
    max_drawdown_pct: float = 25.0
    top1_profit_share_max: float = 0.40
    top3_profit_share_max: float = 0.70
    require_benchmark_excess: bool = True
    require_param_robust: bool = True
    min_oos_trades: int = 40
    min_oos_positive_fold_ratio: float = 0.6
    require_oos_benchmark_excess: bool = False
    require_preregistration: bool = True

    def to_dict(self) -> Dict[str, Any]:
        from dataclasses import asdict

        return asdict(self)


def from_dict(raw: Optional[Dict[str, Any]], base: Optional[ValidationConfig] = None) -> ValidationConfig:
    """从（可能不完整的）字典构造配置；未知键忽略，类型不符回落默认。"""
    base = base or ValidationConfig()
    if not raw:
        return base
    kwargs: Dict[str, Any] = {}
    known = {f.name: f for f in fields(ValidationConfig)}
    for k, v in raw.items():
        if k not in known or v is None:
            continue
        kwargs[k] = v
    try:
        return ValidationConfig(**{**base.to_dict(), **kwargs})
    except Exception:
        return base
