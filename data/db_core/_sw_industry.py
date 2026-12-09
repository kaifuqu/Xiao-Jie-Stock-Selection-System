# -*- coding: utf-8 -*-
"""
data/db_core/_sw_industry.py
原 data/db_core.py L2874-L3779（V26.88 拆分）

【职责】
- 申万行业指数维表/日线（sync_sw_sector_basic / sync_sw_sector_daily）
- 申万 K 线趋势上下文（get_sw_sector_trend_context / _sw_sector_trend_from_df）
- 行业名归一与映射（suggest_sw_industry_name_mapping / save_sw_industry_name_mapping / get_saved_sw_industry_name_mapping）
- 申万覆盖率诊断（diagnose_sw_sector_coverage / sync_and_diagnose_sw_sector）
- 板块排名（get_latest_sector_ranking）
- 单/全市场行业查询（get_stock_industry / get_all_basic_industry / map_ts_codes_to_names_local）
- 指数日线兜底（get_index_latest_from_daily_data，45s 进程内缓存）

【公开 API】（9 个，全 SHIM_API.md 锁住）
- sync_sw_sector_basic / sync_sw_sector_daily
- get_sw_sector_daily / get_sw_sector_trend_context
- suggest_sw_industry_name_mapping / save_sw_industry_name_mapping / get_saved_sw_industry_name_mapping
- diagnose_sw_sector_coverage / sync_and_diagnose_sw_sector
- get_latest_sector_ranking / get_stock_industry / get_all_basic_industry
- map_ts_codes_to_names_local / get_index_latest_from_daily_data

【注意】
- close_db / release_write_conn_for_yield 已在 _connection.py 定义，本文件不重复定义

【V26.88+10-5 修复 P0】
本文件有 32 处 logging.xxx 调用，但此前**漏了 import logging**，
导致 get_latest_sector_ranking 在「自动补齐 stock_basic」分支里抛
    NameError: name 'logging' is not defined
而 UI 启动链路（ui/app.py → engine_lazy.get_latest_sector_ranking）直接崩溃。
该 NameError 发生在 except 块内，会**二次抛出并中断整个异常处理流程**，
把本来可降级的「无板块排名」放大成「整个 UI 起不来」。
"""
import logging
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Set, Tuple

import numpy as np
import pandas as pd

from data.db_core._connection import (
    db_path,
    get_conn,
    get_read_conn_singleton,
    table_exists,
    _duckdb_write_with_lock_retry,
    init_tushare_pro,
)
from data.db_core._save import save_df_to_sql
from data.db_core._trade_dates import get_stock_names

# ---------------------------------------------------------------------------
# 申万行业：维表 / 日线 / 趋势上下文
# ---------------------------------------------------------------------------
_SW_INDEX_CLASSIFY_LEVELS = ("L1", "L2")
_SW_INDEX_DAILY_TABLE = "sw_sector_daily"
_SW_INDEX_BASIC_TABLE = "dim_sw_sector"
_SW_INDUSTRY_MAP_TABLE = "sw_industry_name_map"


def _normalize_sw_level(level: str = "L1") -> str:
    lv = str(level or "L1").strip().upper()
    return lv if lv in ("L1", "L2", "L3") else "L1"


def _sw_index_classify_call(pro, level: str) -> pd.DataFrame:
    fields = "index_code,industry_name,level,industry_code,is_pub,parent_code"
    for kwargs in ({"level": level, "src": "SW2021", "fields": fields}, {"level": level, "fields": fields}):
        try:
            df = pro.index_classify(**kwargs)
            if df is not None and not df.empty:
                return df
        except Exception as e:
            logging.debug("index_classify(%s) 尝试失败: %s", kwargs, e)
    return pd.DataFrame()


def sync_sw_sector_basic(levels: Tuple[str, ...] = _SW_INDEX_CLASSIFY_LEVELS) -> bool:
    """同步申万行业指数维表 dim_sw_sector。"""
    try:
        pro = init_tushare_pro()
        if not pro:
            logging.error("未找到有效 Tushare 配置，无法同步申万行业维表。")
            return False
        parts: List[pd.DataFrame] = []
        for lv in levels or _SW_INDEX_CLASSIFY_LEVELS:
            df = _sw_index_classify_call(pro, _normalize_sw_level(lv))
            if df is not None and not df.empty:
                parts.append(df)
            time.sleep(0.12)
        if not parts:
            logging.warning("申万行业维表同步为空：index_classify 未返回数据。")
            return False
        df_all = pd.concat(parts, ignore_index=True)
        df_all = df_all.copy()
        for c in ("index_code", "industry_name", "level", "industry_code", "is_pub", "parent_code"):
            if c not in df_all.columns:
                df_all[c] = ""
            df_all[c] = df_all[c].astype(str).fillna("")
        df_all["source"] = "TUSHARE_SW"
        df_all["updated_at"] = pd.Timestamp.now()
        df_all = df_all.drop_duplicates(subset=["index_code"], keep="first")

        def _write():
            con = get_conn()
            con.register("sw_sector_basic_df", df_all)
            try:
                con.execute(f"DROP TABLE IF EXISTS {_SW_INDEX_BASIC_TABLE}")
                con.execute(f"CREATE TABLE {_SW_INDEX_BASIC_TABLE} AS SELECT * FROM sw_sector_basic_df")
                con.commit()
            finally:
                try:
                    con.unregister("sw_sector_basic_df")
                except Exception:
                    pass

        _duckdb_write_with_lock_retry("sync_sw_sector_basic", _write, max_attempts=5)
        logging.info("✅ 申万行业维表同步完成: %s 条", len(df_all))
        return True
    except Exception as e:
        logging.error("同步申万行业维表失败: %s", e, exc_info=True)
        return False


