# UPGRADE_ENV_PROBE_20261218 — Day-0 环境探针 + 缺口清单 + 2026 收口（合并件 ④）

> 执行：2026-12-19（本机 `D:\xiaojie`）｜依据：`docs/FINAL_UPGRADE_PLAN_20261218.md` §3.1 / §3.4 / §7
> 口径：探针只读；未执行项标 BLOCKED / 缺口，不伪造结果。

## 1. 运行机确认

| 项 | 结果 |
|---|---|
| 运行机 | **本机 `D:\xiaojie`**（`data/quant_data.duckdb`、`config.yaml`、`_pyenv/venv`、`live_panel/cache/live.duckdb` 均存在） |
| Python | `_pyenv\venv\Scripts\python.exe`（Python 3.11） |
| 主库 | 存在；查询时被 daemon（PID 4844）独占 → `get_read_conn` 自动回落快照 `live_panel/cache/live.duckdb` |
| 配置 | `config.yaml` 存在（gitignored）；`config_sha256 = f943408fb045303aa925aaa09a13c98611dd7de16d2e19c31cfb807d4bc75fc0` |
| 密钥 | OS env 未设；`.env` 存在，含键名（未打印值）：`XJ_TUSHARE_TOKEN`、`XJ_HITHINK_API_KEY`、`XJ_DEEPSEEK_API_KEY`、`XJ_WECHAT_WEBHOOK`、`XJ_WECHAT_WEBHOOK_SECONDARY` |
| Tushare | 已安装（venv）；akshare / baostock 未装（fallback 待用） |

## 2. 数据与模拟盘现状（2026-12-19 实测）

| 项 | 值 |
|---|---|
| `daily_data` | 2026-03-25 ~ 2026-12-18，**182 个交易日**，最新 2026-12-18 |
| `index_daily` | 2026-01-26 ~ 2026-12-18，218 天（`000300.SH` 等） |
| `go_live_gate` | `allowed = false`；checked_at 2026-12-18 18:31:36；`sample_ok = true`；`red_cards = 0` |
| 旧短线基线 | n_trades=658 / independent_days=36 / avg_pnl_pct=-0.96% / PF=0.588 / win_rate=49.4% |
| 前进样本 | `paper_equity_daily` 最新 **20261218**，15 行；`paper_order` 20261218；`paper_position` **12 只**（daemon 存活） |
| 企微通知 | `notification.enabled = true`、webhook 已配、企微总控 ON、`notify_buys = true`、`notify_sells` 默认 true |
| P6L 产物 | `data/runtime/p6_longterm/20261218.json`，**120 只**（4 池 × 30） |
| P6 中线产物 | `data/runtime/p6_midterm/20261218.json`，**0 只**（见缺口 G1） |

## 3. 本轮「让 P4/P5/P6 买卖都进模拟盘 + 企微提示」的接线核实

| 池 | 买入 | 卖出 / 企微提示 | 状态 |
|---|---|---|---|
| P4 尾盘 | `_paper_on_signals_safe("p4", rows)`（daemon） | 统一 `paper_tick_job`（30s 全持仓出场）→ `_notify_paper_sells_safe` | OK |
| P5 盘后 | `_paper_on_signals_safe("p5", rows)` 入待执行队列；次日 09:26 `_paper_settle_pending_safe()` 结算（`_execute_pending_p5` 后推买入企微） | 同上 | OK |
| P6 中线 | 20:06 生成产物（新增 → 缺/过期则只读生成）；20:10 `paper_on_p6_signals_safe` 喂入 | 同上 | 接线 OK，**当前 0 票**（G1） |
| P6L 中长期 | 20:12 生成产物（新增）；20:15 `paper_on_p6_longterm_signals_safe` 喂入 | 同上；P6L 专属 MA60 破位出场（只影响 P6L） | OK（120 票） |
| 买入/卖出企微 | 买入 `_notify_paper_buys_safe`（on_signals 末尾）；卖出 `_notify_paper_sells_safe`（on_tick 事务后按池） | 开关 `notify_buys/notify_sells` + `notification.enabled` + 企微总控；异常全吞 | OK |

