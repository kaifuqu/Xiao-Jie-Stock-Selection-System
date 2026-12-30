# 模拟盘设计说明（P2–P6 信号自动买卖）

> 版本：V33.0 · 落地日期 2026-10-17 · 最后校准 2026-12-21（v2026-12-21B 分池买入时点）· 模块目录 `core/paper_trading/`
>
> **【2026-11-17 口径校准说明】** 按用户要求调整卖出规则：
> 止盈由 +8% 改为 **+6%**（整体盈利达到 +6% 无条件卖出）；
> 并**新增「当日涨幅离场」**：相对昨收当日涨幅达到 +6% 即无条件卖出（止盈性质，与持仓盈亏无关），
> 与既有的「当日跌幅离场」（相对昨收 -3%）对称。
>
> **【2026-11-04 口径校准说明】** 本文档此前停留在 V29.3 口径，与实际执行口径已脱节。
> 现按 `config.yaml → paper_trading` 与 `core/paper_trading/` 实际实现校准，
> 涉及：仓位口径（总资产×20% → 固定 5 万/只）、最大持仓（5 → 20 只）、
> 止盈（+15% → +8% → +6%）、止损（按板差异化 → 统一 -3%）、滑点（0 → 0.1%）、
> 最长持有（~~无 → 10 个交易日到期强平~~ → **2026-11-19 用户要求关闭：`max_hold_days: 0` 不启用**）、
> 当日跌幅/涨幅离场（2026-11 新增两条）。
> **口径唯一事实源是 `config.yaml`，本文档只作说明；若两者冲突，以 config.yaml 为准。**

## 0. 一句话

模拟盘把 **P2–P6 的正式信号/产物**当成买入依据，按各自分池时点执行（P3 10:30–14:29、P4 14:30–14:56、P5 次日 09:35 验证后–10:29、P6 中线回踩触发后/P6L 次日 09:26–10:29，P2 保留既有窗口；窗口外只入队）；
之后每 30 秒盯一次现价，按**出场阶梯 v3（ATR 风险预算）**或 legacy 固定规则（整体亏损 3% / 当日跌 3% 全清、整体盈利 6% / 当日涨 6% 全清）出场，强制 T+1，
持仓不再设到期强平（2026-11-19 移除），卖出只按既有出场规则；所有实际买卖成交均推企业微信；
跑满 100 个交易日封板，用战法排行榜回答「哪条战法真的准」。

它不接券商、不下单、不改任何实盘逻辑，只在旁路记一笔账。

## 1. 业务规则（现行口径）

| 项目 | 取值 | 说明 |
| --- | --- | --- |
| 买入来源 | P2–P5 正式信号 + P6 中线 / P6L 产物 | 按分池窗口执行；P5/P6 盘后只入队；P6 中线仅回踩触发候选 |
| 买入时点（v2026-12-21B） | P3 10:30–14:29；P4 14:30–14:56；P5 次日 09:35 早盘验证后–10:29（09:45 兜底，拒绝丢弃）；P6 中线回踩触发后/P6L 次日 09:26–10:29；P2 保留既有窗口 | 窗口外只入队；P5/P6 错过窗口下一交易日同窗重试，超 5 个自然日过期；所有实际买入/卖出成交均推企微 |
| 排除对象 | 观察池、执行层级 C、建议仓位 0%、现价 ≤ 0、非法 pool | 与五池扫描的过滤口径一致 |
| 买入价 | 信号行「现价」+ 滑点上浮（0.1%） | 严格按信号价成交，不做二次过滤 |
| 单票仓位 | **固定 5 万/只**（`position_mode: fixed_amount`） | 与总资产脱钩，向下取整到 100 股整手 |
| 最大持仓 | **20 只** | 超出记 MAX_POSITIONS 跳过 |
| 止损 | 现价 ≤ 买入价 × 0.97 → 100% 清仓 | **所有板统一 -3%**（看买入价，见 §1.1） |
| 止盈 | 现价 ≥ 买入价 × **1.06** → 100% 清仓 | 所有板统一 +6%（2026-11-17 由 +8% 调整） |
| 当日跌幅离场 | 现价 ≤ 昨收 × 0.97 → 100% 清仓 | 相对**昨收**当日跌 3% 无条件卖，浮盈也卖（2026-11-05 新增） |
| 当日涨幅离场 | 现价 ≥ 昨收 × **1.06** → 100% 清仓 | 相对**昨收**当日涨 6% 无条件卖（止盈性质，浮亏也卖；2026-11-17 新增） |
| 最长持有 | **不启用**（`max_hold_days: 0`） | 2026-11-19 用户移除到期强平；卖出只按止损/止盈/当日涨跌/破均线规则 |
| 优先级 | 止损 > 当日跌幅 > 止盈 > 当日涨幅 > 破MA20 > 尾段破MA10 | 同一次 tick 多条件命中时，风险事件优先记录 |
| T+1 | 强制 | 当日买入当日不可卖 |
| 不卖情形 | 停牌（volume=0）、跌停封板、报价无效 | 记跳过流水，下一拍再试 |
| 监控间隔 | 30 秒 | 仅交易时段 09:15–11:30 / 13:00–15:00 |
| 实验期 | 100 个交易日 | 满 100 日后停止新开仓，已有持仓继续按规则退出 |
| 买入限制 | 不受企微开关、不受 Top3 限制 | 模拟盘要吃全量正式信号才有统计意义 |

