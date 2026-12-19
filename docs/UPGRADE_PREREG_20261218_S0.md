# UPGRADE_PREREG_20261218_S0 — 预注册 S0（低换手 fallback · 两段式）

> 状态：**已由 kaifu 于 2026-12-19 确认登记（系统代录，日期 2026-12-18 预注册口径）**；后续改判据/窗口/基准必须走 `docs/deviation_log.md` 24h 冷静期。
> 依据：`docs/FINAL_UPGRADE_PLAN_20261218.md` v4 附录 B；本文件合并「预注册 S0 + 指标定义 + 数据前提 + 附录 B/C 口径」。
> **2026 年内不设结果判据**：2027-01-25 只是「数据与复现检查点」，不是放行日。

## 1. 指标定义（唯一主判据）
- **主判据**：**月均组合扣费净超额**（月度序列均值；主检验 = **block bootstrap 单侧 95% 下界 > 0**，即单侧 α=5%）。
- **辅助**：月胜率（仅辅助，不单独用于放行，≥8/12 不算过）、PF（另报 deflated PF）、MDD、换手/成本占比、集中度、成交偏差、因子暴露。
- **多重检验**：BH-FDR/Holm 作用于**假设族**（H1–H3 与 H4a/H4b 及其变体，H4a/H4b 分开计数）；月度超额 Sharpe 报 DSR（显式计入试验次数 N）。
- **块长**：月序列块长 2–3 个月（≥持有期），stationary bootstrap 复核敏感性。
- **功效**：`n ≈ (1.96+0.84)² × (σ/Δ)²`（1.96 为双侧 α 保守估计；n_eff 为去自相关有效月数）；σ 由 5 年研究库实测后锁定并做 {1.5,3,5}% 敏感性；若实测 σ 下重算 Δ_min > 预设目标（≈1.5%/月）或合理预估优势仅 0.3–0.5%/月 → **NOT-TESTABLE → 预先结论「不投入真钱」**。
- **基准**（写死，禁止事后更换）：
  - 主基准 = **可投资域等权**（剔除 ST/*ST、停牌/退市、上市 <250 交易日、20 日均成交额 < 事前阈值、当日涨跌停封板）；
  - 并行披露：全市场等权、沪深300；
  - 风格对照：H1 必须同时跑赢**中证红利全收益（000922）**与红利低波指数/ETF 买入持有，否则 = 风格 beta 非 alpha → 直接买 ETF 是合法结论。
- **风格拥挤度前提**：预注册时记录红利板块股息率 vs 10 年国债利差、成交占比、估值分位；高位拥挤 → 只能观察不得放行。

## 2. 预注册 JSON（S0 骨架）

```json
{
  "prereg_id": "S0-LOWTURN-FALLBACK-20261218",
  "created_at": "2026-12-18",
  "hypothesis": "H1: 质量红利低波低换手（研究组合等权 20–30 只，月度调仓，20–60 日持有；实盘执行组合 5–10 只单列）扣全成本（含红利税 10% 档）后相对可投资域等权存在正超额",
  "data_premise": {
    "min_history_months": 60,
    "hard_floor_months": 36,
    "min_independent_rebalance_months": 32,
    "must_include": "至少一轮明显下跌 + 一轮修复；36 个月只标「最低可运行」",
    "universe": "当时可交易股票集合（含当时已退市/已 ST；point-in-time）",
    "pit_required": ["ann_date", "名称/ST 历史", "停复牌", "涨跌停", "复权因子", "退市状态", "指数成分变更", "分红送配（红利税口径）"],
    "data_availability_probe": "H2/H3 接口先实测 10000 积分内是否可得；缺 → 换可审计来源或降级/砍假设（见 research/probe_20261219.json：13/13 接口 ok；其中 index_daily_000922 / forecast / suspend_d 本次窗口返回 0 行，需换窗口复核）"
  },
  "benchmark": {
    "primary": "可投资域等权（规则事前写死，禁止事后更换）",
    "parallel_disclosure": ["全市场等权", "沪深300"],
    "style_benchmark": "H1 必须同时跑赢 中证红利全收益（000922）与红利低波指数/ETF 买入持有"
  },
  "primary_metric": "月均组合扣费净超额（block bootstrap 单侧 95% 下界 > 0；BH-FDR/Holm 作用于假设族；月度超额 Sharpe 报 DSR）",
  "criteria": {
    "main_test": "月均净超额 block bootstrap 单侧 95% 下界 > 0（= 单侧 α=5%）",
    "monthly_win_rate": "仅辅助（≥8/12 不单独算过）",
    "min_independent_test_months": 32,
    "preliminary_forward_look_months": 6,
    "pf_min": 1.2,
    "mdd_max_pct": 12,
    "cost_stress": "2 倍成本仍为正；含红利税 10% 档",
    "project_stop": "2027-03-31 无 ≥36 个月 PIT 库或 PIT 抽检不过 → 路径不成立；2027-06-30 阶段 A 历史 walk-forward 仍无任一假设通过 → 停止开发、转宽基/红利 ETF 并归档；连续 3 个月无周志 = 项目事实停止"
  },
  "two_stage": "阶段 A 历史 walk-forward（2019–2025）只决定是否进入前进观察，不得放行；阶段 B 前进样本（>2026-12-18）唯一放行依据；H1/H4a/H4b forward-test = 月末虚拟组合净值序列（tools/research_forward_paper.py，写 research/ 独立表 forward_paper_nav，2027-01 起逐月一行），与旧模拟盘 paper_equity_daily 分开存放、不得互相替代",
  "not_testable_rule": "数据不满足 data_premise → 结论只能写 NOT-TESTABLE；不得降级判据、不得改窗口、不得改基准",
  "status_2026": "本年度只交付：独立研究库（≥5 年 Tushare 数据）+ 脚本骨架 + 数据缺口清单 + 数据质量体检；不设结果判据",
  "preregistered_by": "kaifu（2026-12-19 确认，系统代录）",
  "date": "2026-12-18"
}
```

## 3. 两阶段检验规则（摘要）
- **阶段 A（历史 walk-forward，2019–2025 研究库）**：≥32 独立月、purged CV + embargo（≥持有期）；**只决定是否值得进入前进观察，不能作为放行依据**。
- **阶段 B（前进样本，>2026-12-18）**：唯一放行依据；旧短线线看模拟盘 `paper_equity_daily` 月序列；H1/H4a/H4b 新线走 `forward_paper_nav` 月末虚拟组合净值序列（只读、不接券商、不写主库）。
- 阶段 A 结论不得改写阶段 B 门槛；阶段 B 数据不足 = NOT-TESTABLE。

## 4. PIT 验收（§附录 C 摘要）
- 公告日 `ann_date` 按**首次公告**值（防重述）；ST 状态用当日真实状态不做今天列表回填；停牌日不得成交；
  涨跌停按板块（主板 10% / 创科 20% / 北交所 30% / ST 5% / 新股前 5 日）；复权因子标注清楚；含已退市股票；
  指数成分用当时真实成分；分红送配与红利税可算；数据版本 hash 落报告头。
- 已知缺口：`dim_security.industry` 长期不更新（行业结论须标注可能过期）；`unlock_schedule` 需实测；北向数据源已退役。

## 5. 当前研究库状态（2026-12-19）
- `research/quant_research.duckdb`：Tushare 探针 13/13 接口 OK（`research/probe_20261219.json`，token 来源 `.env:XJ_TUSHARE_TOKEN`，未打印值）。
- **5 年全 A 日线已拉完**：1,212 个交易日、6,378,838 行、20211220–20261218、0 错误；指数 3 个（000300/000905/000852）各 1,212 行 = 3,636 行。
- **5 年 daily_basic 已拉完**：1,212 个交易日、6,370,531 行、20211220–20261218、0 错误（dv_ratio 非空 5,561,176 / pe_ttm 4,847,080 / pb 6,326,168 / turnover_rate_f、circ_mv 全覆盖）。
- **5 年财务/预告/快报已拉完（VIP 按报告期批量）**：`fina_indicator` 209,865 行、`forecast` 32,066 行、`express` 7,758 行（0 错误）。
- **5 年 H3 事件/分红/名称历史已拉完**：`share_float` 707,250 行、`stk_holdertrade` 165,714 行、`suspend_d` 53,875 行、`namechange` 3,419 行、`dividend` 25,125 行（0 错误）。
- **指数与 ETF 对称基准已拉完**：`000922.CSI`（中证红利全收益）1,212 行；红利 ETF `510880.SH`、`515080.SH` 各 1,212 行（`etf_daily`）；配合 `000300.SH/000905.SH/000852.SH`。
- **仍缺**：`000922.SH` 代码返回 0 行（已改用 `000922.CSI`）；无逐笔/L2 数据（不做微观结构）；`unlock_schedule` 主库空表（研究库用 `share_float` 替代）。
- **v1 正式检验口径已跑（`tools/research_lowturnover_candidate.py`，含 ST 过滤 / 涨跌停停牌 / 红利税 / walk-forward / block bootstrap / DSR / Holm-FDR）**：59 个月、月均净超额 **+0.95%**（31/59 正）、单侧 p=**0.184**、DSR=0.81、block bootstrap 95% 下界 **−0.55%**、样本内 +1.57% / **样本外 −0.08%**、2× 成本 +0.64%；**未过线（p>0.05、CI 下界<0、OOS 为负）→ 结论只能是「未证实/不可放行」，不上真钱**。
- **前进虚拟组合机制已建**：`tools/research_forward_paper.py` 已写 `forward_paper_nav` 首行（202610，H1，nav=1.019505）；2027-01 起逐月落一行，≥32 独立月才谈放行。
