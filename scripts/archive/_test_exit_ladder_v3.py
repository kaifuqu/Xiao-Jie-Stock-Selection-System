# -*- coding: utf-8 -*-
r"""
tools/_test_exit_ladder_v3.py — 出场阶梯 v3（ATR 风险预算）端到端回归

【运行】
  D:\xiaojie\_pyenv\venv\Scripts\python.exe tools\_test_exit_ladder_v3.py

【隔离】
同 _test_paper_trading.py：把 data.db_core._connection.db_path 指向临时目录，
全程不读写生产库。测试内置造 daily_data（ATR 需要真实历史 K 线）。

【覆盖（13 组）】
  L1  ATR 宽度：宽度 = max(1.2×ATR, 结构位)，封顶 4.5%，capped 如实
  L2  风险预算股数：股数随宽度反向变化，单笔在险金额恒定
  L3  分批取整：<300 股不分批；1000 股 → 300/300/400
  L4  第一腿 +0.8R：卖 1/3，止损立即移到含费成本
  L5  第二腿 +1.5R：continue 卖 1/3，余仓不动
  L6  移动止盈：余仓按 最高价−1.5×ATR 出场，且不低于含费成本
  L7  保本线：第一腿之后回落到含费成本 → 清仓且不亏
  L8  时间止损：T+3 未达 0.5R 且无新高 → 清仓
  L9  硬止损：日内 low 穿止损线 → 按止损线成交；跳空低开按开盘价（更差）
  L10 分腿对账：Σ(各腿 pnl) == 整笔净盈亏（成本按股数释放，恒等式成立）
  L11 T+1：买入当日任何腿都不卖
  L12 新老口径隔离：持仓 exit_mode=legacy 时不走 ATR 阶梯（反之亦然）
  L13 组合闸门：行业上限 / 组合热度 / 熔断 真的拦住买入
"""
from __future__ import annotations

import os
import sys
import tempfile
import traceback
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("XJ_NO_PUSH", "1")

from core._pyarrow_compat import disable_pyarrow  # noqa: E402

disable_pyarrow()

BJ_TZ = timezone(timedelta(hours=8))
RESULTS = []


def _run(name, fn):
    try:
        fn()
        RESULTS.append((name, "PASS", ""))
        print(f"  [PASS] {name}")
    except AssertionError as e:
        tb = traceback.extract_tb(e.__traceback__)
        loc = f" @L{tb[-1].lineno}" if tb else ""
        RESULTS.append((name, "FAIL", f"{e}{loc}"))
        print(f"  [FAIL] {name}: {e}{loc}")
    except Exception as e:  # noqa: BLE001
        RESULTS.append((name, "ERROR", f"{type(e).__name__}: {e}"))
        print(f"  [ERROR] {name}: {type(e).__name__}: {e}")
        traceback.print_exc()


def _close(a, b, tol=1e-6, msg=""):
    if abs(float(a) - float(b)) > tol:
        raise AssertionError(f"{msg} expected≈{b} got {a} (tol={tol})")


TMP = tempfile.mkdtemp(prefix="exit_v3_test_")


def _setup():
    import data.db_core._connection as conn

    conn.db_path = os.path.join(TMP, "quant_data.duckdb")
    conn._write_con = None
    conn._read_con = None


def _cfg(**kw):
    from core.paper_trading.config import PaperTradingConfig

    c = PaperTradingConfig()
    c.enabled = True
    c.exit_mode = "atr"
    c.sizing_mode = "risk_budget"
    c.max_positions = 20
    c.fixed_amount_per_position = 50000.0
    c.initial_capital = 1_000_000.0
    c.slippage_pct = 0.0          # 便于精确断言
    c.risk_pct_per_trade = 0.6
    c.max_position_pct = 10.0
    c.portfolio_risk_pct = 100.0  # 默认关掉热度闸门（单独的用例再打开）
    c.max_per_sector = 0          # 默认关掉行业闸门（单独的用例再打开）
    c.circuit_breaker_enabled = False
    c.ma_exit_enabled = False
    c.time_stop_days = 3
    c.day_exit_mode = "shadow"
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def _seed_daily_data(closes, highs=None, lows=None, code="600000.SH", end=None):
    """在隔离库里造 code 的日线序列（升序），最后一天 = end-1 交易日之前。"""
    import duckdb

    import data.db_core._connection as conn

    con = duckdb.connect(conn.db_path)
    con.execute(
        "CREATE TABLE IF NOT EXISTS daily_data (ts_code VARCHAR, trade_date VARCHAR, "
        "open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE, vol DOUBLE, pct_chg DOUBLE, pre_close DOUBLE)"
    )
    n = len(closes)
    base = datetime(2026, 11, 1)
    for i, c in enumerate(closes):
        d = (base + timedelta(days=i)).strftime("%Y%m%d")
        h = float(highs[i]) if highs else float(c) * 1.005
        l = float(lows[i]) if lows else float(c) * 0.995
        con.execute(
            "INSERT INTO daily_data VALUES (?,?,?,?,?,?,?,?,?)",
            [code, d, float(c), h, l, float(c), 1e6, 0.0, float(c) * 0.99],
        )
    con.close()