def _ensure_sw_sector_basic_available() -> bool:
    if table_exists(_SW_INDEX_BASIC_TABLE):
        return True
    return bool(sync_sw_sector_basic())


def _fetch_sw_index_daily_one(pro, ts_code: str, start_date: str, end_date: str) -> pd.DataFrame:
    fields = "ts_code,trade_date,open,low,high,close,vol,amount,change,pct_change"
    for kwargs in (
        {"ts_code": ts_code, "start_date": start_date, "end_date": end_date, "fields": fields},
        {"ts_code": ts_code, "start_date": start_date, "end_date": end_date},
    ):
        try:
            df = pro.sw_daily(**kwargs)
            if df is not None and not df.empty:
                return df
        except Exception as e:
            logging.debug("sw_daily(%s) 拉取失败: %s", ts_code, e)
    return pd.DataFrame()


def sync_sw_sector_daily(start_date: str = "", end_date: str = "", level: str = "L1", max_sectors: int = 0) -> bool:
    """同步申万行业指数日线到 sw_sector_daily。"""
    try:
        pro = init_tushare_pro()
        if not pro:
            logging.error("未找到有效 Tushare 配置，无法同步申万行业日线。")
            return False
        if not _ensure_sw_sector_basic_available():
            return False
        lv = _normalize_sw_level(level)
        today = datetime.now().strftime("%Y%m%d")
        end = str(end_date or today).strip()
        if not start_date:
            try:
                start = (datetime.strptime(end, "%Y%m%d") - pd.Timedelta(days=180)).strftime("%Y%m%d")
            except Exception:
                start = "20240101"
        else:
            start = str(start_date).strip()

        con = get_read_conn_singleton(max_wait_sec=20.0)
        if con is None:
            return False
        df_basic = con.execute(
            f"SELECT index_code, industry_name, level FROM {_SW_INDEX_BASIC_TABLE} WHERE level = ?",
            [lv],
        ).fetchdf()
        if df_basic is None or df_basic.empty:
            logging.warning("申万行业日线同步：维表中无 level=%s 数据", lv)
            return False
        if max_sectors and int(max_sectors) > 0:
            df_basic = df_basic.head(int(max_sectors))

        parts: List[pd.DataFrame] = []
        for i, row in df_basic.iterrows():
            code = str(row.get("index_code", "")).strip()
            name = str(row.get("industry_name", "")).strip()
            if not code:
                continue
            df_one = _fetch_sw_index_daily_one(pro, code, start, end)
            if df_one is None or df_one.empty:
                continue
            df_one = df_one.copy()
            df_one["sector_code"] = code
            df_one["sector_name"] = name
            df_one["level"] = lv
            parts.append(df_one)
            if (i + 1) % 20 == 0:
                time.sleep(0.6)
            else:
                time.sleep(0.12)
        if not parts:
            logging.warning("申万行业日线同步为空: level=%s, %s-%s", lv, start, end)
            return False
        df_daily = pd.concat(parts, ignore_index=True)
        df_daily = df_daily.copy()
        if "ts_code" not in df_daily.columns:
            df_daily["ts_code"] = df_daily["sector_code"]
        df_daily["sector_code"] = df_daily["sector_code"].astype(str)
        df_daily["sector_name"] = df_daily["sector_name"].astype(str)
        df_daily["trade_date"] = df_daily["trade_date"].astype(str)
        for c in ("open", "high", "low", "close", "vol", "amount", "change", "pct_change"):
            if c not in df_daily.columns:
                df_daily[c] = 0.0
            df_daily[c] = pd.to_numeric(df_daily[c], errors="coerce").fillna(0.0)
        df_daily["source"] = "TUSHARE_SW"
        df_daily["updated_at"] = pd.Timestamp.now()
        df_daily = df_daily.drop_duplicates(subset=["sector_code", "trade_date"], keep="last")
        save_df_to_sql(df_daily, _SW_INDEX_DAILY_TABLE, if_exists="append")
        logging.info("✅ 申万行业日线同步完成: level=%s, rows=%s, %s-%s", lv, len(df_daily), start, end)
        return True
    except Exception as e:
        logging.error("同步申万行业日线失败: %s", e, exc_info=True)
        return False


