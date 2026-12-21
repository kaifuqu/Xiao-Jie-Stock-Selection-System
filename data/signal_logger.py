# -*- coding: utf-8 -*-
"""
小杰AI选股系统 Pro V27 — 信号日志记录器
================================================================================
【V27 新增·回测系统】每日推送时把 (ts_code, pool, score, strategies, push_price, push_time)
写入 signal_log 表，作为后续 T+N 收益回看 / 战法有效性评估的 ground truth。

【V29 schema 统一】signal_log 曾存在两套互不兼容的表结构：
  A) 旧写入器（core/scan/intraday_snapshots.save_signal_log，PK=(trade_date, ts_code)）
     列：trade_date / ts_code / name / pool / strategy / score / regime /
         score_breakdown / limit_times / forecast_type / created_at
  B) 本模块 DDL（PK=id），列以 log_date / pool_score / strategies 命名
  两套同时存在时，本模块的 INSERT ... SELECT * 全部报
  「Binder Error: Referenced column "log_date" not found」并静默返回 0，
  导致 P1/P2/P3/P4/P5 五档信号实际从未落库（core/p1_pool_relay 也一直读不到）。
  修复方式：ensure_schema() 在建表前做一次性归一化迁移，把旧结构升级为
  「A+B 兼容超集」，并把旧列映射为新列；写入一律走显式列名 INSERT + UPSERT，
  不再先 DELETE 整池。迁移只做加列/改名，不删除任何历史数据与历史列。

依赖：
- DuckDB (signal_log / signal_pnl / strategy_effectiveness 三张表)
- 各池 strat_*.run_all 调用前 push_signal(items, pool)

设计目标：
1. 不阻塞推送主链路（异常只记录日志，不抛错）。
2. upsert：同一 (log_date, ts_code, pool) 重复推送时覆盖（取最新一次推送状态）。
3. 兼容历史 data/legacy 推送记录回填（不在此模块范围内，由 build_signal_log_archive 处理）。
================================================================================
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone, timedelta
from typing import Any, Callable, Dict, List, Optional

import pandas as pd

logger = logging.getLogger(__name__)


_NON_TRADE_DAY_CACHE: Dict[str, str] = {}


# ==================== DuckDB pending-result 排空助手（V29.1 修复）====================
# 【根因】DuckDB 2.0.0 的同一连接上，若上一次 execute() 的结果集未被读完
#        （典型写法：execute(...).fetchone() 只取第一行），
#        后续对该连接调用 register()/unregister() 会抛：
#            Resource In Use Error: connection has an unfinished result from execute();
#            call complete() or abort(), or fetch until a fetch returns no rows...
#        该异常发生在 signal_strategy_ledger 写入链路上，
#        导致「signal_log 已落库但 ledger 写入静默失败」，战法账本缺行。
# 【修复】统一走 _fetch_one/_fetch_scalar：取完首行后把剩余结果集排空。
#        仅在 data/signal_logger.py 内部收口，不做全局 monkey patch。
def _drain_result(result) -> None:
    """排空 DuckDB pending result（fetchone 之后必须调用）。"""
    try:
        result.fetchall()
    except Exception:
        try:
            result.close()
        except Exception:
            pass


def _fetch_one(db_conn, sql: str, params=None):
    """执行查询并返回首行，同时排空剩余结果集（避免 unfinished result）。"""
    result = db_conn.execute(sql, params) if params is not None else db_conn.execute(sql)
    try:
        row = result.fetchone()
    finally:
        _drain_result(result)
    return row


def _fetch_scalar(db_conn, sql: str, params=None, default=None):
    """执行查询并返回首行首列数值，同时排空剩余结果集。"""
    row = _fetch_one(db_conn, sql, params)
    if not row:
        return default
    try:
        val = row[0]
    except Exception:
        return default
    return default if val is None else val


def _is_non_trading_day(yyyymmdd: str) -> str:
    """判断 YYYYMMDD 是否为非开市日。返回原因串；是交易日或日历不可用时返回空串。

    判定顺序（任一可用即采用，全程不抛异常）：
      1. 本地 dim_trade_calendar（daemon 晚间已同步 3 年 SSE 开市日历，离线可用）；
      2. Python weekday() 近似兜底（仅当 1 不可用时，周六/周日直接判定非开市日）。
    """
    key = str(yyyymmdd or "")[:8]
    if len(key) != 8 or not key.isdigit():
        return ""
    if key in _NON_TRADE_DAY_CACHE:
        return _NON_TRADE_DAY_CACHE[key]
    reason = ""
    try:
        from data.db_core import get_read_conn_singleton

        con = get_read_conn_singleton(max_wait_sec=5.0)
        if con is not None:
            row = _fetch_one(
                con,
                "SELECT is_open FROM dim_trade_calendar "
                "WHERE REPLACE(CAST(trade_date AS VARCHAR), '-', '') = ? LIMIT 1",
                [key],
            )
            if row is not None and bool(row[0]):
                _NON_TRADE_DAY_CACHE[key] = ""
                return ""
            if row is not None and not bool(row[0]):
                _NON_TRADE_DAY_CACHE[key] = "dim_trade_calendar is_open=False（休市/非交易日）"
                return _NON_TRADE_DAY_CACHE[key]
    except Exception:
        reason = ""
    if not reason:
        try:
            d = datetime.strptime(key, "%Y%m%d")
            if d.weekday() >= 5:
                reason = "周末（weekday=%d，dim_trade_calendar 不可用，按周末兜底）" % d.weekday()
        except Exception:
            reason = ""
    _NON_TRADE_DAY_CACHE[key] = reason
    return reason

BJ_TZ = timezone(timedelta(hours=8))


# ==================== V29 归一化 schema ====================
# 目标：signal_log 同时满足「新写入器」与「全部历史消费方」的字段需求。
#   - 新写入器（本模块）：log_date / pool_score / burst_score / strategies / push_time ...
#   - 历史消费方：
#       core/scan/pipeline.py       -> trade_date / score
#       core/strategies/strat_p4    -> trade_date / score / strategy
#       tools/db_inspector.py       -> trade_date
#       ui/display_labels.py        -> trade_date / strategy / score / created_at
#       core/p1_pool_relay.py       -> log_date / push_time
#   故 signal_log 采用「新旧并存的超集」，两套命名都保留且由写入器保证同值。
#   业务字段（原子战法 ID、数据质量标记、风控点位）为 V29 新增，不参与任何策略逻辑。
SIGNAL_LOG_DDL_V29 = """
CREATE TABLE IF NOT EXISTS signal_log (
    id                    BIGINT,
    signal_uid            VARCHAR,
    log_date              DATE,
    trade_date            VARCHAR,
    ts_code               VARCHAR NOT NULL,
    name                  VARCHAR,
    pool                  VARCHAR,
    strategy              VARCHAR,
    strategy_ids          VARCHAR,
    strategy_low_conf     BOOLEAN,
    strategies            VARCHAR,
    score                 DOUBLE,
    pool_score            DOUBLE,
    burst_score           DOUBLE,
    regime                VARCHAR,
    score_breakdown       VARCHAR,
    limit_times           VARCHAR,
    forecast_type         VARCHAR,
    push_time             TIMESTAMP,
    push_price            DOUBLE,
    pre_close             DOUBLE,
    rank_in_pool          INT,
    is_observation        BOOLEAN,
    pushed                BOOLEAN,
    entry_basis           VARCHAR,
    data_quality_flags    VARCHAR,
    exit_template         VARCHAR,
    suggested_position    VARCHAR,
    stop_loss_price       DOUBLE,
    stop_loss_pct         DOUBLE,
    take_profit_half_price DOUBLE,
    take_profit_full_price DOUBLE,
    max_hold_days         INT,
    remark                VARCHAR,
    red_card_blocked      VARCHAR,
    created_at            VARCHAR
);
"""

# 旧表 -> 新表 列映射（迁移时按需取值）
_LEGACY_TO_V29 = {
    "trade_date": "trade_date",
    "ts_code": "ts_code",
    "name": "name",
    "pool": "pool",
    "strategy": "strategy",
    "score": "score",
    "regime": "regime",
    "score_breakdown": "score_breakdown",
    "limit_times": "limit_times",
    "forecast_type": "forecast_type",
    "created_at": "created_at",
}

# V29 新增列（缺失则 ALTER ADD）
_V29_EXTRA_COLUMNS = [
    ("signal_uid", "VARCHAR"),
    ("log_date", "DATE"),
    ("id", "BIGINT"),
    ("strategy_ids", "VARCHAR"),
    ("strategy_low_conf", "BOOLEAN"),
    ("strategies", "VARCHAR"),
    ("pool_score", "DOUBLE"),
    ("burst_score", "DOUBLE"),
    ("push_time", "TIMESTAMP"),
    ("push_price", "DOUBLE"),
    ("pre_close", "DOUBLE"),
    ("rank_in_pool", "INT"),
    ("is_observation", "BOOLEAN"),
    ("pushed", "BOOLEAN"),
    ("entry_basis", "VARCHAR"),
    ("data_quality_flags", "VARCHAR"),
    ("exit_template", "VARCHAR"),
    ("suggested_position", "VARCHAR"),
    ("stop_loss_price", "DOUBLE"),
    ("stop_loss_pct", "DOUBLE"),
    ("take_profit_half_price", "DOUBLE"),
    ("take_profit_full_price", "DOUBLE"),
    ("max_hold_days", "INT"),
    ("remark", "VARCHAR"),
    # 【P0-1 2026-11-30】红牌命中标记。非空 = 该信号命中了 go_live_gate 红牌战法，
    # 允许落库（否则被红牌的战法永远不产生新样本、红牌表永久冻结），
    # 但归因/战法有效性统计可按此列剔除，交易层（入队/建仓）按此列拦截。
    ("red_card_blocked", "VARCHAR"),
]

# 归一化幂等标记（写入 signal_schema_meta 表，避免每次启动都探测列）
_SCHEMA_META_TABLE = "signal_schema_meta"


def _table_exists(db_conn, table: str) -> bool:
    try:
        row = _fetch_one(
            db_conn, "SELECT COUNT(*) FROM duckdb_tables() WHERE table_name = ?", [table]
        )
        return bool(row and int(row[0]) > 0)
    except Exception:
        return False


def _columns_of(db_conn, table: str):
    try:
        return [str(r[0]) for r in db_conn.execute(f'DESCRIBE "{table}"').fetchall()]
    except Exception:
        return []


def ensure_schema(db_conn) -> None:
    """
    幂等地把 signal_log / signal_pnl / strategy_effectiveness / signal_strategy_ledger
    归一化为 V29 结构。任意异常只记录日志，绝不抛出（调用点在推送主链路）。
    """
    try:
        db_conn.execute(SIGNAL_LOG_DDL_V29)
    except Exception as e:
        logger.warning("[signal_logger] signal_log 建表失败: %s", e)

    try:
        db_conn.execute(DDL_SIGNAL_PNL)
        db_conn.execute(DDL_STRATEGY_EFFECTIVENESS)
    except Exception as e:
        logger.warning("[signal_logger] pnl/effectiveness 建表失败: %s", e)

    try:
        db_conn.execute(DDL_SIGNAL_STRATEGY_LEDGER)
    except Exception as e:
        logger.warning("[signal_logger] ledger 建表失败: %s", e)

    try:
        for seq in (
            "CREATE SEQUENCE IF NOT EXISTS seq_signal_log START 1",
            "CREATE SEQUENCE IF NOT EXISTS seq_signal_pnl START 1",
            "CREATE SEQUENCE IF NOT EXISTS seq_strategy_effectiveness START 1",
            "CREATE SEQUENCE IF NOT EXISTS seq_signal_strategy_ledger START 1",
        ):
            db_conn.execute(seq)
    except Exception as e:
        logger.debug("[signal_logger] 序列创建失败（回退 max(id)+1）: %s", e)

    _migrate_signal_log(db_conn)


def _migrate_signal_log(db_conn) -> None:
    """
    旧表结构归一化：
      1) 缺 V29 新增列 → ALTER TABLE ADD COLUMN（逐列，失败即跳过该列）
      2) 历史旧行回填：新列从对应旧列取值（log_date<-trade_date 等）
    纯加列 + 回填，不 DROP 任何列/行。
    """
    if not _table_exists(db_conn, "signal_log"):
        return
    existing = set(_columns_of(db_conn, "signal_log"))
    if not existing:
        return

    for col, coltype in _V29_EXTRA_COLUMNS:
        if col in existing:
            continue
        try:
            db_conn.execute(f'ALTER TABLE signal_log ADD COLUMN "{col}" {coltype}')
            existing.add(col)
        except Exception as e:
            logger.debug("[signal_logger] ADD COLUMN %s 失败: %s", col, e)

    # 表若是「刚由 V29 DDL 新建」则没有主键，需补一条唯一索引，
    # 否则后续 ON CONFLICT (trade_date, pool, ts_code) 报
    # 「conflict target are not referenced by a UNIQUE/PRIMARY KEY CONSTRAINT or INDEX」。
    # 【顺序要点】这一步必须在主键重建之后执行：重建出来的新表自带主键，
    # 先建唯一索引反而会因为列值尚未回填（log_date 派生列无关，但 trade_date 已存在）
    # 而与后续 PK 冲突；放在之后则「IF NOT EXISTS」保证幂等且不干扰重建。
    try:
        db_conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS signal_log_uk_v29 "
            "ON signal_log (trade_date, pool, ts_code)"
        )
    except Exception as e:
        logger.debug("[signal_logger] 唯一索引创建失败: %s", e)

    # 旧表主键为 (trade_date, ts_code)：同一只票同一天被 P2/P3/P4/P5 多池命中时，
    # 第二条写入必然撞主键而整条回滚（跨池信号互相覆盖 / 丢失）。
    # 归一化目标主键为 (trade_date, pool, ts_code)，故先去掉旧主键再按新键重建。
    # 该重建只在检测到旧式单列/缺列主键时发生，纯加列、数据行数不变。
    try:
        _normalize_signal_log_pk(db_conn, existing)
    except Exception as e:
        logger.warning("[signal_logger] 主键归一化失败（保持旧主键）: %s", e)

    try:
        db_conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS signal_log_uk_v29 "
            "ON signal_log (trade_date, pool, ts_code)"
        )
    except Exception as e:
        logger.debug("[signal_logger] 唯一索引创建失败: %s", e)

    # 历史行回填（幂等：只填 IS NULL 的行）
    # 放在主键重建之后：主键重建会新建表并复制行，新表里新列必然全为 NULL，
    # 回填放在重建后执行才能覆盖到重建产生的新行。
    backfills = [
        # trade_date 历史上有两种写法：
        #   '20261012'（core/scan/intraday_snapshots 原写法）
        #   '2026-10-12'（data/db_core/_save.save_df_to_sql 会把 trade_date 规范化成带横线）
        # DuckDB 的 TRY_CAST('20261012' AS DATE) 返回 NULL，
        # 而 TRY_STRPTIME('2026-10-12','%Y%m%d') 同样返回 NULL，
        # 故三种口径并联取第一个非 NULL：原样 CAST → 去横线 CAST → strptime。
        ("log_date",
         "COALESCE("
         "TRY_CAST(NULLIF(TRIM(trade_date), '') AS DATE), "
         "TRY_CAST(REPLACE(NULLIF(TRIM(trade_date), ''), '-', '') AS DATE), "
         "TRY_STRPTIME(NULLIF(TRIM(trade_date), ''), '%Y%m%d')::DATE"
         ")"),
        ("pool_score", "score"),
        ("burst_score", "score"),
        ("strategies", "strategy"),
        ("push_time", "TRY_CAST(NULLIF(TRIM(created_at), '') AS TIMESTAMP)"),
    ]
    for col, expr in backfills:
        if col not in existing:
            continue
        try:
            db_conn.execute(
                f'UPDATE signal_log SET "{col}" = {expr} WHERE "{col}" IS NULL'
            )
        except Exception as e:
            logger.debug("[signal_logger] 回填 %s 失败: %s", col, e)

    # 旧表没有 id 列（或迁移后为 NULL）：按 rowid 稳定派生。
    # 注意：UPDATE 的 SET 里不能用窗口函数（DuckDB 报
    # 「Binder Error: window functions are not allowed in UPDATE」），
    # 必须用 UPDATE ... FROM 子查询。
    try:
        if "id" in _columns_of(db_conn, "signal_log"):
            db_conn.execute(
                "UPDATE signal_log AS t SET id = s.rn FROM ("
                "  SELECT rowid AS rid, ROW_NUMBER() OVER (ORDER BY trade_date, pool, ts_code) AS rn"
                "  FROM signal_log"
                ") AS s WHERE t.rowid = s.rid AND t.id IS NULL"
            )
    except Exception as e:
        logger.warning("[signal_logger] id 派生回填失败: %s", e)

    # 历史行补 strategy_ids（纯派生，不改任何原值）
    try:
        _backfill_strategy_ids(db_conn)
    except Exception as e:
        logger.debug("[signal_logger] strategy_ids 回填失败: %s", e)

    # id 撞号修复（必须在派生回填之后，见 _dedupe_signal_log_ids 根因说明）
    try:
        _dedupe_signal_log_ids(db_conn)
    except Exception as e:
        logger.warning("[signal_logger] id 去重失败（保持现状）: %s", e)

    # 历史信号补入场价：老版本写入器不带 push_price，导致这些信号永远进不了
    # T+N 回填（backfill_pnl 的 WHERE push_price > 0 直接把它们过滤掉）。
    # 只在「push_price 缺失 且 信号日当天有真实收盘价」时补，绝不用推算值。
    try:
        _backfill_push_price(db_conn)
    except Exception as e:
        logger.debug("[signal_logger] push_price 回填失败: %s", e)

    # signal_uid 统一回填（不再限于 IS NULL）：
    # 旧回填生成的是 'L-20261012-p3-002268'（携 YYYYMMDD），
    # 而新写入用的是 '20261013-p3-600000.SH'（不带 L- 前缀）。
    # 同一条信号会因此拥有两个 uid，
    # ledger 幂等判重失效 -> 重复行。
    # 架构级归一：全表重算，保证与新写入同规矩。
    try:
        if "signal_uid" in existing:
            db_conn.execute(
                "UPDATE signal_log SET signal_uid = "
                "CONCAT(REPLACE(COALESCE(trade_date, CAST(log_date AS VARCHAR)), '-', ''), '-', "
                "COALESCE(pool, 'na'), '-', COALESCE(ts_code, 'na'))"
            )
    except Exception as e:
        logger.debug("[signal_logger] signal_uid 回填失败: %s", e)

    # 历史原子战法账本回填：signal_log 已有 strategy_ids，但 ledger 可能为空
    # （旧版本只写 signal_log，或写入发生在 ledger 上线之前）。
    # 幂等：按 (signal_uid, strategy_id) 去重，重复调用不会产生重复行。
    try:
        _backfill_strategy_ledger(db_conn)
    except Exception as e:
        logger.debug("[signal_logger] ledger 回填失败: %s", e)

    # ledger UID/标签归一：清孤儿、重指向、去重复行（必须在回填之后）
    try:
        _migrate_strategy_ledger(db_conn)
    except Exception as e:
        logger.debug("[signal_logger] ledger 归一失败: %s", e)


def _backfill_strategy_ledger(db_conn) -> int:
    """
    从 signal_log 历史行派生 signal_strategy_ledger。
    幂等：已存在的 (signal_uid, strategy_id) 组合跳过。
    """
    # 重入保护：write_strategy_ledger() 内部会 ensure_schema()，
    # 而 ensure_schema() 会走到本函数，若不加保护会形成
    # backfill -> write -> ensure -> migrate -> backfill 的无限递归。
    global _LEDGER_BACKFILL_RUNNING
    if _LEDGER_BACKFILL_RUNNING:
        return 0
    _LEDGER_BACKFILL_RUNNING = True
    try:
        return _backfill_strategy_ledger_impl(db_conn)
    finally:
        _LEDGER_BACKFILL_RUNNING = False


_LEDGER_BACKFILL_RUNNING = False


def _backfill_strategy_ledger_impl(db_conn) -> int:
    if not _table_exists(db_conn, "signal_log") or not _table_exists(
        db_conn, "signal_strategy_ledger"
    ):
        return 0
    try:
        n_missing = _fetch_one(
            db_conn, "SELECT COUNT(*) FROM signal_log WHERE strategy_ids IS NOT NULL"
        )
        if not n_missing or int(n_missing[0]) <= 0:
            return 0
        have = db_conn.execute(
            "SELECT signal_uid, strategy_id FROM signal_strategy_ledger"
        ).df()
        existing = set()
        if have is not None and not have.empty:
            for _, r in have.iterrows():
                existing.add((str(r["signal_uid"]), str(r["strategy_id"])))
    except Exception as e:
        logger.debug("[signal_logger] ledger 回填查询失败: %s", e)
        return 0

    try:
        from core.strategy_id_registry import parse_labeled_atomic_strategies
    except Exception:
        return 0

    try:
        src = db_conn.execute(
            "SELECT id, signal_uid, log_date, trade_date, ts_code, name, pool, "
            "pool_score, push_price, is_observation, pushed, data_quality_flags, "
            "strategy_ids, strategies, created_at FROM signal_log "
            "WHERE strategy_ids IS NOT NULL"
        ).df()
    except Exception as e:
        logger.debug("[signal_logger] ledger 回填读取失败: %s", e)
        return 0
    if src is None or src.empty:
        return 0

    rows: List[Dict[str, Any]] = []
    for _, r in src.iterrows():
        uid = str(r.get("signal_uid") or "")
        try:
            ids = json.loads(r.get("strategy_ids") or "[]")
        except Exception:
            continue
        if not ids:
            continue
        if not uid:
            uid = "L-{}-{}-{}".format(
                r.get("trade_date") or r.get("log_date") or "",
                r.get("pool") or "na",
                r.get("ts_code") or "na",
            )
        try:
            labeled = parse_labeled_atomic_strategies(r.get("strategies"))
            labels = {cid: lbl for cid, lbl in (labeled or [])}
        except Exception:
            labels = {}
        for cid in ids:
            cid = str(cid).strip()
            if not cid or (uid, cid) in existing:
                continue
            existing.add((uid, cid))
            rows.append({
                "signal_uid": uid,
                "log_id": r.get("id"),
                "log_date": r.get("log_date"),
                "ts_code": str(r.get("ts_code") or ""),
                "pool": str(r.get("pool") or ""),
                "strategy_id": cid,
                "strategy_label": labels.get(cid, ""),
                "pool_score": r.get("pool_score"),
                "push_price": r.get("push_price"),
                "is_observation": r.get("is_observation"),
                "pushed": r.get("pushed"),
                "data_quality_flags": r.get("data_quality_flags"),
                "created_at": str(r.get("created_at") or ""),
            })
    if not rows:
        return 0
    written = write_strategy_ledger(db_conn, rows)
    if written:
        logger.info("[signal_ledger] 历史回填 %d 行", written)
    return written


_BACKFILL_PRICE_SQL = (
    "UPDATE signal_log AS s "
    "SET push_price = d.close, "
    "    pre_close = COALESCE(s.pre_close, d.pre_close), "
    "    entry_basis = COALESCE(NULLIF(TRIM(s.entry_basis), ''), 'backfill:close') "
    "FROM __TBL__ d "
    "WHERE (s.push_price IS NULL OR s.push_price <= 0) "
    "  AND s.trade_date IS NOT NULL "
    "  AND d.ts_code = s.ts_code || CASE "
    "        WHEN s.ts_code LIKE '6@PCT@' THEN '.SH' "
    "        WHEN s.ts_code LIKE '4@PCT@' OR s.ts_code LIKE '8@PCT@' THEN '.BJ' "
    "        ELSE '.SZ' END "
    "  AND d.trade_date = s.trade_date "
    "  AND d.close IS NOT NULL AND d.close > 0"
)


def _backfill_push_price(db_conn) -> int:
    """
    用信号日当天真实收盘价补齐历史 signal_log.push_price。

    为什么必须补：老版本写入器只落 (ts_code, score, strategy)，不带 push_price。
    backfill_pnl 的取数条件是 WHERE push_price > 0，
    于是这批历史信号 100% 被过滤掉 —— 回填链路跑通但永远 0 条。

    口径（刻意保守，避免造出假样本）：
      1) 只补 push_price IS NULL 或 <= 0 的行，已有值一律不覆盖；
      2) 入场价 = 信号日当天真实收盘价，不是任何推算价；
      3) ts_code 裸代码按 6 开头补 .SH、4/8 开头补 .BJ、其余补 .SZ；
      4) 同时补 pre_close（同日 pre_close），供回看核对；
      5) 行情缺失就留空，绝不用前收盘或后一天价格顶替。
    返回：补齐条数。
    """
    if not _table_exists(db_conn, "signal_log"):
        return 0
    for tbl in ("daily_data", "bars_daily"):
        try:
            db_conn.execute("SELECT 1 FROM %s LIMIT 1" % tbl)
        except Exception:
            continue
        sql = _BACKFILL_PRICE_SQL.replace("__TBL__", tbl).replace("@PCT@", "%")
        try:
            n = int(_fetch_scalar(db_conn, sql, default=0) or 0)
        except Exception as e:
            logger.debug("[signal_logger] push_price 回填执行失败(%s): %s", tbl, e)
            return 0
        if n:
            logger.info("[signal_log] 按信号日收盘价补齐 push_price %d 行（源表 %s）", n, tbl)
        return n
    return 0


def _dedupe_signal_log_ids(db_conn) -> int:
    """
    修复 signal_log.id 重复，并把 seq_signal_log 与 MAX(id) 对齐。

    根因：id 有两条互相独立的分配路径，且都从 1 开始 ——
      路径 A（历史迁移）：按 ROW_NUMBER() 派生 1..N；
      路径 B（新写入）  ：_next_id() 走 nextval('seq_signal_log')，序列 START 1。
    历史库跑过一次写入后，新行拿到 1,2,3... 与历史行撞号，
    signal_log.id 出现重复值；而 signal_pnl.log_id 只存 id 不带 uid，
    战法有效性 JOIN 时一条收益会被算到多只票上（战法胜率虚高）。

    修复：同一 id 组内保留 rowid 最小的一行，其余行从 MAX(id)+1 顺延重编号；
    序列推到 MAX(id)，保证后续写入不再撞号。
    """
    if not _table_exists(db_conn, "signal_log"):
        return 0
    try:
        n_dup = _fetch_scalar(
            db_conn,
            "SELECT COUNT(*) FROM (SELECT id FROM signal_log WHERE id IS NOT NULL "
            "GROUP BY id HAVING COUNT(*) > 1)",
            default=0,
        )
        n_null = _fetch_scalar(
            db_conn, "SELECT COUNT(*) FROM signal_log WHERE id IS NULL", default=0
        )
    except Exception as e:
        logger.debug("[signal_logger] id 去重统计失败: %s", e)
        return 0

    if not n_dup and not n_null:
        _sync_signal_log_seq(db_conn)
        return 0

    try:
        max_id = int(
            _fetch_scalar(db_conn, "SELECT COALESCE(MAX(id), 0) FROM signal_log", default=0) or 0
        )
        base = max_id + 1
        db_conn.execute("DROP TABLE IF EXISTS _id_remap_tmp")
        db_conn.execute(
            """
            CREATE TEMP TABLE _id_remap_tmp AS
            SELECT rid, old_id, (?::BIGINT + ROW_NUMBER() OVER (ORDER BY rid) - 1) AS new_id
            FROM (
              SELECT rowid AS rid, id AS old_id,
                     ROW_NUMBER() OVER (PARTITION BY id ORDER BY rowid) AS grp_rn
              FROM signal_log
            ) t
            WHERE grp_rn > 1 OR old_id IS NULL
            """,
            [base],
        )
        n_remap = int(
            _fetch_scalar(db_conn, "SELECT COUNT(*) FROM _id_remap_tmp", default=0) or 0
        )
        # 撞号且已有收益记录时，归属不可判定 -> 只告警不改 log_id
        if n_dup and _table_exists(db_conn, "signal_pnl"):
            try:
                ambiguous = _fetch_scalar(
                    db_conn,
                    "SELECT COUNT(DISTINCT log_id) FROM signal_pnl p WHERE p.log_id IN "
                    "(SELECT old_id FROM _id_remap_tmp WHERE old_id IS NOT NULL)",
                    default=0,
                )
                if ambiguous:
                    logger.warning(
                        "[signal_logger] %d 个撞号 id 已有 signal_pnl 记录，归属不可判定，"
                        "未自动改写 log_id（需人工核对）", int(ambiguous),
                    )
            except Exception as e:
                logger.debug("[signal_logger] 撞号 pnl 检查失败: %s", e)
        db_conn.execute(
            "UPDATE signal_log AS t SET id = r.new_id FROM _id_remap_tmp r "
            "WHERE t.rowid = r.rid"
        )
        db_conn.execute("DROP TABLE IF EXISTS _id_remap_tmp")
        _sync_signal_log_seq(db_conn)
        if n_remap:
            logger.info("[signal_logger] id 去重重编号 %d 行", n_remap)
        return n_remap
    except Exception as e:
        logger.warning("[signal_logger] id 去重执行失败: %s", e)
        try:
            db_conn.execute("DROP TABLE IF EXISTS _id_remap_tmp")
        except Exception:
            pass
        return 0


def _sync_signal_log_seq(db_conn) -> None:
    """
    把 seq_signal_log 起点抬到 MAX(id)+1，防止下一次写入再次撞号。

    注意：本机 DuckDB 版本没有 setval()（实测报
    「Scalar Function with name setval does not exist」），
    因此只能用「DROP + CREATE SEQUENCE START n」重建序列。
    START 后面只接受整数字面量（DuckDB 不接受绑定参数），
    故按 max(id)+1 内插重建；失败则退回 START 1，
    由 _next_id 的 max(id)+1 兜底，绝不留下「序列缺失」状态。
    该序列不被 signal_log 的任何 DEFAULT 引用（id 由写入器显式赋值），
    重建是安全的；失败则退回 nextval 自增，由 _next_id 的防撞兜底。
    """
    try:
        exists = _fetch_scalar(
            db_conn,
            "SELECT COUNT(*) FROM duckdb_sequences() WHERE sequence_name = 'seq_signal_log'",
            default=0,
        )
        if not int(exists):
            return
        max_id = _fetch_scalar(
            db_conn, "SELECT COALESCE(MAX(id), 0) FROM signal_log", default=0
        )
        db_conn.execute("DROP SEQUENCE IF EXISTS seq_signal_log")
        try:
            db_conn.execute("CREATE SEQUENCE seq_signal_log START %d" % (int(max_id) + 1))
        except Exception as inner:
            logger.debug("[signal_logger] 序列按 MAX(id) 重建失败，退回 START 1: %s", inner)
            db_conn.execute("CREATE SEQUENCE seq_signal_log START 1")
    except Exception as e:
        logger.debug("[signal_logger] 序列对齐失败: %s", e)
        try:
            db_conn.execute("CREATE SEQUENCE IF NOT EXISTS seq_signal_log START 1")
        except Exception:
            pass


def _migrate_strategy_ledger(db_conn) -> int:
    """
    signal_strategy_ledger 归一：
      1) 删真孤儿：在 signal_log 里找不到 (log_date, pool, ts_code, strategy_id) 的行
      2) 重指向：uid 按 signal_log.signal_uid 覆盖（含旧 'L-' 前缀 uid）
      3) 刷新标签：以 signal_log.strategies 解析出的中文标签为准
      4) 去重：同一 (signal_uid, strategy_id) 只保留 rowid 最小的一行
    纯一致性修复，不新增/删除任何战法语义。
    """
    if not _table_exists(db_conn, "signal_strategy_ledger") or not _table_exists(
        db_conn, "signal_log"
    ):
        return 0
    changed = 0
    # 1) 真孤儿
    try:
        before = int(
            _fetch_scalar(db_conn, "SELECT COUNT(*) FROM signal_strategy_ledger", default=0) or 0
        )
        db_conn.execute(
            """
            DELETE FROM signal_strategy_ledger l
            WHERE NOT EXISTS (
              SELECT 1 FROM signal_log s
              WHERE s.log_date = l.log_date
                AND s.pool = l.pool
                AND s.ts_code = l.ts_code
                AND list_contains(TRY_CAST(s.strategy_ids AS VARCHAR[]), l.strategy_id)
            )
            """
        )
        after = int(
            _fetch_scalar(db_conn, "SELECT COUNT(*) FROM signal_strategy_ledger", default=0) or 0
        )
        if before != after:
            changed += before - after
            logger.info("[signal_ledger] 清理孤儿行 %d 条", before - after)
    except Exception as e:
        logger.warning("[signal_ledger] 孤儿清理失败: %s", e)
        return changed

    # 2)+3) 重指向 uid 并刷新标签
    try:
        from core.strategy_id_registry import parse_labeled_atomic_strategies

        src = db_conn.execute(
            "SELECT log_date, pool, ts_code, signal_uid, strategies, strategy_ids FROM signal_log "
            "WHERE strategy_ids IS NOT NULL"
        ).df()
        if src is not None and not src.empty:
            expected = {}
            for _, r in src.iterrows():
                try:
                    ids = json.loads(r.get("strategy_ids") or "[]")
                except Exception:
                    continue
                try:
                    labeled = parse_labeled_atomic_strategies(r.get("strategies"))
                    labels = {cid: lbl for cid, lbl in (labeled or [])}
                except Exception:
                    labels = {}
                for cid in ids:
                    expected[
                        (r.get("log_date"), str(r.get("pool") or ""),
                         str(r.get("ts_code") or ""), str(cid))
                    ] = (str(r.get("signal_uid") or ""), labels.get(str(cid), ""))
            cur = db_conn.execute(
                "SELECT rowid, signal_uid, strategy_label, log_date, pool, ts_code, strategy_id "
                "FROM signal_strategy_ledger"
            ).df()
            payload = []
            for _, r in cur.iterrows():
                key = (
                    r.get("log_date"), str(r.get("pool") or ""),
                    str(r.get("ts_code") or ""), str(r.get("strategy_id") or ""),
                )
                tgt = expected.get(key)
                if not tgt:
                    continue
                want_uid, want_label = tgt
                cur_uid = str(r.get("signal_uid") or "")
                cur_label = str(r.get("strategy_label") or "")
                if want_uid and want_uid != cur_uid:
                    payload.append((want_uid, want_label or cur_label, int(r["rowid"])))
                elif want_label and want_label != cur_label:
                    payload.append((cur_uid, want_label, int(r["rowid"])))
            if payload:
                values_list = ", ".join("(?::VARCHAR, ?::VARCHAR, ?::BIGINT)" for _ in payload)
                flat: List[Any] = []
                for uid_, label_, rid_ in payload:
                    flat.extend([uid_, label_, rid_])
                db_conn.execute(
                    "UPDATE signal_strategy_ledger AS t SET signal_uid = v.uid, "
                    "strategy_label = v.lbl FROM (VALUES %s) AS v(uid, lbl, rid) "
                    "WHERE t.rowid = v.rid" % values_list,
                    flat,
                )
                changed += len(payload)
    except Exception as e:
        logger.warning("[signal_ledger] uid/标签归一失败: %s", e)

    # 4) 同 uid 同战法去重
    try:
        before = int(
            _fetch_scalar(db_conn, "SELECT COUNT(*) FROM signal_strategy_ledger", default=0) or 0
        )
        db_conn.execute(
            """
            DELETE FROM signal_strategy_ledger
            WHERE rowid NOT IN (
              SELECT MIN(rowid) FROM signal_strategy_ledger GROUP BY signal_uid, strategy_id
            )
            """
        )
        after = int(
            _fetch_scalar(db_conn, "SELECT COUNT(*) FROM signal_strategy_ledger", default=0) or 0
        )
        if before != after:
            changed += before - after
            logger.info("[signal_ledger] 去除重复行 %d 条", before - after)
    except Exception as e:
        logger.warning("[signal_ledger] 去重失败: %s", e)
    return changed


def _backfill_strategy_ids(db_conn) -> None:
    """从历史 strategy 文本派生原子战法 ID 列表（JSON 字符串）。"""
    if not _table_exists(db_conn, "signal_log"):
        return
    try:
        from core.strategy_id_registry import parse_atomic_strategy_ids

        import json as _json

        rows = db_conn.execute(
            "SELECT rowid, strategy, strategies FROM signal_log WHERE strategy_ids IS NULL"
        ).fetchall()
    except Exception as e:
        logger.debug("[signal_logger] strategy_ids 回填跳过: %s", e)
        return
    if not rows:
        return
    payload = []
    for rid, strategy, strategies in rows:
        ids = parse_atomic_strategy_ids(strategy) or parse_atomic_strategy_ids(strategies)
        payload.append((_json.dumps(ids, ensure_ascii=False), rid))
    if not payload:
        return
    try:
        # 用 UPDATE ... FROM (VALUES ...) 一次性批量更新：
        # - 不能用 executemany（DuckDB 对参数化 executemany 支持不稳定）
        # - 历史行 id 可能为 NULL，必须用 rowid 定位
        values_list = ", ".join("(?::VARCHAR, ?::BIGINT)" for _ in payload)
        flat: List[Any] = []
        for value, rid in payload:
            flat.append(value)
            flat.append(rid)
        db_conn.execute(
            "UPDATE signal_log AS t SET strategy_ids = v.ids FROM (VALUES %s) "
            "AS v(ids, rid) WHERE t.rowid = v.rid" % values_list,
            flat,
        )
        logger.info("[signal_logger] strategy_ids 回填 %d 行", len(payload))
    except Exception as e:
        logger.warning("[signal_logger] strategy_ids 批量更新失败: %s", e)


def _normalize_signal_log_pk(db_conn, existing_cols: set) -> None:
    """
    把 signal_log 主键归一化为 (trade_date, pool, ts_code)。

    为什么必须做：旧表主键是 (trade_date, ts_code)，同一只票同一天若被 P2/P3/P4/P5
    多池命中，第二条写入会抛
        Constraint Error: Duplicate key "trade_date: ..., ts_code: ..." violates primary key
    导致整个批次的其它票也一起回滚（跨池信号互相覆盖 / 丢失）。

    做法：DuckDB 无 ALTER DROP CONSTRAINT，故用「复制到新表 + 交换」重建。
    仅在检测到旧式主键时触发；行数与列完全保留，不删除任何历史数据。

    实现要点（DuckDB 实测）：
      - 不能用 CREATE UNIQUE INDEX 来建新主键：索引会登记为表对象依赖，
        导致后续 ALTER TABLE ... RENAME 报 Dependency Error；
      - 必须用 CREATE TABLE ... (..., PRIMARY KEY (...)) 直接声明主键，
        且复制列要带类型（DESCRIBE 取 column_type），不能用无类型 CTAS。
    """
    try:
        cons = db_conn.execute(
            "SELECT constraint_type FROM duckdb_constraints() "
            "WHERE table_name = 'signal_log'"
        ).fetchall()
    except Exception:
        return
    if not any(str(r[0]).upper() == "PRIMARY KEY" for r in cons):
        return

    try:
        pk_cols = db_conn.execute(
            "SELECT constraint_column_names FROM duckdb_constraints() "
            "WHERE table_name = 'signal_log' AND constraint_type = 'PRIMARY KEY'"
        ).fetchall()
    except Exception:
        return
    pk = sorted(str(c) for c in (pk_cols[0][0] if pk_cols else []))
    if pk == ["pool", "trade_date", "ts_code"]:
        return  # 已是目标主键

    logger.warning(
        "[signal_logger] 检测到旧主键 %s，归一化为 (trade_date, pool, ts_code)", pk
    )
    if not {"trade_date", "pool", "ts_code"} <= set(existing_cols):
        return
    try:
        info = db_conn.execute("DESCRIBE signal_log").fetchall()
        cols = sorted(str(r[0]) for r in info)
        types = {str(r[0]): str(r[1]) for r in info}
        ddl_cols = ", ".join('"%s" %s' % (c, types[c]) for c in cols)
        col_list = ", ".join(cols)
        db_conn.execute("DROP TABLE IF EXISTS signal_log_v29_tmp")
        db_conn.execute(
            "CREATE TABLE signal_log_v29_tmp (%s, PRIMARY KEY (trade_date, pool, ts_code))"
            % ddl_cols
        )
        db_conn.execute(
            "INSERT INTO signal_log_v29_tmp (%s) SELECT %s FROM signal_log" % (col_list, col_list)
        )
        _drop_seq_if_exists(db_conn, "seq_signal_log")
        # 重建前先显式删除旧表上的 signal_log_uk_v29。
        # 原因：DROP TABLE 在部分 DuckDB 版本下不会把同名索引从 catalog 中一并清掉，
        # 随后的 `CREATE UNIQUE INDEX IF NOT EXISTS signal_log_uk_v29` 因“名字已存在”被静默跳过，
        # 于是新表实际没有该索引、catalog 却认为有，形成物理条目缺失的损坏索引。
        # 后果：之后任何 DELETE FROM signal_log 都会 FATAL
        # 「Failed to delete all rows from index」并 abort 整个进程（Windows 0xC0000409）。
        # 索引与主键 PRIMARY KEY(trade_date,pool,ts_code) 列完全相同，属冗余；
        # 删除它不改变 ON CONFLICT 语义（仍由主键保证），重建由调用方完成。
        try:
            db_conn.execute("DROP INDEX IF EXISTS signal_log_uk_v29")
        except Exception as e:
            logger.debug("[signal_logger] 重建前删除旧索引失败(忽略): %s", e)
        db_conn.execute("DROP TABLE signal_log")
        db_conn.execute("ALTER TABLE signal_log_v29_tmp RENAME TO signal_log")
        logger.info("[signal_logger] 主键归一化完成：%s", cols)
    except Exception as e:
        logger.warning("[signal_logger] 主键归一化重建失败: %s", e)
        try:
            db_conn.execute("DROP TABLE IF EXISTS signal_log_v29_tmp")
        except Exception:
            pass


def _drop_seq_if_exists(db_conn, seq_name: str) -> None:
    """
    安全删除序列（若存在）。

    为什么必须先删：legacy 表信号或历史版本用
        DEFAULT nextval('seq_signal_log')
    把 id 绑成列默认值，DuckDB 会把它登记为该表对象的依赖；
    此时 DROP TABLE / ALTER TABLE ... RENAME 都会报
        Dependency Error: Cannot alter entry ... because there are entries that depend on it
    甚至导致 DROP TABLE 已执行而 RENAME 失败，出现「signal_log 整体消失」的严重后果。
    """
    try:
        row = _fetch_one(
            db_conn, "SELECT COUNT(*) FROM duckdb_sequences() WHERE sequence_name = ?", [seq_name]
        )
        if row and int(row[0]) > 0:
            db_conn.execute(f"DROP SEQUENCE IF EXISTS {seq_name}")
    except Exception as e:
        logger.debug("[signal_logger] DROP SEQUENCE %s 失败: %s", seq_name, e)


# 表结构 DDL
DDL_SIGNAL_LOG = """
CREATE TABLE IF NOT EXISTS signal_log (
    id                  BIGINT PRIMARY KEY,
    log_date            DATE       NOT NULL,
    ts_code             VARCHAR    NOT NULL,
    name                VARCHAR,
    pool                VARCHAR    NOT NULL,
    pool_score          DOUBLE,
    burst_score         DOUBLE,
    strategies          VARCHAR,         -- JSON 字符串
    push_time           TIMESTAMP,
    push_price          DOUBLE,
    pre_close           DOUBLE,
    rank_in_pool        INT,
    is_observation      BOOLEAN    DEFAULT FALSE,
    pushed              BOOLEAN    DEFAULT FALSE,
    remark              VARCHAR
);
CREATE SEQUENCE IF NOT EXISTS seq_signal_log START 1;
"""

DDL_SIGNAL_PNL = """
CREATE TABLE IF NOT EXISTS signal_pnl (
    id                  BIGINT PRIMARY KEY,
    log_id              BIGINT      NOT NULL,
    eval_date           DATE        NOT NULL,
    n_days              INT         NOT NULL,
    eval_close          DOUBLE,
    return_pct          DOUBLE,
    benchmark_pct       DOUBLE,
    excess_pct          DOUBLE,
    max_drawdown_pct    DOUBLE,
    max_profit_pct      DOUBLE,
    win                 BOOLEAN,
    beat_benchmark      BOOLEAN,
    -- 【V30 新增】4 指数 + 等权混合基准（纯加列；旧列口径不变，历史可比）
    bench_sh_pct        DOUBLE,
    bench_sz_pct        DOUBLE,
    bench_cyb_pct       DOUBLE,
    bench_blend_pct     DOUBLE,
    excess_sh_pct       DOUBLE,
    excess_sz_pct       DOUBLE,
    excess_cyb_pct      DOUBLE,
    excess_blend_pct    DOUBLE,
    beat_blend          BOOLEAN,
    board_attributed    VARCHAR,
    board_excess_pct    DOUBLE,
    -- 【Tier2.5 新增】净口径（扣费后）收益与净超额；旧列口径不变，历史可比
    net_return_pct      DOUBLE,
    net_win             BOOLEAN,
    net_excess_pct      DOUBLE,
    net_excess_sh_pct   DOUBLE,
    net_excess_sz_pct   DOUBLE,
    net_excess_cyb_pct  DOUBLE,
    net_excess_blend_pct DOUBLE
);
CREATE SEQUENCE IF NOT EXISTS seq_signal_pnl START 1;
"""

DDL_STRATEGY_EFFECTIVENESS = """
CREATE TABLE IF NOT EXISTS strategy_effectiveness (
    id                  BIGINT PRIMARY KEY,
    stat_date           DATE        NOT NULL,
    pool                VARCHAR     NOT NULL,
    strategy            VARCHAR     NOT NULL,
    n_signals           INT,
    n_t1_win            INT,
    n_t2_win            INT,
    n_t5_win            INT,
    n_t10_win           INT,
    t1_win_rate         DOUBLE,
    t2_win_rate         DOUBLE,
    t5_win_rate         DOUBLE,
    t10_win_rate        DOUBLE,
    avg_t5_return       DOUBLE,
    avg_t10_return      DOUBLE,
    avg_excess_t5       DOUBLE,
    -- V29 结构补齐（推送链路首次建表时必须一次建全，避免下游 SELECT 缺列）
    stat_n_days         INT,
    strategy_label      VARCHAR,
    n_evaluated         INT,
    n_win               INT,
    win_rate            DOUBLE,
    avg_return          DOUBLE,
    avg_excess          DOUBLE,
    avg_max_drawdown    DOUBLE,
    avg_max_profit      DOUBLE,
    min_n_signals       INT,
    available_n_days    VARCHAR,
    primary_n_days      INT,
    -- 【V30 新增】混合基准超额
    avg_excess_sh       DOUBLE,
    avg_excess_sz       DOUBLE,
    avg_excess_cyb      DOUBLE,
    avg_excess_blend    DOUBLE,
    beat_blend_rate     DOUBLE,
    -- 【Tier2.5 新增】净口径聚合（扣费后）；旧列口径不变
    avg_net_return      DOUBLE,
    avg_net_excess      DOUBLE,
    avg_net_excess_blend DOUBLE,
    net_win_rate        DOUBLE
);
CREATE SEQUENCE IF NOT EXISTS seq_strategy_effectiveness START 1;
"""

# V29：原子战法明细账本（一条信号 × 一只票 × 一个原子战法 × 一个信号日）
# 作用：让「战法有效性」按原子战法独立统计，避免把描述性文案当成战法。
DDL_SIGNAL_STRATEGY_LEDGER = """
CREATE TABLE IF NOT EXISTS signal_strategy_ledger (
    signal_uid        VARCHAR NOT NULL,
    log_id            BIGINT,
    log_date          DATE,
    ts_code           VARCHAR,
    pool              VARCHAR,
    strategy_id       VARCHAR NOT NULL,
    strategy_label    VARCHAR,
    pool_score        DOUBLE,
    push_price        DOUBLE,
    is_observation    BOOLEAN,
    pushed            BOOLEAN,
    data_quality_flags VARCHAR,
    created_at        VARCHAR
);
CREATE SEQUENCE IF NOT EXISTS seq_signal_strategy_ledger START 1;
"""


def _ensure_tables(db_conn) -> None:
    """signal_log / signal_pnl / strategy_effectiveness / ledger 一次性归一化（幂等）。"""
    try:
        ensure_schema(db_conn)
    except Exception as e:
        logger.warning("[signal_log] 表结构归一化失败: %s", e)
    _ensure_v30_index_columns(db_conn)
    _ensure_tier2_net_columns(db_conn)


# ============================================================================
# V30：混合基准扩列（纯 ALTER TABLE ADD COLUMN，逐列失败即跳过，绝不抛异常）
# ----------------------------------------------------------------------------
# 原则：
#   1) **只加列，绝不改既有列口径**。signal_pnl.benchmark_pct / excess_pct 仍是
#      沪深300，历史数字继续可比。
#   2) 新列缺数据一律 NULL，绝不写 0.0（0.0 会让「超额=绝对收益」冒充超额）。
#   3) 幂等：已存在的列跳过，重复执行无副作用。
# ============================================================================
_V30_PNL_COLUMNS = (
    ("bench_sh_pct", "DOUBLE"),
    ("bench_sz_pct", "DOUBLE"),
    ("bench_cyb_pct", "DOUBLE"),
    ("bench_blend_pct", "DOUBLE"),
    ("excess_sh_pct", "DOUBLE"),
    ("excess_sz_pct", "DOUBLE"),
    ("excess_cyb_pct", "DOUBLE"),
    ("excess_blend_pct", "DOUBLE"),
    ("beat_blend", "BOOLEAN"),
    ("board_attributed", "VARCHAR"),
    ("board_excess_pct", "DOUBLE"),
)

_V30_EFFECTIVENESS_COLUMNS = (
    # --- V29 结构补齐（旧表可能缺；推送链路与回填链路 DDL 不同步导致）---
    ("stat_n_days", "INT"),
    ("strategy_label", "VARCHAR"),
    ("n_evaluated", "INT"),
    ("n_win", "INT"),
    ("win_rate", "DOUBLE"),
    ("avg_return", "DOUBLE"),
    ("avg_excess", "DOUBLE"),
    ("avg_max_drawdown", "DOUBLE"),
    ("avg_max_profit", "DOUBLE"),
    ("min_n_signals", "INT"),
    ("available_n_days", "VARCHAR"),
    ("primary_n_days", "INT"),
    # --- V30 混合基准 ---
    ("avg_excess_sh", "DOUBLE"),
    ("avg_excess_sz", "DOUBLE"),
    ("avg_excess_cyb", "DOUBLE"),
    ("avg_excess_blend", "DOUBLE"),
    ("beat_blend_rate", "DOUBLE"),
)


# ============================================================================
# Tier2.5：净口径扩列（扣费后收益 / 净超额）
# ----------------------------------------------------------------------------
# 原则与 V30 一致：**只加列，不改既有列口径**；缺数据一律 NULL，绝不写 0.0。
# ============================================================================
_TIER2_NET_PNL_COLUMNS = (
    ("net_return_pct", "DOUBLE"),
    ("net_win", "BOOLEAN"),
    ("net_excess_pct", "DOUBLE"),
    ("net_excess_sh_pct", "DOUBLE"),
    ("net_excess_sz_pct", "DOUBLE"),
    ("net_excess_cyb_pct", "DOUBLE"),
    ("net_excess_blend_pct", "DOUBLE"),
)

_TIER2_NET_EFFECTIVENESS_COLUMNS = (
    ("avg_net_return", "DOUBLE"),
    ("avg_net_excess", "DOUBLE"),
    ("avg_net_excess_blend", "DOUBLE"),
    ("net_win_rate", "DOUBLE"),
)


def _ensure_tier2_net_columns(db_conn) -> None:
    """幂等补齐 Tier2.5 净口径新列。任意异常只记日志，绝不抛出。"""
    if db_conn is None:
        return
    try:
        existing_pnl = {
            str(c[1]).lower()
            for c in db_conn.execute("PRAGMA table_info('signal_pnl')").fetchall()
        }
    except Exception:
        existing_pnl = set()
    try:
        existing_eff = {
            str(c[1]).lower()
            for c in db_conn.execute("PRAGMA table_info('strategy_effectiveness')").fetchall()
        }
    except Exception:
        existing_eff = set()

    for table, existing, spec in (
        ("signal_pnl", existing_pnl, _TIER2_NET_PNL_COLUMNS),
        ("strategy_effectiveness", existing_eff, _TIER2_NET_EFFECTIVENESS_COLUMNS),
    ):
        if not existing:
            continue
        for col, coltype in spec:
            if col.lower() in existing:
                continue
            try:
                db_conn.execute('ALTER TABLE %s ADD COLUMN "%s" %s' % (table, col, coltype))
                logger.info("[signal_log] Tier2.5 扩列: %s.%s %s", table, col, coltype)
            except Exception as e:
                logger.debug("[signal_log] Tier2.5 ADD COLUMN %s.%s 失败: %s", table, col, e)


def _ensure_v30_index_columns(db_conn) -> None:
    """幂等补齐 V30 混合基准新列。任意异常只记日志，绝不抛出。"""
    if db_conn is None:
        return
    try:
        existing_pnl = {
            str(c[1]).lower()
            for c in db_conn.execute("PRAGMA table_info('signal_pnl')").fetchall()
        }
    except Exception:
        existing_pnl = set()
    try:
        existing_eff = {
            str(c[1]).lower()
            for c in db_conn.execute("PRAGMA table_info('strategy_effectiveness')").fetchall()
        }
    except Exception:
        existing_eff = set()

    for table, existing, spec in (
        ("signal_pnl", existing_pnl, _V30_PNL_COLUMNS),
        ("strategy_effectiveness", existing_eff, _V30_EFFECTIVENESS_COLUMNS),
    ):
        if not existing:
            # 表不存在（首次运行）→ ensure_schema 会建，等下一轮再补列
            continue
        for col, coltype in spec:
            if col.lower() in existing:
                continue
            try:
                db_conn.execute('ALTER TABLE %s ADD COLUMN "%s" %s' % (table, col, coltype))
                logger.info("[signal_log] V30 扩列: %s.%s %s", table, col, coltype)
            except Exception as e:
                logger.debug("[signal_log] ADD COLUMN %s.%s 失败: %s", table, col, e)


def _safe_float(v: Any, default: float = 0.0) -> float:
    try:
        x = float(pd.to_numeric(v, errors="coerce"))
        if not (x == x):  # NaN check
            return float(default)
        return float(x)
    except Exception:
        return float(default)


def _next_id(db_conn, table: str) -> int:
    """获取自增 id（独立 seq 表）。"""
    seq_name = f"seq_{table}"
    try:
        row = _fetch_one(db_conn, f"SELECT nextval('{seq_name}') AS n")
        n = int(row[0]) if row else 1
    except Exception:
        n = 0
    # 【上线前修复 2026-10-18】防撞号。
    # 根因：id 有两条独立分配路径（历史迁移 ROW_NUMBER() 派生 1..N、
    # 新写入 nextval('seq_signal_log') 且序列 START 1），序列与 MAX(id) 失步时
    # 新行会拿到已被占用的 id；而 signal_log 的主键是 (trade_date, pool, ts_code)，
    # id 本身无唯一约束，于是同一个 id 承载多条真实信号，
    # signal_strategy_ledger.log_id / signal_pnl.log_id 全部指向错误的信号。
    # 现改为：nextval 分配到的 id 若已被占用，直接顺延到 MAX(id)+1。
    try:
        if n > 0:
            taken = _fetch_one(
                db_conn, f"SELECT 1 FROM {table} WHERE id = ? LIMIT 1", [n]
            )
            if taken is None:
                return n
            max_id = _fetch_one(
                db_conn, f"SELECT COALESCE(MAX(id),0) AS m FROM {table}"
            )
            n = int(max_id[0]) + 1 if max_id and max_id[0] is not None else n + 1
            logger.warning(
                "[signal_logger] %s 序列分配到已占用 id，已顺延到 %d（防撞号）",
                table, n,
            )
            return n
    except Exception as e:
        logger.debug("[signal_logger] %s 防撞检查失败: %s", table, e)
    # fallback: 用 max(id)+1
    try:
        row = _fetch_one(db_conn, f"SELECT COALESCE(MAX(id),0)+1 AS n FROM {table}")
        return int(row[0]) if row else 1
    except Exception:
        return 1


# ==================== V29 写入字段规范 ====================
_SIGNAL_LOG_COLUMNS = [
    "id", "signal_uid", "log_date", "trade_date", "ts_code", "name", "pool",
    "strategy", "strategy_ids", "strategy_low_conf", "strategies",
    "score", "pool_score", "burst_score", "regime", "score_breakdown",
    "limit_times", "forecast_type", "push_time", "push_price", "pre_close",
    "rank_in_pool", "is_observation", "pushed", "entry_basis",
    "data_quality_flags", "exit_template", "suggested_position",
    "stop_loss_price", "stop_loss_pct", "take_profit_half_price",
    "take_profit_full_price", "max_hold_days", "remark", "red_card_blocked", "created_at",
]

_UPSERT_UPDATE_COLUMNS = [
    # 【审计修复 2026-11-20】created_at 移出 UPDATE 列表：ON CONFLICT 时保留**首次写入时间**。
    # 否则重跑/回填同一天会把 created_at 改写成当天，"首次写入"被悄悄改写——审计记录不再可信。
    # 允许更新的只剩业务字段（remark、score、价格等）；主键与 created_at 一律不覆盖。
    c for c in _SIGNAL_LOG_COLUMNS
    if c not in ("id", "log_date", "trade_date", "ts_code", "pool", "created_at")
]

def _first_present(d: Dict[str, Any], keys) -> Any:
    for k in keys:
        if k in d and d[k] not in (None, ""):
            return d[k]
    return None


def _sync_ledger_from_rows(db_conn, rows: List[Dict[str, Any]]) -> int:
    """
    signal_log 写入成功后，把同一批信号的原子战法同步进 signal_strategy_ledger。
    任何异常吞掉（账本失败不影响信号本身落库）。
    """
    try:
        from core.strategy_id_registry import parse_labeled_atomic_strategies

        ledger_rows: List[Dict[str, Any]] = []
        for r in rows:
            try:
                labeled = parse_labeled_atomic_strategies(r.get("strategies"))
                if not labeled:
                    continue
                labels = {cid: lbl for cid, lbl in labeled}
                ids = json.loads(r.get("strategy_ids") or "[]")
            except Exception:
                continue
            for cid in ids:
                ledger_rows.append({
                    "signal_uid": r.get("signal_uid"),
                    "log_id": r.get("id"),
                    "log_date": r.get("log_date"),
                    "ts_code": r.get("ts_code"),
                    "pool": r.get("pool"),
                    "strategy_id": cid,
                    "strategy_label": labels.get(cid, ""),
                    "pool_score": r.get("pool_score"),
                    "push_price": r.get("push_price"),
                    "is_observation": r.get("is_observation"),
                    "pushed": r.get("pushed"),
                    "data_quality_flags": r.get("data_quality_flags"),
                    "created_at": r.get("created_at"),
                })
        if not ledger_rows:
            return 0
        return write_strategy_ledger(db_conn, ledger_rows)
    except Exception as e:
        logger.debug("[signal_log] ledger 同步异常（忽略）: %s", e)
        return 0


def log_signal(
    pool: str,
    items: List[Dict[str, Any]],
    *,
    db_conn,
    push_price_lookup: Optional[Callable[[str], Optional[float]]] = None,
    force_observation: bool = False,
    trade_date: Optional[str] = None,
) -> int:
    """
    推送/出池时统一调用，把 items 写入 signal_log。

    参数：
        pool: 'p1' / 'p2' / 'p3' / 'p4' / 'p5'
        items: 每条 dict 至少含 ts_code, name, score, strategies, rank_in_pool, price
        db_conn: DuckDB 连接（已 open）
        push_price_lookup: 可选 callable(ts_code)->price；缺失时用 items['price']
        force_observation: True 时把整批标为 is_observation=True

    返回：成功写入条数（异常返回 0）
    """
    if not items or db_conn is None:
        return 0

    try:
        _ensure_tables(db_conn)
    except Exception:
        pass

    today_dt = datetime.now(BJ_TZ)
    today = today_dt.strftime("%Y-%m-%d")
    now_iso = today_dt.isoformat()
    # 【V30.3 2026-10-17】业务日落库口径。
    # trade_date 默认取写入时刻的墙钟日期；但 P5 盘后/补跑的信号属于「日线数据所属交易日」，
    # 若沿用墙钟，补跑会把同一批业务日的信号打到补跑当天，T+N 回看与模拟盘建仓日全部错位。
    # 调用方（scan pipeline）按 _last_row.trade_date 显式传入；无法解析时回退墙钟，保持旧行为。
    _biz = str(trade_date or "").replace("-", "").strip()[:8]
    if not (len(_biz) == 8 and _biz.isdigit()):
        _biz = today_dt.strftime("%Y%m%d")
    # 【V30.4 2026-10-18 P0-F4b】非交易日闸（离线日历优先，在线 trade_cal 兜底）。
    # 根因：2026-10-17（周六）库里出现 9 条 P5 信号——signal_log 没有任何交易日校验，
    # 周末补跑 / 手工补跑把信号打到了不存在的业务日，T+N 回看与战法有效性统计全被污染。
    # 这里只在「日历明确判定该日非开市日」时拒写并 WARN；日历不可用时保持原有墙钟行为，
    # 绝不允许因为日历查询失败而阻断生产落库。
    _non_trade_day = _is_non_trading_day(_biz)
    if _non_trade_day:
        logger.warning(
            "[signal_log] 业务日 %s 为非交易日（%s），本批 %d 条信号不落库",
            _biz, _non_trade_day, len(items or []),
        )
        return 0
    biz_iso = f"{_biz[:4]}-{_biz[4:6]}-{_biz[6:]}"
    rows = []
    for it in items:
        ts_code = str(it.get("ts_code") or it.get("code") or "").strip()
        if not ts_code:
            continue

        push_price = None
        if push_price_lookup is not None:
            try:
                push_price = push_price_lookup(ts_code)
            except Exception:
                push_price = None
        if push_price is None:
            push_price = _safe_float(it.get("price") or it.get("now_price"), 0.0)
        if push_price <= 0:
            # 缺失推送价，跳过
            continue

        # strategies 列表 → JSON 字符串（同时保留人话战法串到 strategy 列）
        strats = it.get("strategies") or it.get("strategy") or []
        if isinstance(strats, list):
            strat_json = json.dumps(strats, ensure_ascii=False)
        elif isinstance(strats, str):
            strat_json = json.dumps([strats], ensure_ascii=False)
        else:
            strat_json = "[]"

        # === V29 原子战法 ID（供战法有效性按战法独立统计） ===
        try:
            from core.strategy_id_registry import (
                parse_atomic_strategy_ids,
                parse_labeled_atomic_strategies,
            )

            labeled = parse_labeled_atomic_strategies(strats)
            atomic_ids = [cid for cid, _lbl in labeled] or parse_atomic_strategy_ids(strats)
            labels = {cid: lbl for cid, lbl in labeled}
        except Exception:
            labeled, atomic_ids, labels = [], [], {}

        # === V29 数据质量标记（默认 CLEAN；实际标记由 data/data_quality_flags 提供） ===
        quality_flags = it.get("data_quality_flags")
        if isinstance(quality_flags, (list, tuple, set)):
            quality_json = json.dumps(sorted({str(x) for x in quality_flags}), ensure_ascii=False)
        elif quality_flags:
            quality_json = str(quality_flags)[:400]
        else:
            # 单条即时标记：只查该票当日行情，缺表/异常时回退 CLEAN，不阻塞落库
            try:
                from data.data_quality_flags import build_signal_quality_flags

                quality_json = json.dumps(
                    build_signal_quality_flags(
                        ts_code,
                        biz_iso,
                        name=it.get("name"),
                        row={
                            "close": push_price,
                            "pre_close": it.get("pre_close"),
                        },
                    ),
                    ensure_ascii=False,
                )
            except Exception:
                quality_json = json.dumps(["CLEAN"], ensure_ascii=False)

        # === V29 风控点位（来自 core/exit_strategy.build_exit_plan 或 item 直传） ===
        exit_plan = it.get("exit_plan") if isinstance(it.get("exit_plan"), dict) else {}
        stop_loss_price = _first_present(
            exit_plan, ("stop_loss_price",)
        )
        if stop_loss_price is None:
            stop_loss_price = _first_present(it, ("stop_loss_price", "auto_stop_loss"))
        stop_loss_price = _safe_float(stop_loss_price, 0.0) or None
        take_profit_half = _first_present(exit_plan, ("take_profit_half_price",))
        take_profit_full = _first_present(exit_plan, ("take_profit_full_price",))
        take_profit_full = _first_present(
            {"v": take_profit_full}, ("v",)
        ) if take_profit_full is None else take_profit_full
        if take_profit_full is None:
            take_profit_full = _first_present(it, ("take_profit_full_price", "auto_take_profit"))
        max_hold_days = _first_present(exit_plan, ("max_hold_days",))
        if max_hold_days is None:
            max_hold_days = _first_present(it, ("max_hold_days",))
        try:
            max_hold_days = int(float(max_hold_days)) if max_hold_days is not None else None
        except Exception:
            max_hold_days = None

        stop_loss_pct = it.get("stop_loss_pct")
        if stop_loss_pct is None:
            if stop_loss_price and push_price > 0:
                stop_loss_pct = round(
                    (float(stop_loss_price) - float(push_price)) / float(push_price) * 100.0, 4
                )
            else:
                stop_loss_pct = None

        sid = _next_id(db_conn, "signal_log")
        date_iso = biz_iso
        date_compact = _biz
        rows.append({
            "id": sid,
            "signal_uid": f"{date_compact}-{pool}-{ts_code}",
            "log_date": date_iso,
            # 【V29 修复】主键列 trade_date 必须与生产库既有历史行同格式。
            # 历史写入器曾产出 '20261012'，而 data/db_core.save_df_to_sql
            # 规范化成 '2026-10-12'；两者混用会让同一只票同一天被判成两条不同记录
            # （ON CONFLICT (trade_date, pool, ts_code) 去重失效）。
            # 这里统一写 ISO 口径，log_date 仍是 DATE 列不受影响。
            "trade_date": date_iso,
            "ts_code": ts_code,
            "name": str(it.get("name") or ""),
            "pool": str(pool),
            "strategy": (
                strats if isinstance(strats, str)
                else ("|".join(str(s) for s in strats) if isinstance(strats, (list, tuple)) else "")
            ),
            "strategy_ids": json.dumps(atomic_ids, ensure_ascii=False),
            "strategy_low_conf": bool(len(atomic_ids) == 0),
            "strategies": strat_json,
            "score": _safe_float(it.get("score"), 0.0),
            "pool_score": _safe_float(it.get("score"), 0.0),
            "burst_score": _safe_float(it.get("burst_score", it.get("score")), 0.0),
            "regime": str(it.get("regime") or ""),
            "score_breakdown": str(it.get("score_breakdown") or ""),
            "limit_times": str(it.get("limit_times") or ""),
            "forecast_type": str(it.get("forecast_type") or ""),
            "push_time": now_iso,
            "push_price": push_price,
            "pre_close": _safe_float(it.get("pre_close"), 0.0),
            "rank_in_pool": int(_safe_float(it.get("rank"), 0)),
            "is_observation": bool(it.get("observation", False) or force_observation),
            "pushed": bool(it.get("pushed", False)),
            "entry_basis": str(it.get("entry_basis") or f"push_price:{pool}"),
            "data_quality_flags": quality_json,
            "exit_template": str(exit_plan.get("template") or it.get("exit_template") or ""),
            "suggested_position": str(it.get("suggested_position") or it.get("建议仓位") or ""),
            "stop_loss_price": stop_loss_price,
            "stop_loss_pct": stop_loss_pct,
            "take_profit_half_price": _safe_float(take_profit_half, 0.0) or None,
            "take_profit_full_price": _safe_float(take_profit_full, 0.0) or None,
            "max_hold_days": max_hold_days,
            "remark": str(it.get("remark") or ""),
            "red_card_blocked": str(it.get("red_card_blocked") or ""),
            "created_at": now_iso,
        })
        try:
            from core.observation.passport import make_passport, record_passport
            from core.observation.evidence import record_evidence
            _flags = []
            try:
                _flags = json.loads(quality_json) if isinstance(quality_json, str) else quality_json
            except Exception:
                _flags = []
            _pp = it.get("data_passport") if isinstance(it.get("data_passport"), dict) else make_passport(
                source=str(it.get("source") or f"signal:{pool}"),
                trade_date=date_iso,
                source_time=str(it.get("source_time") or now_iso),
                fetched_at=now_iso,
                coverage_ratio=it.get("data_coverage_ratio", it.get("coverage_ratio")),
                fallback_used=bool(it.get("fallback_used")),
                missing_fields=it.get("missing_fields") or [],
                missing_reason=str(it.get("missing_reason") or ""),
                quality_flags=_flags,
                stale=bool(it.get("stale") or it.get("data_stale")),
            )
            _uid = str(rows[-1]["signal_uid"])
            record_passport("signal", _pp, key=_uid)
            record_evidence(_uid, "candidate", evidence={"data_passport": _pp}, version=1)
        except Exception:
            pass

    if not rows:
        return 0

    df = pd.DataFrame(rows)
    try:
        db_conn.register("_df_signal_log", df)
        # 【V29 修复】原先为「先 DELETE 同日同池整批、再 INSERT *」：
        #   1) DELETE 会把同池其它票/其它时刻的记录整批抹掉（数据丢失）
        #   2) SELECT * 依赖列序，与旧表结构不一致时直接 Binder Error
        # 现在改为显式列名插入 + 按业务键做幂等去重（同日同池同票只保留最新一次）
        cols = ", ".join(f'"{c}"' for c in _SIGNAL_LOG_COLUMNS)
        sel = ", ".join(_SIGNAL_LOG_COLUMNS)
        upd = ", ".join(f'"{c}" = EXCLUDED."{c}"' for c in _UPSERT_UPDATE_COLUMNS)
        db_conn.execute(
            f"INSERT INTO signal_log ({cols}) "
            f"SELECT {sel} FROM _df_signal_log "
            f"ON CONFLICT (trade_date, pool, ts_code) DO UPDATE SET {upd}"
        )
        db_conn.unregister("_df_signal_log")
        # 【上线前修复 2026-10-18】UPSERT 冲突时 DuckDB 保留旧行 id，内存里的新 sid 会失配。
        # 回写真实持久化 id，否则 signal_strategy_ledger 会指向别的信号（生产已出现 41 行错配）。
        _resync_persisted_ids(db_conn, rows)
        _sync_ledger_from_rows(db_conn, rows)
        logger.info("[signal_log] 写入 %d 条 %s 记录 (business_date=%s)", len(rows), pool, biz_iso)
        return len(rows)
    except Exception as e:
        logger.warning("[signal_log] 写入失败 %s: %s", pool, e)
        try:
            db_conn.unregister("_df_signal_log")
        except Exception:
            pass
        return 0


def _resync_persisted_ids(db_conn, rows: List[Dict[str, Any]]) -> int:
    '''
    【上线前修复 2026-10-18】把内存行的 id 换成 signal_log 里真实持久化的 id。

    背景：signal_log 主键是 (trade_date, pool, ts_code)，同一天同池同票重复写信号时
    ON CONFLICT DO UPDATE 会更新旧行并保留旧 id，而调用方拿到的仍是新分配的 sid，
    导致 signal_strategy_ledger.log_id 指向另一条真实信号（生产已污染 41 行）。
    任何异常吞掉，返回 0 表示未修正（不影响 signal_log 本身已落库）。
    '''
    if not rows or db_conn is None:
        return 0
    try:
        keys = []
        for r in rows:
            td, pool_, code = r.get("trade_date"), r.get("pool"), r.get("ts_code")
            if td is None or not pool_ or not code:
                continue
            keys.append((str(td), str(pool_), str(code)))
        if not keys:
            return 0
        df_keys = pd.DataFrame(keys, columns=["trade_date", "pool", "ts_code"])
        db_conn.register("_df_sigkey", df_keys)
        try:
            got = db_conn.execute(
                "SELECT k.trade_date, k.pool, k.ts_code, s.id "
                "FROM _df_sigkey k "
                "LEFT JOIN signal_log s "
                "ON s.trade_date = k.trade_date AND s.pool = k.pool AND s.ts_code = k.ts_code"
            ).fetchall()
        finally:
            db_conn.unregister("_df_sigkey")
        real = {}
        for td, pool_, code, sid in got:
            if sid is None:
                continue
            real[(str(td), str(pool_), str(code))] = int(sid)
        fixed = 0
        for r in rows:
            key = (str(r.get("trade_date")), str(r.get("pool")), str(r.get("ts_code")))
            sid = real.get(key)
            if sid is not None and r.get("id") != sid:
                r["id"] = sid
                fixed += 1
        if fixed:
            logger.info("[signal_log] 回写真实持久化 id %d 条（UPSERT 保留旧 id 修正）", fixed)
        return fixed
    except Exception as e:
        logger.warning("[signal_log] 回写真实 id 失败（ledger 可能失配）: %s", e)
        return 0


def write_strategy_ledger(db_conn, rows: List[Dict[str, Any]]) -> int:
    """
    写入原子战法明细账本 signal_strategy_ledger（幂等，按 signal_uid+strategy_id 去重）。

    rows 每条至少含：signal_uid / log_id / log_date / ts_code / pool / strategy_id
    任何异常吞掉返回 0（调用点在推送主链路）。
    """
    if not rows or db_conn is None:
        return 0
    try:
        ensure_schema(db_conn)
    except Exception:
        pass
    prepared = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        sid = str(r.get("strategy_id") or "").strip()
        if not sid:
            continue
        prepared.append({
            "signal_uid": str(r.get("signal_uid") or ""),
            "log_id": r.get("log_id"),
            "log_date": r.get("log_date"),
            "ts_code": str(r.get("ts_code") or ""),
            "pool": str(r.get("pool") or ""),
            "strategy_id": sid,
            "strategy_label": str(r.get("strategy_label") or ""),
            "pool_score": r.get("pool_score"),
            "push_price": r.get("push_price"),
            "is_observation": r.get("is_observation"),
            "pushed": r.get("pushed"),
            "data_quality_flags": r.get("data_quality_flags"),
            "created_at": str(r.get("created_at") or ""),
        })
    if not prepared:
        return 0
    try:
        df = pd.DataFrame(prepared)
        # 表内先去重：同一批 rows 里可能同时来自
        # signal_log 新写 + ledger 历史回填，二者的
        # (signal_uid, strategy_id) 完全重合。
        # 原实现只做 NOT EXISTS 相对 signal_strategy_ledger 的判重，
        # 不能阻止批内互相重复。
        df = df.drop_duplicates(subset=["signal_uid", "strategy_id"], keep="first")
        if df.empty:
            return 0
        prepared = df.to_dict("records")
        cols = ", ".join('"%s"' % c for c in df.columns)
        plain = ", ".join(df.columns)
        db_conn.register("_df_ledger", df)
        db_conn.execute(
            f"INSERT INTO signal_strategy_ledger ({cols}) "
            f"SELECT {plain} FROM _df_ledger l "
            f"WHERE NOT EXISTS (SELECT 1 FROM signal_strategy_ledger x "
            f"WHERE x.signal_uid = l.signal_uid AND x.strategy_id = l.strategy_id)"
        )
        db_conn.unregister("_df_ledger")
        return len(prepared)
    except Exception as e:
        logger.warning("[signal_ledger] 写入失败: %s", e)
        try:
            db_conn.unregister("_df_ledger")
        except Exception:
            pass
        return 0


def read_signal_log_for_date(db_conn, log_date: str, pool: Optional[str] = None) -> pd.DataFrame:
    """读取某日（可选池）的推送记录，便于 T+N 回看。"""
    sql = "SELECT * FROM signal_log WHERE log_date = ?"
    params: List[Any] = [log_date]
    if pool:
        sql += " AND pool = ?"
        params.append(pool)
    sql += " ORDER BY rank_in_pool ASC"
    try:
        return db_conn.execute(sql, params).df()
    except Exception as e:
        logger.warning("read_signal_log_for_date 失败: %s", e)
        return pd.DataFrame()
