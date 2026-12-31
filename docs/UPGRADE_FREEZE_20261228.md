# UPGRADE_FREEZE_20261228 — Freeze v3（P2/P6 全局退役 + P0 事实性修复后的 10 交易日基线）

- 日期：2026-12-28（批次 A + B1 + B2 + B3 完成日）
- config_sha256 = `425691612f0abbf7ce2f20c6dc52685a89b263f8f2336afdcb72e9499c141a9f`
- 现行策略：P3 18 / P4 23 / P5 34 = 75（P5-00 为伪防伪降权 mask 非战法）；P1 保留为底仓票源底座；P2 竞价 / P6 中线 / P6L 长线已全局退役（历史行仅保留审计留痕，不扫描/推送/建仓）。**2026-12-30 口径校正**：原「66 条（15/20/31）」为 ERA4 9 条新增战法入册前的旧口径；`strategy_cards.json` 与 `docs/STRATEGY_CARDS.md` 均为 75 条，判卷分母与冻结基线统一为 75。
- 前进样本起点：20261229
- rule_version：`v2026-12-28B`（冻结 10 个交易日，归因不跨版本合并）

## v3 基线冻结红线（10 个交易日）

- 不改任何活跃策略参数、阈值、权重、disabled_ids
- 不恢复任何 P2 / P6 / P6L 调度、扫描、喂入、推送与 UI 入口
- 不上真钱；只采集基线证据（每日/每周导出包 + 第 6 页模拟验证看板）
- 白名单：正确性 bug 修复、观测接入、测试、文档、CI；改动必须逐项确认并记录在 CHANGELOG

## 2026-12-30 白名单登记（只动只读观测与文档，不碰冻结红线）

- 新增 `live_panel/rt_breadth.py` 与 ERA4 只读观测看板（四层布局、双轨数据护照、实时宽度、聚合接口 `/api/risk` `/api/cost` `/api/attribution`、按卡分频刷新）；移除热股/自我进化/DB 健康主卡。
- 恢复 `config.yaml` 中被清空的 `tushare.token` 原值（从项目既有快照备份取回，仅恢复数据底座可用性；`config.yaml` 已在 `.gitignore`，不入库、不改任何策略/风控键，config_sha256 与 rule_version 保持不变）。
- 同步更新 README / CHANGELOG / 白皮书（ADR-29、§15.7）/ 开发指南（§14.补.11、§14.补.12、§16.6）/ 系统说明书 / 使用说明书 / 模拟盘设计文档 / 偏差日志。
- **未改**任何活跃策略参数、阈值、权重、disabled_ids、买入时点、出场阶梯、风控参数；未恢复 P2/P6/P6L；未上真钱；`last_sync_ok_bj_date` 与晚间链仍由 daemon 按 19:45→19:55→20:05 正常放行。

## 2026-12-30 审计修复登记（B1-B5/C1-C3/O3/O4；仅纠偏与参数治理，不改策略数值）

- **B1**：P5 接入 `board_limit_utils` 板块动态涨跌停（主板9.3/双创19.3/北交29.3/主板ST4.3），修复创业板/科创板 9.3~19.5% 误判涨停污染 `limit_cnt_5/8/10`。
- **B2**：修复 P1 `profiles.min_score` 死配置（strict=50 / neutral=42 / relaxed=36 生效）。
- **B3**：P1 组合增益与反模式折价分离截断，恢复 `weak/bubble/hot_low_fund/量价背离` 折价效力。
- **B4**：`get_cached_p1_gene` 缺失默认由 80 改为 `p1_gene_floor_when_blocked`（55）。
- **B5**：现行策略数口径统一 75（P3 18 / P4 23 / P5 34；原 66 为 ERA4 9 条入册前旧口径）。
- **C1/C2/C3**：北向失效因子归零；旧拼音 `strategy_scores`/`strategy_winrate` 标注 legacy 归档；P3 T+1 与单阳不破静态涨停阈值收敛到板块动态口径。
- **O3**：`strategies.p1.score_interp` 与 `strategies.era4` 外置到 `config.yaml`，与原硬编码逐值等价，仅参数治理、不改阈值数值；`config_sha256` 更新为 `425691612f0abbf7ce2f20c6dc52685a89b263f8f2336afdcb72e9499c141a9f`。
- **O4**：战略行业白名单 P3/P4=10 全含于 P5=16，P5 多出 6 个（传媒/农林牧渔/家用电器/社会服务/非银金融/食品饮料），确认为盘后更宽口径，仅核对留痕、不改值。
- **生效**：代码修复待 daemon 下次重启生效；20:05 晚间链执行期间未重启 daemon。O1/O2/O5 结构性优化按 `JUDGE_LAYERED_PREG_20261222` 暂不动，等判卷样本。

*本文件为内部工程记录，不构成投资建议。*
