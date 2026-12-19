# UPGRADE_FREEZE_20261218 — 升级冻结纪律与一页执行卡（合并件 ②）

> **冻结日期**：2026-12-18（落地执行 2026-12-19）｜**依据**：`docs/FINAL_UPGRADE_PLAN_20261218.md` v4
> 本文件合并：冻结纪律 + 冻结 hash + 一页执行卡 + `deviation_log` 表头 + U18 降级留痕（原 `UPGRADE_PREREG_CHANGE_20261218`）
> **样本外分界**：≤ 2026-12-18 = 已看过的历史参考；> 2026-12-18 = 前进样本（唯一可作阶段 B 放行依据）

## 0. 冻结基线（2026-12-19 实测）

| 项 | 值 |
|---|---|
| 运行机 | 本机 `D:\xiaojie`（`data/quant_data.duckdb`、`config.yaml`、`_pyenv/venv` 均存在） |
| config.yaml 冻结 hash | `config_sha256 = f943408fb045303aa925aaa09a13c98611dd7de16d2e19c31cfb807d4bc75fc0` |
| go_live_gate | `allowed = false`（checked_at 2026-12-18 18:31:36；red_cards=0；n_trades=658 / 独立日=36 / PF=0.588 / 期望 −0.96%） |
| 前进样本 | `paper_equity_daily` 最新 20261218，15 行；`paper_position` 12 只（daemon 在跑，样本存活） |
| 冻结动作 | `docs/FINAL_UPGRADE_PLAN_20261218.md` 本次入库；冻结 hash 供 `tools/upgrade_guard.py` 对比 |

## 1. 冻结纪律（即日起至 2027-01-25 检查点）

**允许**：只读体检 / 验证 / 跑脚本 / 修复「不改变交易口径」的数据管道缺陷（本次补的：P6/P6L 每日产物生成、
`load_bench` 回落 `index_daily`、买卖企微推送）。

**永久红牌（一票否决）**：
- 真钱买入 · 借贷/杠杆/配资 · 改 `go_live_gate`
- 调评分 / 阈值 / 出场 / 买点 / 买卖参数
- 新增战法
- 用 ≤ 2026-12-18 的数据「再优化一版」
- 把 `config.yaml`（含明文凭据）拷到别处 / 入库
- 冻结期内依据企微买卖点推送做任何下单

**本年度唯一允许的 config 改动** = `strategies.disabled_ids`（且需人工签字 + 一行回滚 hash + 同步 cohort/rule_version 标签或等 cohort 边界）。

## 2. 一页执行卡（日常只看这一页）

**每天（盘后 5 分钟，只读，不改任何东西）**
1. 看 `go_live_gate.json → allowed`：应为 `false`。是 `true` 且无人签字 → 当红牌处理。
2. 看冻结 hash 结果：`config.yaml` sha256 是否等于上面的冻结 hash（由 `tools/upgrade_guard.py` 每周一自动比对，不要求每日手工比对；有告警才查 `docs/deviation_log.md`）。
3. 有「想改参数 / 想加战法 / 想上真钱 / 想再改计划」的念头 → 先写 `docs/deviation_log.md`，**24 小时**后才允许做（且必须过白名单）。
4. 不碰参数、不碰 `go_live_gate`、不碰真钱。

**每周五（只读 15 分钟）**
1. 运行机：`python tools\strategy_audit.py`；`python tools\system_health.py`；`python tools\upgrade_guard.py`（红牌检测：`allowed==true` 或 hash 不一致 → 红字告警 + 写告警文件）。
2. 查样本是否真在长：`SELECT MAX(trade_date) FROM paper_equity_daily`；不进 → 前进样本=0，周志标红。
3. 跑 `python tools\upgrade_weekly_digits.py`（自动生成样本数/红牌/最新净值日期/hash 状态）；人只填「本周有没有念头」→ 发给一位朋友/家人。
4. 每周一次 BH-FDR/Holm 校正（有在测假设时）；没假设就写「无在测假设」一行。

**每月最后一个交易日（30 分钟）**
1. 数据对账：新鲜度、缺口、`UPGRADE_GAP_LIST` 更新。
2. 摆一遍放行条件（§4.1/§5.1）：离「可检验」还差多少个月/样本。
3. 复盘 3 行：本月有没有违反纪律？有没有 NEW trial？下月唯一要做的一件事是什么？

**解锁条件**：只在 2027-01-25 检查点按计划 §4 判（大概率是 NOT-TESTABLE / 样本不足）；此前只看纪律 + 样本 + 数据，不看盈亏。

## 3. 偏差日志表头（写入 docs/deviation_log.md）

| 日期 | 想改什么 | 动机（一句话） | 对应预注册状态 | 24h 后是否仍要做 | 签字 |
| --- | --- | --- | --- | --- | --- |

## 4. U18 降级留痕（原 `UPGRADE_PREREG_CHANGE_20261208` → 正确日期 20261218）

- `docs/VERDICT_TEMPLATE_U18_20261201.md` **原文不动**（判据、字段、五条、四分支都不改）。
- 仅新增一条**前置**：「先过可检验性（功效/数据前提）；未过 → NOT-TESTABLE，不选分支」。只收紧不放宽。
- 代码不改：`core/paper_trading/governance.py` 的 `reversal_review_date = 2027-01-25` 保持；到期提醒按「检查点提醒」读。
- 登记日期：2026-12-18（本文件落盘 2026-12-19）。
