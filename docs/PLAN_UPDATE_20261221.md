# 2026-12-21 系统更新计划书 · 观察期重启日（Freeze v2）· 终版 R3

> 作用域：`D:\xiaojie` 生产目录 + 本仓库 main。
> 目标不变：**让系统越来越能选出真正的好股票**，且这件事可判卷。
> 本日性质：**重启日**。2026-12-21 是清零后观察期第 1 个交易日（12-21 → 2027-02-20，确切交易日数用 `dim_trade_calendar` 核算后写入 C1，预计 ~38–40）。
> 总原则：**先封口、再开闸；只做减法；判卷先于数据；不动运行中的交易代码。**
> **R3 修订（本轮）**：吸收第三轮两方复审的全部 P0/P1——A3 的列名错误、upgrade_guard 的 hash/文件名排序、`strategy_audit.py` 三处 `or [str(sid)]` 兜底、第 4 条会红的既有测试、CI 里 upgrade_guard 的假 hash 问题，以及护照签名兼容、mixed 桶边界、指标口径、config.yaml 位置、日历 SQL 列名等——并对 Freeze 文档命名做了一处自定改动（见 §A4）。

---

## 0. 一页总览（R3 时间线）

| 时段 | 性质 | 内容 | 预算 |
|---|---|---|---|
| **12-20 晚**（可跨到 12-19 夜） | 准备（分支/副本，不碰生产） | 备份主库+研究库+config hash；写好并 dry-run：A1 扫描脚本、A2 三代映射+测试+兜底清理、A3 守卫+测试、A4 Freeze 文档草稿、C1 预注册文档；核算交易日数。**A3 代码若当晚来不及，12-21 盘后做亦可**（不堵 09:26 新样本） | **3–4 h**（不是 2–3 h） |
| **12-21 08:00–09:15** | 只做部署+验收（进 Go/No-Go） | 停 daemon → 备份 → 部署分支 → A1 扫描 → A2 全量 pytest → A4 定稿（含 upgrade_guard 输出 V2 hash）→ verify_system → 启动 | ≤75 min（脚本已备好，纯执行 ~40 min） |
| 12-21 09:26 起 | 正常开跑 | daemon 按既有注册表跑 P2 → P3/P4 → 晚间链；A 段未全过见 §2.7 处置 | 无人值守 |
| 12-21 12:00 / 15:30 | **只读核对** | 确认护照/快照/复盘链路表现（B2/B4 前置核对） | 10 min |
| **12-21 20:45 之后** | 晚间链全部结束后再动 | 停 daemon → 一次性上 B1（归因表）+ B2 + B3 + B4 + B5 → 测试/体检 → config 快照 → 重启 | ~90 min |
| 12-22 → 12-26 | 阶段 C（每天 ≤2 h） | C6 `_ROOT` 相对化（先）→ C3 CI → C4 文档 → C5a H1 → C2 P6 数据方案 → C5b/C6 其余 | 见 §4 |
| 观察期全程 | 运行纪律 | 每周四张表只填数；不改参、不加删战法、不重编号、不上真钱 | 每周 15 min |

**三条红线：**

1. **A 段未全过 → 不用 `--skip-verify` 跑完整模拟盘。** 三选一：① 修到过再启；② 临时关闭 paper 买入、只采数据（当日不算观察期）；③ 把 12-21 判为无效、12-22 重开。
2. 观察期内：**不加战法、不删战法、不重编号、不改阈值、不清零（唯一窗口 = 12-21 09:26 开盘前）、不上真钱**。任何改动 = `deviation_log.md` 登记 + 新 Freeze 基线。
3. **本观察期只做冒烟测试与筛错，不做统计判卷。** 40 个交易日不可能产出任何「通过/未通过」结论；任何保留/删除决策必须先另做正式检验（≥36 个月数据、预注册）。此条写死入 C1。

---

## 1. 12-20 晚 · 准备（分支/副本，不碰生产；预算 3–4 h）

| # | 动作 | 验收 |
|---|---|---|
| P1 | 备份：`quant_data.duckdb` → `data\backup\quant_data_20261220.duckdb`；`research\quant_research.duckdb` → `research\quant_research_20261220.duckdb` | 两文件存在、大小一致 |
| P2 | `python tools\config_snapshot.py` 记改造前 config hash（填入 §A1 表格） | hash 有记录 |
| P3 | 新建分支 `freeze-v2-20261221`，**在副本/分支上**写好并 dry-run：A1 扫描脚本、A2 三代映射+测试+`strategy_audit` 兜底清理、A3 守卫+纯函数+测试（**若来得及**）、A4 Freeze 文档草稿（文件名 `UPGRADE_FREEZE_20261221.md`）、C1 预注册文档 | 分支上 `pytest` 绿；只读 dry-run 无异常 |
| P4 | C1 预注册文档**写完并签字时间戳**（必须早于 12-21 09:26 第一笔数据） | 文档日期 ≤ 12-21 早于 09:26 |
| P5 | 核算交易日数并写入 C1（SQL 见 §C1） | 数字 + 查询语句 + 日历来源日 落文档 |

> 说明：12-21 早上不再现写代码，只做「停 daemon → 备份 → 部署分支 → 跑验收 → 启动」。**A3 是唯一允许 12-20 晚没写完的项**（月频，最早 12-31 才写下一行；12-21 盘后补完并在当天 20:45 窗口一并验收）。

---

## 2. 阶段 A · 12-21 08:00–09:15（进 Go/No-Go 的阻断项）

> 进 Go/No-Go 的最小集：**A1、A2（含 A2b 兜底清理）、A4 + 全量 pytest + verify_system**。
> A3、A5 可顺延到 12-21 盘前/盘后（不堵 09:26）。

### A1 config strategy_id 全量体检（P0）

**问题**：`strategy_scores`、`disabled_ids`、权重覆盖、黑名单、`score_calibration` 全按 `P5-xx` 字符串索引；漏改旧键（如 `P5-13`）会把「超级中军点火」的权重悄悄变成「箱体回踩」的。

