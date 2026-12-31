# 小杰AI选股系统 Pro · 开发指南

> **2026-12-28 池收敛声明（现行口径）**：**P2 竞价 / P6 中线 / P6L 长线已全局退役**；现行活跃池为 **P1 底仓票源 / P3 盘中 / P4 盘尾 / P5 盘后**，原子战法 **75 条**（P3 18 / P4 23 / P5 34），`rule_version: v2026-12-28B`。下文 P2/P6 描述仅作历史留痕，非当前运行路径。

> **文档版本**：V33.1-DG7（2026-12-21 更新：**分池买入时间窗 v2026-12-21B**——P3 10:30–14:29 / P4 14:30–14:56 / P5 次日 09:35 验证后 / P6 回踩触发或次日 09:26–10:29；全部实际买入、卖出成交推送企微；另含 P6 中线→模拟盘、P6L 4 子池与专属 MA60 出场、密钥治理与 regime 接线）
> **面向**：要修改本系统代码的人（包括三个月后的你自己）
> **前置阅读**：[技术白皮书](WHITEPAPER.md) 的第一章（四条铁律）与第十二章（ADR）
> **核心约定**：本文所有命令以项目根目录 `D:\xiaojie` 为前提；解释器一律用 `_pyenv\venv\Scripts\python.exe`

---

## 目录

