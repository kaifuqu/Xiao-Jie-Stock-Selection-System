# CHANGELOG · 小杰AI选股系统 Pro

> 版本节奏说明：早期迭代记录散见于 `docs/` 下的各期升级日志与审计报告（详见各条目「详情」链接）。本文件按时间倒序汇总。

## V33.0 · 2026-11-30（当前基线 · 出场阶梯 v3 发版）

> 本版核心：出场结构从「固定 -3%/+6%」切换为 **ATR 阶梯 v3 + 组合级风控四闸**，
> 规则版本戳 `v2026-11-30A`。`regime_gate_mode` 仍为 `shadow`，
> 按 `docs/PLAN_EXIT_LADDER_V3_20261127.md` §4 第⑥步在观察期满后单独切换
> （就绪判定：`python tools/regime_gate_switch_readiness.py`）。

### 2026-11-30 · 第二批：H1 情绪硬闸 + 卖出冷却 + 买入分数下限 + 悲观口径补 ATR

- **H1 情绪硬闸（`core/sentiment_shadow.py` → `entry_gate`）**：扫描写入的情绪分
  ≤35 → 全部池禁新开仓（`all_block`）；35<x≤45 → P5 禁入队/禁执行（`p5_block`）；
  引擎买入批前统一判定，存量持仓照常按规则卖。读数失败按放行处理（fail-open，与 regime 闸同口径）。
- **卖出冷却（`rebuy_cooldown_days=1`）**：同一只票卖出当日禁止重买，次一交易日恢复。
  背景：30 秒持仓监控 + 2.5 分钟扫描下，「卖出 → 同一信号回买 → 再止损」的手续费绞肉机。
  只拦新买入：信号照常落库/推送，命中写 SKIP 流水（`REBUY_COOLDOWN:last_sell=…`），
  P5 待执行队列自动转 DROPPED。
- **买入分数下限（`min_signal_score`，默认 0=关，mode=shadow）**：此前买入链对综合分
  没有任何绝对下限，边缘分信号直接变成仓位。shadow 只把「本会拦下」的写进
  `risk_gate_shadow.jsonl`，跑出差集对比后再切 enforce（与其它闸同一套五步法）。
- **当日涨跌线切 shadow（`day_exit_mode=shadow`）**：双锚点冲突（买入价 vs 昨收）
  会把真实止损宽度随机化到 -1% ~ -6.7%，且在「买入价高昨收 6%」时变成必亏出场器。
  现只把「若执行会在何价卖出」记入 `day_line_shadow.jsonl`，收盘后自动复盘对照。
- **悲观回测口径补 ATR（`stop_rule_backtest.exit_cfg_kwargs_from_paper`）**：修复
  诚实报告的悲观口径漏传 `exit_mode` —— 引擎跑 ATR 阶梯、悲观回测却按 legacy 固定止损算，
  两边不是同一套规则。现两口径共用同一份出场参数（`tests/test_batch23_upgrade_ab.py` 锁定）。
- **出场阶梯 v3 专项接线补齐**：`_test_exit_ladder_v3.py`（L1–L17）、
  `_test_schema_migration_v3.py`（19 新列幂等迁移）、`verify_system.py` P0-16 三项就绪度体检。
- **测试**：新增 `tests/test_regime_gate_mode.py` 4 项（shadow/enforce 行为差异、
  enforce 正常环境不误拦、包含匹配语义）；全套 `pytest tests -q` 321 passed。

### 2026-11-27 · 出场阶梯 v3（ATR 风险预算）+ 组合级风控四闸 + 归因升级

- **七个结构性缺陷 → 新出场结构**（设计全文见 `docs/PLAN_EXIT_LADDER_V3_20261127.md`）：
  固定止损把「止损宽度」与「仓位规模」绑死（低波动被噪声打掉 / 高波动开盘破位）、
  固定止盈锁死 payoff（3R 与 1R 同价卖）、无保本、无时间维度、无行业上限、无组合熔断。
- **止损宽度** = `max(1.2×ATR14, 结构位距离)`，上限 4.5%（封顶时 `stop_capped=1` 落库）；
  宽度 <1% 拒绝开仓（一跳就破 = 没有止损）；ATR 只用买入日之前的 bar（防前视）。
