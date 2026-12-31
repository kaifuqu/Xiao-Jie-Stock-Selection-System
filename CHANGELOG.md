# CHANGELOG · 小杰AI选股系统 Pro

> 版本节奏说明：早期迭代记录散见于 `docs/` 下的各期升级日志与审计报告（详见各条目「详情」链接）。本文件按时间倒序汇总。

## 2026-12-30 · fix(strategy-audit)：P1/P3/P4/P5 参数与打分审计修复 + O3 参数治理

按全量审计（结合 A 股 T+1 / 分层涨跌停 / 北向披露变化 / 120 亿大票化口径）逐项修复确定性 Bug，并把 ERA4 新增战法与 P1 核心插值参数外置到 `config.yaml`（**仅治理与纠偏，不改任何策略数值/阈值口径或买卖规则**）：

- **B1 P5 板块动态涨跌停**：`p5_postmarket_screener.py` 新增 `_p5_limit_up_pct_series()`，接入 `board_limit_utils`（主板9.3/双创19.3/北交29.3/主板ST4.3，裸码自动补后缀），替换 `_p5_is_limit` / `昨日涨停T+1` / s26 三处固定 9.3/9.5；消除创业板/科创板 9.3~19.5% 误判涨停污染 `limit_cnt_5/8/10` 与 P5-26/27/28/29 的问题。
- **B2 P1 profiles.min_score 死配置**：`thresholds._load_p1_min_score` 改读 `config_manager.get_p1_profiles_merged()`；`pool_builder.py` 改调 `_load_p1_min_score(regime_name)`。实测 strict=50 / neutral=42 / relaxed=36，修复退潮市 `pass_line=41` 被全局 42 反超的问题。
- **B3 P1 组合反模式折价失效**：`score_calibration.py` 将组合增益与反模式折价分离截断（增益 `[1.0, max]`、折价 `[discount_min=0.85, 1.0]` 后相乘），恢复 `weak_pattern_discount=0.94` / `bubble_discount=0.92` / `hot_low_fund_discount=0.95` / 量价背离 0.94 的扣分效力。
- **B4 P1 基因默认 80 分**：`strat_base.get_cached_p1_gene` 缺失默认改为 `_missing_p1_gene_floor()`（与 `p1_gene_floor_when_blocked=55` 同源），今日缓存缺该票时继续查历史缓存，不再给 80 分虚高基分。
- **B5 策略数口径统一 66→75**：代码/策略卡片实为 75 条（P3 18 / P4 23 / P5 34，P5-00 为非战法 mask）；README、白皮书、开发指南、系统说明书、使用说明书、Freeze 文档统一为 75，判卷分母一致。
- **C1 北向因子停用**：`core/a_share_market_features.analyze_northbound_flow` 已于 V26.88+9-23 移除 hk_hold 数据源、`northbound_holding/flow` 空表；`p1_rank_enhancer.SORT_WEIGHTS.north_buy` 与 `thresholds._p1_final_sort_key.north_term` 归零，`calc_north_buy_bonus` 固定返回 0（兼容旧调用），不产生行为变化。
- **C2 旧拼音键归档**：`config.yaml` 的 `strategy_scores` / `strategy_winrate` 标注 `[LEGACY ARCHIVE]`，仅服务 legacy `calculate_dynamic_score(strategy_string=...)` 与 `strategy_name_alias`，不作用于现行 75 条编号战法。
- **C3 P3 静态涨停阈值收敛**：新增 `_p3_limit_up_pct()` 接入 `board_limit_utils`，替换 T+1 风险与单阳不破三处固定 9.4/9.3。
- **O3 参数治理（不改数值）**：新增 `strategies.p1.score_interp`（基准值+满分区间换算，逐值等价原 `np.interp` 表）与 `strategies.era4`（ERA4 9 条新战法 + 共用基础闸）；`config_manager` 新增 `get_p1_score_interp_config()` / `get_era4_strategy_config()`，P1 打分与 ERA4 9 战法全部改为配置驱动。
- **O4 战略行业白名单核对**：P3/P4=10 个全部包含于 P5=16 个，P5 多出传媒/农林牧渔/家用电器/社会服务/非银金融/食品饮料 6 个（盘后更宽口径），本轮仅核对留痕、不改值。
- **验证**：`py_compile` 通过、YAML 通过、`upgrade_guard` 哈希同步、定向 `pytest` 55 passed、逐项冒烟（B2/C1/B4/O3/B1/C3）通过。
- **生效说明**：代码修复需 daemon 下次重启生效；20:05 晚间链进行中未重启 daemon。O1/O2/O5 结构性优化按 `JUDGE_LAYERED_PREG_20261222` 暂不动，等判卷样本。

## 2026-12-30 · feat(live-panel-era4)：实时观测看板、双轨数据护照与全市场实时宽度

- **市场热度改造**：`live_panel/heat_rt.py` 移除热股采样与 `hot_stocks` 字段；`queries.heat()` 新增 `_sector_period_returns()`（行业市值加权日收益累乘，近 5 / 21 交易日）、`_split_sector_extremes()` 输出 `sectors_best`（TOP6）与 `sectors_worst`（BOTTOM6），盘中/收盘两条路径均带 `pct_5d`/`pct_21d`；盘中涨停数统一取实时宽度，不再用陈旧 `hithink` 池（197 家 → 实测 49 家）。
- **ERA4 四层决策布局**：`live_panel/static/index.html` 重排为 ① 决策层（仓位与风险使用率 / 退出计划 R 倍数 / 成本滑点交易质量 / 双轨数据护照 / 实时市场宽度）、② 市场与执行层（板块强弱 / 新闻 TOP5 / 分桶归因与板块资金流 / 成交 / 拦截原因分布 / 隔夜名单）、③ 研究与复盘层（持仓体检 / 战法体检）、④ 诊断层（折叠 DB/Agent）。移除热股、自我进化、DB 健康主卡；进入折叠诊断与战法体检才懒加载。
- **服务端只读聚合（O2）**：`queries.py` 新增 `risk_snapshot()`、`cost_snapshot()`、`attribution_snapshot()`、`breadth_snapshot()`、`passport_snapshot()`；`server.py` 新增 `GET /api/risk`、`/api/cost`、`/api/attribution`。持仓明细增加 R 倍数列；新闻按重要性排序 TOP5 + 折叠；今日被拦改为原因分布 TOP5 + 展开明细。
- **双轨数据护照（核心安全边界）**：门禁护照 `data/runtime/state/data_passport_current.json` 仍由 daemon 收盘日线权威生成，日期不匹配即 `data_insufficient` fail-closed、禁止新开仓；新增 `live_panel/rt_breadth.py` 产出**实时观测护照**（腾讯行情全市场 5932 只，覆盖 99.98%，交易时段 09:20–15:05 每 120 秒刷新，缓存 `live_panel/cache/rt_breadth.json`）。顶栏徽标显示「实时 HH:MM:SS · 覆盖 % · 门禁状态」，两者严格不混用。
- **市场宽度自算与实时化**：`breadth_snapshot()` 先按 `daily_data` 涨跌停价自算（不再依赖空表 `hithink_special_limit_break_pool` 和陈旧 `hithink_special_limit_up_pool`，假 100% 封板率已修）；盘中优先切 `rt_breadth.py` 全市场实时数据，按行情源涨停价/跌停价（f[47]/f[48]）算涨停/跌停/炸板/封板率/连板梯队/昨涨停今溢价/全市场均涨幅，非交易时段回落收盘口径。
- **架构与体验**：分频刷新（高频 10s / 中频 60s / 低频 300s）、折叠状态 localStorage 记忆、空卡隐藏、768px 以下表格横向滚动适配；启动服务须用 `C:\Python312\python.exe`（项目 venv 无 fastapi）。
- **数据底座恢复**：`config.yaml` 的 `tushare.token` 被清空导致 09:00–13:08 daemon 误判非交易日、12-29 晚间链失败；从项目既有备份恢复原 token 并验证 `trade_cal` 正常，12-29 日线 1308 行与派生列补齐；门禁护照刷新到 12-29（`coverage=1.0, quality=ok`），当日日线待 19:45 晚间增量落库后自动更新到 12-30。**未改任何评分/阈值/买卖规则/风控参数；Freeze v3 基线红线不动**。

## 2026-12-21 · feat(paper-entry-window-v2)：分池买入时点 + 全量买卖企微推送（v2026-12-21B）

- **分池买入时点（按用户口径）**：
  - P3 盘中：**10:30–14:29**（午休 11:30–13:00 阻断）；10:30 前只入待执行队列，不丢信号，10:30 起执行。
  - P4 尾盘：**14:30–14:56**（14:57 起停止新开仓，保留收盘竞价卖出）。
  - P5 盘后：次日 **09:35 早盘二次验证通过后–10:29** 买入；验证文件未产出/日期不匹配则 **09:45 起兜底**；明确「已剔除」则丢弃；错过窗口下一交易日同窗重试，超 5 个自然日过期。
  - P6 中线：桥接只把已触发「回踩 MA5/10/20」的候选入队（未触发保持待回踩，不用开盘价追高），次日 **09:26–10:29** 执行；P6L 因子产物次日 **09:26–10:29** 执行。
  - P2 竞价池：保留既有窗口（11:00 前只入队；11:00–14:30 常规；14:30–14:57 优先），本次不改。
- **实现**：`core/paper_trading/entry_window.py` 新增分池判定（`classify_pool_entry_minute/time`）；`engine.on_signals` 与 `_execute_pending_generic` 按池执行，P5/P6 错窗不丢队列；`p6_bridge.to_signal_rows()` 默认仅输出已回踩触发候选；`p5_morning_validation.pending_validation_status()` 提供次日 09:35 验证状态（confirmed/rejected/unavailable）；买入时段标签（`p3_1030_1429` / `p4_1430_1457` / `p5_validation_0935_1029` / `open_0926_1029`）入归因。规则版本 **v2026-12-21B**。
- **全量企微推送**：所有实际买入、卖出成交均走统一通知入口（`_notify_paper_buys_safe` / `_notify_paper_sells_from_out`），`notify_buys` 与 `notify_sells` 默认开启；新增网关级测试验证买入、卖出都实际调用企微 Markdown 推送。
- **测试**：新增/更新 `tests/test_entry_window.py`、`tests/test_p6_paper.py`、`tests/test_plan_update_20261221.py`、`tests/test_paper_notify.py`（P3 10:30 前后、P4 14:30 后、P5 验证等待/兜底/拒绝、P6 回踩触发与次日窗口、P5/P6 错窗次日重试、全量挂钩通知、网关级推送）。
- **配置/文档**：`config.yaml` 更新 `entry_window_*` 注释与 `notify_sells: true`；`rule_version: v2026-12-21B`；冻结哈希更新；README / USER_MANUAL / WHITEPAPER / DEVELOPER_GUIDE / SYSTEM_OVERVIEW / PAPER_TRADING_DESIGN / AUDIT / deviation_log / STRATEGY_CARDS 同步；HTML/PDF 重建。
- **边界**：未删战法、未改编号/阈值/权重/出场参数；未上真钱；`go_live_gate.allowed=false` 保持；回退开关 `paper_trading.entry_window_enabled: false`。

## 2026-12-21 · feat(observability-v2)：状态分层、市场环境快照、数据源健康与 ERA3 封口

- 新增 `core/observation/data_status.py`：显式区分 `signal_candidate / no_signal / data_insufficient / data_stale / data_source_degraded / coverage_insufficient / data_quality_invalid`，缺失数据不再误记为无信号。
- 新增 `core/observation/market_context.py` 与 daemon 20:22 调度：生成宽度、涨跌停/炸板、连板高度、成交前排、行业/题材、异动时间线、全球/宏观风险与 regime 的只读市场环境快照。
- 新增 `core/observation/data_sources.py`、`tools/data_source_health.py`、`ui/pages/5_数据源健康.py`：数据源配置/健康/降级/覆盖率/权限脱敏展示。
- 策略卡片接入运行态红牌/审计统计与“统计截至”时间，去除裸“允许”，改为“未拦截·观察中（不代表已验证）”；daemon 20:28 刷新。
- ERA3：`strategy_generations` 增加 `ERA3_START=20261221`、33 键 `V35_TO_V36_P5` 与 `canonicalize_many_v3`；`strategy_audit` 移除旧编号兜底；补 ERA3 专项测试。
- 盘后复盘新增市场环境段；全部新增观测/调度任务只读，不改 P2–P6 交易参数。

## 2026-12-20 · feat(observability)：数据护照、证据生命周期、策略卡片、市场快照与受控 AI