def _clean_db():
    import data.db_core._connection as conn

    for f in os.listdir(TMP):
        try:
            os.remove(os.path.join(TMP, f))
        except OSError:
            pass
    conn._write_con = None
    conn._read_con = None


def _mk_position(**over):
    """直接写一条 ATR 阶梯持仓（跳过买入链，专测卖出状态机）。"""
    from core.paper_trading import store
    from core.paper_trading.config import PaperTradingConfig

    cfg = PaperTradingConfig()
    base = dict(
        code="600000", name="测试股", pool="p3",
        strategy_ids="P3-01", strategy_names="测试",
        signal_score=80.0, buy_date="20261102", buy_time="10:00:00",
        buy_price_raw=10.0, buy_price_exec=10.0, shares=1000,
        buy_amount=10000.0, buy_commission=5.0, buy_stamp_tax=0.0, buy_transfer_fee=0.1,
        net_cost=10005.1,
        stop_loss_price=9.76, take_profit_price=10.19,
        last_price=10.0, price_ts="2026-11-02 10:00:00",
        unrealized_pnl=0.0, unrealized_pnl_pct=0.0,
        max_price_since_buy=10.0, min_price_since_buy=10.0,
        exit_mode="atr", stop_width_pct=0.024, atr_abs=0.20, atr_pct=0.02,
        raw_width_pct=0.024, stop_capped=False,
        leg1_price=10.19, leg2_price=10.36, leg1_shares=300, leg2_shares=300,
        breakeven_price=10.05, leg1_done=False, leg2_done=False,
        peak_price_since_buy=10.0, sector="银行",
        regime_primary="📈 趋势主升", regime_sentiment="⚖️ 情绪平稳",
        risk_amount=240.0, rule_version="v3test",
    )
    base.update(over)

    @store.write_transaction
    def _w(con):
        store.ensure_account(con, initial_capital=1_000_000.0)
        store.delete_position(con, base["code"])
        store.insert_position(con, base)

    _w()
    return base


def _q(price, high=None, low=None, pre_close=None, volume=1e6):
    """造一条报价。volume 必给：引擎把 volume<=0 判为停牌（那是正确行为）。"""
    return {
        "price": float(price),
        "high": float(high if high is not None else price),
        "low": float(low if low is not None else price),
        "pre_close": float(pre_close if pre_close is not None else price),
        "volume": float(volume),
    }


def _tick(quotes, cfg, today="20261103", when=None):
    from core.paper_trading import engine

    # 用例里只关心 price/high/low/pre_close；volume 缺失统一补上，
    # 否则引擎按 SKIP_SUSPENDED 跳过（这个行为本身是对的，但会淹没用例意图）。
    norm = {}
    for k, v in (quotes or {}).items():
        q = dict(v or {})
        q.setdefault("volume", 1e6)
        if "pre_close" not in q or not q.get("pre_close"):
            q["pre_close"] = float(q.get("price") or 0.0)
        norm[str(k)] = q
    now = when or datetime(2026, 11, 3, 10, 0, tzinfo=BJ_TZ)
    return engine.on_tick(quotes=norm, today=today, cfg=cfg, now_bj=now)


def _orders(code="600000"):
    from core.paper_trading import store

    def _r(con):
        return store._rows(
            con,
            "SELECT * FROM paper_order WHERE code = ? AND side = 'SELL' ORDER BY order_ts, order_id",
            [code],
        )

    return store.write_transaction(lambda con: _r(con))()


def _pos(code="600000"):
    from core.paper_trading import store

    return store.write_transaction(lambda con: store.load_position(con, code))()


def _cash():
    from core.paper_trading import store

    return store.write_transaction(lambda con: store.load_account(con))()["cash"]


# ============================== 用例 ==============================