- **出场阶梯**：+0.8R 卖 1/3 并保本（含费成本）×→ +1.5R 再卖 1/3 →
  余仓 `最高价 − 1.5×ATR` 移动止盈（floor=含费成本）→ T+3 未达 0.5R 且无新高换仓；
  <300 股不分批。止损位取所有生效线最大值（只紧不松，L6 用例锁定）。
- **分批记账**：`cost_released = 剩余 net_cost × 卖出股数/卖出前股数`，
  恒等式 Σ(各腿 pnl) == 整笔净盈亏（L10 锁定）。
- **组合级风控四闸（`core/paper_trading/risk_gate.py`）**：同行业 ≤3 只 /
  组合热度 Σ在险 ≤6% 净值 / 单日 -2% 或连亏 3 笔熔断（分批腿不算一笔，冷却 2 日自动恢复）/
  regime 冰点·退潮禁新开（shadow 只记录）。
- **新老口径隔离**：卖出按持仓行自己的 `exit_mode`，不按当前配置（半路换规则会让配对差分作废）；
  `atr_fallback` 单列分组；归因报表按 `rule_version` 分桶不跨版合并。
- **schema**：19 个新列（持仓 14 / 流水 9 / 净值 3，含 `position_key`），全部
  `ADD COLUMN IF NOT EXISTS` 幂等迁移；`store.apply_partial_exit` 按股数比例释放成本。
- **归因升级**：Trade 级聚合（分批腿并回一笔）+ Wilson 区间 + payoff + R 倍数 +
  MFE 捕获率 + 战法×环境二维 + 出场腿构成。
- **新增运维面**：`start_manual.bat` + `tools/manual_supervisor.py`（手动模式：崩溃自动拉起、
  Ctrl+C 即停不自动重启、写 `user_manual_stop.json`）、`scripts/net_split_route.ps1`（分流路由）。
- **配置可调性**：`min_signal_score` / `regime_gate_mode` / `day_exit_mode` 等月台闸
  全部带合法性校验（脏值回落 + WARN，拼错不会静默生效）。

### 2026-11-30 · 红牌链路重建（编号代际归一 + 拦截改为「落库打标」）

- **触发**：11-30 审计发现红牌闸「拦错方向」。三个叠加缺陷：
  1. 红牌表的 strategy_id 是 signal_log.strategy_ids 逗号 split 的**碎片**
     （`'"P5-13C"'` / `'["P5-12A"'`），每个战法被拆成 3~4 个桶独立统计；
  2. **裸号跨代际混账**：同一 `"P5-08"` 桶里混着旧 08（超级中军点火）与新 08（趋势质量）；
  3. 红牌闸只迁了 05A/B/C、12A/B 五条，旧 13B/13C/裸 08 完全漏拦，
     而裸 `"P5-08"` 反倒误拦了**新**趋势质量 —— 两个统计最差的战法（13B/13C，-1.54%/-2.30%/笔）没被拦。

- **修复**
  - 新增 `core/strategy_generations.py`：P5 旧↔新编号对照的**唯一来源**
    （旧 26 条映射 + 5 个已删除家族别名 + 代际分界 `20261117`）。
  - `core/stop_rule_backtest.py`：`simulate_one` 用 registry 原子正则还原碎片；
    `aggregate` 按 `signal_date` 判期次后经 `canonicalize_many` 折算再分桶
    —— 从根本上消灭碎片桶与裸号混账。**实测：81 个碎片桶 → 34 个干净桶，0 脏字符**。
  - `core/red_card_gate.py`：红牌表整体旧→新折算（旧表）/ 直读（`strategy_id_era=current` 新表）；
    候选侧只在带字母后缀的旧号上折算，**绝不**把现行裸 08 折成 13（防再次误伤）。
  - `core/go_live_gate.py`：重建红牌表时写 `strategy_id_era: current`。
  - **拦截语义变更**：红牌信号**照常落 signal_log**，写 `red_card_blocked` 列；
    只在入队/建仓/进池三个交易层动作上拦截。修掉「被红牌战法永不产生新样本 → 红牌永久无法解封」的死结。
    归因/统计可按 `red_card_blocked` 剔除。（`signal_log` 幂等加列，存量行 NULL）

- **测试**：新增 `tests/test_red_card_gate.py` 31 条（脏串抽取 / 代际折算 / 废别名丢弃 /
  闸门双向 / fail-open）。`pytest tests -q` **302 passed**。

