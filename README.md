# 小杰AI选股系统 Pro · Xiao-Jie Stock Selection System

> **版本：V33.0**（`APP_VERSION` 实值仍为 V32.0，发布时一次性 bump）｜ **2026-12-30 实时观测看板 ERA4**：四层决策布局 / 板块最强最弱 + 近1周近1月 / 仓位风险·退出计划·成本滑点·交易质量·分桶归因·板块资金流 / 双轨数据护照（门禁收盘口径 + 实时观测口径）/ 全市场实时市场宽度（每 2 分钟，5932 只覆盖 99.98%）/ 按卡分频刷新（详见 [白皮书 §15.7](docs/WHITEPAPER.md) 与 [开发指南 §14.补.12](docs/DEVELOPER_GUIDE.md)）｜ 2026-12-17 界面与可用性增量：Streamlit 深色主题 / 首屏秒开 / daemon 运行时只读快照 / 企微长文分片 / 票源口径对齐（详见 [白皮书 ADR-27](docs/WHITEPAPER.md) 与 [开发指南 §14.补二](docs/DEVELOPER_GUIDE.md)）｜ Python 3.11（项目内置 `_pyenv/venv`；看板服务用 `C:\Python312\python.exe`）｜ 运行平台：Windows 10/11 ｜ 存储：DuckDB 单文件

一套面向 A 股的个人量化选股系统：**P1 底仓票源 → 盘中扫描 → 盘尾/盘后复盘**的全天候流水线，配合企微推送、模拟盘实验与 24x7 守护进程。全系统围绕一个 DuckDB 单文件库运转，代码与运行状态分离，运行时产物不入版本库。

本仓库为**私有项目**，仅供个人研究与实盘辅助，不对外提供服务。

> **2026-12-30 ERA4 实时观测看板**：`live_panel/` 由「7 板块展示」升级为「四层决策布局」——① 决策层（仓位风险/退出计划 R 倍数/成本滑点交易质量/双轨数据护照/实时市场宽度）、② 市场与执行层（最强+最弱板块含近1周近1月/新闻 TOP5/分桶归因/板块资金流/成交/被拦/隔夜名单）、③ 研究与复盘层（持仓体检/战法体检）、④ 诊断层（折叠 DB/Agent）；移除热股、自我进化、DB 健康主卡。`rt_breadth.py` 盘中每 120 秒全市场采样 5932 只，提供实时观测护照与实时宽度；**交易门禁护照仍由 daemon 收盘日线权威生成，不被实时行情替代**（fail-closed）。完整契约见 [开发指南 §14.补.12](docs/DEVELOPER_GUIDE.md) / [白皮书 §15.7](docs/WHITEPAPER.md)。

> **2026-12-28 池收敛 + 分池买入时点（用户口径）**：**P2 竞价与 P6/P6L 已全局退役**（历史行仅保留审计留痕，不再扫描/推送/建仓）；现行活跃池为 **P1 底仓票源 / P3 盘中 / P4 盘尾 / P5 盘后**，原子战法 **66 条**（P3 15 / P4 20 / P5 31）。买入窗口：**P3 10:30–14:29**（午休阻断）；**P4 14:30–14:56**（14:57 起停止新开仓）；**P5 次日 09:35 早盘二次验证后–10:29**（验证缺失 09:45 兜底）。窗口外只入队；实际成交推送企微；回退开关 `paper_trading.entry_window_enabled: false`。基线版本 `rule_version: v2026-12-28B`（冻结 10 个交易日）。

> **新读者从这里开始**：[技术白皮书（为什么这样设计 + 当前状态 + 已知限制）](docs/WHITEPAPER.md) → [开发指南（怎么改、怎么测、怎么发布）](docs/DEVELOPER_GUIDE.md) → [使用说明书（逐条战法与参数）](docs/USER_MANUAL.md)

## 免责声明