### 1.1 为什么是固定金额 / 20 只 / 统一 ±3%/+6%（另有当日 ±3%/+6% 离场线）

- **固定金额而非总资产比例**：20 只票若各占总资产 20%，总敞口 400%，
  收益率会被放大数倍且不可横向比较。改为每只固定 5 万、同时最多 20 只，
  总敞口恰好 100%，**每只票的风险敞口一致** → 1–2 个月后按战法横向比较收益才有意义。
- **统一 ±3%/+6% 而非按板差异化**：创业板/科创板若止损更宽（如 -5%），
  天然显得更优，会**污染战法归因**。统一阈值让不同板块的胜率可比。
- **两条「当日涨跌幅」离场线**：`day_drop_exit_pct=-3` / `day_rise_exit_pct=+6`
  看的是相对**昨收**的当日涨跌，与持仓成本盈亏无关 —— 止损/止盈看「买入价」，
  这两条看「今天这只票跑得有多差/多猛」。目的：当天走坏先出来，当天涨猛先落袋。
- **`position_pct` 仍保留**：仅当 `position_mode: pct` 时生效（向后兼容），默认不用。

### 1.2 到期强平（已关闭，2026-11-19）

`max_hold_days: 0`（`config.yaml → paper_trading`）。用户要求移除「持满 N 个交易日强制平仓」，
卖出只按原有规则：-3% 止损 / +6% 止盈 / 当日 -3% 离场 / 当日 +6% 离场 / 破 MA20 / 尾段破 MA10。

> 引擎与回测（`core/stop_rule_backtest`）共用同一份配置，语义一致：
> `max_hold_days <= 0` = 不启用到期强平；若将来要恢复，把 `max_hold_days` 设回正数即可
> （按**交易日**而非自然日计数，避免周末/长假把持仓拖成 14 天才强平）。

### 1.3 P6L 中长期池专属出场（按 `strategy_id` 生效，2026-12-18）

- **识别**：`engine._is_p6l_position(pos)` 从仓位 `strategy_ids` 识别 `P6L-` 前缀（`P6L-01..04`）。其它池（P2–P5、旧 P6 中线 `P6-01/02/03`）完全不受影响。
- **专属规则**：P6L 仓位**只认 MA60 破位**——现价 < 截至昨日收盘的 60 日均线 → 100% 清仓（`exit_reason=P6L_MA60_BREAK`，`exit_mode=p6l`，归因腿标签 `MA60_P6L`）。
- **不适用**：ATR 阶梯 / 固定止损 / 止盈 / 当日涨跌两线 / MA20 / MA10 尾段 / 到期强平 对 P6L 仓位不生效。
- **安全边界**：仍受 T+1、跌停锁、停牌、熔断全清与既有买入门禁约束；MA60 取不到（≤0）时不误杀。
- **配置**：`paper_trading.p6l_ma60_exit_enabled`（默认 `true`）、`p6l_ma60_period`（默认 `60`）；关闭即恢复常规出场（可回滚）。
- **买入/接入**：P6L 4 子池产物 → `core/paper_trading/p6_longterm_bridge.py` → `on_signals("p6_longterm", rows)`；daemon 20:15 每日喂入；`paper_trading.enabled` 仍为总开关。