def get_sw_sector_daily(sector_name: str = "", sector_code: str = "", limit: int = 120) -> pd.DataFrame:
    """读取申万行业指数日线。"""
    if not table_exists(_SW_INDEX_DAILY_TABLE):
        return pd.DataFrame()
    con = get_read_conn_singleton(max_wait_sec=10.0)
    if con is None:
        return pd.DataFrame()
    try:
        params: List[Any] = []
        where = ""
        if sector_code:
            where = "WHERE sector_code = ?"
            params.append(str(sector_code).strip())
        elif sector_name:
            where = "WHERE sector_name = ?"
            params.append(str(sector_name).strip())
        else:
            return pd.DataFrame()
        q = f"""
            SELECT * FROM {_SW_INDEX_DAILY_TABLE}
            {where}
            ORDER BY trade_date DESC
            LIMIT {int(max(1, limit))}
        """
        df = con.execute(q, params).fetchdf()
        if df is None or df.empty:
            return pd.DataFrame()
        return df.sort_values("trade_date").reset_index(drop=True)
    except Exception as e:
        logging.debug("get_sw_sector_daily 失败 [%s/%s]: %s", sector_name, sector_code, e)
        return pd.DataFrame()


def _sw_sector_trend_from_df(df: pd.DataFrame) -> Dict[str, Any]:
    if df is None or df.empty or "close" not in df.columns:
        return {}
    d = df.copy().sort_values("trade_date")
    close = pd.to_numeric(d["close"], errors="coerce").replace([np.inf, -np.inf], np.nan).dropna()
    if len(close) < 20:
        return {}
    c = float(close.iloc[-1])
    high20 = float(close.tail(20).max())
    high60 = float(close.tail(min(60, len(close))).max())
    ma20 = float(close.tail(20).mean())
    ma60 = float(close.tail(min(60, len(close))).mean()) if len(close) >= 30 else ma20
    prev20 = float(close.iloc[:-1].tail(20).max()) if len(close) > 20 else high20
    slope20 = 0.0
    if len(close) >= 25:
        base = float(close.iloc[-6])
        if abs(base) > 1e-9:
            slope20 = (ma20 - float(close.iloc[-25:-5].mean())) / abs(base) * 100.0
    bias20 = (c - ma20) / ma20 * 100.0 if abs(ma20) > 1e-9 else 0.0
    breakout_20 = bool(c >= prev20 and c >= high20 * 0.995)
    breakout_60 = bool(len(close) >= 60 and c >= high60 * 0.995)
    ma_bull = bool(c >= ma20 and ma20 >= ma60 * 0.995)
    trend_bonus = 0.0
    if breakout_20:
        trend_bonus += 1.4
    if breakout_60:
        trend_bonus += 0.9
    if ma_bull:
        trend_bonus += 0.5
    if slope20 > 0.15:
        trend_bonus += 0.4
    if bias20 > 8.0:
        trend_bonus *= 0.65
    trend_bonus = round(float(np.clip(trend_bonus, 0.0, 3.2)), 2)
    return {
        "source": "sw_sector_daily",
        "close": round(c, 4),
        "high20": round(high20, 4),
        "high60": round(high60, 4),
        "ma20": round(ma20, 4),
        "ma60": round(ma60, 4),
        "bias20": round(float(bias20), 2),
        "slope20": round(float(slope20), 2),
        "rank_breakout_20": breakout_20,
        "price_breakout_20": breakout_20,
        "price_breakout_60": breakout_60,
        "top8_persist": False,
        "top12_persist": ma_bull,
        "trend_improving": bool(slope20 > 0.15),
        "trend_bonus": trend_bonus,
    }


def _sw_name_tokens(name: str) -> Set[str]:
    text = str(name or "").strip()
    if not text:
        return set()
    toks: Set[str] = {text.lower()}
    if len(text) >= 2:
        for i in range(len(text) - 1):
            s = text[i:i + 2].strip()
            if s:
                toks.add(s.lower())
    return toks


def _sw_theme_tokens(name: str) -> Set[str]:
    text = str(name or "").strip()
    seeds: Set[str] = set()
    if any(k in text for k in ("化工", "化纤", "塑料", "橡胶", "农药", "涂料", "原料")):
        seeds |= {"化工", "化纤", "塑料", "橡胶", "农药", "原料"}
    if any(k in text for k in ("金属", "铜", "铝", "黄金", "锌", "稀土", "小金属")):
        seeds |= {"金属", "铜", "铝", "黄金", "锌", "稀土", "小金属"}
    if any(k in text for k in ("医药", "制药", "医疗", "生物", "中药")):
        seeds |= {"医药", "制药", "医疗", "生物", "中药"}
    if any(k in text for k in ("电子", "半导", "芯片", "元件", "元器")):
        seeds |= {"电子", "半导", "芯片", "元件", "元器"}
    if any(k in text for k in ("计算机", "软件", "互联网", "IT", "数据")):
        seeds |= {"计算机", "软件", "互联网", "it", "数据"}
    if any(k in text for k in ("通信", "电信", "运营", "光通信")):
        seeds |= {"通信", "电信", "运营", "光通信"}
    if any(k in text for k in ("设备", "机械", "机床", "电气", "电力", "光伏", "储能")):
        seeds |= {"设备", "机械", "机床", "电气", "电力", "光伏", "储能"}
    if any(k in text for k in ("汽车", "整车", "配件", "摩托")):
        seeds |= {"汽车", "整车", "配件", "摩托"}
    if any(k in text for k in ("传媒", "影视", "出版", "广告", "游戏")):
        seeds |= {"传媒", "影视", "出版", "广告", "游戏"}
    if any(k in text for k in ("食品", "饮料", "白酒", "啤酒", "乳制")):
        seeds |= {"食品", "饮料", "白酒", "啤酒", "乳制"}
    if any(k in text for k in ("农业", "农林", "牧渔", "种植", "饲料", "渔业")):
        seeds |= {"农业", "农林", "牧渔", "种植", "饲料", "渔业"}
    if any(k in text for k in ("证券", "保险", "金融", "非银")):
        seeds |= {"证券", "保险", "金融", "非银"}
    if any(k in text for k in ("家电", "电器")):
        seeds |= {"家电", "电器"}
    if any(k in text for k in ("旅游", "酒店", "餐饮", "服务")):
        seeds |= {"旅游", "酒店", "餐饮", "服务"}
    return {str(x).lower() for x in seeds if str(x).strip()}


