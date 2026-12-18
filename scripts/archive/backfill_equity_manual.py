# -*- coding: utf-8 -*-
"""tools/backfill_equity_manual.py — 手工补录模拟盘缺失的日净值行（事后修复工具）。

【为什么需要】
daemon 停机导致 paper_equity_daily 出现缺口，且缺口内存在成交时，
engine.backfill_equity_gap 会保守跳过（"现金无法还原"）。但 paper_order
是不可变流水，现金与股数其实可以精确重建：

  cash_t   = 当前现金 − Σ(该日之后的成交 cash_delta) − Σ(该日之后的资金净流入)
  shares_t = 当前持仓按「该日之后的成交」逐笔逆推（BUY 减、SELL 加）
  MV_t     = Σ shares_t × daily_data 该日（或之前最近）收盘价
  TWR 口径与 engine._settle_trading_day 完全一致（注资/撤资不是收益）。

【安全设计】
  · 默认 dry-run：完整计算 + 打印，事务最后 ROLLBACK，不写任何行；
  · --apply 才提交，并同步 account.last_equity_date / trading_day_index(+1)；
  · DuckDB 单写者：工具在 --retry-sec 内轮询等待 daemon 两次写事务的间隙抢锁，
    抢不到就明确报错退出，绝不杀 daemon、绝不强写；
  · 全部输入与近似标记落盘 data/runtime/observability/backfill_equity_manual_<date>.json；
  · 缺失收盘价时退用买入价并标记 approx（宁可标注近似，不编造行情）。

用法：
  python tools/backfill_equity_manual.py --date 20261204            # 演练
  python tools/backfill_equity_manual.py --date 20261204 --apply    # 写入
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)


def _ymd(s) -> str:
    return str(s or "").replace("-", "")[:8]


def _close_on_or_before(con, code: str, date8: str, max_back_days: int = 30):
    """该票在 date8 之前（含）最近一个收盘价；超出回溯窗口视为不可用。"""
    d1 = "%s-%s-%s" % (date8[:4], date8[4:6], date8[6:])
    base = (
        "SELECT close, REPLACE(CAST(trade_date AS VARCHAR), '-', '') AS d "
        "FROM daily_data WHERE {where} AND REPLACE(CAST(trade_date AS VARCHAR), '-', '') <= ? "
        "ORDER BY d DESC LIMIT 1"
    )
    for where, params in (
        ("ts_code = ?", [code]),
        ("ts_code LIKE ?", [str(code).split(".")[0] + ".%"]),
    ):
        try:
            r = con.execute(base.format(where=where), params + [date8]).fetchone()
        except Exception:
            r = None
        if not r:
            continue
        px = float(r[0] or 0.0)
        d = str(r[1] or "")
        if px <= 0 or len(d) != 8:
            continue
        try:
            gap = (datetime.strptime(date8, "%Y%m%d") - datetime.strptime(d, "%Y%m%d")).days
        except ValueError:
            gap = 10 ** 6
        if gap <= max_back_days:
            return px, d
    return None, ""

def main() -> int:
    ap = argparse.ArgumentParser(description="手工补录模拟盘日净值行")
    ap.add_argument("--date", required=True, help="缺失的交易日 YYYYMMDD，如 20261204")
    ap.add_argument("--apply", action="store_true", help="真正写入（默认 dry-run 只演练）")
    ap.add_argument("--retry-sec", type=int, default=90, help="抢写锁的等待秒数（daemon 在跑时试抢间隙）")
    ap.add_argument("--force", action="store_true", help="允许覆盖已存在的该日净值行")
    ap.add_argument("--use-last-price", action="store_true",
                    help="当日（收盘后补算）优先用持仓行 last_price 做市值，而非日线库收盘价")
    args = ap.parse_args()

    date8 = _ymd(args.date)
    if len(date8) != 8 or not date8.isdigit():
        print("[ERR] --date 必须是 YYYYMMDD，收到 %r" % args.date)
        return 2

    import duckdb
    from core.paper_trading import store
    from core.paper_trading.schema import ALL_TABLES
    from data.db_core import get_duckdb_path

    db_path = get_duckdb_path()
    if not os.path.isfile(db_path):
        print("[ERR] 数据库不存在: %s" % db_path)
        return 2

    # ---------- 抢写锁：daemon 在跑时它持单写者锁，轮询等写事务间隙 ----------
    con = None
    deadline = time.time() + max(5, args.retry_sec)
    last_err = None
    while True:
        try:
            con = duckdb.connect(db_path)
            con.execute("SELECT 1").fetchone()
            break
        except Exception as e:  # noqa: BLE001 —— 锁被 daemon 持有
            last_err = e
            try:
                con.close()  # type: ignore[union-attr]
            except Exception:  # noqa: BLE001
                pass
            con = None
            if time.time() > deadline:
                print("[ERR] %d 秒内未抢到 DuckDB 写锁（daemon 正在运行且写事务持续占用）。" % args.retry_sec)
                print("      请先 Ctrl+C 停掉 daemon 后再运行本工具；或加大 --retry-sec。原始错误: %s" % str(last_err)[:160])
                return 3
            time.sleep(2)

    try:
        con.execute("BEGIN TRANSACTION")
        names = {str(r[0]) for r in con.execute("SELECT table_name FROM duckdb_tables()").fetchall()}
        missing = set(ALL_TABLES) - names
        if missing:
            print("[ERR] 模拟盘表缺失: %s" % sorted(missing))
            con.execute("ROLLBACK")
            return 2

        acct = store.load_account(con)
        if not acct:
            print("[ERR] 模拟账户不存在，无需补录")
            con.execute("ROLLBACK")
            return 2

        # ---------- 0) 幂等检查 ----------
        existing = con.execute(
            "SELECT total_asset FROM paper_equity_daily WHERE account_id = ? AND trade_date = ?",
            [store.ACCOUNT_ID, date8],
        ).fetchone()
        if existing and not args.force:
            print("[SKIP] %s 已有净值行（total_asset=%s）。--force 可覆盖。" % (date8, existing[0]))
            con.execute("ROLLBACK")
            return 0

        # ---------- 1) 缺口后成交：按时间倒序逐笔回滚 ----------
        after_orders = con.execute(
            "SELECT order_ts, trade_date, side, code, shares, exec_price, cash_delta, pnl, gross_amount "
            "FROM paper_order WHERE account_id = ? AND side IN ('BUY','SELL') "
            "AND REPLACE(CAST(trade_date AS VARCHAR), '-', '') > ? "
            "ORDER BY order_ts DESC, order_id DESC",
            [store.ACCOUNT_ID, date8],
        ).fetchall()

        cash = float(acct.get("cash") or 0.0)
        # 资金事件（该日之后的净流入也要扣回：INJECT 会使当前现金偏高）
        flows_after = con.execute(
            "SELECT event_type, amount FROM paper_capital_event "
            "WHERE REPLACE(CAST(event_date AS VARCHAR), '-', '') > ?",
            [date8],
        ).fetchall()
        flow_net_after = 0.0
        for et, amt in flows_after:
            a = float(amt or 0.0)
            flow_net_after += a if str(et).upper() == "INJECT" else -a

        # 持仓按成交倒序逆推：当前 shares → 该日收盘 shares。
        # [修复 2026-12-07] 缺口之后被【全部卖出】的票，其 position 行已删除，
        # 逆推 SELL 时 pos.get(code) 为空 → 该票被漏出账簿（12-04 行曾因此少算两笔市值）。
        # 现在对这类"已清仓但当日仍持有"的票：股数从卖出流水恢复，买入价取流水中
        # 该日之前最近一笔 BUY 的执行价（仅作缺收盘价时的近似兜底）。
        pos = {}
        for code, shares, buy_exec, last_px in con.execute(
            "SELECT code, shares, buy_price_exec, last_price FROM paper_position WHERE account_id = ?",
            [store.ACCOUNT_ID],
        ).fetchall():
            pos[str(code)] = {"shares": int(shares or 0),
                              "buy_exec": float(buy_exec or 0.0),
                              "last_price": float(last_px or 0.0)}

        for _ts, _td, side, code, shares, _px, cash_delta, _pnl, _amt in after_orders:
            code = str(code)
            n = int(shares or 0)
            cash -= float(cash_delta or 0.0)
            cur = pos.get(code)
            if side == "BUY":
                if cur:
                    cur["shares"] -= n
            elif side == "SELL":
                if not cur:
                    cur = pos.setdefault(code, {"shares": 0, "buy_exec": 0.0, "last_price": 0.0})
                    try:
                        r = con.execute(
                            "SELECT exec_price FROM paper_order WHERE account_id = ? AND code = ? "
                            "AND side = 'BUY' AND REPLACE(CAST(trade_date AS VARCHAR), '-', '') <= ? "
                            "ORDER BY order_ts DESC, order_id DESC LIMIT 1",
                            [store.ACCOUNT_ID, code, date8],
                        ).fetchone()
                        if r:
                            cur["buy_exec"] = float(r[0] or 0.0)
                    except Exception:  # noqa: BLE001
                        pass
                cur["shares"] += n
        cash -= flow_net_after

        # ---------- 2) 该日收盘市值 ----------
        mv = 0.0
        approx_list = []
        held_rows = []
        for code, p in pos.items():
            sh = int(p["shares"])
            if sh <= 0:
                continue
            px, px_date = _close_on_or_before(con, code, date8)
            tag = ""
            if args.use_last_price and float(p.get("last_price") or 0.0) > 0:
                # 当日结算用监控线程维护的 last_price（收盘快照价），优先于日线库
                px, px_date = float(p["last_price"]), "last_price"
            if px is None:
                px = float(p["buy_exec"] or 0.0)
                approx_list.append(code)
                tag = " ≈用买入价"
            mv += px * sh
            held_rows.append((code, sh, round(px, 3), px_date if px_date else "n/a", tag))

        total = cash + mv

        # ---------- 3) 收益口径（与 engine 一致） ----------
        prev = con.execute(
            "SELECT trade_date, total_asset, cum_return, rule_version, cohort_start FROM paper_equity_daily "
            "WHERE account_id = ? AND trade_date < ? ORDER BY trade_date DESC LIMIT 1",
            [store.ACCOUNT_ID, date8],
        ).fetchone()
        init_cap = float(acct.get("initial_capital") or 0.0)
        prev_total = float(prev[1]) if prev else init_cap
        prev_cum = float(prev[2] or 0.0) if prev else 0.0
        flow_t = con.execute(
            "SELECT COALESCE(SUM(CASE WHEN UPPER(event_type)='INJECT' THEN amount ELSE -amount END), 0) "
            "FROM paper_capital_event WHERE REPLACE(CAST(event_date AS VARCHAR), '-', '') = ?",
            [date8],
        ).fetchone()
        flow_t = float((flow_t or (0,))[0] or 0.0)
        daily_pnl = total - prev_total - flow_t
        daily_pct = (daily_pnl / prev_total) if prev_total > 0 else 0.0
        cum_ret = (1.0 + prev_cum) * (1.0 + daily_pct) - 1.0
        cum_flows = con.execute(
            "SELECT COALESCE(SUM(CASE WHEN UPPER(event_type)='INJECT' THEN amount ELSE -amount END), 0) "
            "FROM paper_capital_event WHERE REPLACE(CAST(event_date AS VARCHAR), '-', '') <= ?",
            [date8],
        ).fetchone()
        cum_pnl = total - init_cap - float((cum_flows or (0,))[0] or 0.0)
        peak = init_cap
        for (ta,) in con.execute("SELECT total_asset FROM paper_equity_daily WHERE account_id = ?", [store.ACCOUNT_ID]).fetchall():
            peak = max(peak, float(ta or 0.0))
        drawdown = ((total - peak) / peak) if peak > 0 else 0.0
        day_stats = con.execute(
            "SELECT COUNT(*), COALESCE(SUM(total_fee), 0) FROM paper_order "
            "WHERE account_id = ? AND trade_date = ? AND side IN ('BUY','SELL')",
            [store.ACCOUNT_ID, date8],
        ).fetchone()
        trade_count = int((day_stats or (0, 0))[0] or 0)
        day_fee = float((day_stats or (0, 0))[1] or 0.0)

        row = {
            "trade_date": date8,
            "cash": round(cash, 2),
            "market_value": round(mv, 2),
            "total_asset": round(total, 2),
            "daily_pnl": round(daily_pnl, 2),
            "daily_pnl_pct": daily_pct,
            "cum_pnl": round(cum_pnl, 2),
            "cum_return": cum_ret,
            "drawdown_pct": drawdown,
            "position_count": len(held_rows),
            "trade_count": trade_count,
            "total_fee": round(day_fee, 2),
            "cash_pct": (cash / total * 100.0) if total > 0 else 0.0,
            "risk_heat_pct": 0.0,  # 该日收盘的组合热度无法精确重建（宽度状态已随出场变化），置 0 并写入备注
            "rule_version": str(prev[3] or "") if prev else "",
            "cohort_start": str(prev[4] or "") if prev else "",
            "exit_mode": "atr",  # 当前口径；仅作备注字段，统计不用
        }

        print("=" * 72)
        print("[补录演练] %s（%s）" % (date8, "APPLY 写入" if args.apply else "DRY-RUN 不写库"))
        print("=" * 72)
        print("回滚成交 %d 笔（>%s）| 回滚净流入 %.2f" % (len(after_orders), date8, flow_net_after))
        print("现金 %.2f | 市值 %.2f | 总资产 %.2f" % (cash, mv, total))
        print("前一日(%s) 总资产 %.2f → 当日盈亏 %.2f (%.2f%%) | 累计 %.2f%% | 回撤 %.2f%%" % (
            str(prev[0]) if prev else "n/a", prev_total, daily_pnl, daily_pct * 100, cum_ret * 100, drawdown * 100))
        print("持仓 %d 只 | 成交 %d 笔 | 当日费用 %.2f" % (len(held_rows), trade_count, day_fee))
        for code, sh, px, d, tag in held_rows:
            print("   %-10s %6d 股 @ %8.3f  (close=%s)%s" % (code, sh, px, d, tag))
        if approx_list:
            print("[WARN] %d 只缺 %s 收盘价，已用买入价近似: %s" % (len(approx_list), date8, ",".join(approx_list)))

        if not args.apply:
            print("\n[DRY-RUN] 未写入。确认数字无误后加 --apply 执行。")
            con.execute("ROLLBACK")
            return 0

        store.insert_or_update_equity(con, row)
        # 账户进度与最近净值日同步（仅当该日是新的最大日期时 +1，与 engine 语义一致）
        last_eq = _ymd(acct.get("last_equity_date"))
        idx = int(acct.get("trading_day_index") or 0)
        if not last_eq or date8 > last_eq:
            idx += 1
            store.update_account(con, trading_day_index=idx, last_equity_date=date8)
        con.execute("COMMIT")
        print("\n[OK] 已写入 paper_equity_daily: %s | total_asset=%.2f | 账户进度 day=%d" % (date8, total, idx))

        # 审计落盘（事务外，best-effort）
        try:
            audit_dir = os.path.join(_ROOT, "data", "runtime", "observability")
            os.makedirs(audit_dir, exist_ok=True)
            audit = {
                "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "trade_date": date8, "row": row,
                "rolled_back_orders": len(after_orders),
                "flow_net_after_date": flow_net_after,
                "approx_prices": approx_list,
                "note": "cash/shares 由 paper_order 流水逆向重建；risk_heat_pct 无法精确重建置 0",
            }
            with open(os.path.join(audit_dir, "backfill_equity_manual_%s.json" % date8), "w", encoding="utf-8") as f:
                json.dump(audit, f, ensure_ascii=False, indent=2)
        except Exception:  # noqa: BLE001
            pass
        return 0
    finally:
        try:
            con.close()
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    sys.exit(main())