## 2. 费用口径

按 A 股市场通行参数配置（属于市场通行值，不是官方核验结论，如券商实际费率不同请改 config.yaml）：

| 费用项 | 费率 | 方向 | 备注 |
| --- | --- | --- | --- |
| 佣金 | 成交额 × 0.03%，最低 5 元/笔 | 买卖双边 | 各家券商不同 |
| 印花税 | 成交额 × 0.05% | 仅卖出 | 证管费 / 经手费已含在佣金内，不重复计 |
| 过户费 | 成交额 × 0.001% | 买卖双边 | |
| 滑点 | **0.1%** | 买入上浮 / 卖出下调 | A 股小盘股实盘约 0.1%；调整后按 0.01 元 ROUND_HALF_UP 取整 |

配置位置：`config.yaml → paper_trading.fee`，实现位置 `core/paper_trading/fees.py`。

## 3. 架构

    五池扫描 (P3/P4)
      └─> auto_sniper_daemon._paper_on_signals_safe()      # 薄调用点
            └─> core/paper_trading/daemon_hooks.paper_on_signals_safe()
                  └─> engine.on_signals()                  # 过滤 → 排序 → 买入

    每 30 秒（交易时段）
      └─> auto_sniper_daemon._job_paper_positions_tick()
            └─> daemon_hooks.paper_tick_job()
                  └─> engine.on_tick()                    # 止损 / 当日跌幅 / 止盈 / 当日涨幅 / T+1 / 异常行情

    15:05 收盘
      └─> auto_sniper_daemon._job_paper_daily_settle()
            └─> daemon_hooks.paper_settle_job()
                  └─> engine.daily_settle()               # 写日净值 + 推进实验进度

    08:40 开盘前
      └─> auto_sniper_daemon._job_paper_init()
            └─> daemon_hooks.paper_init_job()             # 建表 + 初始化账户

    UI（只读）
      └─> ui/pages/1_模拟盘.py
            └─> ui/paper_trading_panel.render_paper_trading_panel()
                  └─> reporting.build_snapshot()          # 只读 DuckDB

模块清单：

| 文件 | 职责 |
| --- | --- |
| `config.py` | 读 config.yaml 的 paper_trading 段 + 安全默认值 |
| `fees.py` | 佣金 / 印花税 / 过户费 / 滑点计算 |
| `schema.py` | 四张表 DDL + 唯一索引 + 自检 |
| `store.py` | 读写封装（write_transaction / read_query） |
| `engine.py` | 买卖判定、T+1、涨跌停、结算 |
| `reporting.py` | 只读快照 + 战法排行榜聚合 |
| `daemon_hooks.py` | 守护进程挂钩，异常全吞 |

## 4. 数据表

| 表 | 主键 | 说明 |
| --- | --- | --- |
| `paper_account` | account_id | 单例账户：现金、状态、实验进度 |
| `paper_position` | (account_id, code) | 只存未平仓持仓 |
| `paper_order` | order_id，client_order_id 唯一索引 | append-only 流水账，含 SKIP 记录 |
| `paper_equity_daily` | (account_id, trade_date) | 每日收盘一行净值 |

client_order_id 格式：`PAPER_MAIN|代码|BUY|YYYYMMDD|序号`。
唯一索引兜底幂等 —— 同一批信号重放不会重复买入。

## 5. UI

独立一级页面：`ui/pages/1_模拟盘.py`（Streamlit 原生 multipage，左侧导航栏直接切）。

