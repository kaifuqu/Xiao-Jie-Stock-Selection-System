# 施工图 · 口径与池结构修复 v2（P1–P5 · 2026-11-20A）

> 状态：**已开工执行**。本文是唯一事实源（SSOT），与《PLAN_EXIT_LADDER_V2_20261120.md》（出场阶梯）并行不冲突。
> 总原则：**零新增功能；只做减法/口径/观测；全部动作可逆；每项带验收**。
> 两把刀的定版承诺（朋友终审后锁死）：
> ① 索引与视图分工——**索引防"同池重复推送"，视图做 Trade 级去重**，两件事永远分开写；
> ② **A8（228 回测复算）必须排在 C1/C2 之后**，否则复算结果两周后作废。

---

## 1. 口径定版页（判词公共前提）

| 口径 | 数值 | 来源 |
|---|---|---|
| 信号行 | 329（含合法跨池并发） | signal_log |
| Trade（视图口径） | **314**（v_trade，去重 15 条全为跨池） | v_trade |
| 产能分布 | p5 291（88.4%）· p3 24 · p4 14 · p1/p2 0 | signal_log |
| 成交 | BUY 35（p3 30 / p4 1 / p5 4）· 平仓 12（全 p3）· 持仓 23 | paper_order / paper_position |
| SKIP | 537（p3 535）——"P3 占 99%"仅此口径成立 | paper_order.is_reject |
| 回测 | 228：`tools/run_stop_rule_backtest.py`，须带 rule_version + 出场参数哈希（见 §3） | 回测入口 |

**键设计单页（A2+A3 合并，不得再用单键跨口径查询）**

| 层 | 键/对象 | 语义 | 验收 |
|---|---|---|---|
| 索引层 | **不新增索引（2026-11-20 定版）**：以现有 `PRIMARY KEY(trade_date, pool, ts_code)` 为幂等键（实测 log_date ≡ trade_date，0 例外；同键重复 0）；`verify_metric_fix_v2.py --with-index` 仅为"未来允许 log_date/trade_date 分叉"预留，W1 不启用 | 同池重复 = 0（PK 保证） |
| 视图层 | `v_trade = SELECT DISTINCT ts_code, log_date` | Trade 级唯一统计口径 | `COUNT(*) = 314`，两个脚本查 Trade 数一致 |
| 多标签 | strategy_ids / pool 挂并发行 | 合法并发数据完整保留，不参与计数 | 329 行一条不少 |

**归因规则（键设计页收口）**：`v_trade` 只保留 `(ts_code, log_date)`——**池级/策略级报表必须回连 `signal_log` 的多标签行做归因**（同键一对多展开）；Trade 去重 ≠ 归因丢失，禁止用 v_trade 单独回答"这单属于哪个池"。

**UPSERT 语义记录（2026-11-20）**：`ON CONFLICT DO UPDATE` 会静默吞掉"重复推送次数"（第二次推送覆写第一行）——如需回答推送重试频率，需加 `push_count` 列并在 DO UPDATE 里 `push_count = push_count + 1`；当前表无此列，**登记不实施**。另：`created_at` 已移出 UPDATE 列表（`data/signal_logger.py:1334`，冲突时保留首次写入时间，审计不可改写）。

**SKIP 拒绝原因枚举（7 类，A4）**：`ALREADY_HELD / GATE_REJECT / POOL_DUP / LIQUIDITY / LIMIT_UP_UNFILLABLE / OBS_ONLY / REGIME_BLOCK`。
注：现网 537 条全为 `ALREADY_HELD`（engine.py:46/:1267）——这是 **同票已持仓的重复触发**（信号去重缺陷类），**不是入场闸过严**；分类单列，禁止归入 GATE_REJECT。

---

## 2. 已执行（今晚完成，含证据）