本系统输出的任何选股、评分、信号与推送内容均为程序化统计结果，**不构成投资建议**。股市有风险，入市需谨慎，任何交易决策及其后果由使用者自行承担。

---

## 功能特性

- **分池选股流水线**：P1 底仓（票源底座，盘后全量重建）/ P3 盘中信号 / P4 盘尾 / P5 盘后（真龙）——**66 条原子战法**（P3 15 / P4 20 / P5 31），注册表以代码为准
- **战法库**：多策略并行评分与加权合成（注册表详见 `config.yaml` 的 `strategy_scores`），配套实盘效果榜与影子过滤器评估
- **120 亿市值硬门禁**：取数层（`_mv_gate`）+ 写库层（`enforce_mv_floor`）+ 启动体检三层保险，低于底线的股票不允许进入数据库
- **企微推送**：信号推送 / 告警 / 早盘简报 / 战法榜，内置防刷去重与日志脱敏（`scrub_secrets`），推送卡片直接给仓位/止损/止盈/持有周期
- **模拟盘**：P3–P5 信号自动买卖实验（独立监控线程按秒级止损，不随主循环阻塞），**出场阶梯 v3（ATR 风险预算 + 分批止盈 + 保本 + 时间止损）**，组合风控四闸（行业 / 热度 / 熔断 / regime），每日结算净值；分池买入时点按 v2026-12-21B 执行，所有实际买入/卖出成交均推送企微
- **24x7 守护**：京东自调度链（08:50 早盘补位 → 09:35 P5 验证 → 盘中 P3/P4 → 19:45 晚间增量 → 19:55 P1 → 20:05 P5），错过整分自动补跑，非交易日自动跳过
- **防假成功守卫**：增量同步「报成功但库内查不到该交易日数据」时拒绝放行后续链路，避免静默缺数据
- **健康门禁体系**：启动前 **16 项 P0 体检**（`verify_system.py`）、运行中巡检（`tools/system_health.py`）、停机窗口全量体检（`full_health_check.bat`）、每日 DB 体检落盘、外置心跳看门狗
- **实验与判卷体系**：`shadow → 差集对比 → enforce` 五步法；**放行门禁**（样本/独立日/悲观期望/CI/集中度/红牌六条）、**止损跳空归因**（U9）、**分数三把尺子**（U1）、**止血阀**（U8）、**停机条件写死**（学费回撤 12% / 反证判卷日 2027-01-25）
- **可回滚治理**：`rule_version` 版本戳（归因不跨版本合并）+ config hash 快照与一行回滚（`tools/config_snapshot.py`）
- **界面与可用性（2026-12-17 增量）**：Streamlit 深色玻璃主题（`ui/theme.py`：Hero / KPI / 骨架屏 / 胶囊，全站统一深色，`st.dataframe` 随之变深）；首屏骨架屏先出框架、`init_or_ensure_tables()` 首屏后懒执行、只读连接「跨进程占库冷却」、P1 补水可用性闸——首屏从数十秒降到几秒
- **运行时只读快照（2026-12-17 增量）**：daemon 独占主库时，UI 自动只读回退到 `live_panel/cache/live.duckdb`（VSS 卷影快照，与 8787 同源、每 60s 刷新），可在 daemon 运行时看盘（最多约 60s 旧）；页面顶部明示数据来源与年龄
- **实时观测看板 ERA4（2026-12-30 增量）**：`http://127.0.0.1:8787`（`C:\Python312\python.exe live_panel/server.py`）；四层布局 + 按卡分频刷新（10s/60s/300s）+ 折叠记忆/空卡隐藏/小屏适配；板块热度同时给最强 TOP6 与最弱 BOTTOM6 并附近 1 周（5 交易日）/近 1 月（21 交易日）市值加权累计涨跌幅；新增 `/api/risk`、`/api/cost`、`/api/attribution` 只读聚合；`live_panel/rt_breadth.py` 盘中每 120 秒采样全市场 5932 只，给出实时涨停/跌停/炸板/封板率/连板梯队/昨涨停溢价与**实时观测护照**（仅观测，不替代收盘日线门禁）
- **双轨数据护照（2026-12-30）**：门禁护照 = `data/runtime/state/data_passport_current.json`（daemon 收盘日线权威，决定能否买入，日期不匹配即 fail-closed）；实时观测护照 = `live_panel/cache/rt_breadth.json`（腾讯行情盘中刷新，只做盘中观察，顶栏徽标同时显示实时时间与门禁状态）；两者不混用
- **推送与票源口径（2026-12-17 增量）**：企微 markdown 按 **UTF-8 字节**截断（修复 40058 `content exceed max length`）+ 长报告分片发送（不丢内容）；`__paper_ok__` 改为 `save_signal_log` 落库成功后才打标，**模拟盘买入的票一定能回查 signal_log**（票源统一=同一集合）；P4「建议最低分」展示=真实交易门槛

