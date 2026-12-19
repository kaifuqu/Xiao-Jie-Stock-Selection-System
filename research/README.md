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
  - `index_daily`：3 个指数（000300 / 000905 / 000852）各 1,212 行 = 3,636 行
- **仍缺**：财务/预告/解禁/减持等事件数据（H2/H3）；`000922` 红利全收益探针 0 行待复核。
- **原型 v0**：`tools/research_lowturnover_candidate.py` 已在研究库跑通（59 个月 / 每月 20 只 / 月均净超额 +1.08%，2× 成本 +0.77%）——**仅阶段 A 预备观察，非结论**；未计红利税、未过滤 ST、未做 walk-forward/CI/多重检验。结果见 `lowturnover_v0_result*.json`。
- 详见 `docs/UPGRADE_ENV_PROBE_20261218.md`。