def _sw_name_norm(name: str) -> str:
    text = str(name or "").strip()
    if not text:
        return ""
    replacements = {
        "基础化工": "化工",
        "化工原料": "化工",
        "化学原料": "化工",
        "有色金属": "金属",
        "小金属": "金属",
        "贵金属": "金属",
        "电力设备": "电气设备",
        "电气设备": "电气设备",
        "机械设备": "机械设备",
        "专用设备": "机械设备",
        "通用设备": "机械设备",
        "医药生物": "医药",
        "化学制药": "医药",
        "生物制品": "医药",
        "中药": "医药",
        "电子": "电子",
        "半导体": "电子",
        "元器件": "电子",
        "计算机": "计算机",
        "软件服务": "计算机",
        "互联网": "计算机",
        "通信": "通信",
        "通信设备": "通信",
        "汽车": "汽车",
        "汽车零部件": "汽车",
        "汽车配件": "汽车",
        "非银金融": "非银金融",
        "证券": "非银金融",
        "保险": "非银金融",
        "传媒": "传媒",
        "文化传媒": "传媒",
        "食品饮料": "食品饮料",
        "农林牧渔": "农林牧渔",
        "社会服务": "社会服务",
        "家用电器": "家用电器",
    }
    for k, v in replacements.items():
        if k in text:
            return v
    return text


def suggest_sw_industry_name_mapping(system_names: Optional[List[str]] = None, top_k: int = 3) -> Dict[str, List[Dict[str, Any]]]:
    """给系统行业名生成申万 L1 行业名候选映射建议。"""
    con = get_read_conn_singleton(max_wait_sec=10.0)
    if con is None or not table_exists(_SW_INDEX_BASIC_TABLE):
        return {}
    try:
        df_sw = con.execute(f"SELECT industry_name FROM {_SW_INDEX_BASIC_TABLE} WHERE level = 'L1'").fetchdf()
        sw_names = [str(x).strip() for x in df_sw["industry_name"].tolist() if str(x).strip()] if df_sw is not None and not df_sw.empty else []
    except Exception:
        sw_names = []
    if not sw_names:
        return {}
    names = [str(x).strip() for x in (system_names or []) if str(x).strip()]
    if not names:
        dim_table = "dim_security" if table_exists("dim_security") else ("stock_basic" if table_exists("stock_basic") else "")
        if dim_table:
            try:
                df_sys = con.execute(f"SELECT DISTINCT industry FROM {dim_table} WHERE industry IS NOT NULL AND industry != ''").fetchdf()
                names = [str(x).strip() for x in df_sys["industry"].tolist() if str(x).strip()] if df_sys is not None and not df_sys.empty else []
            except Exception:
                names = []
    out: Dict[str, List[Dict[str, Any]]] = {}
    sw_tok = {nm: _sw_name_tokens(nm) for nm in sw_names}
    sw_theme = {nm: _sw_theme_tokens(nm) for nm in sw_names}
    sw_norm = {nm: _sw_name_norm(nm) for nm in sw_names}
    for sys_nm in names:
        sys_tok = _sw_name_tokens(sys_nm)
        sys_theme = _sw_theme_tokens(sys_nm)
        sys_norm = _sw_name_norm(sys_nm)
        cand: List[Dict[str, Any]] = []
        for sw_nm in sw_names:
            score = 0.0
            reasons: List[str] = []
            if sys_nm == sw_nm:
                score = 1.0
                reasons.append("exact")
            else:
                if sys_norm and sys_norm == sw_norm.get(sw_nm, ""):
                    score += 0.72
                    reasons.append("norm")
                if sys_nm in sw_nm or sw_nm in sys_nm:
                    score += 0.50
                    reasons.append("contains")
                inter = sys_tok & sw_tok.get(sw_nm, set())
                if inter:
                    score += min(0.30, 0.10 * len(inter))
                    reasons.append("token")
                theme_inter = sys_theme & sw_theme.get(sw_nm, set())
                if theme_inter:
                    score += min(0.38, 0.12 * len(theme_inter))
                    reasons.append("theme")
                if ("设备" in sys_nm and "设备" in sw_nm) or ("金属" in sys_nm and "金属" in sw_nm):
                    score += 0.10
                    reasons.append("shared_keyword")
                if ("医药" in sys_nm and "医药" in sw_nm) or ("计算机" in sys_nm and "计算机" in sw_nm):
                    score += 0.16
                    reasons.append("core_keyword")
                if "设备" in sys_nm and "设备" in sw_nm and sys_theme and sw_theme.get(sw_nm, set()) and not (sys_theme & sw_theme.get(sw_nm, set())):
                    score *= 0.72
                    reasons.append("device_penalty")
            score = float(np.clip(score, 0.0, 1.0))
            if score > 0:
                cand.append({"sw_industry": sw_nm, "score": round(score, 4), "reason": "+".join(reasons)})
        cand.sort(key=lambda x: x["score"], reverse=True)
        out[sys_nm] = cand[: max(1, int(top_k))]
    return out