## 架构要点

```
┌───────────────────────────── DuckDB 单文件库 ─────────────────────────────┐
│                     data/quant_data.duckdb（约 244 MiB）                   │
└──────────────┬────────────────────────────────────┬───────────────────────┘
               │ 单写者锁（全机唯一写入进程）          │
      ┌────────┴────────┐                  ┌────────┴────────┐
      │  auto_sniper_    │                  │  Streamlit UI   │
      │  daemon.py（24x7）│                  │  ui/app.py      │
      │  调度+扫描+推送    │                  │  盯盘大屏/复盘    │
      └────────┬────────┘                  └─────────────────┘
               │                            ※ UI 与 daemon 写入互斥；daemon 运行时 UI 可经快照库只读看盘
        ┌──────┴──────┐
        │ data/ 数据层 │ Tushare 主通道 + HiThink 特色 + 实时行情
        └─────────────┘
```

- **单写者原则**：DuckDB 全机只允许一个写入进程。UI 与 daemon 由 `core/process_orchestrator.py` 的 sentinel 锁互斥，`start_server.bat` 探测到 daemon 在跑会拒绝启动（反之亦然）
- **读写分离**：daemon 运行时独占库文件，其它进程的只读连接会被快速回退（不是重试阻塞），体检类脚本在 daemon 运行时的读库项会降级为 WARN——这是设计内行为；**2026-12-17 起，UI 进程在主库被 daemon 独占时会自动只读回退到 `live_panel/cache/live.duckdb`（VSS 卷影快照，与 8787 看板同源、每 60s 刷新），因此可在 daemon 运行时看盘（最多约 60s 旧）；`XJ_READ_SNAPSHOT_FALLBACK=0` 可关闭该回退**
- **网络容错**：内置网络体检（代理探测 + 直连可达性），代理失联时业务自动走直连兜底；断网告警走本地账本落盘，不静默

## 目录结构

```
xiaojie/
├── auto_sniper_daemon.py      # 24x7 守护进程主入口（调度/扫描编排/晚间链/推送兜底）
├── constants.py               # 全局常量（APP_VERSION / 各闸门槛 / 市值底线等）
├── config.yaml                # 配置（含凭据；不入库，需自行准备，见「快速开始」）
├── verify_system.py           # 启动前强校验（16 项 P0 门禁，任一失败拒绝启动）
├── run_lab.py                 # 策略实验室（独立 Streamlit 进程，与盯盘大屏隔离）
├── start_server.bat           # 启动 UI（streamlit ui/app.py；含互斥检测）
├── start_daemon_24x7.bat      # 启动 24x7 守护（先体检后进看门狗循环）
├── full_health_check.bat      # 停机窗口全量体检（目标 0 FAIL）
├── weekly_maintenance.bat     # 每周库维护（VACUUM）
├── install_all_deps.bat       # 一键安装依赖（生产用 requirements.lock）
├── requirements.txt           # 依赖下限（开发用）
├── requirements.lock          # 精确锁版本（生产/新机器部署用）
├── requirements-daemon.txt    # 守护进程附加依赖
├── core/                      # 核心引擎（扫描/战法/评分/P1~P5/通知/体检/调度器）
├── data/                      # 数据层（DuckDB 连接池/取数/同步/限流/实时期价/特征）
├── ui/                        # Streamlit 界面（盯盘大屏/模拟盘/战法榜/侧边栏）
├── service/                   # 服务层（异步扫描桥接等）
├── tools/                     # 运维与回归脚本（体检/巡检/回归测试/备份/探针）
├── scripts/                   # 辅助脚本
├── docs/                      # 全部技术文档（说明书/审计/升级日志，见「文档索引」）
└── data/runtime/              # 运行时产物（日志/状态/锁，不入库）
```

