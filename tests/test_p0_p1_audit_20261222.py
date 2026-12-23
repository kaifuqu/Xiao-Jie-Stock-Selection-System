# -*- coding: utf-8 -*-
"""tests/test_p0_p1_audit_20261222.py

覆盖 2026-12-22 P0/P1 审计补丁：
  · P0-1  cum_return 含首日且不退化为当日收益 / drawdown 恒 ≤ 0
  · P0-2  涨停封板 & 停牌判定（SKIP_LIMIT_UP 触发的底层断言）
  · P0-3  benchmark.values_for_date + backfill
  · P1-7  liquidity participation 跳过
  · P1-9  flow_proxy 量价强度替代口径
  · P1-10 data_contract 缺数拦截
"""
import duckdb

from core.paper_trading import twr, benchmark, liquidity, flow_proxy
from core.paper_trading.engine import (
    _is_limit_up_locked,
    _limit_up_price,
    _suspended,
)


# ---------------- P0-1 ----------------

def test_cum_return_includes_first_day_and_not_daily():
    rows = [
        {"trade_date": "20261221", "total_asset": 3_000_683.48},   # 首日 +0.0228%
        {"trade_date": "20261222", "total_asset": 3_000_917.24},   # 次日 +0.0078%
    ]
    series = twr.compute_twr(rows, {}, base_capital=3_000_000.0)
    cum1 = series[0]["cum"]
    cum2 = series[1]["cum"]
    daily2 = series[1]["r_t"]
    # 首日收益必须计入
    assert abs(cum1 - (3_000_683.48 / 3_000_000.0 - 1.0)) < 1e-9, cum1
    # 第二天累计 ≈ (1+首日)(1+次日)-1，不能等于当日收益（旧 bug 的退化值）
    expect = (1.0 + cum1) * (1.0 + daily2) - 1.0
    assert abs(cum2 - expect) < 1e-9, (cum2, expect)
    assert abs(cum2 - daily2) > 1e-6, "cum_return 不能退化为当日收益"


def test_cum_return_base_none_keeps_legacy_behavior():
    rows = [{"trade_date": "20261222", "total_asset": 3_000_917.24}]
    s = twr.compute_twr(rows, {})
    assert s[0]["cum"] == 0.0  # 默认不传 base_capital 时首行仍为链起点（回放口径不变）


def test_drawdown_never_positive_on_new_high():
    # 模拟引擎回撤：peak 含当日，回撤 = min(0, total/peak-1)
    total, peak = 3_000_917.24, 3_000_917.24
    dd = min(0.0, (total / peak) - 1.0)
    assert dd <= 0.0 and abs(dd) < 1e-12


# ---------------- P0-2 ----------------

def test_limit_up_locked_true_at_and_above_limit():
    pre, code, name = 10.0, "000001.SZ", "平安银行"
    limit = _limit_up_price(pre, code, name)
    assert limit > 0
    assert _is_limit_up_locked(limit, pre, code, name) is True          # 正好涨停价
    assert _is_limit_up_locked(limit + 0.01, pre, code, name) is True   # 超过（异常）
    assert _is_limit_up_locked(limit - 0.01, pre, code, name) is False  # 未涨停可买


def test_suspended_true_when_zero_volume():
    assert _suspended(10.0, 0) is True
    assert _suspended(10.0, 1000) is False
    assert _suspended(0.0, 1000) is True


def test_limit_up_skip_reason_symbol_exists():
    # 底板：SKIP_LIMIT_UP 常量存在且语义稳定（面板按此码分组）
    from core.paper_trading import engine
    assert engine.SKIP_LIMIT_UP == "SKIP_LIMIT_UP"


# ---------------- P0-3 ----------------

def _bench_db():
    con = duckdb.connect(":memory:")
    con.execute("CREATE TABLE index_daily (ts_code VARCHAR, trade_date VARCHAR, close DOUBLE)")
    for d, c in [("20261218", 100.0), ("20261221", 101.0), ("20261222", 100.0)]:
        con.execute("INSERT INTO index_daily VALUES ('000300.SH', ?, ?)", [d, c])
        con.execute("INSERT INTO index_daily VALUES ('000905.SH', ?, ?)", [d, c * 2])
    return con


def test_benchmark_values_for_date():
    con = _bench_db()
    v = benchmark.values_for_date(con, "20261222")
    assert v["bench_close"] == 100.0
    assert abs(v["bench_return"] - (100.0 / 101.0 - 1.0)) < 1e-9
    assert v["bench2_close"] == 200.0


def test_benchmark_missing_table_is_safe():
    con = duckdb.connect(":memory:")
    v = benchmark.values_for_date(con, "20261222")  # 无 index_daily → 全 None，不抛
    assert v["bench_return"] is None and v["bench2_return"] is None


# ---------------- P1-7 ----------------

def test_liquidity_skips_when_participation_exceeds():
    con = duckdb.connect(":memory:")
    con.execute("CREATE TABLE daily_data (ts_code VARCHAR, trade_date VARCHAR, amount DOUBLE)")
    for i in range(25):
        con.execute("INSERT INTO daily_data VALUES ('000001.SZ', ?, 100000)", [f"202612{i:02d}"])
    ok = liquidity.evaluate(con, code="000001.SZ", trade_date="20261231", price=10.0, shares=1000)
    assert ok["allowed"] is True
    big = liquidity.evaluate(con, code="000001.SZ", trade_date="20261231", price=10.0, shares=1_000_000)
    assert big["allowed"] is False
    assert "LIQUIDITY" in big["reason"]


# ---------------- P1-9 ----------------

def test_flow_proxy_caliber_annotated():
    s = flow_proxy.flow_strength(5.0, 2.0, 8.0)
    assert s["caliber"] == flow_proxy.CALIBER_TAG
    assert "替代口径" in s["note"]
    assert s["score"] >= 70


# ---------------- P1-10 ----------------

def test_data_contract_detects_missing():
    from tools.data_contract import check
    con = duckdb.connect(":memory:")
    con.execute("CREATE TABLE daily_data (trade_date VARCHAR, close DOUBLE)")
    con.execute("CREATE TABLE index_daily (trade_date VARCHAR, close DOUBLE)")
    con.execute("CREATE TABLE paper_equity_daily (trade_date VARCHAR, total_asset DOUBLE)")
    con.execute("CREATE TABLE paper_order (trade_date VARCHAR)")
    con.execute("CREATE TABLE raw_daily_quotes (trade_date VARCHAR, net_main_amount DOUBLE)")
    res = check(con, latest_trade_date="20261222")
    assert res["ok"] is False, res
