# -*- coding: utf-8 -*-
"""
core/paper_trading/schema.py — 模拟盘 DuckDB 表结构

【四张表】
  paper_account      单例账户（资金、状态、实验进度）
  paper_position     当前持仓（只存未平仓）
  paper_order        不可变流水账（只 append，用于审计与对账）
  paper_equity_daily 每日一行收盘净值

【设计约束】
  · 与主库同库（quant_data.duckdb），沿用 data.db_core 的单写者连接。
  · paper_order.client_order_id 建唯一索引 → 幂等兜底。
  · 建表幂等（IF NOT EXISTS），可在 daemon 启动时安全重复执行。
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

_log = logging.getLogger(__name__)

ACCOUNT_ID = "PAPER_MAIN"

TABLE_ACCOUNT = "paper_account"
TABLE_POSITION = "paper_position"
TABLE_ORDER = "paper_order"
TABLE_EQUITY = "paper_equity_daily"
# 【V36 P2+P5 接入】P5 盘后行的「次日待执行队列」：
# P5 在收盘后才出信号，按收盘价当日成交存在前视偏差；
# 因此 P5 行先入队，次日 P2 集合竞价行到达时按集合竞价价（≈开盘价）近似成交。
TABLE_PENDING_SIGNAL = "paper_pending_signal"
# 【2026-11-19 审计补丁B·B1】资金事件账（TWR 的唯一 flow 来源）：
# 口径钉死 —— 买入/卖出不是 flow（资金在现金与持仓间转移，NAV 不变）；
# flow 只有外部注资/撤资（INJECT / WITHDRAW）。主键 (event_date, event_type, amount) 防重放。
TABLE_CAPITAL_EVENT = "paper_capital_event"
TABLE_SLEEVE = "paper_sleeve_attribution"

ALL_TABLES = (
    TABLE_ACCOUNT, TABLE_POSITION, TABLE_ORDER, TABLE_EQUITY,
    TABLE_PENDING_SIGNAL, TABLE_CAPITAL_EVENT, TABLE_SLEEVE,
)

_DDL_ACCOUNT = f"""
CREATE TABLE IF NOT EXISTS {TABLE_ACCOUNT} (
    account_id VARCHAR PRIMARY KEY,
    initial_capital DOUBLE,
    cash DOUBLE,
    status VARCHAR,
    start_date VARCHAR,
    start_cash DOUBLE,
    trading_day_index INTEGER,
    last_equity_date VARCHAR,
    created_at TIMESTAMP,
    updated_at TIMESTAMP
)
"""

_DDL_POSITION = f"""
CREATE TABLE IF NOT EXISTS {TABLE_POSITION} (
    account_id VARCHAR,
    code VARCHAR,
    name VARCHAR,
    pool VARCHAR,
    strategy_ids VARCHAR,
    strategy_names VARCHAR,
    signal_score DOUBLE,
    buy_date VARCHAR,
    buy_time VARCHAR,
    entry_phase VARCHAR,             -- before_1100 / regular_1100_1430 / priority_1430_1457
    buy_price_raw DOUBLE,
    buy_price_exec DOUBLE,
    shares INTEGER,
    buy_amount DOUBLE,
    buy_commission DOUBLE,
    buy_stamp_tax DOUBLE,
    buy_transfer_fee DOUBLE,
    net_cost DOUBLE,
    stop_loss_price DOUBLE,
    take_profit_price DOUBLE,
    last_price DOUBLE,
    price_ts VARCHAR,
    unrealized_pnl DOUBLE,
    unrealized_pnl_pct DOUBLE,
    entry_signal_json VARCHAR,
    -- 【P0 修复 2026-11-13】仓位口径标签：fixed_amount:50000 / pct:20 等。
    -- 背景：2026-11-04 从「总资产20%」切到「固定5万/只」时，存量 3 笔仓位
    -- 仍是 19.7 万/只却与 5 万的仓位混在同一份归因里算收益，
    -- 一笔大仓位的金额收益会把整体结论带偏（口径漂移）。
    sizing_scheme VARCHAR,
    -- 【2026-11-19 审计修复】持仓期内的日内最高/最低价（用报价的 high/low 逐拍追踪）。
    -- 用途：MFE/MAE 统计（区分「买点烂」还是「卖点烂」），也是「止盈按日内触及即成交」
    -- 的执行语义修正的数据基础（30 秒采样看不见瞬时冲高，但 high 看得见）。
    max_price_since_buy DOUBLE,
    min_price_since_buy DOUBLE,
    -- 【2026-11-19 审计补丁A】规则版本戳：每次改规则 +1，归因按版本出表、不跨版本合并。
    -- 历史行（NULL）= 版本化之前的混账期，报表需单独标注不可与版本行合并。
    rule_version VARCHAR,
    -- ==================== 【2026-11-27 出场阶梯 v3 · 可执行】====================
    -- 为什么要落这些列：分批出场的状态必须持久化，否则每拍重启/每帧无法知道
    -- 「第一腿卖过没有、止损是否已移到成本」，会把同一腿卖两次 —— 那是真实的资金错误。
    exit_mode VARCHAR,              -- legacy | atr（建仓时的口径，归因不跨口径合并）
    stop_width_pct DOUBLE,          -- 止损宽度 W（0.024 = 2.4%），R 倍数换算的分母
    atr_abs DOUBLE,                 -- 买入日之前的 ATR14 绝对价（移动止盈用）
    atr_pct DOUBLE,                 -- ATR14 相对入场价的比例
    raw_width_pct DOUBLE,           -- 未封顶前的宽度（诊断：结构位是否有约束）
    stop_capped BOOLEAN,            -- 宽度撞上上限（封顶止损 ≠ 结构止损）
    leg1_price DOUBLE,              -- +0.8R 触发价
    leg2_price DOUBLE,              -- +1.5R 触发价
    leg1_shares INTEGER,            -- 第一腿应卖股数
    leg2_shares INTEGER,            -- 第二腿应卖股数
    breakeven_price DOUBLE,         -- 含费成本（leg1 成交后的止损目标）
    leg1_done BOOLEAN,              -- 第一腿已成交
    leg2_done BOOLEAN,              -- 第二腿已成交
    peak_price_since_buy DOUBLE,    -- 买入后最高价（移动止盈的高点口径）
    -- 组合风控归因：建仓当时的行业与市场环境（事后二维归因的分组键）
    sector VARCHAR,
    regime_primary VARCHAR,
    regime_sentiment VARCHAR,
    -- 单笔在险金额（股数 × 宽度 × 价格）：组合热度合计不能超预算
    risk_amount DOUBLE,
    -- 【2026-11-27】Trade 级唯一键（代码|买入日）；SELL 各腿继承此键，
    -- 归因按它把分批腿聚回"一笔交易"（否则 1 笔 = 3 个样本，胜率全错）。
    position_key VARCHAR,
    created_at TIMESTAMP,
    updated_at TIMESTAMP,
    PRIMARY KEY (account_id, code)
)
"""

_DDL_ORDER = f"""
CREATE TABLE IF NOT EXISTS {TABLE_ORDER} (
    order_id VARCHAR,
    client_order_id VARCHAR,
    account_id VARCHAR,
    side VARCHAR,
    order_ts VARCHAR,
    entry_phase VARCHAR,             -- 建仓时段（卖出流水原样继承，供时段归因）
    trade_date VARCHAR,
    pool VARCHAR,
    code VARCHAR,
    name VARCHAR,
    strategy_ids VARCHAR,
    strategy_names VARCHAR,
    signal_score DOUBLE,
    exec_price DOUBLE,
    shares INTEGER,
    gross_amount DOUBLE,
    commission DOUBLE,
    stamp_tax DOUBLE,
    transfer_fee DOUBLE,
    total_fee DOUBLE,
    cash_delta DOUBLE,
    buy_price_raw DOUBLE,
    pnl DOUBLE,
    pnl_pct DOUBLE,
    holding_days INTEGER,
    exit_reason VARCHAR,
    skip_reason VARCHAR,
    note VARCHAR,
    -- 【P0 修复 2026-11-13】沿用建仓时的仓位口径，平仓流水也能按口径分组归因
    sizing_scheme VARCHAR,
    -- 【2026-11-19 审计补丁A】MFE/MAE（持有期内最大有利/最大不利偏移，相对买入价）
    mfe_pct DOUBLE,
    mae_pct DOUBLE,
    -- 【2026-11-19 审计补丁A】同一采样窗内止盈线与止损线都被触及时置 TRUE。
    -- 语义：按保守口径记止损出场；此标记用于事后剥离"双触主导误差项"，
    -- 证明限价单语义修复的效果（否则改善会被双触偏差吃掉）。
    both_touched BOOLEAN,
    -- 【2026-11-19 审计补丁A】规则版本戳：每次改规则 +1，归因按版本出表、不跨版本合并。
    rule_version VARCHAR,
    -- ==================== 【2026-11-27 出场阶梯 v3】====================
    -- exit_leg：这笔成交属于哪条腿（STOP / LEG1 / LEG2 / TRAIL / BREAKEVEN / TIME / ...）。
    -- 归因必须按腿分桶：否则「+0.8R 卖 1/3」和「-1R 止损清仓」混在一个 TAKE_PROFIT/STOP_LOSS
    -- 标签里，永远看不出分批到底有没有用。
    exit_leg VARCHAR,
    exit_mode VARCHAR,              -- legacy | atr
    r_multiple DOUBLE,              -- 收益折算成 R 倍数（跨波动可比的唯一口径）
    peak_price DOUBLE,              -- 离场时记录的买入后最高价（算 MFE 捕获率）
    mfe_capture_ratio DOUBLE,       -- 已实现收益 / 最大浮盈（卖点质量）
    sector VARCHAR,                 -- 建仓时行业（二维归因分组键）
    regime_primary VARCHAR,         -- 建仓时大盘主状态
    regime_sentiment VARCHAR,       -- 建仓时情绪状态
    -- ==================== 【2026-11-27】Trade 级唯一键 ====================
    -- ATR 阶梯下一个仓位会产出 3 条 SELL（LEG1/LEG2/TRAIL）。若按 SELL 行统计，
    -- 样本量被放大 3 倍、且把「+0.8R 卖 1/3」当成一笔完整交易 —— 胜率与期望全错。
    -- position_key = 代码|买入日 在建仓时写入，SELL 各腿原样继承；
    -- 归因按它聚合回「一笔交易」，这是 Trade 级统计的唯一入口。
    position_key VARCHAR,
    created_at TIMESTAMP,
    PRIMARY KEY (order_id)
)
"""

_DDL_EQUITY = f"""
CREATE TABLE IF NOT EXISTS {TABLE_EQUITY} (
    account_id VARCHAR,
    trade_date VARCHAR,
    cash DOUBLE,
    market_value DOUBLE,
    total_asset DOUBLE,
    daily_pnl DOUBLE,
    daily_pnl_pct DOUBLE,
    cum_pnl DOUBLE,
    cum_return DOUBLE,
    drawdown_pct DOUBLE,
    position_count INTEGER,
    trade_count INTEGER,
    total_fee DOUBLE,
    -- 【2026-11-19 审计补丁A】规则版本戳 + 该版本 cohort 起始日（报表按版本切分，不跨版合并）
    rule_version VARCHAR,
    cohort_start VARCHAR,
    -- 【2026-11-27】资金利用率与组合热度：
    --   cash_pct  = 现金 / 总资产（长期 >60% 说明策略"空转"，期望值再高也赚不到钱）
    --   risk_heat_pct = Σ(每笔在险金额) / 总资产（组合热度，超过 portfolio_risk_pct 就是超载）
    -- 这两个数是「规则看起来赚钱但账户不赚钱」的最常见解释，必须每日落库。
    cash_pct DOUBLE,
    risk_heat_pct DOUBLE,
    exit_mode VARCHAR,
    -- 【2026-12-22 P0-3】基准对比：沪深300(bench) / 中证500(bench2)
    --   bench_return = 当日指数收益（小数）；excess_return = equity.daily_pnl_pct − bench_return
    bench_close DOUBLE,
    bench_return DOUBLE,
    excess_return DOUBLE,
    bench2_close DOUBLE,
    bench2_return DOUBLE,
    excess2_return DOUBLE,
    created_at TIMESTAMP,
    PRIMARY KEY (account_id, trade_date)
)
"""

_DDL_PENDING_SIGNAL = f"""
CREATE TABLE IF NOT EXISTS {TABLE_PENDING_SIGNAL} (
    pending_id VARCHAR PRIMARY KEY,
    account_id VARCHAR,
    signal_date VARCHAR,
    pool VARCHAR,
    code VARCHAR,
    name VARCHAR,
    price_raw DOUBLE,
    score DOUBLE,
    strategy_ids VARCHAR,
    strategy_names VARCHAR,
    is_obs BOOLEAN,
    status VARCHAR,
    created_ts VARCHAR,
    executed_trade_date VARCHAR,
    executed_price DOUBLE,
    drop_reason VARCHAR,
    updated_at TIMESTAMP
)
"""

_DDL_CAPITAL_EVENT = f"""
CREATE TABLE IF NOT EXISTS {TABLE_CAPITAL_EVENT} (
    event_date VARCHAR NOT NULL,
    event_type VARCHAR NOT NULL,
    amount DOUBLE NOT NULL,
    note VARCHAR,
    created_at TIMESTAMP,
    PRIMARY KEY (event_date, event_type, amount)
)
"""


_DDL_SLEEVE = f"""
CREATE TABLE IF NOT EXISTS {TABLE_SLEEVE} (
    trade_date VARCHAR,
    sleeve VARCHAR,
    n_trades INTEGER,
    realized_pnl DOUBLE,
    unrealized_pnl DOUBLE,
    gross_exposure DOUBLE,
    avg_cost DOUBLE,
    win_rate DOUBLE,
    avg_hold_days DOUBLE,
    updated_at VARCHAR,
    PRIMARY KEY (trade_date, sleeve)
)
"""


def ensure_paper_tables(con: Any, *, migrate: bool = False) -> None:
    """建五张表 + 幂等索引。DDL 幂等，可重复调用。

    migrate=True（仅在写连接上）时额外执行向后兼容的列迁移：
    老库的 paper_position / paper_order 没有 sizing_scheme 列，
    只读连接上执行 ALTER 会直接报错，故默认 False，由 store.write_transaction 传 True。
    """
    con.execute(_DDL_ACCOUNT)
    con.execute(_DDL_POSITION)
    con.execute(_DDL_ORDER)
    con.execute(_DDL_EQUITY)
    con.execute(_DDL_PENDING_SIGNAL)
    con.execute(_DDL_CAPITAL_EVENT)
    con.execute(_DDL_SLEEVE)
    if migrate:
        _migrate_columns(con)
    con.execute(
        f"CREATE UNIQUE INDEX IF NOT EXISTS idx_paper_order_client_id "
        f"ON {TABLE_ORDER}(client_order_id)"
    )
    con.execute(
        f"CREATE INDEX IF NOT EXISTS idx_paper_order_code_date "
        f"ON {TABLE_ORDER}(code, trade_date)"
    )
    con.execute(
        f"CREATE INDEX IF NOT EXISTS idx_paper_position_pool "
        f"ON {TABLE_POSITION}(pool)"
    )
    con.execute(
        f"CREATE INDEX IF NOT EXISTS idx_paper_pending_status "
        f"ON {TABLE_PENDING_SIGNAL}(status, signal_date)"
    )


def _migrate_columns(con: Any) -> None:
    """幂等列迁移（只在写连接上调用）。全部 IF NOT EXISTS，重复执行安全。"""
    for ddl in (
        f"ALTER TABLE {TABLE_POSITION} ADD COLUMN IF NOT EXISTS sizing_scheme VARCHAR",
        f"ALTER TABLE {TABLE_ORDER} ADD COLUMN IF NOT EXISTS sizing_scheme VARCHAR",
        # 【2026-11-19 审计修复】MFE/MAE 与持仓极值
        f"ALTER TABLE {TABLE_POSITION} ADD COLUMN IF NOT EXISTS max_price_since_buy DOUBLE",
        f"ALTER TABLE {TABLE_POSITION} ADD COLUMN IF NOT EXISTS min_price_since_buy DOUBLE",
        f"ALTER TABLE {TABLE_ORDER} ADD COLUMN IF NOT EXISTS mfe_pct DOUBLE",
        f"ALTER TABLE {TABLE_ORDER} ADD COLUMN IF NOT EXISTS mae_pct DOUBLE",
        # 【2026-11-19 审计补丁A】双触标记 + 规则版本戳（归因按版本切分）
        f"ALTER TABLE {TABLE_ORDER} ADD COLUMN IF NOT EXISTS both_touched BOOLEAN",
        f"ALTER TABLE {TABLE_ORDER} ADD COLUMN IF NOT EXISTS rule_version VARCHAR",
        f"ALTER TABLE {TABLE_POSITION} ADD COLUMN IF NOT EXISTS rule_version VARCHAR",
        f"ALTER TABLE {TABLE_EQUITY} ADD COLUMN IF NOT EXISTS rule_version VARCHAR",
        f"ALTER TABLE {TABLE_EQUITY} ADD COLUMN IF NOT EXISTS cohort_start VARCHAR",
        # 【2026-11-27 出场阶梯 v3】持仓侧：分批状态 + ATR 宽度 + 组合风控归因键
        f"ALTER TABLE {TABLE_POSITION} ADD COLUMN IF NOT EXISTS exit_mode VARCHAR",
        f"ALTER TABLE {TABLE_POSITION} ADD COLUMN IF NOT EXISTS stop_width_pct DOUBLE",
        f"ALTER TABLE {TABLE_POSITION} ADD COLUMN IF NOT EXISTS atr_abs DOUBLE",
        f"ALTER TABLE {TABLE_POSITION} ADD COLUMN IF NOT EXISTS atr_pct DOUBLE",
        f"ALTER TABLE {TABLE_POSITION} ADD COLUMN IF NOT EXISTS raw_width_pct DOUBLE",
        f"ALTER TABLE {TABLE_POSITION} ADD COLUMN IF NOT EXISTS stop_capped BOOLEAN",
        f"ALTER TABLE {TABLE_POSITION} ADD COLUMN IF NOT EXISTS leg1_price DOUBLE",
        f"ALTER TABLE {TABLE_POSITION} ADD COLUMN IF NOT EXISTS leg2_price DOUBLE",
        f"ALTER TABLE {TABLE_POSITION} ADD COLUMN IF NOT EXISTS leg1_shares INTEGER",
        f"ALTER TABLE {TABLE_POSITION} ADD COLUMN IF NOT EXISTS leg2_shares INTEGER",
        f"ALTER TABLE {TABLE_POSITION} ADD COLUMN IF NOT EXISTS breakeven_price DOUBLE",
        f"ALTER TABLE {TABLE_POSITION} ADD COLUMN IF NOT EXISTS leg1_done BOOLEAN",
        f"ALTER TABLE {TABLE_POSITION} ADD COLUMN IF NOT EXISTS leg2_done BOOLEAN",
        f"ALTER TABLE {TABLE_POSITION} ADD COLUMN IF NOT EXISTS peak_price_since_buy DOUBLE",
        f"ALTER TABLE {TABLE_POSITION} ADD COLUMN IF NOT EXISTS sector VARCHAR",
        f"ALTER TABLE {TABLE_POSITION} ADD COLUMN IF NOT EXISTS regime_primary VARCHAR",
        f"ALTER TABLE {TABLE_POSITION} ADD COLUMN IF NOT EXISTS regime_sentiment VARCHAR",
        f"ALTER TABLE {TABLE_POSITION} ADD COLUMN IF NOT EXISTS risk_amount DOUBLE",
        # 流水侧：按腿归因 + R 倍数 + MFE 捕获率 + 环境键
        f"ALTER TABLE {TABLE_ORDER} ADD COLUMN IF NOT EXISTS exit_leg VARCHAR",
        f"ALTER TABLE {TABLE_ORDER} ADD COLUMN IF NOT EXISTS exit_mode VARCHAR",
        f"ALTER TABLE {TABLE_ORDER} ADD COLUMN IF NOT EXISTS r_multiple DOUBLE",
        f"ALTER TABLE {TABLE_ORDER} ADD COLUMN IF NOT EXISTS peak_price DOUBLE",
        f"ALTER TABLE {TABLE_ORDER} ADD COLUMN IF NOT EXISTS mfe_capture_ratio DOUBLE",
        f"ALTER TABLE {TABLE_ORDER} ADD COLUMN IF NOT EXISTS sector VARCHAR",
        f"ALTER TABLE {TABLE_ORDER} ADD COLUMN IF NOT EXISTS regime_primary VARCHAR",
        f"ALTER TABLE {TABLE_ORDER} ADD COLUMN IF NOT EXISTS regime_sentiment VARCHAR",
        f"ALTER TABLE {TABLE_POSITION} ADD COLUMN IF NOT EXISTS position_key VARCHAR",
        f"ALTER TABLE {TABLE_POSITION} ADD COLUMN IF NOT EXISTS entry_phase VARCHAR",
        f"ALTER TABLE {TABLE_ORDER} ADD COLUMN IF NOT EXISTS entry_phase VARCHAR",
        f"ALTER TABLE {TABLE_ORDER} ADD COLUMN IF NOT EXISTS position_key VARCHAR",
        # 净值侧：资金利用率 + 组合热度
        f"ALTER TABLE {TABLE_EQUITY} ADD COLUMN IF NOT EXISTS cash_pct DOUBLE",
        f"ALTER TABLE {TABLE_EQUITY} ADD COLUMN IF NOT EXISTS risk_heat_pct DOUBLE",
        f"ALTER TABLE {TABLE_EQUITY} ADD COLUMN IF NOT EXISTS exit_mode VARCHAR",
        # 净值侧：基准对比（2026-12-22 P0-3）
        f"ALTER TABLE {TABLE_EQUITY} ADD COLUMN IF NOT EXISTS bench_close DOUBLE",
        f"ALTER TABLE {TABLE_EQUITY} ADD COLUMN IF NOT EXISTS bench_return DOUBLE",
        f"ALTER TABLE {TABLE_EQUITY} ADD COLUMN IF NOT EXISTS excess_return DOUBLE",
        f"ALTER TABLE {TABLE_EQUITY} ADD COLUMN IF NOT EXISTS bench2_close DOUBLE",
        f"ALTER TABLE {TABLE_EQUITY} ADD COLUMN IF NOT EXISTS bench2_return DOUBLE",
        f"ALTER TABLE {TABLE_EQUITY} ADD COLUMN IF NOT EXISTS excess2_return DOUBLE",
    ):
        try:
            con.execute(ddl)
        except Exception as e:  # noqa: BLE001
            _log.warning("[模拟盘] 列迁移跳过（%s）: %s", ddl.split("ADD COLUMN")[-1].strip(), e)


def _rows(con: Any, sql: str, params: Optional[List[Any]] = None) -> List[Dict[str, Any]]:
    """小工具：查询并转成 dict 列表（避免各模块重复写 cursor.description 解析）。"""
    cur = con.execute(sql, params or [])
    cols = [d[0] for d in (cur.description or [])]
    out: List[Dict[str, Any]] = []
    for r in cur.fetchall():
        out.append({c: r[i] for i, c in enumerate(cols)})
    return out


def _self_test() -> None:
    """内置自检：内存 DuckDB 建表 + 幂等二次执行 + 唯一索引拦截重复。"""
    import duckdb

    con = duckdb.connect(":memory:")
    ensure_paper_tables(con, migrate=True)
    ensure_paper_tables(con, migrate=True)
    names = {
        r[0]
        for r in con.execute("SELECT table_name FROM duckdb_tables()").fetchall()
    }
    missing = set(ALL_TABLES) - names
    assert not missing, f"缺表: {missing}"
    con.execute(
        f"INSERT INTO {TABLE_ORDER} "
        "(order_id, client_order_id, account_id, side, order_ts, trade_date, code, shares) "
        "VALUES ('o1','c1','PAPER_MAIN','BUY','2026-10-17 10:00:00','20261017','600000',100)"
    )
    try:
        con.execute(
            f"INSERT INTO {TABLE_ORDER} "
            "(order_id, client_order_id, account_id, side, order_ts, trade_date, code, shares) "
            "VALUES ('o2','c1','PAPER_MAIN','BUY','2026-10-17 10:00:00','20261017','600000',100)"
        )
        raise AssertionError("唯一索引未拦截重复 client_order_id")
    except duckdb.ConstraintException:
        pass
    row = _rows(con, f"SELECT order_id, side, code, shares FROM {TABLE_ORDER}")
    assert row and row[0]["order_id"] == "o1", row
    con.close()
    print("[schema] self-test OK | 5 tables + unique index verified")


if __name__ == "__main__":
    _self_test()


__all__ = [
    "ACCOUNT_ID",
    "ALL_TABLES",
    "TABLE_ACCOUNT",
    "TABLE_EQUITY",
    "TABLE_ORDER",
    "TABLE_POSITION",
    "TABLE_SLEEVE",
    "ensure_paper_tables",
]