1. [第一天：环境与心法](#一第一天环境与心法)
2. [代码地图与目录纪律](#二代码地图与目录纪律)
3. [开发循环：改 → 测 → 看](#三开发循环改--测--看)
4. [配置契约（最容易被低估的一层）](#四配置契约最容易被低估的一层)
5. [加一条新战法（端到端剧本）](#五加一条新战法端到端剧本)
6. [改模拟盘 / 出场规则的纪律](#六改模拟盘--出场规则的纪律)
7. [影子发布五步法（必须遵守）](#七影子发布五步法必须遵守)
8. [测试体系与回归](#八测试体系与回归)
9. [数据库操作红线](#九数据库操作红线)
10. [调试工具箱](#十调试工具箱)
11. [发布流程与版本管理](#十一发布流程与版本管理)
12. [常见坑速查表](#十二常见坑速查表)
13. [提交前自检清单](#十三提交前自检清单)
14. [重写 / 移植这套系统（复刻剧本）](#十四重写--移植这套系统复刻剧本)
15. [附录](#十五附录)

> **另见**：[一·补 状态语义规范](#一补状态语义规范三态--三个日期口径)（强制规范，所有状态位/告警代码必须遵守）

---

## 一、第一天：环境与心法

### 1.1 环境

```powershell
# 项目根
cd D:\xiaojie

# 解释器（永远用这个，不要用系统 python / py）
.\_pyenv\venv\Scripts\python.exe --version     # 期望 3.11.x

# 依赖（开发环境用下限；生产/换机用 lock）
.\_pyenv\venv\Scripts\python.exe -m pip install -r requirements.txt
# 生产： -r requirements.lock

# 冒烟：确认能导入核心模块
$env:PYTHONPATH = "D:\xiaojie"
.\_pyenv\venv\Scripts\python.exe -c "import core, data, constants; print(constants.APP_VERSION)"
```

**为什么必须用项目 venv**：本机 `py` 启动器可能解析到 `_pyenv\py312\python.exe`（无 site-packages 的裸基础解释器），历史上导致 37 个 `ModuleNotFoundError: duckdb`。启动脚本的解释器优先级已改为「项目 venv → `py` → `python`」。

### 1.2 三条环境变量（开发时非常有用）

| 变量 | 作用 | 何时设 |
| --- | --- | --- |
| `PYTHONPATH=D:\xiaojie` | 让脚本能 `import core.*` | 直接跑 `core/xxx.py` 自检时 |
| `XIAOJIE_DAEMON_MODE=1` | 屏蔽 Streamlit 策略实验室的会话覆写，只读 YAML | 写测试 / 跑 CLI 时（`tests/conftest.py` 自动设） |
| `XJ_NO_SIGNAL_PERSIST=1` / `XJ_NO_PUSH=1` / `XJ_NO_DEEPSEEK=1` | 只读演练：不落库、不推送、不调 AI | 跑全量回归（`_release_full_run.py` 自动设） |

> **纪律**：任何「会写库或发外部请求」的开发动作，先在这三个变量下跑通，再放开。

### 1.3 心法：先读白皮书第一章

如果你只记得四件事：

1. **口径唯一**：同一件事不要在两个地方各写一份。写之前先搜一遍有没有现成的函数（尤其 `core/execution_model.py`、`core/strategies/fund_mv_utils.py`、`data/db_core`）。
2. **交付诚实**：算不出来就 `NULL`，不要 `0`；样本不够就说「样本不足」，不要硬排名。
3. **可回滚**：新规则先 shadow；新配置留旧兜底；脏配置回落默认 + WARN。
4. **状态由事实决定，不由过程决定**（V32.2 新增，见「一·补」）：任何「成功 / 降级 / 失败」的判定，都必须落在一个**可以被事后重算的事实**上（库里的数据、真实交易日历、真实推送记录）。绝不能因为「今天没走下载路径」「早盘用的是昨天的数据」这类**过程性事实**就判成降级或失败。

> 第 4 条是 2026-12-02 那次连续五天 `last_p1_ok_bj_date` 不推进的根因，也是本系统里复发次数最多的一类缺陷：**监控口径与被监控对象的口径不一致**。详见「一·补」。

---

## 一·补、状态语义规范（三态 × 三个日期口径）

> **这一节是新增的强制规范。** 任何「写状态位 / 读状态位 / 判完成 / 打告警」的代码都必须遵守，否则会重演「数据完整却被判降级、daemon 在跑却报停摆」的假告警。

### 1.补.1 三态定义（`ok` / `degraded` / `failed`）+ 读取方 `unknown` 兜底

账本状态只有三个：`assess_frame_quality()`（`data/fetcher/_health_record.py`）按 `QUALITY_GROUPS` 六组判定，产出 `ok` / `degraded` / `failed`。`unknown` **不是落盘状态**——它是 `read_day_quality()` 读不到记录时返回 `{}`、由**调用方**自行按 `unknown` 处理。

| 状态 | 含义 | 谁写 | 能不能标 `ok` |
| --- | --- | --- | --- |
| `ok` | 当日关键特征组（行情/复权/估值/资金流/筹码/情绪）都有供数 | `assess_frame_quality` / `_mark_pool_quality` | 是 |
| `degraded` | 做过、但某个特征组整组为 NULL（信号维度残缺） | 同上 | 否 |
| `failed` | 行情缺失（`close`/`vol` 整组空，或行数不足 50%） | 同上 | 否 |
| `unknown` | **读取方兜底**：读不到质量记录（`read_day_quality` 返回空）**默认视为不可标 ok** | 读取方 | 否 |

**铁律**：`unknown` 永远不能被当成 `ok`。如果监控本身读失败了就默认「一切正常」，那监控就是第一个失效的部件（2026-11-13 静默降级的翻版）。

### 1.补.2 三个日期口径（最容易搞混，必须分清）

同一句「今天的数据质量」在三个不同场景下指的是三个不同的日期：

| 口径 | 变量 | 用于 | 典型时刻 |
| --- | --- | --- | --- |
| **日历今天** | `today = _now_bj().strftime("%Y%m%d")` | 状态位键名、幂等键、推送去重 | 全天 |
| **数据日**（judged_day） | 质量记录实际的 `trade_date` | 判 `ok/degraded` | 早盘 = 上一交易日；盘后 = 今天 |
| **应到交易日** | `_expected_latest_trade_date()`（体检层 `verify_system.py`；扫描层另有 `core/scan/utils._expected_latest_daily_anchor_for_intraday()`） | 新鲜度门禁、体检下限 | 由交易日历决定 |

**规则**：

1. 早盘（08:50 补建、09:00 前）建出来的池子，用的是**上一交易日收盘数据**。此时判质量必须用 `judged_day = 最近已落库交易日`（`pipeline_state.last_sync_ok_bj_date`），**不能用日历今天**。
2. 过了 19:45 晚间窗口之后，当日数据「理应」已在库。此时仍缺当日数据 = **真实漏更**，必须保持 `unknown`/`failed`，**绝不能回退到上一交易日洗白**。
3. 这条分界的唯一实现入口是 `auto_sniper_daemon._read_today_data_quality()`；它把结果写进 `last_<pool>_quality_judged_day`，体检（P0-11）据此区分「真降级」与「早盘正常口径」。

### 1.补.3 `degraded` 的幂等语义（与调度器的契约）

`last_<pool>_degraded_bj_date == today` 的语义是 **「今天做过了，但当时数据不全」**，**不是**「今天不用再做了」。

调度器 `_bj_daily_job_completed()` 按下列三段式判定「今天是否还要派发」：

```
未过 19:45          → degraded 即完成（防早盘~盘中 catchup 窗口每分钟重派）
过 19:45 且未复判    → 不算完成，允许再派发一次做「窗口后复判」
过 19:45 且已复判    → 完成（已尝试过，等数据源恢复，不再刷屏）
```

「已复判」由 `_mark_pool_quality` 在 `_is_past_evening_sync_window()` 为真时写入 `last_<pool>_degraded_recheck_bj_date`。

> **历史事故**：旧实现无条件把 `degraded == today` 当完成 → 19:55 晚间 P1 永远不被派发 → `last_p1_ok_bj_date` 卡在 11-27 五天不动 → 下游 P2~P5 全部退回旧底仓。

### 1.补.4 质量账本的补判（`ensure_day_quality_record`）

质量账本原先只在**真的发起下载**时写。以下三条路径都不写账本，但都需要读质量：

- 19:45 晚间链「库内已最新 → 跳过拉取」
- 断点续传「已在库 → 跳过」
- 08:50 早盘补位「晚间已同步成功 → 整段跳过」

于是 `read_day_quality()` 返回空 → `unknown` → 必判降级。**修法**：`ensure_day_quality_record(day)` 在账本缺记录时，用 `daily_data` 当日真实数据按同一套 `QUALITY_GROUPS` 重算并补写账本（`source="DB_BACKFILL"`）。

> 写任何「读质量」的代码前，先问：**账本里凭什么一定有这一天？** 如果没有，就必须走 `ensure_day_quality_record`。

---

## 二、代码地图与目录纪律

### 2.1 目录职责

```
core/
├── scan/
│   ├── pipeline.py            # 扫描主中枢（~2000 行，实测 1996）：P1 评分 + P2~P5 战法匹配 + 门禁 + 打分 + 落库
│   ├── utils.py               # 共享工具（门禁、百分位、合并实时行情、指标预计算）
│   ├── detectors_market.py    # 安全因子 / 拥挤度 / 仓位 / 防守线 / 执行层级
│   ├── detectors_pattern.py   # 危险买点（VWAP 鱼线）
│   ├── intraday_snapshots.py  # 分时槽快照 + 交易语言格式化 + save_signal_log
│   ├── t1_memory.py           # T+1 记忆 / 漏斗归因 / 行契约
│   ├── rescue_lane.py         # ★ 反向域救援通道
│   └── p1_front_gate.py →（实际在 core/p1_front_gate.py）
├── strategies/
│   ├── strat_base.py          # 战法公共底座（涨停计算、均线判断、市值地板）
│   ├── p2_auction_screener.py # P2 4 条 + 全局否决
│   ├── p3_intraday_screener.py# P3 15 条 + 分档门禁
│   ├── p3_aux_strategies.py   # P3-10 B1 辅助子策略
│   ├── p4_tail_screener.py    # P4 20 条（2026-12-19 重构后）+ 观察档
│   ├── p5_postmarket_screener.py # P5 31 条（删除5条负策略后重编号；向量化）+ _P5_ACTION_PRIORITY
│   ├── fund_mv_utils.py       # ★ 动态资金门槛 + 换手口径（唯一真值）
│   ├── score_calibration.py   # P1 多维平滑评分 + 百分位 + 爆发压缩
│   ├── macd_unified.py        # MACD 口径统一
│   ├── novice_guard.py        # 新手保护
│   └── risk_control_engine.py # ★ 三层风险引擎（754 行稳定代码：硬否决→右侧确认→标签预警）
├── paper_trading/
│   ├── config.py              # 全部参数 + 范围校验（越界回落 + WARN）
│   ├── engine.py              # 买入/卖出/结算主逻辑（~3700 行，实测 3702）
│   ├── entry_window.py        # ★ 分池买入时间窗（v2026-12-21B：P3/P4/P5/P6 独立窗口）
│   ├── exit_rules_v3.py       # ★ ATR 阶梯纯函数（可 golden 测试）
│   ├── risk_gate.py           # 四道组合闸门（纯判定）
│   ├── governance.py          # 停机条件 + 止血阀
│   ├── honest_report.py       # 诚实体检（乐观/悲观/压力三口径）
│   ├── attribution.py         # Trade 级归因
│   ├── postmarket_attribution.py
│   ├── reporting.py           # 只读快照 + 排行榜（含 today 块：三屏数据底座）
│   ├── schema.py              # 六张表 DDL + 幂等迁移
│   ├── store.py               # 读写封装（write_transaction / read_query）
│   ├── twr.py                 # TWR（资金事件账唯一 flow）
│   ├── reset.py               # 实验重置（confirm=True）
│   ├── p6_bridge.py           # ★ P6 中线池→模拟盘买入桥接（产物→中式信号行→on_signals("p6_midterm")）
│   ├── p6_longterm_bridge.py  # ★ P6L 中长期 4 子池→模拟盘买入桥接（去重取最高分→on_signals("p6_longterm")）
│   └── daemon_hooks.py        # daemon 挂钩层（异常全吞；含 p6/p6_longterm 安全喂入钩子）
├── notification/              # 网关 / 卡片模板 / 脱敏 / DeepSeek
│                              # + paper_review.py（15:10 盘后复盘）/ daily_pulse.py（15:12 每日一句话）
├── pool_manager/              # P1 底仓（single_stock / pool_builder / thresholds / blacklists）
├── p1_front_gate.py           # ★ P1 底仓 vs P2–P5 准入解耦
├── strategy_intent.py         # ★ 战法意图登记表
├── strategy_generations.py    # ★ P5 编号代际（唯一映射）
├── strategy_catalog.py        # ★ 70 条注册战法权威清单 + 停用清单（disabled_ids / match_disabled）
├── red_card_gate.py           # 红牌硬闸
├── sentiment_shadow.py        # H1 情绪影子 + entry_gate
├── go_live_gate.py            # 实盘放行门禁
├── signal_filter.py           # 五层信号过滤（+ _adapter）
├── execution_model.py         # ★ 成交/费用/整手/涨跌停唯一真值
├── exit_strategy.py           # 四套出场模板（人工执行建议）
├── stop_loss_utils.py         # A 股止损止盈计算
├── stop_rule_backtest.py      # 回测（与引擎同源参数）
├── regime_analyzer.py         # 大盘环境
├── sop_v11.py                 # 大盘熔断
├── master_control.py          # 总控开关
├── config_manager.py          # ★ 配置装配（YAML + 实验室覆写 → dataclass）
├── log_config.py              # scrub_secrets 脱敏
└── ...

data/
├── db_core/                   # 连接 / 备份 / 交易日 / 建表 / 行业（shim 见 SHIM_API.md）
├── fetcher/                   # _client（ALL_55_COLS 契约，现 57 列）/ _indicators / _mv_gate / _sync_entry
├── pulse_shadow.py            # ★ 脉冲影子账本（快脉冲/慢启动标签 + 影子拦截标记；18:30 产出，只记账不拦票）
├── slippage_ledger.py         # ★ 滑点账本（BUY 成交价 vs push_price 分布；摩擦门槛前置数据）
├── signal_logger.py           # 信号落库 + 账本 + 迁移
├── signal_backtest.py         # T+N 回填
├── index_daily_store.py       # 基准指数 + 混合超额
├── data_quality_flags.py      # 数据质量标记
├── daemon_observability.py    # 心跳 / 任务矩阵 / 摘要
├── api_fetcher.py             # 实时行情
├── hithink_client.py          # HiThink 特色数据（带熔断）
└── ...
```

### 2.2 五条目录纪律

1. **`core/strategies/*.py` 只做判定**：输入 `(df, rt, cfg)`，输出 `(bool, msg)` 或 `dict`。**禁止**在这里读库、发网络请求、读全局可变状态。违反 = 无法单测 = 无法回滚。
2. **`ui/*` 只渲染**：不写库、不做重计算、不启动后台线程。重活放 daemon，落 JSON 快照给 UI 读。
3. **`data/*` 负责 IO**：任何 `duckdb.connect()` 只允许出现在 `data/db_core`。其它模块一律 `from data.db_core import get_read_conn / get_conn / get_write_conn`。 **（2026-12-09 并发铁律）DuckDB 连接对象不可跨线程共享**：`with get_read_conn(read_only=True)` 每次进入返回共享单例的 `cursor()` 子连接（线程安全、出口自动关闭）；严禁把连接存起来跨线程使用；直接调 `get_read_conn_singleton()` 的自管路径（RPS/行情轮询/DB 巡检）不得外借。
4. **`core/paper_trading/*` 是旁路**：所有入口必须 `try/except` 吞异常 + 写日志，**绝不允许**把异常抛回 pipeline 或 daemon 主循环。
5. **不要新增第二份「真值」**：要写一个新的金额门槛判断 → 先看 `fund_mv_utils`；要算费用 → 看 `execution_model`；要判涨跌停 → 看 `constants.get_limit_up_pct` 或 `paper_trading/fees.py`。

> **2026-12-09 增补**：外盘行情唯一入口是 `data/global_market_quotes.py`（Yahoo `NQ=F/^IXIC/^N225/^KS11/GC=F` 主源、腾讯 `hf_*`/`usIXIC` 备源、东财现货兜底；**美股口径只留纳指**：期货 23h 实时 + 综合现货；勿在新代码里另接行情源）。归因显示规则在 `core/paper_trading/attribution.py`（旧口径桶 `LEGACY::<版本>`、环境「未记录」标签、二维小节行内带战法中文名）。**需要重启才生效的变更（引擎/守护/归因/verify 等）统一用 `restart_daemon_clean.bat` 激活**：写人停标记 → 停 supervisor/daemon → 删标记 → 启动 → 50s 自检输出，避免手动 taskkill 时 supervisor 抢拉产生双栈。

> **2026-12-10 增补**：`core/notification/strategy_brief.py` 为 18:30 信号回填管线的简报呈现层（`notify_strategy_brief`：stat_date 幂等 + 配置/母控双开关，只读 UI 快照、不改权重）。`signal_log.entry_basis` 用于区分口径：`'backfill:close'`=历史收盘补价（保守标记），其余（`push_price:*`）为推送时实时价——按口径过滤的回测/统计先查该列。

> **2026-12-10 增补(b)**：18:30 回填管线新增两本观测账本，结果键分别为 `slippage_ledger` 与 `pulse_shadow`（均独立 try/except、失败不伤主流程）：`data/slippage_ledger.py` 按（6位代码, 交易日, 池）配对 BUY 成交价与 `signal_log.push_price`，滑点落 `data/runtime/state/slippage_ledger.json`（按 order_id 幂等）；`data/pulse_shadow.py` 抓腾讯逐分钟分时，打「快脉冲/慢启动」标签与影子拦截标记（脉冲冷却 5 分钟、09:30-09:45 与 14:50 后黑名单），落 `data/runtime/state/pulse_shadow.jsonl`（按 日+代码+池 幂等，单日上限 40 只）。两本账**只记账不拦票**，enforce 判据见白皮书 ADR-17。另：APP_VERSION 已升 **V33.0**（六处单一真源，见 ADR-16）；DeepSeek 点评超时默认 8s→5s（`deepseek.py` 与 `config_manager.py` 双处；`finish_reason=length` 重试逻辑不变）。

---

## 三、开发循环：改 → 测 → 看

### 3.1 最小循环（30 秒级）

```powershell
cd D:\xiaojie
$env:PYTHONPATH = "D:\xiaojie"

# ① 语法/导入
.\_pyenv\venv\Scripts\python.exe -m compileall -q core data ui tools verify_system.py

# ② 跑相关单测（快）
.\_pyenv\venv\Scripts\python.exe -m pytest tests -q

# ③ 跑模块自检（很多模块带 _self_test）
.\_pyenv\venv\Scripts\python.exe core\paper_trading\risk_gate.py
.\_pyenv\venv\Scripts\python.exe core\paper_trading\honest_report.py
.\_pyenv\venv\Scripts\python.exe core\paper_trading\schema.py
.\_pyenv\venv\Scripts\python.exe core\paper_trading\daemon_hooks.py
.\_pyenv\venv\Scripts\python.exe core\strategy_catalog.py
```

> **约定**：核心模块的 `__main__` 里放 `_self_test()`。它不连库、不碰网络，只验证纯逻辑边界。这是「改完 10 秒内知道有没有炸」的最快手段。

### 3.2 中等循环（分钟级）

```powershell
# 静态编译 + 全量单测 + 体检
.\_pyenv\venv\Scripts\python.exe -m compileall -q core data ui tools tests verify_system.py
.\_pyenv\venv\Scripts\python.exe -m pytest tests -q
.\_pyenv\venv\Scripts\python.exe verify_system.py
```

⚠️ **`verify_system.py` 在 daemon 运行时读库项会 FAIL**（DuckDB 单写锁）——这是设计内行为。要看完整结论：停 daemon → 跑 `full_health_check.bat` → 重启。**重启一律走 `restart_daemon_clean.bat`（内置人停标记 + 停栈 + 50s 自检），不要手动 kill 后用 supervisor 抢拉。**

### 3.3 大循环（发版前）

```powershell
# 一键全量回归（注册 23 套，只读演练：自动设 XJ_NO_* 三变量；缺文件的套件自动 SKIP）
.\_pyenv\venv\Scripts\python.exe tools\_release_full_run.py
# 产物：_qa_logs/release_full_<ts>.log / .json（PASS / FAIL / SKIP 逐套汇总）
```

### 3.4 「看」——验证改动的真实效果

**永远不要只看单测通过就认为改对了。** 单测证明「代码符合我的假设」，不证明「假设符合数据」。至少做一次真实数据验证：

| 想验证 | 命令 |
| --- | --- |
| 某条战法在真实数据上命中几只 | `tools/_test_release_regressions*.py` 里挑对应的，或写一次性脚本读 `daily_data` |
| 某参数改动的影响面 | 策略实验室：`streamlit run run_lab.py` → 选池 → 改滑块 → 🚀 立即测试 / 🧬 全景扫描 |
| 信号过滤器是否误杀 | `tools/replay_signal_filter.py --full` |
| 出场规则改动 | `tools/run_stop_rule_backtest.py` + `tools/_test_exit_ladder_v3.py` |
| 配置是否生效 | `python -c "from core.config_manager import get_p3_intraday_screener_config as g; print(g())"` |
| 战法体检 / 淘汰判卷 | `python tools\strategy_audit.py` → `docs/STRATEGY_TRIGGER_DIAG.md` + `docs/STRATEGY_SCORECARD.md`（只读，不改权重） |

**策略实验室的正确用法**：找「入池数 / 最高分变化平缓的连续区间（稳健平原）」，**不是**找最优点。最优值往往是个孤立尖峰（过拟合），稳健区间才是能实盘用的。

---

## 四、配置契约（最容易被低估的一层）

### 4.1 装配链路

```
config.yaml（唯一事实源）
    │ core/config_manager._load_yaml_raw()（按 mtime 缓存）
    ├─ Streamlit 实验室会话覆写（仅 UI 进程；daemon 用 XIAOJIE_DAEMON_MODE=1 屏蔽）
    ▼
get_p*_screener_config()  →  P*ScreenerConfig dataclass
    │ dataclass_from_merged()：缺失/NULL → 默认值；int 取整；float 强转；bool 从数字兜底
    ▼
战法函数 (df, rt, cfg)
```

### 4.2 铁律：先加字段，再改 YAML

**顺序不能反。**

```python
# ✅ 正确顺序
# 步骤 1：在 dataclass 加字段（带安全默认）
@dataclass
class P4TailScreenerConfig:
    s18_new_gate_pct: float = 3.5

# 步骤 2：在 config.yaml 的 strategies.p4 下加同名键
# s18_new_gate_pct: 3.5

# 步骤 3：在战法里读 cfg.s18_new_gate_pct
```

如果先改 YAML 再加字段，`test_no_new_dead_keys` 会变红（死键棘轮）。这是**故意设计的**——历史事故正是「YAML 键打错 → dataclass 拿不到 → 静默用默认值 → 策略悄悄变严/变松」。

### 4.3 死键棘轮（`tests/test_config_contract.py`）

| 组 | 断言 |
| --- | --- |
| A 结构契约 | `config.yaml` 该有的顶层段 / `strategies` 子段必须存在 |
| B 装配契约 | `get_p*_config()` 返回值必须与 YAML 值一致（抽样核对） |
| C 类型契约 | int/float/bool/NULL 转换规则 |
| D 死键棘轮 | YAML 里存在但 dataclass 不认识的键**登记在册、只减不增** |
| E 区间自洽 | 所有 `(low, high)` 对必须 `low <= high`（防 `s6_pct_low=2.5 > s6_pct_high=0.0` 这类恒假死策略） |

**新增配置项的标准流程**：

1. dataclass 加字段（**必须有安全默认值**）
2. `config.yaml` 加同名键
3. 如确实产生了死键（有意保留的历史键），加到 `DEAD_KEY_BASELINE`
4. `pytest tests/test_config_contract.py -q`

### 4.4 枚举/危险参数的校验纪律

**凡是「改了就改变交易行为」的参数，必须做白名单 + 回落。**

参考 `core/paper_trading/config.py`：

```python
# 枚举只接受白名单值，非法值回落安全默认 + WARN
_raw_exit_mode = str(merged.get("exit_mode", "legacy") or "").strip().lower()
safe_exit_mode = _raw_exit_mode if _raw_exit_mode in ("legacy", "atr") else "legacy"
if _raw_exit_mode not in ("legacy", "atr"):
    _log.warning("exit_mode=%r 非法（应为 legacy|atr），回落 legacy", merged.get("exit_mode"))
```

```python
def _safe_pos(v, default, lo, hi):
    """把配置值收进 [lo, hi]；非法/缺失回落 default（越界即视为写错，不静默生效）。"""
```

**为什么要这样**：`atr_k_stop = -1` 会让止损宽度变成负数 —— 等于**关掉止损却看不出来**。这类错误必须崩在配置层，不能流到交易层。

### 4.5 数值改动的「标定」要求

改阈值不是「觉得 45 太高就改成 40」。必须：

1. 写探针脚本（参考 `tools/probe_macd_bar_kill_scale.py`、`tools/probe_turnover_kill_continuous.py`）；
2. 在历史样本上量化影响（淘汰率差、逐票差集、翻转分布）；
3. 证明「构造上等价」或「改进有证据」；
4. 把结论写进 docstring / CHANGELOG。

**反例（真实踩过）**：MACD 柱斩杀线用绝对值（元），对 5 元股是 −2.6%、对 100 元股是 −0.13% —— 低价股被得冠、高价股被放过。改成相对股价百分比时，标定要求是「总体淘汰率差 0.00 pp（构造等价）+ 逐日淘汰率差 ≤5pp」。

---

## 五、加一条新战法（端到端剧本）

这是本系统最常见的开发任务。**按顺序做全套，不要跳步。**

### 步骤 0 · 先判断它该不该加

问四个问题：

1. **前提和 P1 一致吗？** 如果战法要求「在跌」（如 RSI ≤ 30）而 P1 要求「站上 MA60」，两者数学互斥 → 它必须走救援通道（观察档），否则**永远 0 命中**。
2. **是独立战法还是现有战法的子标签？** 如果只是同一形态的不同严格度，不要新增原子 ID（会让样本被稀释）。
3. **它的形态前提会不会被某个全局惩罚误伤？** 高位乖离 / 拥挤度 / 长上影 / 深海防线 / 深回撤 / MACD 翻红 / 收跌 / 近 MA20 / 换手呆滞 —— 命中哪一条，就要登记对应 relief。
4. **它能在日线数据上算出来吗？** 需要分时/逐笔/L2 盘口的形态（十种分时形态、五大盘口语言、盘口数字密码），**不要伪实现**（历史已明确记录这些「数据栈不支持」而未移植）。

### 步骤 1 · 写战法函数（纯函数）

位置：对应的 `*_screener.py`。

```python
def _strategy_xxx(
    df: pd.DataFrame, rt: Dict[str, Any], y: pd.Series, cfg: P4TailScreenerConfig,
    close_live: float, pct: float,
) -> Tuple[bool, str]:
    """P4-18 ★示例战法。

    条件（全部 AND）：
      1. ...
      2. ...

    为什么这样定：<一句人话，写给下一个维护者>
    """
    try:
        # ① 数据可用性检查（不足就 return False，不要抛异常）
        if df is None or len(df) < 25:
            return False, "历史不足25根"
        vol_ma5 = _safe_float(y.get("vol_ma5"), 0.0)
        if vol_ma5 <= 0:
            return False, "vol_ma5缺失"

        # ② 硬条件（每条都要有可读的失败原因，会显示在「阵亡原因」里）
        if pct < cfg.s18_pct_low or pct > cfg.s18_pct_high:
            return False, f"涨幅{pct:.2f}%不在[{cfg.s18_pct_low},{cfg.s18_pct_high}]"

        # ③ 注意：突破类条件必须用「不含当日」的高点
        high_20_prev = _high_20_prev(df)   # ← 不要用 y['high_20']

        return True, f"命中: 涨{pct:.2f}% 量比{...}"
    except Exception as ex:      # 单票异常必须被隔离
        return False, f"异常:{ex}"
```

**五条硬要求**：

| # | 要求 | 原因 |
| --- | --- | --- |
| 1 | 每个 `return False` 都带**人话原因** | 阵亡基因追溯与漏斗诊断直接显示它 |
| 2 | 顶层 `try/except` 返回 `(False, "异常:...")` | 单票异常不能拖垮整轮扫描 |
| 3 | 通过 `y.get(...)` 取字段 + `_safe_float` 兜底 | 缺列/NaN 不能崩 |
| 4 | 突破类用 `_high_20_prev()` / `iloc[:-1].tail(N)` | `rolling(20).max()` 含当日 → 恒假 |
| 5 | 阈值全部从 `cfg` 读，不写数字 | 否则策略实验室调不到 = 调参调了个寂寞 |

### 步骤 2 · 注册（三个地方，缺一个就静默失效）

#### 2.1 加进 screener 的注册表

```python
# P4 正选注册表（命中即打标签并享受金门禁豁免）
strats = [
    ...
    ("P4-18·★示例战法", lambda: _strategy_xxx(df, rt, y, cfg, close_live, pct)),
]

# 或者观察档（单发只出 👁️ 观察信号，不进池）
obs_strats = [
    ...
    ("P4-19·★示例观察档", lambda: _strategy_yyy(...)),
]
```

#### 2.2 加进动作清单（P5 特有）

```python
_P5_ACTION_PRIORITY: Tuple[Tuple[str, str], ...] = (
    ...
    ("P5-34·★示例战法", "低吸"),   # 或 追涨 / 核心 / 辅助 / 观察
)
```

> **P5 的清单是唯一来源**，`p5_hits_are_actionable()` 与 `_derive_p5_action_summary()` 都从这里取，禁止另抄一份。
> 清单外的名字 → **保守放行**（unknown = 可交易）。这是刻意的：宁可多放一个未知策略进池，也不让新策略因为「忘了登记清单」而静默失效。

#### 2.3 三处同步（很容易忘）

| 位置 | 内容 |
| --- | --- |
| `core/strategy_catalog.py` 自测 | `python core\strategy_catalog.py`：断言 `4/15/20/31 = 70`（新增/删除战法后注册数不符会立刻报错） |
| `docs/WHITEPAPER.md` 第五章 | 战法注册表总表（数字 + 编号范围） |
| `docs/WHITEPAPER.md` 对应池的小节 | 新战法的条件行 |
| `docs/STRATEGY_TRIGGER_DIAG.md` / `STRATEGY_SCORECARD.md` | 重跑 `python tools\strategy_audit.py` 刷新判卷材料 |
| `CHANGELOG.md` | 新增条目 |

> **「说明书与注册表脱节，是这套系统里最容易『看着有、其实没跑』的坑。」** —— 这句话已经写在系统说明书里了。

### 步骤 3 · 配置项（dataclass + YAML + 测试）

```python
# core/strategies/p4_tail_screener.py
@dataclass
class P4TailScreenerConfig:
    s18_pct_low: float = 2.0
    s18_pct_high: float = 6.0
    s18_vr_min: float = 1.5
```

```yaml
# config.yaml → strategies.p4
s18_pct_low: 2.0
s18_pct_high: 6.0
s18_vr_min: 1.5
```

然后跑 `pytest tests/test_config_contract.py -q`：E 组会自动检查 `(s18_pct_low, s18_pct_high)` 没倒挂。

### 步骤 4 · 意图登记（`core/strategy_intent.py`）

**这一步不做，测试会红。**

```python
REGISTRY = {it.sid: it for it in (
    ...
    _i("P4-18", DOMAIN_TREND, (), "趋势延续型，与 P1 同向，无需减免"),
    _i("P4-19", DOMAIN_COUNTER_TREND, (R_DEEP_SEA, R_DRAWDOWN),
       "要求盘中破 20 日支撑，与 P1 深海防线冲突 → 必须走救援通道"),
)}
```

| domain | 什么时候用 |
| --- | --- |
| `trend` | 前提与 P1 一致（中期多头、站上 MA60） |
| `counter_trend` | 前提与 P1 **数学互斥**（要求跌 / 要求破位 / 要求小市值）→ 必须有 rescue lane |
| `mixed` | 不互斥，但某个全局惩罚会显著压低得分 → 只登记 relief |

**relief 标记**（九选，可多选）：`high_bias` / `crowding` / `upper_shadow` / `deep_sea` / `drawdown` / `macd_flip` / `negative_pct` / `near_ma20` / `turnover`。

**棘轮机制**：`test_every_registered_strategy_is_accounted_for` 会扫描四个 screener 的注册表，检查每条战法都「已登记」或在 `KNOWN_UNREGISTERED` 白名单里。白名单**只减不增**。

> `relief` 是「减免」不是「放宽阈值」：它只作用于**全局打分惩罚**，战法自身的硬条件一个字都不动。且必须「接线到真实的打分点」—— `test_strategy_intent.py` 有端到端断言，防「登记了但没人读」的死标记。

### 步骤 5 · 写测试（必须）

```python
# tests/test_p4_tail_screener.py（放同一个文件里，跟现有风格一致）
def test_p4_18_hits_on_healthy_snapshot():
    df, rt = _make_df(...)        # 用文件里已有的 fixture 工厂
    ok, msg = _strategy_xxx(df, rt, df.iloc[-1], P4TailScreenerConfig(), 10.5, 3.2)
    assert ok is True

def test_p4_18_rejects_when_volume_thin():
    ...
    assert ok is False and "量比" in msg

def test_p4_18_registered_in_screener():
    """注册表完整性：新增战法必须出现在注册表里。"""
    ...

def test_p4_18_excludes_current_bar_for_breakout():
    """突破类条件必须用不含当日的高点（防恒假）。"""
    ...
```

**最低要求**：① 正例；② 至少一个反例；③ 注册表断言；④ 若涉及「突破/前 N 日」→ 必测「不含当日」。

### 步骤 6 · 真实数据验证（最后一步，不能省）

```powershell
$env:PYTHONPATH = "D:\xiaojie"
# 在最近 N 个交易日的真实数据上跑，确认「命中数 > 0」
# 如果命中 0，先排除恒假，再考虑阈值是否太严
```

**这一步是最重要的**。历史上有战法「代码跑得好好的、测试全过、注册表里有」，但**生产上永远 0 命中**——因为它挂在了一套反向前提的准入闸后面。如果命中 0，按这个顺序排查：

1. 有没有用 `rolling(N).max()` 做突破判定（含当日 → 恒假）？
2. 有没有读上游根本不产出的字段（如 `rt['vwap']`）？
3. 前提是否与 P1 互斥（需要 rescue lane）？
4. 阈值对是否倒挂（`low > high`）？
5. 是不是被全局惩罚压到及格线以下（需要 relief）？

### 步骤 7 · 定档决策

| 档 | 语义 | 什么时候用 |
| --- | --- | --- |
| 正选（P4 `strats`） | 命中即进池，享受金门禁豁免 | 有充分把握的形态 |
| 验证档（P4-16/17 风格） | 在正选表里但**不独占**门禁豁免 | 新移植、需样本积累 |
| 观察档（`obs_strats`） | 单发只出 👁️ 观察信号，送模拟盘验证 | 前提存疑、或需先验证胜率 |
| 救援档（rescue lane） | 强制观察信号，不写正式 `signal_log` | `counter_trend` 战法 |

**用户口径（2026-11-19）**：新战法可以直接定「买入档」参与进池，由既有 100 天模拟盘检验，表现不达标按机制下线——**不强制走「观察档 → 转正」两步**。但 `counter_trend` 战法例外（硬约束：必须观察）。

---

## 六、改模拟盘 / 出场规则的纪律

模拟盘是**真实资金路径**（不是纸面统计），改动的风险等级最高。规则如下。

### 6.1 三条前置纪律

1. **任何改变交易行为的改动必须 bump `rule_version`**。
   shadow 观察类改动不改版本（因为不改变行为）。
2. **归因报表按 `rule_version` 分桶，不跨版本合并**。
   版本切换日即新 cohort 起点。
3. **新老口径不能混账**：卖出分支用**持仓行自己的** `exit_mode`，不是当前配置。

### 6.2 版本戳沿革

| 版本 | 内容 |
| --- | --- |
| `v2026-11-19A` | 双锚点修复、当日涨跌线切 shadow |
| `v2026-11-30A` | `exit_mode` legacy→atr、红牌 + H1 情绪硬闸、卖出冷却 |
| `v2026-12-01A` | Cohort C：U2 预算 clamp / U5 分数带 / U8 止血阀 / P0-1 票源统一 enforce |
| `v2026-12-21A` | 统一买入时间窗：11:00 前只入队；11:00–14:30 常规；14:30–14:57 优先 |
| `v2026-12-21B` | 分池买入时点：P3 10:30–14:29；P4 14:30–14:56；P5 次日 09:35 验证后–10:29；P6 中线回踩触发后/P6L 次日 09:26–10:29；P2 保留既有窗口 |

### 6.3 新增一个出场规则的标准动作

```python
# ① 纯函数层：core/paper_trading/exit_rules_v3.py 加判定（不读配置、不写库）
def decide_exit(...) -> Dict[str, Any]:
    ...
    # 新规则在这里参与「止损位取最大值」的合并
    eff_stop = max(hard_stop, breakeven, trail)

# ② schema：如需落库新字段，ADD COLUMN IF NOT EXISTS（幂等）
("ALTER TABLE paper_position ADD COLUMN IF NOT EXISTS new_field DOUBLE",)

# ③ 引擎：_atr_exit_decision / _atr_execute_exit 接入

# ④ 回测：stop_rule_backtest 同步（否则「测的和跑的不是同一套」）

# ⑤ 测试：tools/_test_exit_ladder_v3.py 加用例（L1–L17 风格）

# ⑥ bump rule_version + CHANGELOG
```

### 6.4 三条最容易写错的地方

| 坑 | 正确做法 |
| --- | --- |
| **止损位独立判定** | 三条线必须合并成 `max(...)` 再判定。独立判定会按**更松**那条成交 + 记错原因 |
| **分批成本不按比例释放** | `cost_released = 剩余 net_cost × (卖出股数 / 卖出前股数)`。恒等式 `Σ(各腿 pnl) == 整笔净盈亏` |
| **引擎/回测口径不同源** | 一律通过 `exit_cfg_kwargs_from_paper()` 取参数。曾经引擎跑 ATR、悲观回测按 legacy 算 → 放行门禁拿的是另一套规则的钱 |

### 6.4b 按 `strategy_id` 生效的专属出场（P6L MA60 破位）

出场规则也可以按**战法身份**分支，而不改全局参数：`engine._is_p6l_position(pos)` 从仓位的 `strategy_ids` 里识别 `P6L-` 前缀（`P6L-01..04`）。P6L 中长期仓位**只认 MA60 破位**（`_p6l_ma60_break(price, ma60)`：截至昨日收盘的 MA60，`price < MA60` → 100% 清仓），不走 ATR 阶梯 / 固定止损 / 止盈 / 当日涨跌 / MA20 / MA10 / 到期；其它池（P2–P5、旧 P6 中线 `P6-01/02/03`）的 `hit_p6l_ma60` 恒为 False，行为与原来完全一致。

| 项 | 落点 |
| --- | --- |
| 识别纯函数 | `engine._is_p6l_position()` / `_strategy_ids_of()`（兼容 list 与逗号串） |
| 破位纯函数 | `engine._p6l_ma60_break(price, ma60)`（`ma60<=0` 或缺数据 → False，不误杀） |
| 常量/归因 | `EXIT_P6L_MA60_BREAK = "P6L_MA60_BREAK"`，`_LEGACY_LEG_MAP` → `"MA60_P6L"`；`exit_mode="p6l"` |
| 引擎接入 | `_on_tick_tx`：为 P6L 仓位懒加载 `ma60_map`（`_load_ma_map(..., 60)`）；P6L 跳过 ATR 分支并覆盖 hit，仅 MA60 破位触发；仍受 T+1 / 跌停锁 / 停牌 / 熔断全清约束 |
| 建仓标记 | `_on_signals_tx` 的 pos 与 `_make_buy_order`：P6L 仓位 `exit_mode="p6l"` |
| 配置 | `paper_trading.p6l_ma60_exit_enabled`（默认 true）、`p6l_ma60_period`（默认 60），`config.py` 带范围校验 |
| 测试 | `tests/test_p6l_exit.py`（专属识别 / 破位条件 / 腿标签 / 配置默认）；`tests/test_p6_longterm.py`（4 子池 golden） |

> 纪律：P6L 的命中率按 `P6L-0x` + `rule_version` 分桶、不跨版本合并；改 P6L 出场只动 P6L 分支，不得碰其它池。切换/回滚：`p6l_ma60_exit_enabled: false` 即恢复常规出场。

### 6.4c 安全、环境变量与 regime 接线（2026-12-18）

- **密钥环境变量**：`core/config_manager.py` 的 `_load_dotenv()` 自动加载项目根 `.env`，`_apply_env_overrides(data)` 让 env 优先于 `config.yaml`：`XJ_TUSHARE_TOKEN` / `XJ_HITHINK_API_KEY` / `XJ_DEEPSEEK_API_KEY` / `XJ_WECHAT_WEBHOOK` / `XJ_WECHAT_WEBHOOK_SECONDARY`。`.env` 被忽略，模板见 `.env.example`。
- **明文密钥扫描**：`tools/secret_scan.py`（只读、掩码输出、命中返回码 1 可作 CI 门禁；`--history` 报 `config.yaml` 是否进过 git 历史）；轮换/清史执行见 `docs/SECURITY_KEY_ROTATION.md`。
- **历史含密备份**：`data/runtime/config_versions/*/config.yaml` 的密钥值已 scrub 为 `***REDACTED***`（保留结构）。
- **regime 接线**：`core/regime_brake.py` 新增 `should_block()` / `size_multiplier()`；`core/scan/pipeline.py` 在 `mode=enforce` 且 `no_new_buy` 时改走 observation（默认 `shadow`，零行为变化）。
- **每日喂入**：daemon `20:10` 调 `_job_paper_p6_feed`、`20:15` 调 `_job_paper_p6_longterm_feed`，走 `daemon_hooks.paper_on_p6_signals_safe()` / `paper_on_p6_longterm_signals_safe()`（异常隔离、缺产物空跑）。
- **P6L 生成/喂入 CLI**：`tools/p6_longterm.py`（产物生成，只读 DB）、`tools/p6_longterm_to_paper.py`（`--dry-run` 预览、`--build` 现生成再喂入）。
- **买入/卖出企微推送（P6/P6L 同步）**：买入走 `engine._notify_paper_buys_safe()`（`on_signals` 末尾，所有池）；卖出走 `engine._notify_paper_sells_safe()`（`on_tick` 事务后按 `sold_details` 的 `pool` 分组，ATR 分腿与 legacy 全额都会收集）。消息格式由纯函数 `_format_paper_sell_message()` 生成（字段：卖出价/股数/金额/盈亏/出场原因中文/持有天数/战法/剩余现金），原因中文表 `_EXIT_REASON_CN`（含 `P6L_MA60_BREAK` → 「P6L 破 MA60（专属出场）」）。P6L 买入推送显示专属出场口径（不走固定止损/止盈）。开关：`notify_buys` / `notify_sells`（默认 true）+ 全局 `notification.enabled` + 企微总控；异常全吞不影响交易。战法白话标签见 `core/paper_trading/strategy_labels.py`（已含 `P6-01/02/03`、`P6L-01..04`）。测试：`tests/test_paper_notify.py`。

### 6.4d 分池买入时间窗与全量买卖推送（v2026-12-21B）

- **规则入口**：`core/paper_trading/entry_window.py` 的 `classify_pool_entry_minute/time(minute/time, pool)`；引擎 `on_signals` / `_execute_pending_generic` 按 pool 调用，**不再共用一个 11:00/14:30 门禁**。
- **P3**：10:30–14:29（11:30–13:00 阻断）；之前/窗口外只入队，10:30 起按实时价执行。
- **P4**：14:30–14:56（14:57 起停止新开仓，保留收盘竞价卖出）。
- **P5**：次日 09:35 早盘二次验证通过后至 10:29；`pending_validation_status()` 只认「验证日=今天且源交易日=信号日」的文件；验证不可用 09:45 起兜底，明确「已剔除」则丢弃。
- **P6 中线**：`p6_bridge.to_signal_rows()` 默认只输出 `entry.triggered=True`（已触发回踩 MA5/10/20）的候选；未触发保持待回踩，不以开盘价硬买；次日 09:26–10:29 执行。
- **P6L**：盘后因子产物次日 09:26–10:29 首批可成交（通常 09:26）。
- **P2 保持原规则**（11:00 前入队；11:00–14:30 常规；14:30–14:57 优先），本次不跟随 P3 改动。
- **通知**：实际买入走 `_on_signals_tx` → `_notify_paper_buys_safe()`（含待执行成交分组）；卖出走 `sold_details` → `_notify_paper_sells_safe()`；开关 `notify_buys` / `notify_sells`（默认 true）+ 全局总闸 + 企微总控；网关呼叫测试 `tests/test_entry_window.py::test_buy_and_sell_wechat_gateway_receives_markdown`。
- **规则版本**：`v2026-12-21B`；买入时段写 `entry_phase` 进入归因，报表保留 `p3_1030_1429` / `p4_1430_1457` / `p5_validation_0935_1029` / `open_0926_1029` 标签。
- **回滚**：`paper_trading.entry_window_enabled: false` 回到旧 P5 队列兼容链路（不改变策略参数）；修改交易行为必须 bump `rule_version` + CHANGELOG + 冻结哈希。

### 6.5 每一次改动都要问的四个问题

1. **旧仓位怎么办？** 存量仓位的 `exit_mode` 是进场时的口径，卖出必须按它自己的口径走。
2. **回测同步了吗？** `stop_rule_backtest` 与引擎必须共用同一份参数。
3. **悲观口径还好吗？** `honest_report` 的悲观口径要能算出来（漏传参数会静默退化）。
4. **能一行回滚吗？** config 里改成 `legacy` / `shadow` / `off` 是否恢复旧行为？

### 6.6 改模拟盘页面的纪律（`ui/pages/1_模拟盘.py` + `ui/paper_trading_panel.py`）

页面是**只读展示层**，但它是用户每天看模拟盘的唯一窗口——写错文案比写错代码更误导人。

**三条硬约束**：

1. **页面不做任何业务判断**。不写库、不下单、不触发回填；唯一数据源是
   `core.paper_trading.reporting.build_snapshot()`。要加一个新字段 → 先改 `reporting._build()`，
   不要在页面里另查库（会绕过只读连接与空态处理，还会在 daemon 运行时抢连接）。
2. **任何新页面异常都必须被栏目级 `try/except` 吞掉**。`render_paper_trading_panel()` 每段
   独立渲染：一段异常只降级那一段，**绝不**能让模拟盘页面挂掉连带影响五池扫描。
3. **展示文案必须与执行口径同源**。改了 `config.yaml` 的止损/止盈/出场规则，
   必须同步改页面 caption 与 `_EXIT_CN` 映射表。**历史事故**：页面写「×1.15 止盈 / +8%」，
   引擎早已是 +6%，用户按页面理解去复盘，结论全错。

**数据契约速查（改页面时对照）**：

| 你要渲染什么 | 从 snapshot 取 | 注意 |
| --- | --- | --- |
| 账户卡 | `account{...}` + `fee_summary` + `progress` | `total_pnl` 是「已实现 + 浮动」，不是账户净值 |
| 持仓明细 | `positions[]` | `buy_price` 不含滑点；`take_profit_price` 在 ATR 仓只是第一腿镜像 |
| 平仓流水 | `trades[]` | 一笔 ATR 仓位 = 多条 SELL（按腿）；数笔数要按代码+买入日聚合 |
| 战法榜 | `leaderboard[]` | 页面按 SELL 行聚合，精度低于 `attribution.py`（按仓位聚合 + Wilson CI）；页面必须标注「以归因报告为准」 |
| 净值 | `equity[]` | `daily_pnl_pct` / `cum_return` 是 TWR 口径；`drawdown_pct` 是历史峰值回撤 |
| 出场原因 | `trades[].exit_reason` | 映射表 `_EXIT_CN`；新增腿标签（`LEG1`/`TRAIL`/`BREAKER_EXIT`…）必须同步补进去 |
| 今日该不该买 / 今日买卖明细 | `today{...}`（`gates` / `signals_today` / `orders_today` / `skip_reasons` / `pending` / `buys_today` / `sells_today`） | 由 `reporting._build_today()` 生成；缺状态文件按空态，不要自行读 JSON |

**刷新缓存的两个坑（都真实踩过）**：

- `@st.cache_data` 装饰的函数**必须定义在模块级**。定义在渲染函数体内 → 每次 rerun 生成新函数对象
  → 缓存 key 变 → `ttl=10` 形同虚设，刷新按钮调用的 `.clear()` 作用在临时对象上，实际无效。
- 强制刷新用**递增 `cache_salt` 绕过旧 key**，旧条目交给 ttl 淘汰；不要指望 `.clear()` 走全局。

**改完必做的两步**：

```powershell
# ① 单跑页面（daemon 必须先停，否则页面会被 DAEMON_LOCK_FILE 拦住）
streamlit run ui/pages/1_模拟盘.py
# ② 空态回归：停 daemon / 把账户表清空，确认页面走「未初始化」提示而不是红色报错
```

> 页面段位与白皮书 §9.10「**三屏 Tab × 数据契约 × 判读口径**」严格对应（2026-12-17 起：🅰️ 今日该不该买 / 🅱️ 买了什么 / 🅲 错了没；原八栏目拆入对应 Tab）；改页面先读那一节。

---

## 七、影子发布五步法（必须遵守）

白皮书的铁律 3。任何会改变 **选股结果** 或 **交易行为** 的开关，都必须走这条路：

### 步骤 ① 写纯判定函数

```python
def my_new_gate(...) -> Dict[str, Any]:
    """返回 {"allowed": bool, "reason": str, ...}。不写库、不读全局状态。"""
```

要求：可单测、无副作用、失败方向明确（fail-open 还是 fail-closed 必须能说清理由）。

### 步骤 ② 接入但 `mode = shadow`

```python
_mode = str(cfg.get("my_gate_mode", "shadow")).strip().lower()
if _mode in ("shadow", "enforce"):
    decision = my_new_gate(...)
    if not decision["allowed"]:
        _record_shadow({          # 只写 JSONL，不改变行为
            "gate": "my_gate", "code": code,
            "reason": decision["reason"], "mode": _mode,
        })
        if _mode == "enforce":
            skipped += 1
            continue
```

影子账本统一放 `data/runtime/observability/*.jsonl`，超 5MB 轮转。

### 步骤 ③ 攒真实数据

| 类型 | 周期 |
| --- | --- |
| 组合闸门 / 交易层开关 | 3–5 个交易日 |
| 评分/情绪类 | 2 周（≥20 个交易日） |
| P1 斩杀线类 | 2 周 + 人工抽查翻转样本 |

### 步骤 ④ 差集对比——证明「拦掉的确实更差」

这是**唯一**能切 enforce 的依据。不是「看起来合理」。

参考已签署的三个样本：

| 开关 | 证据 |
| --- | --- |
| `signal_filter` | 122 条历史信号回放：通过组 −0.91% vs 拒绝组 −3.40%（差 +2.49%）；reject 率 31.1% |
| `temp_score_band`（U5） | U1 实验：45 线两侧同为负、final_score 倒 U、P1 分反向单调 |
| `paper_source_unify`（P0-1） | 票源不一致导致模拟盘买了 signal_log 里没有的票 |

**反面样本（U9）**：本来要「止损轮询提速到 10 秒」，归因后发现 LAG（轮询滞后）p90 只有 +0.24% —— **不是流血来源，所以不提速**。跳空才是主导项（GAP p90 +3.75%），对策是建模进悲观口径。

### 步骤 ⑤ 切 enforce，保留一行回滚

```yaml
my_gate_mode: enforce      # 回滚：改成 shadow 即恢复旧行为，无需改代码
```

**切 enforce 的检查清单**：

- [ ] 影子账本记录了足够样本（不是测试夹具！）
- [ ] 差集对比有数字（写进 CHANGELOG）
- [ ] `tests/` 里有 shadow/enforce 双模式行为契约测试
- [ ] config 改回 shadow 一行即恢复（不需要改代码）
- [ ] 若涉及交易行为 → 已 bump `rule_version`

---

## 七·补、战法淘汰纪律（停用 → 观察 → 归档删除）

3 个月实验的产出是「逐条战法有证据的保留 / 停用 / 删除」。删除代码是**最后一步**，且必须先走过停用观察期。完整剧本见 [STRATEGY_AUDIT_RUNBOOK](STRATEGY_AUDIT_RUNBOOK.md)，这里是开发者视角的五条纪律：

1. **先出判卷材料，再谈处置**：`python tools\strategy_audit.py`（只读）产出 `docs/STRATEGY_TRIGGER_DIAG.md` + `docs/STRATEGY_SCORECARD.md`。判据预注册冻结（n≥20 才谈胜率；保留 = 净期望 ≥+0.15%/笔 且 PF ≥1.2 且胜率 ≥50%），**不得跑完数再改阈值**。
2. **0 触发先诊断，不判死**：按 runbook 四步走（是否排期 / 是否被 P1 前置闸收窄 / 是否缺字段 / 放行影子对照）。当前已知：`block_on_p1_smooth_fail=true` 会大幅收窄 P2–P5 票源；竞价快照表 0 行会让 P2 类战法恒假。
3. **停用只拦交易层，样本必须继续累积**：人工写 `config.yaml → strategies.disabled_ids`；引擎买入与 P5 入队双入口拦 `DISABLED_STRATEGY:<id>`，**`signal_log` 照常落库**。改完配置走 `restart_daemon_clean.bat` 生效（清单有 60s mtime 缓存）。
4. **观察满一个 cohort 才可归档**：停用期间每周重跑 audit，确认无副作用、样本仍在增长；否则从清单移除恢复交易。
5. **归档删除的顺序**：删注册表条目 → 在 `core/strategy_generations.py` 登记已删除编号（历史 signal_log 仍可折算）→ 重跑 `core\strategy_catalog.py`（断言 69 降为 68…）+ `pytest tests -q` → 单独一次 commit（写明依据报告与观察期）。

---

## 八、测试体系与回归

### 8.1 四层测试

| 层 | 位置 | 特点 | 何时跑 |
| --- | --- | --- | --- |
| 模块自检 | 各模块 `_self_test()` + `if __name__ == "__main__"` | 纯逻辑、零 IO、秒级 | 每次改动 |
| pytest 单测 | `tests/`（**12 个 `test_*.py` + `conftest.py`**） | 契约级（配置/评分/意图/闸门/战法/状态语义） | 每次改动 |
| 冒烟/回归脚本 | `tools/_test_*.py`、`tools/_smoke_*.py` | 可能连库（多用隔离临时库） | 每天 / 发版 |
| 全量回归 | `tools/_release_full_run.py`（23 套注册表，缺文件的自动 SKIP） | 只读演练，stdout 落 `_qa_logs/` | 发版前 |

### 8.2 `tests/` 里的文件职责

| 文件 | 测什么 |
| --- | --- |
| `test_config_contract.py` | 配置结构 / 装配 / 类型 / **死键棘轮** / **区间自洽** |
| `test_score_contract.py` | 评分数学契约（`finite01` / 对数饱和 / 百分位 / 爆发压缩 / P1 输出契约） |
| `test_strategy_intent.py` | 意图登记表自洽 + **注册战法全覆盖棘轮** + **relief 真的接线**（端到端） |
| `test_red_card_gate.py` | 脏串抽取 / 代际折算 / 废别名丢弃 / 闸门双向 / fail-open |
| `test_p1_front_gate.py` | 脏配置回落 / 地板解耦 / 基因分补偿 / pipeline 接线静态断言 |
| `test_regime_gate_mode.py` | shadow/enforce 行为差异 / enforce 不误拦 / **包含匹配**语义 |
| `test_batch23_cb_ci.py` | 熔断冷却状态机 / CI 用真实逐笔 / 门禁口径 |
| `test_batch23_min_score_gate.py` | 分数下限 shadow/enforce/关闭三态 |
| `test_batch23_upgrade_ab.py` | 出场参数同源 / 悲观口径带 exit_mode / 配置契约 |
| `test_p4_tail_screener.py` | P4 纯函数（`_high_20_prev` 不含当日 / 否决隔离 / 注册表 / 输出契约） |
| `test_p5_postmarket_screener.py` | P5 masks 完整性 / VWAP 非战法 / 动作档语义 / 面板不 mutate |
| `test_v322_state_semantics.py` | V32.2 状态语义：质量账本补判（`ensure_day_quality_record`）/ `judged_day` 回退边界（过 19:45 不洗白）/ `degraded` 三段式幂等 / 模拟盘跳过漏斗按 reason 分桶（纯函数 + 内存 DuckDB，零 IO） |
| `conftest.py` | `sys.path` 注入 + daemon 模式 |

### 8.3 写测试的三条纪律

1. **不碰生产库**。用 `tmp_path` + 内存 DuckDB，或用 `tools/make_qa_db.py` 生成隔离库。
2. **不依赖外部服务**。Tushare / HiThink / 企微 / DeepSeek 一律 mock。
3. **断言「为什么」而不是「是什么」**。`assert ok is False and "量比" in msg` 比 `assert ok is False` 有价值得多——后者在阈值改动后仍绿，但不保证拦的是同一个原因。

### 8.4 回归脚本（`tools/`）

| 脚本 | 覆盖 |
| --- | --- |
| `_release_full_run.py` | 总跑器（注册 23 套，顺序执行，落日志；文件不存在自动 SKIP） |
| `_test_release_regressions{,2,3,4,6}.py` | 核心/配置/闸门、选股契约/ST/模拟盘、派生列/幂等/覆盖率、NULL 语义/新鲜度、未定义名（P5/relay/AST）；原「回归5·hk_vol」已随 hk_vol 退役移出注册表（2026-12-02） |
| `_test_paper_trading.py` | 模拟盘端到端（隔离临时 DuckDB，多工况断言） |
| `_test_exit_ladder_v3.py` | 出场阶梯 v3（L1–L17） |
| `_test_schema_migration_v3.py` | 旧库 → 新 schema 幂等迁移 |
| `tests/test_p1_front_gate.py` | P1 前端闸（tools 下无同名独立脚本，统一走 pytest） |
| `_test_data_coverage.py` | 数据覆盖 |
| `_test_shadow_mode.py` / `_test_pipeline_block.py` / `_test_field_extract.py` | 信号过滤器 shadow 语义 / 接入块 / 字段提取 |
| `_test_no_side_effects.py` / `_test_no_signal_persist.py` | QA 副作用隔离（前后快照 0 变化） |
| `strategy_audit.py` | 70 条战法触发诊断 + 逐战法体检判卷（只读；产出 `docs/STRATEGY_TRIGGER_DIAG.md` / `docs/STRATEGY_SCORECARD.md` + state JSON） |
| `replay_entry_timing.py` | 入场时序四臂对照（只读；产出 `docs/REPLAY_ENTRY_TIMING.md`） |

### 8.5 隔离 QA 库（重要）

```powershell
# 生成隔离库（不碰生产库）
.\_pyenv\venv\Scripts\python.exe tools\make_qa_db.py

# 让测试指向隔离库（看具体脚本的环境变量约定）
```

**纪律**：任何会 `INSERT/UPDATE/DELETE` 的测试脚本，必须在隔离库上跑，并在跑前跑后各做一次只读快照比对（`tools/_test_no_side_effects.py` 就是干这个的）。

---

## 九、数据库操作红线

### 9.1 四条红线

| # | 红线 | 违反后果 |
| --- | --- | --- |
| 1 | 只允许 `data/db_core` 打开连接 | 单写锁冲突，直接崩 |
| 2 | `get_write_conn()` 是 `@contextmanager`，必须 `with` | `'_GeneratorContextManager' object has no attribute 'execute'` |
| 3 | 不要把 `data/db_core` 改成统一 `read_only=True` | 同进程内 DuckDB 配置冲突 → `signal_log` 落库失败 |
| 4 | 改 schema 只加列，用 `ADD COLUMN IF NOT EXISTS` | 旧库迁移失败 / 丢数据 |

### 9.2 三种连接的正确用法

```python
# 短查询（用完即弃）
from data.db_core import get_read_conn
with get_read_conn(read_only=True) as con:
    rows = con.execute("SELECT ...").fetchall()

# 单例（UI 高频读）
from data.db_core import get_read_conn_singleton
con = get_read_conn_singleton(max_wait_sec=3.0)

# 写（仅 daemon）
from data.db_core import get_write_conn
with get_write_conn() as con:       # ← 必须 with
    con.execute("INSERT ...")

# daemon 主链路：优先复用进程内单例，避免反复开关文件
from data.db_core import get_conn
con = get_conn()
```

### 9.3 日期比较（静默归零的头号来源）

```python
# ❌ 错：'20260605' 与 DATE / '2026-06-05' 永不相等 → 静默返回 0 行
"WHERE log_date >= '20260605'"

# ✅ 对：用统一归一函数
from data.db_core import sql_date_norm, to_sql_date_param
f"WHERE {sql_date_norm('log_date')} >= CAST(? AS DATE)"
```

**零点守卫**：如果「窗口内明明有记录但查询返回 0 行」，打 WARN。工具：`tools/audit_date_compare.py`（静态扫描 + 双参数动态对照）。

### 9.4 维护（VACUUM）必须走维护模式

```
1. master_control.json → maintenance_mode = true
2. daemon 检测到维护锁 → 跳过所有写库任务
3. 释放当前进程的读连接
4. duckdb_vacuum_silent()
5. 关维护锁
6. 重启 daemon
```

界面对应按钮：「🛠 停Daemon→压缩→重启」（推荐）/「🧹 仅压缩」/「🚨 一键强制数据库维护」。

### 9.5 备份纪律

- 上线前必做物理备份：`data/quant_data.duckdb.bak_<版本>_<时间戳>`（daemon 必须先停）。
- 迁移/改 schema 前先用**副本**演练（参考 `tools/v30_migrate_and_verify.py` 的幂等 + 备份模式）。
- `_snapshots/` 是唯一源码快照备份（项目 git 历史较新），不要随便删。

---

## 十、调试工具箱

### 10.1 症状 → 工具

| 症状 | 工具 / 命令 |
| --- | --- |
| 某个池是空的 | UI「🔍 阵亡基因追溯」输入代码 → 看具体哪道门没过 |
| 想知道漏斗在哪一层掉得最多 | UI「🧪 扫描漏斗」 |
| 想知道战法命中但没进池 | 看 `strategy_checks`（每条战法的失败原因） |
| 战法命中数恒 0 | 按第五章「步骤 6」的五条排查 |
| 定时任务没跑 | `data/runtime/observability/daemon_task_matrix.json` + 锁文件 |
| 想知道昨晚机器在不在跑 | `data/runtime/observability/daemon_heartbeat.jsonl` 尾部 |
| 推送没收到 | `sniper.log` 推送段 → `data/push_history.json`（防刷） |
| 数据很旧 | 侧边栏 → 数据底座 → 🔍 缺失查询 |
| 接口不通 | 侧边栏 → 🧪 接口探针 |
| 体检一堆 FAIL | 是否 daemon 在跑（读库项降级是设计内行为） |
| daemon 莫名消失 | `sniper.log` 的 `ATEXIT` / `UNCAUGHT` 行 + `daemon_crash_trace.log` |
| 配置没生效 | `python -c "from core.config_manager import get_p3_intraday_screener_config as g; print(g())"` |
| 配置被人改过 | `python tools\config_snapshot.py --list` |
| 想知道某个战法胜率 | `python -m core.cli_view_recommendation` |
| 怀疑样本被脏数据污染 | `signal_log.data_quality_flags` |
| regime 闸能不能切 enforce | `python tools\regime_gate_switch_readiness.py`（0=READY / 1=NOT_READY / 2=exit_mode 不是 atr） |

### 10.2 一次性的调试脚本模板

**不要在 `tools/` 里留调试脚本**（历史上清理过 14 个一次性探针）。

```python
# 放在项目根的 _tmp_probe.py（用完删）
# -*- coding: utf-8 -*-
"""一次性探针：<说明这次要看什么>。用完即删。"""
import os, sys
sys.path.insert(0, r"D:\xiaojie")

from data.db_core import get_read_conn

with get_read_conn(read_only=True) as con:
    rows = con.execute("""
        SELECT ...
    """).fetchall()
print(len(rows))
for r in rows[:20]:
    print(r)
```

### 10.3 日志的正确读法

```powershell
# 最近的 ERROR / WARNING
Select-String -Path data\runtime\sniper.log -Pattern "ERROR|CRITICAL" | Select-Object -Last 30

# 某个任务今晚跑了没
Select-String -Path data\runtime\sniper.log -Pattern "晚间P1|晚间P5|增量同步" | Select-Object -Last 20

# 信号过滤器 shadow 统计
Select-String -Path data\runtime\sniper.log -Pattern "signal_filter\[shadow\]" | Select-Object -Last 5
```

**`ATEXIT` 行缺失 = 进程被强杀或段错误**，不是正常退出。这是排查「daemon 莫名不见了」的关键证据。

### 10.4 UI 里的调试面板

| 面板 | 用途 |
| --- | --- |
| 🔍 阵亡基因追溯 | 输入代码，看它为什么没进底仓（具体到哪道门） |
| 🧪 扫描漏斗 | 战法命中 → 黄金门禁 → 及格分 → 入池 的逐层转化 |
| 📡 大盘指数熔断 | 实时看熔断状态 |
| 📊 阵亡原因大数据透视 | 全市场死因分布（五层分级） |
| 📊 战法胜率与权重反馈 | 面板（默认折叠）：成熟度 / 明细 / 散点 / 趋势 |

---

## 十一、发布流程与版本管理

### 11.1 版本号

`constants.py :: APP_VERSION` 是版本号的唯一源头（当前实值 **`"V32.0"`**）。改版本号必须同一批完成：

- `constants.py` 的 `APP_VERSION`（源头）
- `verify_system.py` 的 P0-3 期望值（**硬编码同一字符串，漏改会让体检 FAIL**）
- `README.md` 顶部
- `CHANGELOG.md`（新增段落）
- 白皮书 / 说明书版本行

> ⚠️ **当前状态（2026-12-02）**：文档已按 V33.0 口径重写，但 `APP_VERSION` 仍为 `V32.0`（P0-3 也校验 `V32.0`）。这是**有意为之**——版本号 bump 与文档口径升级分开落地，避免「文档说 V33、代码说 V32」的静默脱节被误当成体检故障。正式发布 V33 时，按上面五项一次性同步。

### 11.2 发布检查清单（按顺序）

```
□ 1. git status 干净（或明确知道每个改动是什么）
□ 2. 静态编译 0 错误
      python -m compileall -q core data ui tools tests scripts verify_system.py
□ 3. 全量单测通过
      python -m pytest tests -q
□ 4. 全量回归通过
      python tools\_release_full_run.py         （结果看 _qa_logs/）
□ 5. 停 daemon → 全量体检
      full_health_check.bat                     （目标 verify 0 FAIL / health 0 FAIL）
□ 6. 配置快照
      python tools\config_snapshot.py
□ 7. 数据库备份
      data/quant_data.duckdb.bak_<版本>_<时间戳>
□ 8. 文档同步（README / CHANGELOG / 白皮书注册表 / 说明书）
□ 9. bump 版本号（如适用）
□ 10. 重启 daemon 并观察当晚三条晚间链（19:45 / 19:55 / 20:05）
□ 11. 次日盘前复核 verify_system.py
```

### 11.3 git 约定

```
feat(scan): ...        新战法 / 扫描链路
fix(paper): ...        模拟盘缺陷修复
fix(scheduler+verify): 调度与体检
docs: ...              文档
chore: ...             清理 / 依赖
perf/refactor: ...
```

**commit body 要写「为什么」**，不是「改了什么」。参考现有提交：

```
feat(paper): Cohort C 一次性切换 v2026-12-01A — 分数闸按实验重定、预算/熔断/止血阀/停时链路改造

U1 双刻度实验否掉了 min_signal_score=45 绝对地板（三把尺子不同源、45 线两侧同为负、
final_score 呈倒 U），改分池批内分位 20-90 带内通过（临时止血值，expires_on=P0-2）；
U2 单票预算改 clamp(1.67% x 当日在册净值, 4万, 6万)，消除固定 5 万在回撤中压穿现金底线；
...
```

### 11.4 配置变更的特殊要求

**每次改 `config.yaml` 的闸门/轮询/参数/rule_version 后，跑一次快照：**

```powershell
python tools\config_snapshot.py              # 打快照：hash + git 指针 + LKG
python tools\config_snapshot.py --list       # 查看历史
python tools\config_snapshot.py --rollback <hash8>   # 从历史恢复（重启 daemon 生效）
```

产物：`data/runtime/config_versions/<ts>_<hash8>/config.yaml` + `state/config_version.json`。

**为什么**：8 周 A/B 判卷（U18）要求能**逐字重建**当时的运行配置。没有 hash 快照，「上个月跑的是什么配置」这个问题永远答不上来。

> 本工具**不执行** `git commit` / `git tag` —— 打 tag 需人工审核后执行。

### 11.5 回滚决策树

```
线上出问题
├─ 是配置问题？
│   ├─ 是 → config.yaml 改回旧值 / config_snapshot --rollback → 重启 daemon
│   └─ 否 ↓
├─ 是单个开关（shadow/enforce/off）？
│   ├─ 是 → 改回 shadow / off（一行，无需改代码）
│   └─ 否 ↓
├─ 是代码逻辑？
│   ├─ 有 git tag → git checkout <tag> 或 git revert <commit>
│   └─ 无 → _snapshots/src_*.zip 恢复
└─ 是数据问题？
    └─ data/quant_data.duckdb.bak_* 恢复（必须先停 daemon）
```

### 11.6 文档产物（HTML / PDF）同步

`docs/` 里同名 HTML / PDF 是**排版版**，供人阅读与打印；它们由 Markdown **单向生成**，不要手工改（改了下次构建就被覆盖）。

```powershell
# 改了 WHITEPAPER.md / DEVELOPER_GUIDE.md 之后
.\_pyenv\venv\Scripts\python.exe tools\build_docs.py            # 重建 HTML + PDF
.\_pyenv\venv\Scripts\python.exe tools\build_docs.py --only wp  # 只重建白皮书
.\_pyenv\venv\Scripts\python.exe tools\build_docs.py --no-pdf   # 只出 HTML（CI / 无浏览器）
.\_pyenv\venv\Scripts\python.exe tools\build_docs.py --check    # 只校验：HTML 是否跟上 Markdown
```

| 项 | 说明 |
| --- | --- |
| 渲染目标 | `docs/小杰选股系统-白皮书.{html,pdf}` / `docs/小杰选股系统-开发指南.{html,pdf}` |
| PDF 引擎 | 本机 Chrome / Edge 的 headless 打印（找不到浏览器时只出 HTML 并打印提示） |
| 章节来源 | Markdown 的二级标题 = 一章；三级标题 = 小节；表格 / 代码块 / 引用块全部保留 |
| 打印优化 | 封面单独成页、目录单独成页、每章分页、表格与提示框不跨页拆分 |
| 校验开关 | `--check` 比对 Markdown 三级标题集合与 HTML 的 `<h3>` 集合，缺一个就报错 |

> **为什么要有这一步**：docs 下的 HTML/PDF 早先靠手工维护，很快就出现「Markdown 有 82 个小节、HTML 只剩 63 个」这种静默脱节——读者看到的和代码里的对不上。现在链条固定为 `Markdown → HTML → PDF`，`--check` 让脱节变成可见的失败，而不是悄悄发生。

---

## 十二、常见坑速查表

> 这张表里每一条都是**真实踩过**的坑，不是假设。

### 12.1 数据层

| 坑 | 现象 | 正解 |
| --- | --- | --- |
| `rolling(20).max()` 含当日 | 突破条件恒假，战法 0 命中 | `shift(1).rolling(20).max()` 或 `iloc[:-1].tail(20)` |
| 读上游不产出的字段 | `rt['vwap']` 恒 0 → 阈值永不可达 | 先从 `amount/vol` 现算，或用 `_p1_daily_vwap_series()` |
| `merge_daily_with_realtime` 污染末行 | 「近 N 日」统计把当日未收盘行算成历史 | 统计历史前先剥离末行 |
| 日期字符串比较 | 查询静默返回 0 行（不报错） | `sql_date_norm()` / `to_sql_date_param()` / `REPLACE(trade_date,'-','')` |
| `amount` 量纲 | 日线千元 vs 快照元 → 「额萎缩」误判 | 不确定就不强行否决（P2 就是这么做的） |
| `circ_mv` 单位 | 万元（120 亿 = 1,200,000） | 用常量，不要手写数字 |
| 指标陈旧化 | 增量同步后末行指标沿用旧常量 | `_needs_recompute()` 加「末行 NULL」判据 |
| `hk_vol` 恒 0 | 依赖北向的门槛 = 死条件 | 已全线移除，不要新写 |

### 12.2 配置层

| 坑 | 现象 | 正解 |
| --- | --- | --- |
| 先改 YAML 后加字段 | 死键，调参调了个寂寞 | 先加 dataclass 字段 |
| `(low, high)` 倒挂 | 策略恒假 | E 组测试兜住；写之前自检 |
| 枚举拼错 | 静默跑成另一套规则 | 白名单 + 回落 + WARN |
| 实验室覆写没屏蔽 | 测试结果随 UI 会话变化 | `XIAOJIE_DAEMON_MODE=1` |
| 配置缓存不刷新 | 改了 YAML 不生效 | `invalidate_config_cache()` 或按 mtime 自动重载 |

### 12.3 策略层

| 坑 | 现象 | 正解 |
| --- | --- | --- |
| 战法前提与 P1 互斥 | 永远 0 命中，日志看不出原因 | 登记 `counter_trend` + rescue lane |
| 观察项绕过门禁 | 弱信号直接进池 | `core > 0 或 aux >= 2`（不是 `len(hits) > 0`） |
| 清单外战法被当观察档 | 新策略静默失效 | P5 `p5_hits_are_actionable` unknown = 放行 |
| 战法异常未隔离 | 单票异常拖垮整轮扫描 | 每个战法 `try/except` 返回 `(False, "异常:...")` |
| 失败原因不可读 | 阵亡追溯看不出问题 | 每条 `return False` 带人话原因 |

### 12.4 模拟盘 / 出场

| 坑 | 现象 | 正解 |
| --- | --- | --- |
| `get_write_conn()` 当普通函数调 | `'_GeneratorContextManager' has no attribute 'execute'` | `with get_write_conn() as con:` |
| 止损位独立判定 | 按更松那条成交 + 记错原因 | 合并成 `max(...)` 再判 |
| 分批不按比例释放成本 | 最后一腿凭空多出利润 | `cost_released = 剩余 net_cost × 卖出股数 / 卖出前股数` |
| 悲观回测漏传 `exit_mode` | 门禁拿的是另一套规则的钱 | `exit_cfg_kwargs_from_paper()` |
| 半路换规则管旧仓 | 配对差分作废 | 卖出按持仓行自己的 `exit_mode` |
| 熔断冷却只在内存 | 重启即绕过熔断 | 落 `cb_state.json` |
| 监控挂主循环 | `LOOP_GAP 125.5s` → 止损漏检 | 独立线程 |
| P5 用收盘价成交 | 前视偏差 | 待执行队列 + 次日 09:35 早盘验证后买入（09:45 兜底、最晚 10:29） |

### 12.5 统计层

| 坑 | 现象 | 正解 |
| --- | --- | --- |
| 红牌表碎片字符串分桶 | 同一战法拆成 3~4 个桶 | `strategy_generations.canonicalize_many()` |
| 裸号跨代际混账 | 同一编号两个含义，方向相反 | 按 `signal_date` 判期次后折算 |
| 分腿当独立交易 | 样本放大 3 倍、胜率全错 | `position_key` Trade 级聚合 |
| T+1/T+2 重复计数 | 样本虚高、胜率稀释 | 按 `log_id` 去重 + 只用最新成熟档位 |
| 按战法均值重复 n 次算 CI | 组内方差被抹掉 → CI 偏窄 → 门禁偏松 | 用**真实逐笔** `trade_pcts` |
| 注资算成收益 | 11-18 伪 +207.9% | `paper_capital_event` 唯一 flow + TWR |
| 一年前的报告拿来比 | 口径已变 | 按 `rule_version` 分桶，不跨版本合并 |

### 12.6 运维层

| 坑 | 现象 | 正解 |
| --- | --- | --- |
| 用系统 python | 37 个 `duckdb` ModuleNotFoundError | 用 `_pyenv\venv\Scripts\python.exe` |
| daemon 在跑时跑体检 | 一堆读库 FAIL | 设计内行为；停机窗口跑 |
| UI 与 daemon 同时起 | 抢 DuckDB 写锁 | 互斥检查 / 先停一个 |
| 关机后没人拉起 | 停 3 天（2026-11-10~13 事故） | 自启计划任务 + 看门狗 |
| 进程活着但卡死 | 心跳停但进程在 | `heartbeat_watchdog.ps1` 查 DB mtime |
| 陈旧的 `TZ` 环境变量 | Windows 上 `datetime.now()` 早 8 小时 | 只在 Unix 写 `TZ`，Windows 清掉；**调度一律 `ZoneInfo("Asia/Shanghai")`** |
| 定时维护从未真正触发 | 日志只有「调度器已启动」，从无「触发定时维护」 | 见 §12.7：用 `_now_bj()`，不要 `datetime.now()` |

### 12.7 状态语义层（V32.2 新增，复发次数最多的一类）

> 完整规范见 §一·补。这里只列「见到这个现象该往哪查」。

| 坑 | 现象 | 正解 |
| --- | --- | --- |
| 用「过程」判状态 | 断点续传/库内已最新 → 单日被判失败；P1 连续多日不推进 `last_p1_ok` | 改判「库里到底有没有这一天」（`ensure_day_quality_record`） |
| 用日历今天判早盘质量 | 08:50 补建的池子曾 100% 判 `degraded`（当日行情还没出） | 早盘用 `judged_day = 最近已落库交易日`；19:45 后才严格要求当天 |
| `degraded` 当「已完成」 | 晚间重建被调度器永久跳过（`last_p1_ok` 卡住不动） | 三段式判定：窗口前完成 / 窗口后允许复判一次 / 复判后完成 |
| 转 `ok` 不清 `degraded` | 体检永远显示「最近一次为降级执行」 | `_mark_pool_quality` 转 ok 时同时清 `degraded` 与 `recheck` 键 |
| 账本凭什么一定有这一天 | 只在真下载时写账本；三条跳过路径都不写 | 读质量前先 `ensure_day_quality_record` |
| 用 `p1_cache_*.json` 文件名当数据日 | 08:59 建池用的是昨收，差一天 | 用 `pipeline_state.last_sync_ok_bj_date` |
| 缺口用工作日历算 | 长假后必产假 gaps，真缺口被淹没 | `dim_trade_calendar` 开市日；不可用时显式标注 `business_day_fallback` |
| 配置被静默收紧 | `timeout=90` 实例生效 30、`max_tokens=800` 实例生效 600 | 放宽上限 + 越界打 WARN，不做静默截断 |
| 空回复记成成功 | AI 全挂时指标全绿、日志 success=True | 空内容/兜底文案一律按截断处理，并区分「返回空」与「返回截断」 |
| 只看总数看不出被谁拦 | 「候选 16 / 买入 0」无法定位 | `_record_skip` 收口处按 reason 前缀分桶，批次尾部打漏斗行 |

---

## 十三、提交前自检清单

**复制这份清单，每次提交前走一遍。**

### 13.1 代码

- [ ] 没有在 `core/strategies/*` 里读库/发请求
- [ ] 没有新增 `duckdb.connect()`
- [ ] 所有 `get_write_conn()` 都用 `with`
- [ ] 新增的 `return False` 都带人话原因
- [ ] 突破类条件用了不含当日的窗口
- [ ] 阈值从 `cfg` 读，没有裸数字
- [ ] 新配置项：先加 dataclass 字段，再改 YAML
- [ ] 危险参数（枚举/负值/区间）有白名单 + 回落 + WARN
- [ ] 新战法：注册表 + 动作清单 + 意图登记 + 文档三处同步
- [ ] 涉及交易行为：已 bump `rule_version`
- [ ] 涉及回测口径：`stop_rule_backtest` 已同步
- [ ] **涉及状态位/告警/调度：已按 §一·补 核对三态语义与三个日期口径**（`unknown` 不得当 `ok`；早盘用 `judged_day`；转 `ok` 清 `degraded`）
- [ ] **新增「读质量」的调用点：前面有 `ensure_day_quality_record`**（账本不保证有这一天）
- [ ] **新增「判完成」的分支：`degraded` 不是「不用再做」**（窗口后要能复判一次）

### 13.2 测试

- [ ] `python -m compileall -q core data ui tools tests verify_system.py` 通过
- [ ] `pytest tests -q` 全绿
- [ ] 新增/改动的核心模块 `_self_test()` 通过
- [ ] 新战法有正例 + 反例 + 注册表断言（+ 突破类「不含当日」断言）
- [ ] 涉及开关的改动有 shadow/enforce 双模式测试
- [ ] 真实数据上验证过（不是只跑单测）

### 13.3 文档

- [ ] `CHANGELOG.md` 有新条目（含「为什么」）
- [ ] 白皮书第五章战法注册表数字已更新（如适用）
- [ ] 说明书 / 参数字典已同步（如适用）
- [ ] **改了白皮书 / 开发指南的 `.md` → 跑过 `python tools\build_docs.py`，HTML 与 PDF 已刷新**
- [ ] **跑过 `python tools\build_docs.py --check`，输出 `[同步]`**
- [ ] 新增的一次性脚本已删除
- [ ] 没有把凭据写进代码 / 文档 / commit message

### 13.4 发布（仅发版时）

- [ ] `tools/_release_full_run.py` 全绿
- [ ] 停机窗口 `full_health_check.bat` 0 FAIL
- [ ] `tools/config_snapshot.py` 已打快照
- [ ] 数据库已备份
- [ ] 版本号已 bump 并三处同步
- [ ] 重启 daemon 并观察当晚三条晚间链

---

## 十四、重写 / 移植这套系统（复刻剧本）

> **适用场景**：换语言重写、换框架重搭、或第三方只拿文档不给源码时照着实现一套等价系统。
> **唯一事实源**：白皮书 [第十四章 复刻规格](WHITEPAPER.md#十四复刻规格实现级--不给源码也能重写)。本章只讲「怎么落地」，不重复参数。
>
> **原则**：先复刻**行为**，再谈**优化**。在 14.12 验收清单全过之前，任何「我觉得这样更好」的改动都是引入未知偏差。

### 14.1 复刻的五个阶段（按依赖顺序，不能跳）

```
阶段 0 · 数据底座    →  阶段 1 · 指标与打分  →  阶段 2 · 五池战法
   → 阶段 3 · 综合分与门禁  →  阶段 4 · 模拟盘与风控  →  阶段 5 · 调度与对拍
```

**阶段 0 · 数据底座（最容易被轻视，但错了后面全错）**

- 建表至少要有：日线 OHLCV + 复权因子、`circ_mv`（万元）、`turnover_rate_f`、`vol_ratio`、`winner_rate`、`cost_5th/50th/95th`、`cyq_concentration`、`net_main_amount`、`inst_net_buy`、`high_20`、`low_60`、`atr_pct`、`ma5/10/20/60`、`ma20_slope_5`、`bias_20`、`pct_chg_5d/20d`、`max_60d_pct`、`sector_beta`。
- **必须自建派生字段的算法**（不能假设数据源给的值口径一致）：`ma20_slope_5`、`vol_spike_ratio`、`effective_turnover_rate_f` 反算、MACD 1× 归一、ATR（Wilder）。
- 三条硬门禁先写死：120 亿市值（万元）、价格>0、K 线非空。
- **验收**：任取 5 个交易日，派生字段与数据源字段逐票对齐（误差容忍见 14.12）。

**阶段 1 · 指标与打分**

- 先把白皮书 14.1 的指标字典**全部实现成纯函数**（输入 DataFrame/字典，输出标量，不读库、不发请求）。
- 再实现 P1 评分 `compute_p1_multi_dim_smooth_score`（14.3 全节）。**这是复刻最难的一块**，因为它是多维插值（源列常量 `P1_ELEVEN_DIM_SOURCE_COLUMNS` 现 15 列）+ 互斥乘数链 + 凸组合。建议先做单票快照对拍，再做全市场对拍。
- **验收**：单票 P1 分项明细逐项一致；左侧否决/四道形态闸逐条一致。

**阶段 2 · 五池战法**

- 顺序建议：P2（4 条，最简单）→ P4（17 条）→ P3（15 条，含分档）→ P5（33 条，向量化 + 防伪）。
- 每条战法写成「返回 (bool, 原因字符串)」的纯函数，原因字符串用于复盘——**复刻时也要保留原因**，否则对拍时无法定位是哪一步不一致。
- 分档（core/aux/obs）和动作档（追涨/低吸/核心/辅助/观察）必须按白皮书 5.2 / 14.5.2 / 14.7.5 实现；**「unknown=放行」这条保守默认不能省**。

**阶段 3 · 综合分与门禁**

- 综合分公式（14.8）是「同票为什么这池有、那池没有」的裁决器；`w_gene/w_burst` 档位、regime_mult、decay_factor、safety_eff、crowd_mult、p3_guard_mult 六个乘子缺一个，排序就不同。
- 黄金门禁四池口径（14.9.1）必须按 `pool_key` 固定，不能按「当前时钟」自动分阶段——旧实现就是这么错的。

**阶段 4 · 模拟盘与风控**

- 出场状态机（14.10.2）必须**先合并止损线再判定**，且一次只做一腿。分开判定会让更松的线先命中、记错原因、按更差的价成交。
- 分批成本按股数比例释放：`cost_released = 剩余 net_cost × (卖出股数/卖出前股数)`，并锁定恒等式 `Σ各腿 pnl == 整笔净盈亏`。
- 熔断冷却状态必须**落盘**（重启不能清零），否则重启即绕过熔断。

**阶段 5 · 调度与对拍**

- 定时：08:40 模拟盘初始化 → 09:26 P2 + 分池待执行队列推进（P6 09:26–10:29 首批；P5 等 09:35 验证后至 10:29；P3 10:30–14:29；P4 14:30–14:56；P2 保留既有窗口）→ 交易时段 P3 每 150 秒 → 14:31/36/41/46/51 P4 → 15:05 结算 → 18:30 T+N 回填 → 19:45 同步 → 19:55 P1 → 20:05 P5 → 20:06/20:10 P6 中线生成/喂入 → 20:12/20:15 P6L 生成/喂入 → 03:00 VACUUM。
- 对拍：跑白皮书 14.12 全清单，**全过才算行为等价**。

### 14.2 复刻时最容易写错的 12 个点（每一条都对应一个真实 bug）

| # | 易错点 | 正确做法 |
| --- | --- | --- |
| 1 | 用含当日的 bar 算突破/均线 | 突破/`high_20`/`high_10d`/结构位一律**不含当日** |
| 2 | MACD 1× 与 2× 混用 | 读入时统一折算 1×（`(diff−dea)×2` 除以 2） |
| 3 | 用普通换手率代替 `turnover_rate_f` | 缺失就反算，**绝不降级** |
| 4 | vr 缺失时按 0 处理 | 0 会误杀全池；应取 max(昨 vr,0.05) 兜底 |
| 5 | 止损三条线各自独立判定 | 合并成 `max(硬止损, 保本, 移动)` 一条再判定 |
| 6 | 分批后不复核成本 | 按股数比例释放，锁 `Σ腿=整笔` 恒等式 |
| 7 | 止损宽度用百分数当比例（4.5 vs 0.045） | 全线用小数比例，封顶参数传错要显式抛错 |
| 8 | 熔断冷却状态只放内存 | 落盘 `cb_state.json`，重启不清零 |
| 9 | 放行门禁返回 False 让人「忘了判断」 | 做成抛 `PermissionError` 的 `assert_live_allowed()` |
| 10 | P5 把「高获利 + 高位爆量」当强势 | 位置化量能四档表（14.7.3）必须按获利盘分情况 |
| 11 | 观察档信号绕过门禁进池 | 分档门禁 `core≥1 或 aux≥2`；obs 只出观察信号 |
| 12 | 历史信号按 SELL 行统计 | Trade 级聚合（`position_key` = 代码+买入日），否则样本放大 3 倍 |

### 14.3 对拍脚本的最小设计（自己写一个，别靠肉眼）

```python
# 伪代码：同一交易日、同一批候选，两套系统逐票对拍
for code in candidates:
    a = ours.score(code, day)      # 你的复刻
    b = ref.score(code, day)       # 参照实现（或白皮书手算）
    assert abs(a.final - b.final) < 0.5
    for dim in PI_DIMS:            # 11 个分项
        assert abs(a.details[dim] - b.details[dim]) < 0.5
    assert a.hits == b.hits        # 战法命中集合
    assert a.veto == b.veto        # 否决原因
```

- **先对单票，再对全池**；单票对不上时，用 14.3 的分项明细定位到具体维度。
- **先固定随机性**：任何 `rank(pct=True)`、`np.interp` 的样本集都必须同一批，否则截面分位不同、结果必然不同。

### 14.4 复刻不需要、也不应该做的事

| 不要做 | 原因 |
| --- | --- |
| 一上来就「优化」阈值 | 先等价，再优化；否则对拍永远对不上 |
| 省略「原因字符串」 | 复盘和对拍全靠它定位 |
| 省略 shadow/enforce 双模式 | 复刻的闸门直接 enforce，会因历史脏数据误杀 |
| 用真实资金验证 | 先模拟盘跑满 100 日 + 放行门禁六条全过 |

> 完整的参数、公式、判定顺序、验收清单都在白皮书第十四章。本章是「怎么按顺序落地」的施工图，两者配合使用。

---

## 十四·补、Agent 研究层（2026-12 新增，ADR-20/21）

### 14.补.1 它是什么、不是什么

- **是**：确定性主干旁边的只读研究层——3 个 agent（A1 情报侦察 / A2 个股分析师 / A3 复盘师）压缩「研究→验证→判卷」的周期。
- **不是**：下单层、仓位层、止损层；不是扫描链路的替代品；不是第二个账本。输出一律 advisory，不改 gate 数值。

### 14.补.2 三条硬边界（违反即红牌）

1. **永不写主库**：只读快照副本（`live_panel/cache/live.duckdb`，VSS 拷贝，与 daemon 无关）；自有账本写 `data/runtime/agent/`；
2. **永不进入交易判定**：卡片措辞只允许"仅研究"档；推送/简报里的 advisory 段不得被任何执行逻辑读取；
3. **单进程 + 一键关停**：`config.agent.enabled=false` 全量停；agent 代码不得被 daemon 主链路 import。

### 14.补.3 目录与文件

| 位置 | 职责 |
| --- | --- |
| `core/agent/gateway.py` | LLM 网关：OpenAI-compatible 多后端按角色路由；无配置/失败 → 模板模式，绝不抛出 |
| `core/agent/analyst.py` | A2 审查卡：本地证据组装（技术位/信号/持仓/财报/同类交易类比/新闻）→ 判词（仅研究档） |
| `core/agent/ledger.py` | 台账：`data/runtime/agent/agent_ledger.jsonl`，一卡一行（model/prompt_version/evidence_count） |
| `tools/analyze_stock.py` | A2 CLI：`python tools/analyze_stock.py <代码> [--llm] [--json] [--db X]` |
| `tools/replay_t4_baseline.py` | T4 基线判卷重放（预注册冻结 → 月度超额 → 判据） |
| `data/runtime/agent/cards/<YYYYMMDD>/<code>.json` | 审查卡落盘 |
| `data/runtime/agent/t4_prereg.json` | T4 预注册条款（跑数前冻结的时间戳证据） |

### 14.补.4 模型配置（vibe / DeepSeek / 任意 OpenAI-compatible）

两种方式，**都在不重启 daemon、不碰 config hash 的前提下生效**（网关每次调用时解析）：

```yaml
# config.yaml（可选；不改也可用环境变量）
agent_llm:
  review:    { base_url: "http://127.0.0.1:11434/v1", api_key: "local", model: "qwen2.5:14b" }   # A2 叙事
  default:   { base_url: "https://api.deepseek.com", api_key: "sk-...", model: "deepseek-flash" }  # 兜底
```

```powershell
# 或环境变量（优先级低于 config）
$env:AGENT_LLM_BASE_URL = "http://127.0.0.1:11434/v1"
$env:AGENT_LLM_MODEL    = "qwen2.5:14b"
$env:AGENT_LLM_API_KEY  = "local"
```

无配置 = 模板模式（卡片照常产出，`narrative_source=template`）；调用失败 = 降级模板，记 WARNING，不阻塞。**模型换代 = 新 cohort**，台账里旧记录不做横向比较。

### 14.补.5 日常使用

```powershell
# 第一张卡（只读，秒级）
python tools\analyze_stock.py 600079

# 带 LLM 叙事（无配置自动降级）
python tools\analyze_stock.py 600079 --llm

# T4 判卷重放（预注册先冻结，再跑月度超额）
python tools\replay_t4_baseline.py
```

### 14.补.6 agent 层验收纪律（与 U 系列同源）

- 每个 agent 上线前 shadow ≥20 个交易日；结论在样本 <100 时只写 provisional；
- 台账缺 `model` / `prompt_version` / `evidence_count` 任一项 = 审计失败；
- 引用无法解析到本地行/本地新闻库 = 该条结论无效（幻觉护栏）；
- 周判卷材料（A3）只由人签字；agent 产出**永远不自动进入任何决策**。

### 14.补.7 A1 新闻管道（`core/agent/news_scout.py`）

```powershell
python agent_worker.py --task news_poll      # 单轮抓取-去重-实体-分级-日历
```

- 数据落 `data/runtime/agent/news.duckdb`（与主库物理隔离）：`news_raw` / `news_links` / `news_events` / `ann_calendar`；
- 去重是跨来源跨轮次的标题哈希唯一约束，稳态去重率应 ≈1.0；首次轮询去重率低是正常现象；
- 实体对齐走双通道（6 位代码正则 + `dim_security` 名称 ≥3 字子串），链接都记录 method/confidence；
- 影响分级是关键词规则（可审计），**未接 LLM 分级**（未来可用 `extract` 角色加 shadow 对比）；
- 已知缺口（如实披露）：解禁/除权事件数据源缺失；候选票 5 日覆盖率需要多日轮询累积，不能用单日数据验收。

### 14.补.8 调度器（`agent_worker.py`）

| 时间 | 任务 | 说明 |
| --- | --- | --- |
| 08:30–15:30 每 30 分 + 19:00 | `news_poll` | A1 抓取轮询 |
| 08:50 | `morning_brief` | 新闻简报 + P5 名单逐票审查卡（含面板结论） |
| 08:55 | `self_think_morning` | 自思考晨会（regime + P5 候选 → 当日论点/计划） |
| 08:58 | `self_think_decide` | 对 P5 候选跑自思考闭环 → 结构化决策台账 |
| 20:12 | `self_think_panel` | 多模型共识面板（3 家表决，≥2 小仓位买入才模拟买入） |
| 20:30 | `cards_p5` | P5 名单逐票出卡（回填面板 advisory） |
| 21:05 | `self_think_nightly` | 结果回流(T+1/T+3/T+5) + 回填案例记忆 + 晚间复盘 |
| 15:06 | `daily_review` | A3 日报 |
| 周五 16:00 | `weekly_draft` | A3 周判卷材料草稿 |
| 19:01 | `calendar_refresh` | 公告日历刷新 |

- 幂等键在 `data/runtime/agent/worker_state.json`；`--once` 用于测试时强制全跑，`--task NAME` 单任务；
- 常驻模式 20 秒一查；与 daemon 并行运行、互不干扰（不 import 任何 daemon 模块、不写主库）。
- **自思考任务默认开关**：`self_think_morning/decide/nightly` 由 `SELF_THINK_USE_LLM` 控制是否启用 LLM 审议（默认模板，零计费）；`self_think_panel` 由 `MODEL_PANEL_ENABLED` 或 `config.yaml → model_panel.enabled` 控制（默认关闭，避免自动产生模型调用/计费），`start_agent_worker.bat` 已设为 `1`。

### 14.补.8a 多模型共识面板（`core/agent/model_panel.py`）

**是什么**：对一只票，向 **3 家不同厂商的顶尖模型**（默认 `claude-opus-5-5-xhigh` / `gpt-6.2-sol` / `gemini-4-neon`，走本机 vibe 网关，强制流式 SSE）独立发起结构化裁决 `{"action":"buy|watch|avoid","position_pct":0-100,"confidence":0-100,"reason":"..."}`；**≥2 家判定「小仓位买入」（buy 且仓位≤`small_max`，默认 40%）** 才记为一次「模拟买入」。解析失败/超时/占位一律弃权（不参与买入票数）；给 buy 但没给仓位也不计入（保守）。

**三段表决**：`panel_decision` 并行调用 3 模型 → `parse_verdict`（JSON 优先、中文关键词兜底）→ 票数统计（保守取同意者最小仓位）。

**接入四处（全部 advisory，不改 gate/不改仓位/不改止损）**：
1. **P5 推送**：daemon 的 `_push_top_scores("p5", …)` 只读当日面板结果缓存（`data/runtime/agent/panel_results_latest.json`，**不 import agent**），在正文追加 `多模型共识(advisory)：…` 行（`core/notification/format.py` 渲染 `panel_advisory` 字段）；面板独立摘要经 `push_system_alert_async` 推送一条 advisory（受通知总闸/企微总控/演练旁路三重约束）。
2. **审查卡**：`cards_p5`/`morning_brief` 把当日 advisory 文案写入卡片 JSON 与简报（`panel_advisory` 字段）。
3. **模拟买入接入模拟盘（长期跟踪）**：`simulate_panel_buy` 记纸面账本；`enqueue_paper_buy` 写「交接队列」`data/runtime/agent/panel_paper_queue.jsonl`（**agent 不写主库**）；daemon 在 09:26 结算挂钩 `paper_settle_pending_safe` 中经 `core/paper_trading/panel_bridge.py` 消费队列、用实时价近似成交、调用 `engine.on_signals("panel", rows)` 进 `paper_order/paper_position`，**复用现有出场阶梯与净值跟踪**（引擎池白名单新增 `panel`）。
4. **命中率观察**：`evaluate_panel_paper`（T+1/T+3/T+5）+ `record_observation` 写 `data/runtime/agent/panel_observation.json`，给出 `observing / candidate_for_weight_up / below_threshold` 建议；**样本≥30 且 T+3 胜率≥55% 才建议人工复核后小幅提权，绝不自动改权重**。

**开关与配置**（优先 `config.yaml → model_panel`，其次环境变量）：
```yaml
model_panel:
  enabled: true            # 或环境变量 MODEL_PANEL_ENABLED=1
  models: [claude-opus-5-5-xhigh, gpt-6.2-sol, gemini-4-neon]
  min_buy_votes: 2
  small_max: 40
  max_candidates: 5
  timeout_seconds: 90
```
环境变量：`MODEL_PANEL_ENABLED / MODEL_PANEL_MODELS / MODEL_PANEL_MIN_BUY / MODEL_PANEL_SMALL_MAX / MODEL_PANEL_TIMEOUT / MODEL_PANEL_MAX_CANDIDATES`。

**手动运行**：
```powershell
python tools\model_panel_run.py --code 600801          # 单只
python tools\model_panel_run.py --all-p5               # 今日 P5 名单
python tools\model_panel_run.py --all-p5 --dry         # 不联网、确定性桩
```

**红线复核**：agent 层只写 `data/runtime/agent/`（结果缓存/纸面账本/交接队列），**不写主库**；主干只在 daemon 侧消费队列时经引擎写模拟盘（单写者铁律不破）；面板结论只进 advisory 段，**不参与任何执行判定**；LLM 不可用整面板判 `no_buy`（绝不盲目买入）。

### 14.补.8b 自我进化学习闭环（`core/agent/learning.py`）

**一句话**：把"反思"接成**受控的进化闭环**——入库 → 回填结果 → 归因 → 受控提案 → 影子对比 → 漂移建议；**全程只出建议、绝不自动改生产配置**，改动必须人工复核 + 影子验证。

**四块 + 编排**：
| 模块 | 职责 |
| --- | --- |
| `core/agent/decision_log_db.py` | Agent 自有 DuckDB `data/runtime/agent/decisions.duckdb`（表 `fact_decision_log`，**不写主库、避开单写者**）。① 把 `decisions.jsonl` upsert 入库；② 从只读快照的 `signal_log` 派生"真实扫描"决策样本；③ 回填 T+1/T+3/T+5 + MAE 代理 + hit；④ 按 `strategy\|regime\|action` 归因 |
| `core/agent/proposal.py` | 归因 → **受控变体提案**：胜率映射乘法系数（55%→1.00、70%→1.15、45%→0.90），再经 `guardrails.clamp_adjustment` 夹逼（默认 ±10%/次）；样本 < min_sample（默认 20）**不提案**；写 `proposals.json`（只建议） |
| `core/agent/shadow_compare.py` | **冠军(中性) vs 挑战者(来自提案)** 反事实回放：同一批已评估样本，按两套口径决定"出手集 + 加权收益"，复用 `guardrails.should_promote` 判"是否够格晋级"（只给结论），写 `learning_state.json` |
| `core/agent/learning.py` | 编排 `run_nightly`：串起上面四块 + 漂移检查（整体基线 vs 最近窗口，掉超过阈值给回滚建议）；事件写 `guardrails_events.jsonl` |

**接入**：worker `self_think_nightly`（21:05）在结果回流后自动跑一次 `learning.run_nightly`；设 `SELF_THINK_LEARN_ENABLED=0` 可关闭。产物：`decisions.duckdb`、`proposals.json`、`learning_state.json`。

**口径与诚实边界**：
- 主指标用**扣费前的前瞻收益 + MAE 代理**（`min(t1,t3,t5)` 近似最大不利偏移）与对错；**净超额/基准需另配数据**，暂未接入，避免"看着对其实不赚钱"的错觉；
- `shadow_compare` 是**记录级反事实回放**，不是真实撮合；晋级结论仍需真实影子盘验证；
- **提案 ≠ 应用**：任何"提权/降权"都要人工签字 + 影子盘 ≥ 若干交易日无回归才落地；漂移触发的是"建议回滚/降级"，同样不自动执行。

**手动跑一次**：
```powershell
python -c "from core.agent import learning; import json; print(json.dumps(learning.run_nightly(), ensure_ascii=False, indent=1, default=str))"
```

**与"评估做成真的"的关系**：这是"第 1、2 步"——先让决策有样本、结果可回填、归因可量化、提案受控、验证可回放。真正的"评估地基"(lookahead/survivorship/成本/多测)与"风控资金管理"仍是更大的杠杆，见白皮书 ADR-24 与第十三章诚实条款。

### 14.补.8c 自我进化（净超额 / 影子门禁 / regime 联动 / 网页端）

- **净超额（`decision_log_db.py`）**：`evaluate_outcomes` 除 T+1/3/5、MAE 代理、hit 外，还计 **成本**（`_est_cost_pct` = 佣金~0.03%×2 + 印花~0.10% + 滑点(读 `slippage_ledger` 的 `avg_slip_pct`)，封顶1%）与 **基准推进**（沪深300 `000300.SH` 前瞻收益，`_bench_from_con` 一次只读快照批量算），产出 `cost_pct / t3_net_ret / bench_t3_ret / excess_t3_ret`；`summary()`/`net_stats()` 给出扣费净均值与**净超额胜率**。
- **影子门禁（`shadow_gate.py`）**：每晚把当日净超额记入 `shadow_gate_state.json`（按日期幂等）；**累计 ≥20 个交易日且近期净超额为正**才 `eligible`；`apply(patch, confirm=令牌)` 在门禁通过 + 令牌正确时，把"策略权重乘数"写 **`config_override.json`**（覆盖文件），**绝不改 config.yaml、不碰主库**。令牌由 `expected_token()` 生成（网页展示）。
- **regime/仓位联动（`regime_link.py`）**：`policy_for_regime()`（仓位上限/是否可买/置信度门槛）× 提案权重乘数 × 影子门禁 → `regime_advisory.json`（advisory，需门禁+人工确认才可落 override）。
- **接入**：`learning.run_nightly` 增加 ⑦记录影子日、⑧生成 regime advisory；产物 `shadow_gate_state.json` / `regime_advisory.json` / `config_override.json`。
- **网页端（`live_panel`）**：`queries.evolve_view()` + `GET /api/evolve` 展示全貌（决策样本/净超额/影子门禁进度/提案/regime advisory）；`POST /api/evolve/apply` 是**唯一写接口**，严格受限——只写 agent 覆盖文件、需门禁 eligible + 人工令牌，**不写主库/不改 config.yaml/不进交易判定**；网页"自我进化"卡片含"人工确认并落 override"按钮（点按会要求输入令牌）。
- **手动**：`python -c "from core.agent import learning; learning.run_nightly()"`；网页打开 `http://127.0.0.1:8787` 看"自我进化"卡片。

### 14.补.8d 单写者工程化 + DB 健康监控（不换库，把单写者做扎实）

**背景**：DuckDB 是"单写进程"（不是单线程）。本系统已用"单写者 + 快照读 + 交接队列"绕开约束；本节把这条**单写者模式**工程化并**可量化**，用来回答"写到底会不会拖慢盘中"，而不是凭感觉换库。

- **唯一写入口**：所有写都收敛到 `store.write_transaction`（进程内 `_write_lock` + 写连接）与 `data/db_core.get_write_conn`（跨进程写连接 + 撞锁退避 `_duckdb_write_with_lock_retry`）。不要在任何别处新开写连接（否则触发 `another program is using the database` 双写）。
- **写路径指标（`data/db_core/_write_metrics.py`）**：在唯一写路径埋点——**排队等待**（`lock_wait`: count/avg/max/pending）、**事务时长**（`tx`: count/avg/max/slow_count）、**连接打开时长**（`conn_open`，反映撞锁/占库）、**撞锁重试**（`lock_retry`）。线程安全、零重依赖、**永不抛异常**（内部全 try/except），可无脑插热路径。指标节流（默认 5s）落盘 `data/runtime/state/db_write_metrics.json`。
- **慢写护栏**：事务时长 ≥ `DB_SLOW_TX_MS`（默认 3000ms）记为慢写并计入 `slow_count`（不改业务，只计数）。
- **维护**：daemon 已有晚间 `CHECKPOINT+VACUUM`（`_evening_vacuum_pipeline`，停 daemon 做 EXPORT/IMPORT 强压缩）；写连接设 `wal_autocheckpoint='64 MB'`。本节另在网页展示主库/WAL/快照体积，便于及早发现膨胀。
- **网页端（`live_panel`）**：`queries.db_health()` + `GET /api/db` 只读展示"写等待均值/峰值、排队中、事务均值/峰值、慢写次数、撞锁重试、主库/WAL/快照体积"；`index.html` 新增"DB 健康 · 单写者"卡片。**只观测，不写库**。
- **判读**：写等待均值长期 ~0、无慢写/无撞锁 → 单写者绰绰有余；若 **写等待峰值/慢写频繁**出现 → 再考虑把"写"进一步收口（批量、短事务、把热小表拆到 SQLite WAL），而**不是一上来就换库**。

### 14.补.9 P5 治理：预算闸 + golden quiz

- 预算：`AGENT_BUDGET_CALLS_PER_DAY`（默认 200）、`AGENT_BUDGET_TOKENS_PER_DAY`（默认 200 万）；超限拒答（对 agent fail-closed），用量写 `data/runtime/agent/gateway_usage.jsonl`；
- 季度考卷：`python tools/agent_golden_quiz.py [--apply]`
  - A2：100 笔已平仓交易的历史切片判词 → 命中率 ≥55% 且 n≥60 才 pass（不足只标 provisional）；
  - A1：稳态去重率 ≥95% + 链接自洽 100%（人工抽检 20 条另导出，不计分）；
  - A3：草稿 `self_check` 数字与库内重算 100% 一致；
  - `--apply` 把结论写 `data/runtime/agent/agent_status.json`（active / provisional / downgraded）。

### 14.补.10 接 vibe（本机 OpenAI-compatible 端点）

```powershell
# 方式一：环境变量（临时生效）
$env:AGENT_LLM_BASE_URL = "http://127.0.0.1:9182/v1"
$env:AGENT_LLM_MODEL    = "<你在 vibe 里选的模型 id>"
$env:AGENT_LLM_API_KEY  = "local"

# 方式二：config.yaml 的 agent_llm 段（长期生效，结构见 14.补.4）
```

联调注意（都踩过的坑）：
- 网关载荷必须显式 `stream: false`——本机端点默认流式 SSE，不关会 JSON 解析失败静默降级；
- 端点若返回占位内容（如只有 "hi"），说明选中的是默认/占位模型，换真实模型 id 即可；
- 冷启动首次调用接近 5 秒超时线，偶发降级属正常，重跑即成。

### 14.补.11 全能源看板（`live_panel/`，2026-12-30 起 ERA4 四层决策布局）

```powershell
C:\Python312\python.exe live_panel\server.py --host 127.0.0.1 --port 8787
# 或 live_panel\start_panel.bat → http://127.0.0.1:8787（VSS 快照，daemon 无感）
# 注意：项目内置 _pyenv/venv 未安装 fastapi/uvicorn，看板服务必须用 C:\Python312\python.exe 启动
```

**2026-12-30 ERA4 现行布局（四层，按 CSS `order` 排列）**：

| 层 | 卡片 | 数据源 / 口径 |
| --- | --- | --- |
| 状态条 | 顶部健康徽标（O3）+ 5 芯状态 | 实时观测护照 + 门禁护照双轨；daemon 心跳 / H1 / 熔断 / 闸门 / 学费熔断 |
| ① 决策层 | 资金曲线 / 持仓明细（含 R 倍数）/ 仓位与风险使用率 / 退出计划 R 倍数 / 成本滑点交易质量 / 双轨数据护照 / 实时市场宽度 | `paper_equity_daily`（含 `cash_pct`/`risk_heat_pct`）、`paper_position`（`stop_width_pct`/`atr_pct`/`leg1_price`/`leg2_price`/`breakeven_price`）、`paper_order`（`commission`/`stamp_tax`/`transfer_fee`/`r_multiple`/`mfe_pct`/`mae_pct`/`mfe_capture_ratio`）、`slippage_ledger.json`、`data_passport_current.json`、`rt_breadth.json` |
| ② 市场与执行层 | 市场热度（最强 TOP6 + 最弱 BOTTOM6 + 近1周/近1月）/ 宏观政策行业情报（重要性 TOP5 + 折叠）/ 分桶归因 + 板块资金流 / 成交明细 / 今日被拦（原因分布 TOP5 + 明细折叠）/ 隔夜名单 P5 | `heat_rt.json` + `_sector_period_returns()`、`news.duckdb`、`paper_sleeve_attribution`、`daily_data × dim_security`（`net_main_amount`）、`paper_order`、`signal_log`、P5 JSON |
| ③ 研究与复盘层 | 上帝视角（持仓体检 + 今日动作）/ 战法体检（折叠） | `agent_view`、`judge()`（闸门/信号账本 vs 模拟盘账本） |
| ④ 诊断层 | 运行诊断 · DB / Agent（默认折叠，展开才加载） | `db_health()`、`agent_view()`；只观测、不写库 |

**已移除 / 降级的鸡肋**：热股榜（实时成交额前 10，无用）、自我进化整卡（按钮长期 disabled）、DB 健康与 Agent 主卡（并入折叠诊断层）、新闻平铺 23 条（改重要性 TOP5）、今日被拦平铺 40 条（改原因分布）、「双账本 E2 口径」等黑话与模板话术。

- **接口（全部只读，防御式降级）**：`/api/status /api/overview /api/activity /api/market /api/heat /api/news /api/agent /api/judge /api/db` + ERA4 新增 `/api/risk`（仓位/退出/护照/宽度）、`/api/cost`（费用/滑点/交易质量）、`/api/attribution`（四桶/板块资金流）；唯一写接口仍是 `/api/evolve/apply`（严格受限，非主链路）。
- **分频刷新（O1）**：高频 10s（status/overview/heat/risk）｜中频 60s（activity/market/cost/attribution）｜低频 300s（news/db/agent）；折叠卡片展开才发请求；空卡自动隐藏；折叠状态存 `localStorage[xj_collapse_v1]`。
- **诚实口径**：`sw_sector_daily` 陈旧、`hithink` 热股榜脏、`raw_daily_quotes.net_main_amount` 全空等事实继续在页脚披露；市场宽度不再读空的 `hithink_special_limit_break_pool` 与停更涨停池，改由 `daily_data` / 腾讯实时行情自算。
- **排查**：接口全 200 但页面空白 → 先开 F12 看 JS 错误；`node --check` 可校验内联脚本（抽取 `<script>` 段）；再跑 `python tools\analyze_stock.py <代码>` 确认快照库本身可读。

> 章程与落地记录：白皮书 ADR-20 / ADR-22 / §15.7；开发指南 §14.补.12 / §16.6。

---

### 14.补.12 ERA4 实时观测与双轨护照（2026-12-30）

> 本节只动 `live_panel/` 只读观测层与 `config.yaml` 的 Tushare token 恢复，**不改任何选股评分 / 战法阈值 / 买卖规则 / 风控参数**；Freeze v3 基线红线不动。

| 文件 | 职责 |
| --- | --- |
| `live_panel/rt_breadth.py`（新增） | 盘中 09:20–15:05 每 120 秒并发采样 `dim_security` 全市场 5932 只（腾讯行情 `qt.gtimg.cn`，60 只/批、6 线程）；用行情源 f[47]/f[48] 涨停价/跌停价判涨停/跌停/炸板，结合 `daily_data` 近 30 日历史回溯连板梯队与昨涨停今溢价；缓存 `cache/rt_breadth.json`；后台线程异步刷新，不阻塞看板轮询 |
| `live_panel/heat_rt.py` | 删除热股采样与 `hot_stocks`；仅保留行业抽样热度与涨停数由实时宽度覆盖 |
| `live_panel/queries.py` | 新增 `_sector_period_returns()`（5/21 日行业市值加权日收益累乘）、`risk_snapshot()`、`cost_snapshot()`、`breadth_snapshot()`、`passport_snapshot()`、`attribution_snapshot()`、`_dict_rows()`；`heat()` 输出 `sectors_best/worst` + `pct_5d/pct_21d`；`overview()` 持仓增加 R 倍数等字段；`news_feed()` 增加 importance 排序 |
| `live_panel/server.py` | 新增 `/api/risk` `/api/cost` `/api/attribution` |
| `live_panel/static/index.html` | 四层布局、按卡分频、双轨护照、实时宽度、健康徽标、折叠记忆、空卡隐藏、移动端适配 |

**双轨数据护照契约（必须分清，禁止混用）**：

| 轨道 | 来源与文件 | 权限语义 | 何时更新 |
| --- | --- | --- | --- |
| 门禁护照（权威） | `data/runtime/state/data_passport_current.json`，daemon `_save_current_data_passport()` 基于收盘 `daily_data` 写 | `evaluate_passport(expected_trade_date=today)` 输出 `buy/watch_only/data_insufficient`，决定模拟盘能否开仓；日期不匹配即 fail-closed | 08:50 / 19:45 晚间同步成功后 / 20:22；今日日线未落库前保持昨日日期，禁止用实时行情放行 |
| 实时观测护照 | `live_panel/cache/rt_breadth.json` 的 `rt_passport` 字段，腾讯全市场行情自算 | `allow_buy: null`、`observation_ok: true/false`；**仅供盘中观察，永不替代门禁** | 交易时段每 120 秒 |

**运维注意**：
- 门禁护照误报 `DATA_INSUFFICIENT:coverage=1.0000<0.9500` 是 `evaluate_passport()` 把 `DATE_MISMATCH` 归为 `incomplete` 的副作用；面板层仅过滤该误导文案不改判定，并在 `gate_pending` 时标黄「待当日落库」。
- 若 `config.yaml` 的 `tushare.token` 为空，daemon 会把交易日误判为非交易日并跳过 P3/P4/P5 与晚间链；恢复后交易日历缓存 `data/runtime/state/sniper_trade_cal_cache.json` 会更新为当日 `is_open=true`。**不要把 Token 明文写进任何文档或提交到 Git**（`config.yaml` 已在 `.gitignore`）。

---

## 十四·补二、可用性收口（2026-12-17：UI 主题化 / 首屏提速 / 快照回退 / 通知分片 / 票源口径）

> 本节对应白皮书 **ADR-27**。**全部只动表现层与健壮性，不改任何选股评分 / 战法阈值 / 买卖规则 / 风控参数。**

### 14.补二.1 新增/改动模块地图

| 关注点 | 文件 | 要点 |
| --- | --- | --- |
| UI 主题 | `ui/theme.py`（新增） | `inject_theme/hero/kpi_row/section_header/pill_row/note/skeleton/read_source_banner`；统一深色玻璃卡、Hero、胶囊、骨架屏 |
| 原生控件深色 | `.streamlit/config.toml` | `[theme] base="dark"`，`st.dataframe/metric/tabs` 随之变深 |
| CSS 统一出口 | `ui/ui_components.py` | `inject_custom_css()` 委托到 `theme.inject_theme()`（去旧浅色 CSS） |
| 首屏骨架 | `ui/app.py` | `st.empty()` 占位 + `theme.skeleton()`；真实 Hero 渲染前 `_boot_ph.empty()` 清骨架 |
| 懒建表 | `ui/app.py` | `init_or_ensure_tables()` → `_ensure_a_share_tables_lazy()`（首屏后执行一次） |
| 只读冷却/快照回退 | `data/db_core/_connection.py` | `get_read_conn_singleton`：跨进程占库冷却 + 主库被独占时回退 `live_panel/cache/live.duckdb`（只读） |
| 快照来源对外 | `data/db_core/__init__.py` | 导出 `get_read_source()` / `snapshot_db_path()` |
| 通知长度 | `core/notification/core.py` | `_MAX_MARKDOWN_CONTENT_BYTES=4000` + `_truncate_markdown_bytes()` + `split_markdown_utf8()` |
| 发送层兜底 | `core/notification/gateway.py` | `_send_markdown_sync` / `_send_system_markdown_sync` payload 前字节截断 |
| 归因长文 | `core/paper_trading/attribution.py` | `notify_attribution_report` 改为 `split_markdown_utf8()` 分片发送 |
| 票源统一一致性 | `core/scan/pipeline.py` / `core/scan/intraday_snapshots.py` | `save_signal_log()` 返回 bool；`__paper_ok__` 改为落库成功后才打标（失败打 `__paper_persist_failed__`） |
| 展示口径对齐 | `core/scan/pipeline.py` | P4「建议最低分」= `min_pass + _p4_phase_bar`；未达门槛主池行打 `__paper_below_official__`（纯展示） |
| 拦截日志 | `auto_sniper_daemon.py` | 「票源统一(enforce)：拦 X / 共 Y（非官方=A 域外=B）」 |

### 14.补二.2 环境变量开关（全部有默认值，可回滚）

| 变量 | 默认 | 作用 |
| --- | --- | --- |
| `XJ_READ_LOCK_COOLDOWN_SEC` | `3.0` | 主库被其它进程占库时的只读冷却窗口（`0`=关闭该行为） |
| `XJ_READ_SNAPSHOT_FALLBACK` | `1`（开） | 主库被独占时是否回退到 live_panel 快照库；`0` 关闭 |
| `XJ_SNAPSHOT_DB` | `live_panel/cache/live.duckdb` | 快照库路径覆盖 |
| `XJ_SNAPSHOT_MAX_AGE_SEC` | `600` | 快照 mtime 超过该值判陈旧、不用于回退 |
| `XJ_SNAPSHOT_IDLE_CLOSE_SEC` | `5.0` | 快照连接空闲多久释放句柄（避免卡住 live_panel 每 60s 的 `os.replace`） |
| `XJ_SNAPSHOT_ROTATE_SEC` | `8.0` | 快照连接最长持有时长，到期轮换 |

### 14.补二.3 怎么改、怎么测、怎么发

- 改 UI：优先在 `ui/theme.py` 加组件/颜色，不要在页面里写裸 CSS 常量；浅色十六进制色一律换深色友好等价（`rgba(255,255,255,.04x)` / `rgba(148,163,184,.1x)` 等）。
- 改通知：任何 markdown 正文都走 `_truncate_markdown_bytes()`（按字节，非字符）；长报告用 `split_markdown_utf8()` 分片，不要靠截断丢内容。
- 改模拟盘买入口径：`__paper_ok__` 只在 `save_signal_log()` 返回 `True` 后打；`on_signals` 全程只吃内存行、不查 `signal_log`，**不要**在买入口再引入 DB 读，否则重新引入时序竞态。
- 测试：`.\_pyenv\venv\Scripts\python.exe -m pytest tests -q`（当前 332 passed）。
- 重建排版：`.\_pyenv\venv\Scripts\python.exe tools\build_docs.py`；只校验不同步用 `--check`；只白皮书用 `--only wp`；只出 HTML 用 `--no-pdf`。

### 14.补二.4 纪律

- **单写者不破**：UI 与 daemon 仍互斥；快照回退只是让 UI 在 daemon 运行时「可只读看盘」，不改变「写只能有一个进程」。
- **镜像不改事实**：展示口径对齐（建议最低分=交易门槛）只影响「看」，不影响「买」；`__paper_below_official__` 是纯展示标记。
- **一致性>数量**：宁可因 DB 抖动少买（落库失败不买），也不买一个 signal_log 里没有的票。

---

## 十四·补三、验证层与事件/智能体增强（P0/P1/P2，2026-12-17）

> 对应白皮书 ADR-28、CHANGELOG 2026-12-17 条。全部为只读/影子/新增，不触碰扫描/评分/买卖/风控；agent 仍 advisory、不进下单。

### 14.补三.1 P0 地基（预注册 / 数据契约 / 统计学考卷 / 状态桥）

| 模块 | 作用 | 要点 |
| --- | --- | --- |
| `core/validation/preregistration.py` | 预注册账本（append-only JSONL） | 写死假设+判据+策略/参数/config_hash/rule_version/样本区间；`check_preregistered` 不匹配/区间不覆盖/创建晚于评估 → False |
| `tools/preregister.py` | CLI：`--register` / `--list` / `--verify` | 先登记再评估；校验门禁 `preregistered` 项 |
| `core/validation/data_contract.py` | 数据契约 | news / financials / industry / heat：新鲜度/去重率/覆盖率/非空率；required 源不达标 → passed=False |
| `core/validation/quiz_stats.py` | 考卷统计学判据 | 多数类 baseline + 按信号日聚类 bootstrap + Wilson CI + 独立日；A2 考卷已接入 |
| `core/validation/release_bridge.py` | 门禁状态桥 | 写 `data/runtime/state/release_gate_latest.json`；`is_live_allowed_from_state` fail-closed |

### 14.补三.2 P1 新闻实质性

- 事件本体 `core/agent/event_ontology.py`：21 类事件 × direction/strength/impact；源分级 A（权威公告）/B（媒体）/C；
- 结构化抽取 `core/agent/event_extraction.py`：规则 + LLM 输出 schema 校验（非法拒绝）；
- `news_scout`：schema 扩展 + 幂等 ALTER 迁移 + 权威公告源适配器（`XJ_ANNOUNCE_URL`，未配置即空）+ `first_seen_at` point-in-time；
- `analyst._news`：point-in-time（`coalesce(first_seen_at, published_at)`，7 天窗口按 as_of 计算，防回填泄漏）；
- 避雷 veto：`core/validation/veto_shadow.py` + `tools/news_veto_shadow.py`（只读反事实回放，不自动 enforce）；
- 事件特征：`core/validation/event_features.py`（in vs out 期望差 + t + deflated 门槛）。

### 14.补三.3 P2 智能体岗位（可核对）

- `core/validation/gate_translation.py`：门禁翻译（缺什么证据 → 下一步动作）；
- `core/validation/red_team.py`：红队审计（lookahead / 重复 / 集中 / 过拟合 / 口径 / 基准 / 幸存者 / 挑窗口）。

### 14.补三.4 怎么用

```powershell
# 预注册 → 评估 → 写状态
python tools\preregister.py --register --hypothesis "P4-06 有效" --criteria '{"min_trades":80}' --strategy P4-06 --sample-start 2026-09-01 --sample-end 2026-12-17 --rule-version v2026-12-01A
python tools\validate_release.py --strategy P4-06 --start 2026-09-01 --end 2026-12-17 --include-oos --n-trials 1 --write-state
python tools\news_veto_shadow.py --strategy P4-06 --lookback-days 5
python tools\agent_golden_quiz.py
```

---

## 十五、附录

### 附录 A · 常用命令速查

```powershell
cd D:\xiaojie
$env:PYTHONPATH = "D:\xiaojie"
$PY = ".\_pyenv\venv\Scripts\python.exe"

# ---------- 开发 ----------
& $PY -m compileall -q core data ui tools tests verify_system.py
& $PY -m pytest tests -q
& $PY core\paper_trading\risk_gate.py               # 模块自检
& $PY -m core.cli_view_recommendation               # 战法胜率建议

# ---------- 体检 ----------
& $PY verify_system.py                               # 16 项 P0（停机窗口跑才完整）
& $PY tools\system_health.py                         # 运行中巡检
full_health_check.bat                                # 停机窗口全量

# ---------- 回归 ----------
& $PY tools\_release_full_run.py
& $PY tools\_test_exit_ladder_v3.py
& $PY tools\_test_paper_trading.py
& $PY tools\replay_signal_filter.py --full
& $PY tools\make_qa_db.py                            # 隔离 QA 库

# ---------- 治理 ----------
& $PY tools\config_snapshot.py                       # 打快照
& $PY tools\config_snapshot.py --list
& $PY tools\config_snapshot.py --rollback <hash8>
& $PY tools\build_docs.py                            # 文档 Markdown → HTML → PDF
& $PY tools\build_docs.py --check                    # 校验 HTML 是否落后于 Markdown
& $PY tools\regime_gate_switch_readiness.py          # 0=READY
& $PY tools\heartbeat_watchdog.ps1 -DryRun           # （PowerShell）

# ---------- 运维 ----------
start_server.bat                                     # UI（与 daemon 互斥）
start_daemon_24x7.bat                                # 守护（先体检后看门狗）
start_daemon_24x7.bat --skip-verify                  # 停机数据滞后期受控绕过
start_manual.bat                                     # 手动模式（Ctrl+C 即停不重启）

# ---------- 实验 ----------
streamlit run run_lab.py                             # 策略实验室
```

### 附录 B · 模块自检清单（哪些模块有 `_self_test`）

```powershell
# 一键全跑（无副作用的那些）
$mods = @(
  "core\paper_trading\fees.py", "core\paper_trading\schema.py",
  "core\paper_trading\store.py", "core\paper_trading\engine.py",
  "core\paper_trading\reporting.py", "core\paper_trading\daemon_hooks.py",
  "core\paper_trading\risk_gate.py", "core\paper_trading\honest_report.py",
  "core\paper_trading\attribution.py", "core\paper_trading\governance.py",
  "core\strategy_intent.py", "core\red_card_gate.py",
  "core\strategy_generations.py", "core\p1_front_gate.py"
)
foreach ($m in $mods) { Write-Host "=== $m ===" -ForegroundColor Cyan; & $PY $m }
```

> 注意：`store.py` / `engine.py` 的自检用内存或隔离库；如果某个模块自检需要生产库，**先停 daemon**。

### 附录 C · 新建文件放哪里

| 要做的事 | 放哪里 | 命名 |
| --- | --- | --- |
| 新战法 | `core/strategies/<池>_screener.py` 内新增函数 | `_strategy_<形态名>` |
| 新组合闸门 | `core/paper_trading/risk_gate.py` | `<name>_gate` |
| 新出场规则 | `core/paper_trading/exit_rules_v3.py`（纯函数） | `decide_*` |
| 新数据同步 | `data/fetcher/` | `_<name>_sync.py` |
| 新运维工具 | `tools/` | `<用途>.py`（**不要** `_tmp_` 开头留在仓库） |
| 新的一次性探针 | 项目根 `_tmp_probe.py` | 用完即删 |
| 新测试 | `tests/test_<模块>.py` | `test_<行为>` |
| 新文档 | `docs/` | 大写 + 日期（如 `EXP_U9_..._20261201.md`）；若要出 HTML/PDF，跑 `tools/build_docs.py` |

### 附录 D · 本文档与其他文档的分工

| 你想知道 | 看 |
| --- | --- |
| 为什么这样设计 / 当前状态 / 已知限制 | [WHITEPAPER](WHITEPAPER.md) |
| **复刻规格（不给源码也能重写）** | [WHITEPAPER](WHITEPAPER.md) 第十四章 |
| **怎么改代码 / 怎么测 / 怎么发布** | **本文** |
| **怎么从零重写 / 移植一套等价系统** | **本文第十四章** |
| 每一条战法的具体参数 | [USER_MANUAL](USER_MANUAL.md) 第六~十章 |
| 参数中文名与默认值 | [USER_MANUAL](USER_MANUAL.md) 附录 + `ui/strategy_lab_labels.py` |
| 数据库字段 | [FIELD_CONTRACT](../core/FIELD_CONTRACT.md) |
| 模块拆分前后的公开符号 | [SHIM_API](../SHIM_API.md) |
| 换机部署 | [DEPLOY_NEW_MACHINE](../DEPLOY_NEW_MACHINE.md) |
| 出场阶梯 v3 的唯一事实源 | [PLAN_EXIT_LADDER_V3](PLAN_EXIT_LADDER_V3_20261127.md) |
| 判卷（第 8 周） | [VERDICT_TEMPLATE_U18](VERDICT_TEMPLATE_U18_20261201.md) |
| 双周体检 | [BIWEEKLY_CHECK_U19](BIWEEKLY_CHECK_U19_20261201.md) |

### 附录 E · 给「三个月后的自己」的五句话

1. **如果你想把某个战法删掉**：先看 `strategy_intent.REGISTRY`，再查 `signal_log` 里它的样本量，最后看 `go_live_gate.json` 里它是不是红牌。**不要凭感觉删。**
2. **如果你想把某个阈值放松**：先画分层表。U1 的教训是「45 分以下更差」这个直觉是错的。
3. **如果你想提速某个轮询**：先做归因。U9 的教训是「止损流血」的 95% 来自跳空，不是轮询滞后。
4. **如果你觉得「样本差不多了」**：数独立信号日，不要数笔数。349 笔落在 22 天里 = 22 个样本。
5. **如果你想把系统推上真钱**：`assert_live_allowed()` 会拦你。它不是障碍，它是**唯一在你不冷静时还保持冷静的东西**。


---

## 十六、2026-12-19/20 策略重构与模拟盘清零运维卡

### 16.1 现行编号约定（新增/删除策略必读）

- 现行原子战法总数 **70**：P2 01–04（4）、P3 01–15（15）、P4 01–20（20）、P5 01–31（31）；P6 01–03、P6L 01–04 不参与 P2–P5 原子编号。
- 2026-12-19 删除旧 P5-07/08/09/17/18（长期为负），其余 P5 连续重编号；详细旧→新映射见 `docs/STRATEGY_RESEARCH_REVIEW_20261220.md` 与白皮书第十五章。
- 修改策略后需同步：`core/strategies/p*_screener.py`、`core/strategy_catalog.py`（断言数量）、`core/paper_trading/strategy_labels.py`、`core/strategy_intent.py`、`tests/test_p5_postmarket_screener.py` / `tests/test_strategy_intent.py`，然后跑 `pytest tests -q`。
- `config.yaml → strategies.disabled_ids` 当前为 `[]`：已删除的负策略直接从代码删除，不再挂停用清单；保留策略中有证据为负时仍先用 `disabled_ids` 停新开仓、再走归档流程。

### 16.2 模拟盘清零（2026-12-20 已执行）

```powershell
# 仅在 daemon/supervisor 停止后执行（DuckDB 单写者）
.\_pyenv\venv\Scripts\python.exe tools\reset_paper_simulation.py --confirm --start-date 20261221
```

- 清零范围：模拟盘账本（`paper_position` / `paper_order` / `paper_equity_daily` / `paper_pending_signal` / `paper_capital_event`，账户本金复位 3,000,000、`trading_day_index=0`、`start_date=20261221`）；旧信号/策略统计 9 表（`signal_log` / `signal_strategy_ledger` / `signal_pnl` / `signal_scorecard` / `strategy_effectiveness` / `signal_log_quarantine` / 两张 tscode 备份 / `p3_first_trigger_snapshot`，保留表结构并重建 `signal_log_uk_v29` 索引）；paper `_push/_backfill`、`strategy_audit`、`strategy_brief_push`、`strategy_effectiveness_*`、`strategy_weight_recommendation`、`strategy_stop` / `project_stop` / `intraday_breaker` / `cb_state` 状态文件；`go_live_gate` 重置为无样本、`allowed=false`（不放行真钱）。
- 观察期约 2 个月（至 2027-02-20 前后），期间不改权重/阈值/风控参数，继续模拟仓运行与每日企微推送。

### 16.3 每日 P2–P6 推送检查

- 买入/卖出：`core/paper_trading/engine.py` 的 `_notify_paper_buys_safe` / `_notify_paper_sells_safe` 覆盖 `p2/p3/p4/p5/panel/p6_midterm/p6_longterm`。
- 每日 15:10 盘后复盘：`core/notification/paper_review.py` 的 `build_payload()` 输出 `positions`/`n_positions`，`format_paper_review()` 渲染「📦 当前持仓（P2–P6）」并按 P2/P3/P4/P5/P6中线/P6长线分组；自检：`python -m core.notification.paper_review`。


### 16.4 观测治理层接口与运维

- 模块：`core/observation/{passport,evidence,market_snapshot,strategy_cards,hot_rank,ai_research}.py`。
- 数据护照字段：`source/source_time/fetched_at/trade_date/adjustment/coverage_ratio/fallback_used/missing_fields/missing_reason/quality_status`；策略：覆盖率不足、过期、缺失字段、质量异常或未声明回退来源均不得进入 `buy` 权限。
- 模拟盘接入：`core/paper_trading/engine.py` 在入场分数闸前读取信号 `data_passport` 或当前护照；不通过写 `DATA_PASSPORT:*` skip 流水。兼容旧数据默认只对已带护照/当前护照生效；严格模式设 `XJ_DATA_PASSPORT_STRICT=1`，缺失护照也拦。
- 信号接入：`data/signal_logger.py` 写 `data/runtime/state/data_passports.jsonl` 并记录证据生命周期 `candidate`；证据状态机及版本快照见 `evidence.py`。
- 复盘接入：`core/notification/paper_review.py` 的 payload 新增 `data_passport` / `market_snapshot`，消息输出数据状态和市场快照摘要。
- 运维命令：`python tools/strategy_cards.py`（70 卡片 JSON/Markdown）、`python tools/market_snapshot.py`（市场快照）、`python tools/ai_research.py providers|prompt|run`、`python tools/hot_features.py`。
- 策略卡片文件：`docs/STRATEGY_CARDS.md`、`data/runtime/state/strategy_cards.json`。



### 16.5 观测第二轮接口、页面与调度（2026-12-21）

- 状态分类：`from core.observation.data_status import classify_data_state, data_status_summary`；与 `no_signal` 分离的异常/缺失状态不计数为无信号。
- 市场环境：`core.observation.market_context.build_market_context(rows, ...)` + `save_context/load_context/format_context`；daemon 20:22 在晚间链结束后生成 `data/runtime/state/market_context.json`。
- 数据源健康：`core.observation.data_sources.get_source_health / record_source_result / test_connection / format_health_report`；CLI `python tools\data_source_health.py --json`；UI 页面 `ui/pages/5_数据源健康.py`。密钥只显示是否配置，不输出明文。
- 调度：20:22 `_job_observation_market_context`，20:28 `_job_observation_strategy_cards`；仅观测，写 `data/runtime/state/market_context.json`、`market_snapshot.json`、`strategy_cards.json` 与 `docs/STRATEGY_CARDS.md`。
- 策略卡片：`tools\strategy_cards.py` 自动读 `go_live_gate.json` 红牌与 `strategy_audit.json` 统计；无样本/统计缺失不判为有效。
- 编号代际：ERA3 起点 20261221，映射 33 键；`canonical_for_era` 走三代链，`strategy_audit` 不再 `or [sid]` 兜底。


### Freeze v2 / PLAN_UPDATE_20261221 验收（2026-12-21）

### 16.5 PLAN_UPDATE_20261221 实施与验证

- 阶段 A：`python tools/config_strategy_id_scan.py` / `verify_system.py` P0-17；`python tools/upgrade_guard.py --json` 必须输出 frozen==current；`docs/UPGRADE_FREEZE_20261221.md` 唯一 config_sha256。
- 阶段 B：`paper_sleeve_attribution` 每日结算落四桶；`evaluate_passport(..., expected_trade_date=...)`；前 3 交易日默认 shadow（`XJ_DATA_PASSPORT_SHADOW_LAST_DAY`/`XJ_DATA_PASSPORT_ENFORCE=1`）；daemon 20:22/20:28 已注册；新阈值键 `p4n18_* / n29_* / n30_* / n31_*`。
- 阶段 C：CI `.github/workflows/ci.yml`；预注册 `docs/OBSERVATION_V1_PREREG_20261221.md`；P6 数据方案 `docs/PLAN_P6_DATA_20261222.md`；回归 `tests/test_plan_update_20261221.py`。
- 验收：全量 pytest 绿、build_docs --check 绿、secret_scan 无跟踪密钥、upgrade_guard OK。

### 16.6 ERA4 实时观测看板与双轨护照接口（2026-12-30）

- **只读聚合（`live_panel/queries.py` + `server.py`）**：
  - `GET /api/risk` → `risk_snapshot()`：现金占比/仓位使用率/`risk_heat_pct`/集中度/行业暴露 + `exit_plan`（R 倍数、距止损、腿1/腿2、保本价、ATR）+ `passport`（含 `realtime` 子对象）+ `breadth`；
  - `GET /api/cost` → `cost_snapshot()`：佣金/印花税/过户费、费用占已实现比、换手、`slippage_ledger.json` 平均绝对滑点 + 胜率/PF/期望/平均 R/最大连亏/MFE-MAE 捕获率；
  - `GET /api/attribution` → `attribution_snapshot()`：`paper_sleeve_attribution` 四桶 + `daily_data.net_main_amount` 板块主力净流入、5/21 日相对强度排名与流入 TOP3 板块领涨股；
  - `GET /api/heat` → `sectors_best` / `sectors_worst` / `pct_5d` / `pct_21d`；盘中 `limit_up_total` 取自实时宽度口径。
- **实时宽度模块 `live_panel/rt_breadth.py`**：`refresh(force=False)` 后台刷缓存、`get()` 读缓存且超期异步触发；交易日 09:20–15:05 生效，`REFRESH_SEC=120`、`MAX_AGE_SEC=300`、`MIN_COVERAGE=0.90`；腾讯行情字段 `f[47]` 涨停价 / `f[48]` 跌停价 / `f[30]` 报价时间 / `f[32]` 涨跌幅；连板梯队由 `daily_data` 近 30 日历史涨停 + 当日实时涨停逐股回溯；非交易时段自动回落 `daily_data` 收盘自算。
- **双轨护照铁律**：门禁护照（`data_passport_current.json`）由 daemon 基于收盘日线生成且是模拟盘开仓唯一权威；`rt_passport.allow_buy` 恒为 `null`，`observation_ok` 仅代表实时观测正常。`evaluate_passport(expected_trade_date=today)` 在日期不匹配时返回 `data_insufficient`，面板只纠正「coverage=1.0000<0.9500」这条误导文案，绝不改门禁判定。
- **容错与启动**：所有聚合异常降级为 `ok=False` 或空数组，不阻断主链路；看板服务由 `C:\Python312\python.exe` 启动（`_pyenv/venv` 无 fastapi），`LIVE_PANEL_REFRESH_SEC=180`；JS 语法自检可抽 `<script>` 段跑 `node --check`。

---

*文档版本 V33.1-DG8（2026-12-30：新增 §14.补.12 / §16.6 ERA4 实时观测看板与双轨护照；2026-12-20：§16 策略重构与模拟盘清零运维卡）｜ 对应系统 V33.0（发布口径）*
*本文档不含任何密钥明文*
*本文档为工程说明，**不构成投资建议***