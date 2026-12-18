"""放行门禁运行器：从真实成交（signal_log+signal_pnl 或模拟盘）重算并跑 fail-closed 门禁。

核心纪律（与 xiaozhu-quant-core 一脉相承）：
- 所有能从成交重算的指标一律重算，不信任历史结论；
- 证据类项（数据契约 / 参数扰动 / 预注册 / 多重检验 / 样本外 / 配置一致 / 人工批准）缺即拒；
- 门禁未过一律 REJECT（退出码 2），绝不「自动放行」。

用法示例：
  python tools\\validate_release.py --strategy P5-33 --start 2026-09-01 --end 2026-12-17 --include-oos
  python tools\\validate_release.py --source paper --n-trials 69 --preregistered --data-contract-ok --live-approved
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from typing import Any, Dict, List, Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.validation import (  # noqa: E402
    ValidationConfig, validation_config_from_dict, evaluate_gates, walk_forward_stability,
)
from core.validation.evidence import stable_config_hash  # noqa: E402
from core.validation.metrics import top_concentration  # noqa: E402
from core.validation.data_contract import compute_data_contract  # noqa: E402
from core.validation.preregistration import check_preregistered, count_family  # noqa: E402
from core.validation.release_bridge import save_report  # noqa: E402


def _norm8(v: Any) -> str:
    s = str(v or "").replace("-", "").split(" ")[0].strip()
    return s[:8] if len(s) >= 8 and s[:8].isdigit() else ""


def _read_config(path: str) -> Dict[str, Any]:
    try:
        import yaml

        with open(path, encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except Exception:
        return {}


def load_trades_from_signal_pnl(con, *, strategy: str = "", pool: str = "",
                                start: str = "", end: str = "", horizon: int = 2) -> List[Dict[str, Any]]:
    """从 signal_log + signal_pnl 组装成交：优先 T+horizon，回退最小 n_days>=1。"""
    logs: Dict[int, Dict[str, Any]] = {}
    for r in con.execute(
        "SELECT id, ts_code, pool, strategy, strategy_ids, "
        "REPLACE(CAST(trade_date AS VARCHAR),'-','') AS td FROM signal_log"
    ).fetchall():
        logs[int(r[0])] = {"ts_code": r[1], "pool": r[2], "strategy": r[3], "strategy_ids": r[4], "td": r[5]}

    best: Dict[int, Dict[str, Any]] = {}
    for r in con.execute(
        "SELECT log_id, n_days, REPLACE(CAST(eval_date AS VARCHAR),'-','') AS ed, "
        "return_pct, net_return_pct, excess_pct, net_excess_pct FROM signal_pnl"
    ).fetchall():
        lid = int(r[0])
        nd = int(r[1] or 0)
        cand = {"nd": nd, "ed": r[2], "ret": r[3], "net_ret": r[4], "exc": r[5], "net_exc": r[6]}
        cur = best.get(lid)
        if cur is None:
            best[lid] = cand
            continue
        # T+horizon 优先；否则取最小 n_days>=1
        if cur["nd"] == horizon:
            continue
        if nd == horizon or (cur["nd"] != horizon and 1 <= nd < cur["nd"]):
            best[lid] = cand

    s8, e8 = _norm8(start), _norm8(end)
    out: List[Dict[str, Any]] = []
    for lid, p in best.items():
        log = logs.get(lid)
        if not log:
            continue
        entry = _norm8(log["td"])
        if not entry:
            continue
        if s8 and entry < s8:
            continue
        if e8 and entry > e8:
            continue
        if pool and str(log["pool"] or "").lower() != pool.lower():
            continue
        if strategy:
            hay = f"{log['strategy'] or ''},{log['strategy_ids'] or ''}"
            if strategy.lower() not in hay.lower():
                continue
        pct = p["net_ret"] if p["net_ret"] is not None else p["ret"]
        if pct is None:
            continue
        out.append({
            "code": log["ts_code"], "pool": log["pool"], "strategy": log["strategy"] or log["strategy_ids"],
            "entry_date": entry, "exit_date": _norm8(p["ed"]), "pnl_pct": float(pct),
            "excess_pct": float(p["net_exc"] if p["net_exc"] is not None else (p["exc"] if p["exc"] is not None else 0.0)),
            "n_days": p["nd"],
        })
    out.sort(key=lambda t: t["entry_date"])
    return out


def load_trades_from_paper(con) -> List[Dict[str, Any]]:
    """从模拟盘已平仓明细组装成交（按 SELL 腿；若含 buy_date 则用作建仓日）。"""
    try:
        from core.paper_trading.store import load_closed_positions

        rows = load_closed_positions(con) or []
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"读取模拟盘平仓明细失败: {e}")
    out: List[Dict[str, Any]] = []
    for r in rows:
        pct = r.get("pnl_pct")
        if pct is None:
            continue
        try:
            pct = float(pct)
        except (TypeError, ValueError):
            continue
        out.append({
            "code": r.get("code"), "pool": r.get("pool"),
            "strategy": r.get("strategy_ids") or r.get("strategy_names") or "",
            "entry_date": _norm8(r.get("buy_date") or r.get("trade_date")),
            "exit_date": _norm8(r.get("trade_date")), "pnl_pct": pct,
            "excess_pct": 0.0,
        })
    out.sort(key=lambda t: t["entry_date"])
    return out


def _build_metrics(trades: List[Dict[str, Any]]) -> Dict[str, Any]:
    pcts = [t["pnl_pct"] for t in trades]
    dated = [_norm8(t["entry_date"]) for t in trades if t.get("entry_date")]
    return {
        "n_trades": len(trades),
        "independent_signal_days": len(set(dated)),
        "total_pnl_pct": round(sum(pcts), 4) if pcts else 0.0,
        "start": min(dated) if dated else "",
        "end": max(dated) if dated else "",
        "top1_concentration": round(top_concentration(pcts, 1), 4),
        "top3_concentration": round(top_concentration(pcts, 3), 4),
    }


def _rule_version(cfg_raw: Dict[str, Any]) -> str:
    for sec in ("paper_trading", "project_governance", "backtest"):
        v = (cfg_raw.get(sec) or {}).get("rule_version")
        if v:
            return str(v)
    return ""


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="小杰放行门禁运行器（fail-closed）")
    ap.add_argument("--source", choices=["signal_pnl", "paper"], default="signal_pnl")
    ap.add_argument("--strategy", default="")
    ap.add_argument("--pool", default="")
    ap.add_argument("--start", default="")
    ap.add_argument("--end", default="")
    ap.add_argument("--horizon", type=int, default=2)
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--out-dir", default="reports")
    ap.add_argument("--include-oos", action="store_true", help="跑 walk-forward 时间窗稳定性作为 oos_report")
    ap.add_argument("--n-trials", type=int, default=None, help="实验/尝试次数（多重检验折扣）")
    ap.add_argument("--preregistered", action="store_true", help="已存在预注册记录")
    ap.add_argument("--data-contract-ok", action="store_true", help="数据契约(provider/复权/基准/非合成)已确认")
    ap.add_argument("--perturbation-ok", action="store_true", help="参数 ±20pct 扰动稳健性已通过")
    ap.add_argument("--live-approved", action="store_true", help="人工显式批准放行")
    ap.add_argument("--expected-config-hash", default="", help="若给出，则与当前配置哈希比对")
    ap.add_argument("--snapshot-db", default="", help="只读快照库路径（默认 live_panel/cache/live.duckdb）")
    ap.add_argument("--news-db", default="", help="news.duckdb 路径（默认 data/runtime/agent/news.duckdb）")
    ap.add_argument("--prereg-ledger", default="", help="预注册账本路径（默认 data/runtime/validation/preregistrations.jsonl）")
    ap.add_argument("--write-state", action="store_true", help="把门禁结论写到 data/runtime/state/release_gate_latest.json")
    ap.add_argument("--min-trades", type=int, default=None)
    ap.add_argument("--min-days", type=int, default=None)
    ap.add_argument("--max-dd", type=float, default=None, help="最大回撤上限（百分点）")
    args = ap.parse_args(argv)

    cfg_raw = _read_config(args.config)
    vcfg = ValidationConfig()
    if isinstance(cfg_raw.get("validation"), dict):
        vcfg = validation_config_from_dict(cfg_raw.get("validation"), vcfg)
    overrides: Dict[str, Any] = {}
    if args.min_trades is not None:
        overrides["min_trades"] = args.min_trades
    if args.min_days is not None:
        overrides["min_independent_days"] = args.min_days
    if args.max_dd is not None:
        overrides["max_drawdown_pct"] = args.max_dd
    vcfg = validation_config_from_dict(overrides, vcfg)

    try:
        from data.db_core import get_read_conn

        with get_read_conn(read_only=True, max_wait_sec=10.0) as con:
            trades = (load_trades_from_paper(con) if args.source == "paper"
                      else load_trades_from_signal_pnl(con, strategy=args.strategy, pool=args.pool,
                                                       start=args.start, end=args.end, horizon=args.horizon))
    except Exception as e:  # noqa: BLE001
        print(f"[validate_release] 读取成交失败: {e}", file=sys.stderr)
        return 3

    metrics = _build_metrics(trades)
    if args.data_contract_ok:
        data_contract = {"passed": True, "issues": []}
    else:
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        snap_db = args.snapshot_db or os.path.join(root, "live_panel", "cache", "live.duckdb")
        try:
            data_contract = compute_data_contract(snapshot_db=snap_db, news_db=(args.news_db or None))
        except Exception as e:  # noqa: BLE001
            data_contract = {"passed": False, "issues": [f"数据契约检查异常: {e}"]}
    perturbation = ({"robust": True, "worst_expectancy": None, "detail": "CLI 声明参数扰动已通过"}
                    if args.perturbation_ok else None)
    oos_report = walk_forward_stability(trades, vcfg) if (args.include_oos and trades) else None

    strategy_params = f"strategy={args.strategy or '*'};pool={args.pool or '*'};horizon={args.horizon}"
    current_hash = stable_config_hash({"validation": vcfg.to_dict(), "strategy_params": strategy_params})
    exp_hash = args.expected_config_hash.strip() or current_hash
    rv = _rule_version(cfg_raw)
    expected = {"config_hash": exp_hash, "rule_version": rv, "strategy_params": strategy_params}
    actual = {"config_hash": current_hash, "rule_version": rv, "strategy_params": strategy_params}

    pr = check_preregistered(strategy=args.strategy, rule_version=rv,
                             sample_start=args.start, sample_end=args.end,
                             path=(args.prereg_ledger or None))
    preregistered = bool(pr.get("preregistered")) or bool(args.preregistered)
    if pr.get("preregistered"):
        prereg_detail = str(pr.get("detail") or "")
    elif args.preregistered:
        prereg_detail = "CLI 声明已预注册（未经账本核验）"
    else:
        prereg_detail = str(pr.get("detail") or "未预注册")

    # 多重检验折扣：未显式给 --n-trials 时，用同族已登记实验数作为尝试次数（fail-closed：无登记则仍为 None）
    fam = count_family(strategy=args.strategy, rule_version=rv, config_hash=current_hash,
                       sample_start=args.start, sample_end=args.end,
                       path=(args.prereg_ledger or None))
    if args.n_trials is not None:
        n_trials_used = int(args.n_trials)
    else:
        n_trials_used = fam if fam >= 1 else None

    report = evaluate_gates(
        trades, vcfg, metrics=metrics, data_contract=data_contract, perturbation=perturbation,
        benchmark_excess=(sum(t.get("excess_pct", 0.0) for t in trades) / len(trades) if trades else None),
        preregistered=preregistered, preregistered_detail=prereg_detail,
        n_trials=n_trials_used, oos_report=oos_report,
        expected=expected, actual=actual, live_approved=args.live_approved,
    )

    os.makedirs(args.out_dir, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    jpath = os.path.join(args.out_dir, f"release_gate_{ts}.json")
    mpath = os.path.join(args.out_dir, f"release_gate_{ts}.md")
    with open(jpath, "w", encoding="utf-8") as f:
        json.dump(report.to_dict(), f, ensure_ascii=False, indent=2)
    with open(mpath, "w", encoding="utf-8") as f:
        f.write(report.to_markdown())

    print(report.to_markdown())
    print(f"[validate_release] trades={len(trades)} verdict={report.verdict} -> {jpath}")
    if args.write_state:
        st_path = save_report(report)
        print(f"[validate_release] state -> {st_path}")
    return 0 if report.passed_all else 2


if __name__ == "__main__":
    raise SystemExit(main())
