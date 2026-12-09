# -*- coding: utf-8 -*-
"""
小杰系统 V26.88+ — HiThink 特色数据同步器
=======================================

【特色数据覆盖】
  - 涨停/跌停/炸板/连板天梯（special_data_*）
  - 龙虎榜（覆盖全部/机构榜/游资榜）
  - 热股榜 + 历史热股榜
  - 个股异动原因
  - 飙升热榜
  - 集合竞价快照

【策略】
  - 完全独立于 Tushare 增量管道（不影响现有 sync_history）
  - 每日凌晨触发一次同步（固化时间 17:00-18:00 收盘后）
  - 数据落库到独立 hithink_special_ 前缀的 DuckDB 表
  - 后期按需合并到现有 a_share_extra_sync 表

【表结构设计原则】
  - 与 HiThink 原始字段对齐（避免复杂度）
  - 主键：trade_date + ts_code（或专用字段）
  - 配套 _update_time 字段，便于数据治理

【调用方式】
    from data.hithink_special_sync import sync_special_today, sync_all_special
    sync_special_today()       # 同步今日特色数据
    sync_all_special(days=30)  # 回填 30 天
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional

import pandas as pd

from data.hithink_client import HithinkClient

logger = logging.getLogger(__name__)

BJ_TZ = timezone(timedelta(hours=8))

# ==================== 表结构（独立 hithink_ 前缀）====================

HITHINK_SPECIAL_TABLES = {
    "hithink_special_limit_up_pool": {
        "ts_code": "VARCHAR",
        "name": "VARCHAR",
        "trade_date": "DATE",
        "limit_up_time": "TIMESTAMP",
        "continuous_limit_days": "INT",
        "seal_amount": "DOUBLE",        # 封单金额
        "open_times": "INT",            # 开板次数
        "industry": "VARCHAR",
        "_update_time": "TIMESTAMP",
    },
    "hithink_special_limit_down_pool": {
        "ts_code": "VARCHAR",
        "name": "VARCHAR",
        "trade_date": "DATE",
        "limit_down_time": "TIMESTAMP",
        "continuous_limit_down_days": "INT",
        "industry": "VARCHAR",
        "_update_time": "TIMESTAMP",
    },
    "hithink_special_limit_break_pool": {
        # 涨停炸板池
        "ts_code": "VARCHAR",
        "name": "VARCHAR",
        "trade_date": "DATE",
        "limit_up_time": "TIMESTAMP",
        "break_time": "TIMESTAMP",     # 炸板时间
        "break_price": "DOUBLE",
        "industry": "VARCHAR",
        "_update_time": "TIMESTAMP",
    },
    "hithink_special_limit_up_ladder": {
        # 涨停天梯（连板高度矩阵）
        "trade_date": "DATE",
        "continuous_days": "INT",       # 连板高度（1板、2板、3板...）
        "stock_count": "INT",
        "stock_codes": "VARCHAR",       # 该高度所有股票代码（逗号分隔）
        "_update_time": "TIMESTAMP",
    },
    "hithink_special_hot_stock_list": {
        # 热股榜
        "snapshot_time": "TIMESTAMP",
        "rank": "INT",
        "ts_code": "VARCHAR",
        "name": "VARCHAR",
        "heat_score": "DOUBLE",         # 热度评分
        "_update_time": "TIMESTAMP",
    },
    "hithink_special_hot_stock_history": {
        # 历史热股榜（按自然日）
        "trade_date": "DATE",
        "rank": "INT",
        "ts_code": "VARCHAR",
        "name": "VARCHAR",
        "heat_score": "DOUBLE",
        "_update_time": "TIMESTAMP",
    },
    "hithink_special_dragon_tiger_list": {
        # 龙虎榜（覆盖全部、机构榜、游资榜）
        "trade_date": "DATE",
        "rank_type": "VARCHAR",        # 'all' / 'institution' / 'speculator'
        "ts_code": "VARCHAR",
        "name": "VARCHAR",
        "broker": "VARCHAR",           # 营业部
        "side_type": "VARCHAR",        # 'buy' / 'sell'
        "buy_amount": "DOUBLE",
        "sell_amount": "DOUBLE",
        "net_amount": "DOUBLE",
        "reason": "VARCHAR",
        "_update_time": "TIMESTAMP",
    },
    "hithink_special_anomaly_analysis": {
        # 个股异动原因
        "trade_date": "DATE",
        "ts_code": "VARCHAR",
        "name": "VARCHAR",
        "anomaly_type": "VARCHAR",    # 'limit_up' / 'big_volume' 等
        "description": "VARCHAR",     # 异动描述
        "_update_time": "TIMESTAMP",
    },
    "hithink_special_skyrocket_list": {
        # 飙升榜
        "snapshot_time": "TIMESTAMP",
        "rank": "INT",
        "ts_code": "VARCHAR",
        "name": "VARCHAR",
        "change_pct": "DOUBLE",
        "volume_ratio": "DOUBLE",
        "industry": "VARCHAR",
        "_update_time": "TIMESTAMP",
    },
    "hithink_special_auction_snapshot": {
        # 集合竞价快照
        "trade_date": "DATE",
        "ts_code": "VARCHAR",
        "auction_open": "DOUBLE",
        "auction_close": "DOUBLE",
        "auction_amount": "DOUBLE",
        "weighted_price": "DOUBLE",
        "unmatched_buy": "DOUBLE",
        "unmatched_sell": "DOUBLE",
        "_update_time": "TIMESTAMP",
    },
}


def ensure_hithink_special_tables(con) -> bool:
    """确保 HiThink 特色表存在（若不存在则创建）。"""
    try:
        for table_name, schema in HITHINK_SPECIAL_TABLES.items():
            existing = con.execute(
                f"SELECT COUNT(*) FROM information_schema.tables WHERE table_name = '{table_name}'"
            ).fetchone()[0]
            if existing == 0:
                cols = ", ".join([f"{col} {dtype}" for col, dtype in schema.items()])
                con.execute(f"CREATE TABLE {table_name} ({cols})")
                logger.info(f"创建表 {table_name}")
        return True
    except Exception as e:
        logger.error(f"ensure_hithink_special_tables 失败: {e}")
        return False


# ==================== 工具函数 ====================

def _now_bj_naive() -> datetime:
    return datetime.now(BJ_TZ).replace(tzinfo=None)


def _date_ms_to_date_str(date_ms: Optional[int]) -> Optional[str]:
    """毫秒时间戳 → 'YYYY-MM-DD'"""
    if date_ms is None or date_ms == 0:
        return None
    try:
        return datetime.fromtimestamp(date_ms / 1000.0, tz=BJ_TZ).strftime("%Y-%m-%d")
    except Exception:
        return None


def _timestamp_to_dt(timestamp_ms_or_iso) -> Optional[str]:
    """毫秒时间戳 / ISO 字符串 → datetime（naive）"""
    if timestamp_ms_or_iso is None:
        return None
    try:
        if isinstance(timestamp_ms_or_iso, (int, float)):
            ts = float(timestamp_ms_or_iso)
            if ts > 1e12:  # 毫秒
                ts = ts / 1000.0
            return datetime.fromtimestamp(ts, tz=BJ_TZ).replace(tzinfo=None)
        if isinstance(timestamp_ms_or_iso, str):
            try:
                # ISO 字符串
                return datetime.fromisoformat(timestamp_ms_or_iso.replace("Z", "+00:00"))
            except Exception:
                pass
    except Exception:
        pass
    return None


# ==================== 同步函数 ====================

def _acquire_write_conn():
    """
    【V26.88+9-22】智能获取 DuckDB 写连接（两种形态）。
    返回: (conn, is_context_manager)
        - conn 是裸连接：调用方直接用即可，不要 close。
        - conn 是 context manager：调用方需要用 `with` 进入后获得裸连接。

    【V26.88+ 9-30 ST-P0-12 修复】原逻辑「优先复用 daemon 全局写单例」在子线程并发场景下
    会与主线程的 P3/扫描/同步读写共享同一句柄 → DuckDB 单写连接不允许并发事务 → 报
    "Connection Error: Connection already closed!"。hithink poller 是独立线程在后台跑，
    不再假设它能安全使用 daemon 单例，统一走短连接 context manager。
    这样每个调用方独占一个 DuckDB 写连接，与 daemon 全局连接完全隔离。
    """
    # 强制走短连接（context manager），不与 daemon 全局单例共享
    from data.db_core import get_write_conn
    return get_write_conn(), True


def _safe_save_df(
    con,
    table_name: str,
    df: pd.DataFrame,
    pk_cols: List[str],
) -> int:
    """保存 DataFrame 到 DuckDB 表，ON CONFLICT DO NOTHING 行为（INSERT OR IGNORE）。
    【V26.88+9-22】con 必须是裸 DuckDB 连接（短连接已 __enter__ 完成，或 daemon 全局单例）。

    【V26.88+9-27 修复 ST-P1-07】原实现是逐行 INSERT + 单行 except，单事务开销极大（涨停池 200 行
    就需要 200 次 commit 风格的独立 execute）。改用 register DataFrame + INSERT ... ON CONFLICT
    DO NOTHING 批量模式，与 db_core.save_df_to_sql 行为对齐：
      1) DataFrame 内按 pk_cols 去重，避免同批内部重复触发 ON CONFLICT；
      2) 一次 INSERT 写入整批，单事务原子；
      3) 若目标表未声明主键（hithink_special_* 表多数无 PK），回退到原 INSERT VALUES 模式。
    """
    if df is None or df.empty:
        return 0
    try:
        df = df.where(pd.notnull(df), None)
        # 1) df 内部按主键去重，保留最后一条
        _dedup_keys = [k for k in pk_cols if k in df.columns]
        if _dedup_keys:
            before = len(df)
            df = df.drop_duplicates(subset=_dedup_keys, keep="last")
            if len(df) < before:
                logger.debug(
                    "[hithink_special_sync] %s df 内去重 %s → %s",
                    table_name, before, len(df),
                )
        if df.empty:
            return 0

        _tmp_view = f"_tmp_{table_name}"
        con.register(_tmp_view, df)
        try:
            cols = ", ".join([f'"{c}"' for c in df.columns])
            pk_clause = ", ".join([f'"{c}"' for c in _dedup_keys])

            # 2) 检查目标表是否已存在主键约束（pragma 表信息中 pk 字段非 0 即为 PK 列）
            _has_pk = False
            try:
                _tbl_info = con.execute(
                    "SELECT column_name FROM duckdb_columns() "
                    "WHERE table_name = ? AND is_primary_key",
                    [table_name],
                ).fetchall()
                _has_pk = bool(_tbl_info)
            except Exception:
                _has_pk = False

            if _has_pk and _dedup_keys:
                # 走 ON CONFLICT DO NOTHING，一次事务搞定
                con.execute(
                    f'INSERT INTO "{table_name}" ({cols}) '
                    f'SELECT {cols} FROM {_tmp_view} '
                    f'ON CONFLICT ({pk_clause}) DO NOTHING'
                )
            else:
                # 无主键：保留原 INSERT VALUES 兼容行为，但一次 execute 写完整批
                # （DuckDB executemany 通过一次 execute 传 list of tuple）
                _placeholders = ", ".join(["?"] * len(df.columns))
                _values_sql = f"INSERT INTO \"{table_name}\" ({cols}) VALUES ({_placeholders})"
                _rows_list = []
                for _, _row in df.iterrows():
                    if all(_row.get(c) is None for c in _dedup_keys):
                        continue
                    _rows_list.append([_row[c] for c in df.columns])
                if _rows_list:
                    con.executemany(_values_sql, _rows_list)
            return len(df)
        finally:
            try:
                con.unregister(_tmp_view)
            except Exception:
                pass
    except Exception as e:
        # 【ST-P0-13】原为 debug 级，导致整批写库失败（如 nan→INT32 转换）被静默吞掉，
        # 上层只见 summary 里返回 0 却无任何告警。升到 warning 并带表名。
        logger.warning(f"_safe_save_df 异常[{table_name}]: {type(e).__name__}: {e}")
        return 0


def sync_limit_up_pool(trade_date: Optional[str] = None) -> int:
    """
    同步涨停池。
    Args:
        trade_date: 'YYYY-MM-DD' 或 None（默认昨天/今天）
    """
    client = HithinkClient()
    if not client.is_enabled:
        return 0
    if trade_date is None:
        trade_date = _now_bj_naive().strftime("%Y-%m-%d")
    try:
        # date_ms 转换为毫秒
        dt = datetime.strptime(trade_date, "%Y-%m-%d").replace(tzinfo=BJ_TZ)
        date_ms = int(dt.timestamp() * 1000)
        df = client.special_data_limit_up_pool(date_ms=date_ms, size=200)
        if df is None or df.empty:
            return 0
        # 字段映射（HiThink 原始字段 → 库表字段）
        out = pd.DataFrame()
        out["ts_code"] = df.get("thscode") if "thscode" in df.columns else df.get("ts_code")
        out["name"] = df.get("name")
        out["trade_date"] = trade_date
        # 【V26.88+9-22】limit_up_time 在某些交易日缺列，None.apply 不报错
        if "limit_up_time" in df.columns:
            out["limit_up_time"] = df["limit_up_time"].apply(_timestamp_to_dt)
        else:
            out["limit_up_time"] = None
        out["continuous_limit_days"] = df.get("continue_day_cnt") if "continue_day_cnt" in df.columns else df.get("continuous_limit_days")
        out["seal_amount"] = df.get("seal_money") if "seal_money" in df.columns else df.get("seal_amount")
        out["open_times"] = df.get("open_times")
        out["industry"] = df.get("industry")
        out["_update_time"] = datetime.now(BJ_TZ).replace(tzinfo=None)
        # 筛除 ts_code 为空的
        out = out[out["ts_code"].notna()]
        # 【ST-P0-13 修复】HiThink 整型字段常见 NaN（如 open_times 仅炸板股有值）。
        # float64 的 nan 绑定到 INT32 参数会抛 ConversionException，而 _safe_save_df
        # 的 except 只打 debug 日志 → 整批静默丢数（表现为 limit_up_pool 恒为 0）。
        # 统一转成 pandas nullable Int64（缺失值=pd.NA），DuckDB 可正常写 NULL。
        for _int_col in ("continuous_limit_days", "open_times"):
            if _int_col in out.columns:
                out[_int_col] = pd.to_numeric(out[_int_col], errors="coerce").astype("Int64")
        if out.empty:
            return 0
        from data.hithink_special_sync import _acquire_write_conn
        con, is_ctx = _acquire_write_conn()
        if is_ctx:
            with con as _c:
                return _safe_save_df(
                    _c, "hithink_special_limit_up_pool", out, ["trade_date", "ts_code"]
                )
        else:
            return _safe_save_df(
                con, "hithink_special_limit_up_pool", out, ["trade_date", "ts_code"]
            )
    except Exception as e:
        logger.warning(f"sync_limit_up_pool {trade_date} 失败: {type(e).__name__}: {e}")
        return 0


def sync_limit_down_pool(trade_date: Optional[str] = None) -> int:
    """同步跌停池。"""
    client = HithinkClient()
    if not client.is_enabled:
        return 0
    if trade_date is None:
        trade_date = _now_bj_naive().strftime("%Y-%m-%d")
    try:
        dt = datetime.strptime(trade_date, "%Y-%m-%d").replace(tzinfo=BJ_TZ)
        date_ms = int(dt.timestamp() * 1000)
        df = client.special_data_limit_down_pool(date_ms=date_ms, size=200)
        if df is None or df.empty:
            return 0
        out = pd.DataFrame()
        out["ts_code"] = df.get("thscode") if "thscode" in df.columns else df.get("ts_code")
        out["name"] = df.get("name")
        out["trade_date"] = trade_date
        out["limit_down_time"] = df.get("limit_down_time").apply(_timestamp_to_dt) if "limit_down_time" in df.columns else None
        out["continuous_limit_down_days"] = df.get("continuous_limit_down_days") if "continuous_limit_down_days" in df.columns else None
        out["industry"] = df.get("industry")
        out["_update_time"] = datetime.now(BJ_TZ).replace(tzinfo=None)
        out = out[out["ts_code"].notna()]
        # 【ST-P0-13】整型列 NaN → Int64（同 limit_up_pool，避免 nan 绑 INT32 抛异常静默丢数）
        for _int_col in ("continuous_limit_down_days",):
            if _int_col in out.columns:
                out[_int_col] = pd.to_numeric(out[_int_col], errors="coerce").astype("Int64")
        from data.hithink_special_sync import _acquire_write_conn
        con, is_ctx = _acquire_write_conn()
        if is_ctx:
            with con as _c:
                return _safe_save_df(
                    _c, "hithink_special_limit_down_pool", out, ["trade_date", "ts_code"]
                )
        else:
            return _safe_save_df(
                con, "hithink_special_limit_down_pool", out, ["trade_date", "ts_code"]
            )
    except Exception as e:
        logger.warning(f"sync_limit_down_pool {trade_date} 失败: {type(e).__name__}: {e}")
        return 0


def sync_hot_stock_list() -> int:
    """同步热股榜（实时）。"""
    client = HithinkClient()
    if not client.is_enabled:
        return 0
    try:
        df = client.special_data_hot_stock_list()
        if df is None or df.empty:
            return 0
        out = pd.DataFrame()
        out["snapshot_time"] = datetime.now(BJ_TZ).replace(tzinfo=None)
        out["rank"] = df.get("rank")
        out["ts_code"] = df.get("thscode") if "thscode" in df.columns else df.get("ts_code")
        out["name"] = df.get("name")
        out["heat_score"] = df.get("heat_score") if "heat_score" in df.columns else df.get("hot_score")
        out["_update_time"] = datetime.now(BJ_TZ).replace(tzinfo=None)
        out = out[out["ts_code"].notna()]
        from data.hithink_special_sync import _acquire_write_conn
        con, is_ctx = _acquire_write_conn()
        if is_ctx:
            with con as _c:
                _week_ago = datetime.now(BJ_TZ).replace(tzinfo=None) - pd.Timedelta(days=7)
                if hasattr(_week_ago, 'to_pydatetime'):
                    _week_ago = _week_ago.to_pydatetime()
                _c.execute(
                    "DELETE FROM hithink_special_hot_stock_list WHERE snapshot_time < ?",
                    [_week_ago],
                )
                return _safe_save_df(
                    _c, "hithink_special_hot_stock_list", out, ["snapshot_time", "ts_code"]
                )
        else:
            _week_ago = datetime.now(BJ_TZ).replace(tzinfo=None) - pd.Timedelta(days=7)
            if hasattr(_week_ago, 'to_pydatetime'):
                _week_ago = _week_ago.to_pydatetime()
            con.execute(
                "DELETE FROM hithink_special_hot_stock_list WHERE snapshot_time < ?",
                [_week_ago],
            )
            return _safe_save_df(
                con, "hithink_special_hot_stock_list", out, ["snapshot_time", "ts_code"]
            )
    except Exception as e:
        logger.warning(f"sync_hot_stock_list 失败: {type(e).__name__}: {e}")
        return 0


def sync_dragon_tiger_list(trade_date: Optional[str] = None) -> int:
    """同步龙虎榜。"""
    client = HithinkClient()
    if not client.is_enabled:
        return 0
    if trade_date is None:
        trade_date = _now_bj_naive().strftime("%Y-%m-%d")
    try:
        dt = datetime.strptime(trade_date, "%Y-%m-%d").replace(tzinfo=BJ_TZ)
        date_ms = int(dt.timestamp() * 1000)
        df = client.special_data_dragon_tiger_list(date_ms=date_ms)
        if df is None or df.empty:
            return 0
        out = pd.DataFrame()
        out["trade_date"] = trade_date
        out["rank_type"] = df.get("rank_type", "all")
        out["ts_code"] = df.get("thscode") if "thscode" in df.columns else df.get("ts_code")
        out["name"] = df.get("name")
        out["broker"] = df.get("broker")
        out["side_type"] = df.get("side_type") if "side_type" in df.columns else df.get("side")
        out["buy_amount"] = df.get("buy_amount")
        out["sell_amount"] = df.get("sell_amount")
        out["net_amount"] = df.get("net_amount") if "net_amount" in df.columns else df.get("net")
        out["reason"] = df.get("reason") if "reason" in df.columns else df.get("上榜原因")
        out["_update_time"] = datetime.now(BJ_TZ).replace(tzinfo=None)
        out = out[out["ts_code"].notna()]
        from data.hithink_special_sync import _acquire_write_conn
        con, is_ctx = _acquire_write_conn()
        if is_ctx:
            with con as _c:
                return _safe_save_df(
                    _c, "hithink_special_dragon_tiger_list", out, ["trade_date", "ts_code", "broker"]
                )
        else:
            return _safe_save_df(
                con, "hithink_special_dragon_tiger_list", out, ["trade_date", "ts_code", "broker"]
            )
    except Exception as e:
        logger.warning(f"sync_dragon_tiger_list {trade_date} 失败: {type(e).__name__}: {e}")
        return 0


def sync_anomaly_analysis(trade_date: Optional[str] = None) -> int:
    """同步个股异动原因。

    【V26.88+9-23 状态】HiThink 后端 special_data/anomaly-analysis 端点 404，
    按用户决策暂时下线。后续若 HiThink 上线该接口，重新启用即可。
    """
    return 0


def sync_skyrocket_list() -> int:
    """同步飙升热榜（每小时增量）。

    【V26.88+9-23 新增】盘中飙升股识别 - 大涨股池（>5%且量比>2）。
    字段对照:
      rank → rank
      thscode / ts_code → ts_code
      name → name
      pct_chg / change_pct → change_pct
      vol_ratio / volume_ratio → volume_ratio
      industry → industry
    """
    client = HithinkClient()
    if not client.is_enabled:
        return 0
    try:
        df = client.special_data_skyrocket_list()
        if df is None or df.empty:
            return 0
        out = pd.DataFrame()
        out["snapshot_time"] = datetime.now(BJ_TZ).replace(tzinfo=None)
        out["rank"] = df["rank"] if "rank" in df.columns else range(1, len(df) + 1)
        out["ts_code"] = df["thscode"] if "thscode" in df.columns else (df["ts_code"] if "ts_code" in df.columns else None)
        out["name"] = df["name"] if "name" in df.columns else None
        out["change_pct"] = df["pct_chg"] if "pct_chg" in df.columns else (df["change_pct"] if "change_pct" in df.columns else None)
        out["volume_ratio"] = df["vol_ratio"] if "vol_ratio" in df.columns else (df["volume_ratio"] if "volume_ratio" in df.columns else None)
        out["industry"] = df["industry"] if "industry" in df.columns else None
        out["_update_time"] = datetime.now(BJ_TZ).replace(tzinfo=None)
        out = out[out["ts_code"].notna()]
        from data.hithink_special_sync import _acquire_write_conn
        con, is_ctx = _acquire_write_conn()
        if is_ctx:
            with con as _c:
                return _safe_save_df(
                    _c, "hithink_special_skyrocket_list", out, ["snapshot_time", "ts_code"]
                )
        else:
            return _safe_save_df(
                con, "hithink_special_skyrocket_list", out, ["snapshot_time", "ts_code"]
            )
    except Exception as e:
        logger.warning(f"sync_skyrocket_list 失败: {type(e).__name__}: {e}")
        return 0


def sync_special_today() -> Dict[str, int]:
    """同步今日特色数据（一键调用）。"""
    summary: Dict[str, int] = {}
    # 【V26.88+9-23】先确保所有 HiThink 表已建（防御性）
    try:
        from data.hithink_special_sync import _acquire_write_conn as _acq
        _con, _is_ctx = _acq()
        if _is_ctx:
            with _con as _c:
                ensure_hithink_special_tables(_c)
        else:
            ensure_hithink_special_tables(_con)
    except Exception:
        logger.debug("ensure_hithink_special_tables (sync_special_today 入口) 跳过")
    try:
        # 1. 涨停池
        summary["limit_up_pool"] = sync_limit_up_pool()
        # 2. 跌停池
        summary["limit_down_pool"] = sync_limit_down_pool()
        # 3. 热股榜
        summary["hot_stock_list"] = sync_hot_stock_list()
        # 4. 龙虎榜
        summary["dragon_tiger_list"] = sync_dragon_tiger_list()
        # 5. 飙升热榜（HiThink 端点可用）
        summary["skyrocket_list"] = sync_skyrocket_list()
        # 6. 【V26.88+9-23 状态】个股异动分析 - HiThink 后端 404 暂时下线
        summary["anomaly_analysis"] = sync_anomaly_analysis()
    except Exception as e:
        logger.error(f"sync_special_today 异常: {e}")
    return summary


def sync_all_special(days: int = 30) -> Dict[str, Any]:
    """
    回填近 N 天特色数据。
    主要服务于新系统首次部署时的历史回填。
    """
    client = HithinkClient()
    if not client.is_enabled:
        return {"enabled": False}

    summary: Dict[str, Any] = {
        "start": datetime.now(BJ_TZ).isoformat(),
        "limit_up_pool": 0,
        "limit_down_pool": 0,
        "dragon_tiger_list": 0,
    }

    # 取交易日历
    try:
        cal_df = client.calendar_trading_days()
        if cal_df is None or cal_df.empty:
            logger.warning("HiThink calendar 返回空，回填停止")
            return summary
        # 取最近 days 个交易日
        if "date" in cal_df.columns:
            trading_days = sorted(cal_df["date"].astype(str).tolist())[-days:]
        elif "trade_date" in cal_df.columns:
            trading_days = sorted(cal_df["trade_date"].astype(str).tolist())[-days:]
        else:
            trading_days = []
    except Exception as e:
        logger.warning(f"取交易日历失败: {e}")
        return summary

    for td in trading_days:
        logger.info(f"回填 {td} ...")
        try:
            summary["limit_up_pool"] += sync_limit_up_pool(td)
            summary["limit_down_pool"] += sync_limit_down_pool(td)
            summary["dragon_tiger_list"] += sync_dragon_tiger_list(td)
            time.sleep(0.5)  # 避免限流
        except Exception as e:
            logger.warning(f"回填 {td} 失败: {e}")

    summary["end"] = datetime.now(BJ_TZ).isoformat()
    return summary


def ensure_tables_then_silent() -> None:
    """静默建表（启动时调用一次）。"""
    try:
        from data.hithink_special_sync import _acquire_write_conn
        con, is_ctx = _acquire_write_conn()
        if is_ctx:
            with con as _c:
                ensure_hithink_special_tables(_c)
        else:
            ensure_hithink_special_tables(con)
    except Exception as e:
        logger.debug(f"ensure_tables_then_silent 失败: {e}")


# ==================== 自检 ====================


def _self_test() -> int:
    print("[HiThinkSpecialSync] 自检 ...")

    # 1. 字段映射函数
    ts_now = _timestamp_to_dt(1737000000)  # 2025-01-16
    print(f"[OK] 时间戳转换: {ts_now}")

    # 2. HiThink 未启用时所有同步函数返回 0
    assert sync_limit_up_pool() == 0
    assert sync_limit_down_pool() == 0
    assert sync_hot_stock_list() == 0
    assert sync_dragon_tiger_list() == 0
    print("[OK] HiThink 未启用时所有 sync 返回 0")

    # 3. sync_special_today / sync_all_special 在未启用时返回禁用
    s = sync_special_today()
    assert all(v == 0 for v in s.values())
    a = sync_all_special(days=10)
    assert a.get("enabled") is False
    print(f"[OK] sync_special_today={s}")

    # 4. ensure_tables_then_silent 静默执行（不抛错）
    ensure_tables_then_silent()
    print("[OK] ensure_tables_then_silent 静默执行通过")

    print("[OK] 自检全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(_self_test())
