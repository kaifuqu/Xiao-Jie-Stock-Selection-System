# -*- coding: utf-8 -*-
"""
data/fetcher/_client.py
原 data/data_fetcher.py L1-L860（V26.88 拆分）

【职责】
- 异常类（DataFetchCriticalError / DataFetchSkippableError）
- 全局常量（ALL_55_COLS / P1_ELEVEN_DIM_SOURCE_COLUMNS / RECENT_FORCE_RESYNC_TAIL / 限速参数 / 退避参数）
- Tushare 客户端初始化（init_pro）
- 熔断 + 企微告警（raise_data_fetch_critical）
- 健康埋点（_record_sync_health）
- API 重试包装器（retry_api，含退避 + 切直连兜底）
- 分块拉取（fetch_chunked / fetch_trade_date_fallback / fetch_prefer_trade_date）
- ts_code 归一化辅助（_normalize_ts_code_val / _normalize_ts_code_series / _trade_date_for_sql）
- 错误识别（_is_rate_or_network_backoff / _fatal_token_error / _is_soft_quota_error / _is_business_invalid_request / _error_suggests_dead_loopback_proxy）

【公开 API】（10 个，全 SHIM_API.md 锁住）
- DataFetchCriticalError / DataFetchSkippableError
- raise_data_fetch_critical
- ALL_55_COLS / P1_ELEVEN_DIM_SOURCE_COLUMNS / RECENT_FORCE_RESYNC_TAIL / CRITICAL_FETCH
- init_pro / retry_api
- fetch_chunked / fetch_trade_date_fallback / fetch_prefer_trade_date

【注意】CRITICAL_FETCH 在原文件 2014 行定义，不在本文件。它将在 _hithink_fallback.py 中暴露。
【注意】get_p0_codes / check_data_completeness* 在 _raw_day_data.py 中暴露。
"""
import functools
import json
import logging
import os
import random
import re
import threading
import time
import traceback
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests  # noqa: F401  # type: ignore  # 用于 _is_rate_or_network_backoff 类型检查

import constants
import tushare as ts
import yaml

# ==================== 实盘熔断：禁止「空表静默」继续选股 ====================
class DataFetchCriticalError(RuntimeError):
    """行情数据拉取不可用：无 Token、鉴权失败、或网络/API 在后重试后仍失败。"""


class DataFetchSkippableError(RuntimeError):
    """行情数据拉取业务级错误（如"请指定正确的接口名"/接口无权限/接口已下线等）。"""


pd.set_option('future.no_silent_downcasting', True)
logging.basicConfig(level=logging.INFO, format='%(asctime)s [数据管道] %(message)s')

_BJ_TZ = ZoneInfo("Asia/Shanghai")


def _now_bj_naive() -> datetime:
    """北京时间（naive datetime）。"""
    return datetime.now(_BJ_TZ).replace(tzinfo=None)


# 企微正文固定话术（与产品要求一致，便于值班识别）
_FUSE_ALERT_BODY = (
    "🚨【实盘熔断】行情数据拉取彻底失败！Tushare 无响应或 Token 失效，为防错算，"
    "系统已强行终止本轮扫描，请立刻检查服务器网络！"
)


def raise_data_fetch_critical(reason: str, cause: Optional[BaseException] = None) -> None:
    """先推企微强告警（带 dedup），再抛 DataFetchCriticalError。"""
    detail = _FUSE_ALERT_BODY
    if reason:
        detail = f"{_FUSE_ALERT_BODY}\n详情：{reason}"
    if cause is not None:
        detail = f"{detail}\n末次异常：{cause!s}"
    detail = f"{detail}\n根因摘要：{_classify_data_sync_root_cause(reason, cause)}"
    try:
        from core.notification_gateway import notify_wechat_system_alert
        notify_wechat_system_alert(
            title="【实盘熔断】行情数据拉取失败",
            detail=detail[:2000],
            category="data_fetch_critical",
            dedup_key="data_fetch_tushare_fuse",
        )
    except Exception:
        pass
    if cause is not None:
        raise DataFetchCriticalError(reason) from cause
    raise DataFetchCriticalError(reason)


# ==================== 0) 日线宽表字段契约（产品与 P2–P5 对齐）====================
ALL_55_COLS = [
    'open', 'high', 'low', 'close', 'pre_close', 'pct_chg', 'vol', 'amount', 'turnover_rate_f', 'vol_ratio',
    'pe_ttm', 'pb', 'ps_ttm', 'dv_ratio', 'total_mv', 'circ_mv', 'adj_factor',
    'ma5', 'ma10', 'ma20', 'ma60', 'ma120', 'ma250',
    'vol_ma5', 'vol_ma10', 'vol_ma20',
    'ma20_slope_5', 'high_20', 'low_60',
    'macd', 'macd_signal', 'macd_hist', 'rsi_14', 'kdj_k', 'kdj_d', 'boll_upper', 'boll_lower', 'cci', 'bias_20', 'atr_pct',
    'net_elg_amount', 'net_main_amount', 'inst_net_buy', 'rz_net_buy', 'rzmre',
    'cost_5th', 'cost_50th', 'cost_95th', 'avg_cost', 'winner_rate', 'cyq_concentration',
    'nineturn_signal', 'limit_times', 'strth', 'forecast_type',
    'capital_resonance_score',
    'fund_memory_score',
]