| # | 项 | 动作 | 证据/验收 |
|---|---|---|---|
| C1 | P3 参数回写删除 | `p3_intraday_screener.py` 删除 `__post_init__` constants→实例回写；等价性核验：constants(2.5/3.5/4.2；s1=1.5；s8=1.85)==dataclass 默认值，且 config.yaml 无对应键 → **行为零变化**；单一来源规则写入注释 | 代码注释 + 等价核对 |
| A2/A3/A4 | 迁移脚本 + 演练 | 新增 `tools/verify_metric_fix_v2.py`：唯一索引 + `v_trade` 视图 + `is_reject` 回填（幂等，可 `--db` 指向主库） | 临时副本演练 **RESULT: PASS**：v_trade=314 / 同池重复=0 / is_reject=537 / 非 SKIP 误标=0 / 二次执行幂等 |
| A3 | 写入侧幂等核验（今晚已定位并闭合） | 生产写入入口 = `data/signal_logger.py:1601`：`INSERT ... ON CONFLICT (trade_date, pool, ts_code) DO UPDATE`（**UPSERT 已存在**）；表已有 `PRIMARY KEY(trade_date, pool, ts_code)`；实测 `log_date≡trade_date`（0 行差异）、业务键重复 0 → 重试不产生重复行、加索引后重试也**不会抛异常**（"裸 INSERT 撞新索引"场景不成立） | 约束探针：PK(trade_date,pool,ts_code) 在列 / log_date≠trade_date 行数=0 / 业务键重复=0 |
| A6 | 单位探针 + **更正** | 实测：`paper_order.pnl_pct` = **fraction**（−0.0948~0.0522）；`signal_pnl.return_pct`（−32.82~24.21）与 `effc.avg_net_return`（−12.55~6.23）= **percent-points**。**上一版审计"−289%/ −1225% 数据污染"是探针格式化 ×100 的误报——两表数据未污染**。真实问题是两套单位约定并存 | 本记录即更正留痕；口径规则见 §6 |

---

## 3. W1 窗口（2026-11-21 · 停守护 → 15:05 首测）

0. **A3 gate 已闭合**：写入侧已是 UPSERT（`data/signal_logger.py:1601` + PK(trade_date,pool,ts_code)），重试不会撞索引抛异常；`created_at` 已移出 UPDATE 列表（保留首次写入时间）；**新索引不建**（与 PK 逻辑重复，log_date≡trade_date 0 例外）；
1. 停守护 → **三重门禁**：(a) 进程 + 端口双检；(b) **锁释放确定性判据**——以读写模式 `duckdb.connect(path)` → `SELECT 1` → `CHECKPOINT` → `close()` 全链通过为准（能开能查能干能关 = 句柄确已释放，进程/端口只是间接证据）；任一步失败 → **不进备份、不进迁移** → 然后 **CHECKPOINT** → 整目录备份（或 `.duckdb + .wal` 一并复制）＝ **bak_1430（迁移前）**；
2. 迁移：`python tools/verify_metric_fix_v2.py --db data/quant_data.duckdb`（**默认不建新索引**：只 `v_trade` 视图 + `is_reject` —— UNIQUE(ts_code, log_date, pool) 与 PK 逻辑重复，`--with-index` 仅为"未来 log_date 与 trade_date 允许分叉"场景预留）；完成后**再备份 bak_1445（结算修正前）**——结算出问题只回滚 bak_1445，迁移成果不陪葬；
3. 主库立即复核：v_trade=314 / 池内重复=0 / is_reject=537；**复核通过当日，报表与 SQL 全量切 `v_trade`/`is_reject`**（此后任何 `side='SKIP'` 统计视为无效）；
4. 结算口径修正（engine.py:902/906/:1091/1094）+ **副本重放两个已知答案**（"同交易日旧 vs 新"在无 flow 日数学恒等、差异必为 0、信息量为零 → **废止**；15:05 首测只承担"没炸"职责）：
   - 重放 **2026-11-18** → 预期 **r = 0.0000%、cum = −3.80%**（注资日 flow 路径）；
   - 重放 **2026-11-16** → 预期 **r = −3.44%、cum = −3.93%**（断档跌幅并入恢复首日）；
   - 两项与 `tools/twr_replay.py` 输出**逐位一致**才算 PASS —— 用已知答案验新代码，不用无信息的日子验"没炸"；
