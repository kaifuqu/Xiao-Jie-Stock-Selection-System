# -*- coding: utf-8 -*-
"""
tools/ab_semantics_probe.py — 补丁A收益兑现器（朋友第二轮审计的"今天三件事"之 1+2）：
  1) 核对历史行的 rule_version 是否仍为 NULL（版本化前的混账期，正确且诚实）
  2) 同一批历史信号跑反事实 A/B：仅切换「出场成交语义」一个变量
     A 组 intraday（现行引擎：止盈看日内 high / 止损看日内 low）
     B 组 close_only（旧 30 秒采样近似：只在收盘价上判触线）
     附 both_touched_ratio（>20% 则"保守按止损"是主导误差项）

【用法】需先停 daemon（DuckDB 单写者）：
  python tools/ab_semantics_probe.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

DB = r"D:\xiaojie\data\quant_data.duckdb"


def main() -> int:
    import duckdb

    con = duckdb.connect(DB)

    # ---------- 1) 历史行版本核对 ----------
    print("== 1) rule_version 历史行核对（期望：全部 NULL）==")
    for tbl in ("paper_order", "paper_position", "paper_equity_daily"):
        try:
            r = con.execute(
                f"SELECT COUNT(*) AS n, COUNT(rule_version) AS tagged FROM {tbl}"
            ).fetchone()
            print(f"  {tbl}: 总行 {r[0]} | 已盖版本戳 {r[1]} | NULL {r[0] - r[1]}")
        except Exception as e:  # noqa: BLE001
            print(f"  {tbl}: 查询失败 {e}")

    # ---------- 1.5) signal_log 数据源体检（反事实样本=0 时先定位，不猜） ----------
    print("\n== 1.5) signal_log 体检 ==")
    try:
        cols = con.execute("DESCRIBE signal_log").fetchall()
        print("  列:", ", ".join(f"{c[0]}({c[1]})" for c in cols))
        n_all = con.execute("SELECT COUNT(*) FROM signal_log").fetchone()[0]
        n_px = con.execute("SELECT COUNT(*) FROM signal_log WHERE push_price > 0").fetchone()[0]
        print(f"  总行 {n_all} | push_price>0 {n_px}")
        sample = con.execute(
            "SELECT CAST(log_date AS VARCHAR), CAST(trade_date AS VARCHAR), push_price, ts_code "
            "FROM signal_log WHERE push_price > 0 ORDER BY log_date DESC LIMIT 3"
        ).fetchall() if n_px else []
        for s in sample:
            print("  样例:", s)
    except Exception as e:  # noqa: BLE001
        print(f"  [WARN] signal_log 体检失败: {e}")
    from core.stop_rule_backtest import StopRuleConfig, exit_cfg_kwargs_from_paper, run_stop_rule_backtest

    # 与模拟盘同参：当日两条线处于 shadow（不执行）→ 回测按 0；只切换成交语义这一个变量
    # 【2026-12 第二批】出场口径（exit_mode/ATR 阶梯）同样从模拟盘配置取：对比必须发生在
    # 「引擎正在跑的规则」上，否则反事实 A/B 验证的是另一套规则里的语义差异。
    try:
        from core.paper_trading.config import load_config as _load_paper_cfg

        _pc = _load_paper_cfg()
        base = dict(
            take_profit_pct=float(_pc.take_profit_pct),
            stop_loss_pct=float(_pc.stop_loss_pct),
            day_drop_exit_pct=0.0,
            day_rise_exit_pct=0.0,
            max_hold_days=int(getattr(_pc, "max_hold_days", 0)),
            slippage_pct=float(_pc.slippage_pct),
            **exit_cfg_kwargs_from_paper(_pc),
        )
        print(f"[口径] 出场={base.get('exit_mode')}（与模拟盘同源）")
    except Exception as e:  # noqa: BLE001
        print(f"[口径] 读取模拟盘配置失败（用模块默认）: {e}")
        base = {}

    print("\n== 2) 反事实 A/B（同一批历史信号，仅切换出场成交语义）==")

    def run(label: str, semantics: str):
        cfg = StopRuleConfig(touch_mode=semantics, **base)
        res = run_stop_rule_backtest(con, cfg=cfg)
        s = res.get("summary") or {}
        n = int(s.get("n_trades") or 0)
        print(
            f"-- {label}（{semantics}）: 样本 {n} | 期望 {float(s.get('avg_pnl_pct') or 0.0):+.2f}%/笔 | "
            f"胜率 {float(s.get('win_rate') or 0.0):.1f}% | 盈利因子 {s.get('profit_factor', '—')}"
        )
        bt_n = int(s.get("both_touched_n") or 0)
        bt_r = float(s.get("both_touched_ratio") or 0.0)
        print(f"   双触: {bt_n} 笔 / 占比 {bt_r:.1f}%")
        return s

    a = run("A 组·现行语义", "ohlc")
    b = run("B 组·旧采样近似", "close_only")
    da = float(a.get("avg_pnl_pct") or 0.0)
    db = float(b.get("avg_pnl_pct") or 0.0)
    print(
        f"\n>> 语义修复的期望差: {da - db:+.2f}%/笔（A − B），"
        f"样本 {int(a.get('n_trades') or 0)}/{int(b.get('n_trades') or 0)}"
    )
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