- 新增 `core/observation/` 观测治理层：数据护照/质量门禁、信号证据生命周期、每日市场快照、70 条策略卡片、多平台热榜特征、受控 AI 研究入口。
- 接入 `data/signal_logger.py`、`core/paper_trading/engine.py`、`core/notification/paper_review.py`：数据不足/过期/回退来源拒绝新开模拟仓，复盘输出数据状态与市场快照。
- 新增文档 `docs/STRATEGY_CARDS.md` 与工具 `tools/strategy_cards.py`、`tools/market_snapshot.py`、`tools/ai_research.py`。
- 热榜只做 `feature_only` 辅助特征；AI 输出强制 `trade_eligible=false`，永不直接进入买入门禁。

## 2026-12-20 · feat(strategy-refactor)：删除负策略、全量重编号、P4/P5 各增3条、模拟盘清零与每日P2–P6持仓推送

- **策略清理与重编号**：删除旧 P5-07/08/09/17/18（证据为负）及其代码/注册/标签；其余 P5 从旧 01~33 连续重编号为 01~28；P4 新增 P4-18/19/20，P5 新增 P5-29/30/31；现行 70 条（P2 4 / P3 15 / P4 20 / P5 31），`strategy_catalog` 自测断言 `4/15/20/31=70`。
- **策略调研**：新增 `docs/STRATEGY_RESEARCH_REVIEW_20261220.md`，列出全网/公开研究对照、策略体系问题（相关性/样本不足/过拟合/交易约束/组合重复/编号兼容）与新增策略依据。
- **模拟盘与统计清零**：2026-12-20 执行 `tools/reset_paper_simulation.py --confirm --start-date 20261221`，清空 paper 六表账本、旧信号/策略统计 9 表（`signal_log` / `signal_strategy_ledger` / `signal_pnl` / `signal_scorecard` / `strategy_effectiveness` 等）、paper `_push/_backfill` 与旧统计/风控状态（`strategy_stop` / `project_stop` / `intraday_breaker` / `cb_state` / `strategy_audit` 等），账户复位 300万、`start_date=20261221`；`go_live_gate` 重置为无样本且 `allowed=false`。观察期约 2 个月（至 2027-02-20 前后），期间仅模拟仓、不投入真钱。
- **每日企微推送**：`paper_review` payload 新增 P2–P6 当前持仓明细，盘后推送新增「📦 当前持仓（P2–P6）」按池分组展示；买入/卖出成交推送继续覆盖 P2–P6（含 P6L）。
- **文档同步**：README / WHITEPAPER / DEVELOPER_GUIDE / USER_MANUAL / SYSTEM_OVERVIEW / PAPER_TRADING_DESIGN / STRATEGY_AUDIT_RUNBOOK / CHANGELOG 与 HTML/PDF 已重建。
- **边界**：未上真钱；`go_live_gate` 保持 `allowed=false`（仅重置旧样本指标）；未改动止损止盈/风控参数；P6/P6L 每日任务保留。

## 2026-12-19 · feat(upgrade-plan)：2026 年度升级计划 v4 最小交付 + P4/P5/P6 全进模拟盘/企微提示

- **P6 / P6L 每日产物生成与新鲜度守卫**（不改交易参数）：daemon 新增 `20:06 P6中线池产物`、`20:12 P6长线池产物`（只读取数生成；缺/过期自动补），20:10 / 20:15 喂入前校验「当日产物」；P6L 4 子池 20261218 选出 120 只（30/池）。P6 中线（温斯坦需 MA250）因库内仅 182 个交易日暂选不出票（记入 GAP G1，待数据回补）。
- **P6 中线基准修复**：`core/midterm/bars.py` `load_bench` 在 `daily_data` 无指数时回落 `index_daily`（只读）。
- **升级计划交付物**（docs，只加不删）：`FINAL_UPGRADE_PLAN_20261218.md`（入库）、`UPGRADE_FREEZE_20261218.md`（冻结纪律+hash+执行卡+U18 留痕）、`deviation_log.md`、`UPGRADE_PREREG_20261218_S0.md`、`UPGRADE_H1_OPERATOR_SPEC.md`、`UPGRADE_ENV_PROBE_20261218.md`（环境探针+GAP+收口）、`UPGRADE_WEEKLY_LOG.md`。
- **只读守卫/周志脚本**：`tools/upgrade_guard.py`（allowed==true 或 config hash 不一致 → 红字 + 告警文件）、`tools/upgrade_weekly_digits.py`（自动生成周志数字行）。
- **独立研究库启动**：`research/` + `tools/research_tushare_probe.py`（13/13 接口 OK；3 个指数各 1,212 行 2021-12~2026-12；5 个交易日全 A 日线 27,887 行验证；5 年全量断点续传）。
- **纪律**：未改任何交易参数/阈值/出场/买点；未上真钱；`go_live_gate.allowed=false`；P4/P5/P6 买卖继续走模拟盘 + 企微推送（`notify_buys/notify_sells` 默认 true）。

## 2026-12-17 · feat(validation+agent)：P0/P1/P2 优化——预注册账本 / 数据契约 / 统计学考卷 / 避雷 veto / 事件本体 / 门禁翻译 / 红队审计

**P0 地基**
- `core/validation/preregistration.py` + `tools/preregister.py`：预注册账本（append-only JSONL，写死假设+判据+策略/参数/config_hash/rule_version/样本区间），`check_preregistered` 供门禁与 `validate_release --prereg-ledger` 使用；不匹配 / 区间不覆盖 / 创建晚于评估 → preregistered=False。
- `core/validation/data_contract.py`：news / financials / industry / heat 数据契约（新鲜度 / 去重率 / 覆盖率 / 非空率），任 required 源不达标或无证据 → passed=False（fail-closed）；`validate_release` 默认自动计算数据契约（`--data-contract-ok` 可显式声明）。
- `core/validation/quiz_stats.py`：考卷统计学判据——多数类 baseline + 按信号日聚类 bootstrap + Wilson CI + 独立日；`tools/agent_golden_quiz.py` 的 A2 改用该判据（保留 hit_rate 等旧字段）。
- `core/validation/release_bridge.py` + `validate_release --write-state`：门禁结论写入 `data/runtime/state/release_gate_latest.json`，`is_live_allowed_from_state` fail-closed 读取（additive，不改 verify_system 现有逻辑）。

**P1 新闻实质性**
- `core/agent/event_ontology.py`：事件本体（21 类事件 × 方向 / 强度 / 影响档；源分级 A 权威公告 / B 媒体 / C 其它；风险类同强度优先）。
- `core/agent/news_scout.py`：schema 扩展（`first_seen_at` / `source_grade` / `event_type` / `direction` / `strength`，幂等 ALTER 迁移）；`_impact` 委托事件本体；新增权威公告源适配器（`XJ_ANNOUNCE_URL`，未配置即空，不影响其它源）；`first_seen_at` 实现 point-in-time。
- `core/agent/analyst.py`：`_news` 改为 point-in-time（`coalesce(first_seen_at, published_at)`，7 天窗口按 as_of 计算，防回填泄漏）。
- `core/validation/veto_shadow.py` + `tools/news_veto_shadow.py`：负面事件「避雷 veto」反事实回放（避免亏损 vs 错过收益、veto 精度 vs 基线、按事件类型拆分）；只读 shadow，不自动 enforce。
- `core/validation/event_features.py`：事件特征影子（in-event vs out-event 期望差 + t 统计量 + deflated 门槛）。

**P2 智能体岗位**
- `core/validation/gate_translation.py`：门禁翻译（未通过项 → 缺什么证据 → 下一步动作，可核对）。
- `core/validation/red_team.py`：红队审计（lookahead、重复计数、样本过小/单日集中/跨度短、n_trials 未登记、参数过多、分母不一致、无基准、幸存者未声明、挑窗口）。
- `core/agent/event_extraction.py`：结构化事件抽取 + schema 校验（规则抽取 + LLM 输出解析/拒绝）。

**测试**：`tests/test_p0p1p2.py` 10 条 + `tests/test_validation.py` 13 条全绿；全量 `pytest tests` **355 passed**。
**只新增/增强，不触碰扫描/评分/买卖/风控主链路**（agent 仍只读、advisory、不进下单）。

## 2026-12-17 · feat(validation)：新增「验证层」——放行门禁 / 样本外 / 统计 / 成本 / 证据（借 xiaozhu-quant-core）

**背景**：小杰的「放行门禁」此前停留在文档与 JSON 结论层，底层指标未强制从成交复算、样本外 / 多重检验 / 预注册缺少通用实现。本轮把外部仓库 xiaozhu-quant-core 的验证地位思路在小杰里做成可跑、可测、fail-closed 的代码。

**新增 `core/validation/`（纯函数、stdlib-only、可测）**：
- `gates.py`：fail-closed 门禁——从 trades 重算笔数 / 独立信号日 / 期望 / PF / 集中度 / 回撤 / 分年稳定 / 聚类 CI，并与自报 metrics 交叉校验；data_contract / 参数稳健 / 预注册 / 多重检验 / 样本外 / 配置一致 / 人工批准缺一即拒；`assert_live_allowed` 无报告 / 任一项失败 / 未批准即抛异常。
- `stats.py`：bootstrap（含按信号日聚类）、Wilson、purged K-Fold、多重检验折扣门槛（尝试次数越多门槛越高）。
- `walkforward.py`：按时间窗的样本外稳定性（多数窗口悲观期望为正）、±20pct 参数扰动稳健性、OOS 评估。
- `costs.py`：Decimal 计费 + 印花税「2023-08-28」分界（0.1%→0.05%）。
- `evidence.py`：Evidence 审计信封（rule_version / config_hash / code_version / features）挂到产物行。
- `metrics.py`：TWR 净值、CAGR、Sharpe、利润集中度、基准超额。
- `calendar_guard.py`：交易日 fail-closed 校验（复用 dim_trade_calendar + 周末兜底）。

**新增工具（接真实数据）**：
- `tools/validate_release.py`：从 `signal_log+signal_pnl`（T+2 优先）或模拟盘平仓成交重算并跑 fail-closed 门禁，产出 `reports/release_gate_<ts>.json/.md`，未过退出码 2。
- `tools/gen_param_table.py`：从 `config.yaml` 自动生成 `docs/PARAM_TABLE.md`（跳过密钥键），根治文档 / 代码漂移。

**测试**：`tests/test_validation.py` 13 条；全量 `pytest tests` 345 passed。
**只新增、不改现有引擎**：不触碰扫描 / 评分 / 买卖 / 风控；验证层为独立只读模块，可逐步接入放行门禁与 UI。

## 2026-12-17 · feat(ui+db+notification+paper)：UI 深色主题 + 首屏提速 + 快照只读回退 + 企微长文分片 + 票源统一一致性（ADR-27）

**背景**：系统处于「负期望 + 证据不足」的如实汇报期，本轮把「看盘 / 排障 / 推送」三条人机界面做可靠，**不改任何选股评分 / 战法阈值 / 买卖规则 / 风控参数**。

- **UI 主题化**（`35d5ca9`）：新增 `ui/theme.py`（Hero/KPI/小节/胶囊/骨架屏）与 `.streamlit/config.toml`（`base=dark`）；`inject_custom_css` 委托 `theme`；三个子页接入；全站浅色 pandas Styler 单元格统一改深色友好配色。
- **首屏提速**（`35d5ca9`/`ad35540`）：骨架屏先出框架后填数据；`init_or_ensure_tables()` 改首屏后懒执行（避免启动即抢 DuckDB 写锁）；只读连接加「跨进程占库冷却」（`XJ_READ_LOCK_COOLDOWN_SEC`）；P1 补水前加读连接可用性闸。
- **快照只读回退**（`5e355bf`）：主库被 daemon 独占时，只读自动回退到 `live_panel/cache/live.duckdb`（VSS 快照，与 8787 同源、每 60s 刷新）；`read_only` 绝不写、空闲 5s 释放 + 每 8s 轮换避免卡住 live_panel 的 `os.replace`、mtime>600s 判陈旧不用、`XJ_READ_SNAPSHOT_FALLBACK` 可关、页面顶部明示数据来源与年龄。
- **企微 40058 修复**（`4417848`）：根因是企微 markdown 上限 **4096 字节**而旧实现按 3800 **字符**截断（3800 中文≈11KB 必超）；改 `_MAX_MARKDOWN_CONTENT_BYTES=4000` + `_truncate_markdown_bytes()`（按 UTF-8 字节截、回退多字节安全边界）+ 发送层兜底截断；长报告用 `split_markdown_utf8()` 分片（战法归因报告约 6.4KB→4 段，保留全部内容）。
- **票源统一一致性**（`3013acd`/`3d634ae`）：拦截日志拆「非官方=A 域外=B」；`__paper_ok__` 改为 `save_signal_log` 落库成功后才打标（失败打 `__paper_persist_failed__` 且不买入），保证模拟盘买入的票一定能回查 signal_log。
- **展示口径对齐**（`84563ea`）：P4「建议最低分」展示=真实交易门槛 `min_pass + _p4_phase_bar`；未达门槛主池行打 `__paper_below_official__`（纯展示，不改交易）。