- **口径影响**：本次修复后，红牌表的期望值不再被碎片稀释/混算；旧红牌表（8 条）的
  数字与新口径**不可横比**。下一次 `evaluate_and_save` 重建后的红牌表才是可信基线。

### 2026-11-28 · 统计样本门槛全链路上调（「样本多一点才好下结论」）

- **用户口径**：样本还是多一点更好。宁可报告里写「不知道」，也不要拿三四笔的运气当结论。
  本次只动**判定门槛**，不动任何战法、任何交易参数，也不改已有信号数据。

- **新门槛一览（旧 → 新）**

  | 位置 | 常量 | 旧 | 新 | 影响 |
  |---|---|---|---|---|
  | `core/paper_trading/honest_report.py` | `MIN_SAMPLE` / `STRONG_SAMPLE` | 10 / 30 | **20 / 60** | 每日诚实体检「样本不足」区、最优战法评选 |
  | `core/stop_rule_backtest.py` | `MIN_SAMPLE` / `STRONG_SAMPLE` | 10 / 30 | **20 / 60** | 回测表里的「样本充足/中等/不足」标签 |
  | `core/paper_trading/attribution.py` | `MIN_SAMPLE` / `STRONG_SAMPLE` / `TIER_STRONG` | 10 / 20 / 40 | **20 / 40 / 60** | 模拟盘归因：进榜下限、最优评选、裁战法门槛 |
  | `core/paper_trading/postmarket_attribution.py` | `MIN_SAMPLE` / `STRONG_SAMPLE` / `RED_CARD_MIN_SIGNALS` | 10 / 20 / 30 | **20 / 40 / 50** | p3/p4/p5 战法效果榜与红牌停用 |
  | `core/paper_trading/reporting.py` | `MIN_SAMPLE` / `STRONG_SAMPLE`（新增） | 10 / 硬编码 30 | **20 / 60** | 模拟盘排行榜样本标签 |
  | `core/strategy_effectiveness_dashboard.py` | `_SAMPLE_TIERS` | 30 / 10 | **60 / 20** | UI 快照成熟度分档（与 `FIELD_CONTRACT.md` 同步） |
  | `core/strategy_health_flags.py` | `MIN_SAMPLE_N` | 30 | **60** | 战法「负向/偏弱」判定与红黄绿标 |
  | `core/go_live_gate.py` | `MIN_TRADES` / `MIN_INDEPENDENT_DAYS` / `RED_CARD_MIN_TRADES` | 60 / 20 / 20 | **100 / 30 / 30** | 实盘放行门禁与红牌 |
  | `core/strategy_weight_optimizer.py` | `min_signals_promote/demote/deprecate`、`min_n_for_auto_apply` | 10 / 20 / 30、200 | **20 / 40 / 60、400** | 权重升/降/弃用建议与「自动应用」阈值 |

- **预期副作用（属于设计意图，不是 bug）**
  - 短期会有更多战法落到「样本不足 / 待复核」，最优战法评选可能连续若干天为空；
  - 实盘放行门禁更难通过（100 笔 + 30 个独立交易日 + 悲观期望 > 0 + CI 下界 > 0）；
  - 现有 310 笔 / 665 条信号的历史统计仍可看，但不再被当作「可裁断」证据。

- **`FIELD_CONTRACT.md`**：`sample_tier` 分档文案同步为 `样本偏少(1-19) / 样本中等(20-59) / 样本充足(≥60)`。

- **回归**：`python -m compileall -q core tools verify_system.py` EXIT=0；`pytest tests -q` **271 passed**；
  各模块 `_self_test()` 全通过（fixtures 已按新门槛调整：honest_report 65/80 笔、postmarket 红牌样本 60 条、gate 红牌 35 笔）。

- **回滚**：把上表「新」列改回「旧」列即可，无需改逻辑（常量即开关）。

### 2026-11-27 · P1 前端闸解耦（P2–P5 战法不再被 P1 准入否决）

- **用户口径**：P2/P3/P4/P5 所有战法选出来的票，P1 不作前端拦截，**以战法自身条件为准**；
  P1 只承担「底仓 + 候选票源」职责，参数可按底仓定位适当放宽。