5. **A7 回填（挪至重启前——写操作只发生在无写者窗口）**：结算修正与双已知答案验证通过后、**重启之前**，用 `daily_data` 回填 12 笔历史平仓的 `mfe_pct/mae_pct`（只写这两列、不动账本，上限 2h；现场不便则在"迁移后副本"回填、重启前合并回主库）；回填完成即出「12 笔：买点 vs 卖点」对照页——**禁止让 A7 以"待取"状态活到下一次审计**；
6. 重启 → 15:05 结算首测；B4 看门狗并行不占窗口；
7. **C2 shadow**：影子只写 `data/runtime/shadow.duckdb`，**不碰 paper_***；生产 yaml `s12_pct_low` 保持 −1.2，未来切换 3.0 **只改 yaml、不改代码默认**（防双事实源）；
   **裁决隔离 gate：C2 期间 P5 实盘成交不得进入任何裁决样本（不进分层矩阵、不进 FDR、不进配对差分）。**
8. **A8 复算**（C1/C2 之后）：在**迁移后副本**上跑（长读不碰 daemon 重新占用的主库文件）；产物必须保存 —— `rule_version` + 出场参数哈希（−3%/+6% 一版、exit_v2 一版分开）+ 样本起止 + CI，落 `docs/A8_REPLAY_*.md` 或 `replay_runs` 表；**产物不保存 = 又变回"待复算"**；
9. **D2**：equity_daily 20261022~1103 的行**保留并标 `pre_start=1`**（不删行，历史不可变），TWR 从账户 start（20261104）起算。

---

## 4. W3 及以后（不新增功能）

| # | 项 | 要点 |
|---|---|---|
| B2/D1 | P2 仅记录 + 双层告警 | **调度层停 09:15–09:26 的 P2 扫描**（不只是忽略信号，省窗口与算力）；心跳三数=信号/**候选数**/成交数；告警基线用**候选数**（0 候选=没跑=故障；有候选 0 成交=闸门=正常），连续 5 日零候选告警 |
| B3 | 结算职责拆分 | `engine.py:1814-1833` 只走独立入口 `:1579`，P2 归 P2 |
| B5 | 漏斗六级 | 291 信号 → **230 pushed → 61 推送前损耗（is_obs/分数不足，单列一级）** → 5 入队 → 4 竞价成交 → 4 买入；每级 reason 落库（扩展 `drop_reason` 口径） |
| B1 | P1 底座 | 报表/限额单列共享底座；`enforce_p1_balance` 改"只记录/超限才驱逐"，阈值写死（行业 ≥20%、单票 ≥8%） |
| B4 | P4 不占资金 | 两周 BUY=0 仅记录；P4-11 退观察档；模块头战法数更正；追高成本（尾盘价 vs 次日开）单列 |
| B6 | 硬闸生效值表 | 五池硬闸表只有 **生效值**（C1 修复前 YAML 值≠运行值）；生效值打印进日报 |
| B7 | 跨池加权 | `pipeline.py:1609-1625`（1.12/1.26/1.45）：先去重再乘，或加权仅展示不进 ranking |
| A5 | 信号价列退出 | signal_log 只存 pct/R 口径，绝对价在成交时算 |
| C3–C5 | 家族收敛 | P5-05/13 两族占 56% → 家族计权；P5-28~31 买 0 仓只记录（满 30 样本再议）；P3-12/13、P4-09/10 观察档不参与 ranking/名额 |
| C7 | FDR 冻结 | 战法级裁决全 n<30（最大 13）→ FDR 预注册前冻结；全被筛时保留 CI 下界最高 3 个继续 shadow |
| D2/D3 | 遗留 | equity_daily 起点 20261022 < start 20261104 核对截断；文档漂移一次更正 |

---

## 5. 验收矩阵（全局 gates）