**产物**：白皮书新增 ADR-27；开发指南新增 §14.补二「可用性收口」；`pytest tests` 每次改动后各跑一次，均 332 passed。
**只动表现层与健壮性**，未改评分 / 阈值 / 买卖规则 / 风控参数。

## 2026-12-02 · docs：第四轮——状态语义「三态 vs 四态」概念矛盾修正 + 头部函数模块前缀

**背景**：第三轮收尾后又对新增的 §11.7「状态语义规范」/「一·补 状态语义规范」章逐句对拍 `data/fetcher/_health_record.py`，发现概念性漂移 2 处、可精确性改进 2 处。

- **白皮书 §11.7.2**：标题原「四态定义」与章标题「三态 × 三个日期口径」自相矛盾。对拍代码：`assess_frame_quality()` 按 `QUALITY_GROUPS` 六组产出的是 **`ok` / `degraded` / `failed` 三态**（`_QUALITY_STATUS_RANK` 仅此三项）；`unknown` **不是落盘状态**，是 `read_day_quality()` 返回 `{}` 时**读取方**的兜底语义。改为「状态定义（账本三态 + 读取方 `unknown` 兜底）」并在表内加「谁产出」列，逐行标注来源。
- **开发指南 1.补.1**：同源修正，标题由「三态定义（`ok`/`degraded`/`failed`/`unknown`）」（括号里列四个，等于把四态硬说成三态）改为「三态定义（`ok`/`degraded`/`failed`）+ 读取方 `unknown` 兜底」，并补代码出处 `data/fetcher/_health_record.py`。
- **两处「应到交易日」函数名补模块前缀**：全库检索确认 `_expected_latest_trade_date()` 只存在于 `verify_system.py`（体检层），扫描层另有 `core/scan/utils._expected_latest_daily_anchor_for_intraday()`；文档原先只写裸函数名，读者在 `core/` 下找不到。白皮书 §11.7.3 与开发指南 1.补.2 均补全两个层级。
- **核验通过（未改）**：§11.7.6 同源修正表 10 项逐条对拍属实——`deepseek.py` `_FALLBACK_TRIGGERS` 含「超时」✓、config_manager 上限放宽 240 秒 / 1600 tokens ✓、`db_inspector._trade_calendar_open_days` 弃 `freq="B"` 改 `dim_trade_calendar` ✓、`signal_ledger_bridge` 输出「严格 / 跨池兜底 / 未匹配」✓、P0-14 锁冲突降级 WARN ✓、`_read_today_data_quality` / `_mark_pool_quality` / `ensure_day_quality_record` + `DB_BACKFILL` / `degraded_recheck` 三段式 ✓；`tests/` 12 个 `test_*.py` 与 §8.2 一一对应 ✓（`test_v322_state_semantics.py` 在列）。
- **产物**：白皮书 HTML 230.1 KB / PDF 78 页（95 个三级标题全部存在）；开发指南 HTML 99.2 KB / PDF 45 页 1971 KB（76 个三级标题）；`--check` 双双通过。
- 本次**只改文档**，未改任何业务代码、配置、阈值或数据。

## 2026-12-02 · docs：第三轮收尾核查——修正 5 处版本/清单口径残留

**背景**：前两轮审计后的收尾扫描（对「上一轮声称已改」的项逐条回读验证 + 全库残留扫描），发现 5 处残留并修正。前两轮修正经回读确认均已真实落盘（57 列注记 / `core/danger_signal_utils.py` / P0-16 WARN 语义 / 目录树补行 / 回归清单 `{,2,3,4,6}` / ~2000·3702 行 / 多工况断言），无「说了没改」项。

1. **`docs/USER_MANUAL.md` §1.4**：`APP_VERSION` 由 **V33.0 更正为 V32.0**（`constants.py` 实值，P0-3 也校验 `V32.0`）——原文写 V33.0 会让读者误以为体检 P0-3 校验 V33.0，实际将 FAIL。附带注明「文档口径 V33.0 为发布口径，bump 时一次性同步」。
2. **`docs/WHITEPAPER.md` §11.2 P0-3 行**：补实值时点（`V32.0`，与 `verify_system.py` 期望值同串），与说明书口径一致。
3. **`docs/DEVELOPER_GUIDE.md` 页头**：`V33.0-DG1（2026-12-01）` → `V33.0-DG2（2026-12-02）`，与页脚一致。
4. **`docs/DEVELOPER_GUIDE.md` §8.1/8.2**：`tests/` 由「11 个 `test_*.py`」更正为 **12 个**（新增 `test_v322_state_semantics.py`），并在 §8.2 职责表补该文件一行（质量账本补判 / `judged_day` 回退边界 / `degraded` 三段式幂等 / 模拟盘跳过漏斗分桶）。
5. **`README.md` 文档索引**：说明书条目 `V32.0，2026-11-18` → `V33.0 口径，2026-12-02 全量刷新`，并注明 `APP_VERSION` 实值仍为 V32.0（指向开发指南 §11.1）。

**产物**：白皮书 HTML 229.1 KB / PDF 78 页（95 个三级标题）；开发指南 HTML 98.6 KB / PDF 44 页 1959 KB（76 个三级标题）；`--check` 双双通过。
**只改文档**，未动代码/配置/数据。

## 2026-12-02 · docs(manual+guide)：说明书全量升级 V33.0 口径 + 开发指南版本号章节纠错

**背景**：`USER_MANUAL.md` 停留在 V32.0（2026-11-18）口径，顶部只有补注 banner；系统实际已演进到 V33.0（出场阶梯 v3 / 组合风控四闸 / Cohort C 分数带 / P3=15 · P4=17 · P5=33 战法 / 模拟盘六表）。本轮把说明书整本升到 V33.0，并把审计中发现的文档与代码不一致项逐条改正。

**说明书（docs/USER_MANUAL.md）**
- 文档头：版本 V32.0 → **V33.0 / 2026-12-02**，口径提示改为升级说明（指向白皮书 §6.5 / §9 / §10）。
- 第一章：`APP_VERSION` 行、核心特色（新增出场阶梯 v3 与组合风控四闸两条）、数据库表数改为「以 P0-6 实测为准（V32 口径 52 张）」。
- 第五章：新增 **5.7 模拟盘侧三道 V33 新机制**（票源统一 / 分池批内分位带 / P3 开盘延迟）；推送阈值表补 P1 高分池真实口径（入榜 60、主榜 ≥85，UI 文案 ≥75 的差异如实标注）。
- 第八/九/十章：P3 表 13→**15 条**（补 P3-14/15，删去 P3-12/13 的「观察档」错误标注，重新解释 obs/aux/core 三档语义）；P4 表 10→**17 条**（补 P4-11~17，含两条验证档）；P5 表 27→**33 条**（补 P5-28~33，注明验证档「清单外保守放行」）。
- 第十四章**整章重写**：按 `config.yaml → paper_trading`（`rule_version: v2026-12-01A`）重建规则总表（仓位 U2 净值 clamp、卖出冷却、票源统一、分数带、P3 延迟、四闸熔断）；新增 **14.3 出场阶梯 v3** 全参数表 + legacy 对照组 + `day_exit_mode: shadow` 的审计背景；14.4 六表 + 版本戳隔离；14.5 四闸/影子闸/止血阀/停机灯/诚实报告/放行门禁。
- 第十四章 14.6.1：加资命令改为参数化（`<DELTA>`/`<NEW_BASE>`），删去会误导的旧示例值；「单票 5 万不随加资变化」更正为 U2 clamp 后的新行为。
- 第十五章：调度表补 P3 开盘延迟注（09:30–09:45 只登记，09:46 锚价重放）。
- 第十六~二十一章 + 附录：P0-3 行如实注明「APP_VERSION 实值仍为 V32.0」；P0-11 由「三个标记」更正为「四个」（补 HiThink 晚间特色同步）；附录 A 补 P3-14/15；附录 B 补 `project_governance`；附录 C 补 `cb_state.json`/`project_stop.json`/五个 shadow 观测账本；附录 E 补 `exit_mode: atr` 与 `rule_version`。
- 全文错误修正：`tools/` 件数 78→100+（实测 108）；P1 高分池推送「≥65」→「阈值 60.0」（`push_threshold.DEFAULT_PUSH_MIN_SCORE`）；`verify_system.py` 体检「74+ 项」→「16 项 P0 + 2 项 P1」；`risk_control_engine.py` 路径更正为 `core/strategies/`；补「文件索引 vs 进程归属」澄清（processor/paper_trading 目录不构成独立进程）。

**开发指南（docs/DEVELOPER_GUIDE.md）**
- §11.1 版本号：原文写 `APP_VERSION = "V33.0"`，与代码实值 **`V32.0`** 不符（P0-3 也硬编码校验 `V32.0`，漏改即 FAIL）。改为「以 `constants.py` 为唯一源头 + 五处必须同步」，并如实标注当前状态与正式发布时的同步清单。

**产物**
- `python tools/build_docs.py` 重建 4 份产物；`--check` 同步校验通过（开发指南 76 / 白皮书 95 个三级标题全部存在）。
- 隔离全量单测 `pytest tests -q`：**332 passed**（文档改动不影响代码，此项为回归确认）。

## 2026-12-02 · fix(sync+daemon+paper+verify)：同一类「过程冒充事实」缺陷全链路清查（V32.2）

**背景**：`_sync_dates_batch` 的「本地已齐仍报失败」修完后，按同一判据回扫全部状态位/告警/调度/统计链路，发现**同一病根在不同模块各复发一次**：状态由「过程」（今天有没有走某条代码路径）决定，而不是由「事实」（库里到底有没有数据）决定。逐条修复：

**① 同步层（病根）**
- `data/fetcher/_sync_entry.py::_sync_dates_batch`：单日 upsert 的 `ok` 标志改为「库内实际行数 ≥ 门槛」，不再区分「下载/跳过」。断点续传判定"已齐"的日子此前一律记失败（实测 12-01 全失败 → `last_sync_ok_bj_date` 卡在 11-27）。

**② P1 底仓（19:55 连续 5 天推不上去的直接原因）**
- 新增 `_health_record.ensure_day_quality_record()`：质量账本缺当日记录时（19:45「库内已最新→跳过」、断点续传跳过、08:50 整段跳过都不写账本），用 `daily_data` 当日真实数据按同一套 `QUALITY_GROUPS` 重算并补写账本（`source="DB_BACKFILL"`）。连接三级兜底（进程内单例 → 原生 read_only → 放弃）。
- `auto_sniper_daemon._read_today_data_quality()`：新增 `judged_day`（判定数据日）。未过 19:45 时允许回退到最近已落库交易日（早盘补建用的本来就是昨收数据）；**过 19:45 仍缺当日数据 = 真漏更，保持 unknown，不得回退洗白**。
- `_mark_pool_quality()`：写 `last_<pool>_quality_judged_day`；转 `ok` 时同步清空 `degraded`/`recheck` 键（否则体检永远显示「最近一次为降级执行」）。
- `_evening_p1_rebuild_pipeline()` / `_evening_p5_only_pipeline()`：`degraded == today` 不再整段跳过；入口打印四项状态位（此前 19:55 一行日志都没有）；P1 产出空池显式 ERROR + 告警（过去「入池 0」与「入池 30」日志长得一样）。
- `_bj_daily_job_completed()`：`degraded` 改为三段式语义——窗口前算完成（防补跑刷屏）；过 19:45 未复判则允许再派发一次；已复判仍降级才算完成。

**③ 模拟盘漏斗**
- `engine._record_skip` 收口处按 reason 前缀分桶（进程内、按池按日、drain 即清空），批次尾部新增一行「候选/成交/拦截 + 拦截层级[次数]」；P5 入队新增「重复去重 / 观察档」两级计数。此前只打总数，看不出被红牌还是分数拦的。

**④ DeepSeek（AI 点评）**
- `config_manager`：`timeout_seconds` 上限 30→240、`max_tokens` 上限 600→1600，越界打 WARN（此前 YAML 写 90/800 实例生效 30/600，全程无提示）；两处 clamp 去重（返回处再次 `min(600)` 已删）。
- `deepseek.py`：空回复（`content=""` 或仅拿到兜底文案）不再记 `success=True`（旧判据只看 `finish_reason=length 且 <16 字`），改为走截断重试链并区分失败类型「返回空」/「返回截断」；`超时` 纳入 `_FALLBACK_TRIGGERS`（换 flash 本可出结论）；思考模式首轮 token 下限 2048（reasoning 与正文共享预算）；读超时改为配置值本身。
- `_append_deepseek_advice()`：失败态渲染成 `⚠️ AI 点评缺失` 并指向 `fact_ai_analysis_log`，不再与正常点评同款。

