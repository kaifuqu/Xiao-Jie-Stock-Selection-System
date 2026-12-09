# -*- coding: utf-8 -*-
"""
【V26.88+9-24】A 股特色扩展数据源同步器

背景：
- V26.88 后 data/a_share_extra_sync.py 被删除，原离线 ETL 路由空缺。
- HiThink 19:46 同步的 6 张表（hithink_special_*）覆盖涨停/炸板/热度/龙虎榜简版，
  但不覆盖 margin / top_list / block_trade / share_float / hk_hold / hsgt_top10 这些
  完整 Tushare 字段，需要单独同步到 margin_data / longhubang_data / block_trade_data /
  unlock_schedule / northbound_holding / northbound_flow 六张事实表，用于：
  - UI 上 A 股特色看板的状态展示
  - a_share_capital_flow / a_share_market_features 维度的可选增强输入（默认关闭）

设计：
- init_or_ensure_tables(): 幂等 CREATE TABLE（仅当缺表时，schema 见 _TABLE_SCHEMAS）
- 每个 sync_*(): 取近 N 日 Tushare 数据 → df → 手工 INSERT VALUES（按行）
- 注意：不能用 con.register + INSERT INTO ... SELECT 的快速写法。DuckDB Python 的
  register_df path 在 AS SELECT 时把列名替换为位置 0/1/2/...，会导致下游 MAX("trade_date")
  失败。本模块全部走手工 VALUES 路径。

【调用示例】
    from data.a_share_extra_sync import sync_all_a_share_extras
    result = sync_all_a_share_extras(days=10)
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

import pandas as pd

logger = logging.getLogger(__name__)

# ----------------------------------------------------------------------
# 表 schema（与 Tushare 返回字段一致）
# ----------------------------------------------------------------------
_TABLE_SCHEMAS: Dict[str, str] = {
    "margin_data":        '(trade_date VARCHAR, exchange_id VARCHAR, rzye DOUBLE, rzmre DOUBLE, rzche DOUBLE, rqye DOUBLE, rqmcl DOUBLE, rzrqye DOUBLE, rqyl DOUBLE)',
    "longhubang_data":    '(trade_date VARCHAR, ts_code VARCHAR, name VARCHAR, close DOUBLE, pct_change DOUBLE, turnover_rate DOUBLE, amount DOUBLE, l_sell DOUBLE, l_buy DOUBLE, l_amount DOUBLE, net_amount DOUBLE, net_rate DOUBLE, amount_rate DOUBLE, float_values DOUBLE, reason VARCHAR)',
    "block_trade_data":   '(ts_code VARCHAR, trade_date VARCHAR, price DOUBLE, vol DOUBLE, amount DOUBLE, buyer VARCHAR, seller VARCHAR)',
    "unlock_schedule":    '(ts_code VARCHAR, ann_date VARCHAR, float_date VARCHAR, float_share DOUBLE, float_ratio DOUBLE, holder_name VARCHAR, share_type VARCHAR)',
    "northbound_holding": '(code VARCHAR, trade_date VARCHAR, ts_code VARCHAR, name VARCHAR, vol DOUBLE, ratio DOUBLE, exchange VARCHAR)',
    "northbound_flow":    '(trade_date VARCHAR, ts_code VARCHAR, name VARCHAR, close DOUBLE, change DOUBLE, rank INTEGER, market_type VARCHAR, amount DOUBLE, net_amount DOUBLE, buy DOUBLE, sell DOUBLE)',
}

_ORDERED_COLS: Dict[str, List[str]] = {
    'margin_data':        ['trade_date','exchange_id','rzye','rzmre','rzche','rqye','rqmcl','rzrqye','rqyl'],
    'longhubang_data':    ['trade_date','ts_code','name','close','pct_change','turnover_rate','amount','l_sell','l_buy','l_amount','net_amount','net_rate','amount_rate','float_values','reason'],
    'block_trade_data':   ['ts_code','trade_date','price','vol','amount','buyer','seller'],
    'unlock_schedule':    ['ts_code','ann_date','float_date','float_share','float_ratio','holder_name','share_type'],
    'northbound_holding': ['code','trade_date','ts_code','name','vol','ratio','exchange'],
    'northbound_flow':    ['trade_date','ts_code','name','close','change','rank','market_type','amount','net_amount','buy','sell'],
}

_TABLES_READY = False


def init_or_ensure_tables() -> None:
    """幂等建表：仅当表不存在时 CREATE TABLE。"""
    global _TABLES_READY
    if _TABLES_READY:
        return
    try:
        from data.db_core import get_conn
        con = get_conn()
        if con is None:
            logger.warning("[a_share_extra_sync] 无法获得 DuckDB 连接，跳过建表")
            return
        for tbl, schema in _TABLE_SCHEMAS.items():
            try:
                exists = con.execute(
                    f"SELECT COUNT(*) FROM information_schema.tables WHERE table_name='{tbl}'"
                ).fetchone()[0]
                if exists:
                    continue
                con.execute(f'CREATE TABLE IF NOT EXISTS "{tbl}" {schema}')
                logger.info(f"[a_share_extra_sync] CREATE TABLE {tbl}")
            except Exception as e:
                logger.debug(f"[a_share_extra_sync] CREATE {tbl} 失败: {e}")
        _TABLES_READY = True
    except Exception as e:
        logger.warning(f"[a_share_extra_sync] init_or_ensure_tables 失败: {e}")


# ----------------------------------------------------------------------
# 同步器
# ----------------------------------------------------------------------
def _recent_trade_dates(days: int) -> List[str]:
    out = []
    today = datetime.now()
    for i in range(days):
        d = today - timedelta(days=i)
        out.append(d.strftime("%Y%m%d"))
    return out


def _safe_call(pro_api, attr_name: str, **kwargs) -> Optional[pd.DataFrame]:
    fn = getattr(pro_api, attr_name, None)
    if fn is None:
        return None
    try:
        df = fn(**kwargs)
    except Exception as e:
        logger.debug(f"[a_share_extra_sync] {attr_name} 失败: {e}")
        return None
    if df is None:
        return None
    if isinstance(df, list) and df:
        df = pd.DataFrame(df)
    if not isinstance(df, pd.DataFrame) or df.empty:
        return None
    return df


def _coerce(v):
    if pd.isna(v):
        return None
    if isinstance(v, bool):
        return str(v)
    if isinstance(v, int):
        return int(v)
    if isinstance(v, float):
        return float(v)
    return str(v)


def _write_df_to_table(con, table_name: str, df: pd.DataFrame, cols: List[str]) -> int:
    """按行 INSERT INTO VALUES，写入从 df 中存在的列。
    【V26.88+9-27 修复 DS-P1-14】先对 df 按「trade_date + ts_code/exchange_id/code」去重，
    然后改用 INSERT ... ON CONFLICT / DO NOTHING 或 WHERE NOT EXISTS 兜底，
    避免同 (trade_date, ts_code) 重复拉取（如 daemon 重入时段）时主键冲突。
    业务主键定义：trade_date + 关键识别列（按表名映射）→ 写入前自动去重。
    """
    if df is None or df.empty:
        return 0
    keep = [c for c in cols if c in df.columns]
    # 【DS-P1-14】1) DataFrame 内去重：按 trade_date + 任一关键识别列
    _dedup_keys = ["trade_date", "ts_code"]  # default
    if table_name == "margin_data":
        _dedup_keys = ["trade_date", "exchange_id"]
    elif table_name == "block_trade_data":
        _dedup_keys = ["trade_date", "ts_code", "price"]
    elif table_name == "unlock_schedule":
        _dedup_keys = ["ann_date", "ts_code", "holder_name"]
    elif table_name == "northbound_holding":
        _dedup_keys = ["trade_date", "code"]
    elif table_name == "northbound_flow":
        _dedup_keys = ["trade_date", "ts_code", "rank"]
    _dedup_keys = [k for k in _dedup_keys if k in df.columns]
    if _dedup_keys and len(_dedup_keys) >= 1:
        before = len(df)
        df = df.drop_duplicates(subset=_dedup_keys, keep="last")
        if len(df) < before:
            logger.debug(
                "[a_share_extra_sync] %s 去重 %s → %s 行（df 内部重复）",
                table_name, before, len(df),
            )
    if df.empty:
        return 0
    placeholders = ', '.join(['?'] * len(cols))
    cols_list = ', '.join(f'"{c}"' for c in cols)
    # 幂等去重子句：按业务主键组合过滤已入库行。
    # DuckDB 7.x 支持 INSERT INTO ... ON CONFLICT 但需要 PK，这里改用 WHERE NOT EXISTS 兼容无 PK 旧表。
    _pk_cols = _dedup_keys if _dedup_keys else ["trade_date"]
    _pk_where = " AND ".join([f'"{k}" = ?' for k in _pk_cols])
    n_ok = 0
    n_skipped = 0
    for _, row in df.iterrows():
        vals = [_coerce(row[c]) if c in df.columns else None for c in cols]
        try:
            # 先 select 一下，避免重复 INSERT（表 schema 通常缺 PK）
            exists = con.execute(
                f'SELECT 1 FROM "{table_name}" WHERE {_pk_where} LIMIT 1',
                [_coerce(row[k]) if k in df.columns else None for k in _pk_cols],
            ).fetchone()
            if exists:
                n_skipped += 1
                continue
            con.execute(
                f'INSERT INTO "{table_name}" ({cols_list}) VALUES ({placeholders})',
                vals,
            )
            n_ok += 1
        except Exception as e:
            logger.debug(f"[a_share_extra_sync] insert fail: {e}")
            continue
    if n_skipped:
        logger.debug(
            "[a_share_extra_sync] %s 已存在跳过 %s 行",
            table_name, n_skipped,
        )
    return n_ok


def _sync_one(pro_api, table_name: str, fn_name: str, kw_field: str, trade_dates: List[str]) -> int:
    """同步一张表：调用 pro.<fn_name>(**{kw_field: td}) 多次。"""
    try:
        from data.db_core import get_conn
        con = get_conn()
        if con is None:
            return 0
    except Exception:
        return 0
    cols = _ORDERED_COLS[table_name]
    total = 0
    for td in trade_dates:
        df = _safe_call(pro_api, fn_name, **{kw_field: td})
        if df is None:
            continue
        n = _write_df_to_table(con, table_name, df, cols)
        total += n
    return total


def sync_margin_data(pro_api, trade_dates: List[str]) -> int:
    return _sync_one(pro_api, "margin_data", "margin", "trade_date", trade_dates)


def sync_longhubang_data(pro_api, trade_dates: List[str]) -> int:
    return _sync_one(pro_api, "longhubang_data", "top_list", "trade_date", trade_dates)


def sync_block_trade_data(pro_api, trade_dates: List[str]) -> int:
    return _sync_one(pro_api, "block_trade_data", "block_trade", "trade_date", trade_dates)


def sync_unlock_schedule(pro_api, trade_dates: List[str]) -> int:
    """share_float 接口按 ann_date 查询，含义为公告日。"""
    return _sync_one(pro_api, "unlock_schedule", "share_float", "ann_date", trade_dates)


def sync_northbound_holding(pro_api, trade_dates: List[str]) -> int:
    """【V26.88+10-18 退役】hk_hold 是 hk_vol 的唯一来源，随 hk_vol 一并下线。

    保留函数与目标表仅用于旧库/旧调用方兼容，不再发起任何 Tushare 请求。
    """
    return 0

def sync_northbound_flow(pro_api, trade_dates: List[str]) -> int:
    return _sync_one(pro_api, "northbound_flow", "hsgt_top10", "trade_date", trade_dates)


def sync_all_a_share_extras(days: int = 10) -> Dict[str, Any]:
    """
    主入口：按 days 取最近 N 个自然日的 6 张表数据并落库。
    Returns:
        {"ok": bool, "rows": {...}, "error": Optional[str]}
    """
    init_or_ensure_tables()
    try:
        # 【V26.88+10-14】复用懒初始化单例
        from data.fetcher._client import _ensure_pro_initialized
        pro = _ensure_pro_initialized()
    except Exception as e:
        return {"ok": False, "rows": {}, "error": f"ensure_pro_initialized fail: {e}"}
    if pro is None:
        return {"ok": False, "rows": {}, "error": "Tushare not configured"}

    trade_dates = _recent_trade_dates(days)
    result_rows: Dict[str, int] = {}

    try:
        result_rows["margin_data"] = sync_margin_data(pro, trade_dates)
    except Exception as e:
        logger.debug(f"[a_share_extra_sync] margin 异常: {e}")
    try:
        result_rows["longhubang_data"] = sync_longhubang_data(pro, trade_dates)
    except Exception as e:
        logger.debug(f"[a_share_extra_sync] longhubang 异常: {e}")
    try:
        result_rows["block_trade_data"] = sync_block_trade_data(pro, trade_dates)
    except Exception as e:
        logger.debug(f"[a_share_extra_sync] block_trade 异常: {e}")
    try:
        result_rows["unlock_schedule"] = sync_unlock_schedule(pro, trade_dates)
    except Exception as e:
        logger.debug(f"[a_share_extra_sync] unlock 异常: {e}")
    try:
        result_rows["northbound_holding"] = sync_northbound_holding(pro, trade_dates)
    except Exception as e:
        logger.debug(f"[a_share_extra_sync] northbound_holding 异常: {e}")
    try:
        result_rows["northbound_flow"] = sync_northbound_flow(pro, trade_dates)
    except Exception as e:
        logger.debug(f"[a_share_extra_sync] northbound_flow 异常: {e}")

    logger.info(f"[a_share_extra_sync] sync_all ok, rows={result_rows}")
    return {"ok": True, "rows": result_rows, "error": None}


if __name__ == "__main__":
    out = sync_all_a_share_extras(days=10)
    for k, v in out.items():
        print(f"  {k}: {v}")