- 账本对账差异 = 0（副本先验 + 主库确认）→ 才开 shadow；
- 同池重复推送 = 0；Trade 数两脚本一致 = 314；
- 拒绝原因首日出表 = 7 类齐全（第一周允许 ALREADY_HELD 占绝大多数，但分类必须能扩充）；
- P5 漏斗六级数字级级对账（291−61−…= 4，every step accounted）；
- C1/C2 前禁引历史分层矩阵；A8 报告三标签齐全（rule_version、出场哈希、样本起止）；
- 每项动作可逆：P2/P4/B1 减法全部有"恢复开关"，失败即回退，不加战法不加仓；
- **WAL 备份 gate**：bak 必须在 CHECKPOINT 后复制，且含 `.wal`（或整目录），否则回滚点是脏的；
- **报表切换 gate**：主库复核通过当日完成 `v_trade`/`is_reject` 切换，旧 `side='SKIP'` 统计全废；
- **C2 裁决隔离 gate**：C2 期间 P5 实盘成交不进分层矩阵 / FDR / 配对差分（生产左侧、影子右侧，测的不是同一个策略）；
- **A8 产物 gate**：rule_version + 出场哈希 + 样本起止 + CI 四项齐全即存档，缺一即"待复算"；
- **D2 标记 gate**：pre_start 标记而非删行，TWR 从账户 start 起算；
- **SKIP reason 诚实 gate（2026-11-20）**：`migrate()` 只回填 `is_reject` 布尔值、**从不写 skip_reason**（已核实）；历史 537 条 reason 为引擎落库真实值（单值 ALREADY_HELD = 引擎当下只产出一类原因，非回填伪造）；**任何"无 reason"的历史行一律标 `LEGACY_UNKNOWN`**，禁止把未知回填成已知；新 SKIP 七类枚举必填；
- **锁窗口 gate（2026-11-20 终审落点）**：W1 期间所有**写主库**动作必须在重启前（无写者窗口）完成——A7 回填 = 第 5 步（重启前）；**长读一律在迁移后副本上跑**（A8 = 第 8 步，不碰 daemon 占用的主库文件）；读不碰占用文件、写不抢 daemon 的锁。
- **A7 排期 gate**：W1 窗口内完成 12 笔 MFE/MAE 回填并出对照页，不得留到下轮审计；
- **A3 结论回填**：写入侧幂等已存在（UPSERT + PK），"先改写入再上索引"的 gate 以核验记录闭合；
- **双检 gate**：CHECKPOINT 前必须进程+端口双检通过（无写连接确认），失败不进备份/迁移；
- **W1 验证换底 gate**：以重放 11-18（r=0.0000%、cum=−3.80%）与 11-16（r=−3.44%、cum=−3.93%）逐位一致为准；"同交易日旧 vs 新"对比废止；
- **索引不建 gate**：不新增 UNIQUE(ts_code, log_date, pool)（与 PK 逻辑重复）；仅 `--with-index` 预留分叉场景；
- **created_at 审计 gate**：UPSERT 不得覆盖 created_at（已修 `data/signal_logger.py:1334`，首次写入时间不可改写）。

## 6. 单位与披露规则（A6 定版）

- `paper_order.pnl_pct` 保持 **fraction**（历史列不动，避免再迁移）；`signal_pnl/effc` 保持 **percent-points**；
- **禁止跨表直接相乘/相加**；日报展示统一换算到 percent 并标注列名与原始单位；
- 新代码一律新列名带单位后缀（`*_pct`=百分点，`*_ratio`=fraction），老列加注释；
- 审计纪律留痕：**探针的数字也要先过单位关**——上一版两处"数据污染"结论（−289%、−1225%）实为我方格式化 ×100 误报，已更正，两表数据可用。

---

## 7. 评测层预注册（2026-11-20 晚 · 三方终审合并版 —— 看到首批 T+10 数据之前定稿，此后只可版本号升级）

**入场语义三行（钉死，scorecard 的代码断言以此为唯一依据）**
1. 开盘前产生的 run → 以当日开盘价为入场基准（前收仅作参照）；
2. 盘中 / 盘后产生的 run → 以**次日开盘价**为入场基准，当日 bar 不计入入场日 run-up/drawdown；
3. `push_price` 是信号时刻的盘中价，**永不作 scorecard 入场价**——任何 push_time 落在盘中却用盘中价入账的路径，断言必须拒绝。