P1_ELEVEN_DIM_SOURCE_COLUMNS = (
    "turnover_rate_f", "vol", "close", "circ_mv", "amount",
    "ma20", "ma60", "net_main_amount", "max_60d_pct",
    "pct_chg", "vol_ratio", "bias_20", "ma20_slope_5", "pe_ttm", "pe",
)

# 近端最后 K 个交易日：即使库中已有该 trade_date，仍入队重扫。
RECENT_FORCE_RESYNC_TAIL = 2

# 指数退避参数
_BACKOFF_CAP_SEC = 15.0
_BACKOFF_BASE_SEC = 0.4
_RETRY_MAX_ATTEMPTS_FLOOR = 3

# 【P0-2 加速 2026-11-14】直连兜底成功后的「代理失联快速直连窗口」：
# 窗口期内所有 retry_api 调用直接走直连（保留限流器记账），不再空撞死代理。
_DIRECT_ONLY_SEC = 600.0
_DIRECT_ONLY_UNTIL = 0.0

# V26 分层表最近同步窗口
_V26_LAYER_RECENT_TRADE_DAYS = 30

# UPSERT 批次 checkpoint
_UPSERT_BATCH_CHECKPOINT_ROWS = 100_000

_PROXY_ENV_KEYS = (
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
    "http_proxy", "https_proxy", "all_proxy",
)


@contextmanager
def _no_proxy_env():
    """临时清除进程内代理环境变量并强制绕过系统代理，供 Tushare/requests 直连（finally 恢复原值）。

    【2026-11-14 修复】仅 pop HTTP(S)_PROXY 环境变量并不等于「直连」：requests 在
    环境变量为空时会回退读取 Windows 注册表代理（ProxyEnable=1 / ProxyServer=127.0.0.1:7897）。
    这正是 11-14 日志里「直连兜底仍失败、错误仍是代理拒绝」的根因。
    现在同时设置 NO_PROXY='*'（requests 语义上的全局绕过），退出时恢复原值。
    """
    saved: dict = {}
    wildcard_keys = ("NO_PROXY", "no_proxy")
    try:
        for k in _PROXY_ENV_KEYS + wildcard_keys:
            if k in os.environ:
                saved[k] = os.environ.pop(k)
        os.environ["NO_PROXY"] = "*"
        os.environ["no_proxy"] = "*"
        yield
    finally:
        for k in ("NO_PROXY", "no_proxy"):
            os.environ.pop(k, None)
        for k, v in saved.items():
            os.environ[k] = v


def _proxy_env_snapshot() -> str:
    parts = []
    for k in _PROXY_ENV_KEYS:
        v = os.environ.get(k)
        if v:
            parts.append(f"{k}={v}")
    return "; ".join(parts) if parts else "(none)"


def _error_suggests_dead_loopback_proxy(exc: BaseException) -> bool:
    s = str(exc).lower()
    if "timed out" not in s and "timeout" not in s:
        return False
    if "127.0.0.1" in s or "localhost" in s:
        return True
    for k in _PROXY_ENV_KEYS:
        v = (os.environ.get(k) or "").lower()
        if not v:
            continue
        if "127.0.0.1" in v or "localhost" in v:
            return True
    return False


def _dead_loopback_proxy_now() -> bool:
    """端口级判断：配置了 loopback 代理且端口已死 → True（单次 0.35s TCP 探测）。

    背景（2026-11-14）：代理进程退出时，requests 每次调用都先连代理端口再失败，
    主接口要耗完 6 次重试 + 指数退避（~50s）才轮到直连兜底——verify_system 一次
    体检因此要空烧好几分钟。这里在**首次网络失败后**直接确认代理已死并跳过剩余
    重试，把「代理挂 → 直连恢复」的时延从分钟级降到秒级。
    返回 False 表示「无法确认代理死」（环境变量/注册表无 loopback 代理，或端口活着）。
    """
    import socket as _socket

    candidates: list = []
    for k in _PROXY_ENV_KEYS:
        v = os.environ.get(k)
        if v:
            candidates.append(str(v))
    if os.name == "nt":
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
            ) as key:
                try:
                    enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
                    server, _ = winreg.QueryValueEx(key, "ProxyServer")
                except OSError:
                    enabled, server = 0, ""
                if int(enabled or 0) and server:
                    candidates.append(str(server))
        except Exception:
            pass
    for c in candidates:
        for token in c.replace(";", " ").replace("=", " ").split():
            parts = token.split(":")
            if len(parts) == 2 and parts[1].isdigit() and parts[0] in ("127.0.0.1", "localhost"):
                try:
                    with _socket.create_connection((parts[0], int(parts[1])), timeout=0.35):
                        return False  # 端口活着：不提前放弃重试
                except Exception:
                    return True  # 配了 loopback 代理但端口拒绝 → 代理已死
    return False


