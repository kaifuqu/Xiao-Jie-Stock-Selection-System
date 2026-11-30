"""验证：老库（无新列）→ ensure_paper_tables(migrate=True) 幂等补列，新字段可写可读。"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import data.db_core._connection as conn

tmp = tempfile.mkdtemp(prefix='mig_test_')
conn.db_path = os.path.join(tmp, 'quant_data.duckdb')
conn._write_con = None
conn._read_con = None

import duckdb

# 1) 造「旧 schema」：只有 v1 的列（模拟线上 11-19 之前的库）
con = duckdb.connect(conn.db_path)
con.execute("""
CREATE TABLE paper_position (
  account_id VARCHAR, code VARCHAR, name VARCHAR, pool VARCHAR,
  strategy_ids VARCHAR, strategy_names VARCHAR, signal_score DOUBLE,
  buy_date VARCHAR, buy_time VARCHAR, buy_price_raw DOUBLE, buy_price_exec DOUBLE,
  shares INTEGER, buy_amount DOUBLE, buy_commission DOUBLE, buy_stamp_tax DOUBLE,
  buy_transfer_fee DOUBLE, net_cost DOUBLE, stop_loss_price DOUBLE,
  take_profit_price DOUBLE, last_price DOUBLE, price_ts VARCHAR,
  unrealized_pnl DOUBLE, unrealized_pnl_pct DOUBLE, entry_signal_json VARCHAR,
  created_at TIMESTAMP, updated_at TIMESTAMP, PRIMARY KEY (account_id, code))
""")
con.execute("""
CREATE TABLE paper_order (
  order_id VARCHAR, client_order_id VARCHAR, account_id VARCHAR, side VARCHAR,
  order_ts VARCHAR, trade_date VARCHAR, pool VARCHAR, code VARCHAR, name VARCHAR,
  strategy_ids VARCHAR, strategy_names VARCHAR, signal_score DOUBLE,
  exec_price DOUBLE, shares INTEGER, gross_amount DOUBLE, commission DOUBLE,
  stamp_tax DOUBLE, transfer_fee DOUBLE, total_fee DOUBLE, cash_delta DOUBLE,
  buy_price_raw DOUBLE, pnl DOUBLE, pnl_pct DOUBLE, holding_days INTEGER,
  exit_reason VARCHAR, skip_reason VARCHAR, note VARCHAR,
  created_at TIMESTAMP, PRIMARY KEY (order_id))
""")
con.execute("""
CREATE TABLE paper_equity_daily (
  account_id VARCHAR, trade_date VARCHAR, cash DOUBLE, market_value DOUBLE,
  total_asset DOUBLE, daily_pnl DOUBLE, daily_pnl_pct DOUBLE, cum_pnl DOUBLE,
  cum_return DOUBLE, drawdown_pct DOUBLE, position_count INTEGER,
  trade_count INTEGER, total_fee DOUBLE, created_at TIMESTAMP,
  PRIMARY KEY (account_id, trade_date))