**双轨制（信号评估 ≠ 执行评估，禁止混表）**
- `signal_scorecard`：跨池统一入场价（上表三行），回答"信号质量"；
- `execution_ledger`：实际成交价，回答"执行与滑点"；
- **P3 的裁决只认 execution_ledger**；scorecard 的 P3 行仅作跨池可比基准，行内 `entry_basis` 列必须显式标注（next_open_common）。

**统计纪律（预注册）**
- 按 trade_date 做 **block bootstrap，块长 ≥ 10 个交易日**（覆盖 T+10 窗口重叠）；
- **只检验 T+10**；T+5 / T+20 仅记录，不检验（三窗口 = 三次检验，禁止）；
- 已知现实：现有 13 个交易日的 cluster 数下首批 CI 必然跨 0——**首个可读日 = 2026-11-24 起第 60 个交易日**（预注册），期间禁看禁调；不显著 ≠ 换窗口/放宽 gate（等同逐条检验）；
- traded vs rejected 检验为**单边**（traded 应 > rejected），预注册判定线：n ≥ 60 交易日时单边 bootstrap p < 0.1。

**对照组（用户终审改进版）**
- `group='rejected'` = pushed=1 且无对应 BUY 成交的信号（同日、同池、同可交易域过滤，零额外成本，从现有表直接推导）——直接回答"闸门有没有用"；
- 全市场随机组**后置**，仅在确认闸门有效后再启用。

**fail_tag 预注册枚举 v1（看到数据前冻结）**
`ENTRY_GAP_DOWN / LIMIT_UP_UNFILLABLE / STOP_HIT_WITHIN_5D / NO_FOLLOW_THROUGH / OTHER_UNCLASSIFIED`
——看到 T+10 数据后新增任何 tag 需版本号 +1 并在本文件留痕（防 HARKing）。

**防灾难 gate（三维，与 edge 证明分离）**
- n ≥ 100 **且** ≥ 20 个交易日；单笔最大亏损 ≤ 2R；滑点 ≤ 回测 2 倍——四条同过才算"排除灾难"；
- edge 证明走三层证据链（机制 / 回测大样本 / 实盘慢样本）；**n=100 不是 edge 证明**，约需 300 笔才到 t≈2。

**迁移纪律**
- scorecard 建表 + 329 行历史回填**与 is_reject 同批 DDL 一次完成**；若拆两次，第二次必须全量重跑（成本更高）。
- **执行留痕（2026-11-22）**：实际以主库当时行数 376 行（W1 后 signal_log 已含 11-18~11-20 新增）一次性建表+全量回填，落地脚本 `tools/patch_1120_closeout.py`（可幂等重跑：`delete from signal_scorecard` 后重建）。断言全 PASS：行数 376=376、entry_basis 全合法、entry_open 逐位等于 daily_data.open、入口可溯源、push_time 无空值。分布：entry_basis next_open_common=313 / same_open=63；group_tag rejected=264 / unpushed=103 / traded=9；data_quality ok=83 / unknown=262 / degraded=31（11-20 的 31 行落 11-20 重启后由当日质量条目带入）。说明：329 为定版时的审计副本口径，主库增量后以 376 为准，两个数字的口径差异已在此登记。
- **11-20 诚实降级留痕（2026-11-22）**：11-20 晚间链已执行（daily_data 1254 行、p1_cache_20261120.json、P5 候选 8 只），但当日情绪组（limit_times/strth）整组 NULL——根因为 HiThink 涨停池 108 只与库内（市值≥120 亿域）**零交叠**（对照 11-18 交叠 34→mood 10 行、11-19 交叠 5→mood 2 行），属结构性数据缺失、非取数故障。处理：合并 download_health `.tmp`→正式（恢复 11-20 质量条目），如实重判为 degraded 并回写；`sniper_pipeline_state` 的 P1/P5 以 degraded 状态位落地（不冒充 ok，`last_p1/p5_ok_bj_date` 保持历史值），降级原因由「当日无数据质量记录」更正为「情绪组真实缺失」。P0-11 生命线因此仍如实显示降级，不再误报 unknown。