**做法**（12-20 晚已写好，早上只跑）
1. `tools/config_strategy_id_scan.py`（只读）：
   - 正则 **`P(?:2|3|4|5|6|6L)-\d{2}`**（覆盖 P6L-01；不能只写 `P[2-6]`）；
   - 现行集合 = P2–P5 注册表（`core.strategy_catalog.load_registry(force=True)`）**∪ P6-01~03 ∪ P6L-01~04**（注册表只覆盖 P2–P5，不能把合法的 P6 键误报）；
   - `P5-00`（VWAP 防伪 mask，非战法）入白名单；
   - 差集非空 → ERR + `--json` + 退出码 1；空 → OK + 退出码 0。
2. `verify_system.py` 增一条 P0：调上述逻辑，差集非空 → FAIL。
3. 跑扫描 → 差集逐条判断：旧号误留则按 §A2 映射改写/删；有意保留则加白名单+注释。
4. 改后 `config_snapshot.py` 存一版；B5 新键同步 `tests/test_config_contract.py`（死键棘轮会盯）。

**验收**：扫描 `OK`；`verify_system` 该条 PASS；两版 hash 记录。**耗时**：早上 10 min。

### A2 补 ERA3 代际映射（P0，含 A2b）

**问题**：`core/strategy_generations.py` 只有 `ERA2_START_YYYYMMDD = "20261117"`。12-19 重排是第三代（ERA3），未登记；三代同号不同义。

**做法**（12-20 晚已写好）
1. `core/strategy_generations.py` 新增：
   - **`ERA3_START_YYYYMMDD = "20261221"`**（新编号第一个实际交易日）；
   - **`V35_TO_V36_P5`：33 个显式键**（不得用「01~06 不变」的区间写法——测试要 `len == 33`）：

| ERA2 | ERA3 | ERA2 | ERA3 | ERA2 | ERA3 |
|---|---|---|---|---|---|
| P5-01 | P5-01 | P5-12 | P5-09 | P5-23 | P5-18 |
| P5-02 | P5-02 | P5-13 | P5-10 | P5-24 | P5-19 |
| P5-03 | P5-03 | P5-14 | P5-11 | P5-25 | P5-20 |
| P5-04 | P5-04 | P5-15 | P5-12 | P5-26 | P5-21 |
| P5-05 | P5-05 | P5-16 | P5-13 | P5-27 | P5-22 |
| P5-06 | P5-06 | P5-17 | `None`（已删：均线粘合） | P5-28 | P5-23 |
| P5-07 | `None`（已删：趋势结构） | P5-18 | `None`（已删：均线发散起点） | P5-29 | P5-24 |
| P5-08 | `None`（已删：趋势质量） | P5-19 | P5-14 | P5-30 | P5-25 |
| P5-09 | `None`（已删：趋势确认） | P5-20 | P5-15 | P5-31 | P5-26 |
| P5-10 | P5-07 | P5-21 | P5-16 | P5-32 | P5-27 |
| P5-11 | P5-08 | P5-22 | P5-17 | P5-33 | P5-28 |

   - `ERA3_ONLY_P5 = {"P5-29", "P5-30", "P5-31"}`；`V35_DELETED_P5 = {"P5-07","P5-08","P5-09","P5-17","P5-18"}`。
   - **迁移必须两段串联**：`ERA1(< ERA2) → OLD_TO_NEW_P5 → V35_TO_V36_P5 → ERA3`。例：旧 `P5-05A` → ERA2 `P5-07` → ERA3 `None`；旧 `P5-01` → ERA2 `P5-10` → ERA3 `P5-07`。
   - **同串跨代**：`P5-29` ERA2=首板回踩（→`P5-24`）、ERA3=量价齐升（原样）——`canonical_for_era(sid, date)` 必须先判 date 所在代际再迁移。
   - **空日期 fail-open 归 ERA3**：`is_era3("") is True`（与现行 `is_era2("") is True` 的 fail-open 一致），写进测试。
2. **不要改 `legacy_red_id_to_current` 的签名/语义**（`go_live_gate.py:431-447` 自测 fixture 依赖它）。新增 `red_id_to_current_v3(sid, trade_date)` 走三代链；`canonical_for_era` 改走三代；`red_card_gate.py` docstring 过期编号清掉。
3. **联动方确认（必须写进 A2 清单，不止改测试）**：
   - `core/stop_rule_backtest.py:558` `canonicalize_many(..., signal_date)`：`Trade.signal_date` 是 YYYYMMDD，三代链后自动正确，**无需改代码**；`signal_date` 为空时回退 `signal_dates.get(id(t))`、再空传 `""` → fail-open 落 ERA3（已在上面写明并测试）。
   - `tools/strategy_audit.py:197` 硬编码 `canonicalize_many(..., "20261216")`：该表是 **ERA2 口径数据，故意走三代链再映射一次是对的**——**加注释「此处 20261216 为 ERA2 日期，故意经三代链折算，不要当成 bug 改成 ERA3 日期」**，免得后人误改。
4. **`tools/strategy_audit.py` 三处兜底必须删（A2b，否则 A2 白做）**——第 79/157/197 行：
   `for cid in (canonicalize_many([str(sid or "")], d) or [str(sid or "")]):`
   ERA3 下旧 `P5-07`（=趋势结构，已删）经 `canonicalize_many` 返回 `[]`，`or [str(sid)]` 会把 `"P5-07"` 原样送回，而 ERA3 的 `P5-07` 是「核心四因子共振」——把已删策略旧样本记到新策略头上，正是 A2 要封的洞。**改为 `for cid in canonicalize_many([str(sid or "")], d):`（空即丢弃，不兜底）**；三处都改，改完跑 `python tools\strategy_audit.py`（只读模式）不报错。