**⑤ 体检（verify_system）**
- P0-11：区分「真降级」与「早盘补建正常口径」——`judged_day` 落后下限 → INFO（19:55 会升级）；`judged_day` 也到下限 → FAIL。
- P0-16：改用统一只读连接 helper `_qc_ro_conn()`（原先直接 `duckdb.connect(read_only=True)`，与 db_core 连接配置冲突时会被误归成数据问题）。
- P0-10/12 的降级口径注释与 P0-11 统一（同一套 `after_close` 判定）。

**⑥ 调度与体检工具**
- `data/db_maintenance_scheduler.py`：03:00 维护改用 `ZoneInfo("Asia/Shanghai")`（Windows 上 `datetime.now()` 可能差 8 小时 → 实际 11:00 触发）；新增当日完成标记 `state/db_vacuum_last_done.json`（重启不重复 VACUUM）；维护锁开启时跳过不抢写锁。
- `tools/db_inspector.py`：日期缺口改用 `dim_trade_calendar` 开市日（原用 `freq="B"` 工作日历，长假后必产假 gaps）；日历不可用时显式标注 `business_day_fallback`。
- `core/signal_ledger_bridge.summarize()`：输出「严格匹配 / 跨池兜底 / 未匹配占比」并给出三种成因的排查指向（此前只报一个 matched 数字）。

**⑦ 测试**
- 新增 `tests/test_v322_state_semantics.py`（11 例）：质量补判 / 盘前盘后口径 / 降级三段式调度 / 跳过漏斗分桶 / DeepSeek 配置不静默截断。
- 全量 `pytest tests -q`：**332 passed**（原 321）。

**⑧ 文档同步**
- 开发指南：新增 §1.3 第 4 条心法 + 独立章节「一·补 状态语义规范（三态 × 三个日期口径）」+ §12.7「状态语义层」坑表（10 条）。
- 白皮书：新增 §11.7「状态语义规范」六小节 + §11.7.6 其它同源修正表；P0-11 行改为三态口径说明。

## 2026-12-02 · docs：第三轮审计——数据下载 / 保存 / 选股全链路逐参数对拍，修正 12 处

**背景**：本轮以「数据下载 → 落库保存 → 选股策略」为审计主线，把两份文档链路上的每个数字、每个旧名、每个策略条件逐项对照代码与 `config.yaml`。

- **白皮书（7 处）**：
  1. §4.4 P2-01 条件补全：漏掉的「昨涨 5–6%、昨量比 ≥ 1.75」（`s1_prev_pct_low/high=5.0/6.0`、`s1_prev_vol_ratio_min=1.75`）；
  2. §4.4 P2-03 条件补全：漏掉的「昨获利盘 ≥ 90%、昨量比 ≥ 1.5、昨 ATR ≤ 8%、竞价额未较昨日萎缩 5%」（`s3_winner_min=90`、`s3_vol_ratio_min=1.5`、`s3_atr_pct_max=8`、`s3_auction_amount_vs_prev_ratio_min=0.05`）；
  3. §3.7 限速行拆分归属：400/250 是 `tushare_rate_limiter`（常规/特色双独立滑窗），**指数退避 0.4s→15s 实际在 `_client.retry_api`**（此前混写为限流器特性）；
  4. §3.7 HiThink 行补代码实证细节：退避 0.5s→15s、**时段限速**（09:15–09:30 竞价 30 次/分、14:50–15:00 尾盘 60 次/分）；
  5. §3.4 「P1 十一维资金源字段」→ 注明常量名历史遗留「十一维」、**现 15 列**（`P1_ELEVEN_DIM_SOURCE_COLUMNS` 实测 15）；
  6. §7.1 惩罚乘数表补漏第三档 `early_afternoon: 0.85` 并补全现值列（200 / 85 / 0.7 / 0.85 / 0.8）；
  7. §7.2 五层信号过滤器从定性改定量：L1 <50 分、L2 主力净流入 <200 万或换手 0.8–12%、L3 上影 >4.5%/乖离 >12%/连阴 ≥3、L4 流通 <50 亿或流动性分 <40、L5 PE >80（全部取自 `FILTER_THRESHOLDS`；原表把 L5 写成「PE/PB/ROE」、L2 写成「主力净流出」，与代码不符）。
- **开发指南（3 处）**：
  8. 目录中「另见 一·补」一行重复出现 → 去重；
  9. §1.3 两处「见 §4.6」为失效引用（第四章只有 4.1–4.5）→ 改指「一·补」；
  10. §14 复刻剧本「11 维插值」→「多维插值（源列常量现 15 列）」。
- **状态语义章节一致性（用户已并入的两节，2 处）**：
  11. 白皮书 §11.7 / 开发指南「一·补」的全部代码符号逐一验证存在：`_mark_pool_quality`、`_read_today_data_quality`、`_bj_daily_job_completed`、`ensure_day_quality_record`（`data/fetcher/_health_record.py`）、`QUALITY_GROUPS`（六组：行情/复权/估值/资金流/筹码/情绪）、`DB_BACKFILL`、`_is_past_evening_sync_window`、`recheck` 键写入/清理（`auto_sniper_daemon.py` L1094/1103）——全部命中，无需改动；
  12. 开发指南 §12.7 坑表一条「08:50 补建池子 100% 判 degraded」与同章「一·补」（已有 `judged_day` 回退，不再必然降级）口径不一 → 改为「曾 100% 判 degraded」。
- **核验通过（未改，节选）**：费率四常量（万 3 佣金/最低 5 元/万 5 印花/十万分之一过户，`execution_model.py` L35–38）；`MAX_DAYS=130`；UPSERT `_BATCH=100_000`；HiThink 熔断 15 分钟过期；`penalty_rules.min_pass_score=85`；P1 `min_score=42 / max_pool_size=120 / pass_line 50·48·45`；`p2345_front_gate` 四键现值（`block_on_p1_smooth_fail=true` 即 11-30 回滚保守档、`apply_p1_min_circ_mv=false`、`p2345_min_circ_mv_wan=0`、`p1_gene_floor_when_blocked=55`）；P3-06 ↔ `s7_*` 五参数逐项吻合；P4-04 ↔ `s7_ma5_touch_eps=1.005`；模拟盘六表 DDL（`paper_account/position/order/equity_daily/pending_signal/capital_event`）；表族 33 张逐一在代码中命中；P2/P3/P4/P5 战法条数 4/15/17/33 与注册表一致；P5-00 防伪 mask 语义；`p5_last_session.json` 早期验证链路。
- **排版产物**：白皮书 HTML 229.0 KB / PDF 78 页（95 个三级标题全部存在）；开发指南 HTML 97.5 KB / PDF 43 页 1936 KB（76 个三级标题）；`build_docs.py --check` 双双通过。
- 本次**只改文档**，未改任何业务代码、配置、阈值或数据。

## 2026-12-02 · code hygiene + docs：删 notifiers 死参数、移出悬空「回归5」注册（行为零变化）

回答「有代码要改的地方吗」：全文审计确认业务逻辑 / 配置 / 阈值 / 数据无需改动；但清理了两处代码卫生遗留，均保证**行为逐字不变**：

- **`core/notification/notifiers.py` 死参数清理**：`notify_p1_high_score_pool_after_wash` 与 `format_p1_high_score_pool_markdown` 的 `main_score` 参数自 V26.88 起即被硬编码 85.0 分榜覆盖（daemon 传 75.0 形同虚设；未来若有人「修好参数」，主榜会意外从 85 掉到 75）。已删除参数 / 死赋值 / 内部调用传参，分榜逻辑（≥85 主推 / ≥60 入榜）逐字未动；daemon 侧同步移除 `main_score=75.0`，日志文案「P1≥75 分企微推送失败」→「P1 高分池企微推送失败」（旧文案与 60/85 实际口径不符）。
- **`tools/_release_full_run.py` 移出悬空注册**：注册表的「回归5（`_test_release_regressions5.py`·hk_vol）」文件早已不存在、每次总跑永久 SKIP；hk_vol 依赖已全线退役，故删除注册行（24 套 → 23 套）。白皮书 §11.5 与开发指南 §3.3 / §3.4 / §8.4 四处「24 套」同步改为「23 套」，§8.4 注明移出原因。
- **验证**：`compileall` 通过；两函数签名确认不再含 `main_score`；全库检索无 `main_score=` 残留。**daemon 无需停机**——行为零变化，下次自然重启即加载新代码。
- **并入并行编辑的「状态语义规范」并完成对拍**：本轮重建时发现开发指南新增「一·补 状态语义规范（三态 × 三个日期口径）」章、白皮书新增 §11.7——逐项对拍代码确认属实（`_read_today_data_quality` / `_mark_pool_quality` / `last_<pool>_quality_judged_day` / `degraded_recheck` 三段式 / `ensure_day_quality_record` + `QUALITY_GROUPS` + `DB_BACKFILL` 全部存在且语义一致），予以保留并纳入排版产物。
- **排版产物**：开发指南 HTML 97.5 KB / PDF 43 页 1937 KB（76 个三级标题全部存在）；白皮书 HTML 229.0 KB / PDF 78 页 4144 KB（95 个三级标题全部存在）；`build_docs.py --check` 双双通过。

## 2026-12-02 · docs：第二轮全文审计——白皮书/开发指南逐栏目对拍代码，修正 15 处口径

**背景**：页面布局章补完后，对两份文档做全文系统审计（路径 / 模块 / 脚本 / 配置键 / 常量 / 计数 / 时刻表逐项对拍代码与 `config.yaml`），共核验 200+ 处文档内引用。结论：主体高度一致（调度表 24 时点、P0 16 项、69 条战法、出场阶梯 v3 参数组、风控文案、测试清单全部命中），修正 15 处轻度漂移，其中 1 处为「体检语义」纠正。

- **白皮书（5 处）**：
  1. §8.6 熔断表补 `config.yaml → sop_v11.circuit_breaker` 路径前缀（表内 4 键与现行值逐项核对一致：`enabled=true` / `'14:30'` / 000300.SH −2.0·399006.SZ −2.5 / `enforce_block_p4=false`）；
  2. §11.4 高危警报舱数据来源 `danger_signal_utils` → `core/danger_signal_utils.py`（真实路径）；
  3. §3 两处「55 维」改为注明：常量名 `ALL_55_COLS` 为历史遗留、**当前实际 57 列**（后加 `capital_resonance_score` / `fund_memory_score`）；
  4. §11.2 P0-16 行纠正体检语义：**只产生 WARN、不产生 FAIL**；`exit_mode=atr` 而 `sizing_mode≠risk_budget` 仅 WARN（当前已按 P0-4 有意回 `fixed_amount`，宽度仍由 ATR 定、出场阶梯不变）。
- **开发指南（7 处）**：
  5. §2.1 行数对真：`pipeline.py` ~1900 → **~2000**（实测 1996 行）；
  6. §2.1 行数对真：`engine.py` ~3600 → **~3700**（实测 3702 行）；
  7. §2.1 目录树补漏 `core/strategies/risk_control_engine.py`（754 行三层风险引擎，被 `novice_guard.py` 注释引用为稳定基线）；
  8. §2.1 `_client（55 维契约）` → `ALL_55_COLS 契约，现 57 列`；
  9. §8.4 回归清单 `_test_release_regressions{,2,3,4,5,6}` → `{,2,3,4,6}`（「回归5」为注册位预留、文件缺失自动 SKIP）；
  10. §8.4 `_test_p1_front_gate.py`（tools 下无此文件）→ `tests/test_p1_front_gate.py`；
  11. §8.4 `_test_paper_trading.py`「22 项」在代码中无法复现 → 改「多工况断言」。
- **说明书（3 处，顺手同步）**：
  12. 模拟盘「四张表」→ **六张表**（补 `paper_pending_signal` / `paper_capital_event`，与白皮书 §3「六张表（不是四张）」对齐）；
  13. P0-6 行改为与 `verify_system.py` 实际逻辑一致：输出总表数（V32 口径 52）+ 校验 9 张关键表存在 + 关键表行数 + 字段分布（不再声称「校验 52 张表」）；
  14. P0-16 行同步 WARN 语义。
