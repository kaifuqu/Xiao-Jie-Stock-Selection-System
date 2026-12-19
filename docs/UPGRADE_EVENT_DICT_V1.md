# UPGRADE_EVENT_DICT_V1 — 事件类型字典 v1（H3 避雷 veto，影子研究用）

> 依据：`docs/FINAL_UPGRADE_PLAN_20261218.md` §5.4 H3 / §3.3 12-30 任务｜建立：2026-12-19
> 数据源：**独立研究库 `research/quant_research.duckdb`**（不读主库、不碰 daemon / config.yaml）
> 用途：H3「负面事件避雷 veto」的**影子回放**（只研究、不自动进入交易路径）
> 一切日期取 **公告日 `ann_date`（PIT，先于事件可知）**，不得用报告期/当前状态回填历史。

## 1. 事件字典 v1（负向 = veto 候选）

| event_type | 来源表 | 代码字段 | 事件日字段 | 触发条件（v1 阈值） | direction | strength |
|---|---|---|---|---|---|---|
| `name_st` | `namechange` | `ts_code` | `coalesce(ann_date, start_date)` | 名称含 `ST` / `*ST` / `退` | negative | 3 |
| `unlock_share_float` | `share_float` | `ts_code` | `ann_date` | `float_ratio ≥ 0.05`（5%；小数口径 0.0878=8.78%） | negative | 2（≥0.10 → 3） |
| `holder_reduce` | `stk_holdertrade` | `ts_code` | `ann_date` | `in_de='DE'` 且 `change_ratio ≥ 1.0`（%） | negative | 2（≥3.0% → 3） |
| `earnings_warning_negative` | `forecast` | `ts_code` | `ann_date` | `type ∈ {首亏, 续亏, 预减, 略减, 增亏}` | negative | 2（首亏/续亏 → 3） |
| `dividend_cancel` | `dividend` | `ts_code` | `ann_date` | `div_proc ∈ {停止实施, 未通过}` | negative | 1 |

## 2. 正向 / 中性事件（不入 veto；供 H2 与记录）

| event_type | 来源表 | 事件日 | 触发条件 | 方向 |
|---|---|---|---|---|
| `earnings_surprise_positive` | `forecast` | `ann_date` | `type ∈ {预增, 扭亏, 略增, 续盈}` 且 `p_change_min ≥ 30`（%）或 `扭亏` | positive（H2 输入） |
| `express_positive` | `express` | `ann_date` | `n_income/yoy_net_profit − 1 ≥ 30%`（上年同期为正） | positive（H2 输入） |
| `fina_yoy_positive` | `fina_indicator` | `ann_date` | `netprofit_yoy ≥ 30`（%） | positive（H2 输入） |
| `dividend` | `dividend` | `ann_date` | `div_proc='实施'` 且 `cash_div_tax>0` | 中性（用于红利税口径） |

## 3. 回放口径（影子，不 enforce）
- 窗口：`lookback_days = 30`（建仓日 `entry_date` 前 30 个自然日内、`事件日 ≤ entry_date` 的该股票负向事件命中 → 该笔交易「会被 veto」）。
- 评估：复用 `core.validation.veto_shadow.evaluate_veto(trades, events, lookback_days=30)`，输出：
  `n_vetoed / avoided_loss_pct / missed_gain_pct / net_avoided_pct / veto_precision / baseline_loss_rate / by_event_type`。
- 交易样本：`tools/research_lowturnover_candidate.py`（H1 v1）月度组合的逐笔交易（含费用/滑点/红利税；`pnl_pct` 为百分比）。
- 剧本：只写 `research/event_veto_shadow_result.json`，**不写主库、不改 config、不进买卖路径**；是否 enforce 需预注册 + 影子差集显著（独立日≥60 + FDR/DSR 过线）后由人决定。

## 4. 数据可得性（2026-12-19 实测，研究库）
- `share_float` 707,250 / `stk_holdertrade` 165,714 / `namechange` 3,419 / `dividend` 25,125 / `forecast` 32,066（5 年、0 错误）。
- `dividend` 中 `停止实施` 仅 1 条（v1 数据窗口内极稀疏）；`namechange` 的 ST 样本 3,419 条覆盖历史名称区间。
- 已知限制：无逐笔/L2；事件日以 `ann_date` 为准（公告前不得使用）；`share_float` 数值为小数比例（须注意不是百分比）。