## 快速开始

### 1. 环境

- Windows 10/11，Python 3.11（项目自带 `_pyenv/venv`，启动脚本优先使用它）
- 依赖安装：

```bat
REM 开发/临时环境
pip install -r requirements.txt
REM 生产/换机部署（必须锁版本，防止拉取未验证的新版组合）
pip install -r requirements.lock
```

### 2. 配置

`config.yaml` 含 Tushare token、HiThink / DeepSeek API Key、企微 Webhook 等**明文凭据**，出于安全考虑**不入版本库**。新环境需要自行准备（字段结构可参考说明书第四章与附录 E 部署清单），并确保：

- `data_fetch` 相关市值门槛不低于 120 亿（`DATA_FETCH_MIN_TOTAL_MV_WAN`）
- 企微 Webhook 至少配置一条（主 + 备）
- 时区锚定 Asia/Shanghai（体检会校验）

### 3. 启动

```bat
REM 方式一：盯盘 UI（人工看盘/调试时用；与 daemon 互斥）
start_server.bat

REM 方式二：24x7 守护（自动调度全流水线；先跑 verify_system.py 门禁）
start_daemon_24x7.bat

REM 策略实验室（独立进程）
streamlit run run_lab.py
```

> UI 与 daemon 的**写入**不能同时运行（DuckDB 单写者）。切换写场景时：Ctrl+C 停当前进程 → 启动另一进程。

> **2026-12-17 增量 · daemon 运行时也能看盘（只读）**：daemon 独占主库时，Streamlit UI 会自动只读回退到 `live_panel/cache/live.duckdb`（VSS 卷影快照，与 8787 看板同源、每 60s 刷新），最多约 60s 旧；扫描 / 启动洗盘等**写操作仍需先停 daemon**。相关开关：`XJ_READ_SNAPSHOT_FALLBACK`（默认 1，设 0 关闭回退）、`XJ_SNAPSHOT_MAX_AGE_SEC`（默认 600，超龄判陈旧）、`XJ_READ_LOCK_COOLDOWN_SEC`（默认 3，跨进程占库只读冷却）。

### 4. 验证

```bat
python verify_system.py          REM 启动门禁（exit 0 = 可上线）
python tools\system_health.py    REM 运行中巡检（OK/WARN/FAIL 速览）
full_health_check.bat            REM 停机窗口全量体检（daemon 必须先停）
```

## 每日调度节奏（daemon 注册表）

| 时点（北京时间） | 任务 |
| --- | --- |
| 07:00 | 每日系统体检摘要 |
| 08:00 | 每日 DB 体检落盘（为早盘编排提供数据基础） |
| 08:40 / 08:41 | 模拟盘初始化 / 持仓监控线程看护 |
| 08:50 | 早盘编排入口：清企微防刷缓存 → 早盘补位链（同步 / 条件性补 P1） |
| 09:05 | 战法榜早盘推送 |
| 09:18 | 早盘合并简报（企微一条 Markdown） |
| 09:35 | P5 早盘验证快照 |
| 15:05 | 模拟盘收盘结算（写日净值） |
| 18:30 / 18:45 | 信号 T+N 回填 / 战法效果榜推送 |
| 19:45 | 晚间日线增量同步（含 sync_recent_days 与补洞；已最新则跳过） |
| 19:46 | 晚间 HiThink 特色数据同步 |
| 19:55 | P1 全量重建 + ≥65 高分池推送（依赖 19:45 同步成功） |
| 20:05 | P5 盘后扫描（依赖当日同步 + P1 落盘） |
| 20:30 | 晚间安全压缩 |
| 每 30 分钟 | WAL checkpoint（防止 7×24 运行后 .wal 膨胀） |
| 03:00 | 每日全量 VACUUM（守护进程内零侵入） |

