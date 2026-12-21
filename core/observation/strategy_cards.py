# -*- coding: utf-8 -*-
"""70 条策略卡片目录：规则、类别、统计、红牌、覆盖和模拟盘许可。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

ROOT = Path(__file__).resolve().parents[2]
CATEGORY_BY_POOL = {"p2": "竞价", "p3": "盘中", "p4": "尾盘", "p5": "盘后"}
HOLDING_BY_POOL = {"p2": "1-3 个交易日", "p3": "2-5 个交易日", "p4": "3-7 个交易日",
                   "p5": "5-10 个交易日"}
DEFAULT_RULES = {
    "p2": "竞价量价/抢筹/情绪确认（详见 p2_auction_screener.py）",
    "p3": "盘中趋势/资金/题材/结构确认（详见 p3_intraday_screener.py）",
    "p4": "尾盘结构/资金/量价确认（详见 p4_tail_screener.py）",
    "p5": "盘后形态/量价/财务与主题规则（详见 p5_postmarket_screener.py）",
}


def _metric_stats(stats: Optional[Dict[str, Any]], sid: str) -> Dict[str, Any]:
    raw = {}
    if isinstance(stats, dict):
        raw = stats.get(sid) or stats.get(sid.split("-")[0]) or {}
    raw = raw if isinstance(raw, dict) else {}
    n = int(raw.get("n_signals", raw.get("n", raw.get("sample_count", 0))) or 0)
    indep = int(raw.get("independent_days", raw.get("n_days", 0)) or 0)
    win = raw.get("win_rate")
    exp = raw.get("net_expectancy_pct", raw.get("avg_pnl_pct", raw.get("expectancy_pct")))
    pf = raw.get("profit_factor", raw.get("pf"))
    mdd = raw.get("max_drawdown_pct", raw.get("mdd_pct"))
    red = str(raw.get("red_card") or raw.get("scorecard_status") or "").upper() in ("RED", "TABLE_RED", "TRUE", "1")
    cov = raw.get("coverage_ratio", raw.get("data_coverage"))
    cov = float(cov) if cov is not None else None
    return {
        "n_signals": n, "independent_days": indep, "win_rate": win,
        "net_expectancy_pct": exp, "profit_factor": pf, "max_drawdown_pct": mdd,
        "red_card": bool(red), "data_coverage_ratio": cov,
        "last_trigger": raw.get("last_trigger") or raw.get("last_signal_date") or "",
        "stats_updated_at": raw.get("stats_updated_at") or raw.get("updated_at") or "",
    }


def load_state_stats(state_dir: Optional[Path] = None) -> tuple[Dict[str, Any], str]:
    """从运行态只读取红牌/冻结统计（没有文件返回空；不猜数）。"""
    sd = Path(state_dir) if state_dir else ROOT / "data" / "runtime" / "state"
    stats: Dict[str, Any] = {}
    as_of = ""
    gate_path = sd / "go_live_gate.json"
    try:
        if gate_path.exists():
            gate = json.loads(gate_path.read_text(encoding="utf-8"))
            as_of = str(gate.get("checked_at") or gate.get("updated_at") or "")
            for rc in gate.get("red_cards") or []:
                sid = str((rc.get("strategy_id") if isinstance(rc, dict) else rc) or "").upper()
                if sid:
                    stats.setdefault(sid, {})["red_card"] = "RED"
                    stats[sid]["stats_updated_at"] = as_of
    except Exception:
        pass
    audit_path = sd / "strategy_audit.json"
    try:
        if audit_path.exists():
            audit = json.loads(audit_path.read_text(encoding="utf-8"))
            rows = audit.get("strategies") or audit.get("rows") or audit.get("items") or {}
            if isinstance(rows, dict):
                for sid, rec in rows.items():
                    if isinstance(rec, dict):
                        stats.setdefault(str(sid).upper(), {}).update(rec)
            elif isinstance(rows, list):
                for rec in rows:
                    if isinstance(rec, dict):
                        sid = str(rec.get("strategy_id") or rec.get("id") or "").upper()
                        if sid:
                            stats.setdefault(sid, {}).update(rec)
            as_of = as_of or str(audit.get("checked_at") or audit.get("updated_at") or "")
    except Exception:
        pass
    return stats, as_of


def build_strategy_cards(*, registry: Optional[List[Dict[str, Any]]] = None,
                         stats: Optional[Dict[str, Any]] = None,
                         disabled_ids: Optional[Iterable[str]] = None) -> List[Dict[str, Any]]:
    if registry is None:
        from core.strategy_catalog import load_registry
        registry = load_registry(force=True)
    if disabled_ids is None:
        try:
            from core.strategy_catalog import disabled_ids as _d
            disabled_ids = _d(force=True)
        except Exception:
            disabled_ids = set()
    disabled = {str(x).upper() for x in (disabled_ids or [])}
    cards: List[Dict[str, Any]] = []
    for row in registry or []:
        sid = str(row.get("strategy_id") or row.get("id") or "").upper()
        if not sid:
            continue
        pool = str(row.get("pool") or sid.split("-")[0]).lower()
        label = str(row.get("label") or row.get("name") or "")
        m = _metric_stats(stats, sid)
        rule = str(row.get("core_condition") or row.get("condition") or DEFAULT_RULES.get(pool, "按策略源码规则"))
        coverage = m["data_coverage_ratio"]
        data_ok = coverage is None or coverage >= 0.95
        is_disabled = sid in disabled
        allowed = (not m["red_card"]) and (not is_disabled) and data_ok
        reason = "OK"
        if m["red_card"]:
            reason = "RED_CARD"
        elif is_disabled:
            reason = "DISABLED"
        elif not data_ok:
            reason = "DATA_INSUFFICIENT"
        cards.append({
            "strategy_id": sid,
            "name": label,
            "category": CATEGORY_BY_POOL.get(pool, pool),
            "pool": pool,
            "tier": row.get("tier") or "",
            "core_condition": rule,
            "holding_period": row.get("holding_period") or HOLDING_BY_POOL.get(pool, "—"),
            "source_ref": row.get("source_ref") or f"core/strategies/{pool}_screener.py",
            **m,
            "data_status": "ok" if data_ok else "incomplete",
            "disabled": is_disabled,
            "paper_buy_allowed": bool(allowed),
            "paper_buy_gate_reason": reason,
        })
    cards.sort(key=lambda c: (c["pool"], c["strategy_id"]))
    return cards


def save_cards(cards: List[Dict[str, Any]], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schema": "strategy_cards.v1", "count": len(cards),
                                "cards": cards}, ensure_ascii=False, indent=2), encoding="utf-8")


def render_cards_markdown(cards: List[Dict[str, Any]], *, stats_as_of: str = "") -> str:
    lines = ["# 小杰策略卡片目录", "",
             f"> 共 {len(cards)} 条；统计为缺失时显示 `—`，不把无数据误判为有效或无效。统计截至：{stats_as_of or '—'}", "",
             "| 策略ID | 名称 | 类别/档位 | 持有周期 | 样本/独立日 | 胜率 | 净期望 | PF | 回撤 | 红牌 | 覆盖率 | 模拟盘许可 |",
             "|---|---|---|---|---:|---:|---:|---:|---:|---|---:|---|"]
    def f(v, nd=2, suffix=""):
        return "—" if v is None else f"{float(v):.{nd}f}{suffix}"
    for c in cards:
        lines.append("| {} | {} | {}/{} | {} | {}/{} | {} | {} | {} | {} | {} | {} | {} |".format(
            c["strategy_id"], c["name"], c["category"], c.get("tier") or "—", c["holding_period"],
            c["n_signals"], c["independent_days"], f(c["win_rate"], 1, "%"),
            f(c["net_expectancy_pct"], 2, "%"), f(c["profit_factor"], 2),
            f(c["max_drawdown_pct"], 2, "%"), "是" if c["red_card"] else "否",
            "—" if c["data_coverage_ratio"] is None else f(c["data_coverage_ratio"] * 100, 1, "%"),
            (("无样本·观察中" if int(c.get("n_signals") or 0) == 0 else "未拦截·观察中") if c["paper_buy_allowed"] else "禁止:" + c["paper_buy_gate_reason"]),
        ))
    lines += ["", "> 规则口径以源码为准；未拦截·观察中仅表示未被红牌/停用/数据不足拦截，不代表已验证；红牌/停用/数据不足均禁止新开模拟仓。"]
    return "\n".join(lines) + "\n"
