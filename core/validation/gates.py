"""放行门禁：fail-closed、缺证据一律拒绝。

设计要点（借鉴 xiaozhu-quant-core 的 validation/gates.py，按小杰口径重写）：
- 凡是能从 trades 重算的指标（笔数/独立信号日/期望/PF/集中度/回撤/分年稳定/聚类 CI）
  一律从 trades 重算，绝不直接信任自报 metrics；给到 metrics 时做交叉校验。
- 证据类检查（数据契约 / 参数稳健性 / 预注册 / 多重检验 / 样本外 / 配置一致 / 人工批准）
  缺任何一项即 FAIL；无亏损样本（PF=∞）按样本不足处理，不视作通过。
- ``assert_live_allowed``：报告缺失、任一项失败、或未经人工批准，都抛 ``GateRejected``。

单位约定：trades``.pnl_pct`` 与各阈值均为「百分点」（2.5 表示 2.5%）。
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from core.validation.config import ValidationConfig
from core.validation import stats as _stats


class GateRejected(RuntimeError):
    """门禁拒绝放行（fail-closed）。"""


@dataclass
class GateCheck:
    name: str
    passed: bool
    value: Any
    threshold: Any
    detail: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name, "passed": bool(self.passed),
            "value": self.value, "threshold": self.threshold, "detail": self.detail,
        }


@dataclass
class GateReport:
    verdict: str
    checks: List[GateCheck] = field(default_factory=list)
    generated_at: str = ""
    live_approved: bool = False
    note: str = "只允许通过全部门禁的策略进入实盘；任何一项失败或数据缺失都必须拒绝。"

    @property
    def passed_all(self) -> bool:
        return bool(self.checks) and all(c.passed for c in self.checks)

    @property
    def failing(self) -> List[str]:
        return [c.name for c in self.checks if not c.passed]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "verdict": self.verdict,
            "checks": [c.to_dict() for c in self.checks],
            "failing": self.failing,
            "generated_at": self.generated_at,
            "live_approved": bool(self.live_approved),
            "note": self.note,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2, default=str)

    def to_markdown(self) -> str:
        lines = [f"# 放行门禁报告：{self.verdict}", "", f"生成时间：{self.generated_at}", "",
                 "| 门禁 | 结果 | 实测值 | 阈值 | 说明 |", "|---|---|---|---|---|"]
        for c in self.checks:
            lines.append(f"| {c.name} | {'PASS' if c.passed else 'FAIL'} | {c.value} | {c.threshold} | {c.detail} |")
        lines.append("")
        if self.passed_all:
            lines.append("结论：全部门禁通过（仍不代表保证盈利，只代表满足放行条件）。")
        else:
            lines.append(f"结论：拒绝放行。未通过项：{', '.join(self.failing)}")
        return "\n".join(lines) + "\n"


# ---------------- 内部工具 ----------------

_TRADE_ENTRY_NAMES = ("entry_date", "entry", "trade_date", "signal_date")
_TRADE_PCT_NAMES = ("pnl_pct", "net_pnl_pct", "net_return_pct", "return_pct")
_TRADE_PNL_NAMES = ("pnl", "net_pnl")


def _gt(trade: Any, names, default=None):
    if isinstance(trade, dict):
        for n in names:
            if n in trade and trade[n] is not None:
                return trade[n]
        return default
    for n in names:
        if hasattr(trade, n):
            v = getattr(trade, n)
            if v is not None:
                return v
    return default


def _norm_date(d: Any) -> str:
    s = str(d or "").replace("-", "").split(" ")[0].strip()
    return s[:8] if s.isdigit() and len(s) >= 8 else ""


def _entry_date(trade: Any) -> str:
    return _norm_date(_gt(trade, _TRADE_ENTRY_NAMES, ""))


def _pct(trade: Any) -> Optional[float]:
    v = _gt(trade, _TRADE_PCT_NAMES)
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _check(name: str, passed: bool, value: Any, threshold: Any, detail: str = "") -> GateCheck:
    return GateCheck(name=name, passed=bool(passed), value=value, threshold=threshold, detail=detail)


def _finite(x: Any) -> bool:
    try:
        return math.isfinite(float(x))
    except (TypeError, ValueError):
        return False


def _trade_seq_drawdown_pct(pcts: List[float]) -> float:
    """按交易序列累计净值的最大回撤（百分点）。非日频，仅作序列级代理。"""
    cum = 0.0
    peak = 0.0
    max_dd = 0.0
    for p in pcts:
        cum += p
        peak = max(peak, cum)
        max_dd = max(max_dd, peak - cum)
    return max_dd


# ---------------- 主函数 ----------------

def evaluate_gates(trades: List[Any], cfg: Optional[ValidationConfig] = None, *,
                   metrics: Optional[Dict[str, Any]] = None,
                   data_contract: Optional[Dict[str, Any]] = None,
                   perturbation: Optional[Dict[str, Any]] = None,
                   benchmark_excess: Optional[float] = None,
                   preregistered: bool = False,
                   preregistered_detail: Optional[str] = None,
                   n_trials: Optional[int] = None,
                   oos_report: Optional[Dict[str, Any]] = None,
                   expected: Optional[Dict[str, Any]] = None,
                   actual: Optional[Dict[str, Any]] = None,
                   live_approved: bool = False) -> GateReport:
    """评估放行门禁。缺字段/缺样本/缺证据 = 失败（fail-closed）。"""
    cfg = cfg or ValidationConfig()
    m = dict(metrics or {})
    checks: List[GateCheck] = []

    usable = [(tr, _pct(tr)) for tr in (trades or [])]
    usable = [(tr, p) for tr, p in usable if p is not None]
    trades_ok = [tr for tr, _ in usable]
    pcts = [p for _, p in usable]
    n_trades = len(pcts)
    entries = [_entry_date(tr) for tr in trades_ok]
    ind_days = len({e for e in entries if e})

    gross_profit = sum(p for p in pcts if p > 0)
    gross_loss = abs(sum(p for p in pcts if p < 0))
    n_losses = sum(1 for p in pcts if p < 0)
    pf = (gross_profit / gross_loss) if gross_loss > 0 else float("inf")
    exp = (sum(pcts) / n_trades) if n_trades else 0.0
    total_pnl_pct = sum(pcts)
    top1 = (max(pcts) / gross_profit) if (gross_profit > 0 and pcts) else 0.0
    top3 = (sum(sorted([p for p in pcts if p > 0], reverse=True)[:3]) / gross_profit) if gross_profit > 0 else 0.0

    # ---------- 与自报 metrics 交叉校验（若有值就必须一致） ----------
    consistency_errors: List[str] = []
    if "n_trades" in m and int(m.get("n_trades") or 0) != n_trades:
        consistency_errors.append(f"n_trades metrics={m.get('n_trades')} vs trades={n_trades}")
    if "independent_signal_days" in m and int(m.get("independent_signal_days") or 0) != ind_days:
        consistency_errors.append(f"independent_signal_days metrics={m.get('independent_signal_days')} vs trades={ind_days}")
    if "total_pnl_pct" in m:
        mv = float(m.get("total_pnl_pct") or 0.0)
        if abs(mv - total_pnl_pct) > max(0.5, 0.01 * abs(total_pnl_pct)):
            consistency_errors.append(f"total_pnl_pct metrics={mv} vs trades={total_pnl_pct:.2f}")
    checks.append(_check("metrics_trades_consistency", not consistency_errors,
                         "OK" if not consistency_errors else "; ".join(consistency_errors)[:150],
                         "一致", "所有可重算指标必须与交易明细一致"))

    # ---------- 数据契约 ----------
    contract_ok = bool(data_contract and data_contract.get("passed") is True)
    if not data_contract:
        contract_detail = "缺少 data_contract 证据"
    else:
        issues = [str(x) for x in (data_contract.get("issues") or [])[:5]]
        warns = [str(x) for x in (data_contract.get("warnings") or [])[:5]]
        parts: List[str] = []
        if issues:
            parts.append("issues: " + "; ".join(issues))
        if warns:
            parts.append("warnings: " + "; ".join(warns))
        contract_detail = "; ".join(parts)
    checks.append(_check("data_contract", contract_ok,
                         "passed" if contract_ok else contract_detail,
                         "provider+复权+基准+非合成",
                         "合成数据/缺复权/缺基准不允许放行"
                         + (f"；{contract_detail}" if contract_ok and contract_detail else "")))

    # ---------- 样本与收益 ----------
    checks.append(_check("min_trades", n_trades >= cfg.min_trades, n_trades, cfg.min_trades,
                         "平仓样本数（由 trades 重算）"))
    checks.append(_check("min_independent_days", ind_days >= cfg.min_independent_days, ind_days,
                         cfg.min_independent_days, "独立信号日（按建仓日去重，由 trades 重算）"))

    years = 0.0
    dates = sorted({e for e in entries if e})
    if len(dates) >= 2:
        try:
            years = (datetime.strptime(dates[-1], "%Y%m%d") - datetime.strptime(dates[0], "%Y%m%d")).days / 365.25
        except Exception:
            years = 0.0
    tolerance = 0.02
    checks.append(_check("min_sample_years", years >= float(cfg.min_sample_years) - tolerance,
                         round(years, 4), float(cfg.min_sample_years),
                         f"样本跨度 {years:.4f} 年（允许 {tolerance:.2f} 年取整误差）"))

    # ---------- 分年度稳定性 ----------
    yearly: Dict[int, List[float]] = {}
    for tr, p in zip(trades_ok, pcts):
        y = _entry_date(tr)[:4]
        if y.isdigit():
            yearly.setdefault(int(y), []).append(p)
    yearly_detail: List[str] = []
    yearly_ok = True
    if not yearly:
        yearly_ok = False
        yearly_detail.append("无可用建仓日期")
    for y, vals in sorted(yearly.items()):
        y_exp = sum(vals) / len(vals)
        yearly_detail.append(f"{y}: {y_exp:.3f}%/{len(vals)}笔")
        if len(vals) < int(cfg.yearly_min_trades):
            yearly_ok = False
        if y_exp - float(cfg.pessimistic_extra_cost_pct) <= float(cfg.yearly_min_expectancy):
            yearly_ok = False
    checks.append(_check("yearly_stability", yearly_ok, "; ".join(yearly_detail),
                         f"每年≥{cfg.yearly_min_trades}笔且悲观期望>{cfg.yearly_min_expectancy}%",
                         "分年度稳定性：有交易但笔数不足或悲观期望不达标即拒绝"))

    pess = exp - float(cfg.pessimistic_extra_cost_pct)
    checks.append(_check("pessimistic_expectancy>0", pess > 0.0, round(pess, 4), 0.0,
                         f"期望 {exp:.4f}% - 额外保守成本 {cfg.pessimistic_extra_cost_pct:.2f}pp（由 trades 重算）"))

    pf_ok = bool(_finite(pf) and gross_loss > 0 and pf >= cfg.min_profit_factor)
    checks.append(_check("profit_factor", pf_ok,
                         round(pf, 4) if _finite(pf) else "inf（无亏损样本）",
                         cfg.min_profit_factor,
                         "总盈利/总亏损（由 trades 重算；无亏损样本视为样本不足，不通过）"))

    if n_trades >= 2:
        if bool(cfg.clustered_bootstrap):
            _, lo, hi = _stats.bootstrap_ci_mean_clustered(
                pcts, entries, iters=cfg.bootstrap_iters, seed=cfg.bootstrap_seed)
            ci_detail = f"95% CI(按信号日聚类) [{lo:.4f}, {hi:.4f}]%"
        else:
            _, lo, hi = _stats.bootstrap_ci_mean(pcts, iters=cfg.bootstrap_iters, seed=cfg.bootstrap_seed)
            ci_detail = f"95% CI [{lo:.4f}, {hi:.4f}]%"
        ci_ok = lo > 0.0
    else:
        lo = 0.0
        ci_ok = False
        ci_detail = "样本不足，无法计算置信区间"
    checks.append(_check("bootstrap_ci_lower>0", ci_ok, round(lo, 4), 0.0, ci_detail))

    dd = _trade_seq_drawdown_pct(pcts)
    checks.append(_check("max_drawdown", dd <= float(cfg.max_drawdown_pct), round(dd, 4),
                         float(cfg.max_drawdown_pct), "交易序列累计净值最大回撤（百分点，序列级代理）"))

    checks.append(_check("top1_concentration", 0.0 <= top1 <= cfg.top1_profit_share_max, round(top1, 4),
                         cfg.top1_profit_share_max, "最大单笔利润占比（由 trades 重算）"))
    checks.append(_check("top3_concentration", 0.0 <= top3 <= cfg.top3_profit_share_max, round(top3, 4),
                         cfg.top3_profit_share_max, "前三笔利润占比（由 trades 重算）"))

    excess = benchmark_excess if benchmark_excess is not None else m.get("excess_return")
    if excess is None:
        if cfg.require_benchmark_excess:
            checks.append(_check("benchmark_excess>0", False, None, 0.0, "缺少基准对比数据"))
        else:
            checks.append(_check("benchmark_excess", True, None, "not required", "未要求基准对比"))
    else:
        if cfg.require_benchmark_excess:
            checks.append(_check("benchmark_excess>0", float(excess) > 0.0, round(float(excess), 4), 0.0,
                                 "相对基准（买入持有）的超额收益（百分点）"))
        else:
            checks.append(_check("benchmark_excess", True, round(float(excess), 4), "not required", "未要求基准对比"))

    # ---------- 操作风险证据（缺即拒） ----------
    checks.append(_check("param_robustness",
                         bool(perturbation is not None and perturbation.get("robust", False)),
                         None if perturbation is None else perturbation.get("worst_expectancy"),
                         "±20% 参数扰动仍可接受",
                         "未提供参数扰动结果" if perturbation is None else str(perturbation.get("detail", ""))))

    checks.append(_check("preregistered", bool(preregistered), bool(preregistered),
                         cfg.require_preregistration,
                         preregistered_detail or ("必须存在覆盖本策略/配置/样本区间且 criteria 一致的预注册记录"
                                                  if not preregistered else "已预注册")))

    if n_trials is None or int(n_trials) < 1:
        checks.append(_check("multiple_testing", False, n_trials, ">=1", "未提供尝试次数/实验登记数"))
    else:
        series = pcts
        if bool(cfg.clustered_bootstrap):
            by_day: Dict[str, List[float]] = {}
            for tr, p in zip(trades_ok, pcts):
                by_day.setdefault(_entry_date(tr), []).append(p)
            series = [sum(v) / len(v) for v in by_day.values()]
        t_stat = _stats.t_stat_one_sample(series)
        thr = _stats.deflated_pass_threshold(int(n_trials))
        checks.append(_check("multiple_testing", t_stat >= thr, round(t_stat, 3), round(thr, 3),
                             f"t 统计量需超过多重检验折扣门槛（尝试 {int(n_trials)} 次；"
                             f"{'按信号日聚类' if cfg.clustered_bootstrap else '按单笔'}）"))

    if oos_report is None:
        checks.append(_check("oos_walkforward", False, None, "required", "未提供 walk-forward 样本外结果"))
    else:
        checks.append(_check("oos_walkforward", bool(oos_report.get("passed", False)), oos_report.get("oos_trades"),
                             "样本外通过", str(oos_report.get("detail", ""))))

    expected = expected or {}
    actual = actual or {}
    if not expected or not actual:
        checks.append(_check("config_rule_consistency", False, None, "required",
                             "缺少预期/实际的 config_hash、rule_version 或 strategy_params"))
    else:
        mism = [f for f in ("config_hash", "rule_version", "strategy_params")
                if expected.get(f) != actual.get(f)]
        checks.append(_check("config_rule_consistency", not mism, "OK" if not mism else f"不一致: {mism}",
                             "一致", "回测结果必须对应当前配置与规则版本"))

    checks.append(_check("human_live_approval", bool(live_approved), bool(live_approved), True,
                         "需要人工显式批准（--live-approved）；系统不会自动放行"))

    verdict = "PASS" if checks and all(c.passed for c in checks) else "REJECT"
    return GateReport(
        verdict=verdict, checks=checks,
        generated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        live_approved=bool(live_approved),
        note="本报告只评估策略是否满足放行条件，不构成盈利保证。",
    )


def assert_live_allowed(report: Optional[GateReport]) -> None:
    """fail-closed：门禁未过、报告缺失或未经人工批准，一律抛 GateRejected。"""
    if report is None or not getattr(report, "checks", None):
        raise GateRejected("缺少门禁报告，拒绝实盘")
    if not report.passed_all:
        raise GateRejected("门禁未通过，拒绝实盘；未通过项: " + ", ".join(report.failing))
    if not getattr(report, "live_approved", False):
        raise GateRejected("未经人工批准（live_approved=False），拒绝实盘")