5. **既有测试改动清单 = 4 条**（不只 3 条，`tests/test_red_card_gate.py`）：
   - `test_era2_ids_pass_through_unchanged`（:73-74 区间）→ 拆成两个区间，**不要写错方向**：
     - **ERA2 区间**（`"20261120"`）：`canonical("P5-13","20261120") == "P5-13"`（ERA2 原样）；`canonical("P5-07","20261120") is None`（ERA2 的 07=趋势结构→ERA3 已删）；`canonical("P5-19","20261120") == "P5-14"`（→ERA3）；
     - **ERA3 区间**（`"20261221"`）：`canonical(sid,"20261221") == sid` 对全部 6 个示例成立（原样返回）。
     - ⚠ 不要把 `"20261120"` 当成 ERA3 而断言 `canonical("P5-07","20261120")=="P5-07"`——那是错的。
   - `test_era_boundary_is_20261117` 的 `is_era2("") is True` → 改为 `is_era3("") is True`（新增 is_era3 函数），或按三态 `is_era3/is_era2` 重写；
   - `test_canonicalize_many_dedups_and_drops`（:95-97，原断言 `["P5-07"]`）→ **第 4 条会红的**：`canonicalize_many(["P5-05A","P5-07","P5-13"], "20261110")` 在三代链下：`05A→07→None` 被丢；裸 `P5-07`(ERA1)=资金确认?→`OLD_TO_NEW`→`P5-13`→`V35_TO_V36`→`P5-09`? 按 OLD_TO_NEW_P5 实际落点重算——**写代码时以 OLD_TO_NEW_P5 实际值重算期望值**（不照抄旧断言），并保序去重；
   - `legacy_red_id_to_current("P5-07") is None` 保持（走老函数）不动。
6. 新单测 `tests/test_strategy_generations_era3.py`：
   - `len(V35_TO_V36_P5) == 33`；`None` 恰 5 个；28 个映射值 ∪ `ERA3_ONLY_P5` == 注册表 P5-01~31 无缺无重；
   - 四代边界：`canonical("P5-05A","20261116") is None`、`canonical("P5-01","20261116") == "P5-07"`、`canonical("P5-13","20261218") == "P5-10"`、`canonical("P5-07","20261221") == "P5-07"`；
   - 跨代同串：`canonical("P5-29","20261218") == "P5-24"`、`canonical("P5-29","20261221") == "P5-29"`；
   - `is_era3("") is True`、`is_era3("20261220") is False`、`is_era3("20261221") is True`。
7. **预期效果要说清**：12-20 清零后 `go_live_gate.json` 的 `red_cards` 很可能是空数组（`reset_paper_simulation.py:164` 写 `[]`）——**A2 今天改完不会立刻看到红牌拦什么**；它的价值在历史数据重算的正确性与未来红牌的口径。别在 12-21 早上因为「看不到红牌」而怀疑它没生效。

**验收**：全量 `pytest tests -q` 绿（含 4 条改后既有断言 + 新 ERA3 测试 + strategy_audit 兜底已删）；`verify_system` 不红。**耗时**：早上 10 min（跑测试）。

### A3 前进样本守卫 + 清理样本内行（P0，**可顺延至 12-21 盘后**）

> 顺延理由：`forward_paper_nav` 月频，最早 12-31 才再写一行。但 12-21 当天必须做完（并入 20:45 窗口验收）。

**问题**：`forward_paper_nav` 首行 `202610/H1` 落在 5 年样本内；`_refresh_research_data` 失败不中断；原「新鲜度 = 当日」在月末 15:20 永远失败。

**实际 schema（12-20 晚已核实 `tools/research_forward_paper.py:42-45`）**：
```
month VARCHAR, strategy VARCHAR, month_end_date VARCHAR, nav DOUBLE,
monthly_return DOUBLE, monthly_benchmark DOUBLE, monthly_excess DOUBLE,
created_at VARCHAR, note VARCHAR    PRIMARY KEY (month, strategy)
```
**没有 `signal_day` 列。** `month` 是 6 位 `YYYYMM`（`:87` `str(last["signal_day"])[:6]`），`month_end_date` 才是信号日（YYYYMMDD）。

**做法**（12-20 晚已写好；**DELETE 语句已改正**）
1. 备份研究库（P1 已做），停 daemon 后删除污染行——**先查列再拼 SQL，不硬写不存在的列**：
   ```sql
   PRAGMA table_info('forward_paper_nav');   -- 确认实际列名（旧 schema 可能不同）
   -- 仅用 month_end_date（= signal_day，YYYYMMDD）判据；不要用 month <= '202612'
   DELETE FROM forward_paper_nav WHERE month_end_date <= '20261218';
   ```
   - ❌ 不得写 `signal_day <= ...`（列不存在，Binder Error）；
   - ❌ 不得用 `month <= '202612'`——12-31 收盘后写出的 `month='202612'`（`signal_day=20261231 > 12-18`）是合法前进样本，`<=` 会把它误删；
   - 若库里有旧 schema（含 `signal_day` 列）以 `PRAGMA table_info` 为准决定列名；
   - 打印 `SELECT COUNT(*)` 删除前后行数留档。
2. `tools/research_forward_paper.py` 加闸：
   - 闸抽成纯函数 `_is_forward_eligible(signal_day)`；**先 `str(s).replace("-","")` 规整成 YYYYMMDD** 再比 `> "20261218"`；闸作用在 `run_forward` 写 `last` 之后、写库之前（`last["signal_day"]`）；
   - `_refresh_research_data` **同时查外层 `ok` 与嵌套 `daily["ok"]` / `daily_basic["ok"]`**（`research_tushare_probe.py` 的 fetch_daily 返回自己的 ok 字段，只查外层会漏）；任一失败 → fail-closed：不写入、写 `data/runtime/state/research_forward_blocked.json`、告警推企微；
   - 新鲜度**不用自然日当日**：改为「研究库最新交易日 **≥ 上一个完整月末**」（要写的就是上月）/ 以 `last["signal_day"]` 所在完整月数据存在为准；允许 T-1。
3. 单测（沿用 `--self-test` 或 pytest）：`_is_forward_eligible("20261030") is False`、`_is_forward_eligible("2026-12-18") is False`、`_is_forward_eligible("20261231") is True`；refresh 失败桩（外层失败 + daily 嵌套失败各一）→ 断言不写 + blocked 文件生成。
4. 确认 daemon 月末 15:20 job 对非 0 退出码的处理（搜 `forward_paper`）。