def save_sw_industry_name_mapping(mapping: Dict[str, str]) -> bool:
    """保存系统行业名 -> 申万行业名 映射表。"""
    if not isinstance(mapping, dict) or not mapping:
        return False
    rows = []
    now_ts = pd.Timestamp.now()
    for k, v in mapping.items():
        sk = str(k or "").strip()
        sv = str(v or "").strip()
        if not sk or not sv:
            continue
        rows.append({"system_industry": sk, "sw_industry": sv, "source": "MANUAL_OR_SUGGESTED", "updated_at": now_ts})
    if not rows:
        return False
    df_map = pd.DataFrame(rows).drop_duplicates(subset=["system_industry"], keep="last")
    save_df_to_sql(df_map, _SW_INDUSTRY_MAP_TABLE, if_exists="append")
    return True


def get_saved_sw_industry_name_mapping() -> Dict[str, str]:
    if not table_exists(_SW_INDUSTRY_MAP_TABLE):
        return {}
    con = get_read_conn_singleton(max_wait_sec=10.0)
    if con is None:
        return {}
    try:
        df = con.execute(
            f"SELECT system_industry, sw_industry FROM {_SW_INDUSTRY_MAP_TABLE} WHERE system_industry IS NOT NULL AND sw_industry IS NOT NULL"
        ).fetchdf()
        if df is None or df.empty:
            return {}
        out: Dict[str, str] = {}
        for _, row in df.iterrows():
            k = str(row.get("system_industry", "")).strip()
            v = str(row.get("sw_industry", "")).strip()
            if k and v:
                out[k] = v
        return out
    except Exception as e:
        logging.debug("get_saved_sw_industry_name_mapping 失败: %s", e)
        return {}


def get_sw_sector_trend_context(sector_names: Optional[List[str]] = None, limit: int = 120) -> Dict[str, Dict[str, Any]]:
    """返回 sector_name -> 申万行业 K 线趋势上下文。"""
    if not table_exists(_SW_INDEX_DAILY_TABLE):
        return {}
    names = [str(x).strip() for x in (sector_names or []) if str(x).strip()]
    if not names:
        if not table_exists(_SW_INDEX_BASIC_TABLE):
            return {}
        con = get_read_conn_singleton(max_wait_sec=10.0)
        if con is None:
            return {}
        try:
            df_names = con.execute(f"SELECT industry_name FROM {_SW_INDEX_BASIC_TABLE} WHERE level = 'L1'").fetchdf()
            names = df_names["industry_name"].astype(str).tolist() if df_names is not None and not df_names.empty else []
        except Exception:
            names = []
    saved_map = get_saved_sw_industry_name_mapping()
    out: Dict[str, Dict[str, Any]] = {}
    for nm in names:
        lookup_name = saved_map.get(nm, nm)
        df = get_sw_sector_daily(sector_name=lookup_name, limit=limit)
        ctx = _sw_sector_trend_from_df(df)
        if ctx:
            ctx["query_name"] = nm
            ctx["mapped_sw_name"] = lookup_name
            out[nm] = ctx
    return out