V29.3 变更：原先挂在 ui/app.py 底部的 expander 已移除。大屏每次 rerun 都很重，
持仓表需要「随时可查 + 独立刷新」，独立成页更合适。主页面保留一行指引。

面板包含 6 块：

1. **账户总览卡**：总资产 / 现金 / 市值 / 持仓盈亏 / 今日盈亏 / 累计费用 / 实验进度
2. **当前持仓表**：买入价、现价、股数、净成本、浮动盈亏、仓位占比、距止损 %、距止盈 %、持有天数
3. **已平仓记录**：净收益、收益率、持有天数、出场原因
4. **战法排行榜**（100 日实验的核心产出）
5. **日净值表 + 净值曲线**
6. **费用汇总**

## 6. 战法排行榜口径

- signal_count = 已平仓笔数 + 当前持仓数（同一票只计一次）
- closed_count = 已平仓笔数
- win_rate = 净收益 > 0 的平仓占比（只有平仓样本参与）
- total_pnl / avg_pnl / median_pnl 一律含费用
- 一个信号可能命中多个原子战法 → 各战法样本相互重叠，累计盈亏不可相加
- closed_count < 10 标「样本不足」，不作可信排名

## 7. 开关与运维

```yaml
# config.yaml —— 【2026-11-04 已按现行实现校准】
paper_trading:
  enabled: true    # 改为 true 并重启 daemon 才会自动买卖
  initial_capital: 1000000.0   # 初始模拟资金（100万 = 20只 × 5万）
  # 仓位口径：固定金额/只，与总资产脱钩，保证 20 只票风险敞口一致 → 战法收益可横向比较
  position_mode: fixed_amount  # fixed_amount | pct
  fixed_amount_per_position: 50000.0   # 每只 5 万
  position_pct: 0.20          # 仅 position_mode=pct 时生效（向后兼容）
  max_positions: 20            # 最多同时持有 20 只
  stop_loss_pct: -3.0          # 止损 -3%（所有板统一；看买入价）
  take_profit_pct: 6.0         # 止盈 +6%（所有板统一；看买入价，2026-11-17 由 8% 调整）
  day_drop_exit_pct: -3.0      # 当日跌幅离场（相对昨收；0=关闭，负数启用）
  day_rise_exit_pct: 6.0       # 当日涨幅离场（相对昨收；0=关闭，正数启用；2026-11-17 新增）
  max_hold_days: 10            # 最长持有 10 个交易日，到期强平；<=0 不启用
  enforce_t_plus_1: true       # T+1：当日买入次日才可卖
  lot_size: 100                # 整手股数
  slippage_pct: 0.1            # 滑点 %：买入上浮/卖出下调
  cohort_days: 100             # 实验交易日数；满 100 日后停止新开仓
  monitor_interval_sec: 30     # 持仓阈值监控间隔（交易时段）
  fee:
    commission_rate: 0.0003    # 佣金 万3
    commission_min: 5.0        # 最低 5 元/笔
    stamp_tax_rate: 0.0005     # 印花税 万5（卖出单边）
    transfer_fee_rate: 0.00001 # 过户费 十万分之一（双边）
```

注意事项：

- 与主库同库，遵守 DuckDB 单写者约束：UI 与 daemon 不能同时跑。
- 模拟盘全部走 data.db_core 连接层，不另开连接，不破单写者规则。
- 所有 daemon 挂钩点都 try/except 兜底，模拟盘异常不会打断五池扫描和企微推送。

### 7.1 买卖企微推送（2026-12-18，含 P6/P6L）

