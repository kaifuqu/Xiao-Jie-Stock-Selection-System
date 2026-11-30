# -*- coding: utf-8 -*-
"""
tools/ab_paired_diff.py — 反事实 A/B 的配对差分（同一批信号比较的唯一正确统计量）

【为什么不是简单组均值差】
  237 vs 220 不是同一批交易：差集是「close_only 下窗口结束仍未走出结果」的 pending 对子。
  直接比较组均值 = 用 A 组的多余样本去比 B 组的幸存样本，方向不确定。
  正确做法：同一 signal_log 条目在 A/B 各算一次 net_pnl_pct，取差值，对差值序列
  求均值 + bootstrap 95% CI（B 为 pending 的对子剔除）。AF/AB 共同对子的成交价完全一致
  （止盈恒按 take_px、止损恒按 stop_px 成交），所以非零差值只来自「触发集不同」这一个变量。

【输出六项（缺一个不算跑完）】
  n_pairs / mean_diff / ci95 / nonzero_pairs / excluded(影响区间) / by_exit_reason
  另附恒等式分解：sum_A − sum_B = 差集贡献 + 共同对子退出价差（后者应为 0）。

【判定（写死在脚本，不看人肉）】
  CI 下界 > 0                    → exit 0  "PASS: 可写已验证"
  CI 下界 ≤ 0 且 mean_diff > 0   → exit 3  "方向为正、未达显著"
  mean_diff ≤ 0                  → exit 1  "未复现，需查样本集"

【用法】建议在库副本上跑（daemon 可不停）：
  python tools/ab_paired_diff.py --db data/_audit_20261119.duckdb
"""
from __future__ import annotations

import argparse
import os
import random
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

DB = r"D:\xiaojie\data\quant_data.duckdb"


def _percentile(sorted_vals, p):
    if not sorted_vals:
        return 0.0
    k = (len(sorted_vals) - 1) * p
    f = int(k)
    c = min(f + 1, len(sorted_vals) - 1)
    return sorted_vals[f] + (sorted_vals[c] - sorted_vals[f]) * (k - f)


