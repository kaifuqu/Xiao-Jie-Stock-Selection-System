# 审计报告更正登记（2026-11-20）

> 依据：`docs/PLAN_METRIC_POOL_FIX_V2_20261120.md` §2（A6 更正留痕）。
> 规则：以下"单位污染"结论一律作废；引用旧报告时须带本登记页链接。

## 作废条目（三份报告通用）

1. 本系统《P1–P5 选股池专项审计（诊断，不开药方）》中——
   "signal_pnl / strategy_effectiveness 两表单位污染（−289%、−1225%）"：**作废**。
   实为探针格式化 ×100 的误报（错误在我方，不在数据）。两表数据可用。
2. 朋友A 版审计报告（原文在 2026-11-20 聊天记录）——
   "signal_pnl 污染 / effectiveness 异常值"类表述：**作废**；其"单位口径（fraction vs percent）待确认"项已由 §A6 定版：
   `paper_order.pnl_pct = fraction`；`signal_pnl.return_pct` / `effc.avg_net_return` = **percent-points**。
3. 朋友B 版审计报告（原文在 2026-11-20 聊天记录）——
   "pnl_pct 单位待定"与本登记合并执行；其余判词不受影响。

## 新增事实（替代旧结论）

- A3 写入侧幂等**已存在**：`data/signal_logger.py:1601` 为 `INSERT ... ON CONFLICT (trade_date, pool, ts_code) DO UPDATE`（UPSERT），表已有 `PRIMARY KEY(trade_date, pool, ts_code)`；
- 实测 `log_date ≡ trade_date`（0 行差异），业务幂等键重复 = 0 → 加索引后重试**不会**抛异常；
- 迁移演练（`tools/verify_metric_fix_v2.py`）：v_trade=314 / 同池重复=0 / is_reject=537 / 幂等二次执行 PASS。
