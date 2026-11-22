# 定版 · 出场阶梯 v2 + 仓位预算 + 信号裁决（2026-11-20A）

> 状态：**已定版，待执行**。本文是唯一事实源（SSOT）；与任何旧计划冲突，以本文为准。
> 配套代码：`core/paper_trading/exit_rules_v2.py`（纯函数，shadow 专用）、`tools/test_exit_rules_v2.py`（单测 T1–T8 已 ALL PASS，含 golden-value 数值回归）。**T8 为契约测试：参数变更导致 T8 失败是信号而非噪声；修改 golden 值必须同步修改本 plan 并在提交说明中给出理由，禁止当"过期断言"随手改绿。**
> 执行前提：**旧规则（+6%/−3%）保留在现有 paper 账本当 control，新规则只进 shadow；配对差分成立后旧规则才退役。**

## 1. 定版参数（写进配置后即冻结）

| 项 | 定值 |
|---|---|
| 止损宽度 | `max(1.2×ATR14, 结构位距离)`，上限 **4.5%**，不封 −3% |
| ATR 口径 | Wilder ATR14，**只用买入日之前的 bar**（防前视，单测 T1） |
| 输入清洗 | `sanitize_bars` 唯一入口（调用方不许绕过）：h≤0/l≤0/c≤0/h<l/收盘越界/非有限 → 丢弃；ATR 与结构位函数内部强制清洗（单测 T7：一根 high=low=0 的脏行不得放大 ATR） |
| 结构位距离 | 支撑 = max(前 20 根最低 low, 前 20 根收盘简单均值 MA)，**仅买入日之前 bar、坏 bar 先清洗**；支撑高于入场价 → 距离记 0（宽度交给 ATR）；**封顶时 capped=1 必须随 shadow 行落库**——封顶止损 ≠ 结构止损，「结构止损被噪声打掉」和「封顶止损被打掉」是 A/B 判读要回答的不同问题 |
| 股数 | `(净值×0.6%)/宽度`，100 股取整，**单票市值 ≤10% 钳制**（实际单笔风险 0.24%~0.6%，公式优先） |
| 止盈第一腿 | **+0.8R 卖 1/3**（R=止损宽度）→ **止损立即移到成本价（含 0.5% 来回费用，`breakeven_stop`）** |
| 止盈第二腿 | +1.5R 再卖 1/3 |
| 余仓移动高点口径 | `high_since_entry` = 买入日之后各日 **bar high** 的滚动最大值；判定用 30 秒采样价对照该水平并把 `sample_price` 落库（**采样价只做 shadow 对照记录、不作为回测触发依据**——30s 采样抖动不得侵入 ATR 归一化口径）；执行腿统一次日开盘限价 |
| 时间止损 | T+3 未达 +0.5R 且未创新高 → 换仓 |
| 分批取整 | **<300 股不分批**（整仓走移动止盈）；1/3 向下取整到 100 股；剩余 ≥1 手（单测 T4）。口径说明：A 股卖出虽可拆零，但 50/50 不在预注册假设内——禁止以"优化"为名绕过 FDR |
| 移成本执行语义 | +0.8R 触发后：**次日开盘价 ≤ 含费成本（`breakeven_stop`）→ 开盘即走**（`breakeven_exit_decision`，单测 T5）；S2 = 触发→实际离场滞后分布，由 shadow tick 落库量测 |
| 止盈腿执行 | 全部为**次日开盘起挂出的限价单**（T+1 现实：当日冲高不可兑现） |
| 名额与簇 | 8–12 只；行业/题材簇 ≤2；相关性 >0.7 并额 |
| 交易池 | P5 系 + ≤2 个已验证 setup 进资金；P3 = **对照组**（影子跑新出场，不砍）；新 5 条观察半仓 |
| 统计键 | **Trade 级唯一键 (code, log_date)**；pool/战法为多标签挂靠，不是独立样本 |
| 验收五数（联立） | 胜率 w ≥ **35%**；payoff ≥ **2.8**；净期望 ≥ **+0.35R/笔**（≈+0.21% 本金）；样本 ≥ **100 笔/cohort**（单战法 ≥30）；MDD ≤ **10%** |
| 第六个数 | 见 §5（触价成交率 + 移成本执行时刻，shadow 期持续采集） |
| 熔断 | 单日 −2.5% 或连亏 3 笔 → 停开新仓；周 −6% → 砍半；月 −12% → 全影子 |
| regime 语义 | 收缩(≥0.75)=停开新仓+存量止损移成本/ATR 移动；0.6–0.75=只减新开；"一键清空"只给单日极端熔断 |