def l1_atr_width_and_cap():
    from core.paper_trading import exit_rules_v3 as x3

    # ATR 2% + 结构位 1.2% → 宽度 = max(1.2×2%, 1.2%) = 2.4%
    p = x3.plan_entry(entry_price=10.0, shares=1000, atr_abs=0.20, structural_dist_pct=0.012)
    _close(p.width_pct, 0.024, msg="宽度应为 2.4%")
    assert p.capped is False
    _close(p.stop_px, 9.76, 0.001, "止损价")
    _close(p.leg1_px, 10.19, 0.001, "第一腿 +0.8R")
    _close(p.leg2_px, 10.36, 0.001, "第二腿 +1.5R")
    _close(p.breakeven_px, 10.05, 0.001, "含费成本")
    # 高波动：ATR 4% → 1.2×4% = 4.8% > 4.5% 封顶，capped=True
    p2 = x3.plan_entry(entry_price=10.0, shares=1000, atr_abs=0.40, structural_dist_pct=0.0)
    _close(p2.width_pct, 0.045, msg="宽度应封顶 4.5%")
    assert p2.capped is True and p2.raw_width_pct > 0.045
    # 非法参数 → None（fail-closed，不能猜宽度）
    assert x3.plan_entry(entry_price=10.0, shares=1000, atr_abs=0.0) is None
    assert x3.plan_entry(entry_price=0.0, shares=1000, atr_abs=0.2) is None
    assert x3.plan_entry(entry_price=10.0, shares=0, atr_abs=0.2) is None
    print("      宽度/封顶/capped/fail-closed 均正确")


def l2_risk_budget_inverse():
    from core.paper_trading import exit_rules_v3 as x3

    # 宽度 2% → 风险预算 0.6% × 100万 = 6000 元 / (10×0.02) = 30000 股
    n1 = x3.risk_budget_shares(equity=1_000_000, entry_price=10.0, width_pct=0.02,
                               risk_pct=0.6, max_position_pct=100.0)
    assert n1 == 30000, n1
    # 宽度翻倍 → 股数减半（每笔风险金额恒定：10×0.04×15000 = 6000）
    n2 = x3.risk_budget_shares(equity=1_000_000, entry_price=10.0, width_pct=0.04,
                               risk_pct=0.6, max_position_pct=100.0)
    assert n2 == 15000, n2
    _close(10.0 * 0.02 * n1, 10.0 * 0.04 * n2, tol=1.0, msg="每笔在险金额应恒定")
    # 单票市值上限钳制：100万 × 10% = 10 万 → 价格 10 最多 10000 股
    n3 = x3.risk_budget_shares(equity=1_000_000, entry_price=10.0, width_pct=0.005,
                               risk_pct=0.6, max_position_pct=10.0)
    assert n3 == 10000, n3
    print("      股数随宽度反向、在险金额恒定、市值上限生效")


def l3_partial_rounding():
    from core.paper_trading import exit_rules_v3 as x3

    p = x3.plan_entry(entry_price=10.0, shares=200, atr_abs=0.2, structural_dist_pct=0.0)
    assert p.plan_mode == "single" and p.leg1_shares == 0 and p.remainder_shares == 200, p
    p2 = x3.plan_entry(entry_price=10.0, shares=1000, atr_abs=0.2, structural_dist_pct=0.0)
    assert (p2.leg1_shares, p2.leg2_shares, p2.remainder_shares) == (300, 300, 400), p2
    # 任何分法都要「腿+剩余 == 总股数」且剩余 ≥1 手
    for sh in (300, 301, 350, 400, 500, 999, 1001, 2000):
        q = x3.plan_entry(entry_price=10.0, shares=sh, atr_abs=0.2, structural_dist_pct=0.0)
        total = q.leg1_shares + q.leg2_shares + q.remainder_shares
        assert total == sh, (sh, q)
        assert q.remainder_shares >= 100, (sh, q)
    print("      分批取整与「腿+剩余==总数」不变式成立")


def l4_leg1_and_breakeven_move():
    _clean_db()
    _setup()
    cfg = _cfg()
    _mk_position()
    cash0 = _cash()
    # 日内高点触及 10.19 → 第一腿成交，止损上移到 10.05（含费成本）
    out = _tick({"600000": {"price": 10.10, "high": 10.22, "low": 10.00, "pre_close": 10.0}}, cfg)
    assert out["sold"] == 1, out
    pos = _pos()
    assert int(pos["shares"]) == 700, pos["shares"]
    assert bool(pos["leg1_done"]) is True and bool(pos["leg2_done"]) is False, pos
    _close(pos["stop_loss_price"], 10.05, 0.001, "第一腿后止损应移到含费成本")
    ords = _orders()
    assert len(ords) == 1 and ords[0]["exit_leg"] == "LEG1", ords
    assert int(ords[0]["shares"]) == 300, ords[0]["shares"]
    assert float(ords[0]["pnl"]) > 0, ords[0]["pnl"]
    assert _cash() > cash0
    print(f"      第一腿 300 股成交、止损上移 10.05、剩余 700 股")


def l5_leg2():
    _clean_db()
    _setup()
    cfg = _cfg()
    _mk_position()
    _tick({"600000": {"price": 10.10, "high": 10.22, "low": 10.00, "pre_close": 10.0}}, cfg)
    # 下一拍冲到 10.40 → 第二腿成交（+1.5R = 10.36）
    out = _tick({"600000": {"price": 10.38, "high": 10.42, "low": 10.30, "pre_close": 10.1}}, cfg)
    assert out["sold"] == 1, out
    pos = _pos()
    assert int(pos["shares"]) == 400, pos["shares"]
    assert bool(pos["leg1_done"]) is True and bool(pos["leg2_done"]) is True, pos
    legs = [o["exit_leg"] for o in _orders()]
    assert legs == ["LEG1", "LEG2"], legs
    print("      第二腿 300 股成交、余仓 400 股、leg1_done+leg2_done 均置位")