- **核验通过（未改，节选）**：调度表 24 时点全部命中 daemon 注册表（含 14:39 错峰槽 / P4 五拍 `wait_for_lock_sec=900` / 晚间链 catchup 90·120·240·230·180）；P0 16 项与 `verify_system.py` 一致；69 条战法注册；出场阶梯 v3 全参数组与 `config.yaml` 逐项一致（1.2× Wilder ATR14 / 封顶 4.5% / 下限 1.0% / 0.8R+1.5R 双腿各 1/3 / 保本 0.5% / trail 1.5×ATR / T+3·0.5R / monitor 30 秒 / P3 150 秒）；§8.7 与 `format.py` 风控卡文案一致（单票≤8% · 总仓≤40% · 浮亏 −3% 无条件止损——为纪律提示文案，与模拟盘 `max_position_pct=10` 不冲突）；constants 四硬常量（120 亿双闸 / 7 元价格线 / 量能地板表 / `get_limit_up_pct`）；`tests/` 11 个 `test_*.py` 与 §8.2 一一对应；`_release_full_run.py` 注册 24 套；§11.5 脚本表 13 个脚本与 §11.6 目录树条目全部存在；附录 D 交叉链接文档（VERDICT_TEMPLATE_U18 / BIWEEKLY_CHECK_U19 / PLAN_EXIT_LADDER_V3 / EXP_U1 / EXP_U9）全部存在。
- **排版产物**：白皮书 HTML 220.5 KB / PDF 75 页（94 个三级标题全部存在）；开发指南 HTML 88.1 KB / PDF 40 页 1786 KB（71 个三级标题）；`build_docs.py --check` 双双通过。
- 本次**只改文档**，未改任何业务代码、配置、阈值或数据。

## 2026-12-01 · docs：补全「UI 页面布局与功能地图」（主屏 14 区块 / 侧栏 9 段 / 三子页 / 实验室）

**问题**：策略与机制已写透（69 条战法逐条、复刻规格逐参数），但「页面布局」只有一张 5 行入口表 + 3 小节使用说明——读者知道怎么启动界面，却不知道每个屏幕上有什么、每块数据从哪来。审计同时发现 3 处口径漂移。

- **`docs/WHITEPAPER.md` §11.4 重写为「UI 页面布局与互斥」**：
  - **主屏自上而下 14 区块表**（双轨 Regime 雷达 → 顶部仪表盘 4 卡 → 数据健康徽章 → 六按钮扫描区 → 扫描漏斗卡（14 列双轮对比）→ 阵亡基因追溯 → 指数熔断（防空洞）→ 五池网格 3+2（统一 18 列序 + 周线 buff 明细）→ 高危警报舱 → 交易铁律卡 → 阵亡将士诊断舱（L0/L1/L2/L3/D + 柱状图）→ 战法胜率面板 → 后勤工具箱（五池导出 TXT / 沙盘推演）→ 洗盘结果日报），逐项注明数据来源；
  - **侧栏自上而下 9 段表**（总控中心三开关 + 磁盘刷新 / 风控模式 / 状态探针 / 池子视图 / 数据底座三件套 / 机构实盘中控舱 / P1-P0 模式单选 / 实时板块雷达 Top8-Bottom8 / 铁纪律）；
  - 三个一级子页与策略实验室的布局/口径（互斥、缓存、降级行为逐条写明；实验室覆写只进 session_state：`strategy_lab_overrides` / `lab_opr_overrides`，不写盘）。
- **`docs/USER_MANUAL.md` 第十八章同步重写**（18.1 主屏 / 18.2 侧栏 / 18.3 三子页 / 18.4 实验室），并修正两处失实描述：`pages/2_题材热度.py`（实为 KPL 涨停原因归类主题材热度榜，非「行业/题材拥挤度矩阵」）、`pages/3_情绪温度计.py`（实为 H1 Shadow 只读看板，非「涨跌家数合成指标」）。
- **口径漂移修正**：
  1. 白皮书 §11.1 的 19:55 推送门槛「≥65」→ 依 `core/notification/notifiers.py` 实际调用口径「**≥60 入榜 / ≥85 主榜**」；
  2. 说明书第十七章 P0 项数 15 → **16**（补 P0-16 出场阶梯 v3 就绪度行并标注 V33.0 新增；第一/三章目录树注释同步）；
  3. 侧栏「🌟 推送 P1 高分池」开关文案 ≥75 与实际推送阈值不一致——两文档均如实标注「开关文案 ≥75；实际链路 ≥60 入榜、≥85 主榜」。
- **排版产物**：白皮书 HTML 219.9 KB / PDF 75 页（16 章，94 个三级标题全部存在）；开发指南产物同步重建 87.9 KB / PDF 40 页（71 个三级标题）；`build_docs.py --check` 双双通过。
- 本次**只改文档**，未改任何业务代码、配置、阈值或数据。

## 2026-12-01 · docs：新增「复刻规格」章（不给源码也能准确重写系统）

**问题**：白皮书 / 开发指南此前讲清了「为什么这样设计」，但逐参数阈值、打分公式、买卖状态机仍散落在 USER_MANUAL 的散文与代码里。拿不到源码的人只能复刻出「神似」而非「等价」的系统。

- **`docs/WHITEPAPER.md` 新增第十四章「复刻规格（实现级 · 不给源码也能重写）」**（原附录顺延为第十五章）：
  - 14.1 复刻总则 10 条（时点/价格/市值/换手/量比/MACD 1× 归一/动态门槛/取整/缺失即跳过/配置优先）+ 指标字典 26 项定义
  - 14.2 五池输出契约
  - 14.3 P1 底仓**逐维插值表与系数**：左侧否决两条放量豁免、11 个分项插值曲线、base_score 硬编码系数、组合乘数互斥链（1.15/1.12/1.10/1.08 + 叠加取 max + 负形态折价）、股性记忆凸组合（w=0.2）、effective_pass_line −4 共振容错、三档 profile 全表（含 MACD 柱百分比斩杀线）、防一日游/行为惩罚/千亿加分
  - 14.4 P2 竞价：全局否决 8 步、黄金门禁 P2 口径、四战法完整 AND 条件、burst 三映射表 + 罚分要点
  - 14.5 P3 盘中：池级硬闸、15 战法完整条件与分档、burst 公式（含 regime_boost/hot_sector/开盘分型/结构加成）
  - 14.6 P4 盘尾：时段闸、全局否决 8 条、17 战法完整条件、四因子 burst、五类罚分帽、Edge Bonus、仓位阶梯
  - 14.7 P5 盘后：池级参数、战法参数组、**位置化量能四档映射表**、三维共振、三层防伪、动作档判定
  - **14.8 综合分合成公式**（含 burst 软封顶/dampen/surge 压缩、w_gene/w_burst 档位、regime_mult/decay_factor/safety_eff/crowd_mult 各乘子）——这是「同票为何这池有那池无」的最终裁决器
  - 14.9 黄金门禁四池口径 / 五层过滤器 / 三层风险引擎
  - 14.10 **模拟盘买卖实现级状态机**：仓位 clamp、开仓五道闸、ATR 宽度与封顶、三腿价格、11 级优先级、成交价语义、new_stop 上移、时间止损、当日双锚 shadow、费用恒等式
  - 14.11 风控与治理全阈值表
  - **14.12 复刻验收清单**（12 条逐项对拍，全过才算行为等价）
- **`docs/DEVELOPER_GUIDE.md` 新增第十四章「重写 / 移植这套系统（复刻剧本）」**（原附录顺延为第十五章）：
  - 阶段 0~5 的施工顺序（数据底座 → 指标打分 → 五池战法 → 综合分门禁 → 模拟盘风控 → 调度对拍）
  - **12 个最容易写错的点**（含真实 bug 对照）
  - 对拍脚本最小设计（先单票后全池、固定随机性）
  - 「复刻不需要也不应该做的事」（先等价再优化、保留原因字符串、shadow 双模式）
- **同步更新**：两份文档目录、附录文档地图与分工表、文末版本注记；USER_MANUAL / SYSTEM_OVERVIEW 顶部口径提示不变（仍以白皮书第十四章为复刻事实源）。
- **排版产物已按新章节重建**：`python tools\build_docs.py` → 白皮书 HTML 210.9 KB / PDF 73 页（16 个章节，94 个三级标题全部存在）；开发指南 HTML 87.9 KB / PDF 40 页（15 个章节，71 个三级标题全部存在）；`build_docs.py --check` 双双通过。下方「HTML / PDF 产物改为从 Markdown 单向生成」条目中的页数/标题数/体积是**第十四章加入前**的旧产物，以本条为准。
- 顺手校正白皮书 §0 的代码规模行：319 个 `.py` / 116,380 行 → **320 个 `.py` / 133,259 行**（2026-12-01 实测，排除口径不变）。
- 本次**只改文档**，未改任何业务代码、配置、阈值或数据。所有数字均取自 `config.yaml`（V33.0 / 2026-12-01）与对应代码分支，代码与配置冲突处以代码为准并在正文标注。

## 2026-12-01 · docs：新增技术白皮书 + 开发指南（V33.0 文档基线）

> 本次交付了 Markdown 原文。**同日的下一次提交把 HTML / PDF 产物也接进了构建链**，见下方「HTML / PDF 产物改为从 Markdown 单向生成」条目。

- **新增 `docs/WHITEPAPER.md`（V33.0-WP1，约 1700 行 / 14 章 + 5 附录）**
  - 第一章「设计哲学：四条铁律」：交付诚实（NULL 而非 0）/ 口径唯一 / 相机行事（shadow→enforce）/ 可回滚
  - 第二~三章：进程模型、分层边界、数据流、DuckDB 连接红线、55 维字段契约、日期口径、**六个历史死条件与根因**
  - 第四~五章：五阶段流水线逐池说明 + **69 条原子战法注册表（P2 4 / P3 15 / P4 17 / P5 33，以代码为准）** + P5 编号代际
  - 第六~七章：黄金门禁 / **P1 前端闸解耦** / **战法意图登记表（三域九减免）** / **救援通道** / **三把尺子（U1 结论）** / 五层信号过滤 / 推送 / 执行卡
  - 第八~九章：三层风控（单笔 / 组合四闸 / 项目治理）+ 放行门禁六条 + 红牌闸落库纪律变更 + **出场阶梯 v3 全口径**（七缺陷 → 新结构 / 三个实现细节 / 版本戳）+ TWR + 诚实体检（U4/U9 悲观与压力口径）+ 归因（Trade 级 / Wilson / R 倍数 / MFE 捕获率）+ 三条有效性链路
  - 第十章：**U1~U19 实验与判卷体系**（含 U18 预注册判据原文）
  - 第十一~十三章：运维调度全表 / 16 项 P0 门禁 / 24×7 自愈 / **12 条 ADR** / **已知限制与诚实条款**
  - 附录：术语表 / config 节点索引 / 文件索引 / 三分钟体检 / 文档地图
- **新增 `docs/DEVELOPER_GUIDE.md`（V33.0-DG1，约 1130 行 / 14 章 + 5 附录）**
  - 环境与三条开发用环境变量（`XIAOJIE_DAEMON_MODE` / `XJ_NO_*`）
  - 代码地图 + **五条目录纪律**
  - 三级开发循环（30 秒 / 分钟 / 发版前）
  - **配置契约**：先加字段再改 YAML、死键棘轮、区间自洽、枚举白名单、数值改动的标定要求
  - **加新战法端到端剧本（7 步）**：判定该不该加 → 纯函数 → 三处注册 → 配置 → **意图登记** → 测试 → **真实数据验证**（含「命中 0」五条排查）→ 定档决策
  - **改模拟盘 / 出场规则的三条前置纪律 + 易错三点**
  - **影子发布五步法**（含已签署三个样本与 U9 反面样本）
  - 四层测试体系 + 11 个 pytest 文件（+ conftest）职责 + 隔离 QA 库
  - **数据库四条红线** + 日期比较静默归零 + VACUUM 流程 + 备份纪律
  - 调试工具箱（症状→工具、一次性探针模板、日志读法、UI 调试面板）
  - 发布 11 步检查清单 + git 约定 + 配置快照 + 回滚决策树
  - **常见坑速查（数据 / 配置 / 策略 / 模拟盘 / 统计 / 运维 六类 25+ 条真实踩过的坑）**
  - 提交前自检清单（代码 / 测试 / 文档 / 发布）+ 附录（命令速查 / 模块自检 / 新建文件位置 / 给三个月后的自己五句话）
- **同步更新**
  - `README.md`：顶部新增「新读者从这里开始」导航；功能特性补齐 69 条战法、出场阶梯 v3、组合风控四闸、实验判卷体系、可回滚治理；文档索引置顶两份新文档并补 U1/U9/U18/U19/FIELD_CONTRACT；数据与日志补齐治理类状态文件；新增「当前状态（诚实披露）」表；版本与基线提交更新
  - `docs/USER_MANUAL.md`、`docs/SYSTEM_OVERVIEW.md`：顶部补「V33.0 口径提示」，指向白皮书与开发指南