def diagnose_sw_sector_coverage(sample_top_n: int = 30) -> Dict[str, Any]:
    """申万行业 K 线诊断层。"""
    out: Dict[str, Any] = {
        "ok": False,
        "tables": {
            "dim_sw_sector_exists": bool(table_exists(_SW_INDEX_BASIC_TABLE)),
            "sw_sector_daily_exists": bool(table_exists(_SW_INDEX_DAILY_TABLE)),
            "dim_security_exists": bool(table_exists("dim_security")),
            "stock_basic_exists": bool(table_exists("stock_basic")),
        },
        "counts": {},
        "match": {},
        "top_industries": [],
        "unmatched_industries": [],
        "trend_context_count": 0,
        "trend_bonus_positive_count": 0,
        "suggestions": [],
    }
    con = get_read_conn_singleton(max_wait_sec=15.0)
    if con is None:
        out["suggestions"].append("无法获取 DuckDB 只读连接，请确认没有长事务占用。")
        return out

    try:
        sw_l1_names: Set[str] = set()
        if table_exists(_SW_INDEX_BASIC_TABLE):
            df_sw = con.execute(
                f"SELECT industry_name, level FROM {_SW_INDEX_BASIC_TABLE} WHERE industry_name IS NOT NULL AND industry_name != ''"
            ).fetchdf()
            out["counts"]["dim_sw_sector_rows"] = int(len(df_sw)) if df_sw is not None else 0
            if df_sw is not None and not df_sw.empty:
                sw_l1_names = {
                    str(r.get("industry_name", "")).strip()
                    for _, r in df_sw.iterrows()
                    if str(r.get("level", "")).strip().upper() == "L1" and str(r.get("industry_name", "")).strip()
                }
                out["counts"]["sw_l1_count"] = int(len(sw_l1_names))
        else:
            out["counts"]["dim_sw_sector_rows"] = 0
            out["suggestions"].append("缺少 dim_sw_sector，请先运行 sync_sw_sector_basic()。")

        if table_exists(_SW_INDEX_DAILY_TABLE):
            row = con.execute(
                f"SELECT COUNT(*) AS rows, COUNT(DISTINCT sector_name) AS sectors, MIN(trade_date), MAX(trade_date) FROM {_SW_INDEX_DAILY_TABLE}"
            ).fetchone()
            out["counts"]["sw_sector_daily_rows"] = int(row[0] or 0) if row else 0
            out["counts"]["sw_sector_daily_sector_count"] = int(row[1] or 0) if row else 0
            out["counts"]["sw_sector_daily_min_date"] = str(row[2] or "") if row else ""
            out["counts"]["sw_sector_daily_max_date"] = str(row[3] or "") if row else ""
        else:
            out["counts"]["sw_sector_daily_rows"] = 0
            out["suggestions"].append("缺少 sw_sector_daily，请运行 sync_sw_sector_daily(level='L1')。")

        dim_table = "dim_security" if table_exists("dim_security") else ("stock_basic" if table_exists("stock_basic") else "")
        sys_industries: Set[str] = set()
        if dim_table:
            df_ind = con.execute(
                f"""
                SELECT industry, COUNT(*) AS n
                FROM {dim_table}
                WHERE industry IS NOT NULL AND industry != ''
                GROUP BY industry
                ORDER BY n DESC
                """
            ).fetchdf()
            if df_ind is not None and not df_ind.empty:
                sys_industries = {str(x).strip() for x in df_ind["industry"].tolist() if str(x).strip()}
                out["counts"]["system_industry_count"] = int(len(sys_industries))
                exact_hits = sorted(sys_industries & sw_l1_names)
                unmatched = sorted(sys_industries - sw_l1_names)
                saved_map = get_saved_sw_industry_name_mapping()
                mapped_hits = sorted([x for x in unmatched if saved_map.get(x, "") in sw_l1_names])
                suggestions_map = suggest_sw_industry_name_mapping(unmatched, top_k=3)
                out["match"] = {
                    "exact_hit_count": int(len(exact_hits)),
                    "mapped_hit_count": int(len(mapped_hits)),
                    "system_industry_count": int(len(sys_industries)),
                    "sw_l1_count": int(len(sw_l1_names)),
                    "exact_hit_rate": round(len(exact_hits) / max(len(sys_industries), 1), 4),
                    "effective_hit_rate": round((len(exact_hits) + len(mapped_hits)) / max(len(sys_industries), 1), 4),
                    "exact_hits": exact_hits,
                    "mapped_hits": mapped_hits,
                }
                out["unmatched_industries"] = unmatched[:80]
                out["mapping_suggestions"] = {
                    k: v for k, v in suggestions_map.items() if k in set(unmatched[:80])
                }
                out["saved_mapping"] = saved_map
                out["top_industries"] = [
                    {"industry": str(r.get("industry", "")), "stock_count": int(r.get("n", 0) or 0)}
                    for _, r in df_ind.head(int(max(1, sample_top_n))).iterrows()
                ]
        else:
            out["suggestions"].append("缺少 dim_security/stock_basic，无法诊断股票行业覆盖率。")

        ctx = get_sw_sector_trend_context(list(sw_l1_names), limit=120) if sw_l1_names else {}
        out["trend_context_count"] = int(len(ctx))
        out["trend_bonus_positive_count"] = int(
            sum(1 for v in ctx.values() if isinstance(v, dict) and float(v.get("trend_bonus", 0.0) or 0.0) > 0)
        )
        out["trend_bonus_top"] = sorted(
            [
                {"industry": k, "trend_bonus": float(v.get("trend_bonus", 0.0) or 0.0), "source": v.get("source", "")}
                for k, v in ctx.items()
                if isinstance(v, dict)
            ],
            key=lambda x: x["trend_bonus"],
            reverse=True,
        )[:20]

        if out["counts"].get("sw_sector_daily_rows", 0) <= 0:
            out["suggestions"].append("申万行业日线为空，板块趋势加分会回退到 sector_rank_history 排名近似逻辑。")
        if out.get("match", {}).get("exact_hit_rate", 0.0) < 0.5:
            out["suggestions"].append("系统行业名与申万 L1 精确匹配率偏低，建议采用下方映射建议并保存映射。")
        if out.get("match", {}).get("effective_hit_rate", 0.0) > out.get("match", {}).get("exact_hit_rate", 0.0):
            out["suggestions"].append("已检测到可提升的行业映射命中率，保存建议映射后，P1 板块趋势加分覆盖率会提高。")
        if out["trend_context_count"] <= 0 and out["counts"].get("sw_sector_daily_rows", 0) > 0:
            out["suggestions"].append("申万日线已有数据但趋势上下文为空，可能是日线少于 20 条或行业名未命中。")
        out["ok"] = bool(out["counts"].get("sw_sector_daily_rows", 0) > 0 and out["trend_context_count"] > 0)
        return out
    except Exception as e:
        out["error"] = str(e)
        out["suggestions"].append(f"诊断异常: {e}")
        logging.warning("diagnose_sw_sector_coverage 失败: %s", e, exc_info=True)
        return out


