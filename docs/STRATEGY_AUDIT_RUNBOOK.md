# 战法体检与淘汰判卷 · 运行手册（Runbook）

> 适用版本：V33.0+（2026-12-17）
> 配套模块：`core/strategy_catalog.py`、`tools/strategy_audit.py`、`core/paper_trading/engine.py`
> 判据性质：**预注册**（写死在 `tools/strategy_audit.py` 文件头，跑数前冻结，不得事后调整）。

---

## 一、为什么要有这套流程

3 个月实验的目的是逐条战法给出「保留 / 观察 / 停用 / 删除」的**有证据结论**，而不是凭印象删代码。

三条纪律（与本系统一贯口径一致）：

1. **样本先于结论**：`n_evaluated < 20` 一律只标「样本不足」，不参与存废裁决；
2. **0 触发 ≠ 坏战法**：先区分「流程/数据问题」（门禁、缺字段、未排期）与「条件恒假」，确认后才进停用候选；
3. **停用 ≠ 删除**：停用只拦新开仓，`signal_log` 照常落库（样本继续累积）；确认无副作用后才归档删除。

---

## 二、两份判卷材料（只读，不改权重、不停用、不删）

```powershell
cd D:\xiaojie
$env:PYTHONPATH = "D:\xiaojie"
.\_pyenv\venv\Scripts\python.exe tools\strategy_audit.py
```

产出：

| 文件 | 内容 |
|---|---|
| `docs/STRATEGY_TRIGGER_DIAG.md` | 70 条注册战法 × 触发次数 / 触发日数 / 最后触发日 / 观察% / 推送% / 被拦原因 / 字段健康 + P2、P3-01/04/07 专项诊断 |
| `docs/STRATEGY_SCORECARD.md` | 逐战法体检表：触发 / 已评估 / 胜率 / 净期望 / PF / 净超额 / 均最大回撤 / 样本可信度 / 现状标签 + 判卷汇总 |
| `data/runtime/state/strategy_audit.json` | 机器可读结果（供 UI / 后续自动化读取） |

口径注意：

- 一个信号可命中多条战法 → **样本重叠、累计盈亏不可相加**；
- 净期望 / PF 由 `signal_pnl`（T+2 净收益优先）按战法聚合；胜率 / 超额 / 回撤取 `strategy_effectiveness` 最新日；
- 「被拦原因」只覆盖**模拟盘买入阶段**的 SKIP 流水（扫描层门禁原因不落库，funnel 仅内存）。

### 预注册判据（现行值）

| 标签 | 条件 |
|---|---|
| 保留（达标） | n ≥ 20 且 净期望 ≥ +0.15%/笔 且 PF ≥ 1.2 且胜率 ≥ 50% |
| 红牌候选 | n ≥ 20 且 净期望 ≤ -1.0%/笔 且 PF < 1 且胜率 < 45% |
| 停用候选（有证据为负） | n ≥ 20 且 净期望 < 0 且 PF < 1 |
| 停用候选（0 触发） | 触发 = 0（**必须先做专项诊断**，见第三节） |
| 观察 | 其余（含「样本不足」与「边缘」） |

---

## 三、0 触发战法的专项诊断（按顺序做，不许跳）

`STRATEGY_TRIGGER_DIAG.md` 已给出数据侧证据，人工复核按这四步：

1. **是否真的排期了？** 查 `data/runtime/sniper.log`：该池是否按点触发（如 P2 09:26、P3 盘中 150s、P4 14:31 后五拍、P5 20:05）；
2. **是否被前置门禁拦了？** 当前 `strategies.p1.p2345_front_gate.block_on_p1_smooth_fail = true` —— P1 平滑分不达标的票**不进 P2–P5 战法循环**。若该池的 0 触发叠加「P1 池很小 / 该池只在特定窗口跑」，先怀疑票源被收窄；
3. **是否缺字段？** 对照诊断表「字段健康」：`hk_vol` 非零行数为 0（已退役）、`hithink_special_auction_snapshot` / `hithink_special_dragon_tiger_list` 0 行 → 依赖它们的战法（如 P2 竞价类、P5-12 龙虎榜类）条件恒假；
4. **放行影子对照（唯一能判死的动作）**：临时把 `block_on_p1_smooth_fail` 置 `false`（只做影子记账、不放开交易），观察该战法是否产生信号与样本；**至少 20 笔**后再回填结论，随后恢复 `true`。