- **新增 `core/p1_front_gate.py`（唯一口径）**：把「P1 底仓门槛」与「P2–P5 准入」拆成两套，
  全部由 `config.yaml → strategies.p1.p2345_front_gate` 控制，缺省/脏值**一律回落旧行为**：
  | 键 | 作用 |
  |---|---|
  | `block_on_p1_smooth_fail` | P1 平滑分未达标是否中断 P2–P5 战法循环（本次置 `false`） |
  | `apply_p1_min_circ_mv` | P1 底仓市值地板是否作用到战法层（本次置 `false`） |
  | `p2345_min_circ_mv_wan` | P2–P5 自己的市值地板（`0` = 不设，交给各战法 `circ_mv_min_wan`） |
  | `p1_gene_floor_when_blocked` | 未过闸放行时综合分用的 P1 基因分下限（`55`，防「战法满分被 P1 低分拖死」） |

- **接线点（4 处前端拦截全部拆除）**
  1. `core/scan/pipeline.py`：`if not p1_ok → p1_strategies_allowed=False` 改为按开关判定；
     放行时计入 `p1_prescreen.smooth_bypassed`，命中行打 `【P1未过闸·战法优先】` + `p1_front_gate_bypassed`。
  2. `core/scan/pipeline.py`：扫描层市值闸 `circ_mv < P1 地板 → continue` 改为 `p2345_mv_floor_yi`。
  3. `core/scan/pipeline.py`：命中后二次市值闸（原 `_p1_scan_min_circ_mv_yi()`）同上，并记漏斗原因。
  4. `core/scan/pipeline.py`：综合分 `p1_gene * w_gene` 改用 `p1_gene_score`（仅未过闸放行时抬到下限，
     展示用 `p1_score` / `p1_score_raw` 仍是真实分）。
- **战法层**：`core/strategies/strat_base._p1_min_circ_mv_yi_strat()` 改为经 `core.p1_front_gate` 取地板
  → `strat_p3_intraday` / `strat_p4_tail` 入口那份 `circ_mv < P1 地板 → return res` 自动跟随开关；
  `core/scan/utils._extract_scan_surface_metrics` 的截面分位采样地板同步解耦（否则量价分位基准被 P1 抬高）。

- **P1 参数按底仓定位放宽**（只影响底仓池大小，不再影响 P2–P5 出票）
  `min_score` 48→42；profile：strict `pass_line` 50→46 / `min_score` 56→50，
  neutral 48→44 / 48→42，relaxed 45→41 / 42→36。

- **回归**：`python -m compileall -q core service tests` EXIT=0；`pytest tests -q` **271 passed**
  （新增 `tests/test_p1_front_gate.py` 16 项：脏配置回落、地板解耦、基因分补偿、pipeline 接线静态断言）。

- **回滚**：`config.yaml` 里把 `block_on_p1_smooth_fail` 与 `apply_p1_min_circ_mv` 改回 `true` 即恢复旧行为，无需改代码。

### 2026-11-27 · 战法与 P1 准入的结构性冲突修复（配置补齐 + 意图登记表 + 打分豁免）

- **配置可调性补齐（0 缺失 / 0 死键）**：审计列出的「不可配置策略」全部落位 config.yaml。
  P2 补 14 个 s* 键、P3 补 38 个、P4 补 78 个、P5 补 36 个（含 P5-21 高位旗形 s15_* 与 P5-26~P5-31 的 s26_*~s31_*）。
  机械验证：`p2/p3/p4/p5` 的 dataclass 字段与 YAML 键现在完全对齐，`_dead_keys()` 全空。
  取值一律与 dataclass 默认值一致 —— 补齐的是**可调性**，不是行为。

- **A 类·入口冲突（2 条）**
  - `P3-11 RSI 超跌反转`：RSI≤30 与 P1「站上 MA60 + ma20>ma60 + MA20 前闸 + 深海防线」在数学上互斥，
    挂在 P1 池上恒 0 命中。新增 `core/scan/rescue_lane.py` 反向域救援通道：绕开 P1 形态闸、
    只保留市值/ST/停牌等致命项，取数上限由 `s18_rescue_max_candidates`（默认 120）控制。
    **命中强制降级为观察信号（👁️），不进主池、不占名额、不放行黄金门禁、不写正式 signal_log。**
  - `P5-26 首板低开候补`：`s26_circ_mv_min_wan` 从 20 亿对齐到全局地板 120 亿。
    20 亿口径与 P1 的 120 亿下限直接矛盾 —— 写多少都等于没写（被票池掩盖）。对齐后这个参数第一次真正生效。

