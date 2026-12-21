# 小杰选股系统全仓审计 · 2026-12-21（资深交易与架构视角）

> 范围：`auto_sniper_daemon.py`、`core/`（策略/扫描/模拟盘/观测/通知/验证）、`data/`（数据层与同步）、`ui/`、`tools/`、`verify_system.py`、配置与运行入口。
> 目标：剔除真正的鸡肋，保留可验证的主链，配合「P2–P6 全部运行约两个月，再按战法收益优胜劣汰」的实验；不构成投资建议，不承诺回本。

## 1. 结论先行

系统目前不是“缺策略”，而是“证据工程和入场时点还没统一”：

| 层 | 判断 | 行动 |
| --- | --- | --- |
| P2–P6 扫描与信号落库 | 主链，保留 | 不删策略；继续同一套评分、止损、T+1、费用口径 |
| 模拟盘买入执行 | 原先是 P2/P3/P4 盘中直接买、P5/P6 盘后/次日竞价买，与你的 11:00/14:30 主张冲突 | 已统一接入买入时间窗：11:00 前只入待执行队列，11:00–14:30 常规，14:30–14:57 优先；14:57 后不追买 |
| 卖出与风控 | 已较完整（ATR 阶梯/固定止损/破均线/熔断/冷却/行业上限） | 本轮不改卖出参数，避免同期多变量污染战法比较 |
| 归因与判卷 | 原有按战法归因，但缺“战法 × 买入时段”的稳定性 | 已把买入时段写入持仓/买卖流水并进入归因：`before_1100` / `regular_1100_1430` / `priority_1430_1457` |
| 独立 Agent 研究层（`agent_worker.py`、`core/agent/`） | 与 P2–P6 主链分离，未启动/研究用，部分依赖开关关闭 | **先隔离、不删**：属研究资产，不占主链；待两个月后确定是否继续投入 |
| 历史/一次性文件 | `start_agent_worker.bat.disabled`、旧仓位系统历史报告无引用 | 已清理；`config.yaml.bak.*` 被 .gitignore 忽略，本地清理 |
| 研究候选工具（`research_*`、`p6_*_to_paper`、`weekly_aggregate` 等） | 低引用、非主循环入口 | **保留为研究工具，不接入主链**；不要一上来全删，避免误删有价值的前瞻实验并破坏可追溯性 |
| 已失效配置块 | `paper_trading.regime_brake` 只有配置字段，扫描侧 `core/regime_brake` 另有实现，二者不是同一入口；容易误以为生效 | 已移除误导性 `paper_trading.regime_brake` 配置块（保留扫描侧独立 shadow 实现与开关） |

**原则：策略代码不删、编号不改、阀值不动；只动执行时间纪律、归因可读性、真实无用文件和误导性配置。**

## 2. 买入时间窗（本次已落地）

用户口径：**11:00 前不买；14:30 后重点买**。实现为统一执行门禁，而不是在每个策略里打补丁：

- 09:30–10:59：正式信号照常产出、落库、推送；模拟盘只写入 `paper_pending_signal`，不建仓。
- 11:00–11:30、13:00–14:30：常规买入窗口，允许按可用实时/快照价成交。
- 14:30–14:57：优先买入窗口（P5/P6 次日待执行队列只在这个窗口首次执行；当日 P2–P4 积压也可成交）。
- 14:57 后：不再开新仓；已有持仓卖出/止损不受限制。
- 价格追高保护：相对原始信号价上涨超过 `entry_max_chase_pct`（默认 3%）的待执行项丢弃，避免 11:00 后发现已拉高才买。
- 一键回退：`config.yaml → paper_trading.entry_window_enabled: false`，或测试中 `PaperTradingConfig(entry_window_enabled=False)`。
- P5/P6：盘后只入队，次日 **14:30–14:57** 优先窗执行；不再 09:26 集合竞价买入。
- 买入时段随 `paper_position.entry_phase`、`paper_order.entry_phase` 落库；`paper_order` 卖出流水继承建仓时段；归因新增 `by_entry_path`。