def l6_trailing_stop():
    _clean_db()
    _setup()
    cfg = _cfg()
    _mk_position()
    # 先消化两腿（高点 10.42）
    _tick({"600000": {"price": 10.10, "high": 10.22, "low": 10.00, "pre_close": 10.0}}, cfg)
    _tick({"600000": {"price": 10.38, "high": 10.42, "low": 10.30, "pre_close": 10.1}}, cfg)
    pos = _pos()
    peak = float(pos["peak_price_since_buy"])
    assert peak >= 10.42 - 1e-9, peak
    # 移动止盈线 = max(peak − 1.5×0.20, 10.05) = max(peak−0.30, 10.05)
    line = peak - 0.30
    # 回落到线下方 → 余仓清仓
    out = _tick({"600000": {"price": line - 0.05, "high": 10.40, "low": line - 0.08,
                            "pre_close": 10.38}}, cfg)
    assert out["sold"] == 1, out
    assert _pos() is None, "余仓应已清空"
    legs = [o["exit_leg"] for o in _orders()]
    assert legs[-1] in ("TRAIL", "MA20", "MA10", "BREAKEVEN"), legs
    print(f"      移动止盈线 {line:.3f}，回落触发清仓（leg={legs[-1]}）")


def l7_breakeven_protection():
    _clean_db()
    _setup()
    cfg = _cfg()
    _mk_position()
    _tick({"600000": {"price": 10.10, "high": 10.22, "low": 10.00, "pre_close": 10.0}}, cfg)
    # 回落到含费成本 10.05 下方 → 保本线触发，整笔不亏
    out = _tick({"600000": {"price": 10.02, "high": 10.12, "low": 10.00, "pre_close": 10.1}}, cfg)
    assert out["sold"] == 1, out
    assert _pos() is None
    ords = _orders()
    total = sum(float(o["pnl"]) for o in ords)
    assert total > 0, f"保本出场后整笔应为盈利，实际 {total}"
    legs = [o["exit_leg"] for o in ords]
    assert legs[-1] in ("BREAKEVEN", "STOP"), legs
    print(f"      保本线触发，整笔净盈利 {total:.2f} 元（腿={legs}）")


def l8_time_stop():
    _clean_db()
    _setup()
    cfg = _cfg(time_stop_days=3)
    # 买入日 11-02，held 3 个交易日 → 11-05；期间不涨不跌、无新高
    _mk_position(buy_date="20261102", buy_time="10:00:00")
    # 需要 daily_data 里有交易日 → 交易日索引取不到时退化为自然日差
    _tick({"600000": {"price": 10.02, "high": 10.03, "low": 10.00, "pre_close": 10.0}},
          cfg, today="20261105")
    pos = _pos()
    assert pos is None, "T+3 未达 0.5R 且无新高 → 应清仓"
    ords = _orders()
    assert ords[-1]["exit_leg"] == "TIME", ords[-1]["exit_leg"]
    print("      时间止损 T+3 触发（leg=TIME）")


def l9_hard_stop_and_gap():
    from core.paper_trading import exit_rules_v3 as x3

    d = x3.decide_exit(
        price=9.70, day_high=10.0, day_low=9.74, shares_held=1000, entry_price=10.0,
        width_pct=0.024, stop_px=9.76, leg1_px=10.19, leg2_px=10.36,
        leg1_shares=300, leg2_shares=300, breakeven_px=10.05, atr_abs=0.2,
        peak_price=10.0, leg1_done=False, leg2_done=False, trading_days_held=1,
    )
    assert d is not None and d.leg == "STOP" and d.close_all is True, d
    _close(d.fill_px, 9.70, 1e-9, "采样价已在线下 → 按采样价（更差）")
    d2 = x3.decide_exit(
        price=9.80, day_high=10.0, day_low=9.75, shares_held=1000, entry_price=10.0,
        width_pct=0.024, stop_px=9.76, leg1_px=10.19, leg2_px=10.36,
        leg1_shares=300, leg2_shares=300, breakeven_px=10.05, atr_abs=0.2,
        peak_price=10.0, leg1_done=False, leg2_done=False, trading_days_held=1,
    )
    _close(d2.fill_px, 9.76, 1e-9, "仅日内低点穿越 → 按止损线价")
    print("      硬止损：穿价按采样价、触及按线价（条件单语义）")


