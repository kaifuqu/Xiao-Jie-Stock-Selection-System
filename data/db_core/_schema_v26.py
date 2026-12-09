# -*- coding: utf-8 -*-
"""
data/db_core/_schema_v26.py
原 data/db_core.py L2050-L2873（V26.88 拆分）

【职责】
- V26 兼容表骨架创建（ensure_v26_tables：raw_daily_quotes / bars_daily / feat_daily_core/capital/memory / dim_security / dim_trade_calendar / fact_financial_reports / dim_index_valuation / fact_ai_analysis_log）
- V26 兼容视图（ensure_v26_compat_view：vw_daily_data_compat 拼宽表）
- P1 底仓缓存（save_p1_cache / load_p1_cache / list_p1_cache_trade_dates_desc）
- V26 一致性校验（verify_v26_coverage / verify_dim_security_consistency / verify_v26_consistency）
- AI 分析日志调试（get_ai_analysis_debug_rows / get_latest_ai_analysis_payload_pretty）
- 板块共振：股票基础信息同步（sync_stock_basic，写 dim_security + stock_basic）

【公开 API】（13 个，全 SHIM_API.md 锁住）
- save_p1_cache / ensure_v26_tables / ensure_v26_compat_view
- verify_v26_coverage / verify_dim_security_consistency
- get_ai_analysis_debug_rows / get_latest_ai_analysis_payload_pretty
- verify_v26_consistency / load_p1_cache / list_p1_cache_trade_dates_desc
- sync_stock_basic
- get_realtime_sector_ranking / get_stock_industry / get_all_basic_industry（实际归属见 _sw_industry.py，但 SHIM 也在此暴露）

【跨文件依赖】
- sync_stock_basic 用到 _fetch_merged_stock_basic_tushare / _backfill_stock_basic_from_daily_gaps
  这两个私有函数定义在 _trade_dates.py 中。
"""
import json
import logging
import os
from typing import Any, Dict, List, Optional

import pandas as pd

from data.db_core._connection import (
    get_conn,
    get_read_conn_singleton,
    table_exists,
    _duckdb_write_with_lock_retry,
    init_tushare_pro,
)
from data.db_core._trade_dates import (
    _fetch_merged_stock_basic_tushare,
    _backfill_stock_basic_from_daily_gaps,
)


def save_p1_cache(trade_date_str, p1_list):
    """按交易日覆盖写入 P1 缓存表（先删后插同一 trade_date）。"""

    # 【V30.12 2026-10-18】新增不落库开关 XJ_NO_SIGNAL_PERSIST=1。
    # 背景：UI 逐菜单点检 / 回归脚本会点「P1底仓池」按钮，对生产库跑
    # build_p1_pool_and_cache -> save_p1_cache(20261016, base_items)，
    # 结果把当次点检算出的 29 行覆盖写进 p1_cache，污染 2026-10-16 的
    # 权威底仓快照（JSON 权威值应为 21 个唯一代码）。
    # 现在：设置 XJ_NO_SIGNAL_PERSIST=1 时本函数直接返回，不写 p1_cache；
    # 默认不设置 = 生产行为完全不变。
    # 短路点位于 try 之外、取写连接之前，与 save_signal_log（V30.8）、
    # save_p3_first_trigger_snapshot（V30.11）完全对齐。
    if os.environ.get("XJ_NO_SIGNAL_PERSIST", "").strip().lower() in ("1", "true", "yes", "on"):
        logging.warning(
            "[p1_cache] XJ_NO_SIGNAL_PERSIST=1 已设置，本次 P1 底仓缓存不落库 "
            "trade_date=%s n=%s（点检模式）",
            str(trade_date_str), len(p1_list) if p1_list is not None else 0,
        )
        return

    def _write_once():
        con = get_conn()
        con.execute("CREATE TABLE IF NOT EXISTS p1_cache (trade_date VARCHAR, ts_code VARCHAR, p1_score DOUBLE)")
        con.execute("DELETE FROM p1_cache WHERE trade_date = ?", [str(trade_date_str)])
        if not p1_list:
            con.commit()
            return

        # 【P1-修复】跳过缺 code / code 为空的残缺行。
        # 旧代码用 x['code'] 直接索引，一行残缺就会 KeyError 让整批缓存全部落库失败。
        data = []
        for _x in p1_list:
            if not isinstance(_x, dict):
                continue
            _code = str(_x.get('code') or _x.get('ts_code') or '').strip()
            if not _code:
                logging.warning("[save_p1_cache] 跳过无代码残缺行: %s", str(_x)[:200])
                continue
            try:
                _score = float(_x.get('p1_score', 0.0) or 0.0)
            except (TypeError, ValueError):
                _score = 0.0
            data.append({'trade_date': trade_date_str, 'ts_code': _code, 'p1_score': _score})
        if not data:
            con.commit()
            return

        df_cache = pd.DataFrame(data)

        con.register('temp_p1', df_cache)
        con.execute("INSERT INTO p1_cache SELECT * FROM temp_p1")
        con.unregister('temp_p1')
        con.commit()

    try:
        _duckdb_write_with_lock_retry("save_p1_cache", _write_once, max_attempts=5)
    except Exception as e:
        logging.error("P1底仓落库失败: %s", e, exc_info=True)
        try:
            get_conn().rollback()
        except Exception as rb_e:
            logging.debug("P1底仓回滚失败: %s", rb_e, exc_info=True)
        try:
            get_conn().unregister('temp_p1')
        except Exception as unreg_e:
            logging.debug("P1底仓解绑 temp_p1 失败: %s", unreg_e, exc_info=True)