| 项 | 说明 |
| --- | --- |
| 买入推送 | `on_signals` 末尾调 `_notify_paper_buys_safe(pool, details, cfg)`；覆盖 p2/p3/p4/p5/panel/p6_midterm/p6_longterm。字段：股票(代码)/成交时间/买入价/股数/金额/出场规则或止损止盈/战法/剩余现金 |
| 卖出推送 | `on_tick` 事务后按 `sold_details` 的 `pool` 分组调 `_notify_paper_sells_safe(pool, sells, cfg)`；ATR 分腿与 legacy 全额都收集。字段：股票(代码)/卖出价/股数/金额/盈亏及收益率/出场原因(中文)/持有天数/战法/剩余现金 |
| P6L 专属口径 | P6L 仓位买入推送显示「P6L 专属 MA60 破位清仓（不走固定止损/止盈）」；`P6L_MA60_BREAK` → 「P6L 破 MA60（专属出场）」 |
| 开关 | `paper_trading.notify_buys`（默认 true）、`paper_trading.notify_sells`（默认 true）+ `notification.enabled` + `wechat_webhook_url` + 企微总控 |
| 实现 | `_format_paper_sell_message()`（纯函数，可单测）、`_notify_paper_sells_safe()`、`_notify_paper_sells_out()`；异常全吞、`push_markdown_async` 非阻塞 |
- maintenance_mode=true 时模拟盘任务全部跳过。

## 8. 测试

```powershell
# 端到端回归（隔离临时 DuckDB，不碰主库）
D:\xiaojie\_pyenv\venv\Scripts\python.exe tools\_test_paper_trading.py

# 模块自检（需要 PYTHONPATH 指向项目根）
$env:PYTHONPATH = "D:\xiaojie"
D:\xiaojie\_pyenv\venv\Scripts\python.exe core\paper_trading\fees.py
D:\xiaojie\_pyenv\venv\Scripts\python.exe core\paper_trading\schema.py
D:\xiaojie\_pyenv\venv\Scripts\python.exe core\paper_trading\store.py
D:\xiaojie\_pyenv\venv\Scripts\python.exe core\paper_trading\engine.py
D:\xiaojie\_pyenv\venv\Scripts\python.exe core\paper_trading\reporting.py
D:\xiaojie\_pyenv\venv\Scripts\python.exe core\paper_trading\daemon_hooks.py
```

回归覆盖 17 项：建表幂等 / 买入整手与费用 / 重复信号去重 / 信号过滤 /
止损止盈阈值边界与当日 ±涨跌幅离场 / T+1 / 停牌与跌停不卖 / 涨停买入过滤生产链集成 /
现金不足与不足一手 / 最大持仓上限 / 日净值幂等与资金恒等式 / 排行榜聚合 /
排行榜边界 / 开关关闭与重放幂等 / 板块涨跌停幅度 / UI 快照字段完整。

> 【2026-11-17】阈值断言已对齐现行口径：止盈 +6%（由 +8% 调整）、止损 -3%、
> 当日跌幅 -3% / 当日涨幅 +6% 无条件离场，固定 5 万仓位含 0.1% 滑点。

## 9. 已知限制

- 模拟盘不判断成交容量：涨停封板时买入仍会成交（现实中可能买不到）。
- 止损止盈按 30 秒采样判定，不是逐笔；极端行情下实际成交价可能偏离阈值。
- 卖出不做部分减仓，符合需求中「100% 抛出」的要求。
- 战法排行榜在样本重叠时不可把各战法盈亏相加。
- 费用参数为市场通行值，未从官方公告核验，按实际券商费率调整即可。

## 10. 2026-12-20 模拟盘清零与每日持仓推送

- 2026-12-20 执行 `tools/reset_paper_simulation.py --confirm --start-date 20261221`：清空 `paper_position` / `paper_order` / `paper_equity_daily` / `paper_pending_signal` / `paper_capital_event`；账户 `initial_capital/start_cash/cash=3,000,000`、`trading_day_index=0`、`start_date=20261221`、`last_equity_date=NULL`。
- 同步清空旧信号/策略统计 9 张表（`signal_log` / `signal_strategy_ledger` / `signal_pnl` / `signal_scorecard` / `strategy_effectiveness` / `signal_log_quarantine` / tscode 备份 / `p3_first_trigger_snapshot`）和旧推送/风控状态（paper `_push/_backfill`、`strategy_audit`、`strategy_brief_push`、`strategy_effectiveness_*`、`strategy_weight_recommendation`、`strategy_stop`、`project_stop`、`intraday_breaker`、`cb_state`）；`go_live_gate` 重置为无样本且 `allowed=false`，新观察期首次盘后可正常推送。
- 新观察期自 **2026-12-21** 起约 2 个月（计划评估日 2027-02-20 前后）；期间只做模拟仓，不投入真金白银，暂不改参数/权重/止损止盈。
- **每日 P2–P6 持仓推送**：`notify_paper_review` 的 `build_payload()` 新增 `positions`（含代码、名称、池、股数、成本、现价、市值、浮盈、收益率）与 `n_positions`；`format_paper_review()` 输出「📦 当前持仓（P2–P6，N只）」并按 P2 / P3 / P4 / P5 / P6中线 / P6长线分组列出全部在仓。买入/卖出成交推送沿用 7.1（覆盖 P2–P6，含 P6L）。