def l10_leg_pnl_reconciliation():
    """Σ(各腿 pnl) == 整笔净盈亏 —— 分腿记账正确的唯一定义。"""
    _clean_db()
    _setup()
    cfg = _cfg()
    _mk_position()
    _tick({"600000": {"price": 10.10, "high": 10.22, "low": 10.00, "pre_close": 10.0}}, cfg)
    _tick({"600000": {"price": 10.38, "high": 10.42, "low": 10.30, "pre_close": 10.1}}, cfg)
    _tick({"600000": {"price": 10.10, "high": 10.40, "low": 10.05, "pre_close": 10.38}}, cfg)
    assert _pos() is None, "应已全部清仓"
    ords = _orders()
    assert len(ords) == 3, [o["exit_leg"] for o in ords]
    total_sell = sum(float(o["cash_delta"]) for o in ords)
    legs_pnl = sum(float(o["pnl"]) for o in ords)
    # 买入总成本（含费）
    buy_cost = 10005.1
    _close(legs_pnl, total_sell - buy_cost, tol=0.02, msg="Σ腿 pnl 必须等于 卖出现金流 − 买入成本")
    # R 倍数与捕获率必须落库
    assert all(o["r_multiple"] is not None for o in ords), [o["r_multiple"] for o in ords]
    print(f"      3 腿对账通过：Σpnl={legs_pnl:.2f} == 卖出净流入{total_sell:.2f} − 成本{buy_cost:.2f}")


def l11_t_plus_1():
    _clean_db()
    _setup()
    cfg = _cfg()
    _mk_position(buy_date="20261103")
    out = _tick({"600000": {"price": 10.50, "high": 10.55, "low": 10.40, "pre_close": 10.0}},
                cfg, today="20261103")
    assert out["sold"] == 0, out
    assert any(s["reason"] == "T_PLUS_1_LOCKED" for s in out["skipped"]), out
    pos = _pos()
    assert int(pos["shares"]) == 1000, "T+1 当日不得卖出"
    print("      T+1 当日不卖（记 T_PLUS_1_LOCKED，持仓不动）")


def l12_mode_isolation():
    """legacy 仓位不因 cfg.exit_mode=atr 而改走新阶梯，反之亦然。"""
    _clean_db()
    _setup()
    cfg = _cfg(exit_mode="atr")
    # 一条 legacy 持仓：无 leg1_price，止损 -3%
    _mk_position(
        exit_mode="legacy", stop_width_pct=None, atr_abs=None,
        leg1_price=None, leg2_price=None, leg1_shares=None, leg2_shares=None,
        breakeven_price=None, stop_loss_price=9.70, take_profit_price=10.60,
    )
    # 价格 10.30：ATR 阶梯会因「+0.8R=10.19」触发，legacy 的 +6%=10.60 不该触发
    out = _tick({"600000": {"price": 10.30, "high": 10.32, "low": 10.20, "pre_close": 10.0}}, cfg)
    assert out["sold"] == 0, f"legacy 仓位不得按 ATR 腿卖出: {out}"
    assert _pos() is not None
    print("      legacy 仓位在 exit_mode=atr 下仍走旧规则（口径不混账）")