> 错过整分时间点在窗口内自动补跑；非交易日自动跳过；交易窗口（09:00~15:30）内不执行库维护类任务。

## 数据与日志

| 内容 | 位置 |
| --- | --- |
| 主数据库 | `data/quant_data.duckdb`（+ `.wal`，运行时自动 checkpoint） |
| 只读快照库 | `live_panel/cache/live.duckdb`（VSS 卷影快照，与 8787 看板同源、每 60s 刷新；daemon 运行时供 UI 只读看盘，最多约 60s 旧） |
| 守护日志 | `data/runtime/sniper.log` |
| 流水线状态 | `data/runtime/state/sniper_pipeline_state.json`（同步/P1/P5 成功日期等） |
| 体检报告 | `data/runtime/verify_reports/` |
| 心跳 / 任务矩阵 / 每日摘要 | `data/runtime/observability/` |
| 影子账本 | `data/runtime/observability/{risk_gate,day_line,sentiment,regime_brake}_shadow.jsonl` |
| 实盘放行结论 | `data/runtime/state/go_live_gate.json` |
| 停机条件 / 止血阀 / 熔断冷却 | `data/runtime/state/{project_stop,strategy_stop,cb_state}.json` |
| 配置版本快照 | `data/runtime/config_versions/` + `state/config_version.json` |
| 推送账本 | `data/push_history.json`（防刷去重，含逐票推送历史） |

## 安全说明

- 明文凭据仅存于本机 `config.yaml` 与 `.env*`，两者均被 `.gitignore` 挡在版本库之外
- 日志输出经 `core/log_config.py` 的 `scrub_secrets` 打码（key/token/password 不会进入日志）
- 企微 Webhook URL 在异常日志中经 `_mask_webhook_url()` 打码
- 仓库历史中不含任何可用凭据（旧版历史已归档于 `archive/v26` 分支，建议轮换旧版中曾出现过的密钥）

## 文档索引

