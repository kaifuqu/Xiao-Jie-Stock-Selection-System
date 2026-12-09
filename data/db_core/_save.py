# -*- coding: utf-8 -*-
"""
data/db_core/_save.py
原 data/db_core.py L1264-L1528（V26.88 拆分）

【职责】
- 表结构热修复（_fix_ts_code_column / _check_and_fix_primary_key / _ensure_table_schema）
- 主键自动推断（_infer_pk_cols_for_df，兼容日线/分钟线/财报表/AI 日志/维表）
- 核心 UPSERT 落库（save_df_to_sql，含未来日诊断 + 长事务护栏）

【公开 API】（2 个，全 SHIM_API.md 锁住）
- save_df_to_sql
- is_max_trade_date_daily_rows_sparse（已在 _trade_dates.py 实现，此处仅为别名）

注：save_df_to_sql 用到的 _save_in_progress / _conn_lock / _duckdb_write_with_lock_retry
    均从 _connection.py 导入，禁止循环依赖。
"""
import logging
from typing import List

import pandas as pd

from data.db_core._connection import (
    get_conn,
    table_exists,
    _conn_lock,
    _save_in_progress,
    _duckdb_write_with_lock_retry,
)


# ==================== 表结构热修复系统 ====================
def _fix_ts_code_column(table_name):
    """若 ts_code 被误建成数值类型，整表删除由 UPSERT 重建。"""
    con = get_conn()
    try:
        info = con.execute(f"PRAGMA table_info({table_name})").fetchdf()
        ts_col = info[info['name'] == 'ts_code']
        if not ts_col.empty and ts_col.iloc[0]['type'] in ('INTEGER', 'INT32', 'BIGINT'):
            logging.info(f"检测到 ts_code 列类型错误，正在自动修复表 {table_name}")
            con.execute(f"DROP TABLE IF EXISTS {table_name}")
            return True
    except Exception as e:
        logging.debug(f"_fix_ts_code_column 异常: {e}")
    return False


def _check_and_fix_primary_key(table_name, pk_cols):
    """校验主键是否与期望 pk_cols 一致；不一致则尝试迁移。"""
    con = get_conn()
    try:
        info = con.execute(f"PRAGMA table_info('{table_name}')").fetchdf()
        if info.empty:
            return True

        existing_pks = []
        if 'pk' in info.columns:
            for _, row in info.iterrows():
                if row['pk']:
                    existing_pks.append(row['name'])

        if set(existing_pks) != set(pk_cols):
            temp_table = f"{table_name}_migration"
            con.execute(f"DROP TABLE IF EXISTS {temp_table}")

            cols = []
            for _, row in info.iterrows():
                cols.append(f'"{row["name"]}" {row["type"]}')

            create_sql = f"""
            CREATE TABLE "{temp_table}" (
                {', '.join(cols)},
                PRIMARY KEY ({', '.join(pk_cols)})
            )
            """
            con.execute(create_sql)
            con.execute(f'INSERT INTO "{temp_table}" SELECT * FROM "{table_name}"')
            con.execute(f'DROP TABLE "{table_name}"')
            con.execute(f'ALTER TABLE "{temp_table}" RENAME TO "{table_name}"')
            return False

        return False
    except Exception as e:
        logging.error(f"_check_and_fix_primary_key 失败，将删除表 {table_name} 以待重建: {e}")
        try:
            con.execute(f"DROP TABLE IF EXISTS {table_name}")
        except Exception as drop_e:
            logging.error(f"删除表 {table_name} 失败: {drop_e}")
        return True


