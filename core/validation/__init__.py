"""小杰验证层（validation）：放行门禁 / 样本外 / 统计 / 成本 / 证据 / 指标。

对外入口（供 tools/validate_release.py 与将来 engine 挂钩复用）：
- gates: evaluate_gates / assert_live_allowed / GateReport / GateCheck / GateRejected
- stats: bootstrap_ci_mean / bootstrap_ci_mean_clustered / wilson_interval / deflated_pass_threshold
- walkforward: walk_forward_stability / check_param_robustness / evaluate_oos / split_walkforward_dates
- costs: compute_fee / effective_stamp_tax_rate
- evidence: build_evidence / attach_evidence / evidence_of
- metrics: twr / cagr / sharpe / max_drawdown / top_concentration / benchmark_excess
- calendar_guard: check_trade_dates / assert_trading_days
"""

from core.validation.config import ValidationConfig, from_dict as validation_config_from_dict  # noqa: F401
from core.validation.gates import (  # noqa: F401
    GateCheck, GateReport, GateRejected, evaluate_gates, assert_live_allowed,
)
from core.validation.stats import (  # noqa: F401
    bootstrap_ci_mean, bootstrap_ci_mean_clustered, wilson_interval,
    purged_kfold_splits, deflated_pass_threshold, t_stat_one_sample, summarize_returns,
)
from core.validation.walkforward import (  # noqa: F401
    split_walkforward_dates, walk_forward_stability, check_param_robustness, evaluate_oos,
)
from core.validation.costs import (  # noqa: F401
    compute_fee, effective_stamp_tax_rate, round_trip_fee_pct, FeeBreakdown,
)
from core.validation.evidence import (  # noqa: F401
    Evidence, build_evidence, attach_evidence, evidence_of,
)
from core.validation.metrics import (  # noqa: F401
    twr, cagr, sharpe, max_drawdown, top_concentration, benchmark_excess,
)
from core.validation.calendar_guard import (  # noqa: F401
    check_trade_dates, assert_trading_days, find_non_trading_dates,
)
from core.validation import (  # noqa: F401
    preregistration, data_contract, quiz_stats, veto_shadow, event_features,
    gate_translation, red_team, release_bridge,
)

__all__ = [
    "ValidationConfig", "validation_config_from_dict",
    "GateCheck", "GateReport", "GateRejected", "evaluate_gates", "assert_live_allowed",
    "bootstrap_ci_mean", "bootstrap_ci_mean_clustered", "wilson_interval",
    "deflated_pass_threshold", "t_stat_one_sample", "summarize_returns",
    "split_walkforward_dates", "walk_forward_stability", "check_param_robustness", "evaluate_oos",
    "compute_fee", "effective_stamp_tax_rate", "round_trip_fee_pct", "FeeBreakdown",
    "Evidence", "build_evidence", "attach_evidence", "evidence_of",
    "twr", "cagr", "sharpe", "max_drawdown", "top_concentration", "benchmark_excess",
    "check_trade_dates", "assert_trading_days", "find_non_trading_dates",
]