- **意图登记表 `core/strategy_intent.py`（新）**：把「战法前提与 P1 是否同向」写成代码。
  domain = `trend` / `counter_trend` / `mixed`，relief 标记 = 该战法可豁免的全局惩罚
  （`high_bias` / `crowding` / `upper_shadow` / `deep_sea` / `drawdown` / `macd_flip` / `negative_pct` / `near_ma20` / `turnover`）。
  未登记战法一律保守默认（trend + 无减免）——**漏登记不会放松风控**。

- **B 类·打分张力（9 条）** —— relief 已接到每一个真实打分点：
  - `detectors_market._calc_safety_factor(relief=)`：高位乖离 / 短期超买 / 脱离筹码 三项按标记豁免
  - `detectors_market._calc_crowding_penalty(relief=)`：命中 `crowding` 时不降权（crowd_score 仍保留供分层）
  - `pipeline`：`safety_factor` 原本在战法循环**之前**按票粒度算一次就复用（那时还没有命中清单），
    现改为命中后按 `relief_for_hits(hits)` 重算；`actual_penalty` 与最终分同步用 `_safety_eff`
  - `pipeline`：P1 分项豁免回补 —— 「高位熔断」的真实扣分从 `score_details['高位熔断扣分']` 读回，
    「波段涨幅/启动势能」按中性基线（3 分）部分回补，只补被误伤的部分，硬闸不受影响
  - `strat_p4_tail`：⑦「贴日高」惩罚按 `upper_shadow` 豁免（P5-27 首阴的形态前提就是收盘回落）
  - `strat_p5_postmarket`：①②③④⑤⑥ 六条尾盘惩罚与「高位爆量派发」统一走 `_p5_add_pen(...)`，
    按标记决定是否施加；被豁免的写进 `detail['尾盘惩罚豁免']` 便于复盘
  - P4-13 倍量过左峰（bias≤18%）、P2-01 主升浪确认（开盘破 20 日新高）、P3-01 右侧起爆（MACD 刚翻红）、
    P3-09 缩量分歧低吸（bias20 下沿）、P4-11 长下影收回（pct 到 -5%）、P5-12 机构龙虎回踩（pct≤0）、
    P5-27 龙头首阴（长上影）、P5-28 龙回头（高回撤）均已逐条登记并接线。

- **P1 侧两处误杀修复**
  - **MACD「刚翻红」通道**（`single_stock.py`）：P3-01 要求「昨柱≤0、今柱>0」——昨柱越负翻红越强，
    但越会撞 P1 的柱体斩杀线（-0.43%/-0.55%/-0.65% 股价）。现当「今日柱>0 且昨日≤0」时放宽一档；
    仍在绿柱区的票不受保护（风控力度不降）。
  - **`s10_touch_bias_ma20_low` -3.0 → -1.5**：P1 的 near_ma20 闸等价 bias≈-1.5%，
    区间下沿到 -3% 的票永远进不了底仓 ⇒ 该下沿不可达。对齐后实验室调这个值得到的效果与生产一致。

- **C 类（其余约 40 条）**：逐条核查后确认无封锁问题 ——
  P2 的 PE≥0 / 换手≥3.5% / bias≤6%、P4 的双均线、P3-08 的 PE≤20、P5 的 PE≥0 + 三连负
  都属于「战法自身比 P1 更严」，是设计意图而非冲突。P4-06 显式读 `p1_score`（已由 pipeline 注入 rt，工作正常）。
  另确认所有池的 (low, high) 阈值对无倒挂（无恒假条件）。

- **新增机械防线（测试）**
  - `tests/test_strategy_intent.py`（37 项）：登记表自洽、sid 规范化、未登记=保守默认、
    **棘轮：每条注册战法必须已登记或在 `KNOWN_UNREGISTERED` 白名单（只减不增）**、
    counter_trend 名单固定、rescue_lane 安全约束（强制观察、只保留反向域命中、上限/ST 过滤），
    以及**端到端验证 relief 真的改变打分**（防「登记了但没人读」的死标记）。
  - `tests/test_config_contract.py`：新增 `(low, high)` 区间自洽检查（默认值 + 生效配置两轮），
    机械兜住「s6_pct_low=2.5 > s6_pct_high=0.0」这类静默死策略。
  - 全套 255 项通过。

### 2026-11-19 · 测量层修复（已验证）· 采样语义对照（配对差分已验证）

