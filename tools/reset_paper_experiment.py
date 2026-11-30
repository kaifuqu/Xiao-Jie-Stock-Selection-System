# -*- coding: utf-8 -*-
"""
tools/reset_paper_experiment.py — 重置模拟盘实验数据（需管理员权限运行）

【为什么需要】
仓位口径从「总资产×20%」改为「固定5万/只」、止盈从 +15% 改为 +8%、
止损从「按板差异化」改为「统一 -3%」之后，今天已成交的旧持仓用的
是旧口径的止损止盈价，混在新实验里会让「按战法归因」的收益不可比。
另一类场景：实验推倒重来（换本金 / 指定新一轮首日），旧数据必须整体清空。

【前置条件】
DuckDB 单写者约束：daemon 运行时会独占数据库，本脚本无法连接。
所以必须先停掉 daemon，再运行本脚本。

【用法】
  1) 停掉 daemon（看门狗也要停，否则会被自动拉起）
  2) 预览：
     .\\_pyenv\\venv\\Scripts\\python.exe tools\\reset_paper_experiment.py --start-date 20261130
  3) 执行：
     .\\_pyenv\\venv\\Scripts\\python.exe tools\\reset_paper_experiment.py --start-date 20261130 --yes
  4) 重新启动 daemon（start_daemon_24x7.bat）

【安全】
  · 必须显式传 --yes 才会执行
  · 默认 dry-run，只打印将清空的内容
  · 单事务执行，异常自动回滚
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))


def main() -> int:
    ap = argparse.ArgumentParser(description="重置模拟盘实验数据")
    ap.add_argument("--yes", action="store_true", help="确认执行（不加则 dry-run）")
    ap.add_argument(
        "--start-date",
        default="",
        help="本轮实验第一天 YYYYMMDD（如 20261130）；不传则由首个成交日自动落定",
    )
    ap.add_argument(
        "--initial-capital",
        type=float,
        default=None,
        help="本轮本金（不传则用 config.yaml 的 paper_trading.initial_capital）",
    )
    args = ap.parse_args()

    from core.paper_trading.config import load_config
    from core.paper_trading.reset import reset_experiment

    cfg = load_config(reload=True)
    capital = float(args.initial_capital) if args.initial_capital else float(cfg.initial_capital)
    start_date = str(args.start_date or "").strip() or None
    if start_date and not (len(start_date) == 8 and start_date.isdigit()):
        print(f"[模拟盘重置] --start-date 非法: {start_date!r}（需 YYYYMMDD）")
        return 2

    per_pos = cfg.position_amount(0.0)
    full_n = int(capital // per_pos) if per_pos > 0 else 0
    print(f"[模拟盘重置] 本轮本金 = {capital:,.2f}")
    print(f"[模拟盘重置] 仓位口径 = {cfg.position_mode} / 每只 {per_pos:,.0f}元（满仓可持 {full_n} 只）")
    print(f"[模拟盘重置] 持仓上限 = {cfg.max_positions} 只（当前本金可支撑 {full_n} 只）")
    print(f"[模拟盘重置] 止盈 = +{cfg.take_profit_pct}%  止损 = {cfg.stop_loss_pct}%  "
          f"当日跌幅/涨幅 = {cfg.day_drop_exit_pct}%/{cfg.day_rise_exit_pct}% (mode={cfg.day_exit_mode})")
    print(f"[模拟盘重置] 破均线离场 = {cfg.ma_exit_enabled}（MA{cfg.ma_break_exit_period} / "
          f"MA{cfg.ma10_late_exit_period}@{cfg.ma_late_check_time}）  到期强平 = "
          f"{('满 ' + str(cfg.max_hold_days) + ' 日') if cfg.max_hold_days else '关闭'}")
    print(f"[模拟盘重置] 规则版本 = {cfg.rule_version}  实验周期 = {cfg.cohort_days} 个交易日")
    print(f"[模拟盘重置] 本轮第一天 = {start_date or '(首个成交日自动落定)'}")

    if per_pos > 0 and int(cfg.max_positions) > full_n:
        print(f"[模拟盘重置][WARN] max_positions={cfg.max_positions} > 本金可支撑的 {full_n} 只，"
              f"实际会被现金约束卡在 {full_n} 只，建议把 max_positions 调成 {full_n} 或以下")

    if not args.yes:
        print("\n[DRY-RUN] 未加 --yes，仅预览。")
        print("[DRY-RUN] 实际执行会清空：paper_position / paper_order / paper_equity_daily / "
              "paper_pending_signal / paper_capital_event")
        print("[DRY-RUN] 并把账户 initial_capital / start_cash / cash 复位为本轮本金，"
              "trading_day_index=0，status=RUNNING")
        print("[DRY-RUN] 确认无误后加 --yes 重跑本脚本")
        return 0

    out = reset_experiment(
        initial_capital=capital, confirm=True, start_date=start_date
    )
    if not out.get("ok"):
        print(f"[模拟盘重置] 失败: {out.get('reason')}")
        return 1
    c = out.get("cleared") or {}
    print(
        "[模拟盘重置] 完成：清空持仓 {p} / 订单 {o} / 净值 {e} / 待执行 {d} / 资金事件 {f}，"
        "账户本金复位 {c:,.2f}，首日 {s}".format(
            p=c.get("positions", 0), o=c.get("orders", 0), e=c.get("equity", 0),
            d=c.get("pending", 0), f=c.get("capital_events", 0),
            c=float(out.get("initial_capital") or 0.0),
            s=out.get("start_date") or "(首个成交日自动落定)",
        )
    )
    print("[模拟盘重置] 现在可以重新启动 daemon 开始新实验")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
