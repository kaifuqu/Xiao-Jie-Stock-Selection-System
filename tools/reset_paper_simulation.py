# -*- coding: utf-8 -*-
"""tools/reset_paper_simulation.py — 清零模拟盘与旧策略统计（观察期重启用）

用法（必须先停止 daemon/supervisor，DuckDB 单写者约束）：
    .\\_pyenv\\venv\\Scripts\\python.exe tools\\reset_paper_simulation.py --confirm --start-date 20261221

范围（不触碰 daily_data / 指数 / 行业 / 股票基础 / P1/P6 产物）：
  · 模拟盘：paper_account(复位) / paper_position / paper_order / paper_equity_daily
            / paper_pending_signal / paper_capital_event
  · 策略统计与信号历史：signal_log / signal_pnl / signal_scorecard /
            strategy_effectiveness / signal_strategy_ledger
            / signal_log_quarantine / signal_log_tscode_backup
            / signal_strategy_ledger_tscode_backup / p3_first_trigger_snapshot
  · 运行时快照：paper_*_push/backfill、strategy_audit.json、strategy_brief_push.json、
            data/strategy_effectiveness_*.json/.md、strategy_weight_recommendation.json
  · 旧模拟衍生风控：strategy_stop / project_stop / intraday_breaker / cb_state 状态文件；
            go_live_gate 重置为「新观察期无样本、保持不放行」

设计：默认只打印计划（dry-run），只有显式 --confirm 才写入；每张表 DELETE，
保留表结构；异常整体回滚。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

STAT_TABLES = (
    "signal_strategy_ledger",
    "signal_pnl",
    "signal_scorecard",
    "strategy_effectiveness",
    "signal_log",
    "signal_log_quarantine",
    "signal_log_tscode_backup",
    "signal_strategy_ledger_tscode_backup",
    "p3_first_trigger_snapshot",
)

STATE_FILES = (
    "data/runtime/state/paper_review_push.json",
    "data/runtime/state/paper_attribution_push.json",
    "data/runtime/state/paper_buy_backfill.json",
    "data/runtime/state/strategy_audit.json",
    "data/runtime/state/strategy_brief_push.json",
    "data/runtime/state/strategy_stop.json",
    "data/runtime/state/project_stop.json",
    "data/runtime/state/intraday_breaker.json",
    "data/runtime/state/cb_state.json",
    "data/runtime/state/daily_pulse_push.json",
    "data/strategy_effectiveness_ui_snapshot.json",
    "data/strategy_effectiveness_one_shot.json",
    "data/strategy_effectiveness_one_shot.md",
    "data/strategy_weight_recommendation.json",
)


def _counts(con) -> dict:
    out = {}
    for t in STAT_TABLES:
        try:
            out[t] = int(con.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0])
        except Exception:
            out[t] = None
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="清空模拟盘与旧策略统计（观察期重启）")
    ap.add_argument("--confirm", action="store_true", help="确认执行（否则只打印计划）")
    ap.add_argument("--start-date", default="20261221", help="观察期首日 YYYYMMDD；默认 20261221")
    ap.add_argument("--initial-capital", type=float, default=None, help="默认读 config.yaml paper_trading.initial_capital")
    args = ap.parse_args()

    from core.paper_trading import store
    from core.paper_trading.config import load_config
    from core.paper_trading.reset import reset_experiment

    cfg = load_config()
    cap = float(args.initial_capital if args.initial_capital is not None else cfg.initial_capital)
    start = str(args.start_date or "").strip() or None

    if not args.confirm:
        @store.write_transaction
        def _dry(con):
            return _counts(con)
        counts = _dry()
        print("[reset_paper_simulation] DRY-RUN（加 --confirm 才执行）")
        print(json.dumps({"start_date": start, "initial_capital": cap, "stats_tables_before": counts}, ensure_ascii=False, indent=2))
        return 0

    # 1) 模拟盘账本（reset_experiment 自己开事务）
    res = reset_experiment(confirm=True, initial_capital=cap, start_date=start)
    if not res.get("ok"):
        print("[reset_paper_simulation] reset_experiment 失败:", res, file=sys.stderr)
        return 1

    # 2) DuckDB 已知行为：signal_log 同时有主键索引 + 冗余唯一索引时，全表 DELETE
    # 会在 COMMIT 时报 "Failed to delete all rows from index"。DROP INDEX 必须单独提交，
    # 不能与 DELETE 放在同一事务；删除完成后再单独重建索引。
    @store.write_transaction
    def _drop_signal_log_index(con):
        con.execute("DROP INDEX IF EXISTS signal_log_uk_v29")

    @store.write_transaction
    def _wipe(con):
        before_counts = _counts(con)
        for t in STAT_TABLES:
            try:
                con.execute(f'DELETE FROM "{t}"')
            except Exception as e:  # 表不存在时忽略
                print(f"[reset_paper_simulation] skip table {t}: {e}")
        after_counts = _counts(con)
        return before_counts, after_counts

    @store.write_transaction
    def _recreate_signal_log_index(con):
        con.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS signal_log_uk_v29 "
            "ON signal_log(trade_date, pool, ts_code)"
        )

    _drop_signal_log_index()
    try:
        before_counts, after_counts = _wipe()
    finally:
        _recreate_signal_log_index()

    # 3) 运行时快照/去重标记（含旧模拟衍生的止血阀/止损/熔断状态）
    removed = []
    for rel in STATE_FILES:
        p = ROOT / rel
        if p.exists():
            try:
                p.unlink()
                removed.append(rel)
            except Exception as e:  # noqa: BLE001
                print(f"[reset_paper_simulation] 删除失败 {rel}: {e}")

    # 4) 实盘门禁保持 fail-closed：清零后旧指标不再展示，也不允许真钱放行
    gate_rel = "data/runtime/state/go_live_gate.json"
    gate_path = ROOT / gate_rel
    old_thresholds = {}
    try:
        if gate_path.exists():
            old_thresholds = json.loads(gate_path.read_text(encoding="utf-8")).get("thresholds") or {}
    except Exception:  # noqa: BLE001
        old_thresholds = {}
    gate = {
        "allowed": False,
        "checked_at": store.now_bj().strftime("%Y-%m-%d %H:%M:%S"),
        "reasons": ["2026-12-20 模拟盘与策略统计清零：新观察期尚无样本，实盘门禁保持关闭"],
        "metrics": {
            "n_trades": 0, "independent_days": 0, "avg_pnl_pct": None,
            "avg_pnl_pct_optimistic": None, "win_rate": None, "profit_factor": None,
            "ci_lower_95": None, "ci_basis": "per_trade", "caliber": "pessimistic",
            "poll_lag_slippage_pct": 0.0, "max_strategy_pnl_share": 0.0,
        },
        "red_cards": [],
        "sample_ok": False,
        "strategy_id_era": "current",
    }
    if old_thresholds:
        gate["thresholds"] = old_thresholds
    try:
        gate_path.parent.mkdir(parents=True, exist_ok=True)
        gate_path.write_text(json.dumps(gate, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        print(f"[reset_paper_simulation] go_live_gate 重置失败: {e}")

    print(json.dumps({
        "ok": True,
        "start_date": start,
        "initial_capital": cap,
        "paper_reset": res.get("cleared"),
        "stats_tables_before": before_counts,
        "stats_tables_after": after_counts,
        "removed_state_files": removed,
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