**验收**：`SELECT * FROM forward_paper_nav` 无 `month_end_date <= '20261218'` 行；单测绿；模拟失败 → blocked 文件 + 告警。

### A4 偏离登记 + Freeze 基线（P0）

1. **`docs/deviation_log.md` 尾部追加两行**，对齐原文 6 列（日期 / 想改什么 / 动机 / 对应预注册状态 / 24h 后是否仍要做 / 签字），**并写明「事后追溯、未走 24h 冷静期、已执行」**：

| 日期 | 想改什么 | 动机（一句话） | 对应预注册状态 | 24h 后是否仍要做 | 签字 |
|---|---|---|---|---|---|
| 2026-12-19 | 删 5 条负 P5（旧 07/08/09/17/18）、重编号 70 条、增 6 条 | 旧 scorecard 为负→删；右侧可解释→增；连续性 | **事后追溯登记（未走 24h，已执行）**；偏离 Freeze 20261218 永久红牌 | 是（本人追认，见 GIT ca2d239） | 本人 |
| 2026-12-20 | 模拟盘六表+统计 9 表清零，观察期重置 20261221→20270220 | 新旧编号不可混桶，统一从 0 观察 | **事后追溯登记（未走 24h，已执行）**；原 2027-01-25 判卷日降级为「数据与复现检查点」 | 是（本人追认，见 GIT 308b058） | 本人 |

2. **Freeze 文档按日期命名：`docs/UPGRADE_FREEZE_20261221.md`（标题写「Freeze v2」）**——沿用仓库既有的「`UPGRADE_FREEZE_<日期>.md`」命名法，按文件名日期排序天然正确，避免「V2 vs 2027」的字典序歧义（`UPGRADE_FREEZE_V2…` 与 `UPGRADE_FREEZE_2027…` 一起时字符串序不可靠）。内容：
   - **唯一一个 `config_sha256` 字段**（不并列 v2/v2.1 两个 hash——`parse_frozen_hash` 用 `re.search` 取**第一处**匹配，两个 hash 会永远读到旧的、B5 后一直报 `CONFIG_HASH_MISMATCH`）；
   - B5 改完 config 后**直接改这一个字段**（由脚本写回），文档其余处用「v2.1 变更说明」段注明「仅参数搬家、值未变」；
   - 现行表：P2 4 / P3 15 / P4 20 / P5 31 = 70 + P6 3 + P6L 4；
   - 前进样本起点 `20261221`；正式判卷日按 C1：**本观察期只做冒烟与筛错**，正式检验另做；
   - v2 永久红牌（至 20270220）：不加/删战法、不重编号、不改映射语义、不改阈值/权重/disabled_ids、不新增清零、不上真钱、新 6 条单桶不并入主权重；
   - 白名单：正确性 bug 修、观测接线、测试、文档、CI（需在 CHANGELOG 写一行）。
3. **`tools/upgrade_guard.py` 必须改代码（两处）**：
   - `FREEZE_DOC`（第 27 行）写死 12-18 文件 → 改为 `_latest_freeze_doc()`：`glob("docs/UPGRADE_FREEZE_*.md")`，**按文件名中抽出的日期 `YYYYMMDD` 排序取最大**，不是按字符串全名；默认参数用该函数（不要保留旧常量默认）；
   - `parse_frozen_hash` 保持取「第一处 `config_sha256` 匹配」即可（配合 A4 的「唯一 hash 字段」规矩）；
   - 旧的 `UPGRADE_FREEZE_20261218.md` **保留不删**（历史审计）。
4. 跑 `python tools\upgrade_guard.py`：验收输出 `frozen_sha256` == `UPGRADE_FREEZE_20261221.md` 里的 hash（不是 12-18 旧值）。

**验收**：deviation 两行 6 列对齐；Freeze 文档存在；`upgrade_guard` 输出指向 20261221 hash。

### A5 旧编号运行态残留清扫（P1，可顺延）

确认无 12-19 前、带旧编号的活跃行（有则归档 `archive/` 并记 `cleaned_20261221.json`）：`data/runtime/state/` 的 pending/队列 JSON；`*_shadow.jsonl` 中 ≤12-20 的日期行；`signal_log` / `signal_strategy_ledger` / `signal_pnl` / `signal_scorecard` / `strategy_effectiveness` / paper 六表（应空或只有 12-21 之后行）；`push_history.json`（可选）；`sniper_pipeline_state.json` 语义。

### 2.7 09:15 放行检查（Go/No-Go）

```text
□ A1 config 扫描 OK；verify_system 新 P0 PASS
□ A2 全量 pytest 绿：
   - tests/test_strategy_generations_era3.py 新测试全绿
   - tests/test_red_card_gate.py 4 条改后断言绿
   - tools/strategy_audit.py 三处 or [str(sid)] 兜底已删且脚本可跑
□ A4 deviation 两行 + docs/UPGRADE_FREEZE_20261221.md 存在（单一 config_sha256）
   + upgrade_guard.py 已改 _latest_freeze_doc + 输出 frozen_sha256 == 20261221 hash
→ 全过：09:15 启动 daemon（正常 start_daemon_24x7.bat）
→ 未全过：**不用 --skip-verify 跑完整模拟盘**。三选一：
  ① 修到过（错过 P2 则 12-21 不算有效观察，12-22 重开）；
  ② 临时关闭 paper 买入闸（只采数据，当日记为「采集日」）；
  ③ 判 12-21 无效、12-22 重开（须在 09:26 开盘前决定，盘后清场，见 §7）。
```

---

## 3. 阶段 B · 12-21 20:45 之后（晚间链全部结束后，停 daemon 一次性上）

> 不能 15:30–21:00：daemon 19:45 同步 → 19:46 HiThink → 19:55 P1 → 20:05 P5 → 20:06 P6 → 20:12/20:15 P6L → 20:30 VACUUM。期间改 config/engine/screener 并重启 = 半成品窗口；改 config 不重启 = 内存旧值。
> **纪律**：19:45–20:35 不动任何已加载模块；新 job 必须在 **20:30 之前（20:22 / 20:28）** 或 **21:00 后**，避开 VACUUM 独占窗口。
> **单写者**：daemon 内新增任务**进程内 import 调函数**，不用 subprocess 调 `tools/*.py`（会被 daemon 自己的 DuckDB 单写者锁挡住）。