## 2. 最终修正映射（本版吸收的逐条裁决）

1. **kill date（W6）**：分批卖出是唯一新基建（store/engine/费用/结算/幂等，2–3 周）。**W6 末若 1/3 分批未跑通 → 立即降级为「整仓 ATR 移动止盈 + T+3 时间止损」（两腿变一腿），验收门槛不变，其余全部不动、不延期。** 不为一条腿拖垮攒样本窗口。
2. **shadow 独立账本**：新规则一律写 `paper_shadow_*` 表/文件，**严禁写 paper_order / paper_equity**（否则 control 被污染、配对差分作废）。
3. **取整规则进配置 + 单测**（已落 `exit_rules_v2.py` + `test_exit_rules_v2.py`）。
4. **ATR14 防前视**：只用买入日之前 bar（已落单测 T1，含"买入日极端振幅不改变 ATR"断言）。
5. **FDR 预注册（1%）**：60 战法=数百假设，多重比较校正后才裁去留；**若 5 个候选全部被筛掉，保留 CI 下界最高的 3 个继续 shadow，不为凑数放行。**
6. **止损宽度由波动决定、仓位兜底**：宽度吸收波动（cap 4.5%），危险由仓位吸收——不做"剪止损"。
7. **验收算术修正**：+0.8%/笔按本金 = 1.33R 在 0.6% 预算下不可达；门槛改 R 口径（+0.35R/笔）。分批止盈第一产出是**胜率 25%→33–38%**（边界单转小赢单），payoff 是第二产出。
8. **三处硬错误修正**（开工前置，见 §3 W1）：账本（daily_pnl/cum_return 仍带注资污染，engine.py:902/906/:1091/1094——flow 接结算事务或停写 cum_return、读侧走 TWR）；去重键 (code, log_date)；样本纪律（先出 pool×战法×月份分层矩阵+CI，禁止用 2–3 笔砍 99% 样本源；吞吐 gate：P5 日均<3–5 笔不砍 P3）。
9. **执行矛盾裁决**：旧规则留当 control（"立即退役"作废）；0.6% 风险与单票 ≤10% 用公式钳制自洽（§1 表）。
10. **工作量修正**：分批卖出 2–3 周；P5 队列泛化到 P3/P4（次日竞价成交、失败回退）1–2 周；DDL/迁移挪出 write_transaction 热路径；config.yaml 明文密钥外置+轮换+清历史（P0）。
11. **顺序修正**：出场三组 shadow（2 周）→ 赢者转正 → **用新出场攒够样本 → 才做战法清算**（在旧出场账本上砍战法 = 砍掉被旧出场害死的）。P3 在新出场回正则砍旧出场，仍负才砍 P3。

## 3. 排期与 gate（90 天）

| 周 | 任务 | gate |
|---|---|---|
| W1–2 | **W1 当日时序：14:30 前先备份 quant_data.duckdb → 停守护 → 改结算口径（engine.py:902/906/:1091/1094）→ 在副本库上用同一交易日跑「旧口径 vs 新口径」结算对比：副本上差异=0 才切换主库（15:05 结算首测只做确认，不承担验证职责）→ 重启；B4 外部看门狗并行，不占该窗口**；账本五条（flow/cum_return、坏报价、P5 原子队列、pending 计入、剩余 DATE 比较含 sentiment_shadow 双格式 probe）+ Trade 键 (code, log_date) + 成本/追高列 + 密钥外置 + DDL 出热路径 | 副本对比差异 = 0 且主库对账差异 = 0，15:05 结算首测通过 |
| W3–4 | 旧规则 control 保留；出场三组 shadow（A 纯移动 / B 三段式定版 / C 时间盒强化，阈值全 ATR 化）+ regime 三票 shadow + **部分卖出开发开工** + shadow 独立账本建表 | shadow 跑起来；触价成交率开始采样 |
| W5–8 | 分层矩阵裁决（FDR 1% + 预注册兜底）；风险预算纸面验收；P5 队列泛化 P3/P4；**W6 kill date 判分批**；regime 转 enforce（预注册阈值） | 五数在 shadow 内可见收敛；第六个数达标（S1≥53%，S2 中位滞后 ≤1 交易日） |
| W9–12 | live-forward 攒满 100 笔；五数+第六数+滑点 ≤ 回测 2 倍 | 全部成立才上真钱，首月 ≤10% 净值 |