def _local_http_proxy_configured() -> bool:
    """本机是否真的配置了 HTTP 代理（环境变量或 Windows 注册表 ProxyEnable=1）。

    【2026-11-19】用于区分「真·代理失联」与「其他错误后的直连兜底」：
    OpenVPN 是网络层 VPN，不产生 HTTP 代理；本机若两者皆无，就不该出现"代理失联"字样，
    更不该推送企微告警（实测把 Tushare 限流熔断误报成代理失联）。
    """
    for k in _PROXY_ENV_KEYS:
        if os.environ.get(k):
            return True
    if os.name == "nt":
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
            ) as key:
                try:
                    enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
                    server, _ = winreg.QueryValueEx(key, "ProxyServer")
                except OSError:
                    return False
                return bool(int(enabled or 0)) and bool(str(server or "").strip())
        except Exception:
            return False
    return False


def _classify_data_sync_root_cause(detail: str = "", cause: Optional[BaseException] = None) -> str:
    """将同步失败归因为可执行摘要。"""
    tail = str(cause) if cause is not None else ""
    text = f"{detail}\n{tail}".lower()
    if any(k in text for k in ("token", "pro is none", "未初始化", "permission", "auth", "鉴权", "401", "403", "权限")):
        return "Token/权限异常（请核对 tushare.token、接口权限与额度）"
    if any(
        k in text
        for k in (
            "getaddrinfo", "name resolution", "nameresolution", "failed to resolve",
            "temporary failure in name resolution", "11001", "could not resolve host",
            "nodename nor servname",
        )
    ):
        return "DNS 解析失败（无法解析 Tushare 域名；可在 config.yaml 配置 tushare.custom_endpoint 专线 URL 或修正服务器 DNS/代理）"
    if ("127.0.0.1" in tail or "localhost" in tail) and any(
        k in text for k in ("timed out", "timeout", "read timed out", "connection")
    ):
        return (
            "本机 HTTP 代理无响应（请求经 127.0.0.1/localhost 代理；请启动 Clash/V2 等或清空 "
            "HTTP_PROXY/HTTPS_PROXY；程序会在检测到此类错误时自动尝试一次直连）"
        )
    if any(k in text for k in ("timeout", "timed out", "connection", "network", "无法连接", "read timed out", "connect")):
        return "网络/超时异常（请检查服务器出网、DNS、代理与接口可达性）"
    if any(k in text for k in ("生肉为空", "无数据", "为空", "all_days_failed", "trade_cal 返回空表", "未产出有效生肉", "empty")):
        return "空数据/过滤后为空（请检查交易日历、接口返回与市值过滤口径）"
    if any(k in text for k in ("duckdb", "file is already open", "cannot open file", "进程无法访问", "lock")):
        return "本地数据库锁冲突（请确保仅单实例写库，关闭重复 python 进程）"
    return "未分类异常（请查看 data/runtime/sniper.log 末条栈追踪）"


def _norm_cal_date_8(s) -> str:
    """统一为 8 位 YYYYMMDD 字符串。"""
    if s is None:
        return ""
    try:
        if pd.isna(s):
            return ""
    except Exception:
        pass
    if isinstance(s, (np.integer, np.floating, int, float)):
        try:
            if isinstance(s, float) and pd.isna(s):
                return ""
            x = str(int(s))
            return x[:8] if len(x) >= 8 else x
        except Exception:
            pass
    x = str(s).replace("-", "").strip()
    if "." in x:
        x = x.split(".", 1)[0]
    return x[:8] if len(x) >= 8 else x


def _api_trade_date_str(date_str) -> str:
    """Tushare daily_basic / daily 等接口要求的 trade_date：八位 YYYYMMDD 字符串。"""
    d8 = _norm_cal_date_8(date_str)
    return d8 if len(d8) == 8 and d8.isdigit() else str(date_str).replace("-", "").replace(".", "")[:8]


def _normalize_ts_code_val(v) -> str:
    """
    统一 ts_code 口径到 6位+交易所后缀。

    【V30.10 修正 2026-10-21】9 开头不再是 .SH，改判 .BJ。
    依据：生产库 daily_data / bars_daily / vw_daily_data_compat 实测后缀分布
        6xxxxx -> .SH (1100 只)
        0/1/2/3 -> .SZ (1022 只)
        9xxxxx -> .BJ (12 只，北交所 920xxx 新代码段)
    旧口径把 9 开头判成 .SH，与生产库实际落库口径不一致 → join miss。
    """
    if v is None:
        return ""
    s = str(v).strip().upper()
    if not s:
        return ""
    if "." in s:
        return s
    if len(s) == 6 and s.isdigit():
        if s.startswith("6"):
            return f"{s}.SH"
        if s.startswith(("4", "8", "9")):
            return f"{s}.BJ"
        return f"{s}.SZ"
    return s