- **【已验证】signal_log.log_date 为 DATE 类型**，历史统计函数用 'YYYYMMDD' 字面比较 → 样本静默归零（首跑 0/0 笔）。已修 signal 查询与 `_load_bars` 的日期归一化（REPLACE 去横线）；同窗口：修复前 0 笔 → 修复后 228 笔（去重口径）。
  全局 DATE 扫描（`tools/audit_date_compare.py`，静态 15 嫌疑行 + 双参数动态对照）：`daily_data.trade_date` 为横线格式，硬编码 'YYYYMMDD' 直接比较同样会静默归零（已随 `_load_bars` 一并修复）；零点守卫模板已写入工具，明日随报告补丁集成（窗口内有记录但查询 0 行 → WARN）。
- **【已验证】补丁 A 采样语义修复（配对差分）**：同一批信号、仅切换止盈触发语义（日内 high 触线 ohlc vs 仅收盘触线 close_only；止损两口径同看 low、成交价一致），配对差分 n=221、均值差 **+0.523%/笔**、95% CI **[+0.274%, +0.813%]**（10k bootstrap，对子序固定可复现）。
  非零对子 14/221（|diff|>1e-9；|diff| 分位 p50=p90=0、p99=9.01%、max=9.24% → 其余对子逐分相同）：13 对 TAKE_PROFIT→STOP_LOSS（日内触顶被旧采样错过、后转为止损，每对 +8.99% ≈ 止盈上限 +5.87 − 止损 −3.12，规则算出来的价差）、1 对跳空高开越线（B 卖出价更高，−1.28%）。
  路径反转 13 对的分布：战法集中于 P5 系（P5-13 分支 5 对、P5-05 分支 3 对、P3-15 仅 1 对）；信号日分散 8 天（10-09 ~ 11-10），无单日集中 → 常态性缺陷而非事件性偏差。
  7 个 B-pending 剔除对子（A 均为贴近 +5.87% 上限的止盈）两种参照口径：①视同与 A 一致（diff=0）→ 组均值差 +0.507%；②B 侧按窗口末 0% 记（diff=A 收益）→ +0.685%；两档均高于 CI 下界。
  **适用边界（限价成交率敏感性）**：机制前提「日内 high 触线 ⇒ 限价单成交」；设成交率 x，配对均值 ≈ (13×8.99×x − 1.28)/221 → x=100%: +0.523%、x=80%: +0.417%、临界 x≈52.5% 时仍高于 CI 下界 +0.274%。两周后以实盘「触价止盈单实际成交率」复验该边界。
  恒等式 sum_A−sum_B = 差集贡献(+40.53%) + 共同对子价差(+115.64%) 代数闭合，差集与止盈上限口径自洽。
- **【已验证】补丁 B1/B2（TWR 重放）**：capital_event 表（INJECT/WITHDRAW 为唯一 flow）+ TWR 序列（`tools/twr_replay.py`）：11-18 伪收益 +207.9% → **−0.0000%**（注资 2,000,025 只进 flow）、11-19 累计 **−3.77%**（≈ 100 万本金口径 −3.8%）；断档 11-09~11-13 stale=1 不进指数（缺口涨跌并入恢复首日）；历史净值行不回写，展示层一律以 TWR 序列为准。
- **口径事实（规则级，非噪声）**：现行 +6%/−3% 出场组合（配对口径 228 笔）期望 **−1.18%/笔**、盈利因子 ≈0.55、隐含盈亏比 ≈1.67、保本胜率 ≈37.5%。→ 下一步主线为出场结构重构（移动止盈/分批），不做阈值微调。
- **口径注记**：A/B 样本 228 vs 221，差集是「close_only 下窗口结束未走出结果」的 pending 对子（7 对），已用配对差分剔除。signal_log 同日同票重复行经判别 SQL（GROUP BY ts_code, log_date, COUNT(DISTINCT pool)）全部为**跨池合法并发**（14 组，P3/P4/P5 各自命中，0 组同池重复）——属设计行为而非写入端缺陷，写端幂等键非当下必需；配对按唯一(代码,日期)合并（同一交易路径），排行榜按条计数会把同一笔路径计两次，计数口径按 (pool, code, log_date) 修正列入明日补丁。

### 2026-11-19 · 机构操盘日记策略移植（用户要求，源：《最新笔记2.0》80 页投顾笔记）