## 11. 观测与数据治理接入（2026-12-20）

- `core/observation/passport.py` 为每条数据/信号/复盘提供数据护照，记录来源、源时间、采集时间、交易日、复权、覆盖率、回退链、缺失字段和 `quality_status`。
- 模拟盘 `_on_signals_tx()` 在风险/评分/现金等门禁前增加数据护照硬闸：`stale` 只允许观察，`incomplete/invalid` 拒绝 `buy`；`XJ_DATA_PASSPORT_STRICT=1` 时无护照也拒绝。
- `data/signal_logger.py` 落库信号时写护照侧车与 `candidate` 证据生命周期；`core/observation/evidence.py` 管理未确认/待确认/候选/已确认/失效/数据不足/过期状态与版本快照。
- 盘后复盘 payload 输出 `data_passport` 和 `market_snapshot`；每日市场快照由 `tools/market_snapshot.py` 生成，含宽度、涨跌停、连板高度、成交前排和题材时间线。
- 70 条策略卡片由 `tools/strategy_cards.py` 生成 `docs/STRATEGY_CARDS.md` 与 `data/runtime/state/strategy_cards.json`；多平台热榜特征和受控 AI 研究入口只读，不可作为买入放行依据。

## 12. 市场环境快照与数据状态分层（2026-12-21）

- `core/observation/market_context.py` 每日收盘后生成只读市场环境 JSON，包含宽度、涨跌停/炸板、连板高度、成交前排、行业/题材、异动时间线、全球指数与宏观风险；不参与下单。
- `core/observation/data_status.py` 将数据异常与“无信号”分开：数据不足、过期、降级、覆盖率不足、质量异常均不计作 `no_signal`。
- daemon 20:22 写 `market_context.json` / `market_snapshot.json`，20:28 刷新策略卡片；15:10 复盘读取并展示上一交易日环境快照。
- `data_sources.py` 仅暴露配置/健康状态，不输出密钥；`ui/pages/5_数据源健康.py` 提供只读查看页面。

## 13. 双轨数据护照与实时观测隔离（2026-12-30）

- **门禁不变**：模拟盘开仓仍以 `data/runtime/state/data_passport_current.json`（daemon `_save_current_data_passport()` 按收盘 `daily_data` 生成）为唯一权威；`evaluate_passport(expected_trade_date=today)` 日期不匹配即 `data_insufficient`，`_on_signals_tx()` 的 `DATA_PASSPORT` 硬闸拒绝新开仓。
- **新增实时观测轨**：`live_panel/rt_breadth.py` 盘中每 120 秒全市场采样 5932 只腾讯行情，输出 `live_panel/cache/rt_breadth.json` 的 `rt_passport`（`allow_buy: null`、`observation_ok`）与实时宽度（涨停/跌停/炸板/封板率/连板/昨涨停溢价）；看板顶栏与「数据护照 · 市场宽度」卡双轨并列显示。
- **隔离铁律**：实时观测不写主库、不写门禁护照、不改任何模拟盘买卖判定；盘中 P3/P4 出信号但若当日日线未落库，仍会被 `DATA_PASSPORT` 拦截（2026-12-30 午后实测成交 0 即此保护生效）。19:45 晚间增量成功后 `_save_current_data_passport()` 自动把门禁护照更新到当日，后续买入才放行。