| 文档 | 内容 |
| --- | --- |
| **[docs/WHITEPAPER.md](docs/WHITEPAPER.md)** | **技术白皮书（V33.0）**：设计四条铁律 / 架构 / 数据契约 / 五阶段流水线 / **66 条原子战法注册表（以代码为准；P2/P6 已退役）** / 统一机制（门禁·意图·救援·三把尺子）/ 三层风控 / **出场阶梯 v3 与模拟盘** / **U1~U19 实验与判卷体系** / 运维（含 **§11.4 UI 页面布局与功能地图：主屏 14 区块 / 侧栏 9 段 / 三子页 / 实验室**）/ **ADR 决策记录** / **已知限制与诚实条款** / **第十四章「复刻规格」——逐参数、逐公式、逐判定顺序，不给源码也能重写**；**2026-12-17 增量：ADR-27（UI 深色主题 / 首屏提速 / 快照只读回退 / 企微长文分片 / 票源统一一致性）** |
| **[docs/DEVELOPER_GUIDE.md](docs/DEVELOPER_GUIDE.md)** | **开发指南（V33.0）**：环境与心法 / 代码地图与目录纪律 / 开发循环 / **配置契约与死键棘轮** / **加新战法端到端剧本** / 改模拟盘纪律 / **影子发布五步法** / 测试与回归 / 数据库红线 / 调试工具箱 / 发布流程 / **常见坑速查（25+ 条真实踩过的坑）** / 提交前自检清单 / **第十四章「复刻剧本」——从零重写 / 移植的施工顺序**；**2026-12-17 增量：§14.补二「可用性收口」（UI 主题化 / 首屏提速 / 快照只读回退 / 通知分片 / 票源口径）** |
| [docs/USER_MANUAL.md](docs/USER_MANUAL.md) | 最详细版使用说明书（21 章 + 5 附录），V33.0 口径，2026-12-02 全量刷新：全阶段战法清单与参数构成逐项说明；**第十八章为 UI 页面布局地图（主屏 14 区块 / 侧栏 9 段 / 三子页 / 实验室）**；附录含战法编号对照、参数索引、状态文件清单、**故障排查剧本（附录 D）**、**首次部署配置清单（附录 E）**。注：文档口径 V33.0，`APP_VERSION` 实值仍为 V32.0（发布时一次性 bump，见开发指南 §11.1） |
| [docs/SYSTEM_OVERVIEW.md](docs/SYSTEM_OVERVIEW.md) | 系统说明书（总纲），V32.0，含架构/数据模型/战法库/运维/审计记录（第十一章为 2026-11-17 全量审计） |
| [docs/AUDIT_20261221_SYSTEM_REVIEW.md](docs/AUDIT_20261221_SYSTEM_REVIEW.md) | **2026-12-21 全仓审计（资深交易/架构视角）**：买入时间窗、鸡肋清理、保留研究资产与两个月判卷纪律 |
| [docs/PLAN_EXIT_LADDER_V3_20261127.md](docs/PLAN_EXIT_LADDER_V3_20261127.md) | **出场阶梯 v3 唯一事实源**（ATR 风险预算 + 分批止盈 + 组合风控四闸） |
| [docs/EXP_U1_FINAL_SCORE_GATE_20261201.md](docs/EXP_U1_FINAL_SCORE_GATE_20261201.md) | U1 双刻度实验结论页（否决 45 绝对分地板；三把尺子 + 分层表） |
| [docs/EXP_U9_STOP_GAP_ATTRIBUTION_20261201.md](docs/EXP_U9_STOP_GAP_ATTRIBUTION_20261201.md) | U9 止损归因结论页（跳空是主导项，轮询滞后不是） |
| [docs/VERDICT_TEMPLATE_U18_20261201.md](docs/VERDICT_TEMPLATE_U18_20261201.md) | 第 8 周判卷模板（预注册判据，2027-01-25） |
| [docs/BIWEEKLY_CHECK_U19_20261201.md](docs/BIWEEKLY_CHECK_U19_20261201.md) | 双周体检节律（只填数，不改参数） |
| [core/FIELD_CONTRACT.md](core/FIELD_CONTRACT.md) | 字段命名契约（含 Tier 1.5 / Tier 2 字段） |
| [DEPLOY_NEW_MACHINE.md](DEPLOY_NEW_MACHINE.md) | 换机部署指南（配套 `deploy_new_machine.bat`） |
| [docs/TRADER_DAILY_WORKFLOW.md](docs/TRADER_DAILY_WORKFLOW.md) | 交易员每日工作流（人工操作清单） |
| [docs/PAPER_TRADING_DESIGN.md](docs/PAPER_TRADING_DESIGN.md) | 模拟盘设计说明（历史口径，以 `config.yaml` 为准） |
| [docs/GO_LIVE_AUDIT_20261114.md](docs/GO_LIVE_AUDIT_20261114.md) | 上线审计报告（P0 问题与修复） |
| [docs/V30_UPGRADE_LOG.md](docs/V30_UPGRADE_LOG.md) / [docs/V31_P1_AB_UPGRADE_LOG.md](docs/V31_P1_AB_UPGRADE_LOG.md) | 版本升级日志 |
| [docs/EXTERNAL_15REPO_STRATEGY_LIBRARY_20261116.md](docs/EXTERNAL_15REPO_STRATEGY_LIBRARY_20261116.md) | 外部 15 仓库策略参考库（对应 `_ext_repos/`） |
| [SHIM_API.md](SHIM_API.md) | 模块拆分前后的公开符号契约清单 |
| [docs/DEPLOY_SCAN_ASYNC.md](docs/DEPLOY_SCAN_ASYNC.md) | 异步扫描部署说明 |
| [CHANGELOG.md](CHANGELOG.md) | 版本变更摘要 |