def ensure_v26_tables():
    """创建 V26 兼容表骨架，允许先落库再由 data_fetcher 分层同步写入。"""
    con = get_conn()
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS raw_daily_quotes (
            ts_code VARCHAR,
            trade_date VARCHAR,
            open DOUBLE,
            high DOUBLE,
            low DOUBLE,
            close DOUBLE,
            pre_close DOUBLE,
            pct_chg DOUBLE,
            vol DOUBLE,
            amount DOUBLE,
            adj_factor DOUBLE,
            turnover_rate_f DOUBLE,
            vol_ratio DOUBLE,
            pe_ttm DOUBLE,
            pb DOUBLE,
            ps_ttm DOUBLE,
            dv_ratio DOUBLE,
            total_mv DOUBLE,
            circ_mv DOUBLE,
            source VARCHAR,
            data_version VARCHAR,
            is_valid BOOLEAN,
            ingest_time TIMESTAMP,
            updated_at TIMESTAMP,
            PRIMARY KEY (ts_code, trade_date)
        )
        """
    )
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS bars_daily (
            ts_code VARCHAR,
            trade_date VARCHAR,
            open DOUBLE,
            high DOUBLE,
            low DOUBLE,
            close DOUBLE,
            pre_close DOUBLE,
            pct_chg DOUBLE,
            vol DOUBLE,
            amount DOUBLE,
            adj_factor DOUBLE,
            turnover_rate_f DOUBLE,
            vol_ratio DOUBLE,
            pe_ttm DOUBLE,
            pb DOUBLE,
            ps_ttm DOUBLE,
            dv_ratio DOUBLE,
            total_mv DOUBLE,
            circ_mv DOUBLE,
            PRIMARY KEY (ts_code, trade_date)
        )
        """
    )
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS feat_daily_core (
            ts_code VARCHAR,
            trade_date VARCHAR,
            ma5 DOUBLE,
            ma10 DOUBLE,
            ma20 DOUBLE,
            ma30 DOUBLE,
            ma60 DOUBLE,
            ma120 DOUBLE,
            vma5 DOUBLE,
            vma10 DOUBLE,
            vma20 DOUBLE,
            high_20 DOUBLE,
            low_60 DOUBLE,
            ma20_slope_5 DOUBLE,
            bias_20 DOUBLE,
            macd DOUBLE,
            macd_signal DOUBLE,
            macd_hist DOUBLE,
            rsi_14 DOUBLE,
            kdj_k DOUBLE,
            kdj_d DOUBLE,
            boll_upper DOUBLE,
            boll_lower DOUBLE,
            cci DOUBLE,
            atr_pct DOUBLE,
            capital_resonance_score DOUBLE,
            fund_memory_score DOUBLE,
            PRIMARY KEY (ts_code, trade_date)
        )
        """
    )
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS feat_daily_capital (
            ts_code VARCHAR,
            trade_date VARCHAR,
            capital_resonance_score DOUBLE,
            net_elg_amount DOUBLE,
            net_main_amount DOUBLE,
            inst_net_buy DOUBLE,
            rz_net_buy DOUBLE,
            PRIMARY KEY (ts_code, trade_date)
        )
        """
    )
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS feat_daily_memory (
            ts_code VARCHAR,
            trade_date VARCHAR,
            fund_memory_score DOUBLE,
            limit_times DOUBLE,
            strth DOUBLE,
            PRIMARY KEY (ts_code, trade_date)
        )
        """
    )
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS dim_security (
            ts_code VARCHAR PRIMARY KEY,
            symbol VARCHAR,
            exchange VARCHAR,
            market VARCHAR,
            name VARCHAR,
            area VARCHAR,
            industry VARCHAR,
            fullname VARCHAR,
            list_date VARCHAR,
            delist_date VARCHAR,
            is_active BOOLEAN,
            concept_tags_json VARCHAR,
            updated_at TIMESTAMP
        )
        """
    )
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS dim_trade_calendar (
            exchange VARCHAR,
            trade_date VARCHAR,
            is_open BOOLEAN,
            pretrade_date VARCHAR,
            next_trade_date VARCHAR,
            week_no INTEGER,
            month_no INTEGER,
            quarter_no INTEGER,
            year_no INTEGER,
            updated_at TIMESTAMP,
            PRIMARY KEY (exchange, trade_date)
        )
        """
    )
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS fact_financial_reports (
            ts_code VARCHAR,
            ann_date VARCHAR,
            end_date VARCHAR,
            report_type VARCHAR,
            report_period VARCHAR,
            revenue DOUBLE,
            revenue_yoy DOUBLE,
            net_profit DOUBLE,
            net_profit_yoy DOUBLE,
            deduct_net_profit_yoy DOUBLE,
            op_cash_flow DOUBLE,
            asset_liab_rate DOUBLE,
            goodwill DOUBLE,
            accounts_receivable DOUBLE,
            inventories DOUBLE,
            risk_flags VARCHAR,
            summary_text VARCHAR,
            updated_at TIMESTAMP,
            roe_pct DOUBLE,
            gross_margin DOUBLE,
            net_margin DOUBLE,
            qoq_revenue_yoy DOUBLE,
            qoq_profit_yoy DOUBLE,
            q_roe DOUBLE,
            bps_per_share DOUBLE,
            debt_to_eqt DOUBLE,
            q_ocf_to_sales DOUBLE,
            ocfps DOUBLE,
            PRIMARY KEY (ts_code, ann_date, end_date)
        )
        """
    )
    _NEW_FACT_FIN_COLS = [
        ("roe_pct", "DOUBLE"),
        ("gross_margin", "DOUBLE"),
        ("net_margin", "DOUBLE"),
        ("qoq_revenue_yoy", "DOUBLE"),
        ("qoq_profit_yoy", "DOUBLE"),
        ("q_roe", "DOUBLE"),
        ("bps_per_share", "DOUBLE"),
        ("debt_to_eqt", "DOUBLE"),
        ("q_ocf_to_sales", "DOUBLE"),
        ("ocfps", "DOUBLE"),
    ]
    if table_exists("fact_financial_reports"):
        try:
            _exist = {row[1] for row in con.execute("PRAGMA table_info('fact_financial_reports')").fetchall()}
            for col_name, col_type in _NEW_FACT_FIN_COLS:
                if col_name not in _exist:
                    con.execute(f'ALTER TABLE fact_financial_reports ADD COLUMN {col_name} {col_type}')
        except Exception:
            logging.debug("fact_financial_reports 字段升级异常（已存在同名列视为无操作）")

    con.execute(
        """
        CREATE TABLE IF NOT EXISTS dim_index_valuation (
            ts_code VARCHAR,
            name VARCHAR,
            trade_date VARCHAR,
            pe DOUBLE,
            pe_ttm DOUBLE,
            pb DOUBLE,
            total_mv DOUBLE,
            float_mv DOUBLE,
            pe_ttm_pct_3y DOUBLE,
            pb_pct_3y DOUBLE,
            updated_at TIMESTAMP,
            PRIMARY KEY (ts_code, trade_date)
        )
        """
    )
    try:
        _exist_cols = {row[1] for row in con.execute("PRAGMA table_info('dim_index_valuation')").fetchall()}
        for c, t in [("pe_ttm_pct_3y", "DOUBLE"), ("pb_pct_3y", "DOUBLE")]:
            if c not in _exist_cols:
                con.execute(f"ALTER TABLE dim_index_valuation ADD COLUMN {c} {t}")
    except Exception:
        logging.debug("dim_index_valuation 分位列升级跳过")

    try:
        if not table_exists("fact_ai_analysis_log"):
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS fact_ai_analysis_log (
                    id VARCHAR PRIMARY KEY,
                    ts_code VARCHAR,
                    trade_date VARCHAR,
                    pool_key VARCHAR,
                    prompt_hash VARCHAR,
                    input_json VARCHAR,
                    advice VARCHAR,
                    model VARCHAR,
                    latency_ms DOUBLE,
                    success BOOLEAN,
                    error_msg VARCHAR,
                    reasoning_content VARCHAR,
                    created_at TIMESTAMP
                )
                """
            )
        else:
            try:
                cols_ai = {row[1] for row in con.execute("PRAGMA table_info(fact_ai_analysis_log)").fetchall()}
                if "reasoning_content" not in cols_ai:
                    con.execute("ALTER TABLE fact_ai_analysis_log ADD COLUMN reasoning_content VARCHAR")
            except Exception as _ae:
                logging.debug("AI 日志表补列 reasoning_content 跳过: %s", _ae)
    except Exception as _e:
        logging.debug("AI 日志表兼容处理失败（非致命）: %s", _e)

    con.execute(
        """
        CREATE TABLE IF NOT EXISTS fact_ai_analysis_log (
            id VARCHAR PRIMARY KEY,
            ts_code VARCHAR,
            trade_date VARCHAR,
            pool_key VARCHAR,
            prompt_hash VARCHAR,
            input_json VARCHAR,
            advice VARCHAR,
            model VARCHAR,
            latency_ms DOUBLE,
            success BOOLEAN,
            error_msg VARCHAR,
            created_at TIMESTAMP
        )
        """
    )
    con.execute(
        """
        CREATE OR REPLACE VIEW vw_ai_analysis_debug AS
        SELECT
            id,
            ts_code,
            trade_date,
            pool_key,
            prompt_hash,
            advice,
            model,
            latency_ms,
            success,
            error_msg,
            created_at,
            json_extract_string(input_json, '$.pool_key') AS payload_pool_key,
            json_extract_string(input_json, '$.pool_focus') AS payload_pool_focus,
            json_extract_string(input_json, '$.pool_semantics.name') AS pool_name,
            json_extract_string(input_json, '$.pool_semantics.core_question') AS pool_core_question,
            json_extract_string(input_json, '$.tactic_context.matched_keywords[0]') AS tactic_kw_1,
            json_extract_string(input_json, '$.tactic_context.matched_keywords[1]') AS tactic_kw_2,
            json_extract_string(input_json, '$.stock.code') AS stock_code,
            json_extract_string(input_json, '$.stock.name') AS stock_name,
            TRY_CAST(json_extract_string(input_json, '$.stock.score') AS DOUBLE) AS stock_score,
            TRY_CAST(json_extract_string(input_json, '$.stock.price') AS DOUBLE) AS stock_price,
            TRY_CAST(json_extract_string(input_json, '$.stock.pct_chg') AS DOUBLE) AS stock_pct_chg,
            json_extract_string(input_json, '$.stock.tactic') AS stock_tactic,
            json_extract_string(input_json, '$.stock.entry_reason') AS stock_entry_reason,
            json_extract_string(input_json, '$.stock.risk') AS stock_risk,
            json_extract_string(input_json, '$.stock.exec_tier') AS stock_exec_tier,
            json_extract_string(input_json, '$.stock.position') AS stock_position,
            json_extract_string(input_json, '$.stock.market_emotion') AS market_emotion,
            json_extract_string(input_json, '$.stock.top_industry') AS top_industry,
            json_extract_string(input_json, '$.stock.top_concept') AS top_concept,
            json_extract_string(input_json, '$.stock.deepseek_fin_text') AS deepseek_fin_text,
            json_extract_string(input_json, '$.stock.annual_report') AS annual_report,
            json_extract_string(input_json, '$.stock.quarter_report') AS quarter_report,
            json_extract_string(input_json, '$.stock.financial.summary_text') AS fin_summary_text,
            json_extract_string(input_json, '$.stock.financial.risk_flags') AS fin_risk_flags,
            json_extract_string(input_json, '$.stock.financial.report_period') AS fin_report_period,
            TRY_CAST(json_extract_string(input_json, '$.stock.financial.revenue_yoy') AS DOUBLE) AS fin_revenue_yoy,
            TRY_CAST(json_extract_string(input_json, '$.stock.financial.net_profit_yoy') AS DOUBLE) AS fin_net_profit_yoy,
            json_extract_string(input_json, '$.stock.missing_fields[0]') AS missing_field_1,
            json_extract_string(input_json, '$.stock.missing_fields[1]') AS missing_field_2,
            LENGTH(COALESCE(input_json, '')) AS input_json_len,
            input_json
        FROM fact_ai_analysis_log
        """
    )
    con.commit()


def ensure_v26_compat_view(force: bool = False) -> None:
    """创建/刷新 vw_daily_data_compat，将 V26 分层拼成旧 daily_data 风格宽表。"""
    con = get_conn()
    try:
        con.execute("DROP VIEW IF EXISTS vw_daily_data_compat")
    except Exception:
        pass
    try:
        con.execute("DROP TABLE IF EXISTS vw_daily_data_compat")
    except Exception:
        pass
    has_legacy_daily = table_exists("daily_data")
    has_bars_daily = table_exists("bars_daily")
    bars_overlay = (
        "LEFT JOIN bars_daily b "
        "ON b.ts_code = d.ts_code AND b.trade_date = d.trade_date"
        if has_bars_daily
        else ""
    )

    def _ov(col: str) -> str:
        return f"COALESCE(b.{col}, d.{col})" if has_bars_daily else f"d.{col}"

    if has_legacy_daily:
        con.execute(
            f"""
            CREATE OR REPLACE VIEW vw_daily_data_compat AS
            SELECT
                d.ts_code,
                d.trade_date,
                {_ov('open')} AS open,
                {_ov('high')} AS high,
                {_ov('low')} AS low,
                {_ov('close')} AS close,
                d.pre_close,
                d.pct_chg,
                d.vol,
                d.amount,
                d.adj_factor,
                d.turnover_rate_f,
                d.vol_ratio,
                d.pe_ttm,
                d.pb,
                d.ps_ttm,
                d.dv_ratio,
                d.total_mv,
                d.circ_mv,
                d.ma5,
                d.ma10,
                d.ma20,
                d.ma60,
                d.ma120,
                d.ma250,
                d.vol_ma5,
                d.vol_ma10,
                d.vol_ma20,
                d.high_20,
                d.low_60,
                d.ma20_slope_5,
                d.bias_20,
                d.macd,
                d.macd_signal,
                d.macd_hist,
                d.rsi_14,
                d.kdj_k,
                d.kdj_d,
                d.boll_upper,
                d.boll_lower,
                d.cci,
                d.atr_pct,
                d.avg_cost,
                d.cost_5th,
                d.cost_50th,
                d.cost_95th,
                d.cyq_concentration,
                d.winner_rate,
                d.nineturn_signal,
                d.forecast_type,
                COALESCE(cap.capital_resonance_score, d.capital_resonance_score) AS capital_resonance_score,
                COALESCE(mem.fund_memory_score, d.fund_memory_score) AS fund_memory_score,
                COALESCE(cap.net_elg_amount, d.net_elg_amount) AS net_elg_amount,
                COALESCE(cap.net_main_amount, d.net_main_amount) AS net_main_amount,
                COALESCE(cap.inst_net_buy, d.inst_net_buy) AS inst_net_buy,
                COALESCE(cap.rz_net_buy, d.rz_net_buy) AS rz_net_buy,
                COALESCE(mem.limit_times, d.limit_times) AS limit_times,
                COALESCE(mem.strth, d.strth) AS strth,
                (CAST(d.close AS DOUBLE) - CAST(d.pre_close AS DOUBLE)) AS change,
                d.rzmre AS rzmre
            FROM daily_data d
            {bars_overlay}
            LEFT JOIN feat_daily_capital cap
                ON d.ts_code = cap.ts_code AND d.trade_date = cap.trade_date
            LEFT JOIN feat_daily_memory mem
                ON d.ts_code = mem.ts_code AND d.trade_date = mem.trade_date
            """
        )
    else:
        con.execute(
            """
            CREATE OR REPLACE VIEW vw_daily_data_compat AS
            SELECT * FROM bars_daily
            """
        )


def _df_schema_set(df: pd.DataFrame) -> set:
    if df is None or df.empty:
        return set()
    return {str(c) for c in df.columns}


def verify_v26_coverage() -> Dict[str, Any]:
    """检查 V26 兼容视图相对 daily_data 的字段覆盖情况。"""
    con = get_read_conn_singleton(max_wait_sec=30.0)
    if con is None:
        return {"ok": False, "reason": "no_read_conn"}
    result: Dict[str, Any] = {"ok": False, "missing_columns": [], "extra_columns": [], "view_columns": [], "legacy_columns": []}
    try:
        legacy_tbl = "daily_data"
        view_tbl = "vw_daily_data_compat"
        if not table_exists(legacy_tbl):
            result["reason"] = "legacy_missing"
            return result
        if not table_exists(view_tbl):
            result["reason"] = "view_missing"
            return result

        legacy_df = con.execute(f"DESCRIBE {legacy_tbl}").fetchdf()
        view_df = con.execute(f"DESCRIBE {view_tbl}").fetchdf()
        legacy_cols = set(legacy_df["column_name"].astype(str).tolist()) if "column_name" in legacy_df.columns else set(legacy_df["name"].astype(str).tolist())
        view_cols = set(view_df["column_name"].astype(str).tolist()) if "column_name" in view_df.columns else set(view_df["name"].astype(str).tolist())
        result["legacy_columns"] = sorted(legacy_cols)
        result["view_columns"] = sorted(view_cols)
        result["missing_columns"] = sorted([c for c in legacy_cols if c not in view_cols])
        result["extra_columns"] = sorted([c for c in view_cols if c not in legacy_cols])
        result["ok"] = len(result["missing_columns"]) == 0
        return result
    except Exception as e:
        result["reason"] = str(e)
        return result


def verify_dim_security_consistency(sample_limit: int = 5000) -> Dict[str, Any]:
    """检查 dim_security 与 stock_basic 的关键字段一致性与覆盖率。"""
    con = get_read_conn_singleton(max_wait_sec=30.0)
    if con is None:
        return {"ok": False, "reason": "no_read_conn"}
    out: Dict[str, Any] = {"ok": False, "rows_dim": 0, "rows_stock_basic": 0, "missing_in_dim": 0, "missing_in_stock_basic": 0}
    try:
        if not table_exists("dim_security") and not table_exists("stock_basic"):
            out["reason"] = "both_missing"
            return out
        if table_exists("dim_security"):
            out["rows_dim"] = int(con.execute("SELECT COUNT(*) FROM dim_security").fetchone()[0] or 0)
        if table_exists("stock_basic"):
            out["rows_stock_basic"] = int(con.execute("SELECT COUNT(*) FROM stock_basic").fetchone()[0] or 0)
        if table_exists("dim_security") and table_exists("stock_basic"):
            q = f"""
                WITH d AS (SELECT ts_code, name, industry FROM dim_security LIMIT {int(sample_limit)}),
                     s AS (SELECT ts_code, name, industry FROM stock_basic LIMIT {int(sample_limit)})
                SELECT
                    (SELECT COUNT(*) FROM (SELECT ts_code FROM s EXCEPT SELECT ts_code FROM d)) AS missing_in_dim,
                    (SELECT COUNT(*) FROM (SELECT ts_code FROM d EXCEPT SELECT ts_code FROM s)) AS missing_in_stock_basic
            """
            row = con.execute(q).fetchone()
            out["missing_in_dim"] = int(row[0] or 0)
            out["missing_in_stock_basic"] = int(row[1] or 0)
        out["ok"] = (out["rows_dim"] > 0) and (out["rows_stock_basic"] > 0)
        return out
    except Exception as e:
        out["reason"] = str(e)
        return out


def get_ai_analysis_debug_rows(limit: int = 20, success_only: Optional[bool] = None, pool_key: str = "") -> pd.DataFrame:
    """读取 AI 分析调试视图，便于快速排查 DeepSeek 输入与建议质量。"""
    con = get_read_conn_singleton(max_wait_sec=30.0)
    if con is None:
        return pd.DataFrame()
    if not table_exists("vw_ai_analysis_debug"):
        ensure_v26_tables()
    where = []
    args: List[Any] = []
    if success_only is not None:
        where.append("success = ?")
        args.append(bool(success_only))
    if str(pool_key or "").strip():
        where.append("LOWER(pool_key) = ?")
        args.append(str(pool_key).strip().lower())
    sql = "SELECT * FROM vw_ai_analysis_debug"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += f" ORDER BY created_at DESC LIMIT {max(1, int(limit))}"
    try:
        return con.execute(sql, args).fetchdf()
    except Exception:
        return pd.DataFrame()


def get_latest_ai_analysis_payload_pretty() -> str:
    """返回最近一条 AI 分析日志的美化 JSON 文本。"""
    con = get_read_conn_singleton(max_wait_sec=30.0)
    if con is None or not table_exists("fact_ai_analysis_log"):
        return ""
    try:
        row = con.execute(
            "SELECT input_json FROM fact_ai_analysis_log ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        if not row or not row[0]:
            return ""
        try:
            obj = json.loads(str(row[0]))
            return json.dumps(obj, ensure_ascii=False, indent=2)
        except Exception:
            return str(row[0])
    except Exception:
        return ""


def verify_v26_consistency(sample_rows: int = 5000) -> Dict[str, Any]:
    """执行 V26 一致性校验：行数、主键覆盖、字段覆盖、抽样差异。"""
    con = get_read_conn_singleton(max_wait_sec=30.0)
    result: Dict[str, Any] = {
        "ok": False,
        "legacy_rows": 0,
        "view_rows": 0,
        "raw_rows": 0,
        "bars_rows": 0,
        "feat_core_rows": 0,
        "feat_cap_rows": 0,
        "feat_mem_rows": 0,
        "sample_diff_count": 0,
        "coverage": {},
        "dim_security": {},
        "reason": "",
    }
    if con is None:
        result["reason"] = "no_read_conn"
        return result
    try:
        legacy_exists = table_exists("daily_data")
        view_exists = table_exists("vw_daily_data_compat")
        if legacy_exists:
            result["legacy_rows"] = int(con.execute("SELECT COUNT(*) FROM daily_data").fetchone()[0] or 0)
        if view_exists:
            result["view_rows"] = int(con.execute("SELECT COUNT(*) FROM vw_daily_data_compat").fetchone()[0] or 0)
        if table_exists("raw_daily_quotes"):
            result["raw_rows"] = int(con.execute("SELECT COUNT(*) FROM raw_daily_quotes").fetchone()[0] or 0)
        if table_exists("bars_daily"):
            result["bars_rows"] = int(con.execute("SELECT COUNT(*) FROM bars_daily").fetchone()[0] or 0)
        if table_exists("feat_daily_core"):
            result["feat_core_rows"] = int(con.execute("SELECT COUNT(*) FROM feat_daily_core").fetchone()[0] or 0)
        if table_exists("feat_daily_capital"):
            result["feat_cap_rows"] = int(con.execute("SELECT COUNT(*) FROM feat_daily_capital").fetchone()[0] or 0)
        if table_exists("feat_daily_memory"):
            result["feat_mem_rows"] = int(con.execute("SELECT COUNT(*) FROM feat_daily_memory").fetchone()[0] or 0)

        result["coverage"] = verify_v26_coverage()
        result["dim_security"] = verify_dim_security_consistency(sample_limit=sample_rows)

        if legacy_exists and view_exists:
            q = f"""
                WITH l AS (
                    SELECT * FROM daily_data ORDER BY ts_code, trade_date LIMIT {int(sample_rows)}
                ), v AS (
                    SELECT * FROM vw_daily_data_compat ORDER BY ts_code, trade_date LIMIT {int(sample_rows)}
                )
                SELECT COUNT(*)
                FROM (
                    SELECT ts_code, trade_date, close, pct_chg, ma20, capital_resonance_score, fund_memory_score
                    FROM l
                    EXCEPT
                    SELECT ts_code, trade_date, close, pct_chg, ma20, capital_resonance_score, fund_memory_score
                    FROM v
                ) t
            """
            result["sample_diff_count"] = int(con.execute(q).fetchone()[0] or 0)
        result["ok"] = bool(
            (not legacy_exists or result["legacy_rows"] == result["view_rows"])
            and result["coverage"].get("ok", False)
            and result["dim_security"].get("ok", False)
            and result["sample_diff_count"] == 0
        )
        return result
    except Exception as e:
        result["reason"] = str(e)
        return result


def load_p1_cache(trade_date_str):
    """读取指定交易日的 P1 缓存记录列表。"""
    if not table_exists('p1_cache'):
        return []
    con = get_read_conn_singleton()
    try:
        df = con.execute("SELECT ts_code, p1_score FROM p1_cache WHERE trade_date = ?", [str(trade_date_str)]).fetchdf()
        if df.empty:
            return []
        return df.to_dict('records')
    except Exception as e:
        logging.debug("load_p1_cache 失败: %s", e, exc_info=True)
        return []


def list_p1_cache_trade_dates_desc(limit: int = 15):
    """返回 p1_cache 中已有数据的交易日列表，新在前。"""
    if not table_exists("p1_cache"):
        return []
    try:
        lim = max(1, min(int(limit), 365))
    except (TypeError, ValueError):
        lim = 15
    con = get_read_conn_singleton()
    try:
        df = con.execute(
            "SELECT DISTINCT trade_date FROM p1_cache ORDER BY trade_date DESC LIMIT ?",
            [lim],
        ).fetchdf()
        if df is None or df.empty:
            return []
        return [str(x).strip() for x in df["trade_date"].tolist() if str(x).strip()]
    except Exception as e:
        logging.debug("list_p1_cache_trade_dates_desc 失败: %s", e)
        return []


def sync_stock_basic():
    """同步全市场股票基础信息到 stock_basic + dim_security。"""
    try:
        pro = init_tushare_pro()
        if not pro:
            logging.error("未找到有效 Tushare 配置，无法同步行业数据。")
            return False

        logging.info("正在拉取股票基础信息（L+D+P 合并）及日线缺失补全...")
        df_basic = _fetch_merged_stock_basic_tushare(pro)

        if df_basic.empty:
            logging.error("stock_basic 全市场拉取结果为空")
            return False

        try:
            df_gap = _backfill_stock_basic_from_daily_gaps(pro, df_basic)
            if df_gap is not None and not df_gap.empty:
                df_basic = pd.concat([df_basic, df_gap], ignore_index=True)
                df_basic["ts_code"] = df_basic["ts_code"].astype(str)
                df_basic = df_basic.drop_duplicates(subset=["ts_code"], keep="first")
                logging.info(
                    "stock_basic 日线兜底补行 %s 条，合并后共 %s 条",
                    len(df_gap), len(df_basic),
                )
        except Exception as e:
            logging.warning("stock_basic 日线兜底补全失败（继续写入主合并表）: %s", e)

        if "ts_code" in df_basic.columns:
            df_basic = df_basic.copy()
            df_basic["ts_code"] = df_basic["ts_code"].astype(str)

        def _norm_date_col(col: str) -> pd.Series:
            """把 Tushare 的 YYYYMMDD / 空值 统一成 YYYY-MM-DD 字符串（缺失留空串）。"""
            _raw = df_basic.get(col, pd.Series([""] * len(df_basic)))
            _txt = _raw.fillna("").astype(str).str.strip().str.replace(r"[^0-9]", "", regex=True).str[:8]
            _ok = _txt.str.len().eq(8)
            return pd.Series(
                [f"{_t[:4]}-{_t[4:6]}-{_t[6:8]}" if _o else "" for _t, _o in zip(_txt.tolist(), _ok.tolist())],
                index=df_basic.index,
                dtype=object,
            )

        now_ts = pd.Timestamp.now()
        dim_sec = pd.DataFrame({
            "ts_code": df_basic["ts_code"].astype(str),
            "symbol": df_basic["ts_code"].astype(str).str.split(".").str[0],
            "exchange": df_basic["ts_code"].astype(str).str.split(".").str[1].map({"SH": "SSE", "SZ": "SZSE", "BJ": "BSE"}).fillna(""),
            "market": "",
            "name": df_basic.get("name", pd.Series([""] * len(df_basic))).astype(str),
            "area": "",
            "industry": df_basic.get("industry", pd.Series([""] * len(df_basic))).astype(str),
            "fullname": "",
            # 【V30-修复】原先硬编码空串，导致次新股过滤（箱体 P5-15/16、均线 P5-17~19、旗形 P5-21、event_filter、P2 次新拦截）
            # 永远拿到默认值，等于放行。这里改为写入 Tushare stock_basic 的真实上市/退市日。
            "list_date": _norm_date_col("list_date"),
            "delist_date": _norm_date_col("delist_date"),
            "is_active": df_basic.get("list_status", pd.Series(["L"] * len(df_basic))).astype(str).str.upper().map(
                {"L": True, "D": False, "P": False}
            ).fillna(True).astype(bool),
            "concept_tags_json": "",
            "updated_at": now_ts,
        })
        dim_sec = dim_sec.drop_duplicates(subset=["ts_code"], keep="first")

        def _write_stock_basic():
            con = get_conn()
            con.execute("DROP TABLE IF EXISTS stock_basic")
            con.register('df_basic', df_basic)
            try:
                con.execute("CREATE TABLE stock_basic AS SELECT * FROM df_basic")
            finally:
                try:
                    con.unregister('df_basic')
                except Exception:
                    pass
            con.register('dim_security_df', dim_sec)
            try:
                con.execute("DROP TABLE IF EXISTS dim_security")
                con.execute("CREATE TABLE dim_security AS SELECT * FROM dim_security_df")
            finally:
                try:
                    con.unregister('dim_security_df')
                except Exception:
                    pass
            con.commit()

        _duckdb_write_with_lock_retry("sync_stock_basic", _write_stock_basic, max_attempts=5)
        logging.info(f"✅ 成功同步 {len(df_basic)} 只股票基础信息入库，并写入 dim_security。")
        return True
    except Exception as e:
        logging.error(f"同步股票基础信息失败: {e}")
        try:
            get_conn().rollback()
        except Exception:
            pass
        try:
            get_conn().unregister('df_basic')
        except Exception:
            pass
        try:
            get_conn().unregister('dim_security_df')
        except Exception:
            pass
        return False