def l13_portfolio_gates():
    """行业上限 / 组合热度 / 熔断 真的拦住买入。"""
    from core.paper_trading import engine, store

    _clean_db()
    _setup()
    # 造 20 根 ATR 历史（ATR≈0.4 → 宽度 4%）
    _seed_daily_data([10.0] * 20, highs=[10.2] * 20, lows=[9.8] * 20)

    def _sig(code, price=10.0, name="测试股"):
        return {
            "代码": code, "名称": name, "现价": f"{price:.2f}", "综合分": 80.0,
            "战法": "P3-01·测试战法", "pool_tier": "main", "执行层级": "A",
            "建议仓位": "主仓候选: 20%-30%（分批）",
        }

    # --- 熔断：单日跌幅超阈值 → 整批禁新开 ---
    cfg = _cfg(portfolio_risk_pct=100.0, max_per_sector=0, max_positions=20)
    cfg.circuit_breaker_enabled = True
    cfg.cb_daily_loss_pct = -2.5
    cfg.cb_consecutive_losses = 3

    @store.write_transaction
    def _seed_eq(con):
        store.ensure_account(con, initial_capital=1_000_000.0)
        store.insert_or_update_equity(con, {
            "trade_date": "20261102", "cash": 1_030_000.0, "market_value": 0.0,
            "total_asset": 1_030_000.0, "daily_pnl": 0.0, "daily_pnl_pct": 0.0,
            "cum_pnl": 0.0, "cum_return": 0.0, "drawdown_pct": 0.0,
            "position_count": 0, "trade_count": 0, "total_fee": 0.0,
        })

    _seed_eq()
    out = engine.on_signals("p3", [_sig("600000")], cfg=cfg)
    assert int(out["bought"]) == 0, f"熔断应拦住买入: {out}"
    skips = store.write_transaction(
        lambda con: store._rows(con, "SELECT skip_reason FROM paper_order WHERE side='SKIP'")
    )()
    assert any("CIRCUIT_BREAKER" in str(s["skip_reason"] or "") for s in skips), skips
    print("      熔断拦买生效（CIRCUIT_BREAKER）")

    # --- 行业上限：同行业已 3 只 → 第 4 只被拦 ---
    _clean_db()
    _setup()
    _seed_daily_data([10.0] * 20, highs=[10.2] * 20, lows=[9.8] * 20)
    cfg2 = _cfg(portfolio_risk_pct=100.0, max_per_sector=2)
    cfg2.circuit_breaker_enabled = False

    @store.write_transaction
    def _seed_pos(con):
        store.ensure_account(con, initial_capital=1_000_000.0)
        for i, c in enumerate(("600001", "600002")):
            store.insert_position(con, {
                "code": c, "name": "已有", "pool": "p3", "shares": 100, "net_cost": 1000.0,
                "buy_date": "20261102", "buy_time": "10:00:00",
                "buy_price_raw": 10.0, "buy_price_exec": 10.0, "last_price": 10.0,
                "stop_loss_price": 9.6, "sector": "银行", "exit_mode": "atr",
            })

    _seed_pos()
    import core.paper_trading.risk_gate as rg

    rg._SECTOR_CACHE = {"600003": "银行", "600001": "银行", "600002": "银行"}
    rg._SECTOR_CACHE_AT = 1e18   # 永不过期
    out2 = engine.on_signals("p3", [_sig("600003")], cfg=cfg2)
    assert int(out2["bought"]) == 0, f"行业上限应拦住第 3 只同行业: {out2}"
    print("      行业上限拦买生效（SECTOR_CAP）")

    # --- 组合热度：预算极小 → 第一只就被拦 ---
    _clean_db()
    _setup()
    _seed_daily_data([10.0] * 20, highs=[10.2] * 20, lows=[9.8] * 20)
    rg._SECTOR_CACHE = {}
    cfg3 = _cfg(portfolio_risk_pct=0.001, max_per_sector=0)
    out3 = engine.on_signals("p3", [_sig("600000")], cfg=cfg3)
    assert int(out3["bought"]) == 0, f"组意热度应拦住买入: {out3}"
    print("      组合热度拦买生效（HEAT_FULL）")


def l14_atr_buy_integration():
    """完整买入链：ATR 宽度 → 风险预算股数 → 出场阶梯全部落库。"""
    from core.paper_trading import engine, store

    _clean_db()
    _setup()
    # ATR = 0.4（high 10.2 / low 9.8）→ 宽度 1.2×0.04 = 4.8% → 封顶 4.5%
    _seed_daily_data([10.0] * 25, highs=[10.2] * 25, lows=[9.8] * 25)
    cfg = _cfg(portfolio_risk_pct=100.0, max_per_sector=0, fixed_amount_per_position=50000.0)
    out = engine.on_signals("p3", [{
        "代码": "600000", "名称": "测试股", "现价": "10.00", "综合分": 80.0,
        "战法": "P3-01·测试战法", "pool_tier": "main", "执行层级": "A",
        "建议仓位": "主仓候选: 20%-30%（分批）",
    }], cfg=cfg)
    assert int(out["bought"]) == 1, out
    pos = _pos()
    assert pos["exit_mode"] == "atr", pos["exit_mode"]
    _close(pos["stop_width_pct"], 0.045, 0.001, "宽度应封顶 4.5%")
    assert bool(pos["stop_capped"]) is True
    _close(pos["stop_loss_price"], 9.55, 0.011, "止损应 = 10×(1−4.5%)")
    _close(pos["leg1_price"], 10.36, 0.02, "第一腿 = 10×(1+0.8×4.5%)")
    _close(pos["leg2_price"], 10.68, 0.02, "第二腿 = 10×(1+1.5×4.5%)")
    assert int(pos["leg1_done"]) == 0 and int(pos["leg2_done"]) == 0
    # 风险预算：0.6% × 100万 = 6000 / (10×0.045) = 13333 股；槽位 5 万 → 5000 股；上限 10% → 10000 股
    # → 取最小 = 5000 股（槽位约束）
    assert int(pos["shares"]) == 5000, pos["shares"]
    _close(float(pos["risk_amount"]), 0.045 * 10.0 * 5000, tol=1.0, msg="在险金额")
    # 分批腿
    assert int(pos["leg1_shares"]) == 1600 and int(pos["leg2_shares"]) == 1600, (
        pos["leg1_shares"], pos["leg2_shares"])
    assert int(pos["shares"]) - int(pos["leg1_shares"]) - int(pos["leg2_shares"]) == 1800
    print(
        f"      买入链：宽度 {pos['stop_width_pct']*100:.2f}% (capped={pos['stop_capped']}), "
        f"股数 {pos['shares']}, 在险 ¥{pos['risk_amount']:.0f}, 腿 {pos['leg1_shares']}/{pos['leg2_shares']}"
    )