def _ensure_table_schema(table_name, df, pk_cols):
    """确保目标表存在且主键/列与当前 DataFrame 对齐。"""
    con = get_conn()
    rebuild_needed = False

    if table_exists(table_name):
        if _fix_ts_code_column(table_name):
            rebuild_needed = True
        else:
            rebuild_needed = _check_and_fix_primary_key(table_name, pk_cols)

    if rebuild_needed or not table_exists(table_name):
        logging.info(f"🔨 重建表 {table_name}，当前列数: {len(df.columns)}，主键: {pk_cols}")
        con.execute(f'DROP TABLE IF EXISTS "{table_name}"')

        cols = []
        for col in df.columns:
            if col in pk_cols:
                dtype = 'VARCHAR'
            elif str(df[col].dtype).startswith('int'):
                dtype = 'BIGINT'
            elif str(df[col].dtype).startswith('float'):
                dtype = 'DOUBLE'
            else:
                dtype = 'VARCHAR'
            cols.append(f'"{col}" {dtype}')

        create_sql = f"""
        CREATE TABLE "{table_name}" (
            {', '.join(cols)},
            PRIMARY KEY ({', '.join(pk_cols)})
        )
        """
        con.execute(create_sql)
        logging.info(f"✅ {table_name} 表重建完成，共 {len(df.columns)} 列")
        return

    existing = con.execute(f"PRAGMA table_info({table_name})").fetchdf()
    existing_cols = set(existing['name'])
    for col in df.columns:
        if col not in existing_cols:
            dtype = 'VARCHAR' if df[col].dtype == 'object' else 'DOUBLE'
            con.execute(f'ALTER TABLE "{table_name}" ADD COLUMN "{col}" {dtype}')
            logging.info(f"新增列: {col}")


# ==================== 核心落库系统 ====================
def _infer_pk_cols_for_df(df_local: pd.DataFrame) -> List[str]:
    """按列集合推断主键，兼容日线、分钟线、财报表、AI 日志表等非 trade_date 表。"""
    cols = set(str(c) for c in df_local.columns)
    if "id" in cols:
        return ["id"]
    if {"ts_code", "ann_date", "end_date"}.issubset(cols):
        return ["ts_code", "ann_date", "end_date"]
    if {"exchange", "trade_date"}.issubset(cols) and "ts_code" not in cols:
        return ["exchange", "trade_date"]
    if {"ts_code", "trade_time"}.issubset(cols):
        return ["ts_code", "trade_time"]
    if {"ts_code", "week_end"}.issubset(cols):
        return ["ts_code", "week_end"]
    if {"ts_code", "trade_date"}.issubset(cols):
        return ["ts_code", "trade_date"]
    if "ts_code" in cols:
        return ["ts_code"]
    return [str(df_local.columns[0])]


