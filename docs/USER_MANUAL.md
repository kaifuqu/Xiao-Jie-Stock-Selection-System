# 小杰AI选股系统 Pro · 最详细版使用说明书

> **2026-12-28 池收敛声明（现行口径）**：**P2 竞价 / P6 中线 / P6L 长线已全局退役**，不再扫描、推送或建仓；现行活跃池为 **P1 底仓票源 / P3 盘中 / P4 盘尾 / P5 盘后**，原子战法 **75 条**（P3 18 / P4 23 / P5 34），`rule_version: v2026-12-28B`。下方历史章节中有关 P2/P6 的描述仅作审计留痕，不代表当前运行路径。

> 版本：**V33.0 · v2026-12-21B 增量** ｜ 更新日期：**2026-12-21** ｜ 适用平台：Windows 10/11 + Python 3.11（项目内置 `_pyenv/venv`）｜ 数据库：DuckDB 单文件（`data/quant_data.duckdb`，约 244 MB）
>
> **📌 V33.0 升级说明（2026-12-02 全量刷新）**：本版已对齐 V33.0 全部口径——**出场阶梯 v3（ATR 风险预算，`exit_mode: atr`）与 legacy 双轨并存、组合风控四闸（行业/热度/票源/熔断）、Cohort C 分数带（U1/U2/U5/U8/U13/U14）、P3=15 / P4=20 / P5=31 条原子战法（2026-12-19 重构后共 70 条）、P0-16 体检项、六张模拟盘表**。第十四章已按 `config.yaml → paper_trading`（`rule_version: v2026-12-21B`）重写；设计依据与实验判卷见 [技术白皮书](WHITEPAPER.md) 第六章（U1 三把尺子）、第九章（出场阶梯 v3）、第十章（U 系列实验）。
>
> **📌 2026-12-21B 分池买入时点**：P3 10:30–14:29、P4 14:30–14:56、P5 次日 09:35 验证后–10:29、P6 中线回踩触发后次日 09:26–10:29 / P6L 次日 09:26–10:29；P2 保留既有窗口；所有实际买入/卖出成交均推企微。
>
> **📌 2026-12-17 增量**：UI 深色主题 + 首屏提速 + daemon 运行时只读快照回退 + 企微长文分片 + 票源统一一致性 + 展示口径对齐（详见白皮书 ADR-27 / 开发指南 §14.补二）。
>
> **本文档定位**：全系统**最详细**的使用说明与参数字典。覆盖每一个阶段（P1~P5、晚间链、模拟盘、守护调度）、每一条战法（编号/中文名/核心条件/对应参数组）以及全部配置参数的当前取值与含义。
>
> **权威性约定**：`config.yaml` 是所有参数的**唯一事实源**；本文档只作说明，若两者冲突，以 `config.yaml` 实际值为准。代码层另有硬编码常量（`constants.py`），本文涉及处在对应章节标注。
>
> **免责声明**：本系统输出的任何选股、评分、信号与推送内容均为程序化统计结果，**不构成投资建议**。股市有风险，入市需谨慎，任何交易决策及其后果由使用者自行承担。

---

## 目录

