# 独立研究库（research/）

> 建立时间：2026-12-19（对应 `docs/FINAL_UPGRADE_PLAN_20261218.md` §3.1/§5.5 P0）
> 目的：在不碰主库（`data/quant_data.duckdb`）、不碰 daemon、不碰 `config.yaml` 的前提下，
> 拉取 ≥5 年 point-in-time 数据，用于低频低换手假设（H1/H4）的历史 walk-forward 预注册检验。

## 红线
- 只写本目录（`research/`）；**不写主库、不改 daemon / 交易参数**。
- Tushare token 只从环境变量或仓库根 `.env` 读取（`XJ_TUSHARE_TOKEN` / `TUSHARE_TOKEN`），
  **绝不读 `config.yaml` 取 token，绝不打印/写入 token 值**。
- 数据文件（`*.duckdb` / `*.parquet` / `probe_*.json`）**不入 git**（见 `.gitignore`）。
- 本目录只是研究数据，不构成任何交易信号或投资建议。

## 文件
| 文件 | 说明 |
|---|---|
| `quant_research.duckdb` | 独立研究库（Tushare 拉取，断点续传）。首次运行后出现 |
| `probe_YYYYMMDD.json` | 接口权限/可得性探针结果（字段口径：can/rows/latest_date/error） |
| `README.md` | 本文件 |

## 脚本
- 探针（只读 API，不写主库）：
  `python tools\research_tushare_probe.py`
- 拉指数（沪深300/中证500/中证1000/中证红利）：
  `python tools\research_tushare_probe.py --fetch-index`
- 拉全 A 日线（按交易日逐日断点续传，先少量验证）：
  `python tools\research_tushare_probe.py --fetch-daily-max-dates 20`
  （5 年全量建议后台任务运行；每交易日一次 API，注意 Tushare 限流）

## 当前状态（2026-12-19 实测）
- 环境：本机 `D:\xiaojie`，`tushare` 已安装；`.env` 存在 token（未打印）。
- 主库 `daily_data` 仅覆盖 2026-03-25 ~ 2026-12-18（182 个交易日）——不足以检验长周期假设；
  P6 中线池（需 MA250）因此暂时选不出票。**独立研究库的目标就是把这 8 个月拉长到 ≥5 年。**
- **研究库已完成（5 年窗口 20211220–20261218，0 错误）**：
  - `daily_data`：1,212 个交易日、6,378,838 行（全 A 日线）
  - `daily_basic`：1,212 个交易日、6,370,531 行（dv_ratio / pe_ttm / pb / turnover_rate_f / circ_mv 等）
  - `fina_indicator` 209,865 / `forecast` 32,066 / `express` 7,758（财务/预告/快报）
  - `share_float` 707,250 / `stk_holdertrade` 165,714 / `suspend_d` 53,875 / `namechange` 3,419 / `dividend` 25,125（H3 事件/分红/ST 名称历史）
  - `index_daily` 4,848 行（000300 / 000905 / 000852 / **000922.CSI 中证红利全收益**，各 1,212）；`etf_daily` 2,424 行（红利 ETF 510880/515080 各 1,212）
- **原型 v1（正式检验口径）**：`tools/research_lowturnover_candidate.py` 含 ST 过滤 / 停牌涨跌停 / 红利税 / walk-forward / block bootstrap / DSR / Holm-FDR。59 个月、月均净超额 +0.95%（31/59 正）、p=0.184、CI 95% 下界 −0.55%、IS +1.57% / OOS −0.08%、2× 成本 +0.64% → **未过线，未证实，不上真钱**。结果见 `lowturnover_v1_result*.json`。
- **H3 事件字典 v1 + veto 影子回放**（`docs/UPGRADE_EVENT_DICT_V1.md` + `tools/research_event_veto_shadow.py`）：61,432 负向事件；H1 v1 1,180 笔交易 vetoed=31、precision 0.3871 < 基线 0.497、net_avoided −26.98 → **v1 阈值无效，仅 shadow**（`event_veto_shadow_result.json`）。
- **H2 PEAD 预备原型 v0**（`tools/research_pead_candidate.py`）：59 个月净超额 −0.60%（p=0.87，CI 下界 −1.35%）→ 未过线（`pead_v0_result.json`）。
- **H4a 多因子等权 / H4b 指数动量轮动 v0**（`tools/research_h4_candidates.py`）：H4a +0.38%（p=0.358，CI 下界 −1.04%）、H4b −0.87%（p=0.85，CI 下界 −2.34%）→ 均未过线（`h4a_v0_result.json` / `h4b_v0_result.json`）。
- **前进虚拟组合**：`tools/research_forward_paper.py` 写 `forward_paper_nav`（202610/H1/nav=1.019505 已写入），带 `--refresh` 增量刷新；已挂到 daemon **每月最后交易日 15:20**（只读研究库）。
- 详见 `docs/UPGRADE_ENV_PROBE_20261218.md` 与 `docs/UPGRADE_PREREG_20261218_S0.md`。