## 3. 两个真实鸡肋/冗余项

1. `paper_trading.regime_brake` 块：在该位置没有任何运行时消费者（扫描侧另有 `core/regime_brake.py` 的独立 shadow 入口），留在配置里会让人误判“环境刹车已执行”。本次移除。
2. `start_agent_worker.bat.disabled`、`shang_xian_qian_quan_liang_ti_jian_bao_gao_20261018.md`：无任何脚本/文档引用，属于历史残留；已删除。

## 4. 可以继续优化（不在此刻改动交易阀值）

- **独立 Agent 研究层**：`agent_worker.py` 与 `core/agent/` 24 个模块不在 P2–P6 主链，当前开关未默认启用。建议先选保留（不删），两个月后只保留有 walk-forward 证据的 1–2 个研究模块。
- **P3 `p3_delay_mode` 旧延迟**：新时间窗已覆盖 11:00 前的延迟需求；`p3_delay_mode` 的 09:30–09:45 旧逻辑可在大版本清理时合并，先不删除以免影响历史 `p3_delay_log` 复现。
- **信号/订单 JSON 过大**：`entry_signal_json` 存完整扫描行，含大量调试字段；可在两个月实验结束后只保留归因必需字段，减少 DuckDB 体积。
- **阈值/权重**：`config.yaml` 中仍有大量策略阈值，当前不应在同一观察期内边跑边调；建议到观察期结束按预注册做单变量实验。
- **候选研究工具**：`tools/research_*`、`tools/p6_*_to_paper.py`、`tools/exit_gate_shadow_diff.py`、`tools/weekly_aggregate.py` 等是低频研究入口，保留但不接入 daemon。

## 5. 两个月实验纪律（可执行）

- 起点：2026-12-21（本次观察期 `rule_version=v2026-12-21A`），观察窗口实测 38 个交易日到 2027-02-19（2027-02-20 非交易日）。
- 所有 P2–P6 策略照常产生信号与模拟盘交易；不因短期榜单删策略、改阈值或重编号。
- 每周只读四张表：`signal_log/signal_pnl`（全量信号）、`paper_order`（已成交）、`paper_position`（持仓）、归因输出（按战法和买入时段）。
- 至少 20 笔才看胜率，60 笔且 Wilson 95% 下界 > 0 才具备“可裁断”资格；38 个交易日内只做冒烟与筛错，**不做最终统计判卷**。
- 两个月后按同一口径比较：净收益（含佣金/印花税/过户费/滑点）、期望值、最大回撤、换手成本、样本独立日、PAYOFF、beta/alpha；同时比较 `regular_1100_1430` 与 `priority_1430_1457` 两个买入时段。
- 不投真钱；不在观察期内因单个战法短期波动做“优胜劣汰”。

## 6. 工程验证口径

- 入口与买卖：新增 `core/paper_trading/entry_window.py`；`engine.py` 接入通用待执行队列；`daemon_hooks.py` 的持仓监控周期会刷新到期队列。
- 回退：关闭 `entry_window_enabled` 即回到旧 P5 竞价/盘中即时买入口径；不需要回滚代码。
- 数据兼容：旧持仓/订单的 `entry_phase` 为空，按 `buy_time/order_ts` 回退计算，历史归因不丢失；新表列通过幂等迁移补齐。

## 7. 本次清理记录

- 删除：`start_agent_worker.bat.disabled`、`shang_xian_qian_quan_liang_ti_jian_bao_gao_20261018.md`（均无引用）。
- 删除本地：`config.yaml.bak.20260616_deadkeys`（.gitignore，无引用）。
- 移除配置：`paper_trading.regime_brake` 误导性配置块（代码侧 `core/regime_brake` 保留）。
- 保留：主策略、所有研究工具、Agent 层、影子观测与日志，不删除任何策略代码。

*本文件为内部工程与交易研究记录，不构成投资建议；不承诺收益或回本。*