四步走完后，才允许在判卷表里把「0 触发」从「待诊断」改为「停用候选」。

---

## 四、停用（不删代码）的标准动作

### 4.1 停用开关

`config.yaml`：

```yaml
strategies:
  disabled_ids: ["P5-32", "P3-14"]   # 填要停用的战法 ID
```

生效范围（**只拦交易，不拦样本**）：

- `core/paper_trading/engine.py` 买入前：命中停用战法 → `_record_skip(reason="DISABLED_STRATEGY:<id>")`，不建仓；
- P5 次日入队前：同样拦截（`blocked_disabled` 计数进日志）；
- `signal_log` / `signal_strategy_ledger` **照常落库** → 归因、判卷、红牌统计全部可用；
- 存量持仓不受影响，照常按出场规则退出。

生效方式：改完 `config.yaml` 后**重启守护进程**（`restart_daemon_clean.bat`）。停用清单有 60 秒 mtime 缓存，不需要改代码。

### 4.2 停用后的观察期

- 停用至少跑满**一个完整 cohort**（当前 100 个交易日），期间：
  - 每周跑一次 `tools/strategy_audit.py`，确认该战法不再被买入；
  - 确认没有「本该由它负责的买点全部消失」导致组合收益显著变化；
  - 确认它的样本仍在增长（证明落库未断）。
- 观察期内出现副作用 → 从 `disabled_ids` 移除，恢复交易。

### 4.3 归档删除（最后一步，且必须可回滚）

只有当 4.2 观察期确认无副作用后，才做代码层归档：

1. 在 screener 注册表里删除该战法条目（P2 `strat_defs` / P3 `strats` / P4 注册表 / P5 `_P5_ACTION_PRIORITY` 或 masks）；
2. 在 `core/strategy_generations.py` 的「已删除战法」集合里登记该编号（保证历史 signal_log 复盘仍可折算）；
3. 跑 `python tools/strategy_audit.py`，确认注册数从 69 下降且其余战法数字不变；
4. 跑全量回归（`pytest tests -q`）；
5. 单独一次 git commit（提交信息写明：删了哪条、依据是哪份判卷报告、观察期日期范围）。

> 删除前必须保留证据链：`STRATEGY_SCORECARD.md`（删除前最后一版）+ `strategy_audit.json` + 该战法的 `signal_strategy_ledger` 历史仍可查。

---

## 五、常见坑

| 坑 | 处理 |
|---|---|
| 把「0 触发」直接当「战法无效」 | 先做第三节四步诊断；P2 / P3-01/04/07 目前都是「疑似票源被前置闸收窄」而非战法恒假 |
| 用胜率单独下结论 | 10 笔的胜率标准误约 ±16pct；必须 n ≥ 20 才谈胜率，≥ 60 才算可信 |
| 把多条战法的累计盈亏相加 | 样本重叠，不可相加；只比较「单笔均值 / PF / 超额」 |
| 停用后样本断了 | 停用只在引擎买入层拦截，`signal_log` 必须继续写 —— 若发现样本停了，先查 `save_signal_log` 链路 |
| 新旧编号混算 | 所有统计先过 `core.strategy_generations.canonicalize_many()`（`strategy_audit.py` 已内置） |

---

## 六、一页速查

```powershell
# 体检 + 判卷（只读）
python tools\strategy_audit.py

# 改停用清单 → 重启生效
notepad config.yaml   # strategies.disabled_ids
restart_daemon_clean.bat

# 归档删除前回归
python -m pytest tests -q
```

## 2026-12-20 现行编号与重置说明

- 现行 70 条：P2 4 / P3 15 / P4 20 / P5 31。2026-12-19 删除旧 P5-07/08/09/17/18（长期为负）并全量重编号；旧 P5→新映射见 `docs/STRATEGY_RESEARCH_REVIEW_20261220.md`。
- `STRATEGY_SCORECARD.md` / `STRATEGY_TRIGGER_DIAG.md` 是 **2026-12-19 重构前旧 69 条快照**；2026-12-20 模拟盘数据清零后，新的判卷与诊断从 0 开始，待观察期结束后重跑 `python tools\strategy_audit.py`。
- 已删策略不需要再写入 `strategies.disabled_ids`；后续若有新证据为负的保留策略，仍按「停用不删代码 → 观察 → 归档」流程执行。