### B1 归因表 + 四桶（P1，最高优先）

**不做 sleeve NAV**：单 300 万现金池，三 sleeve 共用现金，分组求和只是「市值分布」不是净值；分虚拟现金 = 改资金约束/仓位分配 = 观察期第一天就违纪。

**做法**
1. 新表 **`paper_sleeve_attribution(trade_date, sleeve, n_trades, realized_pnl, unrealized_pnl, gross_exposure, avg_cost, win_rate, avg_hold_days)`**，每日收盘结算（15:05 `daily_settle`）后由 `reporting` 落行。**指标口径写死**（周表填数才不漂）：
   - `realized_pnl` = **当日**已平仓的已实现盈亏（元）；
   - `unrealized_pnl` = **当日收盘**持仓的浮动盈亏快照（元）；
   - `n_trades` = **当日**成交笔数（不含累计）；
   - `gross_exposure` = 当日收盘持仓成本/市值敞口（元）；
   - `avg_cost` = 当日持仓平均成本；
   - `win_rate` = **当日已平仓中盈利笔数 / 当日已平仓笔数**（无平仓则 NULL）；
   - `avg_hold_days` = **当日已平仓仓位的平均持有天数**（无平仓则 NULL）；
   - 累计口径（累计已实现、累计净值、加权胜率）**在查询层用 `SUM/AVG OVER (PARTITION BY sleeve ORDER BY trade_date)` 派生，不落表**。
2. **四桶**（从 `paper_order.strategy_ids` 派生，历史订单可回填，不改表结构）：
   - 先 **strip `P5-00`**（VWAP 防伪 mask，不是战法；不剔会把所有带防伪标记的单都归进 mixed）；
   - 全部命中 ∈ 新 6 条（P4-18/19/20、P5-29/30/31）→ `new`；
   - 全部 ∈ 老 64 条（70 − 6）→ `legacy`；
   - 其余（新旧混合）→ **`mixed`**（单列，不并进任何桶）；
   - P6 中线 / P6L → `long`。
   映射表写在 `strategy_labels.py` 旁（单一来源）。
3. **同票去重不重造**：`engine.py:1925` 已有 `held` + `ALREADY_HELD`（同票同日同池只买一笔）。B1 改成「核实 + 补一条**跨池**（P4 已买、P5 再命中）只开一笔的测试」。
4. 修正笔误：现行 **70**（P2–P5）+ P6 3 + P6L 4 = 77；legacy = 64。

**验收**：当日 `paper_sleeve_attribution` 有 4 桶行；`new` 桶只含 6 条新号；`mixed` 单列；带 P5-00 的单不误进 mixed；跨池去重测试绿。**耗时**：60 min。

### B2 数据护照：接生产者 + 日期新鲜度（P1，纯观测可放 12-22 早 08:00–08:40）

1. **`evaluate_passport(passport, *, min_coverage=0.95, allow_fallback=False, expected_trade_date: Optional[str] = None)`**——新参数**默认 `None`（不传就不校验日期）**，否则现有 4 处调用（`passport.py:198-200` 自测、`tests/test_observation_optimization.py:15-21`、`engine.py:1857`）会直接失败；**engine 必须先算好当日 `trade_date` 再传入**（从 `trade_date` 参数或 `now_bj` 取当日，YYYYMMDD 规整）；日期不一致 → `data_insufficient/stale` + reason `PASSPORT_DATE_MISMATCH`。
2. **08:50 早盘同步成功后也 save 一次护照**（不只在 19:45）；
3. **前 3 天先 shadow**：只记 `DATA_PASSPORT_WOULD_SKIP` 流水、不真拦，确认不会误拦全市场后再切 enforce（影子五步法）；
4. 覆盖率分母 = **P1 可投资域**（过 120 亿闸后的域），不是 `stock_basic` 全量（现 `market_snapshot.py` 除以全市场 ≈0.3，真接上会全拦）；
5. **`make_passport` 缺 coverage 改 unknown/incomplete**（`evaluate_passport` 不接受无 coverage 的 ok）与 `signal_logger` 的 `it.get("data_coverage_ratio", 1.0)` 改 `None` **同一次提交**（只改一处会留假章）；
6. 扫描产物进 pending/paper 前 `attach_to_signal(passport)`；
7. 集成测试 `tests/test_passport_wiring.py`：三种护照（`coverage<0.95`、`fallback_used=True`、**过期日期**）→ `_on_signals_tx` 分别产出 `DATA_PASSPORT:` / `...DATE:` SKIP 流水；
8. `core/observation/*.py` 的 `except Exception: pass` 升级为 `logging.warning` + 失败计数 `observation_failures.json`。

**验收**：`data_passport_current.json` 存在、coverage 对齐 P1 域、含 `trade_date`；三种护照测试绿；12-22 早盘复盘可见「🗂 数据状态」且日期=当日。**耗时**：90 min。

### B3 观测任务挂调度（P1，纯观测）

1. daemon 注册表新增（进程内调用）：**`20:22 market_snapshot`**、**`20:28 strategy_cards`**；依赖 19:45 同步成功，缺当日数据 → 告警不写旧数。
2. **复盘/快照时序**：`paper_review` 现役 15:10、快照 20:22 才生成——15:10 复盘永远看不到当日快照。**采用 B**：复盘留 15:10，展示「**上一交易日快照 + 数据日期**」，不用 `==当日` 校验；当日快照 20:22 给晚间/次日复盘。
3. `build_market_snapshot` 涨跌停改用 `constants.get_limit_up_pct(ts_code, name)`（20cm/ST 按板块）；去 `tools/market_snapshot.py` 的 `LIMIT 6000` 或按 `trade_date` 全量 + 计数校验。
4. 新鲜度守卫：展示前校 `trade_date`，过期显示「—（快照缺失）」。