def _normalize_ts_code_series(sr: pd.Series) -> pd.Series:
    try:
        return sr.map(_normalize_ts_code_val)
    except Exception:
        return sr.astype(str).str.strip().str.upper()


def _trade_date_for_sql(date_str: str) -> str:
    """daily_data.trade_date 落库为 YYYY-MM-DD 字符串。"""
    s = _norm_cal_date_8(date_str)
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return str(date_str)[:10]


def _existing_ts_codes_for_trade_date(trade_date_yyyymmdd: str) -> set:
    """查询 DuckDB：该交易日已存在的 ts_code 集合。"""
    from data.db_core import table_exists, get_read_conn_singleton
    try:
        if not table_exists("daily_data"):
            return set()
        con = get_read_conn_singleton()
        sql_dt = _trade_date_for_sql(trade_date_yyyymmdd)
        rows = con.execute(
            "SELECT DISTINCT ts_code FROM daily_data WHERE CAST(trade_date AS VARCHAR) = ?",
            [sql_dt],
        ).fetchall()
        return {str(r[0]).strip() for r in rows if r and r[0] is not None}
    except Exception as ex:
        logging.warning("【断点续传】查询已落库 ts_code 失败，当日将按全量候选拉取: %s", ex)
        return set()


def _count_rows_for_trade_date(trade_date_yyyymmdd: str) -> int:
    """统计 daily_data 中该交易日行数。"""
    from data.db_core import table_exists, get_read_conn_singleton
    if not table_exists("daily_data"):
        return 0
    try:
        con = get_read_conn_singleton()
        if con is None:
            return 0
        sql_dt = _trade_date_for_sql(trade_date_yyyymmdd)
        r = con.execute(
            "SELECT COUNT(*) FROM daily_data WHERE CAST(trade_date AS VARCHAR) = ?",
            [sql_dt],
        ).fetchone()
        return int(r[0]) if r and r[0] is not None else 0
    except Exception as ex:
        logging.debug("_count_rows_for_trade_date: %s", ex)
        return 0


def _to_sync_dates_all_have_daily_rows(to_sync_raw_dates) -> bool:
    """本轮计划同步的每个交易日，在 daily_data 中是否都已有行。"""
    if not to_sync_raw_dates:
        return True
    for d in to_sync_raw_dates:
        d8 = _norm_cal_date_8(d)
        if len(d8) != 8 or not d8.isdigit():
            return False
        if _count_rows_for_trade_date(d8) <= 0:
            return False
    return True


def _is_rate_or_network_backoff(e: Exception) -> bool:
    """判断是否适合后避重试（限速 / 网络抖动）。"""
    if isinstance(
        e,
        (
            requests.exceptions.Timeout,
            requests.exceptions.ReadTimeout,
            requests.exceptions.ConnectionError,
            requests.exceptions.ChunkedEncodingError,
        ),
    ):
        return True
    msg = str(e).lower()
    keys = (
        "timeout", "timed out", "connection", "reset", "refused", "broken pipe",
        "429", "too many", "频率", "限速", "限流", "每分钟", "访问过快", "请稍后",
        "remote end closed", "ssl", "handshake",
        "getaddrinfo", "name resolution", "nameresolution", "failed to resolve",
        "temporary failure in name resolution", "11001", "could not resolve host",
    )
    return any(k in msg for k in keys)


def _fatal_token_error(e: Exception) -> bool:
    """判定为致命鉴权错误：立刻熔断、不再重试。"""
    msg = str(e)
    low = msg.lower()
    if ("token不对" in msg) or ("权限" in msg) or ("积分" in msg and "不足" in msg):
        return True
    if re.search(r"\b401\b", msg) or re.search(r"\b403\b", msg):
        return True
    if "unauthorized" in low or "forbidden" in low or "invalid token" in low or "access denied" in low:
        return True
    return False


def _is_soft_quota_error(e: Exception) -> bool:
    """判定为软配额/限流错：走重试与后避。"""
    msg = str(e).lower()
    soft_keys = (
        "429", "too many", "rate limit", "frequency limit", "quota exceeded",
        "访问频率", "频率过高", "调用过于频繁", "每分钟", "limit exceeded",
        "please slow down", "throttle", "request limit",
    )
    return any(k in msg for k in soft_keys)


def _is_business_invalid_request(e: Exception) -> bool:
    """判断是否属于「业务级错误」。"""
    msg = str(e)
    return (
        "请指定正确的接口名" in msg
        or "接口不存在" in msg
        or "接口已下线" in msg
        or "no interface" in msg.lower()
        or "not found" in msg.lower() and "interface" in msg.lower()
    )


