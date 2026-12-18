# exit 闸切换 Runbook（shadow → enforce，exit-first）

> 目标：把 `paper_trading.day_exit_mode` 从 `shadow`（只看不管）安全切到 `enforce`（真卖），
> 且**每一步可回滚、可复核**。对应你定的顺序：先 exit 闸，再 min_signal_score，最后 regime。

## 0. 它是什么

- `core/paper_trading/engine.py` 里有两条"当日线"：`EXIT_DAY_DROP="DAY_DROP"`（当日跌幅线，止损向）、
  `EXIT_DAY_RISE="DAY_RISE"`（当日涨幅线，止盈向）。
- `day_exit_mode=shadow`：触发时**只把"若执行会在何价卖出"写进** `data/runtime/observability/day_line_shadow.jsonl`，**不卖**。
- `day_exit_mode=enforce`：恢复旧行为（**触及即卖**）。
- 价位口径：当日两条线**锚定昨收**（不是买入价），与"止损/止盈锚定买入价"是两套；切前务必看差集，别让"当日涨幅线"变成必亏出场器。

## 1. 先只读评估（不改任何东西）

```bash
python tools\exit_gate_shadow_diff.py            # 打印 Markdown 报告
python tools\exit_gate_shadow_diff.py --json     # 机读
python tools\exit_gate_shadow_diff.py --out data\runtime\observability\exit_gate_diff_YYYYMMDD.md
```

工具回答三件事（按 `DAY_DROP` / `DAY_RISE` 分别统计）：
1. 若切 enforce，会**多卖多少笔**（= 触发记录数）；
2. 卖点之后**是否"卖早了"**（`would_have_missed_recovery` 比例）；
3. 卖点后价格相对触发价的变化（`delta_vs_trigger_pct` 均值）。

**判据**：
- `missed_recovery_rate` 高 → 这条线**卖太早** → **不切**（甚至考虑删）。
- `missed_recovery_rate` 低 → 起到了止损/止盈保护 → **可切**。
- 复盘样本不足（< 20 条）→ **先攒，保持 shadow**（工具会明确写"先攒"）。

## 2. 切换前门槛（硬性）

- 至少累积 **≥ 2 周** `day_line_shadow.jsonl`（含盘后 `daily_review` 记录），且**复盘样本 ≥ 20 条**；
- 差集结论对**要切的那条线**是"起到了保护/止盈作用"，而不是"卖早了"；
- 记下切换时的 `pnl`/成本/滑点口径（本仓 `--pessimistic` 口径一并看）。

> 达不到门槛就不切。这是纪律，不是建议。

## 3. 切换步骤（每步可回滚）

1. **观察确认**：`python tools\exit_gate_shadow_diff.py` 结论达标。
2. **改配置（本地）**：`config.yaml → paper_trading.day_exit_mode: enforce`
   （`config.yaml` 已被 `.gitignore` 忽略，仅本机生效；同时把旧值注释留档）。
3. **重启守护进程**：`lru_cache` 与运行期配置随重启生效（Ctrl+C 停 `start_daemon_24x7.bat` 窗口 → 重新启动）。
4. **首日验证**：核对
   - `data/runtime/observability/` 不再新增 `day_line_shadow.jsonl`（enforce 下不写影子，直接卖）；
   - `paper_order` 里出现对应 `SELL` 记录，且 `exit_reason` 合理；
   - 无异常刷屏（`data/runtime/sniper.log`）。
5. **观察 2–3 个交易日**：对比"卖 vs 不卖"的 T+1/T+3 收益。

## 4. 回滚（任一异常立即执行）

1. `config.yaml → paper_trading.day_exit_mode: shadow`（改回）；
2. 重启守护进程；
3. 确认 `day_line_shadow.jsonl` 恢复写入（回到"只看不管"）。

> 回滚只改一个配置键 + 重启，**不涉及代码**，分钟级完成。

## 5. 与后续闸的关系（顺序）

- exit 闸稳定后 → 再 `min_signal_score`（先 shadow 定阈值→达标再 enforce）；
- 最后 `regime_brake`（它对非趋势行情最有效，但**必须先补 enforce 接线 + 攒 ≥10 个交易日样本**）。

## 附：代码位置

- 读取/切换分支：`core/paper_trading/engine.py`（`day_exit_mode` 判断处，约 L2946/L3449）；
- 影子写入：`_record_day_line_shadow()`（同文件）；
- 盘后复盘：`_settle_observability()`（同文件，写 `type=daily_review`）；
- 只读差集工具：`tools/exit_gate_shadow_diff.py`。
