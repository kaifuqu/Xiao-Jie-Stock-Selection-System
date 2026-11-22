# -*- coding: utf-8 -*-
"""一次性只读盘点：模拟盘当前持仓 / 持有天数 / 用过的战法（不写入任何数据）。

在守护进程未占用 DuckDB 时运行：
    _pyenv\\venv\\Scripts\\python.exe tools\\_paper_state_report.py
"""
import os
import sys
from collections import Counter

import duckdb

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(ROOT, "data", "quant_data.duckdb")


def q(con, sql, params=None):
    cur = con.execute(sql, params or [])
    cols = [d[0] for d in (cur.description or [])]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def split_multi(s):
    return [x.strip() for x in str(s or "").replace("，", ",").split(",") if x.strip()]


def main():
    con = duckdb.connect(DB, read_only=True)
    try:
        # 最新交易日
        latest_td = q(con, "SELECT MAX(trade_date) AS td FROM daily_data")[0]["td"]
        print(f"最新数据交易日: {latest_td}")

        acc = q(con, "SELECT * FROM paper_account")[0]
        print(f"\n[账户] 初始资金={acc['initial_capital']:.0f} 现金={acc['cash']:.2f} "
              f"状态={acc['status']} 启动日={acc['start_date']} 交易进度=第{acc['trading_day_index']}个交易日")

        pos = q(con, "SELECT * FROM paper_position ORDER BY buy_date, code")
        print(f"\n[当前持仓] {len(pos)} 只")
        for p in pos:
            buy_norm = str(p["buy_date"]).replace("-", "")
            td_norm = str(latest_td).replace("-", "")
            hold_td = q(
                con,
                "SELECT COUNT(DISTINCT trade_date) AS n FROM daily_data "
                "WHERE REPLACE(trade_date,'-','') > ? AND REPLACE(trade_date,'-','') <= ?",
                [buy_norm, td_norm],
            )[0]["n"]
            pnl_pct = float(p.get("unrealized_pnl_pct") or 0.0)
            print(f"  {p['code']} {p['name']} | pool={p['pool']} | 买入={p['buy_date']} "
                  f"@{p['buy_price_exec']:.2f} {p['shares']}股 | 持有{hold_td}个交易日 | "
                  f"浮动={float(p.get('unrealized_pnl') or 0):.2f}({pnl_pct*100:.2f}%) | "
                  f"战法={p['strategy_names']}")

        buys = q(con, "SELECT * FROM paper_order WHERE side='BUY' ORDER BY trade_date")
        sells = q(con, "SELECT * FROM paper_order WHERE side='SELL' ORDER BY trade_date")
        print(f"\n[流水] 累计买入 {len(buys)} 笔（{len({b['code'] for b in buys})} 只不同股票）| "
              f"卖出 {len(sells)} 笔（已平仓交易 {len(sells)} 笔）")

        used = Counter()
        for b in buys:
            for nm in (split_multi(b.get("strategy_names")) or split_multi(b.get("strategy_ids"))):
                used[nm] += 1
        print(f"\n[战法使用] 买入流水涉及 {len(used)} 条不同战法：")
        for nm, n in used.most_common():
            print(f"  {n:3d} 次 | {nm}")

        pos_used = Counter()
        for p in pos:
            for nm in (split_multi(p.get("strategy_names")) or split_multi(p.get("strategy_ids"))):
                pos_used[nm] += 1
        print(f"\n[持仓覆盖] 当前持仓涉及 {len(pos_used)} 条战法：")
        for nm, n in pos_used.most_common():
            print(f"  {n:3d} 只 | {nm}")

        pend = q(con, "SELECT status, COUNT(*) AS n FROM paper_pending_signal GROUP BY status")
        print(f"\n[P5待执行队列] {pend if pend else '空'}")

        eq = q(con, "SELECT * FROM paper_equity_daily ORDER BY trade_date DESC LIMIT 1")
        if eq:
            e = eq[0]
            print(f"\n[最新净值] {e['trade_date']} 总资产={e['total_asset']:.2f} "
                  f"累计收益={e['cum_return']*100:.2f}% 回撤={e['drawdown_pct']:.2f}% "
                  f"持仓数={e['position_count']} 当日成交={e['trade_count']}")

        win = [s for s in sells if (s.get("pnl") or 0) > 0]
        if sells:
            print(f"\n[已平仓] 胜率 {len(win)}/{len(sells)} = {len(win)/len(sells)*100:.1f}% | "
                  f"合计盈亏 {sum(s.get('pnl') or 0 for s in sells):.2f}")
    finally:
        con.close()


if __name__ == "__main__":
    sys.exit(main())