def init_pro():
    token = ""
    endpoint = ""
    # 【V26.88+9-27 修复O3】_client.py 拆分后位于 data/fetcher/_client.py，
    # ``os.path.dirname(os.path.dirname(__file__))`` 仅回到 data/ 目录，丢失了项目根。
    # 这里按需向上探测，直到找到 config.yaml；找不到再退而求其次用 data/config.yaml。
    here = os.path.abspath(__file__)
    cfg_path = ""
    for up in (3, 2, 1, 0):
        candidate = os.path.join(os.path.dirname(here), *([os.pardir] * up), "config.yaml")
        candidate = os.path.abspath(candidate)
        if os.path.exists(candidate):
            cfg_path = candidate
            break
    if not cfg_path:
        # 兜底：旧逻辑（data/config.yaml），便于部署时把配置复制到 data/ 目录
        cfg_path = os.path.join(os.path.dirname(os.path.dirname(here)), "config.yaml")
    if os.path.exists(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                cfg = yaml.safe_load(f) or {}
            token = (cfg.get('tushare', {}) or {}).get('token', '')
            endpoint = ((cfg.get('tushare', {}) or {}).get('custom_endpoint', '') or "").strip()
        except Exception as e:
            logging.warning(f"读取 config.yaml 失败: {e}")
    if not token:
        token = os.getenv('TUSHARE_TOKEN', '')
    if not token:
        logging.error("❌ 严重错误：未找到 Token！请检查 config.yaml（已探测路径：%s）。", cfg_path)
        return None
    ts.set_token(token)
    pro_api = ts.pro_api(token)
    if endpoint:
        pro_api._DataApi__http_url = endpoint
        logging.info(f"🔗 已挂载 Tushare VIP 共享专线: {endpoint}")
    return pro_api


# 【V26.88+9-27 修复O3】改为懒初始化：模块加载时只占位 ``pro = None``，首次访问
# ``data_fetcher.pro`` 时再调 init_pro()。这样 import data.fetcher 不会因为网络/Tushare
# 异常而拖垮 UI/守护启动；业务侧调用方原状 ``if data_fetcher.pro is None: ...`` 仍工作。
pro = None
_lazy_lock = threading.Lock()
# 失败节流：上次失败后 30 秒内不再重试 init_pro()（避免热路径反复撞配置/网络）
_FAILED_RETRY_COOLDOWN_SEC = 30.0
_last_failed_ts = 0.0


def _ensure_pro_initialized():
    """PEP 562 懒初始化。

    设计：仅缓存成功的 DataApi；失败时不写回 ``pro``（``_last_failed_ts`` 节流），
    token/网络恢复后下一次会自动重试，不会锁死在 None 上。
    """
    global pro, _last_failed_ts
    if pro is not None:
        return pro
    with _lazy_lock:
        if pro is not None:
            return pro
        if _last_failed_ts and (time.monotonic() - _last_failed_ts) < _FAILED_RETRY_COOLDOWN_SEC:
            return None
        try:
            inst = init_pro()
        except Exception as e:
            logging.warning(
                "懒初始化 Tushare pro 失败(降级为 None，%.0fs 内不重试): %s",
                _FAILED_RETRY_COOLDOWN_SEC, e,
            )
            _last_failed_ts = time.monotonic()
            return None
        if inst is None:
            # init_pro() 正常返回 None（token 缺失等）也走节流路径
            _last_failed_ts = time.monotonic()
            return None
        pro = inst
        return pro


# 提供 __getattr__ 让 ``from data.fetcher import _client; _client.pro`` 触发懒初始化。
def __getattr__(name):  # PEP 562
    if name == "pro":
        return _ensure_pro_initialized()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _record_sync_health(
    kind: str,
    *,
    status: str = "ok",
    duration_sec: Optional[float] = None,
    rows_added: Optional[int] = None,
    missing_days: Optional[int] = None,
    note: str = "",
    extra: Optional[Dict[str, Any]] = None,
) -> None:
    """记录一次同步事件到 data/runtime/health/sync_health.jsonl。"""
    try:
        from data.sync_health import append_sync_health, trim_sync_health_log_async
        try:
            from data.db_core import duckdb_storage_snapshot
            storage = duckdb_storage_snapshot()
        except Exception:
            storage = None
        event: Dict[str, Any] = {
            "kind": kind,
            "status": status,
            "duration_sec": round(float(duration_sec), 3) if duration_sec is not None else None,
            "rows_added": rows_added,
            "missing_days": missing_days,
            "note": note[:200],
            "storage": storage,
        }
        if extra:
            event.update({k: v for k, v in extra.items() if k not in event})
        append_sync_health(event)
        trim_sync_health_log_async()
    except Exception:
        logging.debug("_record_sync_health 跳过: %s", extra)


def _infer_api_name(func: Any) -> str:
    """推断 tushare 真实接口名，失败兜底 "api"。

    【ST-P0-20 修复】tushare 1.4.x 的 DataApi.__getattr__ 返回
    ``functools.partial(self.query, name)``：既没有 __name__，也没有 __self__
    （getattr(..., "__self__", None) 得到 None → 旧代码取到类名 "NoneType"），
    接口名只存在于 partial.args[0]。旧实现导致日志全是
    "[TushareLimiter] NoneType 调用失败"，接口级排障完全失效。
    """
    try:
        name = getattr(func, "__name__", None)
        if name and name not in ("api", "query"):
            return str(name)
        if isinstance(func, functools.partial):
            if func.args and isinstance(func.args[0], str) and func.args[0]:
                return str(func.args[0])
            inner_name = getattr(getattr(func, "func", None), "__name__", None)
            if inner_name and inner_name not in ("api", "query"):
                return str(inner_name)
        inner = getattr(func, "__func__", None)
        if inner is not None:
            inner_name = getattr(inner, "__name__", None)
            if inner_name and inner_name not in ("api", "query"):
                return str(inner_name)
        owner = getattr(func, "__self__", None)
        if owner is not None:
            owner_name = type(owner).__name__
            if owner_name and owner_name != "NoneType":
                return str(owner_name)
    except Exception:
        pass
    return "api"


def retry_api(func):
    """Tushare 调用包装：短后避重试 + 失败熔断。"""

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        global _DIRECT_ONLY_UNTIL
        # 【接口探针修复】tushare 新版会返回 None 给已弃用接口（如 pro.limit_list），
        # 调 retry_api(None) 会让 __name__ 推导得到 "NoneType"，既浪费 3 次重试，
        # 又在限流器留下误导日志。直接识别为业务级错误抛出，避免污染限流器。
        if func is None:
            logging.warning(
                "【API】业务级错误（接口不存在/tushare 已移除），跳过本接口而非熔断"
            )
            raise DataFetchSkippableError(
                "接口 unknown：tushare 已弃用/不存在（pro.<name>=None）"
            )

        _api_name = _infer_api_name(func)
        if pro is None:
            logging.error("❌ retry_api：Tushare pro 未初始化，拒绝静默空表")
            raise_data_fetch_critical("retry_api：Tushare 未初始化（pro is None），请配置 config.yaml 或环境变量 TUSHARE_TOKEN")
        max_attempts = max(_RETRY_MAX_ATTEMPTS_FLOOR, int(getattr(constants, "API_RETRY_TIMES", 3)) + 1)
        last_err: Optional[BaseException] = None

        # 【P0-2 加速 2026-11-14】已知代理死亡窗口内：直接走直连（保留限流器记账），
        # 不再先撞死代理再兜底——日志从 3-4 行/调用降到 0 行（debug 级），省 0.3-0.5s/调用。
        if time.time() < _DIRECT_ONLY_UNTIL:
            try:
                from data.tushare_rate_limiter import rate_limited_call as _rl_do
                with _no_proxy_env():
                    res_do = _rl_do(lambda: func(*args, **kwargs), endpoint=_api_name)
                if res_do is not None:
                    _DIRECT_ONLY_UNTIL = time.time() + _DIRECT_ONLY_SEC
                    logging.debug("【API】代理失联窗口内，%s 直连成功", _api_name)
                    return res_do
            except Exception as e_do:
                _DIRECT_ONLY_UNTIL = 0.0  # 直连也挂了 → 退出快速直连态，走常规流程
                last_err = e_do
                logging.debug("【API】代理失联窗口内直连失败，回到常规重试: %s", e_do)

        for attempt in range(max_attempts):
            try:
                from data.tushare_rate_limiter import rate_limited_call as _rl
                res = _rl(lambda: func(*args, **kwargs), endpoint=_api_name)
                if res is not None:
                    return res
            except Exception as e:
                last_err = e
                if _fatal_token_error(last_err):
                    logging.error("❌ 接口权限/Token 报错，停止重试并熔断: %s", last_err)
                    raise_data_fetch_critical(
                        f"接口 {_api_name}：鉴权或 Token 无效",
                        cause=last_err,
                    )
                if _is_business_invalid_request(last_err):
                    logging.warning(
                        "【API】业务级错误（接口=%s），跳过本接口而非熔断: %s",
                        _api_name, last_err,
                    )
                    raise DataFetchSkippableError(
                        f"接口 {_api_name}：业务级错误（{last_err}）"
                    )
                if not _is_rate_or_network_backoff(last_err) and attempt >= 1:
                    logging.warning("【API】非网络类异常，停止重试: %s", last_err)
                    break
                # 【P0-2 加速 2026-11-14】本机 loopback 代理端口已死 → 不再空烧剩余重试，
                # 直接跳去直连兜底（否则每次接口调用要白等 ~50s 退避）。
                if _is_rate_or_network_backoff(last_err) and _dead_loopback_proxy_now():
                    logging.warning(
                        "【API】本机 loopback 代理端口已确认死亡，跳过剩余重试直接尝试直连"
                    )
                    break
                exp = min(_BACKOFF_CAP_SEC, _BACKOFF_BASE_SEC * (2 ** attempt))
                jitter = random.uniform(0.0, 0.45)
                delay = exp + jitter
                logging.debug(
                    "API [%s] 第 %s/%s 次失败后后避 %.2fs: %s",
                    _api_name, attempt + 1, max_attempts, delay, str(last_err)[:160],
                )
                time.sleep(delay)

        tried_no_proxy = False
        if _error_suggests_dead_loopback_proxy(last_err) or (
            last_err is not None and not _fatal_token_error(last_err)
        ):
            tried_no_proxy = True
            proxy_snapshot = _proxy_env_snapshot()
            # 【2026-11-19】旧逻辑对「任何非 Token 错误」都打「检测到代理失联」并推企微，
            # 实测（OpenVPN 透明出网、本机无任何 HTTP 代理、Windows 代理已禁用）会把
            # Tushare 限流熔断误报成代理失联。仅在本机确实配置了代理、或错误形态指向
            # loopback 代理时才用「代理失联」口径并推送告警。
            _proxy_involved = _error_suggests_dead_loopback_proxy(last_err) or _local_http_proxy_configured()
            if _proxy_involved:
                logging.warning(
                    "【API】重试耗尽且检测到代理失联，尝试一次直连 | error=%s | proxies=%s",
                    str(last_err)[:220] if last_err else "", proxy_snapshot,
                )
            else:
                logging.warning(
                    "【API】重试耗尽，尝试一次直连兜底（本机未配置 HTTP 代理，与代理无关）| error=%s",
                    str(last_err)[:220] if last_err else "",
                )
            try:
                with _no_proxy_env():
                    res = func(*args, **kwargs)
                if res is not None:
                    first_in_window = time.time() >= _DIRECT_ONLY_UNTIL
                    _DIRECT_ONLY_UNTIL = time.time() + _DIRECT_ONLY_SEC
                    if first_in_window:
                        logging.warning(
                            "【API】直连兜底成功；进入快速直连窗口 %.0fs（%s）",
                            _DIRECT_ONLY_SEC,
                            "窗口内调用不再空撞死代理" if _proxy_involved else "窗口内调用直接走直连，跳过代理探测开销",
                        )
                    else:
                        logging.debug("【API】直连兜底成功（窗口内续期）")
                    if first_in_window and _proxy_involved:
                        try:
                            from core.notification_gateway import notify_wechat_system_alert
                            notify_wechat_system_alert(
                                title="【API】代理失联，已自动切换直连",
                                detail=f"接口: {_api_name}\n当前代理: {proxy_snapshot}\n处理: 已自动清理 HTTP(S)_PROXY 并直连成功",
                                category="api_proxy_fallback",
                                dedup_key=f"api_proxy_fallback_{_api_name}",
                            )
                        except Exception:
                            pass
                    return res
            except Exception as e2:
                last_err = e2
                logging.warning("【API】直连兜底仍失败: %s", e2)

        if last_err is not None and _is_business_invalid_request(last_err):
            logging.warning(
                "【API】业务级错误（接口=%s）走跳过路径，不触发企微熔断: %s",
                _api_name, last_err,
            )
            raise DataFetchSkippableError(f"接口 {_api_name}：业务级错误（{last_err}）")

        err_type = "网络/代理" if tried_no_proxy else ("非网络类" if last_err else "未知")
        logging.error(
            "❌ 接口 %s 彻底失败（类型=%s，已走直连兜底=%s）：%s",
            _api_name, err_type, tried_no_proxy, str(last_err)[:300] if last_err else "无错误信息",
        )
        raise_data_fetch_critical(
            f"接口 {_api_name}：连续 {max_attempts} 次调用失败"
            f"（错误类型={err_type}；请检查网络/代理/接口权限）",
            cause=last_err,
        )

    return wrapper


# Tushare daily 接口单次返回行数硬上限（官方文档：基础积分 500次/分钟、单次最大 6000 行）。
_TUSHARE_MAX_ROWS_PER_CALL = 6000
_TUSHARE_SAFE_CHUNK_SIZE = 1500


# ==================== forecast.type 枚举映射（被 _raw_day_data._map_forecast_type 使用） ====================
_FORECAST_TYPE_TO_SCORE: Dict[str, float] = {
    # 【V26.88+9-27 修复 A8】Tushare forecast.type 真实英文枚举值
    "pre_inc":               1.0,   # 预增
    "inc":                   1.0,   # 续盈
    "first_inc":             1.0,   # 略增
    "first_continue_inc":    1.0,   # 略增（部分版本别名）
    "continue_inc":          1.0,   # 续增
    "pre_continue_inc":      1.0,   # 预续增
    "turn_around_pre_inc":   1.0,   # 扭亏预增
    "pre_turn_around_inc":   1.0,   # 预扭亏增
    "turn_around_inc":       0.7,   # 扭亏增（公告为扭亏中增）
    "turn_around":           0.5,   # 扭亏
    "no_change":             0.0,   # 持平
    "uncertain":             0.5,   # 不确定（中性偏好，避免扣分）
    "pre_decrease":         -1.0,   # 预减
    "decrease":             -1.0,   # 略减
    "first_decrease":       -2.0,   # 首亏
    "pre_continue_decrease": -2.0,  # 续亏
    "continue_decrease":    -2.0,   # 续亏（部分版本别名）
    "first_continue_decrease": -2.0,
    "pre_turn_around_decrease": -1.5,  # 预扭亏减
    "turn_around_decrease": -1.5,   # 扭亏减（公告为减中扭亏）
}


def fetch_chunked(api_func, codes, date_str, chunk_size=500, **kwargs):
    """分块拉取：单块失败仅跳过该块。"""
    safe_chunk = min(int(chunk_size or 500), _TUSHARE_SAFE_CHUNK_SIZE)
    res_list = []
    if not codes:
        return pd.DataFrame()
    if int(chunk_size or 500) > _TUSHARE_SAFE_CHUNK_SIZE:
        logging.warning(
            "【安全封顶】fetch_chunked 调用方传入 chunk_size=%d > %d，已强制降级为 %d。"
            "若需更大块，请确认 Tushare 接口单次行数上限（官方 daily=6000）后再调。",
            chunk_size, _TUSHARE_SAFE_CHUNK_SIZE, safe_chunk,
        )
    for i in range(0, len(codes), safe_chunk):
        chunk = ",".join(codes[i:i + safe_chunk])
        try:
            df = retry_api(api_func)(ts_code=chunk, trade_date=date_str, **kwargs)
            if df is not None and not df.empty:
                if len(df) > _TUSHARE_MAX_ROWS_PER_CALL:
                    logging.warning(
                        "【行数兜底】%s 返回 %d 行 > %d 上限，可能存在数据丢失。考虑减小 chunk_size。",
                        getattr(api_func, "__name__", "api"), len(df), _TUSHARE_MAX_ROWS_PER_CALL,
                    )
                n_req = len(chunk.split(","))
                n_ret = len(df)
                if n_req > 0 and n_ret < n_req * 0.9:
                    logging.warning(
                        "【缺失告警】%s 请求 %d 只股票仅返回 %d 行（%.0f%%），可能存在数据截断。"
                        "建议减小 chunk_size 或改用 trade_date 整日拉取。",
                        getattr(api_func, "__name__", "api"),
                        n_req, n_ret, n_ret / n_req * 100,
                    )
                res_list.append(df)
        except DataFetchSkippableError as e:
            logging.warning("【平滑降级】分块拉取遇到业务级错误，整体跳过 [%s]: %s",
                            getattr(api_func, "__name__", "api"), e)
            return pd.DataFrame()
        except DataFetchCriticalError:
            raise
        except Exception as e:
            logging.warning("【平滑降级】分块拉取跳过 (offset=%s): %s", i, e)
            continue
    return pd.concat(res_list, ignore_index=True) if res_list else pd.DataFrame()


def fetch_trade_date_fallback(api_func, date_str, codes=None, **kwargs):
    """回退整日拉取：不传 ts_code，仅按 trade_date 请求，再按 codes 过滤。"""
    try:
        df = retry_api(api_func)(trade_date=date_str, **kwargs)
    except DataFetchSkippableError as e:
        logging.warning("trade_date 回退拉取跳过（业务级错误）[%s]: %s",
                        getattr(api_func, "__name__", "api"), e)
        return pd.DataFrame()
    except DataFetchCriticalError:
        raise
    except Exception as e:
        logging.debug("trade_date 回退拉取失败 [%s]: %s", getattr(api_func, "__name__", "api"), e)
        return pd.DataFrame()
    if df is None or df.empty:
        return pd.DataFrame()
    if "ts_code" in df.columns:
        df["ts_code"] = _normalize_ts_code_series(df["ts_code"])
    if codes and "ts_code" in df.columns:
        code_set = {_normalize_ts_code_val(x) for x in codes}
        df = df[df["ts_code"].astype(str).isin(code_set)].copy()
    return df


def fetch_prefer_trade_date(api_func, codes, date_str, *, chunk_size=500, **kwargs):
    """优先按 trade_date 整日拉取；若为空再回退 ts_code 分块。"""
    df_all = fetch_trade_date_fallback(api_func, date_str, codes=codes, **kwargs)
    if df_all is not None and not df_all.empty:
        return df_all
    return fetch_chunked(api_func, codes, date_str, chunk_size=chunk_size, **kwargs)