## 2026-12-01 · docs：HTML / PDF 产物改为「从 Markdown 单向生成」+ 全量口径校对

**问题**：`docs/` 下的 `小杰选股系统-白皮书.html/.pdf` 与 `开发指南.html/.pdf` 是早先手工排版的产物，已与 Markdown 原文静默分叉——白皮书 HTML 只有 63 个三级标题（Markdown 有 82 个），缺 3.7 数据抓取与稳定性、3.8 数据质量标记层、5.2 P3 分档映射、7.1 惩罚规则、8.4 红牌闸、8.6 大盘熔断、8.7 纪律红线、9.4 数据表、10.1 核心思想、11.5 运维脚本速查、11.6 目录与产物、12 条 ADR 明细、13.5 投资风险提示，以及附录 A/C/D/E；开发指南缺 5~11 章的正文细节。读者拿到的 PDF 少了近三分之一内容。

- **新增 `tools/build_docs.py`**：`Markdown → HTML（设计版）→ PDF（headless Chrome/Edge 打印）` 单向构建。
  - 自研轻量 Markdown 解析：标题 / 段落 / 表格 / 列表（含嵌套）/ 引用块（渲染为提示框）/ 代码块 / 分隔线；行内支持 `**加粗**`、`` `代码` ``、链接，且**加粗包住内联代码**可正确嵌套（先占位后还原）。
  - 二级标题 = 一章（自动编号/配色/侧栏目录），三级 = 小节；生成封面、侧栏 TOC、**打印版目录页**（屏幕上隐藏，PDF 里单独成页）、页脚「本文件由 build_docs.py 自动生成，请勿手工编辑」。
  - 打印样式：封面单独成页、每章分页、表格/提示框/代码块不跨页拆分、`print-color-adjust:exact` 保留配色。
  - **`--check`**：比对 Markdown 三级标题集合与 HTML 的 `<h3>` 集合，缺一个就报错并退出码 1 —— 让「文档脱节」从静默变成可见失败。
- **新增 `docs/小杰选股系统-白皮书.html`（15 章 / 152.6 KB）与 `.pdf`（54 页，2.9 MB）**：内容与 `WHITEPAPER.md` 完全一致（82 个三级标题全部存在）。（⚠️ 此为第十四章「复刻规格」加入前的产物口径，最新构建见本文件顶部条目）
- **新增 `docs/小杰选股系统-开发指南.html`（14 章 / 79.0 KB）与 `.pdf`（36 页，1.6 MB）**：内容与 `DEVELOPER_GUIDE.md` 完全一致（67 个三级标题全部存在）。（⚠️ 同上，最新构建见顶部条目）
- **口径校对（Markdown 与后续产物同步修正）**：
  - `tests/` 实为 11 个 `test_*.py` + `conftest.py`（原写「13 个文件」）——白皮书第十一章目录树、开发指南 §8.1、CHANGELOG 同步改正。
  - `tools/_release_full_run.py` 注册 **24 套**（其中 7 套文件缺失自动 SKIP；原写「16 套」）——白皮书 §11.5、开发指南 §3.3/§8.1/§8.4 改为「注册 24 套，缺文件自动 SKIP」。
  - `daemon_task_matrix.json` 实际位于 `data/runtime/observability/`（原写在 `state/`）——白皮书附录 D 与开发指南 §10.1 的排查命令改正。
  - `risk_gate_shadow.jsonl` 现有 64 条记录（regime 闸 47 条），**全部 `name=测试股`，即测试夹具产物**——白皮书 §13.2 改为精确口径，避免读者误以为已有真实观察数据。
- **同步更新**
  - `README.md` 文档索引后新增「文档产物同步」说明（构建命令 + `--check` 用法）。
  - `docs/DEVELOPER_GUIDE.md` 新增 **§11.6 文档产物（HTML / PDF）同步**；§13.3 文档自检清单增加两条构建/校验项；附录 A 治理段补两条命令；附录 C 补「新文档若要出 HTML/PDF 就跑构建」。
  - `docs/WHITEPAPER.md` 附录 E 补「排版版产物」段落；附录 C/§11.5 脚本速查补 `tools/build_docs.py`。

- 本次**只改文档与新增一个文档构建脚本**，未改任何业务代码、配置、阈值或数据。

## V33.0 · 2026-11-30（当前基线 · 出场阶梯 v3 发版）

> 本版核心：出场结构从「固定 -3%/+6%」切换为 **ATR 阶梯 v3 + 组合级风控四闸**，
> 规则版本戳 `v2026-11-30A`。`regime_gate_mode` 仍为 `shadow`，
> 按 `docs/PLAN_EXIT_LADDER_V3_20261127.md` §4 第⑥步在观察期满后单独切换
> （就绪判定：`python tools/regime_gate_switch_readiness.py`）。

### 2026-11-30 · 第二批：H1 情绪硬闸 + 卖出冷却 + 买入分数下限 + 悲观口径补 ATR

- **H1 情绪硬闸（`core/sentiment_shadow.py` → `entry_gate`）**：扫描写入的情绪分
  ≤35 → 全部池禁新开仓（`all_block`）；35<x≤45 → P5 禁入队/禁执行（`p5_block`）；
  引擎买入批前统一判定，存量持仓照常按规则卖。读数失败按放行处理（fail-open，与 regime 闸同口径）。
- **卖出冷却（`rebuy_cooldown_days=1`）**：同一只票卖出当日禁止重买，次一交易日恢复。
  背景：30 秒持仓监控 + 2.5 分钟扫描下，「卖出 → 同一信号回买 → 再止损」的手续费绞肉机。
  只拦新买入：信号照常落库/推送，命中写 SKIP 流水（`REBUY_COOLDOWN:last_sell=…`），
  P5 待执行队列自动转 DROPPED。
- **买入分数下限（`min_signal_score`，默认 0=关，mode=shadow）**：此前买入链对综合分
  没有任何绝对下限，边缘分信号直接变成仓位。shadow 只把「本会拦下」的写进
  `risk_gate_shadow.jsonl`，跑出差集对比后再切 enforce（与其它闸同一套五步法）。
- **当日涨跌线切 shadow（`day_exit_mode=shadow`）**：双锚点冲突（买入价 vs 昨收）
  会把真实止损宽度随机化到 -1% ~ -6.7%，且在「买入价高昨收 6%」时变成必亏出场器。
  现只把「若执行会在何价卖出」记入 `day_line_shadow.jsonl`，收盘后自动复盘对照。
- **悲观回测口径补 ATR（`stop_rule_backtest.exit_cfg_kwargs_from_paper`）**：修复
  诚实报告的悲观口径漏传 `exit_mode` —— 引擎跑 ATR 阶梯、悲观回测却按 legacy 固定止损算，
  两边不是同一套规则。现两口径共用同一份出场参数（`tests/test_batch23_upgrade_ab.py` 锁定）。
- **出场阶梯 v3 专项接线补齐**：`_test_exit_ladder_v3.py`（L1–L17）、
  `_test_schema_migration_v3.py`（19 新列幂等迁移）、`verify_system.py` P0-16 三项就绪度体检。
- **测试**：新增 `tests/test_regime_gate_mode.py` 4 项（shadow/enforce 行为差异、
  enforce 正常环境不误拦、包含匹配语义）；全套 `pytest tests -q` 321 passed。

### 2026-11-27 · 出场阶梯 v3（ATR 风险预算）+ 组合级风控四闸 + 归因升级

- **七个结构性缺陷 → 新出场结构**（设计全文见 `docs/PLAN_EXIT_LADDER_V3_20261127.md`）：
  固定止损把「止损宽度」与「仓位规模」绑死（低波动被噪声打掉 / 高波动开盘破位）、
  固定止盈锁死 payoff（3R 与 1R 同价卖）、无保本、无时间维度、无行业上限、无组合熔断。
- **止损宽度** = `max(1.2×ATR14, 结构位距离)`，上限 4.5%（封顶时 `stop_capped=1` 落库）；
  宽度 <1% 拒绝开仓（一跳就破 = 没有止损）；ATR 只用买入日之前的 bar（防前视）。
- **出场阶梯**：+0.8R 卖 1/3 并保本（含费成本）×→ +1.5R 再卖 1/3 →
  余仓 `最高价 − 1.5×ATR` 移动止盈（floor=含费成本）→ T+3 未达 0.5R 且无新高换仓；
  <300 股不分批。止损位取所有生效线最大值（只紧不松，L6 用例锁定）。
- **分批记账**：`cost_released = 剩余 net_cost × 卖出股数/卖出前股数`，
  恒等式 Σ(各腿 pnl) == 整笔净盈亏（L10 锁定）。
- **组合级风控四闸（`core/paper_trading/risk_gate.py`）**：同行业 ≤3 只 /
  组合热度 Σ在险 ≤6% 净值 / 单日 -2% 或连亏 3 笔熔断（分批腿不算一笔，冷却 2 日自动恢复）/
  regime 冰点·退潮禁新开（shadow 只记录）。
- **新老口径隔离**：卖出按持仓行自己的 `exit_mode`，不按当前配置（半路换规则会让配对差分作废）；
  `atr_fallback` 单列分组；归因报表按 `rule_version` 分桶不跨版合并。
- **schema**：19 个新列（持仓 14 / 流水 9 / 净值 3，含 `position_key`），全部
  `ADD COLUMN IF NOT EXISTS` 幂等迁移；`store.apply_partial_exit` 按股数比例释放成本。
- **归因升级**：Trade 级聚合（分批腿并回一笔）+ Wilson 区间 + payoff + R 倍数 +
  MFE 捕获率 + 战法×环境二维 + 出场腿构成。
- **新增运维面**：`start_manual.bat` + `tools/manual_supervisor.py`（手动模式：崩溃自动拉起、
  Ctrl+C 即停不自动重启、写 `user_manual_stop.json`）、`scripts/net_split_route.ps1`（分流路由）。
- **配置可调性**：`min_signal_score` / `regime_gate_mode` / `day_exit_mode` 等月台闸
  全部带合法性校验（脏值回落 + WARN，拼错不会静默生效）。

### 2026-11-30 · 红牌链路重建（编号代际归一 + 拦截改为「落库打标」）

- **触发**：11-30 审计发现红牌闸「拦错方向」。三个叠加缺陷：
  1. 红牌表的 strategy_id 是 signal_log.strategy_ids 逗号 split 的**碎片**
     （`'"P5-13C"'` / `'["P5-12A"'`），每个战法被拆成 3~4 个桶独立统计；
  2. **裸号跨代际混账**：同一 `"P5-08"` 桶里混着旧 08（超级中军点火）与新 08（趋势质量）；
  3. 红牌闸只迁了 05A/B/C、12A/B 五条，旧 13B/13C/裸 08 完全漏拦，
     而裸 `"P5-08"` 反倒误拦了**新**趋势质量 —— 两个统计最差的战法（13B/13C，-1.54%/-2.30%/笔）没被拦。

- **修复**
  - 新增 `core/strategy_generations.py`：P5 旧↔新编号对照的**唯一来源**
    （旧 26 条映射 + 5 个已删除家族别名 + 代际分界 `20261117`）。
  - `core/stop_rule_backtest.py`：`simulate_one` 用 registry 原子正则还原碎片；
    `aggregate` 按 `signal_date` 判期次后经 `canonicalize_many` 折算再分桶
    —— 从根本上消灭碎片桶与裸号混账。**实测：81 个碎片桶 → 34 个干净桶，0 脏字符**。
  - `core/red_card_gate.py`：红牌表整体旧→新折算（旧表）/ 直读（`strategy_id_era=current` 新表）；
    候选侧只在带字母后缀的旧号上折算，**绝不**把现行裸 08 折成 13（防再次误伤）。
  - `core/go_live_gate.py`：重建红牌表时写 `strategy_id_era: current`。
  - **拦截语义变更**：红牌信号**照常落 signal_log**，写 `red_card_blocked` 列；
    只在入队/建仓/进池三个交易层动作上拦截。修掉「被红牌战法永不产生新样本 → 红牌永久无法解封」的死结。
    归因/统计可按 `red_card_blocked` 剔除。（`signal_log` 幂等加列，存量行 NULL）

- **测试**：新增 `tests/test_red_card_gate.py` 31 条（脏串抽取 / 代际折算 / 废别名丢弃 /
  闸门双向 / fail-open）。`pytest tests -q` **302 passed**。

- **口径影响**：本次修复后，红牌表的期望值不再被碎片稀释/混算；旧红牌表（8 条）的
  数字与新口径**不可横比**。下一次 `evaluate_and_save` 重建后的红牌表才是可信基线。