- [第一章 系统总览](#第一章-系统总览)
- [第二章 快速开始（安装 / 配置 / 启动）](#第二章-快速开始安装--配置--启动)
- [第三章 架构、进程模型与数据](#第三章-架构进程模型与数据)
- [第四章 数据底座](#第四章-数据底座)
- [第五章 统一选股引擎（五池共用机制）](#第五章-统一选股引擎五池共用机制)
- [第六章 P1 底仓（19:55 全量重建）](#第六章-p1-底仓1955-全量重建)
- [第七章 P2 竞价突袭（09:26）](#第七章-p2-竞价突袭0926)
- [第八章 P3 盘中信号（每 150 秒一拍）](#第八章-p3-盘中信号每-150-秒一拍)
- [第九章 P4 盘尾信号（14:31~14:51）](#第九章-p4-盘尾信号14311451)
- [第十章 P5 盘后真龙（20:05）](#第十章-p5-盘后真龙2005)
- [第十一章 战法权重体系与效果榜](#第十一章-战法权重体系与效果榜)
- [第十二章 大盘环境（Regime）与信号过滤器](#第十二章-大盘环境regime与信号过滤器)
- [第十三章 风控体系](#第十三章-风控体系)
- [第十四章 模拟盘与实盘放行门禁](#第十四章-模拟盘与实盘放行门禁)
- [第十五章 守护进程与每日调度](#第十五章-守护进程与每日调度)
- [第十六章 24×7 自愈运维（看门狗 / 自启 / 停止契约）](#第十六章-247-自愈运维看门狗--自启--停止契约)
- [第十七章 健康门禁体系（启动体检 / 巡检 / 全量体检）](#第十七章-健康门禁体系启动体检--巡检--全量体检)
- [第十八章 UI 使用说明](#第十八章-ui-使用说明)
- [第十九章 运维工具、备份与换机](#第十九章-运维工具备份与换机)
- [第二十章 参数调优指南与不可动的硬约束](#第二十章-参数调优指南与不可动的硬约束)
- [第二十一章 常见问题（FAQ）](#第二十一章-常见问题faq)
- [附录 A：P3 战法旧编号 → 新编号对照](#附录-ap3-战法旧编号--新编号对照)
- [附录 B：config.yaml 顶层节点索引](#附录-bconfigyaml-顶层节点索引)
- [附录 C：运行时状态文件与日志清单](#附录-c运行时状态文件与日志清单)
- [附录 D：故障排查剧本（现象 → 根因 → 处置）](#附录-d故障排查剧本现象--根因--处置)
- [附录 E：首次部署配置清单（脱敏）](#附录-e首次部署配置清单脱敏)

---

## 第一章 系统总览

### 1.1 一句话定位

一套面向 A 股的个人量化选股系统：**盘前竞价 → 盘中扫描 → 盘尾/盘后复盘** 的全天候流水线，配合企微推送、模拟盘实验、诚实报告与实盘放行门禁，由 24×7 守护进程自动调度，全系统围绕一个 DuckDB 单文件库运转。

### 1.2 五阶段流水线一览

| 阶段 | 中文定位 | 触发时点 | 票源 | 输出 |
| --- | --- | --- | --- | --- |
| **P1** | 底仓重建（候选池） | 19:55（晚间链）＋早盘补位 | 全市场（≥120 亿流通） | 主池 ≤120 只，供 P2~P4 扫描 |
| **P2** | 竞价突袭 | 09:26 | P1 主池 ∪ 昨日 P5 名单 | 竞价正式信号；模拟盘仍按既有窗口执行（P2 不在本次时点调整范围） |
| **P3** | 盘中信号 | 交易时段每 150 秒 | P1 主池 ∪ 昨日 P5 观察名单（并扫） | 盘中正式信号（模拟盘 **10:30–14:29** 买入；此前只入队） |
| **P4** | 盘尾信号 | 14:31/36/41/46/51 共五拍 | 同 P3 票源 | 尾盘正式信号（模拟盘 **14:30–14:56** 买入，14:57 起停止新开仓） |
| **P5** | 盘后真龙（次日验证） | 20:05（晚间链）＋09:35 早盘验证 | 全市场（≥120 亿流通） | 盘后名单 → 入待执行队列 → 次日 **09:35 验证通过后买入**（最晚 10:29；验证缺失 09:45 兜底；拒绝则丢弃） |
| **P6** | 中线 / 中长期池 | 20:06 / 20:12 生成并次日喂入 | 中线：S2 家族突破后回踩；长线：4 子池 | 中线**回踩 MA5/10/20 触发后**次日 09:26–10:29 买入；长线次日 09:26–10:29 开盘窗口买入 |
| **买入通用** | 分池执行 | 按池各自时间窗 | 所有池 | 出窗只入队、不丢信号；P2 保持原时间窗未改动；所有买入/卖出成交均推企业微信 |

> 战法数量（V33.0）：P2 四战法 · P3 **15 条原子**（P3-01~P3-15）· P4 **17 条原子**（P4-01~P4-17）· P5 **33 条原子**（P5-01~P5-33）。权重注册表 `strategy_scores` 共 **28 条**（25 条普通战法键 + 3 条 `longtou_` 龙头系列键）。

### 1.3 核心特色

- **120 亿市值硬门禁**：取数层 + 写库层 + 启动体检三层保险，低于底线的股票不允许进入数据库（`constants.py`：`DATA_FETCH_MIN_TOTAL_MV_WAN = STRATEGY_MIN_CIRC_MV_WAN = 1_200_000` 万元）。
- **战法库并行评分**：`strategy_scores` 28 条加权合成（详见第十一章）；各池原子战法 P3 15 条、P4 20 条、P5 31 条。
- **P6 / P6L 中长期池（已接入模拟盘）**：P6 中线池（`core/midterm/p6.py` → `on_signals("p6_midterm")`）与 P6L 中长期 4 子池（`P6L-01` 质量红利低波 / `P6L-02` 低换手低波反转 / `P6L-03` 趋势质量 / `P6L-04` 均线趋势跟随，`core/p6_longterm/` → `on_signals("p6_longterm")`），daemon 20:10/20:15 每日喂入；**P6L 仓位专属出场 = MA60 破位清仓**（按 `strategy_ids` 含 `P6L-` 识别，只影响 P6L 仓位，不走 ATR 阶梯/止盈/止损/日线规则；配置 `paper_trading.p6l_ma60_exit_enabled` / `p6l_ma60_period`）。
- **模拟盘买入/卖出企微推送（含 P6/P6L）**：成交即推送（Markdown/非阻塞）。买入推送含股票、买入价/股数/金额、出场规则（P6L 显示专属 MA60 破位）、战法、剩余现金；卖出推送含卖出价/股数/金额、盈亏、**出场原因中文**（含「P6L 破 MA60（专属出场）」）、持有天数、战法、剩余现金。总开关 `paper_trading.notify_buys` / `notify_sells`（默认开）+ `notification.enabled` + 企微总控。
- **密钥环境变量与安全**：`core/config_manager.py` 支持 `.env` 自动加载与 env 覆盖（`XJ_TUSHARE_TOKEN` 等）；`tools/secret_scan.py` 可扫明文密钥（只读、掩码、命中返回码 1），轮换/清史步骤见 `docs/SECURITY_KEY_ROTATION.md`。
- **出场阶梯 v3（ATR 风险预算）**：止损宽度由 `1.2×ATR14` 决定、封顶 4.5%，`+0.8R` 卖 1/3 并保本、`+1.5R` 再卖 1/3、余仓 `1.5×ATR` 移动止盈 + `T+3` 时间止损；与 legacy 固定 −3%/+6% 双轨并存，按 `exit_mode` 切换（详见第十四章）。
- **组合风控四闸**：行业集中度（同行业 ≤3 只）/ 组合热度（在险 ≤6% 净值）/ 票源统一（只买 `signal_log` 同批 ∪ 当日 P1 域内信号，`enforce`）/ 日亏损熔断（−2.5% 降级 · −3.5% 全清 · 连亏 3 笔冷却 2 日）。
- **防假成功守卫**：增量同步「报成功但库内查不到该交易日数据」时拒绝写 `last_sync_ok`，阻断后续链路，杜绝静默缺数据。
- **诚实报告 + 放行门禁**：模拟盘统计按悲观口径（含出场轮询滞后滑点 +0.5%）自动计算期望值，未达标自动「红牌停用」负期望战法，并给出机器结论「是否允许真钱交易」。
- **24×7 守护 + 双保险自愈**：bat 内循环（30 秒级重启 python）＋外置看门狗（10 分钟一次、心跳探活、企微告警、自动拉起）＋登录自启计划任务；Ctrl+C 主动停止有「人停我停」契约。

### 1.4 技术栈

| 项 | 值 |
| --- | --- |
| APP_VERSION | **V32.0**（`constants.py` 实值，体检 P0-3 校验同一字符串）；文档口径已按 V33.0 重写——版本号与口径升级分开落地，正式发布时一次性 bump |
| Python | 3.11.9（项目内置 `_pyenv/venv`，启动脚本优先使用） |
| 依赖锁 | `requirements.lock`（生产） / `requirements.txt`（开发下限） |
| 数据库 | DuckDB 2.0.0 单文件（约 244 MB；表数随版本演进，实测以 P0-6 输出为准，V32 口径为 52 张），单写者模型 |
| UI | Streamlit 1.66.1（大屏 `ui/app.py` + 实验室 `run_lab.py` 双进程隔离） |
| 调度 | daemon 内自研定时链（整分触发 + 窗口内补跑 + 非交易日跳过） |

---

## 第二章 快速开始（安装 / 配置 / 启动）

### 2.1 环境准备

1. Windows 10/11，64 位；建议固定电源 + 常驻登录（本系统为笔记本 7×24 挂机设计，daemon 持有系统唤醒锁，运行期间阻止空闲睡眠）。
2. Python 3.11（项目内置 `_pyenv/venv`；若自行部署，见 `DEPLOY_NEW_MACHINE.md` 与 `deploy_new_machine.bat`）。

依赖安装：

```bat
REM 开发/临时环境（依赖下限）
pip install -r requirements.txt
REM 生产/换机部署（必须锁版本）
pip install -r requirements.lock
REM 或一键脚本
install_all_deps.bat
```

### 2.2 配置文件（`config.yaml`）

`config.yaml` 含**明文凭据**，已被 `.gitignore` 挡在版本库之外，新环境需自行准备。必须包含的凭据与关键节点：

| 凭据 / 节点 | 用途 | 体检校验 |
| --- | --- | --- |
| `tushare.token` | Tushare 主数据通道 | P0-4 |
| `hithink.api_key` + `base_url`（fuyao.aicubes.cn） | HiThink 特色数据（涨停语境、盘中价格锚点等） | P1-AI Key |
| `deepseek_analysis.api_key` | 盘后 AI 分析（模型 deepseek-v4-pro，thinking 开启） | P1-AI Key |
| `notification.wechat_webhook_url` + `..._secondary` | 企微主/备 Webhook | P0-8 |
| `notify.wechat_webhook` | 另一条机器人（用于分流通道） | — |

关键默认约定（勿随意下调）：

- 数据下载闸与选股闸市值底线 = **120 亿**（`config strategies.p1.select_min_circ_mv_wan: 1200000` 与 `constants.py` 双闸对齐）；
- 时区锚定 `Asia/Shanghai`（P0-9 校验，偏差容差 ±5 秒）；
- `paper_trading.enabled: true` 时 P3/P4/P5 正式信号自动进模拟盘（详见第十四章）。

### 2.3 三种启动方式

```bat
REM 方式一：盯盘 UI（人工看盘/调试；与 daemon 互斥）
start_server.bat

REM 方式二：24x7 守护（先跑 verify_system.py 门禁，再进看门狗循环）
start_daemon_24x7.bat

REM 受控恢复启动：停机导致流水线标记滞后时，数据可自愈的场景使用（见第十七章 17.4）
start_daemon_24x7.bat --skip-verify

REM 方式三：策略实验室（独立 Streamlit 进程，与盯盘大屏隔离）
streamlit run run_lab.py
```

> **互斥原则**：UI 与 daemon 不能同时运行（DuckDB 全机单写者）。切换流程：Ctrl+C 停当前进程 → 启动另一进程。`core/process_orchestrator.py` 用 sentinel 锁实现（`data/runtime/state/daemon.lock` 等）。

### 2.4 启动后验证

```bat
python verify_system.py          REM 启动门禁：16 项 P0 + 2 项 P1 体检，0 FAIL 才算可上线（exit 0）
python tools\system_health.py    REM 运行中巡检（OK/WARN/FAIL 速览）
full_health_check.bat            REM 停机窗口全量体检（必须先停 daemon）
```

### 2.5 开机自启与看门狗（强烈建议安装）

```powershell
powershell -ExecutionPolicy Bypass -File tools\install_daemon_autostart.ps1
```

注册两个计划任务（详见第十六章）：

- `QuantDaemon_AutoStart`：交互式登录后 1 分钟自动拉起 `start_daemon_24x7.bat --unattended`（已在跑则单实例锁拒绝双开）；
- `QuantDaemon_Watchdog`：每 10 分钟运行 `tools/daemon_watchdog.py`（pythonw 无窗口），心跳超时 → 企微告警 + 自动拉起。

卸载：`... -Uninstall` 加同一条命令即可。

---

## 第三章 架构、进程模型与数据

### 3.1 架构图

```
┌───────────────────────────── DuckDB 单文件库 ─────────────────────────────┐
│               data/quant_data.duckdb（约 244 MB；表数以 P0-6 实测为准）      │
└──────────────┬────────────────────────────────────┬───────────────────────┘
               │ 单写者锁（全机唯一写入进程）          │ 只读回退（fast-fail）
      ┌────────┴────────┐                  ┌────────┴────────┐
      │  auto_sniper_    │                  │  Streamlit UI   │
      │  daemon.py（24x7）│                  │  ui/app.py      │
      │  调度+扫描+推送    │                  │  盯盘大屏/复盘    │
      └────────┬────────┘                  └─────────────────┘
               │                            ※ UI 与 daemon 互斥，不可同时运行
        ┌──────┴──────┐
        │ data/ 数据层 │ Tushare 主通道 + HiThink 特色 + 实时行情
        └─────────────┘
```

- **单写者原则**：DuckDB 全机只允许一个写入进程；daemon 运行时其它进程的只读连接**快速回退**（不是重试阻塞），因此体检脚本在读库项会降级为 WARN（设计内行为）。
- **读写分离**：UI 只读；扫描/落库全部走 daemon。
- **网络容错**：内置网络体检（代理探测 + 直连可达性），代理失联时业务自动走直连兜底；断网告警走本地账本落盘，不静默。
- **🔎 文件索引 vs 进程归属**：`core/process_orchestrator.py` 与 `core/paper_trading/`、`core/scan/` 是**文件索引（按主题归类）**，运行时归属分别挂在 daemon 主进程（`auto_sniper_daemon.py`）与 Streamlit UI 进程上，并不存在「模拟盘进程 / 扫描子进程 / 调度器进程」。DuckDB 全机唯一写入方是 daemon（含其内部线程）。

### 3.2 目录结构

```
xiaojie/
├── auto_sniper_daemon.py      # 24x7 守护进程主入口（调度/扫描编排/晚间链/推送兜底）
├── constants.py               # 全局常量（APP_VERSION / 各闸门槛 / 市值底线等）
├── config.yaml                # 配置（含凭据；不入库）
├── verify_system.py           # 启动前强校验（16 项 P0 门禁 + P1 附加项；V33.0 起）
├── run_lab.py                 # 策略实验室（独立 Streamlit）
├── start_server.bat           # 启动 UI（含互斥检测）
├── start_daemon_24x7.bat      # 启动 24x7 守护（先体检，后看门狗循环）
├── full_health_check.bat      # 停机窗口全量体检（目标 0 FAIL）
├── weekly_maintenance.bat     # 每周库维护（VACUUM）
├── core/                      # 核心引擎（扫描/战法/评分/P1~P5/通知/体检/调度器/模拟盘/go_live 门禁）
│   ├── strategies/            # 战法注册表与筛选器（P2/P3/P4/P5 各池）
│   ├── paper_trading/         # 模拟盘（engine/store/reporting/honest_report/daemon_hooks）
│   ├── scan/                  # 扫描管线（pipeline / intraday_snapshots）
│   ├── signal_filter.py       # 五层信号过滤器
│   ├── regime_analyzer.py     # 大盘环境判定
│   ├── go_live_gate.py        # 实盘放行门禁
│   └── process_orchestrator.py# UI/daemon 互斥 sentinel
├── data/                      # 数据层（DuckDB 连接池/取数/同步/限流/实时行情/特征）
│   └── runtime/               # 运行时产物（日志/状态/锁/心跳，不入库）
├── ui/                        # Streamlit（app.py / pages/1_模拟盘 / 2_题材热度 / 3_情绪温度计）
├── service/                   # 服务层（异步扫描桥接）
├── tools/                     # 运维与回归脚本（体检/看门狗/回放/探针/备份，100+ 件）
├── scripts/                   # 辅助脚本
├── _ext_repos/                # 外部 15 仓库策略库（P5-16~P5-20 等移植来源）
└── docs/                      # 全部技术文档（本说明书 + 审计/升级日志）
```

### 3.3 数据表（关键表）

| 表 | 说明 |
| --- | --- |
| `daily_data` | 日线主表（含 total_mv / circ_mv / adj_factor / pe / pb / dv 等，全量 ≥120 亿） |
| `weekly_data` | 周线（P1 周线共振用，要求 ≥30 周历史） |
| `stock_basic` / `dim_security` / `dim_sw_sector` | 证券主数据 / 申万行业（**`dim_security.industry` 是组合风控「同行业 ≤3 只」的字段来源**） |
| `dim_trade_calendar` | 交易日历（缺它 P0-10 门禁会转硬阻塞） |
| `index_daily` | 指数日线（含 6 个核心指数） |
| `dim_index_valuation` | 大盘估值温度（pe/pb/3 年分位，环境阀门依赖） |
| `signal_log` | 全部正式信号落库账本（P2/P3/P4/P5 闭环校验；**也是「票源统一」模拟盘买入的唯一合法来源**） |
| `p1_cache` | P1 主池缓存 |
| `fact_limit_theme` | 题材热度（KPL 涨停原因归类，`pages/2_题材热度.py` 只读） |
| 模拟盘 6 表 | `paper_account` / `paper_position` / `paper_order` / `paper_equity_daily` / `paper_pending_signal` / `paper_capital_event`（V33.0；见第十四章） |

> 全库表数随版本演进（V32 口径 52 张）。准确数字不必背，`verify_system.py` 的 P0-6 会打印实测值，并校验 9 张关键表存在与行数。

### 3.4 日志与状态

| 内容 | 位置 |
| --- | --- |
| 守护日志 | `data/runtime/sniper.log`（自动轮转，经 `scrub_secrets` 打码） |
| 看门狗日志 | `data/runtime/daemon_watchdog.log` |
| 影子/观测账本 | `data/runtime/observability/`：`daemon_heartbeat.jsonl` · `risk_gate_shadow.jsonl` · `day_line_shadow.jsonl` · `regime_brake_shadow.jsonl` · `sentiment_shadow.jsonl` · `p3_delay_*.jsonl` |
| 流水线状态 | `data/runtime/state/sniper_pipeline_state.json`（`last_sync_ok_bj_date` / `last_p1_ok_bj_date` / `last_p5_ok_bj_date` / 早盘补位标记等） |
| 熔断冷却状态 | `data/runtime/state/cb_state.json`（触发→冷却期→期满恢复，连亏计数重置） |
| 项目停机灯 | `data/runtime/state/project_stop.json`（U11 学费回撤 ≥12% 标灰，归档后不重启） |
| 心跳 | `data/runtime/observability/daemon_heartbeat.jsonl`（每 5 分钟一行） |
| 放行门禁结论 | `data/runtime/state/go_live_gate.json` |
| 体检报告 | `data/runtime/verify_reports/` |
| 推送账本 | `data/push_history.json`（防刷去重，含逐票历史） |

---

## 第四章 数据底座

### 4.1 数据源与分工

| 通道 | 用途 | 配置 |
| --- | --- | --- |
| **Tushare**（主） | 日线行情、周线、指数、日历、估值、资金流、龙虎榜等全量基础数据 | `tushare.token`（`custom_endpoint` 可置空） |
| **HiThink**（特色） | 涨停语境、连板梯队、盘中价格锚点（`price_930`/`price_940`）、题材热度等 | `hithink.*`：http 模式、超时 8 秒、重试 3 次、退避 0.5→15 秒、**60 次/分钟**窗口、熔断阈值 5、冷却 30 秒 |
| **实时行情** | 扫描/监控时的批量现价（`data/api_fetcher.fetch_realtime_batch`） | — |
| **DeepSeek** | 盘后 AI 分析（`deepseek-v4-pro`，thinking `high`，max_tokens 800，超时 90 秒，失败回退 `deepseek-flash`） | `deepseek_analysis.*` |

限流器：`TushareRateLimiter` 常规 **400 次/分钟**、特色接口 **250 次/分钟**（体检 P0-7 校验初始化）。

### 4.2 120 亿市值门禁（三层保险）

1. **取数层**（`_mv_gate`）：日线生肉低于 `DATA_FETCH_MIN_TOTAL_MV_WAN`（120 亿总市值）不入下载流程（P0 自选股单独豁免）。
2. **写库层**（`enforce_mv_floor`）：流通市值低于 `STRATEGY_MIN_CIRC_MV_WAN`（120 亿）拒绝写入。
3. **体检层**：P0-15 校验库内全部行 `total_mv ≥ 120 亿`；任何 P1~P5 选股闸不得低于 120 亿（P0-4 校验）。

### 4.3 同步链路与时点

- **晚间增量（19:45）**：`sync_recent_days`（单次最多 150 天窗口，`skip_moneyflow: false`）+ 补洞；**已最新则跳过**。
- **防假成功守卫**：同步任务「报成功但 `daily_data` 查不到该日数据」时**拒绝写 `last_sync_ok`**，晚间链下游（P1/P5）不启动——宁可停链，不可静默缺数据（2026-11-16 的 `20261018` 假成功即被此守卫拦下）。
- **晚间 HiThink 特色同步（19:46）**、**指数/估值同步**：随晚间链更新 `dim_index_valuation`（环境阀门用 3 年分位）。
- **早盘补位（08:50 起）**：`last_morning_sync_ok_bj_date` 标记；条件性补 P1。注意：**晚间状态标记只认晚间链**，早盘补位不写晚间标记（这是 `--skip-verify` 存在的原因，见 17.4）。
- **新鲜度口径（P0-10）**：交易日盘后（19:45 后）要求 `daily_data` 有当日数据；盘前/盘中「当日未到」只 WARN，「盘后仍缺」转阻塞。

### 4.4 网络与故障兜底

- 启动时网络体检（代理探测 + 直连可达）；代理失联 → 业务自动走直连（`direct_only` 属正常状态）。
- 请求走重试 + 退避；连续失败触发熔断 → 本轮按非交易日/跳过处理并记录 ERROR（交易日历不可用时宁可跳过不出票）。
- 断网告警：本地账本落盘，不静默丢事件。

---

## 第五章 统一选股引擎（五池共用机制）

五池共享同一条「扫描主链路」，本章描述共性机制；各池专属细节见第六~十章。

### 5.1 扫描主链路（scan_engine / pipeline）

```
股票池准备（P1 缓存 ∪ 名单并扫）
  → 取数（日线 + 实时快照 + HiThink 语境；120 亿闸全程生效）
  → 特征工程（均线/量比/换手/资金/筹码/形态/题材/情绪）
  → 大盘环境判定（regime，第十二章）
  → 池内战法并行判定（P2 四战法 / P3 十五条原子 / P4 十七条原子 / P5 三十三条原子）
  → 黄金金叉闸 strict_golden_burst_ok（5.2）
  → 打分合成（爆量/抢筹/筹码/趋势多因子 + 惩罚 + 加成）
  → 三层风控（第十三章）
  → 信号过滤器（shadow/enforce，第十二章）
  → 排序 / 名额 / 推送阈值 → signal_log 落库 + 企微推送
  → 模拟盘挂钩（P2/P3/P4 当日成交；P5 入待执行队列）
```

- **异步扫描**：手动/UI 触发的扫描走 pending 队列（`scan_async`，每 10 秒轮询；daemon 进程持有消费互斥锁，UI 内嵌 worker 可配置为 false）。
- **并扫 P5 观察名单**（`p34_union.include_p5_watchlist: true`）：P3/P4 扫描票源 = 当日 P1 底仓 ∪ 前一交易日 P5 名单；名单票即使被当日底仓门槛剔除仍进扫描面（战法照跑，仅 ST/停牌等致命项拦截）；名单缺失/陈旧时自动降级为纯底仓扫描。
- **观察池**：战法命中但综合分不足/执行层级 C 的信号进观察名单（不推送、不进模拟盘），但可作次日并扫票源。

### 5.2 黄金金叉放行闸（strict_golden_burst_ok）

各池信号在打分前需过「金叉/金爆」硬闸（`core/strategies/strat_base.py`），参数组 `strategies.golden_burst`：

| 参数 | 值 | 含义 |
| --- | --- | --- |
| `golden_burst_pct_low / high` | 4.0 / 6.0 | 金爆涨幅带（%） |
| `golden_burst_vr_low / high` | 1.8 / 2.5 | 金爆量比带 |
| `p5_golden_vr_min` | 1.1 | P5 放宽版量比下限 |
| `p5_golden_pct_low / high` | 2.0 / 7.0 | P5 放宽版涨幅带 |

P2 四战法命中的票可通过 `p2_core_screener_pass` 放宽该闸（避免主线命中被误杀）。

### 5.3 全局量比闸（strict_mode）

| 参数 | 值 | 适用 |
| --- | --- | --- |
| `p2_auction_vr` | 1.2 | P2 竞价 |
| `p3_intraday_vr` | 1.45 | P3 盘中 |
| `p4_tail_vr` | 1.75 | P4 盘尾（最严） |
| `min_turnover_f` | 1.8 | 各池真实换手下限（%） |

### 5.4 惩罚与封顶（penalty_rules）

| 参数 | 值 | 含义 |
| --- | --- | --- |
| `max_score_cap` | 200 | 综合分上限 |
| `min_pass_score` | 85 | 惩罚后最低放行分 |
| `afternoon_sneak` ×0.7 | — | 午后偷袭类形态降权 |
| `early_afternoon` ×0.85 | — | 早盘后段（承接弱）降权 |
| `high_amplitude` ×0.8 | — | 高振幅（>8% 日内振幅）降权 |

### 5.5 跨池信号接力与 A 股特色增强

- **跨池接力**（`core/p2_p5_signal_relay.py`）：同一票连续多池命中（如 P1→P2）自动加分，鼓励「底仓里走出来的信号」。
- **A 股特色统一评分**（`core/p2_p5_a_share_enhance.py`）：集合竞价定级、涨停板状态、开盘异常等 A 股特性打分，默认以 0.2 权重注入（防止喧宾夺主）；触发高风险否决项时直接阻断该票。
- **题材动量模板 / 推送防重**：`apply_push_template_to_res` + `pool_apply_push_dedup`（逐票推送历史去重 + 同内容 600 秒防刷）。

### 5.6 推送阈值（push_min_score）

| 池 | 推送最低分 |
| --- | --- |
| P1 高分行（`p1_high_pool`） | 60.0（入榜）/ ≥85 主榜（UI 开关文案写 ≥75，见白皮书 §11.1） |
| P2 / P3 | 50.0 |
| P4 | 55.0 |
| P5 | 70.0 |

由 `core/push_threshold.resolve_push_min_score()` 动态解析；`for_log` 口径可单独调低以积累 `signal_log` 统计样本。

### 5.7 模拟盘侧的三道 V33 新机制（推送「之后」的关卡）

推送阈值只管「推不推」；信号推到模拟盘之后，还有三道 2026-12 新增的关卡（全部走 shadow→enforce 五步法，当前 `enforce` 状态见括号）：

| 机制 | 配置键 | 当前状态 | 作用 |
| --- | --- | --- | --- |
| **票源统一** | `paper_trading.paper_source_unify_mode` | `enforce` | 模拟盘只买「`signal_log` 同批落库 ∪ 当日 P1 域内」的信号；域外/未过线行一律不进买入（消除「UI 按钮扫描的临时票被买进模拟盘」的口径污染） |
| **分池批内分位带** | `paper_trading.temp_score_band_mode` + `temp_score_band_lo/hi_pct` | `enforce`（20–90 带） | 替代被 U1 实验结果否决的 `min_signal_score=45` 绝对地板：每池当批取 20–90 分位为通过带，`<p20`/`≥p90` 拦下，批样本 <15 放行（分位无意义）。U1 证明三把尺子（P1 分 / 信号分 / 引擎分）分布不重叠，绝对地板对 p3 近乎全拦、对 p5 形同虚设 |
| **P3 延迟不下单** | `paper_trading.p3_delay_mode` | `enforce` | 09:30–09:45 只登记不下单（09:25 集合竞价照常）；09:46 以 09:45 锚价刷新重放（U14，避开开盘 15 分钟噪声），重放后按 P3 分池窗口 10:30–14:29 执行买入 |

> 三者都是「规则版本 v2026-12-01A（Cohort C）」的一部分，与 `paper_trading.min_signal_score_mode`（`shadow`，只留痕）同属批内分数闸家族。详见白皮书 §6.5（U1 三把尺子）与 §9.3（规则版本沿革）。

---

## 第六章 P1 底仓（19:55 全量重建）

### 6.1 定位与时点

- **时点**：19:55（依赖 19:45 晚间同步成功）；早盘 08:50 补位链条件性补跑。
- **作用**：从全市场（≥120 亿流通）重建「主池」（≤120 只）＋淘汰名单（死因归档），作为 P2/P3/P4 的扫描票源与 P1 高分池推送依据。
- **输出**：`p1_cache` 主池缓存、P1 高分池企微推送（`p1_high_pool` 阈值默认 **60.0**，UI 开关文案写 ≥75、实际 ≥60 入榜 / ≥85 主榜，见白皮书 §11.1）、淘汰名单（供复盘）。

### 6.2 评分体系（estimate→打分→准入）

P1 打分由「多维平滑评分（score_calibration）+ 组合乘数 + 周线共振 + 行为惩罚 + 一日游守卫 + 千亿加分」构成，目标是对抗「换手×量比×战法爆发」的多重共线性（同一日的流动性信息不被重复放大）。

**核心数学机制**（`core/strategies/score_calibration.py`）：

- 截面 Rank（当次候选集内，样本 <5 填 0.5 中性分位）；
- 对数饱和（knee 前线性、之后渐近封顶），防止单日妖股一项指标顶穿总分；
- 爆发压制（P1 基因弱 + 量价换手同时极端高分位 + 主力推力不高 → burst 乘 0.55~1.0 下调，压一日游妖票刷分）；
- 资金维度解耦：净流入强度（9 分）与换手活跃度（6 分）独立计分；
- 高位熔断渐进：bias20 8~10% 扣 4 分，>10% 扣 12 分（高位+缩量才算泡沫）；
- 5 日衰减：5 日涨幅 <5% 无衰减，5~12% 温和衰减，>12% 保 0.90；
- 大盘多头容错：量比 ≥2.5 且涨幅 ≥4% 的极致放量进攻允许短期均线破坏；
- 硬科技共振：战略赛道（电子/计算机/通信）资金+动能共振时组合乘数上限 ×1.05。

**准入双门（所有 profile 通用）**：

- `min_score: 48.0`（绝对底线，与大盘无关）；
- `pass_line`（按大盘环境的身定及格线：strict 50 / neutral 48 / relaxed 45）；
- 两者同时满足才入池；`max_pool_size: 120`（按综合分排序截断，超出者死因「超池上限·L1 名额限制」）；`fund_memory_weight_p1: 0.2`。
- `respect_scan_blacklist_for_p1: false`、`use_tushare_unlock_blacklist_for_p1: false`（默认不启用黑名单过滤，可按需开）。

### 6.3 三档大盘环境参数（`strategies.p1.profiles`）

| 参数 | strict（主升） | neutral（震荡） | relaxed（退潮） | 含义 |
| --- | --- | --- | --- | --- |
| `trend_ma120_min_ratio` | 1.0 | 0.98 | 0.975 | 收盘/MA120 最低比值（站上/接近 120 日线） |
| `trend_slope_fastpass` | 0.35 | 0.12 | 0.1 | MA 斜率快速通道阈值 |
| `near_ma20_min_ratio` | 0.99 | 0.985 | 0.982 | 贴近 MA20 的最低比值 |
| `ma20_pregate_lookback / above_days` | 3 / ≥2 | 5 / ≥2 | 5 / ≥2 | 前闸：近 N 日至少 M 日收盘 ≥MA20 |
| `macd_bar_kill`（绝对值兜底） | -0.08 | -0.13 | -0.16 | MACD 柱淘汰线（绝对值口径） |
| `macd_bar_kill_pct`（现行口径，% of price） | [-0.4268, -0.5652, -0.6930] | [-0.5547, -0.6665, -0.7715] | [-0.6180, -0.7182, -0.8123] | MACD 柱/收盘价百分比淘汰线（三值由分位标定，构成上保持总淘汰率） |
| `vol_divergence_ratio` | 0.9 | 0.85 | 0.82 | 量价背离窗口收缩比 |
| `pass_line` | 50.0 | 48.0 | 45.0 | 环境及格线 |
| `min_score`（位内） | 56.0 | 48.0 | 42.0 | 该档最低准入分（用户硬约束「每日 ≥30 只」的调节带） |

> 深度防线：连续 2 日收盘 <MA20 的「深海防线」在任何档位都兜住趋势走坏票。

### 6.4 组合乘数（`strategies.p1.combo_multiplier`）

| 参数 | 值 | 含义 |
| --- | --- | --- |
| `enabled` | true | 启用 |
| `min / max` | 1.0 / 1.15 | 乘数区间（V26.88+10-1 由 0.9/1.18 收窄） |
| `top_tier / second_tier / third_tier` | 1.15 / 1.12 / 1.10 | 三档共振乘数 |
| `industry_dark_flow` | 1.08 | 暗流行业加分乘子 |
| `fund_shape_wakeup` | 1.15 | 资金形态苏醒 |
| `fund_pulse_confirm` | 1.1 | 资金脉冲确认 |
| `weak_pattern_discount` | 0.94 | 弱势形态折扣 |
| `bubble_discount` | 0.92 | 泡沫形态折扣 |
| `hot_low_fund_discount` | 0.95 | 热度高但资金弱的折扣 |
| 核心门槛 | chip 8.5 / trend_dist 6.0 / mat 4.5 / fund 8.0 / momentum 6.5 / golden 8.0 / healthy 2.4 / slope 4.2 | 触发各乘数所需的最小分项 |
| 高热门槛 | fund_hot 11.0 / chip_hot 6.0 / trend_health 2.0 | 高热分支门槛 |
| 加成门槛 | industry_bonus 8.0 / rank_bonus 2.0 | 行业与排名加成门槛 |

### 6.5 周线共振（`strategies.p1.weekly`）

| 项 | 参数 | 值 |
| --- | --- | --- |
| 启用 | `enabled` | true |
| 趋势分 | standard_full / initial_full / ma20_above_shake / danger_flat / below_ma60 / short_align | +6 / +4 / +2 / 0 / -2 / -4；聚合权重 0.6 |
| 量能分 | warm_up_full / warm_down / flat / surge_up_tired / shrink_up / surge_down | +4 / +2 / +1 / +1 / -2 / -4；聚合权重 0.5 |
| 组合 Bonus | pullback_volume_shrink / three_week_surge | +1.0 / -1.0 |
| 共振放大 | trend_min 4.5 且 volume_min 2.5 → `multiplier` | ×1.05 |
| 安全 | `min_history_weeks` | 30（不足 30 周不加周线分） |

### 6.6 个股行为惩罚（`stock_behavior_penalty`）

| 参数 | 值 |
| --- | --- |
| lookback_days | 20 日 |
| 长上影命中下限 / 盘中砸盘命中下限 | ≥3 次 / ≥3 次 |
| 惩罚档 | 满罚 8.0 / 轻罚 1.5 / 中罚 3.0 / 重罚 6.0 |

### 6.7 防一日游守卫（`one_day_trip_guard`）

| 规则 | 参数 | 处置 |
| --- | --- | --- |
| 拉高回落 | 涨幅 ≥5% 且收盘位置 ≤0.32 且自高点回落 ≥3% | **直接否决** |
| 放量闷杀 | 量比 ≥2.5 且跌幅 ≤-3% | **直接否决** |
| 高位长上影 | 上影占比 ≥0.5 且 3 日累计涨幅 ≥15% | 扣 4 分（不否决） |
| 跌深单日暴涨未站上 MA20 | 5 日跌幅 ≤-8% 且单日涨幅 ≥7% | 扣 3 分 |
| 5 日过热收盘偏弱 | 5 日涨幅 ≥30% 且收盘位置 ≤0.45 | 扣 3 分 |

### 6.8 千亿蓝筹加分（`large_cap_bonus`）

| 参数 | 值 |
| --- | --- |
| 触发市值 | 流通 ≥1000 亿 |
| 基础 / 趋势 / 资金流入 / 温和放量 | +1.5 / +1.5 / +1.0（流入 ≥3 日）/ +1.0（量比 1.1~3.0 且涨幅 1~7%） |
| 上限 | `max_bonus: 5.0`；`turnover_relax_factor: 0.75`（大票换手门槛放宽系数） |

---

## 第七章 P2 竞价突袭（09:26）

### 7.1 定位

- **时点**：09:26（早盘合并简报 09:18 之后）；错过整分自动补跑。
- **票源**：P1 主池 ∪ 昨日 P5 名单。
- **输入**：截至 T-1 的日线 + 当日竞价快照（open、pre_close、vol_ratio、amount、net_main_amount、cyq_concentration、`price_930`/`price_940` 锚点、`_pre_limit_up` 涨停语境）。
- **输出**：竞价正式信号（爆量分/抢筹分/筹码分 → burst_score）+ 推送 + signal_log 落库；同时由独立结算钩子推进当日待执行队列（P3/P4/P5/P6 各自按分池窗口结算，与 P2 是否有正式信号无关）。

### 7.2 全局否决与前闸（`strategies.p2` 全局段）

| 参数 | 值 | 含义 |
| --- | --- | --- |
| `circ_mv_min_wan` | 1200000（120 亿） | 流通市值下限（硬） |
| `circ_mv_prefer_wan` | 5000000（500 亿） | 大票优先阈值（资金门槛分档用） |
| `open_bias20_max_pct` | 6.0 | 竞价价相对 MA20 乖离上限（%） |
| `auction_pct_chg_max` | 4.5 | 竞价涨幅上限（%） |
| `prev_turnover_min_pct` | 3.5 | 昨日换手率下限（%） |

一票否决（全局）：K 线为空/价格无效（一层硬否决）；`vr < 0.4` 或 `open_pct < -6%` 直接放弃；A 股特色统一评分的 `is_p2_p5_veto` 高风险项；`p2_core_screener_pass` 与四战法均未命中 → 不出信号。

### 7.3 四大战法（`p2_auction_screener.py`，物理胸甲四策略版）

| 编号 | 名称 | 核心条件（概述） |
| --- | --- | --- |
| P2-S1 | 主升浪确认 | 昨日放量涨停（涨幅 5~6% 带内量比 ≥1.75）后今日竞价继续强势（高开 1~3%），量价共振接力 |
| P2-S2 | 机构连贯发力 | 平/高开 0.5~2.5%，竞价换手 ≥1.2%，长上影 ≤2.5%，机构净买占流通 ≥6.0e-05（长线资金护航） |
| P2-S3 | 无尽苍穹 | 筹码高度集中型高开：竞价涨幅 1~4%、量比 ≥1.5、ATR ≤8%，竞价成交额相对昨日 ≥0.05，winner 分 ≥90（主力已控盘） |
| P2-S4 | 底仓重金点火 | 巨头温和启动：流通 ≥500 亿，主力净流入 ≥0.00018×流通市值，竞价涨幅 2~4%，强度 ≥0.0004×流通市值（大资金昨日大笔买入、今日温和高开） |

**四战法参数组（`strategies.p2` 分键）**：

| 参数键 | 值 | 说明 |
| --- | --- | --- |
| `s1_prev_pct_low / high` | 5.0 / 6.0 | S1 昨日涨幅带（涨停语境） |
| `s1_prev_vol_ratio_min` | 1.75 | S1 昨日量比下限 |
| `s1_auction_pct_low / high` | 1.0 / 3.0 | S1 今日竞价涨幅带 |
| `s1_vol_ratio_min`（screener 默认 1.8） | 1.8 | S1 今日量比下限 |
| `s1_atr_pct_max`（screener 默认 8.0） | 8.0 | S1 ATR 上限 |
| `s2_pct_low / high` | 0.5 / 2.5 | S2 竞价涨幅带 |
| `s2_auction_turnover_min_pct` | 1.2 | S2 竞价换手下限（%） |
| `s2_upper_shadow_max_pct` | 2.5 | S2 竞价上影占比上限（%） |
| `s2_inst_net_buy_ratio_of_float_mv` | 6.0e-05 | S2 机构净买 / 流通市值 下限 |
| `s3_winner_min` | 90.0 | S3 winner 分下限 |
| `s3_pct_low / high` | 1.0 / 4.0 | S3 竞价涨幅带 |
| `s3_vol_ratio_min` | 1.5 | S3 量比下限 |
| `s3_atr_pct_max` | 8.0 | S3 ATR 上限 |
| `s3_auction_amount_vs_prev_ratio_min` | 0.05 | S3 竞价成交额/昨日全天 ≥0.05（防飞刀萎缩） |
| `s3_auction_turnover_min_pct` | 1.2 | S3 竞价换手下限 |
| `s3_inst_net_buy_ratio_of_float_mv` | 6.0e-05 | S3 机构净买下限 |
| `s3_upper_shadow_max_pct` | 2.5 | S3 上影上限 |
| `s4_circ_mv_min_wan` | 5000000（500 亿） | S4 流通市值下限（巨头） |
| `s4_net_main_ratio_of_float_mv` | 0.00018 | S4 主力净流入/流通市值 下限 |
| `s4_pct_low / high` | 2.0 / 4.0 | S4 竞价涨幅带 |
| `s4_strth_ratio_of_circ_mv_wan` | 0.0004 | S4 强度/流通市值 下限 |

### 7.4 打分合成（burst_score 百分制）

| 维度 | 权重 | 映射规则 |
| --- | --- | --- |
| 爆量分（量比） | 30% | vr 区间 [0, 0.8, 1.2, 2.0, 4.0, 8.0] → [0, 20, 50, 80, 95, 100] |
| 抢筹分（主力净流入/流通） | 30% | 万分比区间 [0, 1, 2.5, 5, 8, 15] → [0, 30, 60, 85, 100, 100] |
| 筹码分（集中度） | 20% | cyq [5,10,15,20,25,30] → [100,100,70,40,20,0]（越低越好） |
| 基础项 | +10 | `raw = 爆量×0.3 + 抢筹×0.3 + 筹码×0.2 + 10`，封顶 100 |
| 排序权重加成 | 加成 | `sort_weight_bonus > 1` 时 `+ (bonus-1)×25` |
| T+1 记忆分 | ± | 同类信号昨日溢价/折价注入（样本 ≥`t1_memory_min_samples` 才生效） |

### 7.5 惩罚与奖励细则（penalty 加减分）

| 情形 | 处置 |
| --- | --- |
| 连板 ≥3 且高开 >5% | +30 罚（易炸板） |
| 连板 ≥2 且高开 >6% | +20 罚 |
| 昨涨停 → 今高开 >5% 且量比 ≥3 | **-15（奖励，连板预期）** |
| 昨涨停 → 今高开 >3% 且量比 ≥2 | -8（奖励，强势） |
| 昨涨停 → 今低开 0~-2% | +10（T+1 收割风险） |
| 昨涨停 → 今低开 <-2% | +25（危险） |
| 次新股（上市 <10 日 / <20 日） | +25 / +15 |
| 对倒嫌疑（主力大流入而高开 >4%） | +20 |
| 异常高开（主力净流出而高开 >1.5%） | +15 |
| 量比不足（vr <1.0，插值罚 40→0） | +0~40 |
| 低开（open_pct < -1，插值罚 50→0） | +0~50 |
| 竞价乖离 MA20 >10% | +15 |
| VWAP 下方深处（gap < -`vwap_death_hard_pct`） | +`vwap_death_penalty`（硬罚） |
| 开盘确认（9:30~9:45 窗口 + 锚点/VWAP 确认） | 命中 -`open_confirm_bonus_hit`；未命中 +`open_confirm_penalty_miss` |
| 板块冷（board_beta ≤ cold_max） | +12 / 再 +6 |
| 板块热（board_beta ≥ core_min / hot_min） | 罚 ×0.90 / ×0.95 |
| regime 主升/趋势 | 罚 ×`regime_strict_boost`；退潮/主跌 ×`regime_relaxed_boost` |
| T+1 记忆为负 | 罚追加（封顶 `t1_memory_penalty_max`） |

（`vwap_death_*`、`open_confirm_*`、`regime_*_boost`、`board_beta_*`、`t1_memory_*` 见 `p2_auction_screener.P2ScreenerConfig`。）

### 7.6 输出字段（小白友好解释）

每条 P2 信号附：`why_selected`（为什么入选：龙头连板 n 板+封单 x 亿 / 主升浪确认 / 机构连贯发力 / 无尽苍穹 / 底仓重金点火）、`risk_note`（风险提示：高开过大/连板炸板/次新波动/资金流出/量比异常）、`suggestion` 与 `buy_hint`（分档操作建议，如「平高开+竞价确认，可分批介入 15%-20%」「高开过大 (>5%) 建议放弃或 ≤5% 极轻仓」「主线龙头最强组合 20%-25%」）、入场质量/盈亏比/EV 评级（达不到 2:1 且质量 <50 分打「入场质量低」标签）。

### 7.7 昨日的 P5 待执行队列与分池买入时点（2026-12-21B）

P5（昨日 20:05）的正式名单不直接按昨日收盘买入，而是**入待执行队列**。系统自动在**次日 09:35 的 P5 早盘二次验证**完成后，对「已确认」名单买入（窗口 09:35–10:29）；验证结果明确为「已剔除」的从队列丢弃；若验证文件尚无产出/日期不匹配，则 **09:45 起兜底买入**（仍不超过 10:29）。因此 P5 不再受「10:30 前不买入」限制，也不会在 09:35 验证前抢跑。

P6 的入场时点按各自策略语义执行：
- **P6 中线**：只对已经触发「回踩 MA5/10/20」的候选项下单，次日 **09:26–10:29** 执行；尚未回踩的候选项暂不购买，继续等后续交易日产物（不拿“待回踩”硬买）。
- **P6 长线（P6L 四子池）**：盘后因子选股产物入队，次日 **09:26–10:29** 开盘窗口成交（通常 09:26 即执行）。

其余池时间窗不变：**P3 10:30–14:29**（午休 11:30–13:00 阻断，窗口外只入队）；**P4 14:30–14:56**（14:57 后停止新开仓）；**P2 保持在既有规则**（11:00 前只入队，11:00–14:30 常规，14:30–14:57 优先）。日志特征：`[模拟盘][p5] 入队=N`（昨日晚间）与 `[模拟盘][p5→次日] 待执行=… 成交=…`（次日 09:35 后）。**结算挂在独立钩子：即使 P2 当日零正式信号，到点仍会推进待执行队列。** 所有买入、卖出成交均异步推送企业微信（`notify_buys` / `notify_sells` 默认开启）。

---

## 第八章 P3 盘中信号（每 150 秒一拍）

### 8.1 定位与节奏

- **时点**：交易时段 09:15–11:30 / 13:00–15:00，**每 150 秒一拍**（14:31 起降频让路 P4）；异步队列 10 秒轮询。
- **票源**：P1 主池 ∪ 昨日 P5 观察名单（`p34_union`，名单票被底仓门槛剔除仍可进扫描面）。
- **输出**：盘中正式信号 → 推送 + signal_log + 模拟盘实时买入（信号现价 +0.1% 滑点）。

### 8.2 池级硬闸（`strategies.p3` 全局段）

| 参数 | 值 | 含义 |
| --- | --- | --- |
| `pct_hard_cap_pct` | 5.0 | 当日涨幅硬上限（超 5% 一票否决，不追高） |
| `pct_hard_floor_pct` | -1.5 | 当日跌幅硬下限（已翻绿 ≤-1.5% 一票否决） |
| `circ_mv_min_wan` | 1200000（120 亿） | 流通市值下限 |
| `bias_20_max_pct` | 6.5 | 乖离 MA20 上限（%） |
| `winner_institution_floor` | 82.0 | 机构型 winner 底线 |
| `breakout_yang_vol_ratio_min` | 1.05 | 突破阳线量/MA5 下限 |
| `breakout_vwap_eps` | 0.004 | 突破确认 VWAP 容差（0.4%） |
| `giant_min_vol_ratio` | 1.2 | 巨头型最低量比 |
| `fatal_penalty_threshold` | 80.0 | 致命扣分阈值（分数 ≥80 的部分转硬扣） |
| `vwap_fatal_below_ratio` | 0.99 | 现价 < VWAP×0.99 → VWAP 诱多致命项 |
| `vwap_chase_gap_pct` | 1.4 | 追高判定：现价高于 VWAP 1.4% 以上 |
| `high_retreat_gap_pct` | 1.8 | 自高点回落 ≥1.8% → 回落风险项 |

### 8.3 十五原子战法注册表（V35 连续编号，`p3_intraday_screener.py`）

| 编号 | 名称 | 档位 | 核心条件（概述） |
| --- | --- | --- | --- |
| P3-01 | ★右侧起爆 | 主档 | 涨幅带 2~5% + 量能 ≥MA5×1.5 + winner ≥85 + 突破确认 |
| P3-02 | ★均线回踩低吸 | 主档 | 回踩 MA20（≤1.015×MA20）+ 涨幅 ≤3% + winner ≥80 + 换手/PE 合理性 |
| P3-03 | ★单峰跃迁 | 主档 | 平台突破 + 涨幅 2~5% + 量比 ≥1.5 + winner ≥90 + RSI ≤80 不追极热 |
| P3-04 | ★巨头连贯发力 | 主档 | 流通 ≥300 亿 + 主力净占比 ≥0.00035 + 机构净买 ≥6e-05 |
| P3-05 | ★平台/二次确认 | 主档 | 二次攻击平台 + 量比 ≥1.65 + cost50 ≤1.05× + ATR ≤6 |
| P3-06 | ★资金逆势托底 | 主档 | 大盘逆风时资金托底 + 涨幅 2~5% + winner ≥80 + bias ≤10 |
| P3-07 | ★倍量启动延续 | 主档 | 倍量启动次日延续 + 涨幅 2~3% + 主力净占比 ≥0.00025 + 开盘不破昨收 0.99× |
| P3-08 | ★质量趋势底仓 | 主档 | 量 ≥VMA5×1.85 + 涨幅 0.8~5% + 量比 ≥1.5 + winner ≥78 + MA20 斜率 ≥0.15 + 实体阳线 ≥0.998 |
| P3-09 | ★缩量分歧低吸 | 主档 | 缩量分歧回踩（量萎缩 + 承接不破关键位） |
| P3-10 | ★均线粘合突破 | B1 辅助 | 均线粘合后首次放量突破（用 rt 现价判定，辅助子策略加分） |
| P3-11 | ★RSI超跌反转 | **观察档（obs）** | RSI14 <30 超卖 + 涨幅 -1.5~2% + 量比 ≤1.2 + 收盘离低点 ≥1% + bias20 ≥-12 |
| P3-12 | ★单阳不破 | 主档 | 单根阳线不破低点整理（V36 新增） |
| P3-13 | ★碎步突破 | 主档 | 小阳线碎步推升后突破（V36 新增） |
| P3-14 | ★强势有序（验证档） | aux | 涨幅 2~5% + 量比 1.5~3.0 + 现价 ≥VWAP×1.002 + MACD 柱 >0 + 低点 ≥昨收×0.995 |
| P3-15 | ★MA5贴线再确认（验证档） | aux | MA5>MA10>MA20 + \|现价/MA5−1\| ≤2% + 涨幅 0.5~3% + 量比 ≥1.0 + MACD 柱 >0 |

> **档位语义（V33.0）**：
> - **主档（core）**：命中即计入黄金门禁豁免（`core > 0` 路径）；
> - **aux（B1/验证档）**：只加分、不独占门禁豁免，需与其他命中凑够 `aux ≥ 2`（§8.4）；
> - **观察档（obs）**：`p3_obs_only` 行打 👁️ 标签进模拟盘**验证买入**（不入正式推送），2~4 周不达标即下线。
>
> ⚠️ 早期版本文档把 P3-12/13 标为「观察档」、P3-14/15 缺失——现以代码注册表为准（P3-11 才走 `obs`；P3-12/13 为主档，P3-14/15 为 aux 验证档）。

**P3 战法参数组（`strategies.p3` s1~s8、s18）**：

| 参数键 | 值 | 用途 |
| --- | --- | --- |
| `s1_pct_low/high` / `s1_vol_ma5_mult` / `s1_winner_min` | 2~5 / 1.5 / 85 | P3-01 右侧起爆 |
| `s2_pct_high` / `s2_ma20_touch_ratio` / `s2_winner_min` / `s2_turnover_fly_max` / `s2_pb_fly_max` | 3.0 / 1.015 / 80 / 20 / 10 | P3-02 均线回踩低吸 |
| `s3_winner_min` / `s3_pct_low/high` / `s3_vol_ratio_min` / `s3_rsi_fly` | 90 / 2~5 / 1.5 / 80 | P3-03 单峰跃迁 |
| `s4_circ_mv_min_wan` / `s4_net_main_ratio_of_float_mv` / `s4_inst_net_buy_ratio_of_float_mv` | 3000000（300 亿）/ 0.00035 / 6.0e-05 | P3-04 巨头连贯发力 |
| `s5_vol_ratio_min` / `s5_cost50_mult` / `s5_atr_fly_max` | 1.65 / 1.05 / 6.0 | P3-05 平台/二次确认 |
| `s6_pct_low/high` / `s6_winner_min` / `s6_bias_fly` | 2~5 / 80 / 10 | P3-06 资金逆势托底 |
| `s7_pct_low/high` / `s7_net_main_ratio_of_float_mv` / `s7_pre_close_low_mult` / `s7_vol_ratio_low/high` / `s7_turnover_fly` | 2~3 / 0.00025 / 0.99 / 1.2~2.5 / 20 | P3-07 倍量启动延续 |
| `s8_vol_vs_vma5_mult` / `s8_pct_low/high` / `s8_vr_min` / `s8_winner_min` / `s8_ma20_slope_min` / `s8_yang_body_min` | 1.85 / 0.8~5 / 1.5 / 78 / 0.15 / 0.998 | P3-08 质量趋势底仓 |
| `s18_rsi_window` / `s18_rsi_oversold` / `s18_pct_low/high` / `s18_vr_max` / `s18_close_off_low_pct` / `s18_bias20_min` | 14 / 30.0 / -1.5~2.0 / 1.2 / 1.0 / -12.0 | P3-11 RSI 超跌反转（观察档） |

### 8.4 质量闸与热门板块加减分

| 项 | 参数 | 值 |
| --- | --- | --- |
| 战法池质量闸 | `quality_gate_enabled` | true |
| 辅助命中数下限 | `quality_aux_min_hits` | 2 |
| 主线辅分门槛 | `quality_aux_mainline_min` | 1.5 |
| VWAP 强制 | `quality_aux_require_vwap` | true |
| 热门板块得分档 | `hot_sector_score_high/mid/low` | 4.0 / 3.0 / 1.5 |
| 热门板块加成 | `hot_sector_bonus_high/mid/low` | +10 / +7 / +4 |
| 弱势板块 | `hot_sector_weak_score/penalty` | -2.0 分档 → 罚 -8 |

**战略行业倾斜**（`strategic_industries`，共 10 个：电子、计算机、通信、国防军工、电力设备、汽车整车、医药生物、机械设备、基础化工、有色金属）：

- `strategic_bias_loosen_pct: 2.5`（战略行业乖离上限放宽 +2.5%）
- `strategic_trend_loosen: true`（趋势门槛放宽档）

**拥挤度分档**（`crowding_ordinary_vr / crowding_strong_vr / crowding_leader_vr` = 2.5 / 3.5 / 4.2）：按板块强度分档的「拥挤量比阈值」，越强的板块容忍越高量比。

### 8.5 SOP V11 大盘熔断（`sop_v11`）

| 参数 | 值 | 含义 |
| --- | --- | --- |
| `circuit_breaker.enabled` | true | 启用 |
| `active_after_hhmm` | '14:30' | 14:30 后生效 |
| `index_thresholds_pct` | 000300.SH: -2.0% / 399006.SZ: -2.5% | 沪深300/创业板指跌破阈值触发 |
| `enforce_block_p4` | false | 是否直接阻断 P4（默认只降级不阻断） |
| `observation_pool_relax` | vr_shrink_gate 0.95 / large_cap_yi_min 500 / turnover_floor_pct 0.52 | 观察池放宽口径 |

---

## 第九章 P4 盘尾信号（14:31~14:51）

### 9.1 定位与节奏

- **时点**：**固定五拍** 14:31 / 14:36 / 14:41 / 14:46 / 14:51（P4 每拍等锁 900 秒；14:31 起 P3 降频让路；重仓核心窗 14:40~14:55）。
- **票源**：同 P3（P1 主池 ∪ 昨日 P5 名单）。
- **数据**：分时快照（`tail_snapshot_max_age_min: 45` 分钟内的快照才算新鲜）+ 实时现价。
- **输出**：尾盘正式信号 + 仓位建议 + 模拟盘买入。

### 9.2 尾盘时段闸（分钟数，自 0:00 起）

| 参数 | 值 | 时钟 | 含义 |
| --- | --- | --- | --- |
| `tail_market_open_min` | 570 | 09:30 | 开盘 |
| `tail_morning_close_min` | 690 | 11:30 | 上午收市 |
| `tail_afternoon_open_min` | 780 | 13:00 | 下午开盘 |
| `tail_observe_start_min` | 870 | 14:30 | 观察窗启动 |
| `tail_golden_start_min` | 875 | 14:35 | 黄金窗口启动（可出信号） |
| `tail_late_start_min` | 885 | 14:45 | 尾段（策略收紧） |
| `tail_freeze_start_min` | 895 | 14:55 | 冻结窗（不出新信号） |
| `tail_market_close_min` | 900 | 15:00 | 收市 |

### 9.3 全局否决（`strategies.p4` 全局段）

| 参数 | 值 | 含义 |
| --- | --- | --- |
| `circ_mv_min_wan` | 1200000（120 亿） | 流通市值下限 |
| `winner_floor` | 82.0 | winner 底线 |
| `global_fund_reflow_pct_max` | 1.2 | 尾盘主力净流出恢复上限（%） |
| `global_upper_shadow_ratio_max` | 0.02 | 上影占比上限 |
| `global_upper_turnover_f_min` | 12.0 | 高换手（>12%）需上影/资金确认 |
| `ma60_downtrend_rel` | 0.98 | MA60 下行否决相对位（收盘 <0.98×MA60 拒） |
| `fatal_penalty_threshold` | 80.0 | 致命扣分阈值 |

### 9.4 十七战法注册表（`p4_tail_screener.py`，15 正选 + 2 验证档）

| 编号 | 名称 | 档位 | 核心条件（概述） |
| --- | --- | --- | --- |
| P4-01 | ★光头阳线抢筹 | 正选 | 收盘贴近最高（≥0.992×high）+ 涨幅 3~5.5% + 量比 ≥1.5 + winner ≥86 + MA20 斜率 ≥0.5 |
| P4-02 | ★筹码锁死创新高 | 正选 | winner ≥92 + 真实换手 1~9%（锁筹冲新高） |
| P4-03 | ★均线缩量低吸 | 正选 | 缩量（≤0.8×VMA5）+ 回踩均线（≤1.01×）+ 涨幅 -1~2% + winner 上限检查 |
| P4-04 | ★强势洗盘承接 | 正选 | 主力净占比 ≥0.00042 + 机构净买 ≥8e-05 + 涨幅 0.5~2.8%（洗盘再承接） |
| P4-05 | ★动能突破共振 | 正选 | MACD 柱扩张 ≥1.07× + winner ≥80 + 换手 ≥0.6% |
| P4-06 | ★底仓趋势延续 | 正选 | P1 基因强（底仓） + 趋势延续确认 |
| P4-07 | ★连板缩量整理 | 正选 | 主力净占 ≥0.00028 + MA5 承接（≤1.005×）+ 涨幅 1~4% + 量比 ≥1.5 + 换手 ≤12% |
| P4-08 | ★双均线金叉确认 | 正选 | MA5/MA20 金叉窗口 ≤2 日 + 涨幅 1~4.5% + 量比 ≥1.1 + winner ≥78 + **MACD 必须为正** |
| P4-09 | ★两点半加速 | 正选 | 14:30 后加速启动（时段 + 量价斜率） |
| P4-10 | ★水位突破确认 | 正选 | MA20 水位突破（近 6 根内触碰 ≤1.018×MA20）+ 涨幅 1.5~5% + 量比 ≥1.1 + winner ≥80 + 斜率 ≥0.12 |
| P4-11 | ★长下影破位收回 | 正选 | 盘中有效跌破近 20 日支撑（×0.998）→ 恐慌放量（量比 ≥1.2）→ 尾盘收回支撑上方；下影 ≥ 实体×1.5 且 下影/振幅 ≥0.5；涨幅 −5~3.5% |
| P4-12 | ★均线多头放量精选 | 正选 | MA5>MA10>MA20 且现价 ≥MA5 + 量比 2.0~6.0 + 0<PE≤100 + 申万 L1 行业指数 MA5>MA10（行业数据缺失按不通过）+ 涨幅 1~4.5% |
| P4-13 | ★倍量过左峰 | 正选 | 量 ≥ 前 5 日均量×倍量阈值 + 存在「左峰」且距今 ≤上限 + 收盘 ≥ 左峰×突破阈值 + 涨幅区间 + 乖离 MA20 ≤上限 |
| P4-14 | ★老鸭头 | 正选 | MA5>MA10×mult 且 MA20 向上 + 近 N 日现 MA5 上穿 MA10 + 金叉后回调低点 ≥MA20×鼻位容差 + 现价 >MA5>MA10 + winner ≥地板 |
| P4-15 | ★N字反转 | 正选 | 「低—高—低」三点：B/A−1 ≥下限 + 回调 (B−C)/B 在区间 + C 后重新上攻站上 C 上方 + MACD ≥0 + MA60 向上 + 量比 ≥1.2 |
| P4-16 | ★尾盘放量收高 | 验证档 | MOC：涨幅 1.5~5% + 收盘 ≥ 最高×0.975 + 量比 ≥1.2 + MACD 柱 >0（命中但不独占门禁豁免） |
| P4-17 | ★缩量回踩十日线 | 验证档 | MA10>MA20 + 涨幅 −1.5~2% + 低点 ≤MA10×1.01 + 收盘 ≥MA10×0.995 + 量比 ≤1.0 |

**P4 战法参数组（`strategies.p4` s1~s13）**——重要说明：sN 键与战法编号的对应关系按当前代码注册表（V35/V36 曾重整编号，历史复盘请以日志里的编号为准）；下表按语义分组给出：

| 参数键 | 值 | 语义 |
| --- | --- | --- |
| `s1_close_to_high_min` / `s1_pct_low/high` / `s1_vol_ratio_min` / `s1_winner_min` / `s1_ma20_slope_min` | 0.992 / 3.0~5.5 / 1.5 / 86 / 0.5 | 光头阳线组（P4-01） |
| `s2_winner_min` / `s2_turnover_f_low/high` | 92.0 / 1.0~9.0 | 筹码锁死组（P4-02） |
| `s3_net_main_ratio_of_float_mv` / `s3_inst_net_buy_ratio_of_float_mv` / `s3_pct_low/high` | 0.00042 / 8.0e-05 / 0.5~2.8 | 洗盘承接组（P4-04） |
| `s4_vol_shrink_ratio` / `s4_pct_low/high` / `s4_touch_ma_eps` / `s4_winner_fly_lt` | 0.8 / -1.0~2.0 / 1.01 / 80.0 | 均线缩量低吸组（P4-03） |
| `s5_pe_max` / `s5_turnover_f_max_lt` / `s5_pct_low/high` | 20.0 / 3.8 / -1.0~1.5 | 低估值低吸组 |
| `s6_pct_low/high` / `s6_mhist_expand_min_ratio` / `s6_winner_min` / `s6_turnover_f_min` | 1.0~3.0 / 1.07 / 80 / 0.6 | 动能突破组（P4-05） |
| `s7_net_main_ratio_of_float_mv` / `s7_ma5_touch_eps` / `s7_pct_low/high` / `s7_vol_ratio_min` / `s7_turnover_f_fly_gt` | 0.00028 / 1.005 / 1.0~4.0 / 1.5 / 12.0 | 连板整理组（P4-07） |
| `s8_atr_pct_fly_gt` / `s8_bias_fly_gt` / `s8_net_main_ratio_of_float_mv` / `s8_min_vol_vs_vma5` | 6.0 / 12.0 / 0.00024 / 0.45 | 过热防火墙组 |
| `s9_touch_lookback_bars` / `s9_touch_ma20_max_mult` / `s9_pct_low/high` / `s9_vr_min` / `s9_winner_min` / `s9_ma20_slope_min` / `s9_vol_confirm_vr_extra` / `s9_enabled` | 6 / 1.018 / 1.5~5 / 1.1 / 80 / 0.12 / 0.08 / true | 水位突破组（P4-10） |
| `s10_ma5_touch_eps` / `s10_shrink_vs_vma5_max` / `s10_pullback_lookback` / `s10_pct_low/high` / `s10_vr_min` / `s10_winner_min` / `s10_ma20_slope_min` | 1.014 / 0.88 / 5 / 1.5~5.5 / 0.95 / 80 / 0.08 | 缩量回踩组 |
| `s13_cross_window_days` / `s13_pct_low/high` / `s13_vr_min` / `s13_winner_min` / `s13_require_macd_positive` | 2 / 1.0~4.5 / 1.1 / 78 / true | 双均线金叉组（P4-08） |

### 9.5 尾盘致命扣分帽与 Edge Bonus

| 项 | 参数 | 值 |
| --- | --- | --- |
| 陷阱类扣分帽 | `tail_penalty_cap_trap` | 35.0 |
| 资金类扣分帽 | `tail_penalty_cap_flow` | 100.0 |
| 板性类扣分帽 | `tail_penalty_cap_board` | 20.0 |
| 流动性扣分帽 | `tail_penalty_cap_liquidity` | 30.0 |
| 拉伸扣分帽 | `tail_penalty_cap_stretch` | 25.0 |
| 边缘加分上限 | `tail_edge_bonus_max` | 10.0 |
| 收盘强势位置（强/中） | `tail_edge_close_pos_strong/mid` | 0.9 / 0.75 |
| 收盘位置基准加分 | `tail_edge_close_pos_bonus` | 0.0（仅打标） |
| VWAP 站稳容差 | `tail_edge_vwap_hold_eps` | 0.001 |
| 边缘加分总上限 | `tail_edge_total_bonus_max` | 20.0 |

### 9.6 仓位阶梯（P4）

| 参数 | 值 | 含义 |
| --- | --- | --- |
| `p4_base_position_ratio` | 0.1 | 基准仓位 10% |
| `p4_max_position_ratio` | 0.2 | 单票上限 20% |
| `p4_min_position_ratio` | 0.04 | 单票下限 4% |
| `p4_score_scale_floor / ceiling` | 45 / 85 | 分数→仓位线性刻度（≤45 分系数 0.30，≥85 分 1.00） |
| `p4_min_score_for_entry` | 50.0 | 进仓最低分 |

---

## 第十章 P5 盘后真龙（20:05）

### 10.1 定位

- **时点**：20:05（依赖当日同步 + P1 落盘）；09:35 早盘验证快照（验证昨日名单次日表现）。
- **票源**：全市场（≥120 亿流通），盘后信息最全。
- **输出**：盘后正式名单 → 推送 + signal_log 落库 + **模拟盘待执行队列**（次日 09:35 早盘二次验证通过后买入，最晚 10:29；验证缺失 09:45 兜底；拒绝则丢弃）。

### 10.2 池级全局参数（`strategies.p5`）

| 参数 | 值 | 含义 |
| --- | --- | --- |
| `winner_floor` / `winner_floor_penalty` | 80.0 / 5.0 | winner 底线与不足罚分 |
| `global_bias_high / low` | 12.0 / -15.0 | 乖离 MA20 上下限（%） |
| `enable_ma_compensation` / `enable_vwap_penalty` | true / true | MA 乖离补偿与 VWAP 惩罚开关 |
| `p5_burst_floor / ceil` | 0.0 / 100.0 | burst 刻度（V34 起为诚实刻度；改 55 可恢复旧地板行为） |
| `p5_base/max/min_position_ratio` | 0.10 / 0.20 / 0.04 | 仓位阶梯 |
| `p5_score_scale_floor / ceiling` | 45 / 85 | 分数→仓位刻度 |
| 盈利质量阈值 | `fin_score_qoq_yoy_bonus_threshold` 25.0 / `roe_strong` 12.0 / `gross_margin_strong` 25.0 / `peg_attractive` 0.6 / `qoq_yoy_penalty_threshold` -30.0 | 财务质量打分 |

### 10.3 MA 过热补偿与 VWAP 惩罚

| 规则 | 参数 | 值 |
| --- | --- | --- |
| MA 过热判定 | `ma_bias_overheat_pct` | 16.0%（乖离超 16% 判过热） |
| 大票/中票折扣 | `ma_overheat_mult_large / mid` | ×0.85 / ×0.95（按流通 ≥300 亿 / ≥120 亿） |
| MA 斜率奖励 | `ma_slope_reward_threshold_pct` 0.8 → `mult_min/max` 1.25~1.35（插值高位 2.0%） | 斜率越陡奖励越高 |
| VWAP 软惩罚 | `vwap_dev_soft_pct` | 1.8%（偏离 VWAP 超 1.8% 降分） |
| VWAP 硬惩罚 | `vwap_dev_hard_pct` / `vwap_hard_mult` | 3.5% / ×0.55 |
| 尾盘脉冲惩罚 | `vwap_tail_spike_pct / mult / minutes` | 1.2% / ×0.72 / 最后 15 分钟 |

### 10.4 战略行业与放宽口径

`strategic_industries` 共 16 个（在 P3/P4 十行业基础上加传媒、家用电器、食品饮料、社会服务、农林牧渔、非银金融）：

| 参数 | 值 |
| --- | --- |
| `strategic_burst_bonus` | +2.0（战略行业爆发加分） |
| `strategic_cross_bonus` | +4.0（战略行业交叉共振加分） |
| `strategic_pct_loosen` / `strategic_pct_high_loose` | true / 6.5%（涨幅上限放宽到 6.5） |
| `strategic_bias_loosen` / `strategic_bias_high_loose` | true / 14.0%（乖离上限放宽到 14） |
| `strategic_trend_loosen` | true |

### 10.5 三十三战法注册表（`p5_postmarket_screener.py`，`_P5_ACTION_PRIORITY` 唯一来源）

| 编号 | 名称 | 档位 |
| --- | --- | --- |
| P5-01 | ★量价趋势 | 核心 |
| P5-02 | ★量价放量 | 核心 |
| P5-03 | ★量价确认 | 核心 |
| P5-04 | ★资金方向 | 核心 |
| P5-05 | ★资金质量 | 核心 |
| P5-06 | ★资金确认 | 核心 |
| P5-07 | ★核心四因子共振 | 核心 |
| P5-08 | ★单峰密集突破 | 核心 |
| P5-09 | ★机构龙虎缩量回踩 | 核心 |
| P5-10 | ★超级中军点火 | 核心 |
| P5-11 | ★欧奈尔趋势模板 | 核心 |
| P5-12 | ★箱体突破 | 核心 |
| P5-13 | ★箱体回踩 | 核心 |
| P5-14 | ★均线发散确认 | 核心 |
| P5-15 | ★缩量分歧低吸 | 核心 |
| P5-16 | ★高位旗形蓄势 | 观察 |
| P5-17 | ★双均线金叉 | 核心 |
| P5-18 | ★布林上轨突破 | 核心 |
| P5-19 | ★量价新高突破 | 核心 |
| P5-20 | ★MACD金叉趋势 | 核心 |
| P5-21 | ★首板低开候补 | 观察 |
| P5-22 | ★龙头首阴低吸 | 观察 |
| P5-23 | ★龙回头下影承接 | 核心 |
| P5-24 | ★首板回踩情绪点 | 核心 |
| P5-25 | ★高量柱攻防线 | 核心 |
| P5-26 | ★金叉共振回踩 | 核心 |
| P5-27 | ★缩量回踩十日线 | 核心 |
| P5-28 | ★温和放量新高·资金配合 | 观察 |
| P5-29 | ★量价齐升·资金回流 | 核心 |
| P5-30 | ★多头缩量回踩十日线 | 核心 |
| P5-31 | ★低波趋势稳步向上 | 核心 |

> P5 编号以 `core/strategy_catalog.py` 与 `docs/STRATEGY_CARDS.md` 为准（ERA3：2026-12-21 起生效）。

**P5 战法参数组（`strategies.p5` s1~s20）**（编号映射以 screener 实现为准，V35/V36 重整过编号）：

| 参数键 | 值 | 语义 |
| --- | --- | --- |
| `s1_winner_min` / `s1_vr_min` / `s1_pct_low/high` / `s1_upper_shadow_ratio_fly_gt` | 85 / 1.6 / 4~5.5 / 0.04 | 强势追涨组 |
| `s2_winner_min` / `s2_vol_over_vma5_mult` / `s2_cost95_to_close_ratio_fly_lt` | 80 / 1.8 / 1.05 | 放量确认组 |
| `s3_net_main_ratio_of_float_mv` | 0.0004 | 资金强度组 |
| `s4_winner_min` / `s4_ma20_slope_min` / `s4_vol_over_vma5_max_mult` | 88 / 1.0 / 1.5 | 趋势质量组 |
| `s5_circ_mv_fly_lt_wan` | 500000（<50 亿剔除） | 小市值过滤 |
| `s6_inst_sum3_ratio_of_float_mv` / `s6_pct_low/high` / `s6_vol_under_vma5_ratio` / `s6_net_main_fly_ratio_of_float_mv` | 0.00012 / -3~0 / 0.8 / 0.00035 | 缩量回踩组 |
| `s7_pct_low/high` / `s7_pe_max` / `s7_circ_mv_min_wan` | -2~2.5 / 30.0 / 1200000 | 低吸估值组 |
| `s8_circ_mv_min/max` / `s8_net_main_ratio_of_float_mv` / `s8_turnover_f_low/high` | 120 亿~500 亿 / 0.00028 / 3.6~14 | 中票资金组 |
| `s10_pe_max` / `s10_ps_max` / `s10_atr_pct_max` / `s10_winner_fly_lt` | 25 / 5 / 3.5 / 60 | 价值低波组 |
| `s12_break_min_pct` / `s12_ma20_touch_max_mult` / `s12_pct_low/high` / `s12_box_range_min/max` / `s12_winner_min` / `s12_vr_min` | 0.35 / 1.022 / -1.2~4.8 / 0.055~0.36 / 74 / 0.9 | 箱体突破组（P5-15） |
| `s13_cohesion_max_pct` / `s13_spread_min_pct` / `s13_ma20_slope_min` / `s13_pct_low/high` / `s13_winner_min` / `s13_vr_min` | 2.85 / 2.05 / 0.45 / -0.8~6.2 / 72 / 0.95 | 均线粘合→发散组（P5-17~19） |
| `s16_pct_low/high` / `s16_vr_min` / `s16_winner_min` | 0.5~6 / 1.0 / 74 | 外部策略移植 P5-16 |
| `s17_pct_low/high` / `s17_vol_ratio_min` / `s17_winner_min` | 0.5~6 / 1.0 / 72 | 外部策略移植 P5-17 |
| `s18_vol_mult` / `s18_pct_high` | 1.2 / 7.0 | 外部策略移植 P5-18 |
| `s19_pct_low/high` / `s19_winner_min` / `s19_require_above_zero` | -1~5.5 / 70 / true | 外部策略移植 P5-19 |
| `s20_above_low_min_pct` / `s20_from_high_max_pct` / `s20_pct_low/high` | 30 / 25 / -2~6.5 | 外部策略移植 P5-20 |

> P5-16~P5-20 系「外部 15 仓库策略移植」（源自 `_ext_repos/`，参考 `docs/EXTERNAL_15REPO_STRATEGY_LIBRARY_20261116.md`），V34+ 版本加入。

---

## 第十一章 战法权重体系与效果榜

### 11.1 战法加权注册表（`strategy_scores` / `strategy_winrate`，25 条普通战法键 + 3 条龙头系列 = 28 条）

各池信号综合分 = Σ（命中战法分值 × 合成系数）；`strategy_winrate` 为实盘滚动胜率（供效果榜与加权参考）。拼音键 → 中文显示名映射见 `core/strategies/strategy_name_alias.py`。

| 拼音键 | 中文名 | 权重分 | 参考胜率 |
| --- | --- | --- | --- |
| `longtou_ci_xin_fu_cha` | 次新复差龙头 | **150** | 86.0% |
| `longtou_ci_xin_dan_chou` | 次新单筹龙头 | **145** | 85.0% |
| `longtou_you_shang_ji_ji` | 佑上积极龙头 | **140** | 84.0% |
| `L1_ri_xian_duo_tou` | 日线多头突破 | 99 | 69.0% |
| `82_lian_ban_long_tou` | 连板龙头 | 99 | 72.0% |
| `L2_VWAP_dong_liang` | VWAP 动量 | 97 | 66.5% |
| `L5_jin_chou_po_hui` | 金筹破汇 | 96 | 62.5% |
| `L3_wu_liang_po_di` | 无量破底 | 95 | 63.5% |
| `L8_fu_ji_dan_chou` | 复基单筹 | 95 | 61.0% |
| `84_shuo_liang_jia_su` | 缩量加速 | 95 | 65.0% |
| `99_ri_xian_po_di` | 日线破地 | 95 | 80.0% |
| `96_you_shang_cheng_gong` | 佑上成功 | 95 | 82.0% |
| `95_ci_xin_chou_dai` | 次新筹代 | 94 | 78.0% |
| `100_ci_xin_fu_cha` | 次新复差（普通） | 94 | 83.0% |
| `101_ci_xin_dan_chou` | 次新单筹（普通） | 93 | 77.0% |
| `94_you_shang_ji_ji` | 佑上积极（普通） | 92 | 75.0% |
| `02_zhong_wu_fan` | 中吴反 | 89 | 62.0% |
| `81_ce_lve_fu_cha` | 策略复差 | 88 | 66.0% |
| `90_wu_liang_chong_guan` | 无量重关 | 88 | 65.0% |
| `91_shu_liang_xiu_li` | 数量修历 | 86 | 63.0% |
| `80_you_shang_po_di` | 佑上破底 | 85 | 67.0% |
| `83_shou_yin_ci_xin` | 守音次新 | 84 | 60.0% |
| `60_po_di_cheng_gong` | 破地成功 | 83 | 62.0% |
| `58_maichou_di_xiao` | 买筹低效 | 78 | 63.0% |
| `59_maichou_gao_xiao` | 买筹高效 | 78 | 61.0% |
| `30_ce_lve_ci_xin` | 策略次新 | 75 | 59.0% |
| `01_ci_xin_pian_ru` | 次新偏入 | 73 | 58.0% |
| `29_ci_maichou` | 次买筹 | 72 | 57.0% |

> L 系列为左侧战法，保留向后兼容；80-91 为右侧战法；99 系列为黄金战法；`longtou_` 龙头系列独立键名。新增/删除战法时同步维护 `strategy_name_alias.py` 的双向映射。

### 11.2 战法效果榜（effectiveness）

- **推送时点**：09:05（早盘榜）与 18:45（收盘榜：先 18:30 做信号 T+N 回填，再出榜）。
- **T+N 回填**：每日 18:30 将历史信号按 N 日（回测口径 `backtest.hold_days: 5`）计算真实收益并回写 `signal_log`；诚实报告与战法榜都依赖这份数据。
- **面板**：`ui/strategy_effectiveness_panel.py`（UI 内「策略效果」页）与快照表（`core/strategy_effectiveness_snapshot.py`）。
- **影子评估工具**：`tools/shadow_report.py`、`tools/sentiment_shadow_eval.py`、`tools/replay_signal_filter.py`（过滤器回放）、`tools/strategy_correlation_matrix.py`（战法相关性矩阵，检查是否重复押注同一因子）。

---

## 第十二章 大盘环境（Regime）与信号过滤器

### 12.1 大盘环境判定（`regime`）

用于 P1 profile 选择（strict/neutral/relaxed）与 P2 惩罚乘子等。全部参数：

| 参数 | 值 | 含义 |
| --- | --- | --- |
| `lookback_days` | 20 | 统计回看天数 |
| `primary_window_days` | 10 | 主判定窗口 |
| `min_sample_days` | 5 | 最小样本日数 |
| `primary.trend_up_ratio` | 0.52 | 主升判定：上涨家数占比 ≥52% |
| `primary.trend_down_ratio` | 0.42 | 主跌判定：上涨占比 ≤42% |
| `secondary.climax_up_ratio / climax_avg_pct_chg` | 0.65 / 1.0 | 高潮期：上涨占比 ≥65% 且平均涨幅 ≥1.0% |
| `secondary.freeze_up_ratio / freeze_avg_pct_chg` | 0.35 / -1.0 | 冰点期：上涨占比 ≤35% 且平均跌幅 ≤-1.0% |
| `secondary.rebound_delta` | 0.1 | 修复反弹判定：上涨占比相对前窗抬升 ≥10pp |
| `sql_filter.max_abs_pct_chg` | 30.0 | 统计剔除 ±30% 以上异常（防脏数据） |
| `sql_filter.min_vol` | 0.0 | 成交量下限过滤 |
| `sql_filter.exclude_index_ts_codes` | 000001.SH / 399001.SZ / 399006.SZ / 000300.SH | 剔除指数代码 |

### 12.2 五层信号过滤器（`core/signal_filter.py`）

把「看着热闹但胜率低」的杂票在出信号前挡住。五层递进、任一不通过即否决（短路），**缺数据时跳过该层而非拒绝**（宁可放票，不可清空整天信号）；过滤器抛异常时 pipeline 捕获并放行，绝不阻断选股。

| 层 | 名称 | 阈值参数 | 默认值 |
| --- | --- | --- | --- |
| L1 | 基础分 | `L1_base_score` | 50.0 |
| L2 | 资金真实性 | `L2_net_main_wan_min` / `L2_turnover_f_min` / `L2_turnover_f_max` | 200 万 / 0.8% / 12.0% |
| L3 | 异常形态 | `L3_upper_shadow_max_pct` / `L3_ma20_bias_high` / `L3_consecutive_yin_max` | 4.5% / 12.0% / 2 根 |
| L4 | 流动性 | `L4_circ_mv_yi_min` / `L4_liquidity_score_min` / `L4_mv_score_cap` / `L4_mv_score_divisor` / `L4_trn_score_cap` / `L4_trn_score_per_pct` / `L4_amt_score_cap` / `L4_amt_score_per_log10` | 50 亿 / 40 / 30 / 50 / 30 / 3.0 / 40 / 8.0 |
| L5 | 基本面 | 随信号字段（pe/pb 合理性等） | — |

**三种模式**（`signal_filter.mode`）：

| 模式 | 行为 |
| --- | --- |
| `disabled` | 完全不做（与改造前一致） |
| `shadow`（**当前**） | 只在信号「风险标签」上标注过滤结论 + 统计 reject 分布，**不拦任何票** |
| `enforce` | 真正拦截（需先在 shadow 跑 3~5 个交易日确认不误杀再切换） |

> 2026-11-04 回放（122 条真实信号）：拒绝率 31.1%，通过组平均净收益 -0.91% vs 拒绝组 -3.40%（差 +2.49%）→ 过滤器有区分度；阈值已按实际候选池分布标定（见 `signal_filter.thresholds` 覆盖表）。

---

## 第十三章 风控体系

### 13.1 分层风控总览

| 层 | 机制 | 当前位置 |
| --- | --- | --- |
| 数据闸 | 120 亿市值三保险（取数/写库/体检） | 第四章 4.2 |
| 准入闸 | 各池硬条件（涨幅/乖离/量比/winner）+ 黄金金叉闸 + strict_mode | 第五、六~十章 |
| 形态闸 | 防一日游守卫（P1）、VWAP 致命项（P3/P4/P5）、上影/过热防火墙 | 第六、八、九、十章 |
| 三层风险引擎 | 一层硬否决（K 线空/价格无效）→ 二层右侧攻击确认 → 三层标签预警 | `core/strategies/risk_control_engine.py`；`risk_control.ui_alert_only: true` 时除硬否决外全部转「标签+降权」而非拦杀 |
| 惩罚体系 | `penalty_rules`（cap 200 / min pass 85 / 形态乘子 0.7~0.85） | 5.4 |
| 大盘熔断 | SOP V11（14:30 后指数阈值） | 8.5 |
| 负面清单 | novice_guard 禁用行业 / 风险标签关键词 | 13.2 |
| 放行门禁 | go_live_gate（真钱交易唯一刹车） | 第十四章 14.5 |

### 13.2 新手保护（`novice_guard`，当前 `enabled: false`）

功能代码保留，默认关闭。开启后：

- **禁用行业**（38 个）：银行、全国地产、区域地产、房地产、白酒、啤酒、煤炭开采、普钢、水泥、火力发电、供气供热、水力发电、石油开采/加工、证券、保险、多元金融、期货、黄金、水运、空运、港口、路桥、铁路、公路、农业综合、饲料、渔业、林业、种植业、纺织、服饰、家用电器、摩托车、百货、超市连锁、商业贸易、传媒娱乐；
- **风险标签关键词**（触发即拦或降权）：VWAP诱多、尾盘偷袭、尾盘脉冲、尾盘诱多、炸板、高开低走、量化砸盘、减持、解禁、ST、退市、派发、恶性派发、长上影诱多；
- **推送最低分抬升**：p1_high_pool 60 / p2 50 / p3 50 / p4 55 / p5 70；每池最多推 5 只（`max_push_per_pool: 5`）；`risk_hard_veto: true` 时风险标签直接否决；
- **回踩场景放宽**（`pullback_scene`）：MA5 回踩 -0.5~-2.5%、MA10 回踩 -1.0~-3.5%、突破量比 ≥2.0、突破涨幅 ≥4.0% 时豁免部分闸门。

### 13.3 维护模式与黑名单

- **维护模式**（`master_control.json` 的 `maintenance_mode`）：开启后 daemon 的定时任务、扫描、推送、模拟盘全部跳过（体检/看门狗也静默）。用于换机、改库、长假停机。
- **扫描黑名单 / 解禁黑名单**：默认 P1 不启用（`respect_scan_blacklist_for_p1: false`、`use_tushare_unlock_blacklist_for_p1: false`），名单数据仍在库内供 UI 展示。

---

## 第十四章 模拟盘与实盘放行门禁

### 14.1 一句话

把 **P3 盘中 / P4 尾盘的正式信号**按分池时间窗自动买入（P3 10:30–14:29、P4 14:30–14:56），**P5 盘后名单**入待执行队列（次日 09:35 早盘验证通过后至 10:29），**P6 中线**在回踩触发后次日 09:26–10:29 买入，**P6 长线**次日 09:26–10:29 开盘窗口买入；P2 保留既有规则。每 30 秒盯一次现价，按**出场阶梯 v3（ATR 风险预算）**或 legacy 固定规则出场；跑满 100 个交易日，用战法排行榜 + 诚实报告回答「哪条战法真的准、能不能上真钱」。

> **V33.0 关键变化**：出场规则已从「固定 −3%/+6%」升级为 **ATR 阶梯（`exit_mode: atr`）**，止盈止损不再是单点，而是 `+0.8R`/`+1.5R` 两条腿 + 移动止盈 + 时间止损；同时新增**组合风控四闸**（行业集中度 / 组合热度 / 票源统一 / 日亏损熔断）与**卖出冷却**。legacy 固定规则代码保留（control 组），可一行配置回退。

### 14.2 规则总览（现行口径 `rule_version: v2026-12-21B`）

| 分组 | 项目 | 取值 | 说明 |
| --- | --- | --- | --- |
| **资金** | 初始资金 | **300 万**（`initial_capital: 3000000.0`） | 原 100 万（20 只×5 万）＋2026-11-18 追加 200 万缓冲；中途加资见 14.6.1 |
| | 佣金 | 万 3，最低 5 元/笔 | 双边 |
| | 印花税 | 万 5 | 仅卖出单边 |
| | 过户费 | 十万分之一 | 双边 |
| | 滑点 | 0.1% | 买入上浮 / 卖出下调 |
| **仓位** | 仓位口径 | `position_mode: fixed_amount`（固定金额/只） | 与总资产脱钩，战法横向可比。`sizing_mode: fixed_amount`（P0-4：宽度仍由 ATR 定、出场阶梯不变，仅股数口径回 `fixed_amount`） |
| | 单票槽位 | `fixed_amount_per_position: 50000` 名义值，实际 **clamp(1.67% × 当日在册净值, 4万, 6万)**（U2） | 300 万 → 50,100（与原口径衔接）；240 万 → 40,080（现金底线不再被固定额压穿）；逐笔按下单时点净值重算 |
| | 持股上限 | `max_positions: 60`（名义上限；U13 实际有效目标 40±10 只） | 保护上限，非目标 |
| | 单票市值上限 | `max_position_pct: 10.0`（% 净值） | 宽度太窄时兜底，防单票过大 |
| **买入** | 买入来源与时间 | P2 正式行（既有窗口）；P3 10:30–14:29；P4 14:30–14:56；P5 次日 09:35 验证后–10:29；P6 中线回踩触发后次日 09:26–10:29、P6L 次日 09:26–10:29 | 出窗只入队；P5 验证拒绝则丢弃；P6 未回踩不入队；结算由独立钩子推进，P2 零正式信号也照常 |
| | 票源统一（U-P0-1） | `paper_source_unify_mode: enforce` | 只买 `signal_log` 同批 ∪ 当日 P1 域内信号；域外/未过线行不进买入 |
| | 分数闸（U5） | `temp_score_band_mode: enforce`，20–90 分位带 | 分池批内 20–90 分位通过；<p20 / ≥p90 拦下；批样本 <15 放行 |
| | P3 开盘延迟（U14） | `p3_delay_mode: enforce` | 09:30–09:45 只登记不买入，09:46 以 09:45 锚价重放；重放仍在 P3 10:30 买入窗之前，故只入队，10:30 起结算 |
| | 入场绝对分闸 | `min_signal_score: 0.0`（`_mode: shadow`） | 0=关闭；shadow 只把「本会拦下」的信号写 `risk_gate_shadow.jsonl`（U1 已否决绝对地板，保留开关） |
| | 排除对象 | 观察池 / 执行层级 C / 建议仓位 0% / 现价 ≤0 / 非法 pool | 与五池扫描过滤口径一致 |
| | 买入价 | 信号现价 + 0.1% 滑点上浮 | 报价偏离上一现价 >20%（`quote_stale_deviation_pct`）视为无效报价 |
| | 卖出冷却（P1） | `rebuy_cooldown_days: 1` | 卖出当日剩余时段禁止重买，次一交易日恢复；只拦新买入，命中写 SKIP 流水 `REBUY_COOLDOWN:last_sell=…`，P5 队列转 DROPPED |
| | T+1 | `enforce_t_plus_1: true` | 当日买入次日才可卖 |
| **出场主轨** | 模式 | `exit_mode: atr`（**现行**）/ `legacy`（control 组可回退） | 见 14.3 |
| **风控四闸** | 行业集中度 | `max_per_sector: 3` | 同行业最多 3 只（`industry` 字段来自 `dim_security`） |
| | 组合热度 | `portfolio_risk_pct: 6.0` | 全部持仓同时在险金额合计 / 净值上限（U13 nominal：实际活跃约束是只数） |
| | 单笔风险 | `risk_pct_per_trade: 0.6` | 单笔最大风险占净值 %（risk_budget 口径下生效） |
| | 日亏损熔断 | `circuit_breaker_enabled: true` | 见 14.5 |
| **实验** | 实验周期 | `cohort_days: 100` | 满 100 日停新开仓，存量持仓正常退出 |
| | 规则版本 | `rule_version` | 改变交易行为的规则上线必须 bump；归因报表分版本、不跨版本合并；切换日即新 cohort 起点 |
| | 通知 | `notify_buys: true` / `notify_sells: true` / `notify_attribution: true` | 买入成交实时推 + 卖出成交实时推 + 收盘归因推（均受全局通知总闸与企微总控约束） |

### 14.3 出场阶梯 v3（ATR 风险预算，`exit_mode: atr`）

**旧规则的三个结构性缺陷**：① 固定止损把「止损宽度」和「仓位规模」绑死 → 低波动票被噪声打掉、高波动票一开盘就破位；② 固定止盈把 payoff 锁死 → 3R 大波段与 1R 小波段同价卖出；③ 没有时间维度 → 不涨不跌的票无限占用资金。v3 把三者拆开：**宽度由波动决定、股数由风险决定、出场由 R 倍数+时间决定**。

| 参数 | 值 | 含义 |
| --- | --- | --- |
| `atr_period` | 14 | Wilder ATR 周期（只用买入日之前的 bar，防前视） |
| `atr_k_stop` | 1.2 | 止损宽度 = k × ATR%（海龟 2N 的紧档，A 股 T+1 适配） |
| `stop_cap_pct` | 4.5 | 宽度上限（封顶时 `stop_capped=1` 落库，封顶止损 ≠ 结构止损） |
| `min_stop_width_pct` | 1.0 | 宽度下限（<1% 视为数据异常，拒绝开仓——不猜宽度） |
| `atr_min_bars` | 15 | ATR 可用最少历史 bar，不足则 `ATR_WIDTH_UNAVAILABLE` 跳过 |
| `leg1_r` / `leg1_frac` | 0.8 / 0.3333 | 第一腿：+0.8R 卖出 1/3（<300 股不分批） |
| `leg2_r` / `leg2_frac` | 1.5 / 0.3333 | 第二腿：+1.5R 再卖 1/3 |
| `breakeven_fee_pct` | 0.5 | 保本线加的来回费用（%）→ +0.8R 之后这笔交易不可能再亏 |
| `trail_k_atr` | 1.5 | 余仓移动止盈 = 最高价 − 1.5×ATR，下限为含费成本 |
| `time_stop_days` / `time_stop_min_r` | 3 / 0.5 | 时间止损：持有 N 日后仍未达 0.5R 且无新高 → 换仓 |
| `ma_after_breakeven_only` | true | 破均线只在已保本后生效（防开盘噪声双杀） |
| `atr_unavailable_action` | skip | ATR 不可得时 fail-closed 不买（备选 `legacy_fixed`，但仓位标 `exit_mode=atr_fallback`，归因必须分组，不能混账） |

> **legacy 对照组（`exit_mode: legacy`，可一行回退）**：固定 −3% 止损（看买入价）/ +6% 止盈（看买入价）/ 当日 −3% 跌幅离场（看昨收）/ 当日 +6% 涨幅离场（看昨收）/ 破 MA20 离场 / 14:55 破 MA10 离场 / `max_hold_days: 0`（不启用到期强平）。
>
> **当日两条线当前 `day_exit_mode: shadow`**：止损/止盈锚定买入价、当日两条线锚定昨收，双锚点会把每笔仓位真实止损宽度随机化（约 −1%~−6.7%），且在「买入价高出昨收 6%」时当日涨幅线变成必亏出场器。故 shadow 模式只把「若执行会在何价卖出」记到 `observability/day_line_shadow.jsonl`，两周后 A/B 判定（2026-11-19 审计补丁）。

**为什么 `sizing_mode` 回 `fixed_amount`**：P0-4（2026-11-30）将 `risk_budget` 改回 `fixed_amount`——出场阶梯与宽度不变，仅股数口径回固定金额，保证战法横向可比。`verify_system.py` P0-16 会就此打 WARN（期望 risk_budget），属**设计内的有意选择**，不是故障。

### 14.4 数据表与归因

- **六张表**（V33.0 口径；早期 V32 只有四张）：`paper_account`（单例账户 cash/status/trading_day_index）、`paper_position`（未平仓，含持仓行自己的 `exit_mode` 与进场版本戳）、`paper_order`（append-only，含 SKIP 流水，`client_order_id = PAPER_MAIN|代码|BUY|YYYYMMDD|序号` 唯一索引幂等）、`paper_equity_daily`（日净值）、`paper_pending_signal`（P5 待执行队列）、`paper_capital_event`（资金事件唯一 flow，TWR 由此重算）。
- **版本戳隔离**：仓位/订单/净值行都盖 `rule_version`；卖出流水继承「仓位进场版本戳」，永远留在旧版本桶（对照组），不因卖出发生在新版本期而被混记进主组。
- **战法排行榜**：signal_count = 已平仓 + 持仓；win_rate 仅平仓样本；pnl 全含费用；同票多战法命中则样本重叠、盈亏**不可相加**；closed_count <10 标「样本不足」。
- **缺口回填**：daemon 停机错过 15:05 结算时，早晨（08:40）与结算前自动 `backfill_equity_gap()` 按历史收盘补写缺口净值，保证净值曲线不断链。
- **归因**：`attribution.py`（Trade 级）+ `postmarket_attribution.py`（盘后按战法/按版本聚合）；归因报表**按 rule_version 分表**，不跨版本合并。

### 14.5 风控四闸 + 诚实报告 + 放行门禁

**组合风控四闸**（2026-11-27 新增，此前 60 只满仓却无行业上限、无熔断）：

| 闸 | 配置 | 行为 |
| --- | --- | --- |
| 行业集中度 | `max_per_sector: 3` | 同行业第 4 只起禁新开（60 只全在一个板块 = 一个仓位，不是分散） |
| 组合热度 | `portfolio_risk_pct: 6.0` | 全部持仓同时在险金额 / 净值超 6% 时约束新开（U13 nominal 后退化为统计指标，实际绑定的是只数） |
| 票源统一 | `paper_source_unify_mode: enforce` | 只买官方信号（见 14.2） |
| 日亏损熔断 | `cb_daily_loss_pct: -2.5` / `cb_warn_pct: -2.0` / `cb_intraday_full_exit_pct: -3.5` / `cb_consecutive_losses: 3` / `cb_cooldown_days: 2` | −2.5% 一级降级（指数实时不可得时以绝对值兜底 `mode=absolute_degraded`）；−2.0% 黄灯仅告警展示；−3.5% 盘中全清（`BREAKER_EXIT`，14:55 后触发挂次日）；连亏 3 笔禁新开；熔断后冷却 2 日（落 `cb_state.json`，期满恢复且连亏计数从触发日之后重算，防「禁开→无交易→连亏恒≥3」自锁） |

**影子闸（先 shadow 后 enforce，尚未执行拦截）**：`regime_gate_mode: shadow`（大盘 regime 禁新开，写 `risk_gate_shadow.jsonl`，`regime_block_sentiment: ["冰点"]`、`regime_block_primary: ["退潮防守"]`）；`regime_brake: { mode: shadow, half_at: 0.60, block_at: 0.75 }`（市场收缩度 ≥0.6 建议减半 / ≥0.75 建议禁新开，写 `regime_brake_shadow.jsonl`）。

**止血阀（U8，`project_governance.stop_valve`）**：滚动 60 日窗口 + 70 日确认窗同向时，「悲观均值 < −0.3% 或 PF < 1.0」→ 暂停新开 + 告警一次；两窗均值转正且 PF>1 后自动解除。

**项目停机灯（U11，`project_governance`）**：纸面净值峰值回撤达 `tuition_mdd_pct: 12.0` → `project_stop.json` 标灰 + 企微告警一次，**归档后不重启（人工执行）**；反证截止日 `reversal_review_date: 2027-01-25` 到期置 `reversal_review_due`，按 `docs/VERDICT_TEMPLATE_U18_20261201.md` 预注册判据判卷。

**诚实报告**（`core/paper_trading/honest_report.py`）：按**悲观口径**计算每笔期望（= 乐观口径 + 出场轮询滞后滑点 **0.5%**——30 秒采样止损本就比阈值价差，这笔滑点必须计入）。2026-11-13 首份：167 笔 / 胜率 18.0% / 期望 −2.01%/笔 / 盈利因子 0.31（悲观口径 −2.43%/笔 / 0.26）。

**放行门禁**（`core/go_live_gate.py`，allowed=true 需**全部**满足）：

| # | 条件 | 阈值 |
| --- | --- | --- |
| 1 | 已平仓样本量 | ≥ 60 笔（`MIN_TRADES`） |
| 2 | 独立样本（不同信号日） | ≥ 20 个交易日（`MIN_INDEPENDENT_DAYS`）——167 笔落在 15 天里本质是「1 个样本」 |
| 3 | 悲观口径期望 | > 0 |
| 4 | 悲观口径盈利因子 | ≥ 1.2（`MIN_PROFIT_FACTOR`） |
| 5 | 期望 95% 置信下限（z=1.645） | > 0 |
| 6 | 无「样本充足且期望显著为负」的未清理红牌 | — |

- **红牌规则**：单战法 样本 ≥20 笔（`RED_CARD_MIN_TRADES`）且期望 ≤ −1.0%/笔（`RED_CARD_MAX_EXPECTANCY`）→ 停用并标注；
- **落盘**：`data/runtime/state/go_live_gate.json`；结论翻转推企微；有效期 3 天（`is_live_allowed`）；
- **断言 API**：任何「要动真钱」的执行器必须 `assert_live_allowed()`，不通过抛 `PermissionError`（故意做成异常——「忘了判断返回值」是下单路径上最危险的 bug）；
- 评估异常 / 报告不可用 → **fail-closed**（一律按不放行处理）。

### 14.6 开关与运维

```yaml
paper_trading:
  enabled: true     # 改 false 并重启 daemon 即停止自动买卖
```

- 与主库同库，遵守单写者约束；所有 daemon 挂钩点 try/except 全吞，模拟盘异常不会打断扫描与推送。
- 重置实验：`python tools\reset_paper_experiment.py`（清空账户与流水，重新 100 日）。
- 回退出场规则：`paper_trading.exit_mode: legacy`（一行，重启生效）+ **bump `rule_version`**（归因分表，不跨版本合并）。
- 回归测试：`python tools\_test_paper_trading.py`（隔离临时 DuckDB，覆盖 t1~t18 多工况断言，不碰主库；含 T5b/T5c/T5d/T5e 出场与破均线卖出规则）。

#### 14.6.1 增资 / 调整账户资金的标准流程

**注意**：账户初始化（`ensure_account`）只在 `paper_account` 行不存在时生效——**改 `config.yaml` 的 `initial_capital` 不会给存量账户加钱**。中途加资必须按下面四步操作（DuckDB 单写者，先停 daemon）：

```powershell
# ① 写"人停"标记：维护窗口内看门狗不会把 daemon 拉起来
'{"reason":"capital_topup"}' | Out-File data\runtime\state\user_manual_stop.json -Encoding utf8
# ② 停掉守护进程树（等价于关掉 start_daemon 窗口；窗口 PID 可在任务管理器看）
taskkill /T /F /PID <start_daemon_24x7.bat 窗口对应的 PID>
# ③ 加资：cash 加增量；initial_capital / start_cash 同步为新基线
#    <DELTA> = 本次增量，<NEW_BASE> = 加资后新基线（如增量 20 万、新基线 320 万则填 200000 / 3200000）
#    执行前先 SELECT 当前值核对：SELECT cash, initial_capital, start_cash FROM paper_account WHERE account_id='PAPER_MAIN'
python -c "import duckdb;c=duckdb.connect(r'data\quant_data.duckdb');c.execute('UPDATE paper_account SET cash=cash+<DELTA>, initial_capital=<NEW_BASE>, start_cash=<NEW_BASE>, updated_at=CURRENT_TIMESTAMP WHERE account_id=''PAPER_MAIN''');c.close()"
# ④ 删标记并手动重启（手动路径自带完整体检 gate）
Remove-Item data\runtime\state\user_manual_stop.json; .\start_daemon_24x7.bat
```

- 同步改 `config.yaml`：`paper_trading.initial_capital` 改为同一 `NEW_BASE`，保证日后重建账户口径一致；
- **口径提醒**：`initial_capital` / `start_cash` 是净值曲线基线，中途调整会让「累计收益率」从新基线起算；**逐笔盈亏、战法归因、已有 `paper_equity_daily` 历史行不受影响**（不重算）。TWR（`paper_capital_event` 唯一 flow）会排除资金事件影响，`paper_capital_event` 表也应补一条资金事件记录；
- 单票槽位口径已改为 **U2 净值 clamp**：`clamp(1.67% × 当日在册净值, 4 万, 6 万)`（`fixed_amount_nav_clamp: true`），因此加资会**同时抬高单票槽位**（净值越大槽位越大，封顶 6 万）——这是 2026-12-01 之后的新行为，与旧版「固定 5 万不随加资变化」不同；
- 2026-11-18 实操记录：100 万 → 300 万（cash 87,151.56 → 2,087,151.56，day=11 持仓与流水原样保留）。

---

## 第十五章 守护进程与每日调度

### 15.1 全日调度表（北京时间）

| 时点 | 任务 | 说明 |
| --- | --- | --- |
| 07:00 | 每日系统体检摘要 | 汇总体检结论推送 |
| 08:00 | 每日 DB 体检落盘 | 为早盘编排提供数据基础 |
| 08:40 | 模拟盘初始化 | 建表 + 账户 + 净值缺口回填（09:26 前表必就位） |
| 08:41 | 模拟盘持仓监控线程看护 | 线程存活检查 |
| 08:50 | 早盘编排入口 | 清企微防刷缓存 → 早盘补位链（同步 / 条件性补 P1） |
| 09:05 | 战法榜早盘推送 | — |
| 09:18 | 早盘合并简报 | 企微一条 Markdown（独立线程，预检） |
| 09:20（每周一） | 每周心跳 | 每周 1 条，证明系统活着 |
| 09:26 | **P2 竞价突袭扫描** | 独立结算钩子推进到点队列（**P6 次日 09:26–10:29 首批执行**）；P2 正式行仍按既有窗口执行 |
| 09:30 / 10:30 / 13:30 / 14:30 | HiThink 盘中轮询 | 4 时点特色数据 |
| 09:35 | P5 早盘验证快照 | 昨日名单次日形态验证；**通过后 P5 队列在 09:35–10:29 买入**（验证缺失 09:45 兜底，拒绝丢弃） |
| 交易时段每 150 秒 | **P3 盘中扫描** | 14:31 起降频让路 P4；**09:30–09:45 有单只延迟机制**（见下表注） |
| 分时快照六槽 | 盘中快照 | 14:39 为 slot1440（错峰防撞车） |
| 14:31 / 36 / 41 / 46 / 51 | **P4 盘尾五拍** | 每拍等锁 900s；重仓核心窗 14:40~14:55 |
| 15:05 | 模拟盘收盘结算 | 写日净值 + 推进实验进度 |
| 18:30 | 信号 T+N 回填 | 依赖它出诚实报告/战法榜 |
| 18:45 | 战法效果榜推送 | — |
| 19:45 | **晚间日线增量同步** | `sync_recent_days` + 补洞 + 防假成功守卫；已最新则跳过 |
| 19:46 | 晚间 HiThink 特色同步 | — |
| 19:55 | **P1 全量重建** | 依赖 19:45 同步成功；P1 高分池推送（`p1_high_pool` 阈值 60.0） |
| 20:05 | **P5 盘后扫描** | 依赖当日同步 + P1 落盘；名单入模拟盘待执行队列（次日 09:35 验证后买入） |
| 20:06 | P6 中线池产物生成 | 只读产物；含「回踩可入场 / 待回踩」状态 |
| 20:10 | P6 中线池喂入模拟盘 | 只把已触发回踩的候选入队；次日 09:26–10:29 买入 |
| 20:12 | P6 长线池产物生成 | 4 个低换手子池（P6L-01~04） |
| 20:15 | P6 长线池喂入模拟盘 | 次日 09:26–10:29 开盘窗口买入 |
| 20:30 | 晚间安全压缩 | 看门狗静默窗 20:25~21:20 避让 |
| 每 30 分钟 | WAL checkpoint | 防 7×24 运行后 .wal 膨胀 |
| 03:00 | 全量 VACUUM | 守护进程内零侵入维护 |

> **补跑机制**：错过整分时点会在窗口内自动补跑（日志特征：「tick 1803s 超限 600s 不在窗口 xxxx，补跑」「启动补跑」）；**非交易日自动跳过**；交易窗口（09:00~15:30）内不执行库维护类任务。
>
> **P3 开盘延迟（U14，`p3_delay_mode: enforce`）**：09:30–09:45 的 P3 信号只登记不买入，09:46 以 09:45 锚价刷新重放（09:30 反事实价落 `observability/p3_delay_*.jsonl`）；重放后仍按分池时间窗先入队，**P3 到 10:30–14:29 才执行买入**。09:25 集合竞价路径不受影响；P5 已改为次日 09:35 验证后买入（最晚 10:29）。

### 15.2 守护资源档（`server.daemon_profile: standard`）

| 项 | 值 |
| --- | --- |
| P3 节奏 | 每 150 秒一拍 |
| P4 节奏 | 固定 14:31/36/41/46/51 |
| 异步队列 | 每 10 秒轮询 `process_one_pending_scan_job` |
| 唤醒锁 | daemon 运行期间持有（阻止空闲睡眠；屏幕可熄灭，合盖行为由电源方案决定） |

### 15.3 死亡监测（deadman）

- daemon 每 5 分钟写一行心跳（`data/runtime/observability/daemon_heartbeat.jsonl`）。
- 启动时检查上次心跳：间隔 <120 分钟 → 正常重启；≥120 分钟 → `[deadman] 检测到守护进程中断` WARNING（并记录中断时长），不阻塞启动。
- 心跳文件与 `daemon.lock` sentinel（含 pid/started_at）共同构成看门狗探活依据（第十六章）。

### 15.4 停机恢复

- **sentinel 自动清理**：启动时发现陈旧 `daemon.lock`（pid 不存在）自动清理（日志 `[orchestrator] 已清理陈旧 sentinel ...`）。
- **流水线标记滞后**：停机错过晚间链后，P0-10/P0-11/P0-12 会 WARN/BLOCKED；数据层面可能已被早盘补位补齐，但**晚间标记只认晚间链**——受控方案是 `--skip-verify` 拉起 daemon，让当晚晚间链自愈（17.4 有详细规则）。
- UI/daemon 切换后残留锁、双开风险，均被 `process_orchestrator` sentinel 检查兜住（双开会提示「已在运行（pid X），拒绝启动」）。

---

## 第十六章 24×7 自愈运维（看门狗 / 自启 / 停止契约）

### 16.1 三层防护

| 层 | 组件 | 能力 |
| --- | --- | --- |
| 窗口内 | `start_daemon_24x7.bat` while 循环 | python 子进程退出（非手动停止）→ 30 秒后自动重启；**窗口被关则一起死** |
| 窗口外 | `QuantDaemon_Watchdog` 计划任务（每 10 分钟） | 心跳探活 → 企微告警 + 自动拉起（产生新控制台窗口） |
| 重启后 | `QuantDaemon_AutoStart` 计划任务 | 交互式登录后 1 分钟自动拉起 `--unattended`（单实例锁防双开） |

### 16.2 看门狗判定状态机（`tools/daemon_watchdog.py`）

| 常量 | 值 | 含义 |
| --- | --- | --- |
| 心跳间隔 | 5 分钟 | daemon 侧写入节奏 |
| `STALE_HEARTBEAT_MIN` | 20 | 心跳停 >20 分钟 → stale（先观察，按 dead 预案） |
| `HUNG_HEARTBEAT_MIN` | 40 | 进程活着但心跳停 >40 分钟 → hung（卡死告警；VACUUM 可能合法阻塞 20+ 分钟，故阈值宽） |
| `STARTUP_GRACE_MIN` | 15 | 启动宽限：刚启动 15 分钟内首拍心跳未落盘判 `starting`（不告警不拉起，防假 hung） |
| `ALERT_COOLDOWN_MIN` | 60 | 同类告警 60 分钟冷却（防刷屏） |
| `RESTART_COOLDOWN_MIN` | 20 | 自动拉起 20 分钟冷却（拉起失败不连弹窗口） |
| 静默窗 | 20:25~21:20 | 避让 20:30 数据库安全压缩；`maintenance_mode` 期间同样静默 |

**安全边界**：看门狗绝不打开 DuckDB（只读心跳文件 + sentinel JSON + 文件 mtime），绝不 kill 进程（`--kill-hung` 显式开启才会先杀再拉），拉起走 `start_daemon_24x7.bat`（自带 verify + UI 互斥检查），不绕过任何安全闸门。

### 16.3 停止契约（Ctrl+C = 人停我停）

- **Ctrl+C**：daemon 捕获取消 → 写 `data/runtime/state/user_manual_stop.json` 标记 → 看门狗与 `--unattended` 启动路径全部「人停我停」：**不告警、不拉起**；
- **恢复**：人工双击 `start_daemon_24x7.bat`（非 unattended）自动清除标记并恢复自愈；
- **其它死法**（进程崩溃/窗口被关/断电重启）→ 无停止标记 → 看门狗 ≤10 分钟发现、冷却允许时自动拉起；重启电脑 → 登录后 1 分钟自启任务拉起。

### 16.4 管理命令

```powershell
# 安装 / 卸载两个计划任务（幂等，无需管理员）
powershell -ExecutionPolicy Bypass -File tools\install_daemon_autostart.ps1
powershell -ExecutionPolicy Bypass -File tools\install_daemon_autostart.ps1 -Uninstall

# 只读诊断（不告警不拉起）
python tools\daemon_watchdog.py --status

# 立即执行一次完整看门狗（可能告警/拉起）
python tools\daemon_watchdog.py

# 纯逻辑自检
python tools\daemon_watchdog.py --self-test
```

> 任务为「交互式登录」型（AtLogOn，无需管理员）：**只要机器处于登录状态即可自愈**；若重启后无人登录，任何任务都无法运行（笔记本常驻登录挂机即符合设计假设）。

### 16.5 常见事故剧本

| 事故 | 表现 | 处置 |
| --- | --- | --- |
| 晚间链被停机错过 | 次日 P0-11/P0-12 WARN→BLOCKED | `--skip-verify` 拉起，当晚链自愈（17.4） |
| 看门狗反复拉起失败 | `daemon_watchdog.log` 连续 restart_failed | 查 `sniper.log` 末尾报错、DuckDB 锁、verify 是否 FAIL |
| 疑似卡死 | hung 告警 | 先观察 40 分钟阈值是否误报（VACUUM 期合法），再 `--kill-hung` 手动清场 |
| 想彻底停掉过夜 | Ctrl+C | 停止标记生效，看门狗/自启都不打扰 |

---

## 第十七章 健康门禁体系（启动体检 / 巡检 / 全量体检）

### 17.1 三层体检

| 工具 | 场景 | 口径 |
| --- | --- | --- |
| `verify_system.py` | daemon 启动前（bat 强制） | **16 项 P0**（V33.0 起，含 P0-16 出场阶梯 v3 就绪度）+ 2 项 P1；0 FAIL 才放行；WARN 汇总为 READY-WARN |
| `tools/system_health.py` | 运行中随时巡检 | OK/WARN/FAIL 速览；daemon 运行时读库项降级 WARN |
| `full_health_check.bat` | 停机窗口全量体检 | 目标 0 FAIL（daemon 必须先停） |

### 17.2 verify_system.py 检查项明细

| 编号 | 检查项 | 判定要点 |
| --- | --- | --- |
| P0-1 | Python 版本 | ≥3.10（实测 3.11.9） |
| P0-2 | 关键依赖包 | streamlit ≥1.28 / pandas ≥2.0 / numpy ≥1.24 / duckdb ≥0.9 / yaml ≥6 / tushare ≥1.2.89 / schedule / requests ≥2.28 / aiohttp ≥3.9 |
| P0-3 | APP_VERSION | V32.0（待随版本号 bump 同步至 V33.0；以 `constants.py` 实值为准） |
| P0-4 | config.yaml | 解析成功；Tushare token 已配置；**P1 选股闸 ≥120 亿**；strategy_scores 28 条；novice_guard 禁用行业 38 条 |
| P0-5 | 核心模块导入 | 30+ 核心符号可导入（扫描引擎/战法/过滤器/风控/通知/数据层/UI 面板） |
| P0-6 | DuckDB 主库 | 输出总表数（V32 口径 52 张，以实测输出为准）；校验 9 张关键表存在 + 关键表行数（`daily_data` ≥1 万、`index_daily` ≥100、`signal_log` ≥1）+ 字段分布（total_mv/circ_mv/adj_factor/close/vol 非 NULL 且无 0 值） |
| P0-7 | 限流器 | TushareRateLimiter 常规 400/分 + 特色 250/分；HiThink 已启用 |
| P0-8 | 企微 Webhook | 主 + 备均已配置 |
| P0-9 | 时区锚定 | Asia/Shanghai，偏差 ≤5 秒 |
| P0-10 | 数据新鲜度（硬门禁） | `daily_data` 最新交易日 ≥ 应到交易日；盘后口径 `is_eod=True` 时「盘后仍缺」= BLOCKED |
| P0-11 | 流水线状态（硬门禁） | 四个 `last_*_ok_bj_date`（行情同步 / P1 重建 / P5 盘后 / **晚间 HiThink 特色同步**）≥ 应到下限 |
| P0-12 | 大盘估值温度 | `dim_index_valuation` 最新日覆盖 6 核心指数、pe/pb/3 年分位无空值 |
| P0-13 | 推送调用契约 | 全部生产 `push_markdown_async` 调用点与网关签名一致（单参 content） |
| P0-14 | 信号落库闭环 | 最近交易日 P5 选中数 与 `signal_log` 当日 P5 落库条数闭环 |
| P0-15 | 市值入库底线 | 库内全部行 ≥120 亿（total_mv 最小值检查） |
| P0-16 | 出场阶梯 v3 就绪度（V33.0 新增，只产生 WARN 不产生 FAIL） | 口径自洽（`exit_mode=atr` 时 `sizing_mode≠risk_budget` 仅 WARN——当前已按 P0-4 有意回 `fixed_amount`）；ATR 历史覆盖率 ≥80%；行业映射非空（只查空、不查时效） |
| P1-AI | API Key | DeepSeek + HiThink Key 已配置 |
| P1-锁 | Daemon 单例锁 | sentinel 存在且 pid 存活；陈旧 sentinel 仅 WARN（启动时自动清理） |

### 17.3 结论口径

- **READY**（0 FAIL 0 WARN）→ 自动/无人值守可启动；
- **READY-WARN**（0 FAIL 有 WARN）→ 可观察启动；自动巡航/实盘推送需人工确认警告项；
- **BLOCKED**（≥1 FAIL）→ 拒绝启动（exit 1）；手工强制需 `--skip-verify`。

### 17.4 `--skip-verify` 的合法使用边界

- **只用于「晚间链被停机错过、数据本身可自愈」的数据滞后场景**：晚间标记（P0-11）与估值标记（P0-12）停在上一交易日，当晚 19:45/19:55/20:05 晚间链会自愈；
- **对本机 `--unattended`（自启/看门狗拉起）无效**——自动路径永远走完整体检；
- 若 FAIL 项不是数据滞后（如表缺失/依赖损坏/token 失效），`--skip-verify` 只会掩盖故障，**禁止使用**。

---

## 第十八章 UI 使用说明

> 本章口径：2026-12-01 按 `ui/app.py`、`ui/ui_sidebar.py`、`ui/pages/1~3`、`ui/strategy_lab.py` 的**实际代码**整理，与白皮书 §11.4 同源。所有页面均为**只读渲染**（不写库、不做重计算）；重计算在 daemon 侧完成后落 JSON 快照，UI 只读快照。

### 18.1 盯盘大屏：主屏布局（`start_server.bat` → `ui/app.py`，自上而下 14 区块）

| # | 区块 | 内容 | 数据来源 |
| --- | --- | --- | --- |
| 1 | 双轨 Regime 雷达 | 主 Regime（战略方向 + 纪律防线建议）/ 副 Regime（情绪前瞻 + 前线观察）两卡 + 策略指南。主状态定仓位大方向，副状态作战术提示 | 扫盘时实时判定（`regime_analyzer`） |
| 2 | 顶部仪表盘 | **六卡**：上证指数 / 创业板指 / **纳指**（纳指期货 23h 实时·纳指综合现货）/ **日韩**（日经225·KOSPI）/ **黄金**（COMEX 金·沪金9999）/「底仓锁定数量 (P1)」。外盘卡带市场状态徽标（● 交易中 / ○ 休市·昨收）；其下为 **隔夜→今日 A 股情绪联动条**（纳指期货 ±1.5% 阈值 → 外围偏暖/偏冷/平稳，仅提示，不参与选股与风控） | A 股：腾讯实时 → 失败回退 DuckDB 日线；外盘：`data/global_market_quotes.py`（**Yahoo 主源（NQ=F/^IXIC）+ 腾讯 usIXIC 现货备源 + 东方财富现货兜底**，逐源降级，60 秒 session 缓存，全失败时卡片显示「行情不可达」不阻塞页面）；美股只用纳指：CME NQ 期货近 23 小时交易（A 股盘中即实时盘前方向）、综合现货白天为最近收盘；2026-12-08 全球摸排：Yahoo/腾讯可用、Nasdaq 官方 API 403、Stooq 无符号；P1 走旧日缓存时标注「↩︎ 日期 缓存」 |
| 3 | 数据健康徽章 | 🟢 数据可信 / 🟡 需关注 / 🔴 数据不可信 + 最新交易日(T-N) / 跟踪域覆盖 / daemon 日志时延 / 信号样本 | `ui/data_health_badge.py`（10 分钟缓存，异常降级为一句黄条，不阻塞） |
| 4 | 扫描按钮区 | 两行六钮：`P1底仓池`（红色主钮）· `♻️ 刷新大盘` · `2档竞价池`；`3档盘中池` · `4档盘尾池` · `5档·盘后池` | 按钮在 UI 进程内同步执行对应池扫描（互斥锁防并发重入，带进度条与日志流） |
| 5 | 扫描漏斗卡 | 14 列双轮对比：左 7 列本轮（最近一次按钮扫描）、右 7 列上轮；列 = 战区 / 候选 / 战法核对 / 门禁通过 / 命中战法 / 入池 / 入池率 | 扫描返回的 `funnel` + session 上轮快照（刷新页面即清空） |
| 6 | 阵亡基因追溯 | 搜索代码/简称：入选则展示分项平滑打分拆解；未入选给出降级诊断 + 分项明细；查无记录提示三种可能原因 | session 内扫描缓存（P0 模式用 `p0_rejected_cache`） |
| 7 | 大盘指数熔断（防空洞） | 手动刷新实时拉指数判定熔断；`enforce_block_p4=true` 时在 P4 扫描前拦截 | 与漏斗卡内熔断提醒可并存（实时拉数 vs 最近扫描快照） |
| 8 | 五池网格 | 上层 3 列：⭐1档·底仓（至少 20 行）/ 🔥2档·竞价 / 🌊3档·盘中；下层 2 列：🕒4档·盘尾 / 👑5档·盘后 | 统一 18 列序（代码/名称/涨幅/现价/综合分/板块趋势/建议最低分/风险标签/操盘提示/缩量说明/战法/量能爆能/量比/真换手/行业/股性/建议仓位/纪律防线）；每池可展开「周线 buff 明细」 |
| 9 | 高危警报舱 | 左「绝对禁买区（防诱多拦截）」、右「无条件斩仓区（底仓破位）」红框警示 | `core/danger_signal_utils.py` + 黑名单 |
| 10 | 交易铁律卡 | P4 先手 / P5 验真 / P5 现原形三条纪律提示 | 静态文案（硬规则在风控与模拟盘中真正执行） |
| 11 | 阵亡将士诊断舱 | 全量拦截明细表 + 死因分层概览（L0/L1/L2/L3/D 计数）+ 死因大数据透视（占比表 + 柱状图） | `p1_death_cause_registry` 落库数据 |
| 12 | 战法胜率与权重反馈 | 只读面板：按战法 T+N 聚合 + 权重推荐 | daemon 18:30 汇总的 `strategy_effectiveness_ui_snapshot.json` |
| 13 | 后勤工具箱 | ① 五池一键导出 TXT（落盘 `xuanguchi/<日期>/<时间>/`）② 沙盘推演（仅前 30 只底仓跑 👑终极共振 回测） | `run_batch_backtest`（与实盘同源参数） |
| 14 | 洗盘结果日报 | 当日入池数 / 最高分 / 头号拦截占比与环比 + 最近 5 个记录日的微趋势 | 晚间链落盘的 wash metrics JSON |

### 18.2 盯盘大屏：侧栏布局（自上而下 9 段）

| # | 区块 | 内容 |
| --- | --- | --- |
| 1 | 🎛️ 系统总控中心 | 三个跨进程开关（写 `master_control.json`，与 daemon 共用，改完即生效、无需重启）：🔔 企微实盘推送总闸 / 🤖 24H 全自动巡航 / 🌟 推送 P1 高分池（开关文案 ≥75 分；推送链路实际口径 ≥60 入榜、≥85 主榜，见白皮书 §11.1）/ 磁盘刷新 + 文件修改时间 |
| 2 | ⚙️ 风控模式 | `⚠️ 仅界面预警（不拦出票）` 开关：开 = 红线只打标，关 = 触线硬否决；写入 `config.yaml → risk_control.ui_alert_only`，下一轮扫描生效 |
| 3 | 📡 系统状态探针 | 一句话说明：盘中 P2–P5 扫描同步执行，定时快照与异步队列归 daemon |
| 4 | 🔭 池子视图 | 「仅看主池 / 主池+观察池」切换 + 今日连续无主池信号天数（1档底仓 / 扫描主池分开计） |
| 5 | 💾 数据底座 | expander：数据库健康评级卡 + 同步健康度；① 数据健康检查（缺失查询 / 接口探针 / 申万板块趋势诊断：只读诊断 + 同步诊断 dry-run 预览→二次确认）；② 数据同步（轻量补缺，撞锁自动「让路」daemon、最多 3 次重试）；③ 数据维护（仅压缩 / 停Daemon→压缩→重启 / 🚨 一键强制数据库维护）；维护模式期间本节禁用 |
| 6 | 🛡️ 机构实盘中控舱 | 本地数据基准日 + 数据库快照卡（体积/条数/标的数/健康评级）+ 同步健康度（含备份状况） |
| 7 | 🎯 P1 战略底仓模式 | 模式单选：`🔴 P1底仓池` / `⭐ 直通车: 专属自选`（P0 模式显示 TXT 上传器，导入 `data/p0_custom.txt`）；显示 P5 次日早盘已验证/剔除计数 |
| 8 | 📡 实时板块雷达 | 刷新按钮 + 领涨板块 Top 8 / 领跌板块 Bottom 8（各前三加 👑 / 💀 标记） |
| 9 | ⚠️ 机构实盘铁纪律 | 五条硬纪律提示（仓位护栏 / 止损铁律 / 情绪过滤 / 确认机制 / 严禁追高） |

### 18.3 一级页面（Streamlit multipage，左侧导航切页）

| 页面 | 布局与口径 |
| --- | --- |
| `pages/1_模拟盘.py` | daemon 在跑则整页 `st.stop()`（DuckDB 单写者保护）。自上而下：账户总览卡（总资产/现金/市值/盈亏/费用/实验进度）→ 📦 当前持仓（距止损/止盈%、持有天数）→ 🧾 已平仓记录 → 🏆 战法排行榜（按净收益率）→ 📈 日净值表 + 净值曲线 → 💰 费用汇总（A 股实际口径） |
| `pages/2_题材热度.py` | 数据源 `fact_limit_theme`（KPL 涨停原因归类），只读、不参与选股。自上而下：统计窗口滑条（5/10/15/20/30 交易日，默认 10）→ 四指标卡（数据截至/当日涨停家数/昨日→今日晋级率/窗口长度）→ 每日涨停家数柱状图 → 题材排行表（当日家数/窗口累计/活跃天数/最近上榜/今日代表个股）→ 累计热度 Top 10 → 口径说明；缓存 10 分钟；daemon 在跑则整页中止 |
| `pages/3_情绪温度计.py` | H1 Shadow 只读看板：门槛滑条（10/20/30 交易日，默认 20）→ 情绪状态时间线 → 分状态信号质量（信号数/胜率/均收益/均超额）→ 吻合度三口径（Pearson / 多空质量差 / 命中率）；样本不足标注「仅预览，不作为接线依据」；daemon 在跑时信号质量侧自动降级、情绪时间线照常 |

### 18.4 策略实验室（`streamlit run run_lab.py`）

- 独立 Streamlit 进程，与盯盘大屏隔离（大屏 rerun 太重，实验室需要快速迭代）。
- 布局（自上而下）：📘 与系统对齐说明 → 🔭 缩量观察池放宽（三键）→ 池选择（P1–P5）+ P1 档位（Profile）→ 参数滑块组（中文别名 ⇄ 拼音键 ⇄ YAML 双向转换）→ 📊 智能参数平原扫描（防过拟合雷达）→ 立即测试 → 💾 存档 + 📜 历史加载。
- 红线：任何覆写只进 `session_state`（`strategy_lab_overrides` / `lab_opr_overrides`），**不修改磁盘 `config.yaml`**；实验结束按「加载参数 / 重启实验室」复位。

---

## 第十九章 运维工具、备份与换机

### 19.1 常用工具速查（`tools/`，节选）

| 工具 | 用途 |
| --- | --- |
| `system_health.py` | 运行中巡检 |
| `daemon_watchdog.py` | 外置看门狗（见第十六章） |
| `db_inspector.py` | 库体检/表结构与关键行数速查 |
| `backup_snapshot.py` | 库快照备份（不含明文凭据，配 `test_backup_snapshot_no_secrets.py` 校验） |
| `controlled_verify.py` | 受控体检（指定口径复跑 verify） |
| `weekly_db_maintenance_orchestrated.py` | 每周 VACUUM 编排（避让交易时段） |
| `replay_signal_filter.py` | 信号过滤器历史回放（切 enforce 前的必备动作） |
| `run_stop_rule_backtest.py` | 止损规则回测（与模拟盘共用 `max_hold_days` 等配置） |
| `event_study_car.py` | 事件研究（信号后 N 日收益分布） |
| `reset_paper_experiment.py` | 重置模拟盘实验 |
| `strategy_correlation_matrix.py` | 战法相关性矩阵（查重复押注） |
| `_test_paper_trading.py` / `_run_regression.py` | 模拟盘回归 / 全量回归 |
| `_test_p5_union_scan.py` | P3/P4 并扫 P5 名单回归 |

### 19.2 每周维护与换机

- **每周**：`weekly_maintenance.bat`（VACUUM 库收紧；或交给 03:00 自动 VACUUM）。
- **换机部署**：`DEPLOY_NEW_MACHINE.md` + `deploy_new_machine.bat`；要点：Python 3.11 → `pip install -r requirements.lock` → 自备 `config.yaml`（凭据）→ 重建 `data/quant_data.duckdb`（130 个交易日冷启动口径，见第五章 5.6 常量说明）→ `verify_system.py` 通过 → 安装自启/看门狗任务。
- **备份**：定期 `backup_snapshot.py`；库文件与 `data/runtime/` 不同步到任何对外通道。

---

## 第二十章 参数调优指南与不可动的硬约束

### 20.1 常见调参场景

| 想达到 | 改哪里 | 建议方向 |
| --- | --- | --- |
| 每日出票太少（主升/震荡档） | `strategies.p1.profiles.<档>.min_score` | 主升 56→52、震荡 48→45；已在用户「每日 ≥30 只」约束下标定过一轮，慎重复下调 |
| 出票太杂、胜率下降 | 同上反向 + `signal_filter` 切 enforce（先 shadow 观察 3~5 天） | 先查 `signal_filter_stats` reject 分布，L2 拦太多再用 thresholds 放宽 |
| P2 追高被埋 | `strategies.p2.auction_pct_chg_max`、`open_bias20_max_pct` | 4.5→4.0、6.0→5.0 收紧 |
| P3 盘中误报多 | `strategies.p3.pct_hard_cap_pct`、`strict_mode.p3_intraday_vr` | 收紧涨幅带上限或抬量比闸 |
| P4 尾盘信号过少 | `strategies.p4.tail_golden_start_min`（875→870）、`p4_min_score_for_entry` | 谨慎：14:30 前出的信号质量差，不建议大幅提前 |
| P5 名单太长 | `winner_floor`（80→82）、`global_bias_high`（12→10） | 收紧 winner 或乖离 |
| 模拟盘规则实验 | `paper_trading.*` | 阈值改动会重置可比性，建议跑完 100 日 cohort 再改 |
| 过滤/告警噪音 | `daemon_alert_silence.silence_keywords` | 已静默 7 类已知噪音（限流/降级/去重等），新增前确认无害 |

### 20.2 改动流程（必须遵守）

1. 改 `config.yaml`（唯一事实源）→ 2. `python verify_system.py`（P0-4 会校验关键闸）→ 3. 跑相关回归（`tools/_run_regression.py` 或对应模块 `_test_*.py`）→ 4. 观察至少 3 个交易日的日志/效果榜再定论 → 5. 记录到 CHANGELOG。

### 20.3 不可动的硬约束（改了就破坏系统底线）

- **120 亿双闸**（取数 `DATA_FETCH_MIN_TOTAL_MV_WAN` / 选股 `STRATEGY_MIN_CIRC_MV_WAN`）与 P0-15 入库底线——用户硬约束；
- **DuckDB 单写者**（UI 与 daemon 不双开、看门狗不连库、体检读库项允许降级 WARN）；
- **时区锚定 Asia/Shanghai**（P0-9）；
- **诚实报告悲观口径**（+0.5% 出场滑点必须计入；不许用乐观口径对外报数）；
- **放行门禁 fail-closed**（报告不可用/异常 → 一律不放行）；
- **防假成功守卫**（同步报成功但库内查不到 → 拒绝写标记，不许改宽）。

---

## 第二十一章 常见问题（FAQ）

1. **体检时数据库相关项 FAIL？** —— 多半是 daemon 正在运行、独占 DuckDB（单写者设计）。停机窗口跑 `full_health_check.bat` 即可完整校验。
2. **开机/停机一晚后启动被门禁拦住（P0-10/P0-11/P0-12 FAIL）？** —— 典型是机器关机错过晚间链，晚间状态标记与估值停在上一交易日。若数据可被晚间链自愈，用 `start_daemon_24x7.bat --skip-verify` 受控拉起（对 `--unattended` 自动启动无效），次日体检恢复通过。
3. **UI 打不开 / 提示互斥？** —— 检查 daemon 是否在跑（`data/runtime/state/daemon.lock` sentinel）；按需停其一（Ctrl+C 有停止契约，见 16.3）。
4. **守护进程昨晚自己死了，早上没信号？** —— 先看 `data/runtime/daemon_watchdog.log` 有没有告警/拉起记录；如果没有，说明自启/看门狗计划任务未安装或失效 → 重新安装（16.4）。
5. **Ctrl+C 停了之后看门狗为什么不来拉？** —— 这是「人停我停」契约（`user_manual_stop.json`）；双击 bat 手动启动后恢复自愈。
6. **推送没收到？** —— 查 `sniper.log` 推送段 → `data/push_history.json` 去重命中 → 企微 webhook 是否被防刷缓存清过（08:50 清理）→ 主备 webhook 配置。
7. **代理报错但业务正常？** —— 网络体检 `direct_only` 属预期：代理失联走直连兜底，修代理即可。
8. **模拟盘买了但排行榜没战法名？** —— 检查信号行是否带 `strategies` 标签；P5 名单次日结算的在榜口径见 14.4。
9. **如何重置模拟盘实验？** —— `python tools\reset_paper_experiment.py`。
10. **放行门禁一直是红色怎么办？** —— 它是负期望期唯一刹车：先看 `go_live_gate.json` 的 reasons 清单；红牌战法会被报表标注，等 100 日 cohort 与样本量达标后再谈放行。
11. **想彻底停几天？** —— Ctrl+C（或开 `maintenance_mode`）；恢复时双击 bat。
12. **数据里出现 <120 亿的票？** —— 不应该出现：查 `_mv_gate` / `enforce_mv_floor` 是否被改动，跑 P0-15。
13. **`trade_cal 调用失败` / 增量同步反复失败（DNS）？** —— 报错里出现 `getaddrinfo failed / NameResolutionError` 时，根因是**本机域名解析**，不是 tushare 侧。排查：先 `nslookup api.waditu.com 223.5.5.5`（能秒解析即说明默认 DNS 路径有问题）；常见元凶是某块适配器（**尤其是 VPN 虚拟网卡**）首选 DNS 被设成 `8.8.8.8` → 改用 `223.5.5.5` + `119.29.29.29` 并 `ipconfig /flushdns`。若 `LOOP_GAP` 告警与这些重试落在同一时间窗，属同一根因（重试把主循环卡住）。
14. **09:35 后没看到 P5 待执行结算日志？** —— 独立结算钩子会持续推进队列，但 P5 必须等次日 09:35 早盘二次验证通过后才买（验证未产出则 09:45 起兜底，最晚 10:29）；P6 则在次日 09:26–10:29 执行。若仍缺失：查 `paper_pending_signal` 是否有 PENDING 堆积、P5 验证文件日期/状态是否匹配、当日是否交易日、报价是否被判无效（`quote_stale_deviation_pct: 20`）。
15. **`wash_metrics_history.json` 报「拒绝访问 [WinError 5]」？** —— 原子替换 `.tmp → .json` 时目标文件被占用（杀软扫描/并发读），只影响「扫描归因快照」，不影响扫描与交易；偶发可忽略，频发再排查杀软或加锁重试。

---

## 附录 A：P3 战法旧编号 → 新编号对照

| 旧编号 | 新编号 | 名称 |
| --- | --- | --- |
| 旧 01 | P3-01 | 右侧起爆 |
| 旧 02 | P3-02 | 均线回踩低吸 |
| 旧 03 | P3-03 | 单峰跃迁 |
| 旧 04 | P3-04 | 巨头连贯发力 |
| 旧 05 | P3-05 | 平台/二次确认 |
| 旧 07 | P3-06 | 资金逆势托底 |
| 旧 08 | P3-07 | 倍量启动延续 |
| 旧 09 | P3-08 | 质量趋势底仓（V35 重新启用） |
| 旧 10 | P3-09 | 缩量分歧低吸 |
| 旧 15 | P3-10 | 均线粘合突破（B1 辅助子策略） |
| 旧 18 | P3-11 | RSI 超跌反转（观察档） |
| — | P3-12 / P3-13 | 单阳不破 / 碎步突破（V36 新增，主档） |
| — | P3-14 / P3-15 | 强势有序 / MA5贴线再确认（aux 验证档） |

> P5 侧旧编号对照（来自 go_live 自检注释）：旧 05A→P5-07（趋势结构）、旧 13C→P5-19（均线发散确认）、旧 08→P5-13（超级中军点火）。历史 `signal_log` 复盘时按此对照。

## 附录 B：config.yaml 顶层节点索引

| 节点 | 内容 |
| --- | --- |
| `tushare` / `hithink` / `deepseek_analysis` | 数据源与 AI 凭据、限流与重试 |
| `download` / `database` | 下载窗口（max_days_per_run: 150）、库文件 |
| `notification` / `notify` | 企微主/备 webhook |
| `daemon_alert_silence` | 告警静默关键词（7 类已知噪音） |
| `server` | 自动更新时间 19:05、资源档 standard |
| `scan_async` | 异步扫描（embed_worker_in_streamlit: false） |
| `p34_union` | P3/P4 并扫 P5 观察名单开关 |
| `regime` | 大盘环境阈值 |
| `backtest` | 回测持有期（hold_days: 5） |
| `strict_mode` | 各池量比闸 + 换手下限 |
| `penalty_rules` | 分数封顶/及格线/形态乘子 |
| `risk_control` | 风控层行为（ui_alert_only: true） |
| `strategy_scores` / `strategy_winrate` | 战法权重表 / 胜率表（28 项） |
| `strategies` | 五池全部参数（p1~p5 + golden_burst，数百项，见第六~十章） |
| `novice_guard` | 新手保护（当前关闭） |
| `sop_v11` | 大盘熔断（`circuit_breaker` 段）与观察池放宽 |
| `paper_trading` | 模拟盘全部规则（第十四章：出场阶梯 v3 / 组合风控四闸 / 分数带 / 规则版本戳 / 费用） |
| `project_governance` | 项目治理（U11 学费回撤止损灯 + 反证判卷日 + U8 止血阀 `stop_valve`） |
| `signal_filter` | 五层过滤器（shadow 模式 + 阈值覆盖） |

## 附录 C：运行时状态文件与日志清单

| 文件 | 写入者 | 用途 |
| --- | --- | --- |
| `data/runtime/sniper.log` | daemon（自动轮转） | 全量运行日志（脱敏） |
| `data/runtime/daemon_watchdog.log` | 看门狗 | 探活/告警/拉起记录 |
| `data/runtime/observability/daemon_heartbeat.jsonl` | daemon | 心跳（每 5 分钟，保留 2000 行） |
| `data/runtime/state/daemon.lock` | daemon | 单例 sentinel（pid/started_at） |
| `data/runtime/state/sniper_pipeline_state.json` | daemon | 流水线标记（晚间/早盘） |
| `data/runtime/state/user_manual_stop.json` | daemon（Ctrl+C） | 人停我停标记 |
| `data/runtime/state/go_live_gate.json` | 晚间链 | 放行门禁结论 |
| `data/runtime/state/master_control.json` | 人工/UI | 维护模式开关 |
| `data/runtime/state/daemon_watchdog_state.json` | 看门狗 | 冷却与最近状态 |
| `data/runtime/state/daemon_public_meta.json` | daemon | 运维说明元数据 |
| `data/runtime/state/cb_state.json` | 模拟盘风控 | 熔断冷却状态（触发→冷却期→期满恢复） |
| `data/runtime/state/project_stop.json` | 模拟盘风控 | 项目停机灯（U11 学费回撤 ≥12% 标灰） |
| `data/runtime/observability/risk_gate_shadow.jsonl` | 模拟盘风控 | 风控影子闸留痕（regime/分数带/入场分） |
| `data/runtime/observability/day_line_shadow.jsonl` | 模拟盘风控 | 当日涨跌线 shadow 留痕（双锚点 A/B 用） |
| `data/runtime/observability/regime_brake_shadow.jsonl` | 模拟盘风控 | 环境刹车影子留痕 |
| `data/runtime/observability/p3_delay_*.jsonl` | 模拟盘风控 | P3 开盘延迟（U14）反事实价日志 |
| `data/runtime/verify_reports/` | verify_system | 体检报告归档 |
| `data/push_history.json` | 推送层 | 防刷去重账本 |

## 附录 D：故障排查剧本（现象 → 根因 → 处置）

| # | 现象（日志/体检特征） | 根因 | 处置 |
| --- | --- | --- | --- |
| D1 | P0-10 `WARN`：库内最新交易日 < 应到 | 盘中口径（`盘后口径=False`）只警告；**若收盘后仍缺则转 BLOCKED** | 等 19:45 晚间链自愈；仍缺则按第 21 章第 2 条 `--skip-verify` 受控拉起，次日体检复核 |
| D2 | P0-11 流水线标记停在上一交易日 | 机器关机/停机错过晚间链 | 查 `sniper_pipeline_state.json` → 等晚间链或受控拉起（同上） |
| D3 | 09:18 `早盘合并简报：预检未通过`（P1 底仓未就绪） | 08:50 早盘补位同步失败（当日 `p1_cache` 未生成、`last_p1_ok` 非当日） | 先修网络/DNS（见 D4），晚间 P1 全量重建兜底；简报当日缺席属可接受损失 |
| D4 | `trade_cal 调用失败` / `增量同步失败`：`getaddrinfo failed`、`NameResolutionError` | **本机 DNS 解析**问题（常见：VPN 虚拟网卡把 8.8.8.8/8.8.4.4 塞进解析链） | 适配器 DNS 统一为 `223.5.5.5` + `119.29.29.29`（含 VPN 网卡）→ `ipconfig /flushdns` → `nslookup api.waditu.com 223.5.5.5` 秒解析即修复；VPN 客户端重连可能写回旧 DNS，请在其配置里改 |
| D5 | `[LOOP_GAP] 主循环中断 10~40s` | 与同步/网络重试同时间窗（DNS 超时把主循环卡住）；也可能是 schedule 同步任务阻塞 | 先按 D4 修 DNS；若与限流相关，查 TushareLimiter 计数与窗口配额 |
| D6 | `[P3] 未获取全局串行锁 _SCAN_BUSY（None），跳过本次` | 分时快照 / 其它扫描持有全局串行锁 | **设计内行为**：让路一拍，下一个 150s 节拍自动补跑；勿手动干预 |
| D7 | `wash_metrics_history.json [WinError 5] 拒绝访问` | 原子替换 `.tmp → .json` 时目标被句柄占用（杀软扫描/并发读） | 仅影响扫描归因快照，偶发可忽略；频发再排查杀软或加锁重试 |
| D8 | 重启时体检报「Daemon 锁为陈旧 sentinel（PID 已不存在）」 | 上轮进程被强杀/重启前体检，sentinel 尚未清理 | 启动时自动清理（日志 `已清理陈旧 sentinel`），属预期；零动作 |
| D9 | 守护自己停了、看门狗没拉起 | 人停契约（`user_manual_stop.json`）、静默窗口 20:25–21:20、或计划任务未安装 | 见 16.3 / 16.4；双击 bat 手动恢复 |
| D10 | 到点没收到企微推送 | 去重命中 / 08:50 防刷缓存清空 / webhook 失效 | 依次查 `push_history.json`、`sniper.log` 推送段、主备 webhook（P0-8） |
| D11 | 09:35 后没有 P5 待执行结算行 | 独立钩子持续推进队列；P5 需等 09:35 早盘二次验证通过才买（验证缺失 09:45 兜底，最晚 10:29；拒绝则丢弃），P6 次日 09:26–10:29 执行 | 查 `paper_pending_signal` 状态、P5 验证文件日期/状态、是否交易日、`quote_stale_deviation_pct`（20%）是否判报价无效 |
| D12 | `涨停上下文 注入完成: 0/N 只命中` | P1 主池与 HiThink 涨停池不重合（两套口径不同源） | 正常现象，不做处置；命中率异常低时核对 HiThink 拉取时段（09:30/10:30/13:30/14:30） |

**处置原则**：① 先分清「阻塞 / WARN」——体检结论是唯一权威分级；② 用时间锚把日志特征串起来（同一分钟内的报错通常是同一根因的连锁反应）；③ 修完必须 `verify_system.py` + 观察一个完整链路（早盘 08:50→09:26 或晚间 19:45→20:05）；④ daemon 在跑时对主库的读写诊断项一律降级处理（单写者约束）。

## 附录 E：首次部署配置清单（脱敏）

`config.yaml` 含凭据、**不入库**（`.gitignore` 已排除）；新机器 clone 后须自建。以下为必须项与对应校验点（字段结构以仓库内现行文件为模板，缺失项按第六~十五章补齐）：

| 项 | 要求 | 校验 |
| --- | --- | --- |
| `tushare.token` | 平台 token 有效 | P0-4 `Tushare token 已配置` |
| `hithink`（启用 + key） | 启停 + API Key | P0-7 / P1-AI |
| `deepseek_analysis.api_key` + model | `deepseek-v4-pro` | P1-AI |
| `notification` 主/备 webhook | 至少主 webhook 可用 | P0-8 |
| `download.max_days_per_run` | `150`（冷启动一次性拉满，见第四章） | 第四章 / 首次同步 |
| `database` | 库路径默认 `data/quant_data.duckdb` | P0-6 |
| 120 亿闸 | `STRATEGY_MIN_CIRC_MV_WAN = 1_200_000`（万元）不可改宽 | P0-4 / P0-15 |
| `strategies` / `strategy_scores` | 五池参数 + 28 条战法权重表完整 | P0-4 `strategy_scores: 28 条` |
| `paper_trading` | `enabled: true`、`initial_capital: 3000000.0`、`position_mode: fixed_amount`、`sizing_mode: fixed_amount`、`exit_mode: atr`、`max_positions: 60`、`rule_version` 已设 | 第十四章 / P0-16 |
| `server.resource_profile` | `standard`（P3 150s / P4 五拍） | 第十五章 |
| `scan_async.embed_worker_in_streamlit` | `false`（守护与 UI 互斥，避免双 worker） | 第三章 / 16.1 |
| `daemon_alert_silence` | 可选；7 类已知噪音静默 | 20.1 |

**部署顺序**：安装依赖（`_pyenv` 或 requirements）→ 首次冷启动同步（≥130 个交易日，见 4.9）→ `python verify_system.py`（须无阻塞项）→ `start_daemon_24x7.bat` 常驻 → 按 16.4 安装看门狗与登录自启。


---

## 第十六章 2026-12-20 策略重构、清零与每日持仓推送

### 16.1 当前有效编号（2026-12-19 重构后）

- P2：4 条（P2-01~P2-04）
- P3：15 条（P3-01~P3-15）
- P4：20 条（P4-01~P4-20；新增 P4-18 尾盘资金回流收强 / P4-19 尾盘放量突破20日新高 / P4-20 尾盘强势缩量整理）
- P5：31 条（P5-01~P5-31；旧 07/08/09/17/18 长期为负已从代码删除；旧 10→07、11→08、12→09、13→10、14→11、15→12、16→13、19→14、20→15、21→16、22→17、23→18、24→19、25→20、26→21、27→22、28→23、29→24、30→25、31→26、32→27、33→28；新增 P5-29 量价齐升·资金回流 / P5-30 多头缩量回踩十日线 / P5-31 低波趋势稳步向上）
- P6 / P6L：P6-01~03、P6L-01~04，保持不变并继续每日观察/使用。

### 16.2 模拟盘清零与 2 个月观察

- 2026-12-20 已通过 `tools/reset_paper_simulation.py --confirm --start-date 20261221` 清空模拟盘历史（持仓/订单/日净值/待执行信号/资金事件）及旧信号/策略统计表、旧推送/统计/风控状态；账户初始资金 3,000,000 元，`start_date=20261221`；`go_live_gate` 重置为无样本 `allowed=false`（继续不放行真钱）。
- 从 2026-12-21 起运行约 2 个月（计划评估日 2027-02-20 前后），期间仅模拟仓，不投入真金白银，不改权重/阈值/风控；观察重点是净期望、PF、回撤、换手成本、独立样本数和买入可执行性。
- 每日 15:10 盘后复盘企业微信推送新增「📦 当前持仓（P2–P6）」：按 P2/P3/P4/P5/P6中线/P6长线分组列出全部在仓股票的股数、浮盈金额、收益率；买入/卖出成交推送继续覆盖 P2–P6（含 P6L）。

### 16.3 策略问题与调研

详见 `docs/STRATEGY_RESEARCH_REVIEW_20261220.md`：当前主要问题是策略相关性与样本不足、过拟合/多重检验、A 股微观结构约束、组合重复持仓与容量，以及历史编号兼容。后续优化方向是减少重复维度、完善成本与可执行性约束、以组合口径而非单战法榜单做淘汰。


### 16.4 数据状态、策略卡片与 AI 研究入口

- 盘后复盘现在会显示「数据状态」和「市场快照」：包括数据来源、交易日、覆盖率、采集时间和市场涨跌/涨跌停/最高板。
- 当数据过期、覆盖率不足、缺失字段或使用回退来源时，信号不会产生模拟盘买入许可；会标记为观察/数据不足并说明原因，不再把“没有可用数据”当作“没有信号”。
- 策略卡片目录见 `docs/STRATEGY_CARDS.md`：显示 70 条策略的条件引用、持有周期、样本、胜率、净期望、PF、回撤、红牌、覆盖率和模拟盘许可。
- 多平台热榜只作为市场注意力辅助特征（`feature_only`），不是买入信号，不能绕过红牌、估值和风控。
- 受控 AI 研究入口只做只读复盘/题材/策略解释，输出带引用快照、耗时和模型配置脱敏；AI 输出永远不直接进入买入门禁。



### 16.5 市场环境快照与数据源健康页（2026-12-21）

- 盘后复盘新增“市场环境”段：显示数据日期、涨跌宽度、涨停/跌停/炸板、最高连板、题材/行业前排、成交额前排和题材异动时间线；只读，不构成交易指令。
- 新增 Streamlit 页面“数据源健康”：可看每个数据源的配置状态、最后成功时间、降级、权限和覆盖率；公共数据源显示“无需凭据”，密钥永不显示明文。
- 策略卡片状态：“未拦截·观察中”仅表示未被红牌/停用/数据不足拦截，不代表已验证；统计缺失时显示 `—`，不是 0 收益也不是有效。
- 每日 20:22 生成市场环境快照，20:28 刷新策略卡片目录；这些任务只读，不影响 P2–P6 模拟盘信号。


### Freeze v2 / PLAN_UPDATE_20261221 验收（2026-12-21）

### 16.5 Freeze v2（2026-12-21）须知

- 观察期 2026-12-21→2027-02-20 只做模拟盘与冒烟筛错，不做统计判卷、不上真钱。
- 观察到“数据不足/数据过期”不再等于“没有信号”；前 3 交易日护照门禁为 shadow，只记录会拦不真拦。
- 四桶归因（new/legacy/mixed/long）每日写入模拟盘归因表；策略卡片无样本时显示「未拦截·观察中」，不代表已验证。
- 任何改动须登记 `docs/deviation_log.md`；Freeze 文档见 `docs/UPGRADE_FREEZE_20261221.md`。

### 16.6 实时观测看板 ERA4 使用说明（2026-12-30）

启动：`C:\Python312\python.exe live_panel\server.py --host 127.0.0.1 --port 8787`（或 `live_panel\start_panel.bat`），浏览器打开 `http://127.0.0.1:8787`。**不要用项目 `_pyenv/venv` 启动看板服务**（未装 fastapi）。

**怎么读顶栏徽标（双轨护照）**：
- 盘中显示 `实时 14:53:44 · 覆盖 99.98% · 门禁待落库/可交易`：前半段是实时观测护照（腾讯全市场行情，每 2 分钟），后半段是门禁护照（daemon 收盘日线权威）。
- 绿色「可交易」= 当日收盘日线已落库且护照校验通过，模拟盘允许新开仓；黄色「待当日落库」= 今日日线尚未同步（通常 19:45 晚间增量后完成），**盘中出信号也不成交**；红色「滞后 N 日·禁止依赖」= 数据真过期，不依赖。
- 实时观测护照 `allow_buy=null`，**永不替代门禁**，这是防止拿盘中抽样放行买单的保护。

**四层卡片速查**：
1. **决策层**：仓位与风险使用率（现金占比/仓位使用率/风险热度/最大单票/前3行业）、退出计划 R 倍数（R=当前浮盈÷入场在险金额；腿1/腿2/保本价/止损宽度/ATR）、成本滑点交易质量（费用、滑点、胜率/PF/期望/最大连亏/MFE 捕获）、数据护照与市场宽度（实时涨停/跌停/炸板/封板率/连板/昨涨停今溢价）、资金曲线与持仓明细（持仓行也带 R 倍数）。
2. **市场与执行层**：最强 TOP6 与最弱 BOTTOM6 板块（附今日/近1周/近1月与成交额，热股已取消）；宏观政策行业情报只展重要性 TOP5，其余点「展开其余 N 条」；四桶归因与板块资金流（主力净流入、5/21 日相对强度排名、TOP3 板块领涨股）；成交明细；今日被拦先看原因分布 TOP5 再展开明细；隔夜名单 P5。
3. **研究与复盘层**：上帝视角仅保留「持仓体检 + 今日动作」；战法体检（原判卷角）需点击标题展开才加载。
4. **诊断层**：运行诊断 · DB / Agent 默认折叠，排障时展开；自我进化已移除。

**常见现象**：
- 「今天 P3/P4 有信号但没买入」→ 看门禁护照：今日日线未落库时 `DATA_PASSPORT` 会拦住所有新开仓，预期行为；晚间 19:45→19:55→20:05 链完成、护照日期等于当日后恢复。
- 「封板率不是 100% / 连板梯队有数了」→ 市场宽度改为实时全市场或 `daily_data` 自算，不再读空表 `hithink_special_limit_break_pool`。
- 「页面空白或某卡报错」→ F12 看 JS 错误；确认服务由 `C:\Python312\python.exe` 启动；`curl http://127.0.0.1:8787/api/risk` 应返回 JSON。

---

*本文档随版本维护：参数口径以 `config.yaml` 为准；架构与机制描述对应 **V33.0（2026-12-02）**，含出场阶梯 v3（ATR 风险预算）、组合风控四闸、Cohort C 分数带（U1/U2/U5/U8/U13/U14）、P3=15 / P4=20 / P5=31 条原子战法、P0-16 体检项与模拟盘六张表；2026-12-30 增补 ERA4 看板与双轨护照（§16.6）。不构成投资建议。*