- **同日定档（用户要求）：5 条战法直接买入档落地，不走观察档单发路径**
  - P5-28~P5-31 在 `_P5_ACTION_PRIORITY` 登记为「低吸」档（单发即构成可进池命中），并入 `B结构买点` 共振维度
  - P4-11 从 `obs_strats` 移入正选注册表（`P4-01~P4-08` 之后），命中即走正选进池
  - 由既有 100 天模拟盘直接检验；表现不达标届时按机制下线，不再单设「转正」环节
- **P5 买入档新增 4 条**（初版为观察档，同日按用户定档改为买入档·低吸）：
  - `P5-28·★龙回头下影承接`：第一波有力度（近10日≥2板 或 近20日区间涨幅≥28%）→ A字缩量回调 → 长下影（下影≥实体×2、下影/振幅≥50%）收平/收红；次日 2% 内小阴小阳=支撑有效（由 P2 竞价观察承接）
  - `P5-29·★首板回踩情绪点`：近5日首板 → 回调期（昨日非涨停）→ 今日缩量、收盘回踩近5日区间中值（情绪释放点）上方、不破首板低点；换手≥3%、流通市值≤300亿（日记原口径）
  - `P5-30·★高量柱攻防线`：近20日（不含当日）最大量柱当日 high/low 即安全线/风险线（虚顶虚底近似）；今日缩量回踩安全线并收回其上、未破实底、未过度偏离
  - `P5-31·★金叉共振回踩`：5/10日线近3日内金叉 → 回踩 ma5/ma10 带缩量止跌 → 收盘站回 ma10 上方
- **P4 买入档新增 1 条**（初版为观察档，同日按用户定档并入正选注册表）：
  - `P4-11·★长下影破位收回`：盘中长下影有效跌破近20日支撑、恐慌放量（量比≥1.2）、尾盘收回支撑上方 ⇒ 低位恐慌洗盘尾声；止损=当日最低（迈瑞医疗 20240416 案例口径）
- 新增派生列：`high_5_prev / low_5_prev / limit_cnt_5 / vol_peak20_high / vol_peak20_low`（P5 面板）；新增 `_low_20_prev`（P4）
- 配置：阈值全部落位于 `P5PostmarketConfig.s28~s31_*` / `P4TailScreenerConfig.s16_*`（config.yaml 可覆盖，缺省即默认）
- 训练/验证：`strategy_labels`（买入档文案）、entry_reason/buy_hint、`_P5_ACTION_PRIORITY`（低吸）、P4 正选注册表同步登记；P4 战法口径文案（`strat_p4_tail._strat_hint`）新增 P4-11 分支
- 新增专项冒烟测试 `tools/_test_diary_imports_smoke.py`（30 项断言全过）；回归 `_test_release_regressions6` 34/34 通过
- 未移植项（数据栈不支持，避免伪实现）：十种分时形态（需分时/逐笔）、五大盘口语言（需 L2 盘口）、盘口数字密码（不具统计显著性）

### 2026-11-17 · P3/P4 并扫 P5 观察名单 + P5 次日闭环落盘修复（用户要求）

- P5 扫描成功后落盘 `data/runtime/state/p5_last_session.json`——修复断点：写入函数此前无调用方，09:35 早盘二次验证长期空转、次日闭环缺名单来源
- P3/P4 扫描票源改为「当日 P1 底仓 ∪ 前一交易日 P5 名单」：去重、增补项按日缓存；名单票被当日底仓门槛剔除仍进扫描面（战法照跑），仅 ST/退市/停牌/无有效K线等致命项拦截；名单陈旧/异常时自动降级为纯底仓
- 新增开关 `config.yaml → p34_union.include_p5_watchlist`（默认 true）
- 新增专项测试 `tools/_test_p5_union_scan.py`

### 2026-11-17 · 启动脚本受控绕过开关（运维）

- `start_daemon_24x7.bat` 新增 `--skip-verify` 参数：停机（错过晚间链）导致 P0-11/P0-12 状态滞后的场景，可先拉起守护让当晚晚间链自愈；不改变任何运行期门禁，且对 `--unattended`（看门狗/自启动）永远无效
- README FAQ 补充该场景的处置说明

### 2026-11-17 · 模拟盘卖出规则调整（用户要求）