def sync_and_diagnose_sw_sector(start_date: str = "", end_date: str = "", level: str = "L1") -> Dict[str, Any]:
    """一键同步申万维表/日线后返回覆盖率诊断。"""
    from data.db_core._schema_v26 import sync_stock_basic
    basic_ok = bool(sync_sw_sector_basic())
    daily_ok = bool(sync_sw_sector_daily(start_date=start_date, end_date=end_date, level=level)) if basic_ok else False
    diag = diagnose_sw_sector_coverage()
    diag["sync"] = {"basic_ok": basic_ok, "daily_ok": daily_ok, "level": _normalize_sw_level(level)}
    return diag


def get_latest_sector_ranking():
    """按行业聚合最新交易日平均涨跌幅。"""
    from data.db_core._connection import _SECTOR_RANK_LAST_SB_SYNC_TRY_TS, _SECTOR_RANK_LAST_SB_WARN_TS, _SECTOR_RANK_SB_SYNC_COOLDOWN_SEC, _SECTOR_RANK_WARN_COOLDOWN_SEC
    from data.db_core._schema_v26 import sync_stock_basic
    if not (table_exists("dim_security") or table_exists("stock_basic")):
        now_ts = time.time()
        if now_ts - float(_SECTOR_RANK_LAST_SB_SYNC_TRY_TS) >= float(_SECTOR_RANK_SB_SYNC_COOLDOWN_SEC):
            _SECTOR_RANK_LAST_SB_SYNC_TRY_TS = now_ts
            try:
                ok_sync = bool(sync_stock_basic())
                if ok_sync and table_exists("stock_basic"):
                    logging.info("get_latest_sector_ranking: 已自动补齐 stock_basic，恢复板块排名计算。")
            except Exception as e:
                logging.debug("get_latest_sector_ranking: 自动补齐 stock_basic 失败: %s", e, exc_info=True)
        if not table_exists("stock_basic"):
            if now_ts - float(_SECTOR_RANK_LAST_SB_WARN_TS) >= float(_SECTOR_RANK_WARN_COOLDOWN_SEC):
                _SECTOR_RANK_LAST_SB_WARN_TS = now_ts
                logging.warning(
                    "get_latest_sector_ranking: 无 stock_basic 表，已尝试自动补齐但未成功；"
                    "请在侧栏「数据底座」同步股票基础信息。"
                )
            return {}

    if not (table_exists('vw_daily_data_compat') or table_exists('daily_data')) or not (table_exists('dim_security') or table_exists('stock_basic')):
        logging.debug("get_latest_sector_ranking: 日线/维表缺失，返回空结果")
        return {}

    con = get_read_conn_singleton()
    if con is None:
        logging.warning("get_latest_sector_ranking: 无法获取只读连接，返回空结果")
        return {}
    try:
        last_date_row = con.execute("SELECT MAX(trade_date) FROM daily_data").fetchone()
        if not last_date_row or not last_date_row[0]:
            logging.debug("get_latest_sector_ranking: 未取到 latest trade_date，返回空结果")
            return {}
        last_date = last_date_row[0]

        source_table = "vw_daily_data_compat" if table_exists("vw_daily_data_compat") else "daily_data"
        dim_table = "dim_security" if table_exists("dim_security") else "stock_basic"
        query = f"""
            SELECT
                b.industry,
                AVG(d.pct_chg) as avg_pct_chg,
                COUNT(d.ts_code) as stock_count
            FROM {source_table} d
            JOIN {dim_table} b ON d.ts_code = b.ts_code
            WHERE d.trade_date = ?
              AND b.industry IS NOT NULL
              AND b.industry != ''
            GROUP BY b.industry
            HAVING COUNT(d.ts_code) >= 5
            ORDER BY avg_pct_chg DESC
        """
        df_sector = con.execute(query, [last_date]).fetchdf()

        if df_sector.empty:
            logging.debug("get_latest_sector_ranking: 行业聚合结果为空，返回空映射")
            return {}
        return dict(zip(df_sector['industry'], df_sector['avg_pct_chg']))
    except Exception as e:
        logging.error("计算板块排名异常: %s", e, exc_info=True)
        return {}


def get_stock_industry(ts_code):
    """查询单只股票行业。"""
    source_table = "dim_security" if table_exists("dim_security") else "stock_basic"
    if not table_exists(source_table):
        logging.debug("get_stock_industry: %s 表不存在，返回未知 [%s]", source_table, ts_code)
        return "未知"
    con = get_read_conn_singleton()
    if con is None:
        logging.warning("get_stock_industry: 无法获取只读连接，返回未知 [%s]", ts_code)
        return "未知"
    try:
        res = con.execute(f"SELECT industry FROM {source_table} WHERE ts_code = ?", [str(ts_code)]).fetchone()
        return res[0] if res else "未知"
    except Exception as e:
        logging.debug("get_stock_industry 查询失败 [%s]: %s", ts_code, e, exc_info=True)
        return "未知"