**本轮代码/接线修复（不改任何交易参数）**：
1. `auto_sniper_daemon.py`：新增 `_job_p6_midterm_build`（20:06）、`_job_p6_longterm_build`（20:12）；喂入 job 增加「当日产物新鲜度校验 + 缺失自动只读生成」保护。
2. `core/midterm/bars.py`：`load_bench` 在 `daily_data` 无指数时回落 `index_daily`（只读），修复 P6 中线基准缺失。
3. `tools/research_tushare_probe.py`、`tools/upgrade_guard.py`、`tools/upgrade_weekly_digits.py`、`research/README.md`。

## 4. GAP LIST（截至 2026-12-19）

| 编号 | 缺口 | 影响 | 处置 |
|---|---|---|---|
| G1 | `daily_data` 仅 182 交易日；温斯坦阶段 `compute_series` 需 `MA250 + 25日斜率`（约 ≥276 根） | **P6 中线池结构性选不出票（scanned=0）** | 不改参数；等数据回补/独立研究库筛，再重跑 `tools/p6_midterm.py` |
| G2 | **已拉完**：5 年日线 + daily_basic + 财务/预告/快报 + 事件/分红/名称历史 | H1/H2/H3 数据底座齐备 | `research/quant_research.duckdb`：日线 1,212 日 / 6,378,838 行；daily_basic 1,212 日 / 6,370,531 行；fina_indicator 209,865 / forecast 32,066 / express 7,758；share_float 707,250 / stk_holdertrade 165,714 / suspend_d 53,875 / namechange 3,419 / dividend 25,125；全部 **0 错误** |
| G3 | ~~000922.SH 探针 0 行~~ → **已改用 `000922.CSI`** | H1 风格对照基准已就位 | `000922.CSI` 1,212 行 + 红利 ETF `510880.SH`/`515080.SH` 各 1,212 行（`etf_daily`）+ 原 000300/000905/000852 各 1,212 行 |
| G4 | ~~forecast/suspend_d 窗口内 0 行~~ → **已按 5 年按月分片拉全** | H2/H3 样本已具备 | forecast 32,066 / express 7,758 / suspend_d 53,875 / namechange 3,419 / dividend 25,125 |
| G5 | `unlock_schedule` 表空、`dim_security.industry` 时效未核 | 解禁/行业中性化结论受限 | 已知缺口，结论须标注 |
| G6 | akshare / baostock 未装 | 无 token 时无合法 fallback | 需要时 `pip install`（当前 token 可用，暂不装） |

## 5. 2026 年度收口（计划 §3.4 对照）

**必做**
- [x] `docs/FINAL_UPGRADE_PLAN_20261218.md` 入库（本轮 commit）
- [x] `UPGRADE_ENV_PROBE_20261218.md`（本文件：探针 + GAP + 收口）
- [x] `UPGRADE_FREEZE_20261218.md`（冻结纪律 + hash + 执行卡 + 偏差日志表头 + U18 留痕）
- [x] `go_live_gate.json` 快照留档（`data/runtime/upgrade_20261218/`，运行时目录不入库）
- [x] `UPGRADE_WEEKLY_LOG.md`（周志模板 + 本周数字行）
- [x] 独立研究库已建：`research/` + 探针（13/13 OK）+ 指数 3 个×1212 行 + 日线 5 日验证
- [x] `UPGRADE_PREREG_20261218_S0.md`（预注册骨架 + 指标 + 数据前提 + 基准）
- [x] `UPGRADE_H1_OPERATOR_SPEC.md`（H1–H3 + H4a/H4b 四行算子 + 代码指纹 PENDING）
- [x] 停用清单：本轮**未签署**（`disabled_ids` 未改动，保持 `["P5-07","P5-08","P5-09","P5-17","P5-18"]`）
- [x] 前进样本存活确认：`paper_equity_daily` 最新 20261218（daemon 在跑）
- [x] `tools/upgrade_guard.py`（自检 OK）与 `tools/upgrade_weekly_digits.py`（已产出周志行）