**验收**：20:28 后 `state/market_snapshot.json`、`strategy_cards` 产物时间戳=今日；次日 15:10 复盘「📊 市场快照」显示上一交易日数据且带日期。**耗时**：45 min。

### B4 策略卡片：接红牌与统计、去「全允许」误导（P1）

1. `tools/strategy_cards.py` 读 **`go_live_gate.json` 的 `red_cards` + `strategy_audit.json` / `strategy_effectiveness` 最新可用统计**（清零后 go_live_gate 可能是空红牌，不能只看它），显示「数据截至 X 日」；
2. 无样本一律 **「无样本·观察中」**，**不出现裸「允许」**；脚注：「允许 = 未被红牌/停用拦，不代表已验证」；
3. 重新生成 `docs/STRATEGY_CARDS.md`。

**验收**：70 条无一条裸「允许」；脚注+数据日期存在。**耗时**：30 min。

### B5 新 6 条阈值进配置（P1，canary 不改值）

1. P4-18/19/20 硬编码迁入 `P4TailScreenerConfig`（`s3x_` 前缀）。
2. P5-29/30/31 硬编码（`wr>=60`、`atrp<=4.0`、`0.98/1.01`…）迁入 `P5PostmarketConfig`——**现有 `s29_*/s30_*/s31_*` 已被旧 P5-24/25/26 占用**；**新建字段名 `n29_/n30_/n31_` 并在 dataclass 里加这 9 个字段**（否则 `cfg.n29_*` 会 AttributeError），config 加显式注释映射。
3. **改哪里**：`config.yaml` **不在仓库根目录**（已核实：仓库内无该文件、被 `.gitignore` 忽略、只存在于 `D:\xiaojie` 生产目录）——**在 `D:\xiaojie\config.yaml` 改**；dataclass 字段改在仓库代码里（同步 push）；改完 `config_snapshot.py` 回写 `UPGRADE_FREEZE_20261221.md` 的**唯一** `config_sha256`（见 A4），并跑 `upgrade_guard.py` 应 PASS。
4. `strategy_scores` 权重：新 6 条若在权重表则移出并记录（`new` 单桶不并入主权重）；不在则保持。
5. **验收不看 grep**（`thr_nm_s3` 等是动态阈值、grep 会误报）：改为「**迁移前后 20 组样本输出逐位相等**」对比测试 + `test_config_contract.py` 同步 + config 扫描 OK。

**验收**：20 组 bit-equal；两 screener 测试绿；扫描 OK；`upgrade_guard` 输出与 Freeze 文档 hash 一致。**耗时**：45 min。

---

## 4. 阶段 C · 12-22 → 12-26（每天 ≤2 h）

| # | 任务 | 要点 | 验收 |
|---|---|---|---|
| **C1** | **预注册判卷文档** `docs/OBSERVATION_V1_PREREG_20261221.md`（12-20 晚写完签字） | 写死：① **本观察期（~40 日）只做冒烟/筛错，不做统计判卷、不产出通过/未通过、不构成上真钱依据**；任何留/删须另做正式检验（≥36 月、预注册）；② Primary（供冒烟参考）= 组合日收益 − 基准，基准含**现金拖累**：`r_bench_t = cash_weight_t*rf_t + (1-cash_weight_t)*r_equal_weight_t`；或日收益回归 alpha>0 并报 beta；③ **block bootstrap 块长写死 5 日**；④ **确切交易日数写成可复现查询**（见下）——`dim_trade_calendar` 列是 **`trade_date`（不是 cal_date）**，schema `(exchange, trade_date, is_open)`（`_schema_v26.py:255-258`），执行前 `PRAGMA table_info('dim_trade_calendar')` 确认列名/日期格式（库内有两种格式可能，参照 `data/db_core/_trade_dates.py:102` 的写法）：`SELECT COUNT(*) FROM dim_trade_calendar WHERE is_open = 1 AND trade_date >= '20261221' AND trade_date <= '20270220';` 把**数字 + SQL + 日历来源日**抄进文档；若 <40，先定「最小独立日」阈值要不要改；⑤ 决策表：延长最多一次（+1 月），40 日内不按单策略榜删改 | 文档存在、日期早于 12-21 09:26、含签名与 SQL |
| **C2** | **P6 数据方案** `docs/PLAN_P6_DATA_20261222.md` | 「受控迁移」（research 5 年 daily_data 按主库 schema：dry-run→schema/行数校验→备份→一次性导入→可回滚）或「P6 只读连研究库」；README/白皮书写明全上线= P2–P5+P6L、P6 待数据 | 方案文档+选定方案 |
| **C3** | **CI** `.github/workflows/ci.yml` | ①**先做 C6 的 `_ROOT` 相对化**；CI 用 `windows-latest`；②**`upgrade_guard.py` 在 CI 必红**——`check()` 读 `go_live_gate.json`（被 gitignore）与 `config.yaml`（被 gitignore），dummy config 的 hash 永远 ≠ 冻结 hash → `CONFIG_HASH_MISMATCH`、缺 gate → `GATE_UNREADABLE`。解决：给 `upgrade_guard.py` 加 **`--ci` 模式**（跳过 hash/gate 只做语法/自检，或读一份 CI 生成的 dummy freeze 文档且其 `config_sha256` = dummy config hash）；③ `test_config_contract.py` 读真实 `config.yaml` → CI 无 config 会 **fail**（不是 skip）→ `skipif not exists(config.yaml)` 或最小 fixture；④ `conftest.py` QA 库可建；⑤ 流水：`compileall → pytest → build_docs --check → secret_scan → upgrade_guard --ci` | Actions 绿 |
| **C4** | **文档漂移** | **12-21 当天顺手改 README 红牌一行**（重编号后「红牌 P5-07/08/09/16/19」指别的策略）；README「当前状态」改 12-20 口径；`USER_MANUAL` P5-29/30/31 旧名与 20/31 矛盾；`APP_VERSION` V33.0；`strategy_audit.py:197` 的注释（见 A2）；脚本生成状态段+版本一致性进 `build_docs --check` | 全仓 grep 无旧口径 |
| **C5a** | **H1 口径修正（本周）** | ① **研究库 `daily_data` 无 `adj_factor`**（`research_tushare_probe.py:110` 的 `_DAILY_COLS` 无复权因子，也没拉该接口）→ **不补拉接口**，用「**显式加回税前 `cash_div` + `stk_div` 送转**」替代复权价；② 体检 `dividend` 表（59 月仅 2 月命中红利税；查 div_proc/ex_date 空值率）；③ 补 **000922.CSI + 510880/515080 买入持有对照**；④ `TRIAL_N` 据实；⑤ 更新 `UPGRADE_H1_OPERATOR_SPEC.md` 指纹（97fef6ca→实际 fd05a924、10b59c83→实际 8f808df1） | 结果 JSON 含 ETF 对照；指纹一致 |
| **C5b** | **H1 正式检验（下周，另做）** | 真滚动 walk-forward + purge/embargo **属改试验定义**，走 trial log + 新预注册，不塞本周；「Δ≤1.0%/月 → NOT-TESTABLE → 不上真钱」锁死；若仍跑不过红利 ETF → §5.6 合法终局（ETF 定投） | 新预注册 + 新指纹 |
| **C6** | **AI 收口 + 小修** | `paper_review.py:29` `_ROOT` → `Path(__file__).resolve().parents[2]`（**排在 C3 前**）；`ai_research.PROVIDERS` 加 `XJ_` 前缀（`XJ_DEEPSEEK_API_KEY` 优先）；`hashed_key` 只回 configured 布尔；`_deepseek_narrative` 统一走 `run_research()` 或留 `XJ_NO_DEEPSEEK`；`scripts/archive` 引用文档改路径或留 shim；清 `data/_probe_write.py` | grep `D:\xiaojie` 仅剩合理位置；secret 扫描 OK |