def save_df_to_sql(df, table_name, if_exists='append'):
    """
    将 DataFrame 以 UPSERT 方式写入 DuckDB。
    - 主键按列集合自动推断
    - 写事务包在「遇锁重试」内，避免并发读写下直接崩进程
    """
    if df is None or df.empty:
        logging.warning(f"⚠️ {table_name} 数据为空，跳过")
        return

    def _write_once():
        con = get_conn()
        df_local = df.copy()

        # 【2026-11-13 硬约束·最后一道防线】120 亿入库底线写库拦截。
        # 取数层（data/fetcher/_mv_gate.apply_mv_gate）已过闸，但重建、补数、回填等
        # 任何新增写库路径都可能漏接，因此在唯一收口的 save_df_to_sql 再拦一次，
        # 做到「取数层挡一次、写库层挡一次」。此处无任何豁免（P0 白名单也不放行）。
        # 惰性导入：data.fetcher 包会 import db_core，静态导入会造成循环依赖。
        if str(table_name).startswith("daily_data"):
            try:
                from data.fetcher._mv_gate import enforce_mv_floor

                df_local, _mv_dropped = enforce_mv_floor(df_local, table_name=table_name)
            except ValueError:
                raise
            except Exception as _mv_e:
                logging.error(
                    "【市值闸】写库前市值校验异常（%s），按硬约束拒绝写入以防污染全库: %s",
                    table_name, _mv_e,
                )
                raise
            if df_local is None or len(df_local) == 0:
                logging.error(
                    "【市值闸】%s 经 120 亿底线过滤后无剩余行，本次写入已取消", table_name
                )
                return

        pk_cols = _infer_pk_cols_for_df(df_local)
        is_minute_data = 'trade_time' in df_local.columns

        if not is_minute_data and 'trade_date' in df_local.columns:
            df_local['trade_date'] = pd.to_datetime(
                df_local['trade_date'].astype(str).str.replace(r'[^0-9]', '', regex=True).str[:8],
                format='%Y%m%d', errors='coerce'
            ).dt.strftime('%Y-%m-%d')
            today = pd.Timestamp.now().strftime('%Y-%m-%d')
            n_before = int(len(df_local))
            mask_future = df_local['trade_date'].notna() & (df_local['trade_date'] > today)
            n_future = int(mask_future.sum())
            future_dates = sorted(
                df_local.loc[mask_future, 'trade_date'].dropna().unique().tolist()
            ) if n_future > 0 else []
            df_local = df_local[(df_local['trade_date'].notna()) & (df_local['trade_date'] <= today)]
            if n_future > 0:
                logging.warning(
                    "save_df_to_sql(%s)：丢弃 %d 行未来日数据 (%d → %d 行); today=%s future_dates=%s",
                    table_name, n_future, n_before, int(len(df_local)), today, future_dates[:5],
                )

        for dcol in ('ann_date', 'end_date'):
            if dcol in df_local.columns:
                df_local[dcol] = pd.to_datetime(
                    df_local[dcol].astype(str).str.replace(r'[^0-9]', '', regex=True).str[:8],
                    format='%Y%m%d', errors='coerce'
                ).dt.strftime('%Y-%m-%d')

        if 'ts_code' in df_local.columns:
            df_local['ts_code'] = df_local['ts_code'].astype(str)

        for pk in pk_cols:
            if pk in df_local.columns:
                df_local[pk] = df_local[pk].fillna("").astype(str).str.strip()
                bad_mask = df_local[pk].str.lower().isin({"", "nat", "nan", "none", "<na>", "null"})
                df_local = df_local[~bad_mask]

        _ensure_table_schema(table_name, df_local, pk_cols)

        if if_exists == 'replace':
            con.execute(f"DELETE FROM \"{table_name}\"")

        cols_str = ", ".join([f'"{c}"' for c in df_local.columns])

        update_cols = [c for c in df_local.columns if c not in pk_cols]
        pk_str = ", ".join(pk_cols)
        if str(if_exists).lower() == "ignore":
            conflict_clause = f" ON CONFLICT ({pk_str}) DO NOTHING"
        elif update_cols:
            update_set = ", ".join([f'"{c}" = EXCLUDED."{c}"' for c in update_cols])
            conflict_clause = f" ON CONFLICT ({pk_str}) DO UPDATE SET {update_set}"
        else:
            conflict_clause = f" ON CONFLICT ({pk_str}) DO NOTHING"

        con.execute("BEGIN TRANSACTION")
        con.register('temp_df', df_local)
        _write_ok = False
        try:
            con.execute(f'INSERT INTO "{table_name}" ({cols_str}) SELECT * FROM temp_df{conflict_clause}')
            _write_ok = True
        finally:
            try:
                con.unregister('temp_df')
            except Exception as _unreg_e:
                logging.debug("save_df_to_sql unregister 跳过（连接可能已关闭）: %s", _unreg_e)
            if _write_ok:
                try:
                    con.commit()
                except Exception as _commit_e:
                    logging.error("save_df_to_sql commit 失败 %s: %s", table_name, _commit_e, exc_info=True)
                    raise
        del df_local

    success = False
    try:
        with _conn_lock:
            global _save_in_progress
            _save_in_progress = True
        try:
            _duckdb_write_with_lock_retry(f"save_df_to_sql:{table_name}", _write_once, max_attempts=5)
            success = True
        finally:
            with _conn_lock:
                _save_in_progress = False
    except Exception as e:
        logging.error(f"❌ {table_name} 落库失败: {e}", exc_info=True)
    return success