### 2026-11-28 · 统计样本门槛全链路上调（「样本多一点才好下结论」）

- **用户口径**：样本还是多一点更好。宁可报告里写「不知道」，也不要拿三四笔的运气当结论。
  本次只动**判定门槛**，不动任何战法、任何交易参数，也不改已有信号数据。

- **新门槛一览（旧 → 新）**

  | 位置 | 常量 | 旧 | 新 | 影响 |
  |---|---|---|---|---|
  | `core/paper_trading/honest_report.py` | `MIN_SAMPLE` / `STRONG_SAMPLE` | 10 / 30 | **20 / 60** | 每日诚实体检「样本不足」区、最优战法评选 |
  | `core/stop_rule_backtest.py` | `MIN_SAMPLE` / `STRONG_SAMPLE` | 10 / 30 | **20 / 60** | 回测表里的「样本充足/中等/不足」标签 |
  | `core/paper_trading/attribution.py` | `MIN_SAMPLE` / `STRONG_SAMPLE` / `TIER_STRONG` | 10 / 20 / 40 | **20 / 40 / 60** | 模拟盘归因：进榜下限、最优评选、裁战法门槛 |
  | `core/paper_trading/postmarket_attribution.py` | `MIN_SAMPLE` / `STRONG_SAMPLE` / `RED_CARD_MIN_SIGNALS` | 10 / 20 / 30 | **20 / 40 / 50** | p3/p4/p5 战法效果榜与红牌停用 |
  | `core/paper_trading/reporting.py` | `MIN_SAMPLE` / `STRONG_SAMPLE`（新增） | 10 / 硬编码 30 | **20 / 60** | 模拟盘排行榜样本标签 |
  | `core/strategy_effectiveness_dashboard.py` | `_SAMPLE_TIERS` | 30 / 10 | **60 / 20** | UI 快照成熟度分档（与 `FIELD_CONTRACT.md` 同步） |
  | `core/strategy_health_flags.py` | `MIN_SAMPLE_N` | 30 | **60** | 战法「负向/偏弱」判定与红黄绿标 |
  | `core/go_live_gate.py` | `MIN_TRADES` / `MIN_INDEPENDENT_DAYS` / `RED_CARD_MIN_TRADES` | 60 / 20 / 20 | **100 / 30 / 30** | 实盘放行门禁与红牌 |
  | `core/strategy_weight_optimizer.py` | `min_signals_promote/demote/deprecate`、`min_n_for_auto_apply` | 10 / 20 / 30、200 | **20 / 40 / 60、400** | 权重升/降/弃用建议与「自动应用」阈值 |

- **预期副作用（属于设计意图，不是 bug）**
  - 短期会有更多战法落到「样本不足 / 待复核」，最优战法评选可能连续若干天为空；
  - 实盘放行门禁更难通过（100 笔 + 30 个独立交易日 + 悲观期望 > 0 + CI 下界 > 0）；
  - 现有 310 笔 / 665 条信号的历史统计仍可看，但不再被当作「可裁断」证据。

- **`FIELD_CONTRACT.md`**：`sample_tier` 分档文案同步为 `样本偏少(1-19) / 样本中等(20-59) / 样本充足(≥60)`。

- **回归**：`python -m compileall -q core tools verify_system.py` EXIT=0；`pytest tests -q` **271 passed**；
  各模块 `_self_test()` 全通过（fixtures 已按新门槛调整：honest_report 65/80 笔、postmarket 红牌样本 60 条、gate 红牌 35 笔）。

- **回滚**：把上表「新」列改回「旧」列即可，无需改逻辑（常量即开关）。

### 2026-11-27 · P1 前端闸解耦（P2–P5 战法不再被 P1 准入否决）

- **用户口径**：P2/P3/P4/P5 所有战法选出来的票，P1 不作前端拦截，**以战法自身条件为准**；
  P1 只承担「底仓 + 候选票源」职责，参数可按底仓定位适当放宽。

- **新增 `core/p1_front_gate.py`（唯一口径）**：把「P1 底仓门槛」与「P2–P5 准入」拆成两套，
  全部由 `config.yaml → strategies.p1.p2345_front_gate` 控制，缺省/脏值**一律回落旧行为**：
  | 键 | 作用 |
  |---|---|
  | `block_on_p1_smooth_fail` | P1 平滑分未达标是否中断 P2–P5 战法循环（本次置 `false`） |
  | `apply_p1_min_circ_mv` | P1 底仓市值地板是否作用到战法层（本次置 `false`） |
  | `p2345_min_circ_mv_wan` | P2–P5 自己的市值地板（`0` = 不设，交给各战法 `circ_mv_min_wan`） |
  | `p1_gene_floor_when_blocked` | 未过闸放行时综合分用的 P1 基因分下限（`55`，防「战法满分被 P1 低分拖死」） |

- **接线点（4 处前端拦截全部拆除）**
  1. `core/scan/pipeline.py`：`if not p1_ok → p1_strategies_allowed=False` 改为按开关判定；
     放行时计入 `p1_prescreen.smooth_bypassed`，命中行打 `【P1未过闸·战法优先】` + `p1_front_gate_bypassed`。
  2. `core/scan/pipeline.py`：扫描层市值闸 `circ_mv < P1 地板 → continue` 改为 `p2345_mv_floor_yi`。
  3. `core/scan/pipeline.py`：命中后二次市值闸（原 `_p1_scan_min_circ_mv_yi()`）同上，并记漏斗原因。
  4. `core/scan/pipeline.py`：综合分 `p1_gene * w_gene` 改用 `p1_gene_score`（仅未过闸放行时抬到下限，
     展示用 `p1_score` / `p1_score_raw` 仍是真实分）。
- **战法层**：`core/strategies/strat_base._p1_min_circ_mv_yi_strat()` 改为经 `core.p1_front_gate` 取地板
  → `strat_p3_intraday` / `strat_p4_tail` 入口那份 `circ_mv < P1 地板 → return res` 自动跟随开关；
  `core/scan/utils._extract_scan_surface_metrics` 的截面分位采样地板同步解耦（否则量价分位基准被 P1 抬高）。

- **P1 参数按底仓定位放宽**（只影响底仓池大小，不再影响 P2–P5 出票）
  `min_score` 48→42；profile：strict `pass_line` 50→46 / `min_score` 56→50，
  neutral 48→44 / 48→42，relaxed 45→41 / 42→36。

- **回归**：`python -m compileall -q core service tests` EXIT=0；`pytest tests -q` **271 passed**
  （新增 `tests/test_p1_front_gate.py` 16 项：脏配置回落、地板解耦、基因分补偿、pipeline 接线静态断言）。

- **回滚**：`config.yaml` 里把 `block_on_p1_smooth_fail` 与 `apply_p1_min_circ_mv` 改回 `true` 即恢复旧行为，无需改代码。

### 2026-11-27 · 战法与 P1 准入的结构性冲突修复（配置补齐 + 意图登记表 + 打分豁免）

- **配置可调性补齐（0 缺失 / 0 死键）**：审计列出的「不可配置策略」全部落位 config.yaml。
  P2 补 14 个 s* 键、P3 补 38 个、P4 补 78 个、P5 补 36 个（含 P5-21 高位旗形 s15_* 与 P5-26~P5-31 的 s26_*~s31_*）。
  机械验证：`p2/p3/p4/p5` 的 dataclass 字段与 YAML 键现在完全对齐，`_dead_keys()` 全空。
  取值一律与 dataclass 默认值一致 —— 补齐的是**可调性**，不是行为。

- **A 类·入口冲突（2 条）**
  - `P3-11 RSI 超跌反转`：RSI≤30 与 P1「站上 MA60 + ma20>ma60 + MA20 前闸 + 深海防线」在数学上互斥，
    挂在 P1 池上恒 0 命中。新增 `core/scan/rescue_lane.py` 反向域救援通道：绕开 P1 形态闸、
    只保留市值/ST/停牌等致命项，取数上限由 `s18_rescue_max_candidates`（默认 120）控制。
    **命中强制降级为观察信号（👁️），不进主池、不占名额、不放行黄金门禁、不写正式 signal_log。**
  - `P5-26 首板低开候补`：`s26_circ_mv_min_wan` 从 20 亿对齐到全局地板 120 亿。
    20 亿口径与 P1 的 120 亿下限直接矛盾 —— 写多少都等于没写（被票池掩盖）。对齐后这个参数第一次真正生效。

- **意图登记表 `core/strategy_intent.py`（新）**：把「战法前提与 P1 是否同向」写成代码。
  domain = `trend` / `counter_trend` / `mixed`，relief 标记 = 该战法可豁免的全局惩罚
  （`high_bias` / `crowding` / `upper_shadow` / `deep_sea` / `drawdown` / `macd_flip` / `negative_pct` / `near_ma20` / `turnover`）。
  未登记战法一律保守默认（trend + 无减免）——**漏登记不会放松风控**。

- **B 类·打分张力（9 条）** —— relief 已接到每一个真实打分点：
  - `detectors_market._calc_safety_factor(relief=)`：高位乖离 / 短期超买 / 脱离筹码 三项按标记豁免
  - `detectors_market._calc_crowding_penalty(relief=)`：命中 `crowding` 时不降权（crowd_score 仍保留供分层）
  - `pipeline`：`safety_factor` 原本在战法循环**之前**按票粒度算一次就复用（那时还没有命中清单），
    现改为命中后按 `relief_for_hits(hits)` 重算；`actual_penalty` 与最终分同步用 `_safety_eff`
  - `pipeline`：P1 分项豁免回补 —— 「高位熔断」的真实扣分从 `score_details['高位熔断扣分']` 读回，
    「波段涨幅/启动势能」按中性基线（3 分）部分回补，只补被误伤的部分，硬闸不受影响
  - `strat_p4_tail`：⑦「贴日高」惩罚按 `upper_shadow` 豁免（P5-27 首阴的形态前提就是收盘回落）
  - `strat_p5_postmarket`：①②③④⑤⑥ 六条尾盘惩罚与「高位爆量派发」统一走 `_p5_add_pen(...)`，
    按标记决定是否施加；被豁免的写进 `detail['尾盘惩罚豁免']` 便于复盘
  - P4-13 倍量过左峰（bias≤18%）、P2-01 主升浪确认（开盘破 20 日新高）、P3-01 右侧起爆（MACD 刚翻红）、
    P3-09 缩量分歧低吸（bias20 下沿）、P4-11 长下影收回（pct 到 -5%）、P5-12 机构龙虎回踩（pct≤0）、
    P5-27 龙头首阴（长上影）、P5-28 龙回头（高回撤）均已逐条登记并接线。

- **P1 侧两处误杀修复**
  - **MACD「刚翻红」通道**（`single_stock.py`）：P3-01 要求「昨柱≤0、今柱>0」——昨柱越负翻红越强，
    但越会撞 P1 的柱体斩杀线（-0.43%/-0.55%/-0.65% 股价）。现当「今日柱>0 且昨日≤0」时放宽一档；
    仍在绿柱区的票不受保护（风控力度不降）。
  - **`s10_touch_bias_ma20_low` -3.0 → -1.5**：P1 的 near_ma20 闸等价 bias≈-1.5%，
    区间下沿到 -3% 的票永远进不了底仓 ⇒ 该下沿不可达。对齐后实验室调这个值得到的效果与生产一致。

- **C 类（其余约 40 条）**：逐条核查后确认无封锁问题 ——
  P2 的 PE≥0 / 换手≥3.5% / bias≤6%、P4 的双均线、P3-08 的 PE≤20、P5 的 PE≥0 + 三连负
  都属于「战法自身比 P1 更严」，是设计意图而非冲突。P4-06 显式读 `p1_score`（已由 pipeline 注入 rt，工作正常）。
  另确认所有池的 (low, high) 阈值对无倒挂（无恒假条件）。

- **新增机械防线（测试）**
  - `tests/test_strategy_intent.py`（37 项）：登记表自洽、sid 规范化、未登记=保守默认、
    **棘轮：每条注册战法必须已登记或在 `KNOWN_UNREGISTERED` 白名单（只减不增）**、
    counter_trend 名单固定、rescue_lane 安全约束（强制观察、只保留反向域命中、上限/ST 过滤），
    以及**端到端验证 relief 真的改变打分**（防「登记了但没人读」的死标记）。
  - `tests/test_config_contract.py`：新增 `(low, high)` 区间自洽检查（默认值 + 生效配置两轮），
    机械兜住「s6_pct_low=2.5 > s6_pct_high=0.0」这类静默死策略。
  - 全套 255 项通过。

### 2026-11-19 · 测量层修复（已验证）· 采样语义对照（配对差分已验证）