**可选（数据轨）**
- [x] `strategy_audit.py` 已重跑（只读）：注册 69 / 从未触发 24 / 统计交易日 36 / 停用清单 `['P5-07','P5-08','P5-09','P5-17','P5-18']`（`STRATEGY_SCORECARD.md` / `STRATEGY_TRIGGER_DIAG.md` 已刷新）
- [x] `validate_release.py` 已跑：**verdict=REJECT**（trades=780；未通过项：data_contract、min_sample_years、yearly_stability、pessimistic_expectancy>0、profit_factor、bootstrap_ci_lower>0、max_drawdown、param_robustness、preregistered、multiple_testing、oos_walkforward、human_live_approval）→ 与 go_live_gate allowed=false 一致，符合冻结纪律（不投入真钱）
- [x] 独立研究库 5 年日线拉取完成：1,212 交易日、6,378,838 行、20211220–20261218、0 错误（指数 3 个×1,212 行）
- [x] `tools/research_lowturnover_candidate.py` v1 正式检验口径已跑（只读研究库）：含 ST 过滤（PIT namechange）/ 停牌与涨跌停不可交易 / 红利税（10%–20% 档）/ 20 日均额≥1 亿元 / walk-forward / block bootstrap / DSR / Holm-FDR。**59 个月、月均净超额 +0.95%（31/59 正）、单侧 p=0.184、DSR=0.81、block bootstrap 95% 下界 −0.55%、IS +1.57% / OOS −0.08%、2× 成本 +0.64%**；**未过线 → 未证实，不上真钱**（`research/lowturnover_v1_result*.json`）
- [x] `tools/research_forward_paper.py` 已建并写入 `forward_paper_nav` 首行（202610/H1/nav=1.019505）；2027-01 起逐月一行
- [x] S0 预注册已由 kaifu 于 2026-12-19 确认登记（`preregistered_by` 已填；代码指纹已写入 H1 算子规格）
- [x] **H3 事件字典 v1 + veto 影子回放**：`docs/UPGRADE_EVENT_DICT_V1.md` + `tools/research_event_veto_shadow.py`（事件 61,432 条：name_st 930 / unlock_share_float 21,371 / holder_reduce 23,785 / earnings_warning_negative 15,344 / dividend_cancel 2；H1 v1 交易 1,180 笔）。影子回放：vetoed=31、precision=0.3871 **<** 基线亏损率 0.4970、`net_avoided_pct=-26.98`（避免亏损 49.09 / 错失收益 76.06）→ **v1 阈值无效，仅 shadow 不 enforce**（`research/event_veto_shadow_result.json`）
- [x] **H2 业绩超预期 PEAD 预备原型 v0**（`tools/research_pead_candidate.py`，forecast/express/fina_indicator PIT）：59 个月、月均净超额 **−0.60%**（27/59 正）、p=0.87、CI 下界 −1.35%、OOS −0.72% → **未过线**（`research/pead_v0_result.json`）
- [x] **H4a 多因子等权预备原型 v0**（`tools/research_h4_candidates.py`，roe/pb/pe_ttm/mom120/vol60 等权百分位）：53 个月、月均净超额 **+0.38%**（25/53 正）、p=0.358、CI 下界 **−1.04%** → 未过线（`research/h4a_v0_result.json`）
- [x] **H4b 指数动量轮动预备原型 v0**（000300/000905/000852/000922.CSI，120 日动量选最强 1 个）：53 个月、月均净超额 **−0.87%**（25/53 正）、p=0.85、CI 下界 −2.34% → 未过线（`research/h4b_v0_result.json`）
- [x] `tools/research_forward_paper.py` 已加入研究库增量刷新（`--refresh`）并挂到 daemon **每月最后交易日 15:20**（`_job_research_forward_paper_monthly` + `_is_last_trading_day_of_month`；仅写 `research/forward_paper_nav`）

**最硬一条**
- [x] 全程零真钱交易、零新增战法、零调参（本轮只补数据管道/生成任务/文档/只读脚本）