任一 gate 不达标 → 回退影子，**不加战法、不加仓位、不加杠杆**。
纪律常驻：参数冻结（每轮实验预注册假设+样本+时间盒，两周内不改）、单变量、cohort（rule_version）不混账、只认 TWR + 配对 CI + 分层期望。

## 4. 影子账本落盘与 DDL（W3 执行，daemon 停止窗口内跑）

**落盘位置（W3 开工前固定）**：独立数据库文件 `data/runtime/shadow.duckdb`，不建在主库。理由：表级隔离挡不住同库单写者锁竞争，也挡不住既有按表名前缀 / `duckdb_tables()` 枚举的备份、导出代码把影子表当正式账本读。三件套同时落地：**独立写连接 + 表前缀过滤（只认 paper_shadow_*）+ 备份白名单（枚举路径显式排除）**。**与缓存清理互斥（已写死进 daemon）**：`_cleanup_runtime_caches` 内置 `_cleanup_protected` 守卫，对 `.duckdb / .db / shadow*` 一律跳过——影子库与缓存清理共用目录、但清理规则与其互斥；清理逻辑今后任何迭代都不得触碰影子账本。

```sql
CREATE TABLE IF NOT EXISTS paper_shadow_order_v2 (
  id BIGINT PRIMARY KEY,        -- shadow 自增
  trade_key VARCHAR NOT NULL,   -- (code|log_date) 归一，Trade 级唯一
  pool VARCHAR, strategy_ids VARCHAR,
  side VARCHAR,                 -- BUY / SELL_LEG1 / SELL_LEG2 / SELL_TRAIL / SELL_STOP / SELL_TIME
  qty INTEGER, price DOUBLE, fill_ts TIMESTAMP,
  rule_tag VARCHAR NOT NULL,    -- 'exit_v2' / 'control_old'
  dry_run BOOLEAN DEFAULT TRUE
);
CREATE TABLE IF NOT EXISTS paper_shadow_equity_v2 (
  trade_date DATE PRIMARY KEY,
  equity DOUBLE, cash DOUBLE, mv DOUBLE,
  rule_tag VARCHAR NOT NULL
);
CREATE TABLE IF NOT EXISTS paper_shadow_event_v2 (
  id BIGINT PRIMARY KEY, trade_key VARCHAR, kind VARCHAR,  -- fill_rate_sample / be_move_ts / gap_slippage ...
  payload_json VARCHAR, shadow_date DATE
);
```

## 5. 第六个数（五数之外的实盘有效性判据）

- **S1 触价成交率**：次日限价止盈腿挂出后实际成交的比例（分母=触价日，分子=成交）；gate ≥ **53%**（52.5% 是期望仍显著的临界点）。
- **S2 移成本执行时刻**：+0.8R 触发后，"止损移到成本"在 T+1 约束下的实际生效时点分布（最早=次日开盘第一腿成交后）；判定语义 = `breakeven_exit_decision`（次日开盘 ≤ 含费成本 → 开盘即走），实现进 shadow tick 并在 `paper_shadow_event_v2` 落 `be_move_ts`；gate：中位数滞后 ≤ **1 个交易日**。
- S1 与 S2 直接决定"限价语义收益"在实盘还算不算数；追高成本（次日开−信号价）与兑现折扣同列日报。

## 6. 诚实条款

本方案不承诺"一定赚钱"——它做的是把负期望结构（−1.18%/笔）拆成可验证的正期望实验：出场先改、样本先攒、矩阵先出、FDR 先约、真钱最后进且 ≤10%。每一分实盘资金都只暴露在已被配对差分与 CI 证明的部分；达不到门槛的正确动作是回退影子，而不是加大剂量。所有 gate 的意义只有一句：把「尽可能赚」变成可证伪——**亏在预算内、赚可归因**。