> **文档产物同步**：`docs/` 下的 HTML / PDF 是给人和打印用的排版版，**由 Markdown 单向生成**，不再手工编辑。
> 改完 `.md` 后跑一次 `python tools\build_docs.py` 即可刷新 HTML 与 PDF（依赖本机 Chrome / Edge 做打印，缺失时只出 HTML）；
> 用 `python tools\build_docs.py --check` 可校验 HTML 是否已跟上 Markdown（会列出缺哪个三级标题）。

## 常见问题

- **体检时数据库相关项 FAIL？** 多半是 daemon 正在运行、独占 DuckDB 所致（`full_health_check.bat` 头部有说明）。停机窗口重跑即可完整校验。
- **停机一晚后启动被体检门禁拦住（P0-11/P0-12 FAIL）？** 典型场景：机器关机错过晚间链（19:45 同步 / 19:55 P1 / 20:05 P5），流水线状态标记与指数估值停留在前一交易日。数据可能已被早盘补位补齐（标记在 `last_morning_sync_ok_bj_date`），但晚间状态标记只认晚间链。受控处理：`start_daemon_24x7.bat --skip-verify` 先拉起守护（不改变任何运行期门禁，对 `--unattended` 自动启动无效），让当晚晚间链自愈，次日体检恢复通过。
- **UI 打不开 / 提示互斥？** 检查 daemon 是否在跑（`data/runtime/state/` 下的锁文件与 sentinel）；按需停其一。
- **代理报错但业务正常？** 网络体检显示 `direct_only` 属预期：代理失联时直连兜底仍可用，去修代理即可。
- **推送没收到？** 先查 `data/runtime/sniper.log` 的推送段，再查 `data/push_history.json` 是否被防刷去重命中。
- **企微报 errcode=40058（markdown.content exceed max length 4096）？** 2026-12-17 已修：markdown 正文改为按 **UTF-8 字节**截断（不是按字符，中文≈3 字节/字），长报告（如战法归因）自动 `split_markdown_utf8()` 分片发送；发送层也做了字节兜底，任何调用方超长都不会再触发 40058。
- **daemon 在跑时 UI 能看数据吗？** 2026-12-17 起可以：主库被 daemon 独占时，UI 只读自动回退到 `live_panel/cache/live.duckdb`（VSS 快照，每 60s 刷新，最多约 60s 旧，页面顶部有来源提示）；扫描 / 启动洗盘等**写操作仍需先停 daemon**。
- **模拟盘「票源统一」全拦？** 表示该池候选未达真实交易门槛（`min_pass + 尾盘阶段增量`）或不在当日 P1 域——不是写入时序问题。2026-12-17 起拦截日志会写「非官方=A 域外=B」区分原因，且 P4「建议最低分」展示已对齐真实交易门槛，`__paper_ok__` 也改为 `save_signal_log` 落库成功后才打标。

## 当前状态（诚实披露，2026-12-21）

