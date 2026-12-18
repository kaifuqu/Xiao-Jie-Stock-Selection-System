"""门禁翻译（P2）：把 GateReport 的未通过项翻译成「缺什么证据、下一步该做什么」。

LLM 式的「研究助理」最容易变成空话；这一层把它做成**可核对**的：
输入就是 gates 的报告（GateReport 或 to_dict()），输出固定的「缺失项 → 下一步动作」，
每一条都能被验证（它说的缺失项是否真的失败、动作是否真的可行）。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

# gate name -> (缺什么/为什么失败, 下一步该做什么)
GUIDE: Dict[str, Dict[str, str]] = {
    "metrics_trades_consistency": {
        "issue": "自报 metrics 与从成交明细重算的指标不一致",
        "action": "重新从 trades 重算；确认 metrics 与成交是同一批、同一口径",
    },
    "data_contract": {
        "issue": "数据契约未通过（缺 provider/复权/基准/非合成 证据，或新闻/财报等数据源不达标）",
        "action": "补齐数据源契约证据；不达标的数据源显式降级披露，不用于放行",
    },
    "min_trades": {
        "issue": "平仓样本数不足",
        "action": "继续累积样本或延长样本窗口；不要为了过门槛而放宽判据",
    },
    "min_independent_days": {
        "issue": "独立信号日不足（同日多笔只算 1 个独立日）",
        "action": "继续累积；检查是否样本集中在少数几天",
    },
    "min_sample_years": {
        "issue": "样本时间跨度不足",
        "action": "拉长样本区间到至少覆盖要求年数",
    },
    "yearly_stability": {
        "issue": "分年度稳定性不达标（某年笔数不足或悲观期望不达标）",
        "action": "分年度拆开看：是否靠某一年/某段行情吃饭",
    },
    "pessimistic_expectancy>0": {
        "issue": "悲观期望不为正（期望扣掉额外保守成本后 ≤ 0）",
        "action": "先看分年度/分战法/分层表现，再决定是否继续投入样本",
    },
    "profit_factor": {
        "issue": "PF 未达标，或无亏损样本（视为样本不足）",
        "action": "补齐亏损样本再评估；无亏损样本不视作通过",
    },
    "bootstrap_ci_lower>0": {
        "issue": "bootstrap 置信区间下界 ≤ 0（点估计为正但不确定）",
        "action": "增加样本 / 降低噪声 / 按信号日聚类看 CI",
    },
    "max_drawdown": {
        "issue": "交易序列回撤超过上限",
        "action": "检查仓位/止损/连亏处理；回撤上限是硬约束",
    },
    "top1_concentration": {
        "issue": "单笔利润占比过高（靠一笔撑起来）",
        "action": "剔除极值笔看是否还成立",
    },
    "top3_concentration": {
        "issue": "前三笔利润占比过高",
        "action": "剔除极值笔看是否还成立",
    },
    "benchmark_excess>0": {
        "issue": "相对基准没有正超额，或缺基准对比",
        "action": "补基准（买入持有）对比；跑不赢基准就不该放行",
    },
    "benchmark_excess": {
        "issue": "基准对比未要求/未提供",
        "action": "确认是否确实不要求基准对比",
    },
    "param_robustness": {
        "issue": "未提供或未通过 ±20% 参数扰动稳健性",
        "action": "跑参数扰动：把数值参数分别 ±20%，看最差悲观期望是否仍 > 0",
    },
    "preregistered": {
        "issue": "没有匹配的预注册记录（或区间/配置不一致）",
        "action": "先用 tools/preregister.py 登记假设+判据+样本区间+config_hash，再跑评估",
    },
    "multiple_testing": {
        "issue": "未提供尝试次数，或 t 统计量未超过多重检验折扣门槛",
        "action": "登记实验/尝试次数 n_trials（或提供 OOS 归因）并复核门槛",
    },
    "oos_walkforward": {
        "issue": "未提供样本外验证，或样本外未通过",
        "action": "跑 walk-forward / 时间窗稳定性（--include-oos）后再申请",
    },
    "config_rule_consistency": {
        "issue": "配置/规则版本不一致或缺失（config_hash / rule_version / strategy_params）",
        "action": "对齐预期与实际：config_hash、rule_version、strategy_params 三者一致",
    },
    "human_live_approval": {
        "issue": "未经人工显式批准",
        "action": "全部证据齐备后，由人显式批准（--live-approved）；系统不会自动放行",
    },
}


def _as_dict(report: Any) -> Dict[str, Any]:
    if isinstance(report, dict):
        return report
    if hasattr(report, "to_dict"):
        try:
            return report.to_dict()
        except Exception:
            pass
    return {"verdict": getattr(report, "verdict", "UNKNOWN"),
            "checks": [c.to_dict() if hasattr(c, "to_dict") else getattr(c, "__dict__", {})
                       for c in (getattr(report, "checks", []) or [])]}


def translate(report: Any) -> Dict[str, Any]:
    """把门禁报告翻译成缺失项与下一步动作。返回 {verdict, missing, next_steps, summary_md}。"""
    d = _as_dict(report)
    verdict = str(d.get("verdict") or "UNKNOWN")
    checks = d.get("checks") or []
    missing: List[Dict[str, Any]] = []
    for c in checks:
        if isinstance(c, dict):
            name, passed = c.get("name"), c.get("passed")
            value, threshold, detail = c.get("value"), c.get("threshold"), c.get("detail")
        else:
            name, passed = getattr(c, "name", ""), getattr(c, "passed", False)
            value, threshold, detail = getattr(c, "value", None), getattr(c, "threshold", None), getattr(c, "detail", "")
        if passed:
            continue
        g = GUIDE.get(str(name), {"issue": str(detail or "该项未通过"), "action": "查看门禁报告的具体说明，补齐证据"})
        missing.append({"name": name, "value": value, "threshold": threshold,
                        "issue": g["issue"], "action": g["action"]})

    next_steps: List[str] = []
    for m in missing:
        if m["action"] not in next_steps:
            next_steps.append(m["action"])

    lines = [f"# 门禁翻译：{verdict}", ""]
    if not missing:
        lines.append("门禁全部通过——仍不代表保证盈利，只代表满足放行条件。")
    else:
        lines.append(f"未通过 {len(missing)} 项，按以下顺序补证据：")
        lines.append("")
        lines.append("| 未通过项 | 问题 | 实测 | 门槛 | 下一步 |")
        lines.append("|---|---|---|---|---|")
        for m in missing:
            lines.append(f"| `{m['name']}` | {m['issue']} | {m['value']} | {m['threshold']} | {m['action']} |")
    return {"verdict": verdict, "passed_all": not missing, "missing": missing,
            "next_steps": next_steps, "summary_md": "\n".join(lines) + "\n"}