def l15_atr_unavailable_blocks_buy():
    """历史 K 线不足 → 拒绝建仓（fail-closed，不猜宽度）。"""
    from core.paper_trading import engine, store

    _clean_db()
    _setup()
    _seed_daily_data([10.0] * 5, highs=[10.2] * 5, lows=[9.8] * 5)   # 只有 5 根
    cfg = _cfg(portfolio_risk_pct=100.0, max_per_sector=0)
    out = engine.on_signals("p3", [{
        "代码": "600000", "名称": "测试股", "现价": "10.00", "综合分": 80.0,
        "战法": "P3-01·测试战法", "pool_tier": "main", "执行层级": "A",
        "建议仓位": "主仓候选: 20%-30%（分批）",
    }], cfg=cfg)
    assert int(out["bought"]) == 0, f"历史不足时不得建仓: {out}"
    pos = store.write_transaction(lambda con: store.count_positions(con))()
    assert pos == 0
    print("      历史 K 线不足 → 拒绝建仓（ATR_WIDTH_UNAVAILABLE）")


def l16_atr_fallback_action():
    """ATR 不可得时：skip 不买 / legacy_fixed 兜底且标记 atr_fallback 口径。"""
    from core.paper_trading import engine, store

    def _sig(code="600000"):
        return {
            "代码": code, "名称": "测试股", "现价": "10.00", "综合分": 80.0,
            "战法": "P3-01·测试战法", "pool_tier": "main", "执行层级": "A",
            "建议仓位": "主仓候选: 20%-30%（分批）",
        }

    # skip（默认）：历史不足 → 不建仓
    _clean_db()
    _setup()
    _seed_daily_data([10.0] * 5, highs=[10.2] * 5, lows=[9.8] * 5)
    cfg = _cfg(portfolio_risk_pct=100.0, max_per_sector=0, atr_unavailable_action="skip")
    out = engine.on_signals("p3", [_sig()], cfg=cfg)
    assert int(out["bought"]) == 0, out
    assert store.write_transaction(lambda con: store.count_positions(con))() == 0

    # legacy_fixed：同样条件下兜底建仓，且必须标记 exit_mode=atr_fallback
    _clean_db()
    _setup()
    _seed_daily_data([10.0] * 5, highs=[10.2] * 5, lows=[9.8] * 5)
    cfg2 = _cfg(portfolio_risk_pct=100.0, max_per_sector=0, atr_unavailable_action="legacy_fixed")
    out2 = engine.on_signals("p3", [_sig()], cfg=cfg2)
    assert int(out2["bought"]) == 1, out2
    pos = _pos()
    assert pos["exit_mode"] == "atr_fallback", pos["exit_mode"]
    # 兜底仓位走旧固定止损：-3% → 9.70
    _close(pos["stop_loss_price"], 9.70, 0.011, "兜底止损应为 -3%")
    assert pos["stop_width_pct"] is None or float(pos["stop_width_pct"] or 0) == 0.0, pos["stop_width_pct"]
    # 并且这个仓位在卖出时走 legacy 分支（不会因 leg1_price 为空而误判）
    _tick({"600000": {"price": 10.40, "high": 10.5, "low": 10.3, "pre_close": 10.0}}, cfg2)
    pos2 = _pos()
    assert pos2 is not None and int(pos2["shares"]) == int(pos["shares"]), "兜底仓位不得按 ATR 腿部分卖出"
    print("      skip 不建仓 / legacy_fixed 兜底并标记 atr_fallback（口径不混账）")