def get_all_basic_industry():
    """返回 ts_code -> industry 全表映射。"""
    if not (table_exists("dim_security") or table_exists("stock_basic")):
        from data.db_core._schema_v26 import sync_stock_basic
        sync_stock_basic()
    source_table = "dim_security" if table_exists("dim_security") else "stock_basic"
    if not table_exists(source_table):
        return {}
    con = get_read_conn_singleton()
    try:
        df = con.execute(f"SELECT ts_code, industry FROM {source_table} WHERE industry IS NOT NULL AND industry != ''").fetchdf()
        return dict(zip(df['ts_code'], df['industry']))
    except Exception as e:
        logging.error("获取全市场行业映射异常: %s", e, exc_info=True)
        return {}


def _fill_names_from_tushare_map(want: frozenset, out: dict) -> None:
    """用 get_stock_names() 全市场映射补全 out 中仍缺的键。"""
    try:
        remote = get_stock_names()
        if not remote:
            return
        rem_up = {
            str(k).strip().upper(): str(v).strip()
            for k, v in remote.items()
            if str(k).strip()
        }
        for u in want:
            if out.get(u):
                continue
            alt = rem_up.get(u)
            if alt:
                from data.db_core._connection import normalize_stock_display_name
                out[u] = normalize_stock_display_name(alt)
    except Exception as e:
        logging.debug("map_ts_codes_to_names_local: Tushare 名称回退失败: %s", e)


def map_ts_codes_to_names_local(ts_codes):
    """从本地 stock_basic 批量解析 ts_code -> 中文简称。"""
    if not ts_codes:
        return {}
    uniq_upper = []
    seen = set()
    for c in ts_codes:
        s = str(c).strip() if c is not None else ""
        if not s:
            continue
        u = s.upper()
        if u in seen:
            continue
        seen.add(u)
        uniq_upper.append(u)
    if not uniq_upper:
        return {}
    want = frozenset(uniq_upper)
    out: dict = {}

    if not table_exists("stock_basic"):
        try:
            from data.db_core._schema_v26 import sync_stock_basic
            sync_stock_basic()
        except Exception as e:
            logging.debug("map_ts_codes_to_names_local: sync_stock_basic(缺表): %s", e)

    if table_exists("stock_basic"):
        con = get_read_conn_singleton()
        try:
            df = con.execute("SELECT ts_code, name FROM stock_basic").fetchdf()
            if df is None or df.empty:
                try:
                    from data.db_core._schema_v26 import sync_stock_basic
                    sync_stock_basic()
                    df = con.execute("SELECT ts_code, name FROM stock_basic").fetchdf()
                except Exception as e:
                    logging.debug("map_ts_codes_to_names_local: 空表重同步失败: %s", e)
            if df is not None and not df.empty:
                from data.db_core._connection import normalize_stock_display_name
                for _, r in df.iterrows():
                    tc_raw = str(r.get("ts_code", "")).strip()
                    if not tc_raw:
                        continue
                    tc_u = tc_raw.upper()
                    if tc_u not in want:
                        continue
                    nm = normalize_stock_display_name(str(r.get("name", "") or "").strip())
                    out[tc_u] = nm
        except Exception as e:
            logging.warning("map_ts_codes_to_names_local: 读 stock_basic 失败: %s", e)

    if len(out) < len(want):
        _fill_names_from_tushare_map(want, out)
    return out


_INDEX_LATEST_CACHE: Dict[str, Tuple[float, Optional[Dict[str, Any]]]] = {}
_INDEX_LATEST_TTL_SEC = 45.0


def get_index_latest_from_daily_data(ts_code: str) -> Optional[Dict[str, Any]]:
    """返回 {close, pct_chg}；无数据或异常时 None。带 45s 进程内缓存。"""
    code = str(ts_code or "").strip()
    if not code:
        return None
    now = time.monotonic()
    hit = _INDEX_LATEST_CACHE.get(code)
    if hit is not None:
        ts, payload = hit
        if (now - ts) < _INDEX_LATEST_TTL_SEC and payload is not None:
            return dict(payload)
    try:
        con = get_read_conn_singleton()
        if con is None:
            logging.warning("get_index_latest_from_daily_data: 无法获取只读连接，返回 None [%s]", code)
            _INDEX_LATEST_CACHE[code] = (now, None)
            return None
        source_table = "vw_daily_data_compat" if table_exists("vw_daily_data_compat") else "daily_data"
        row = con.execute(
            f"""
            SELECT close, pct_chg FROM {source_table}
            WHERE ts_code = ? ORDER BY trade_date DESC LIMIT 1
            """,
            [code],
        ).fetchone()
    except Exception as e:
        logging.debug("get_index_latest_from_daily_data 失败 [%s]: %s", code, e, exc_info=True)
        row = None
    if not row:
        _INDEX_LATEST_CACHE[code] = (now, None)
        return None
    try:
        close_v = float(row[0])
    except (TypeError, ValueError):
        _INDEX_LATEST_CACHE[code] = (now, None)
        return None
    try:
        pct = float(row[1]) if row[1] is not None else 0.0
    except (TypeError, ValueError):
        pct = 0.0
    out: Dict[str, Any] = {"close": close_v, "pct_chg": pct}
    _INDEX_LATEST_CACHE[code] = (now, out)
    return dict(out)