> 顺序：C4 的 README 一行（12-21 顺手）→ C6 `_ROOT` → C3 CI → C5a → C2 → C5b → 其余。

---

## 5. 观察期运行手册（12-21 → 2027-02-20）

### 每交易日自动
08:50 早盘补位（→ 写护照）→ 09:26 P2 → 盘中 P3/P4 → 15:05 结算（写 `paper_sleeve_attribution`）→ 15:10 复盘（上一交易日快照）→ 19:45 同步（→ 写护照）→ 19:55 P1 → 20:05 P5 → 20:06 P6 → 20:12/20:15 P6L → **20:22 快照 → 20:28 卡片** → 20:30 VACUUM → 20:45 后维护。

### 每周五 15 分钟（只填数，不改参数）
| 表 | 来源 | 看什么 |
|---|---|---|
| 70×70 共命中矩阵 | 复活 `scripts/archive/strategy_correlation_matrix.py` | 重合 >60% 的簇=重复计数 |
| 分数带分层表 | signal_log 分数带 × T+1/T+3/T+5 前向收益 | 单调性 |
| 数据新鲜度/护照状态 | `data_passport_current.json`、`market_snapshot.json` 时间戳 | 断链 |
| skip reason 分布 | paper skip 流水 | 全拦=闸坏了 |

### 违纪即停
02-20 前任何「调阈值/加一条/删一条」→ 先写 `deviation_log.md`，24h 后仍要做 → 视为新实验、新基线，旧样本另行归档不得混桶。

---

## 6. 今日验收清单（DoD）

```text
阶段 A（09:15 前，最小集 A1/A2/A4）
□ config_strategy_id_scan.py（P(?:2|3|4|5|6|6L)-\d{2}，含 P6/P6L，白名单 P5-00）OK；verify_system 新 P0 PASS
□ strategy_generations.py：ERA3_START="20261221" + 33 键 + ERA3_ONLY + is_era3；两段串联链；空日期 fail-open=ERA3
□ 保留 legacy_red_id_to_current；新增 red_id_to_current_v3
□ tools/strategy_audit.py 三处 or [str(sid)] 兜底已删（空即丢弃）；:197 加「ERA2 口径故意走三代链」注释
□ tests/test_red_card_gate.py 4 条改后断言绿（含 ERA2/ERA3 区间分开写、canonicalize_many 重算期望值）
□ tests/test_strategy_generations_era3.py 全绿
□ deviation_log.md 两行 6 列、标「事后追溯未走 24h」；docs/UPGRADE_FREEZE_20261221.md 存在（单一 config_sha256）
□ upgrade_guard.py 改 _latest_freeze_doc（glob+按日期抽排序），输出 frozen_sha256 == 20261221 hash
□ 全量 pytest + verify_system 绿
阶段 A 可顺延（12-21 当天完成，并入 20:45 窗口验收）
□ forward_paper_nav：DELETE 用 month_end_date <= '20261218'（先 PRAGMA 查列、不得用 signal_day/month<=）；打印删除行数
□ research_forward_paper.py 纯函数闸（YYYYMMDD 规整）+ 外层与 daily/daily_basic 嵌套 ok 检查 + T-1 新鲜度 + blocked 告警
□ 运行态无旧编号残留
阶段 B（20:45 后）
□ paper_sleeve_attribution 当日 4 桶（new/legacy/mixed/long）；指标口径按定义；strip P5-00；未做 sleeve NAV；跨池去重测试绿
□ data_passport_current.json 存在、coverage 对齐 P1 域、含 trade_date；evaluate_passport 新参数默认 None；08:50 也写护照；前 3 天 shadow
□ daemon 进程内 20:22 快照 / 20:28 卡片；复盘 15:10 显示上一交易日快照+日期
□ 涨跌停按 get_limit_up_pct；卡片读红牌+统计、无裸「允许」、带数据日期
□ 新 6 条阈值迁 config（n29_/n30_/n31_ 新字段 + dataclass 9 字段）；20 组 bit-equal；test_config_contract 同步；Freeze 唯一 hash 已更新；upgrade_guard PASS
提交
□ 单/分 commit（feat(governance)/fix(passport)/test(era3)）；build_docs 重建；config 快照 A1 后、B5 后各一版
```