def main() -> int:
    ap = argparse.ArgumentParser(description="A/B 配对差分 + bootstrap CI")
    ap.add_argument("--db", default=DB, help="DuckDB 路径（建议用副本）")
    ap.add_argument("--lookback", type=int, default=180)
    ap.add_argument("--pool", default=None)
    ap.add_argument("--bootstrap", type=int, default=10000)
    ap.add_argument("--seed", type=int, default=20261119)
    args = ap.parse_args()

    import duckdb

    from core.stop_rule_backtest import (
        StopRuleConfig, _load_bars, exit_cfg_kwargs_from_paper, load_signal_entries, simulate_one,
    )

    con = duckdb.connect(args.db, read_only=True)

    # 基参：与模拟盘同口径（当日两条线 shadow 中 → 按 0），A/B 只差 touch_mode。
    # 【2026-12 第二批】出场口径（exit_mode/ATR 阶梯）也必须与模拟盘同源：
    # 否则 A/B 两组都在按 legacy 测，「语义修复的净效果」和真实引擎无关。
    try:
        from core.paper_trading.config import load_config as _load_paper_cfg

        pc = _load_paper_cfg()
        base = dict(
            take_profit_pct=float(pc.take_profit_pct),
            stop_loss_pct=float(pc.stop_loss_pct),
            day_drop_exit_pct=0.0,
            day_rise_exit_pct=0.0,
            max_hold_days=int(getattr(pc, "max_hold_days", 0)),
            slippage_pct=float(pc.slippage_pct),
            **exit_cfg_kwargs_from_paper(pc),
        )
        print(f"[口径] +{base['take_profit_pct']}% / {base['stop_loss_pct']}% / "
              f"出场={base.get('exit_mode')} / "
              f"hold={'不限' if base['max_hold_days'] <= 0 else base['max_hold_days']} / "
              f"slip={base['slippage_pct']}% / 当日涨跌线=影子(0)")
    except Exception as e:  # noqa: BLE001
        print(f"[口径] 读取模拟盘配置失败（用默认）: {e}")
        base = {}

    cfg_a = StopRuleConfig(touch_mode="ohlc", **base)
    cfg_b = StopRuleConfig(touch_mode="close_only", **base)

    entries, since = load_signal_entries(con, pool=args.pool, lookback_days=args.lookback)
    codes = sorted({e["ts_code"] for e in entries if e["ts_code"]})
    bars = _load_bars(con, codes, since)
    print(f"信号 {len(entries)} 条 | 有K线代码 {len(bars)} 个\n")

    a_map, b_map = {}, {}
    for e in entries:
        b = bars.get(e["ts_code"]) or []
        if not b:
            continue
        key = (str(e["ts_code"]), str(e["signal_date"]))
        a_map[key] = simulate_one(e, b, cfg_a)
        b_map[key] = simulate_one(e, b, cfg_b)

    # ================= 恒等式校验（先过这关，否则后面白跑） =================
    a_ok = {k: t for k, t in a_map.items() if t.status == "ok"}
    b_ok = {k: t for k, t in b_map.items() if t.status == "ok"}
    sum_a = sum(t.net_pnl_pct for t in a_ok.values())
    sum_b = sum(t.net_pnl_pct for t in b_ok.values())
    print("== 恒等式校验 ==")
    print(f"  信号 {len(entries)} 条 → 唯一(代码,日期)对子 {len(a_map)} 个"
          f"（同日同票存在跨池合法并发（P3/P4/P5 各自命中，判别 SQL 0 组同池重复）；"
          f"配对按唯一交易合并；排行榜按条计数会把同一笔路径计两次，计数口径按 (pool,code,date) 修正待办）")
    print(f"  A 组: n={len(a_ok)}  Σnet={sum_a:+.2f}%  均值={sum_a / max(len(a_ok), 1):+.2f}%")
    print(f"  B 组: n={len(b_ok)}  Σnet={sum_b:+.2f}%  均值={sum_b / max(len(b_ok), 1):+.2f}%")

    extra_keys = set(a_ok) - set(b_ok)                # A ok / B pending：被剔除的对子
    orphan_keys = set(b_ok) - set(a_ok)               # B ok / A pending：结构上应为空
    extra_sum = sum(a_ok[k].net_pnl_pct for k in extra_keys)
    common = set(a_ok) & set(b_ok)
    common_diff = sum(a_ok[k].net_pnl_pct - b_ok[k].net_pnl_pct for k in common)

    print(f"  差集(A ok/B pending): n={len(extra_keys)}  Σnet={extra_sum:+.2f}%  "
          f"均值={extra_sum / max(len(extra_keys), 1):+.2f}%")
    print(f"  孤儿(B ok/A pending): n={len(orphan_keys)}（结构上应为 0，非 0 说明触发集不嵌套）")
    print(f"  共同对子退出价差 Σ(A−B) = {common_diff:+.4f}%（≠0 属正常：同一入场在不同触发语义下"
          f"出场路径可以分歧，分歧本身即被测量效应；仅当成交价设计不一致才属缺陷，见 by_exit_reason）")
    identity_gap = (sum_a - sum_b) - (extra_sum + common_diff)
    ok_identity = abs(identity_gap) < 1e-6
    print(f"  恒等式 sum_A−sum_B = 差集贡献 + 共同价差 → {'PASS' if ok_identity else 'FAIL'} "
          f"（差额 {identity_gap:.4f}%）")
    if not ok_identity:
        print("  [警告] 恒等式不成立：两条模拟路径不完全同参，先查 config/参数再谈差分。")
    print()

    # ================= 配对差分 =================
    # sorted(common)：固定对子顺序 → bootstrap 重采样索引稳定，CI 跨进程可复现
    diffs = [a_ok[k].net_pnl_pct - b_ok[k].net_pnl_pct for k in sorted(common)]
    n = len(diffs)
    if n == 0:
        print("[FAIL] 无配对样本")
        con.close()
        return 1
    mean_diff = sum(diffs) / n
    nonzero = [d for d in diffs if abs(d) > 1e-9]

    abs_sorted = sorted(abs(d) for d in diffs)

    def _quantile(vals, p):
        if not vals:
            return 0.0
        k = (len(vals) - 1) * p
        f = int(k)
        c = min(f + 1, len(vals) - 1)
        return vals[f] + (vals[c] - vals[f]) * (k - f)

    rng = random.Random(args.seed)
    boots = []
    for _ in range(int(args.bootstrap)):
        sample = [diffs[rng.randrange(n)] for _ in range(n)]
        boots.append(sum(sample) / n)
    boots.sort()
    ci_low, ci_high = _percentile(boots, 0.025), _percentile(boots, 0.975)

    print("== 配对差分 ==")
    print(f"  n_pairs        = {n}")
    print(f"  mean_diff      = {mean_diff:+.3f}%  (A − B，每笔)")
    print(f"  ci95           = [{ci_low:+.3f}%, {ci_high:+.3f}%]  ({args.bootstrap} 次 bootstrap)")
    print(f"  nonzero_pairs  = {len(nonzero)}  (|diff| > 1e-9 的真实计数，触发集真正不同的样本)")
    print(f"  |diff| 分位数 = p50 {_quantile(abs_sorted, 0.50):.4f}% | p90 {_quantile(abs_sorted, 0.90):.4f}% | "
          f"p99 {_quantile(abs_sorted, 0.99):.4f}% | max {abs_sorted[-1]:.4f}%")

    # excluded：B pending 被剔除的对子（给出两种参照口径）
    ex_a = [a_ok[k].net_pnl_pct for k in extra_keys]
    if ex_a:
        print(f"  excluded(B pending) = {len(ex_a)} 对 | A 收益 均值 {sum(ex_a) / len(ex_a):+.2f}% | "
              f"min {min(ex_a):+.2f}% | max {max(ex_a):+.2f}%")
        # 两种参照口径（只用于量级参照，都不构成真值边界；结论须在两档下都成立）
        n_b_all = len(b_ok) + len(extra_keys)
        gap_ex_a = (sum_a / len(a_ok)) - ((sum_b + extra_sum) / n_b_all)   # 剔除对子视同与 A 一致 → diff=0
        gap_ex_0 = (sum_a / len(a_ok)) - (sum_b / n_b_all)                 # B 侧按窗口末 0% 记 → diff=A 收益
        print(f"    参照口径①（剔除对子视同与 A 完全一致，diff=0） → 组均值差 {gap_ex_a:+.3f}%")
        print(f"    参照口径②（B 侧按窗口末 0% 记，diff=A 收益）   → 组均值差 {gap_ex_0:+.3f}%")

    # by_exit_reason：差异集中在哪类出场
    by_reason: dict = {}
    for k in common:
        ta, tb = a_ok[k], b_ok[k]
        tag = ta.exit_reason if ta.exit_reason == tb.exit_reason else f"{ta.exit_reason}->{tb.exit_reason}"
        d = ta.net_pnl_pct - tb.net_pnl_pct
        g = by_reason.setdefault(tag, [0, 0.0])
        g[0] += 1
        g[1] += d
    print("  by_exit_reason:")
    for tag, (cnt, sd) in sorted(by_reason.items(), key=lambda x: -x[1][0]):
        print(f"    {tag:<24} n={cnt:<4} Σdiff={sd:+.2f}%  均值 {sd / cnt:+.2f}%")

    # 路径反转样本（出场原因不同）的战法/信号日分布 —— 比总量更有信息量（明日复盘用）
    inversion = [k for k in common if a_ok[k].exit_reason != b_ok[k].exit_reason]
    if inversion:
        print(f"  路径反转样本分布（出场原因分歧 n={len(inversion)}）:")
        by_strat: dict = {}
        by_day: dict = {}
        for k in inversion:
            d = a_ok[k].net_pnl_pct - b_ok[k].net_pnl_pct
            stat = str(a_ok[k].strategy_ids or "—")
            g = by_strat.setdefault(stat, [0, 0.0])
            g[0] += 1
            g[1] += d
            g2 = by_day.setdefault(k[1], [0, 0.0])
            g2[0] += 1
            g2[1] += d
        for stat, (cnt, sd) in sorted(by_strat.items(), key=lambda x: -x[1][0]):
            print(f"    战法 {stat:<26} n={cnt:<3} Σdiff={sd:+.2f}%")
        for d, (cnt, sd) in sorted(by_day.items()):
            print(f"    信号日 {d}          n={cnt:<3} Σdiff={sd:+.2f}%")
    con.close()

    # ================= 判定（写死） =================
    print()
    if ci_low > 0:
        print(f">> PASS: 可写已验证（CI 下界 {ci_low:+.3f}% > 0）")
        return 0
    if mean_diff > 0:
        print(f">> 方向为正、未达显著（mean {mean_diff:+.3f}%，CI 下界 {ci_low:+.3f}% ≤ 0）")
        return 3
    print(f">> 未复现，需查样本集（mean {mean_diff:+.3f}%）")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