- **【已验证】signal_log.log_date 为 DATE 类型**，历史统计函数用 'YYYYMMDD' 字面比较 → 样本静默归零（首跑 0/0 笔）。已修 signal 查询与 `_load_bars` 的日期归一化（REPLACE 去横线）；同窗口：修复前 0 笔 → 修复后 228 笔（去重口径）。
  全局 DATE 扫描（`tools/audit_date_compare.py`，静态 15 嫌疑行 + 双参数动态对照）：`daily_data.trade_date` 为横线格式，硬编码 'YYYYMMDD' 直接比较同样会静默归零（已随 `_load_bars` 一并修复）；零点守卫模板已写入工具，明日随报告补丁集成（窗口内有记录但查询 0 行 → WARN）。
- **【已验证】补丁 A 采样语义修复（配对差分）**：同一批信号、仅切换止盈触发语义（日内 high 触线 ohlc vs 仅收盘触线 close_only；止损两口径同看 low、成交价一致），配对差分 n=221、均值差 **+0.523%/笔**、95% CI **[+0.274%, +0.813%]**（10k bootstrap，对子序固定可复现）。
  非零对子 14/221（|diff|>1e-9；|diff| 分位 p50=p90=0、p99=9.01%、max=9.24% → 其余对子逐分相同）：13 对 TAKE_PROFIT→STOP_LOSS（日内触顶被旧采样错过、后转为止损，每对 +8.99% ≈ 止盈上限 +5.87 − 止损 −3.12，规则算出来的价差）、1 对跳空高开越线（B 卖出价更高，−1.28%）。
  路径反转 13 对的分布：战法集中于 P5 系（P5-13 分支 5 对、P5-05 分支 3 对、P3-15 仅 1 对）；信号日分散 8 天（10-09 ~ 11-10），无单日集中 → 常态性缺陷而非事件性偏差。
  7 个 B-pending 剔除对子（A 均为贴近 +5.87% 上限的止盈）两种参照口径：①视同与 A 一致（diff=0）→ 组均值差 +0.507%；②B 侧按窗口末 0% 记（diff=A 收益）→ +0.685%；两档均高于 CI 下界。
  **适用边界（限价成交率敏感性）**：机制前提「日内 high 触线 ⇒ 限价单成交」；设成交率 x，配对均值 ≈ (13×8.99×x − 1.28)/221 → x=100%: +0.523%、x=80%: +0.417%、临界 x≈52.5% 时仍高于 CI 下界 +0.274%。两周后以实盘「触价止盈单实际成交率」复验该边界。
  恒等式 sum_A−sum_B = 差集贡献(+40.53%) + 共同对子价差(+115.64%) 代数闭合，差集与止盈上限口径自洽。
- **【已验证】补丁 B1/B2（TWR 重放）**：capital_event 表（INJECT/WITHDRAW 为唯一 flow）+ TWR 序列（`tools/twr_replay.py`）：11-18 伪收益 +207.9% → **−0.0000%**（注资 2,000,025 只进 flow）、11-19 累计 **−3.77%**（≈ 100 万本金口径 −3.8%）；断档 11-09~11-13 stale=1 不进指数（缺口涨跌并入恢复首日）；历史净值行不回写，展示层一律以 TWR 序列为准。
- **口径事实（规则级，非噪声）**：现行 +6%/−3% 出场组合（配对口径 228 笔）期望 **−1.18%/笔**、盈利因子 ≈0.55、隐含盈亏比 ≈1.67、保本胜率 ≈37.5%。→ 下一步主线为出场结构重构（移动止盈/分批），不做阈值微调。
- **口径注记**：A/B 样本 228 vs 221，差集是「close_only 下窗口结束未走出结果」的 pending 对子（7 对），已用配对差分剔除。signal_log 同日同票重复行经判别 SQL（GROUP BY ts_code, log_date, COUNT(DISTINCT pool)）全部为**跨池合法并发**（14 组，P3/P4/P5 各自命中，0 组同池重复）——属设计行为而非写入端缺陷，写端幂等键非当下必需；配对按唯一(代码,日期)合并（同一交易路径），排行榜按条计数会把同一笔路径计两次，计数口径按 (pool, code, log_date) 修正列入明日补丁。

### 2026-11-19 · 机构操盘日记策略移植（用户要求，源：《最新笔记2.0》80 页投顾笔记）

- **同日定档（用户要求）：5 条战法直接买入档落地，不走观察档单发路径**
  - P5-28~P5-31 在 `_P5_ACTION_PRIORITY` 登记为「低吸」档（单发即构成可进池命中），并入 `B结构买点` 共振维度
  - P4-11 从 `obs_strats` 移入正选注册表（`P4-01~P4-08` 之后），命中即走正选进池
  - 由既有 100 天模拟盘直接检验；表现不达标届时按机制下线，不再单设「转正」环节
- **P5 买入档新增 4 条**（初版为观察档，同日按用户定档改为买入档·低吸）：
  - `P5-28·★龙回头下影承接`：第一波有力度（近10日≥2板 或 近20日区间涨幅≥28%）→ A字缩量回调 → 长下影（下影≥实体×2、下影/振幅≥50%）收平/收红；次日 2% 内小阴小阳=支撑有效（由 P2 竞价观察承接）
  - `P5-29·★首板回踩情绪点`：近5日首板 → 回调期（昨日非涨停）→ 今日缩量、收盘回踩近5日区间中值（情绪释放点）上方、不破首板低点；换手≥3%、流通市值≤300亿（日记原口径）
  - `P5-30·★高量柱攻防线`：近20日（不含当日）最大量柱当日 high/low 即安全线/风险线（虚顶虚底近似）；今日缩量回踩安全线并收回其上、未破实底、未过度偏离
  - `P5-31·★金叉共振回踩`：5/10日线近3日内金叉 → 回踩 ma5/ma10 带缩量止跌 → 收盘站回 ma10 上方
- **P4 买入档新增 1 条**（初版为观察档，同日按用户定档并入正选注册表）：
  - `P4-11·★长下影破位收回`：盘中长下影有效跌破近20日支撑、恐慌放量（量比≥1.2）、尾盘收回支撑上方 ⇒ 低位恐慌洗盘尾声；止损=当日最低（迈瑞医疗 20240416 案例口径）
- 新增派生列：`high_5_prev / low_5_prev / limit_cnt_5 / vol_peak20_high / vol_peak20_low`（P5 面板）；新增 `_low_20_prev`（P4）
- 配置：阈值全部落位于 `P5PostmarketConfig.s28~s31_*` / `P4TailScreenerConfig.s16_*`（config.yaml 可覆盖，缺省即默认）
- 训练/验证：`strategy_labels`（买入档文案）、entry_reason/buy_hint、`_P5_ACTION_PRIORITY`（低吸）、P4 正选注册表同步登记；P4 战法口径文案（`strat_p4_tail._strat_hint`）新增 P4-11 分支
- 新增专项冒烟测试 `tools/_test_diary_imports_smoke.py`（30 项断言全过）；回归 `_test_release_regressions6` 34/34 通过
- 未移植项（数据栈不支持，避免伪实现）：十种分时形态（需分时/逐笔）、五大盘口语言（需 L2 盘口）、盘口数字密码（不具统计显著性）

### 2026-11-17 · P3/P4 并扫 P5 观察名单 + P5 次日闭环落盘修复（用户要求）

- P5 扫描成功后落盘 `data/runtime/state/p5_last_session.json`——修复断点：写入函数此前无调用方，09:35 早盘二次验证长期空转、次日闭环缺名单来源
- P3/P4 扫描票源改为「当日 P1 底仓 ∪ 前一交易日 P5 名单」：去重、增补项按日缓存；名单票被当日底仓门槛剔除仍进扫描面（战法照跑），仅 ST/退市/停牌/无有效K线等致命项拦截；名单陈旧/异常时自动降级为纯底仓
- 新增开关 `config.yaml → p34_union.include_p5_watchlist`（默认 true）
- 新增专项测试 `tools/_test_p5_union_scan.py`

### 2026-11-17 · 启动脚本受控绕过开关（运维）

- `start_daemon_24x7.bat` 新增 `--skip-verify` 参数：停机（错过晚间链）导致 P0-11/P0-12 状态滞后的场景，可先拉起守护让当晚晚间链自愈；不改变任何运行期门禁，且对 `--unattended`（看门狗/自启动）永远无效
- README FAQ 补充该场景的处置说明

### 2026-11-17 · 模拟盘卖出规则调整（用户要求）

- **止盈 +8% → +6%**：整体盈利达到 +6% 即无条件卖出（`take_profit_pct: 6.0`）
- **新增「当日涨幅离场」**：相对昨收当日涨幅达到 +6% 即无条件卖出，止盈性质、与持仓成本盈亏无关（`day_rise_exit_pct: 6.0`，对称于既有的当日跌幅 -3% 规则）
- 出场原因新增 `DAY_RISE`；原因优先级改为 止损 > 当日跌幅 > 止盈 > 当日涨幅 > 到期
- 回测（`stop_rule_backtest`）、归因/排行榜（`DAY_RISE` 分桶与统计列）、诚实报告、UI 文案、回归测试全部同步更新
- 详情：`docs/PAPER_TRADING_DESIGN.md` §1（规则表）

## V32.0 · 2026-11-17（当前基线）

**首个 git 基线提交 `2d81022`「初始提交：V32.0 全系统基线（2026-11-17 审计与清理后）」**

- 全系统审计与清理：274 个 `.py` / 约 10.0 万行全量语法编译零错误；清理 `__pycache__`、过期日志、损坏备份、一次性探针脚本等（清单见说明书第十一章）
- 体检基线：`verify_system.py` 53 通过 / 6 失败（其中 4 项为 daemon 独占 DuckDB 的环境态，1 项为停机 33 小时导致的数据落后，当晚晚间链自动追赶）/ 1 警告
- 回归基线：`_test_p0_10_gate` 15/15 通过、`_test_go_live_fixes` 11/11 通过、快照无凭据审计通过
- 新增 `README.md`、`CHANGELOG.md` 项目配套文档
- 启用 git 版本管理（`.gitignore` 补强：`_ext_repos/` 外置、根目录一次性脚本隔离）
- 详情：`docs/SYSTEM_OVERVIEW.md` 第十一章

## 2026-11-14 ~ 11-16（V31.x 并发修复期）

- **P0 修复（2026-11-13）**：模拟盘止损失效问题——旧实现把出场监控绑在主循环线程上（盘中实测 LOOP_GAP 125.5 秒），改为独立线程按秒级节奏监控
- 网络容错体系：`core/net_health.py` 代理/直连双探活 + 告警本地账本落盘（断网不再静默）；关键域名绕过代理直连
- 日志安全：企微 Webhook URL 打码（`_mask_webhook_url()`），异常串不再携带 key
- 模拟盘停机缺口净值回填（幂等、缺口内有成交则拒绝补写，防编造现金口径）
- 防假成功守卫：增量同步「报成功但库内查不到该日数据」时拒绝写 `last_sync_ok`
- 回归护栏：`tools/_release_full_run.py` 一键回归 + 应到交易日口径用例集
- 详情：`docs/FIX_EXEC_REPORT_20261114_R3.md`、`docs/GO_LIVE_AUDIT_20261114.md`

## V31 · 2026-10（P1 评分 A/B 升级）

- P1 多维平滑评分上线，AB 对照评估流程建立
- 详情：`docs/V31_P1_AB_UPGRADE_LOG.md`

## V30 · 2026-10（上线硬化）

- 15 项 P0 启动门禁体系（`verify_system.py` 定型）
- 120 亿市值底线三层保险（取数层 / 写库层 / 启动体检）
- 数据新鲜度与流水线状态门禁（`sniper_pipeline_state.json` 口径）
- 详情：`docs/V30_UPGRADE_LOG.md`、`docs/V29_TODO.md`

## V27 / V28 / V29 · 2026-09 ~ 10（功能演进期）

- 战法库扩充与评分校准（影子过滤器、效果榜、热度面板）
- 企微推送体系（防刷去重、推送账本、合并简报）
- 详情：`docs/V27_UPGRADE_LOG.md`、`docs/V28_UPGRADE_LOG.md`

## V26.88 及之前 · 2026-09 及以前（架构定型期）

- 大模块拆分（`db_core` / `data_fetcher` / `scan_engine` 三件套）与向后兼容 shim（契约见 `SHIM_API.md`）
- DuckDB 单写者 + 读写分离连接池、UI/daemon 互斥编排（`process_orchestrator`）
- 五阶段流水线（P1~P5）与 24x7 守护调度链定型

---

*维护约定：每个含用户可感知行为的升级（新战法、门槛调整、调度变更、修复）在发版时同步更新本文件，并关联 `docs/` 下对应报告。*
