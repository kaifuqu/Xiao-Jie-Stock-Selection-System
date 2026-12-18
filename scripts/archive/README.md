# scripts/archive — 一次性/回归/探针脚本归档区

本目录存放**不属于运行时主链**的一次性工具：`_test_*`、`_smoke_*`、`probe_*`、`replay_*`、
`patch_*`、`_rerun_*`、`ab_*`、`_e2e_*` 等。它们由 `tools/` 归档而来，目的是让主仓"一个人能看懂"，
**不改变任何运行时/交易行为**。

## 为什么能安全归档
- 这些脚本**不被任何保留模块 import**（归档前做过全仓 import 图分析 + 硬断言：0 违规）。
- 也不被 `.bat` / 调度 / UI 直接调用（`.bat` 实际调用的是 `system_health`、`restart_daemon_clean`、
  `manual_supervisor`、`weekly_db_maintenance_orchestrated`、`p4_tail_calibration` 等——它们仍在 `tools/`）。

## 保留在 tools/ 的白名单（不要归档）
`db_inspector, system_health, sentiment_shadow_eval, weekly_aggregate, theme_heat, _ro_conn,
restart_daemon_clean, manual_supervisor, weekly_db_maintenance_orchestrated, p4_tail_calibration,
strategy_audit, preregister, validate_release, p6_midterm, validate_agent_output,
regime_gate_switch_readiness, backup_snapshot, config_snapshot, build_docs,
run_stop_rule_backtest, daemon_watchdog, shadow_report, twr_replay`

## 如何回滚（任选其一）
- 单个还原：`git checkout <commit>~1 -- tools/<文件名>.py`
- 全部还原到归档前：`git revert <本次归档commit>`
- 本地暂未提交时：`git restore --staged --worktree tools scripts/archive`

## 用法
归档后的脚本一般不再需要。如需临时复用，从 `scripts/archive/` 拷回 `tools/` 或直接
`python scripts/archive/<脚本>.py`（注意其相对路径/数据目录假设可能已不适用）。