""")
# 塞一条老持仓（行里没有新列）
con.execute(
    "INSERT INTO paper_position (account_id, code, name, shares, net_cost, "
    "buy_date, buy_time, buy_price_raw, buy_price_exec, last_price, stop_loss_price) "
    "VALUES ('PAPER_MAIN','600000','老仓',1000,10005.1,'20261101','10:00:00',10.0,10.0,10.2,9.7)"
)
con.close()

# 2) 迁移（两次，验证幂等）
from core.paper_trading import store  # noqa: E402

store.write_transaction(lambda c: None)()
store.write_transaction(lambda c: None)()

# 3) 校验：新列存在 / 老行可读 / 新行可写 / 老行新列默认 NULL
def _check(c):
    pos_cols = [r[0] for r in c.execute('DESCRIBE paper_position').fetchall()]
    ord_cols = [r[0] for r in c.execute('DESCRIBE paper_order').fetchall()]
    eq_cols = [r[0] for r in c.execute('DESCRIBE paper_equity_daily').fetchall()]

    want_pos = ['exit_mode', 'stop_width_pct', 'atr_abs', 'atr_pct', 'raw_width_pct',
                'stop_capped', 'leg1_price', 'leg2_price', 'leg1_shares', 'leg2_shares',
                'breakeven_price', 'leg1_done', 'leg2_done', 'peak_price_since_buy',
                'sector', 'regime_primary', 'regime_sentiment', 'risk_amount',
                'position_key', 'sizing_scheme', 'max_price_since_buy',
                'min_price_since_buy', 'rule_version']
    missing = [x for x in want_pos if x not in pos_cols]
    assert not missing, ('paper_position 缺列', missing)

    want_ord = ['exit_leg', 'exit_mode', 'r_multiple', 'peak_price', 'mfe_capture_ratio',
                'sector', 'regime_primary', 'regime_sentiment', 'position_key',
                'sizing_scheme', 'mfe_pct', 'mae_pct', 'both_touched', 'rule_version']
    missing = [x for x in want_ord if x not in ord_cols]
    assert not missing, ('paper_order 缺列', missing)

    want_eq = ['cash_pct', 'risk_heat_pct', 'exit_mode', 'rule_version', 'cohort_start']
    missing = [x for x in want_eq if x not in eq_cols]
    assert not missing, ('paper_equity_daily 缺列', missing)

    # 老行仍可读
    old = store.load_position(c, '600000')
    assert old and int(old['shares']) == 1000, old
    assert old['exit_mode'] is None, ('老行新列应为 NULL', old['exit_mode'])
    return pos_cols, ord_cols, eq_cols

cols = store.write_transaction(_check)()


# 4) 新口径行可写可读 + 分批状态更新
def _write(c):
    store.delete_position(c, '600000')
    store.insert_position(c, {
        'code': '000001', 'name': '新仓', 'pool': 'p3', 'shares': 1000,
        'net_cost': 10005.1, 'buy_date': '20261120', 'buy_time': '10:00:00',
        'buy_price_raw': 10.0, 'buy_price_exec': 10.0, 'last_price': 10.0,
        'stop_loss_price': 9.52, 'take_profit_price': 10.38,
        'exit_mode': 'atr', 'stop_width_pct': 0.048, 'atr_abs': 0.40, 'atr_pct': 0.04,
        'raw_width_pct': 0.048, 'stop_capped': False,
        'leg1_price': 10.38, 'leg2_price': 10.72, 'leg1_shares': 300, 'leg2_shares': 300,
        'breakeven_price': 10.05, 'leg1_done': False, 'leg2_done': False,
        'peak_price_since_buy': 10.0, 'sector': '银行',
        'regime_primary': '📈 趋势主升', 'regime_sentiment': '⚖️ 情绪平稳',
        'risk_amount': 480.0, 'position_key': '000001|20261120',
    })
    p = store.load_position(c, '000001')
    assert p['exit_mode'] == 'atr' and abs(p['stop_width_pct'] - 0.048) < 1e-9, p
    assert p['position_key'] == '000001|20261120', p['position_key']
    assert p['leg1_shares'] == 300 and p['leg2_shares'] == 300, p
    assert p['regime_primary'] == '📈 趋势主升', p['regime_primary']

    # 分批卖出：股数减、成本按比例释放、腿标记置位、止损上移
    store.apply_partial_exit(
        c, '000001', sold_shares=300, remaining_shares=700,
        cost_released=10005.1 / 3, new_stop_px=10.05,
        mark_leg1_done=True, last_price=10.4, price_ts='2026-11-21 10:00:00',
        peak_price=10.45,
    )
    p2 = store.load_position(c, '000001')
    assert int(p2['shares']) == 700, p2['shares']
    assert bool(p2['leg1_done']) is True and bool(p2['leg2_done']) is False, p2
    assert abs(float(p2['stop_loss_price']) - 10.05) < 1e-9, p2['stop_loss_price']
    assert abs(float(p2['net_cost']) - 10005.1 * 2 / 3) < 0.02, p2['net_cost']
    assert abs(float(p2['peak_price_since_buy']) - 10.45) < 1e-9, p2['peak_price_since_buy']
    # 剩余成本与剩余股数一致（成本释放口径正确）
    assert int(p2['shares']) == 700 and float(p2['net_cost']) > 0

    # 卖光 → 持仓行删除
    store.apply_partial_exit(
        c, '000001', sold_shares=700, remaining_shares=0,
        cost_released=float(p2['net_cost']),
    )
    assert store.load_position(c, '000001') is None
    return True


store.write_transaction(_write)()


# 5) 订单 + 净值新列可写可读
def _write2(c):
    store.insert_order(c, {
        'order_id': 'S1', 'client_order_id': 'c-s1', 'side': 'SELL',
        'order_ts': '2026-11-21 10:00:00', 'trade_date': '20261121',
        'code': '000001', 'shares': 300, 'exec_price': 10.38, 'pnl': 100.0,
        'pnl_pct': 0.037, 'exit_reason': 'TAKE_PROFIT_LEG1',
        'exit_leg': 'LEG1', 'exit_mode': 'atr', 'r_multiple': 0.77,
        'peak_price': 10.45, 'mfe_capture_ratio': 0.62,
        'sector': '银行', 'regime_primary': '📈 趋势主升',
        'regime_sentiment': '⚖️ 情绪平稳', 'position_key': '000001|20261120',
    })
    r = store._row(c, "SELECT exit_leg, r_multiple, mfe_capture_ratio, position_key "
                      "FROM paper_order WHERE order_id='S1'")
    assert r['exit_leg'] == 'LEG1' and abs(r['r_multiple'] - 0.77) < 1e-9, r
    assert r['position_key'] == '000001|20261120', r

    store.insert_or_update_equity(c, {
        'trade_date': '20261121', 'cash': 900000.0, 'market_value': 100000.0,
        'total_asset': 1000000.0, 'daily_pnl': 0.0, 'daily_pnl_pct': 0.0,
        'cum_pnl': 0.0, 'cum_return': 0.0, 'drawdown_pct': 0.0,
        'position_count': 1, 'trade_count': 1, 'total_fee': 5.0,
        'cash_pct': 90.0, 'risk_heat_pct': 2.4, 'exit_mode': 'atr',
    })
    e = store.latest_equity(c)
    assert abs(float(e['cash_pct']) - 90.0) < 1e-9, e['cash_pct']
    assert abs(float(e['risk_heat_pct']) - 2.4) < 1e-9, e['risk_heat_pct']
    assert e['exit_mode'] == 'atr', e['exit_mode']
    return True


store.write_transaction(_write2)()

print('[migration] OK | 旧库→新 schema 幂等迁移 / 老行可读 / 新列可写 / 分批状态与成本释放 / 订单+净值新列 全部验证通过')
print('[migration] paper_position 列数 =', len(cols[0]))
print('[migration] paper_order 列数    =', len(cols[1]))
print('[migration] paper_equity 列数   =', len(cols[2]))