def l17_backtest_matches_engine():
    """回测 ATR 分支与引擎同规则：同一个仓位在两边应给出同方向、同原因族的结论。

    【为什么必须有这条】「测的和跑的不是一套规则」是本项目被反复踩的坑。
    引擎切到 ATR 阶梯后，若回测仍按 -3%/+6% 算，诚实报告、战法榜、go_live 门禁
    会集体按旧规则的结论做决策 —— 这是最危险的静默失真。
    """
    from core.stop_rule_backtest import StopRuleConfig, simulate_one

    # 造 30 根历史（ATR≈0.4 → 宽度 4.8% → 封顶 4.5%）+ 买入日 + 之后走势
    bars = []
    base = datetime(2026, 10, 1)
    for i in range(30):
        bars.append({"trade_date": (base + timedelta(days=i)).strftime("%Y%m%d"),
                     "open": 10.0, "high": 10.2, "low": 9.8, "close": 10.0})
    sig_day = (base + timedelta(days=30)).strftime("%Y%m%d")
    bars.append({"trade_date": sig_day, "open": 10.0, "high": 10.2, "low": 9.8, "close": 10.0})
    # 买入日（次日开 10.0）
    d1 = (base + timedelta(days=31)).strftime("%Y%m%d")
    bars.append({"trade_date": d1, "open": 10.0, "high": 10.1, "low": 9.9, "close": 10.0})
    # +0.8R = 10.36（宽度 4.5%）→ 冲高触及
    d2 = (base + timedelta(days=32)).strftime("%Y%m%d")
    bars.append({"trade_date": d2, "open": 10.1, "high": 10.40, "low": 10.0, "close": 10.3})
    # +1.5R = 10.67 → 触及
    d3 = (base + timedelta(days=33)).strftime("%Y%m%d")
    bars.append({"trade_date": d3, "open": 10.35, "high": 10.70, "low": 10.3, "close": 10.65})
    # 回落到移动止盈线 → 余仓清仓
    d4 = (base + timedelta(days=34)).strftime("%Y%m%d")
    bars.append({"trade_date": d4, "open": 10.5, "high": 10.55, "low": 10.1, "close": 10.15})

    cfg = StopRuleConfig(exit_mode="atr", slippage_pct=0.0, atr_k_stop=1.2,
                         stop_cap_ratio=0.045, time_stop_days=3)
    tr = simulate_one({"ts_code": "600000.SH", "strategy_ids": ["P3-01"],
                       "signal_date": sig_day}, bars, cfg)
    assert tr.status == "ok", (tr.status, tr.exit_reason)
    assert tr.entry_price == 10.0, tr.entry_price
    # 分批出场 → 净收益应为正（三腿都高于成本 10.0）
    assert tr.net_pnl_pct > 0, ("ATR 分批应盈利", tr.net_pnl_pct, tr.exit_reason)
    assert tr.exit_reason not in ("STOP_LOSS", "ATR_UNAVAILABLE"), tr.exit_reason
    # 与 exit_rules_v3 计划一致：宽度应封顶 4.5%
    from core.paper_trading import exit_rules_v3 as x3

    plan = x3.plan_entry(entry_price=10.0, shares=1000, atr_abs=0.4,
                         structural_dist_pct=0.0, stop_cap_ratio=0.045)
    _close(plan.width_pct, 0.045, 1e-9, "回测与引擎宽度必须一致")

    # 反面：legacy 口径下同一根 K 线只有 +6%（10.60）会触止盈 → 出场原因不同
    cfg_l = StopRuleConfig(exit_mode="legacy", take_profit_pct=6.0, stop_loss_pct=-3.0,
                           slippage_pct=0.0, max_hold_days=0)
    tr_l = simulate_one({"ts_code": "600000.SH", "strategy_ids": ["P3-01"],
                         "signal_date": sig_day}, bars, cfg_l)
    assert tr_l.status == "ok", tr_l.status
    assert tr_l.exit_reason == "TAKE_PROFIT", ("legacy 应走固定止盈", tr_l.exit_reason)
    print(f"      回测 ATR 分支：净收益 {tr.net_pnl_pct:+.2f}% 腿={tr.exit_reason}；"
          f"legacy 分支：{tr_l.net_pnl_pct:+.2f}% 原因={tr_l.exit_reason}（两套口径已隔离）")


def main():
    print(f"[setup] 隔离 DuckDB: {TMP}")
    _setup()
    cases = [
        ("L1  ATR 宽度与封顶", l1_atr_width_and_cap),
        ("L2  风险预算股数", l2_risk_budget_inverse),
        ("L3  分批取整", l3_partial_rounding),
        ("L4  第一腿+保本上移", l4_leg1_and_breakeven_move),
        ("L5  第二腿", l5_leg2),
        ("L6  移动止盈", l6_trailing_stop),
        ("L7  保本线保护", l7_breakeven_protection),
        ("L8  时间止损", l8_time_stop),
        ("L9  硬止损/跳空", l9_hard_stop_and_gap),
        ("L10 分腿对账恒等式", l10_leg_pnl_reconciliation),
        ("L11 T+1 锁定", l11_t_plus_1),
        ("L12 新老口径隔离", l12_mode_isolation),
        ("L13 组合闸门", l13_portfolio_gates),
        ("L14 买入链集成", l14_atr_buy_integration),
        ("L15 宽度不可得则不买", l15_atr_unavailable_blocks_buy),
        ("L16 ATR 兜底开关", l16_atr_fallback_action),
        ("L17 回测与引擎同规则", l17_backtest_matches_engine),
    ]
    print("\n=== 出场阶梯 v3 回归 ===\n")
    for name, fn in cases:
        _run(name, fn)
    npass = sum(1 for _, s, _ in RESULTS if s == "PASS")
    nfail = len(RESULTS) - npass
    print("\n" + "-" * 60)
    print(f"合计: {npass} 通过 / {nfail} 失败 / 共 {len(RESULTS)}")
    for name, st, msg in RESULTS:
        if st != "PASS":
            print(f"  {st}: {name} -> {msg}")
    return 0 if nfail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