| 项 | 值 |
| --- | --- |
| 版本 | V33.0（`exit_mode: atr` 出场阶梯 v3；2026-12-21 分池买入时间窗 v2026-12-21B；观察期重启日 2026-12-21，Freeze v2） |
| 界面与可用性 | 2026-12-30 ERA4 实时观测看板：四层决策布局 / 双轨数据护照 / 全市场实时宽度 / 按卡分频刷新；2026-12-17：Streamlit 深色主题 / 首屏提速 / daemon 运行时只读快照回退 / 企微长文分片 / 票源口径对齐（均未影响评分与买卖规则） |
| 原子战法 | 66 条（P3 15 / P4 20 / P5 31）；P2/P6 已退役 |
| 策略卡片 / 观测 | 66 条卡片；数据护照/市场快照/证据生命周期/受控 AI 已接入 |
| 实盘放行 | **未放行**（观察期 2026-12-21→2027-02-20，仅模拟盘，不投真钱） |
| 红牌战法 | 旧红牌已随 12-20 清零失效；现行红牌以 `go_live_gate.json` 与 ERA3 口径为准 |
| 纸面峰值回撤 | 观察期新基线从 0 开始（旧统计已清零） |
| 判卷口径 | 本观察期只做冒烟/筛错，不做统计判卷；正式检验另做预注册 |

> 系统当前处于**负期望 + 证据不足**状态。这不是缺陷，是它每天的如实汇报。详见 [技术白皮书](docs/WHITEPAPER.md) 第十三章。

## 更新日志摘要（近期）

> 完整历史见 [CHANGELOG.md](CHANGELOG.md)；设计依据见白皮书 ADR 决策记录。纪律：小步、可回滚、只动表现层，评分 / 阈值 / 买卖规则改动必须走影子发布五步法。

| 日期 | 主题 | 要点 |
| --- | --- | --- |
| 2026-12-30 | 实时观测看板 ERA4 + 双轨护照 | 移除热股/自我进化/DB健康主卡；新增仓位风险·退出计划·成本滑点·交易质量·分桶归因·板块资金流；板块热度最强+最弱与近1周/近1月；`rt_breadth.py` 全市场实时宽度与实时观测护照；三聚合接口；分频刷新；Token 恢复与收盘门禁不变 |
| 2026-12-21 | 观测第二轮收尾 | 数据状态分层；市场环境快照（20:22）；数据源健康页；策略卡片状态/统计；ERA3 三代编号映射封口 |
| 2026-12-20 | 观测治理与策略卡片 | 数据护照/覆盖率门禁、证据生命周期、市场快照复盘、70 策略卡片、热榜 features-only、受控 AI 研究 |
| 2026-12-17 | 界面与可用性收口（ADR-27） | Streamlit 深色主题；首屏提速（骨架屏 / 懒建表 / 只读跨进程占库冷却 / P1 补水可用性闸）；daemon 运行时只读快照回退；企微 40058 修复（markdown 按 **UTF-8 字节**截断 + 长报告分片）；票源统一一致性（`__paper_ok__` 落库成功后才打标）；P4「建议最低分」展示=真实交易门槛 |
| 2026-12-17 | A~D 交付 / 战法审计与淘汰纪律 / 模拟盘三屏 | 战法权威清单（4/15/17/33=69）；69 注册 / 45 有触发 / 24 从未触发诊断；「停用不删代码」纪律（`signal_log` 照常落库、只拦新开仓）；模拟盘三屏 Tab |
| 2026-12-02 | 文档第四轮 + 说明书 V33.0 口径 | 状态语义「三态 vs 四态」修正；头部函数模块前缀补全；使用说明书整本升 V33.0 |
| 2026-12-01 | V33.0 发布口径（Cohort C 切换） | 出场阶梯 v3（ATR 风险预算，`exit_mode: atr`）/ 组合风控四闸 / 分数带；`rule_version: v2026-12-01A`；基线提交 `0b46f2d` |
| 2026-11-18 | V32.0 | `APP_VERSION` 实值时点（发布时随大版本一次性 bump） |

---

*对应版本 V33.0 ｜ 基线提交 `0b46f2d`（Cohort C 切换，2026-12-01）｜ 文档同步：2026-12-30 ERA4 实时观测看板与双轨护照（§14.补.12 / §15.7）、2026-12-17 界面与可用性增量（ADR-27 / 开发指南 §14.补二）｜ 不构成投资建议*