---

## 7. 回滚方案

| 环节 | 回滚 |
|---|---|
| config | `config_versions/` 快照一行还原 |
| 代码 | 独立 commit `git revert` |
| 主库 | `quant_data_20261220.duckdb` 整库还原（停 daemon 后） |
| 研究库 | `quant_research_20261220.duckdb` 还原 |
| 观察期样本 | **唯一清零窗口 = 12-21 09:26 开盘前**（当日首笔成交前）。12-21 开盘后若发现污染，**12-21 这一天的已成交样本已被看过，严格不算「未进入」**——此时清零须记 deviation，且 12-21 判为无效日、12-22 重开。12-22 起任何清零即违纪 |

---

## 8. 附：命令速查（PowerShell，`D:\xiaojie`）

```powershell
$py = ".\_pyenv\venv\Scripts\python.exe"
# 12-20 晚
& $py tools\backup_snapshot.py
& $py tools\config_snapshot.py
# 12-21 08:00
Get-Process python -ErrorAction SilentlyContinue | Where-Object { $_.Path -like "*xiaojie*" } | Stop-Process
& $py tools\config_strategy_id_scan.py
& $py -m pytest tests\test_strategy_generations_era3.py tests\test_red_card_gate.py -q
& $py verify_system.py
& $py tools\upgrade_guard.py
# 启动
.\start_daemon_24x7.bat
# A3（研究库核对；DELETE 前先 PRAGMA 查列）
& $py -c "import duckdb;con=duckdb.connect('research/quant_research.duckdb',read_only=True);print(con.execute(\"PRAGMA table_info('forward_paper_nav')\").fetchall());print(con.execute('SELECT * FROM forward_paper_nav').fetchall())"
# C1 交易日数（先 PRAGMA 确认列名/格式）
& $py -c "import duckdb;con=duckdb.connect('data/quant_data.duckdb',read_only=True);print(con.execute(\"PRAGMA table_info('dim_trade_calendar')\").fetchall());print(con.execute(\"SELECT COUNT(*) FROM dim_trade_calendar WHERE is_open=1 AND trade_date>='20261221' AND trade_date<='20270220'\").fetchone())"
# 20:45 后 B 段验证
& $py tools\db_inspector.py
& $py tools\market_snapshot.py --trade-date 20261221
& $py tools\strategy_cards.py
# 阶段 C 例行
& $py -m compileall -q core data tools service ui
& $py tools\build_docs.py --check
& $py tools\secret_scan.py
```

---

## 9. 一页总结

> **12-21 一句话**：08:00 前脚本已备好，09:15 前只做「部署 + 跑验收」，全过才启完整模拟盘；未全过**不拿 `--skip-verify` 冒险**，宁可 12-22 重开。
> A 段封三处静默错误源（配置错位 / 三代映射 + strategy_audit 兜底 / 前进样本污染），B 段在 20:45 晚间链结束后一次性上归因表+护照+快照+卡片（**不做 sleeve NAV**，只做四桶归因），不做任何改买卖规则的事。
> 从今天起 ~40 个交易日：**每周只填四张表，不碰参数；本观察期只做冒烟与筛错，不做统计判卷**——真正的判卷要等正式检验（≥36 个月、预注册）。现阶段的"选好股"靠干净样本 + 分层单调性 + 组合净超额 CI（含现金拖累与 5 日块长）三把尺子，而不是再加战法。

---

## 10. R2 → R3 修订对照（本轮新增/修正）

| # | 上轮遗留 | R3 处理 |
|---|---|---|
| 1 | A3 DELETE 用了不存在的 `signal_day` 列；`month <= '202612'` 会误删合法 202612 | 只 `WHERE month_end_date <= '20261218'`；先 `PRAGMA table_info`；删前后打印行数；schema 实证写入 |
| 2 | upgrade_guard 读第一处 hash；V2/2027 字典序不可靠 | Freeze 文件名改 `UPGRADE_FREEZE_20261221.md`（日期命名）；**单一 config_sha256 字段**、B5 后直接改它；`_latest_freeze_doc()` 按文件名日期排序 |
| 3 | `strategy_audit.py` 3 处 `or [str(sid)]` 兜底把已删号重新写回 | 新增 **A2b**：三处删兜底、空即丢弃、要跑脚本验证 |
| 4 | `stop_rule_backtest` / `strategy_audit:197` / 第 4 条红测试未列进 A2 | 全部列入 A2 第 3、5 步（含 `canonicalize_many` 期望值重算、`"20261216"` 注释） |
| 5 | CI 里 upgrade_guard 必红（dummy config hash ≠ 冻结 hash / 无 gate） | C3 改：`--ci` 模式或 dummy freeze 与 dummy config hash 对齐；`test_config_contract` skipif/fixture；windows-latest |
| 6 | `evaluate_passport(expected_trade_date)` 改签名会打破现有调用 | 新参数**默认 None**；engine 先算 `trade_date` 再传 |
| 7 | mixed 桶未剔除 `P5-00` | 派生规则先 strip `P5-00` |
| 8 | C1 交易日数只写数字；SQL 列名错（`cal_date`） | 写成可复现 SQL，列名 `trade_date`（已按 `_schema_v26.py` 核实），先 PRAGMA 确认 |
| 9 | B5 改 config.yaml 的位置未说明 | 明确在 `D:\xiaojie\config.yaml` 改（仓库无该文件、被 gitignore），dataclass 字段同步仓库 |
| 10 | B1 指标口径未定义 | realized/unrealized/n_trades/win_rate/avg_hold_days 七项口径写死，累计查询派生 |
| 11 | 12-20 晚预算低估；A3 夜间要求不一致 | 预算改 3–4 h；A3 允许 12-21 盘后补、并入 20:45 窗口验收 |
| 12 | 「A2 改完今天会不会看到红牌」的预期 | 明写：清零后 red_cards 为空，A2 今天不改变行为，只影响历史重算与未来红牌 |

---

*本计划书为内部工程/研究记录，不构成投资建议。*