- **止盈 +8% → +6%**：整体盈利达到 +6% 即无条件卖出（`take_profit_pct: 6.0`）
- **新增「当日涨幅离场」**：相对昨收当日涨幅达到 +6% 即无条件卖出，止盈性质、与持仓成本盈亏无关（`day_rise_exit_pct: 6.0`，对称于既有的当日跌幅 -3% 规则）
- 出场原因新增 `DAY_RISE`；原因优先级改为 止损 > 当日跌幅 > 止盈 > 当日涨幅 > 到期
- 回测（`stop_rule_backtest`）、归因/排行榜（`DAY_RISE` 分桶与统计列）、诚实报告、UI 文案、回归测试全部同步更新
- 详情：`docs/PAPER_TRADING_DESIGN.md` §1（规则表）

## V32.0 · 2026-11-17（当前基线）

**首个 git 基线提交 `2d81022`「初始提交：V32.0 全系统基线（2026-11-17 审计与清理后）」**

- 全系统审计与清理：274 个 `.py` / 约 10.0 万行全量语法编译零错误；清理 `__pycache__`、过期日志、损坏备份、一次性探针脚本等（清单见说明书第十一章）
- 体检基线：`verify_system.py` 53 通过 / 6 失败（其中 4 项为 daemon 独占 DuckDB 的环境态，1 项为停机 33 小时导致的数据落后，当晚晚间链自动追赶）/ 1 警告
- 回归基线：`_test_p0_10_gate` 15/15 通过、`_test_go_live_fixes` 11/11 通过、快照无凭据审计通过
- 新增 `README.md`、`CHANGELOG.md` 项目配套文档
- 启用 git 版本管理（`.gitignore` 补强：`_ext_repos/` 外置、根目录一次性脚本隔离）
- 详情：`docs/SYSTEM_OVERVIEW.md` 第十一章

## 2026-11-14 ~ 11-16（V31.x 并发修复期）

- **P0 修复（2026-11-13）**：模拟盘止损失效问题——旧实现把出场监控绑在主循环线程上（盘中实测 LOOP_GAP 125.5 秒），改为独立线程按秒级节奏监控
- 网络容错体系：`core/net_health.py` 代理/直连双探活 + 告警本地账本落盘（断网不再静默）；关键域名绕过代理直连
- 日志安全：企微 Webhook URL 打码（`_mask_webhook_url()`），异常串不再携带 key
- 模拟盘停机缺口净值回填（幂等、缺口内有成交则拒绝补写，防编造现金口径）
- 防假成功守卫：增量同步「报成功但库内查不到该日数据」时拒绝写 `last_sync_ok`
- 回归护栏：`tools/_release_full_run.py` 一键回归 + 应到交易日口径用例集
- 详情：`docs/FIX_EXEC_REPORT_20261114_R3.md`、`docs/GO_LIVE_AUDIT_20261114.md`

## V31 · 2026-10（P1 评分 A/B 升级）

- P1 多维平滑评分上线，AB 对照评估流程建立
- 详情：`docs/V31_P1_AB_UPGRADE_LOG.md`

## V30 · 2026-10（上线硬化）

- 15 项 P0 启动门禁体系（`verify_system.py` 定型）
- 120 亿市值底线三层保险（取数层 / 写库层 / 启动体检）
- 数据新鲜度与流水线状态门禁（`sniper_pipeline_state.json` 口径）
- 详情：`docs/V30_UPGRADE_LOG.md`、`docs/V29_TODO.md`

## V27 / V28 / V29 · 2026-09 ~ 10（功能演进期）

- 战法库扩充与评分校准（影子过滤器、效果榜、热度面板）
- 企微推送体系（防刷去重、推送账本、合并简报）
- 详情：`docs/V27_UPGRADE_LOG.md`、`docs/V28_UPGRADE_LOG.md`

## V26.88 及之前 · 2026-09 及以前（架构定型期）

- 大模块拆分（`db_core` / `data_fetcher` / `scan_engine` 三件套）与向后兼容 shim（契约见 `SHIM_API.md`）
- DuckDB 单写者 + 读写分离连接池、UI/daemon 互斥编排（`process_orchestrator`）
- 五阶段流水线（P1~P5）与 24x7 守护调度链定型

---

*维护约定：每个含用户可感知行为的升级（新战法、门槛调整、调度变更、修复）在发版时同步更新本文件，并关联 `docs/` 下对应报告。*
