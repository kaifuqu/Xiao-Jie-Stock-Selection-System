# -*- coding: utf-8 -*-
"""
小杰AI选股系统 Pro V26.88 - 高并发异步行情中枢（仅实时快照，不承担历史全量下载）
【能力】aiohttp 多源容灾、fetch_realtime_batch 同步包装供 scan_engine / UI 调用。
【稳定性】单次 HTTP 指数退避 + 抖动；超时/断连/429 可重试；单 chunk 失败不拖垮全批。
"""
import asyncio
import logging
import os
import random
import threading

import aiohttp

from core.stock_name_utils import normalize_stock_display_name
from concurrent.futures import ThreadPoolExecutor

# 🛡️ 并发安全锁：最大同时发起的网络连接数 (控制在20-30最安全)
MAX_CONCURRENT_REQUESTS = 25
TIMEOUT_SECONDS = 4.0
# 每个 chunk 最大重试次数（含首次请求）
_HTTP_RETRY_ATTEMPTS = 6
_BACKOFF_BASE = 0.5
_BACKOFF_CAP = 45.0


def _safe_float(val, default=0.0):
    if val is None:
        return default
    try:
        if isinstance(val, str) and val.strip() in ['', '-']:
            return default
        return float(val)
    except (ValueError, TypeError):
        return default


def _is_retriable_http_error(exc: BaseException) -> bool:
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return True
    if isinstance(exc, aiohttp.ClientConnectionError):
        return True
    if isinstance(exc, aiohttp.ClientResponseError):
        return exc.status in (408, 425, 429, 500, 502, 503, 504)
    if isinstance(exc, aiohttp.ClientError):
        return True
    msg = str(exc).lower()
    return any(k in msg for k in ("timeout", "connection", "reset", "refused", "broken pipe", "429"))


async def _async_backoff_sleep(attempt: int) -> None:
    exp = min(_BACKOFF_CAP, _BACKOFF_BASE * (2 ** attempt))
    jitter = random.uniform(0.0, 0.4)
    await asyncio.sleep(exp + jitter)


async def _session_get_text(session, url, semaphore, encoding="gbk"):
    """带指数退避的 GET → text；失败返回 None。"""
    timeout = aiohttp.ClientTimeout(total=TIMEOUT_SECONDS)
    last_exc = None
    for attempt in range(_HTTP_RETRY_ATTEMPTS):
        async with semaphore:
            try:
                async with session.get(url, timeout=timeout) as resp:
                    if resp.status == 429 or resp.status >= 500:
                        raise aiohttp.ClientResponseError(
                            resp.request_info,
                            tuple(resp.history),
                            status=resp.status,
                            headers=resp.headers,
                        )
                    return await resp.text(encoding=encoding)
            except BaseException as e:
                last_exc = e
                if attempt < _HTTP_RETRY_ATTEMPTS - 1 and _is_retriable_http_error(e):
                    logging.debug(
                        "api_fetcher GET 重试 %s/%s: %s",
                        attempt + 1,
                        _HTTP_RETRY_ATTEMPTS,
                        str(e)[:120],
                    )
                    await _async_backoff_sleep(attempt)
                else:
                    break
    if last_exc is not None:
        logging.debug("api_fetcher GET 放弃: %s", last_exc)
    return None


async def _session_get_json(session, url, semaphore):
    """带指数退避的 GET → json；失败返回 None。"""
    timeout = aiohttp.ClientTimeout(total=TIMEOUT_SECONDS)
    last_exc = None
    for attempt in range(_HTTP_RETRY_ATTEMPTS):
        async with semaphore:
            try:
                async with session.get(url, timeout=timeout) as resp:
                    if resp.status == 429 or resp.status >= 500:
                        raise aiohttp.ClientResponseError(
                            resp.request_info,
                            tuple(resp.history),
                            status=resp.status,
                            headers=resp.headers,
                        )
                    return await resp.json(content_type=None)
            except BaseException as e:
                last_exc = e
                if attempt < _HTTP_RETRY_ATTEMPTS - 1 and _is_retriable_http_error(e):
                    logging.debug(
                        "api_fetcher JSON 重试 %s/%s: %s",
                        attempt + 1,
                        _HTTP_RETRY_ATTEMPTS,
                        str(e)[:120],
                    )
                    await _async_backoff_sleep(attempt)
                else:
                    break
    if last_exc is not None:
        logging.debug("api_fetcher JSON 放弃: %s", last_exc)
    return None


async def _fetch_tencent_chunk(session, chunk, semaphore):
    """腾讯接口异步抓取"""
    tc_codes = [f"{'sh' if str(c).split('.')[0][:6].startswith('6') else 'sz'}{str(c).split('.')[0][:6]}" for c in chunk]
    url = "http://qt.gtimg.cn/q=" + ",".join(tc_codes)

    try:
        text = await _session_get_text(session, url, semaphore, encoding="gbk")
        if text is None:
            return None
        results = {}
        for line in text.strip().split('\n'):
            if not line or '="' not in line:
                continue
            parts = line.split('="')[1].strip('";').split('~')
            if len(parts) > 30 and _safe_float(parts[3]) > 0:
                results[parts[2]] = {
                    'name': parts[1],
                    'price': _safe_float(parts[3]),
                    'pre_close': _safe_float(parts[4]),
                    'open': _safe_float(parts[5]),
                    'volume': _safe_float(parts[36]) * 100,
                    'high': _safe_float(parts[33]),
                    'low': _safe_float(parts[34]),
                    'amount': _safe_float(parts[37]) * 10000  # 腾讯额度单位: 万
                }
        return results
    except Exception as e:
        logging.debug(f"Tencent Fetch Error: {e}")
        return None


async def _fetch_em_chunk(session, chunk, semaphore):
    """东方财富接口异步抓取 (含 f6 成交额字段)"""
    em_secids = [f"{'1' if str(c).startswith('6') else '0'}.{str(c).split('.')[0][:6]}" for c in chunk]
    url = f"http://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2&fields=f2,f5,f6,f12,f14,f15,f16,f17,f18&secids={','.join(em_secids)}"

    try:
        data_json = await _session_get_json(session, url, semaphore)
        if data_json is None:
            return None
        results = {}
        if 'data' in data_json and data_json['data'] and 'diff' in data_json['data']:
            for item in data_json['data']['diff']:
                if not isinstance(item, dict):
                    continue
                code_key = item.get('f12', '')
                price = item.get('f2', 0)
                if not code_key or str(price) == '-' or _safe_float(price) <= 0:
                    continue
                results[code_key] = {
                    'name': item.get('f14', ''),
                    'price': _safe_float(price),
                    'pre_close': _safe_float(item.get('f18', 0)),
                    'open': _safe_float(item.get('f17', 0)),
                    'volume': _safe_float(item.get('f5', 0)) * 100,
                    'amount': _safe_float(item.get('f6', 0)),
                    'high': _safe_float(item.get('f15', 0)),
                    'low': _safe_float(item.get('f16', 0))
                }
        return results
    except Exception as e:
        logging.debug(f"EastMoney Fetch Error: {e}")
        return None


async def _fetch_sina_chunk(session, chunk, semaphore):
    """新浪接口异步抓取"""
    tc_codes = [f"{'sh' if str(c).split('.')[0][:6].startswith('6') else 'sz'}{str(c).split('.')[0][:6]}" for c in chunk]
    url = "http://hq.sinajs.cn/list=" + ",".join(tc_codes)

    try:
        text = await _session_get_text(session, url, semaphore, encoding="gbk")
        if text is None:
            return None
        results = {}
        for line in text.strip().split('\n'):
            if not line or '="' not in line:
                continue
            left, right = line.split('="')
            code_key = left[-6:]
            parts = right.strip('";').split(',')
            if len(parts) > 30 and _safe_float(parts[3]) > 0:
                results[code_key] = {
                    'name': parts[0],
                    'price': _safe_float(parts[3]),
                    'pre_close': _safe_float(parts[2]),
                    'open': _safe_float(parts[1]),
                    'volume': _safe_float(parts[8]),
                    'amount': _safe_float(parts[9]),
                    'high': _safe_float(parts[4]),
                    'low': _safe_float(parts[5])
                }
        return results
    except Exception as e:
        logging.debug(f"Sina Fetch Error: {e}")
        return None


async def _fetch_realtime_batch_async(codes):
    """异步调度核心：单源失败立即切换备用源，避免某一源不可用拖慢全局刷新。"""
    clean_targets = [c for c in codes if not c.endswith('.BJ')]
    if not clean_targets:
        return {}

    rt_map = {}
    semaphore = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS)

    async def _fetch_chunk_with_fallback(session, chunk):
        """腾讯 -> 东财 -> 新浪，按块即时切换。"""
        for fetcher in (_fetch_tencent_chunk, _fetch_em_chunk, _fetch_sina_chunk):
            try:
                res = await fetcher(session, chunk, semaphore)
                if isinstance(res, dict) and res:
                    return res
            except Exception as e:
                logging.debug("%s 失败，切换备用源: %s", fetcher.__name__, e)
        return None

    # TCP 连接池优化，防 DNS 解析阻塞
    connector = aiohttp.TCPConnector(limit=50, ssl=False)
    async with aiohttp.ClientSession(connector=connector) as session:
        chunks = [clean_targets[i:i + 50] for i in range(0, len(clean_targets), 50)]
        tasks = [_fetch_chunk_with_fallback(session, chunk) for chunk in chunks]
        responses = await asyncio.gather(*tasks, return_exceptions=True)

        for res in responses:
            if isinstance(res, dict):
                rt_map.update(res)
            elif isinstance(res, BaseException):
                logging.debug("批次异常已忽略: %s", res)

    for _code, snap in list(rt_map.items()):
        if isinstance(snap, dict) and "name" in snap:
            snap["name"] = normalize_stock_display_name(snap.get("name"))

    # 【V30-修复】次新股过滤链（P2 次新拦截 / P2-P5 unified_a_share_score）只认 rt["list_days"]，
    # 而实时快照里没有这个字段 → 全部落到默认 999 → 次新股拦截从未生效。这里从 dim_security
    # 统一注入 list_date / list_days，与日线 get_stock_data_qfq 的口径保持一致。
    if rt_map:
        try:
            from datetime import datetime as _dt, timezone as _tz, timedelta as _td
            from data.db_core._trade_dates import _load_security_list_date_map
            _ld_map = _load_security_list_date_map() or {}
            if _ld_map:
                _today = _dt.now(_tz(_td(hours=8))).date()
                # 各行情源返回的 key 是 6 位裸代码，先由入参还原成完整 ts_code 再查上市日。
                _full_by_bare = {
                    str(c).split('.')[0][:6]: str(c) for c in clean_targets if str(c).strip()
                }
                for _bare, _snap in rt_map.items():
                    if not isinstance(_snap, dict):
                        continue
                    _full = _full_by_bare.get(str(_bare))
                    if not _full:
                        continue
                    _ld = str(_ld_map.get(_full, "") or "")
                    if not _ld:
                        continue
                    _snap["list_date"] = _ld
                    try:
                        _base = _dt.strptime(_ld[:10], "%Y-%m-%d").date()
                        _snap["list_days"] = int(max(0, (_today - _base).days))
                    except Exception:
                        _snap["list_days"] = 999
        except Exception as _e_ldrt:
            logging.debug("[fetch_realtime_batch] 上市日注入失败(忽略): %s", _e_ldrt)

    # 【V26.88+9-27】HiThink fallback：腾讯/东财/新浪 三源全部失败时，
    # 自动用同花顺 HiThink 补齐关键字段（价格/成交量/开盘），确保 P3 盘中信号不断流
    if rt_map and len(rt_map) < len(clean_targets) * 0.5:
        try:
            from data.hithink_client import HithinkClient
            hithink = HithinkClient()
            if hithink.is_enabled:
                missing = [c for c in clean_targets if c not in rt_map or not rt_map.get(c)]
                if missing:
                    df = hithink.prices_snapshot(missing)
                    if df is not None and not df.empty:
                        for _, row in df.iterrows():
                            code = str(row.get('thscode') or row.get('ts_code') or '')
                            if code and code in missing:
                                rt_map[code] = {
                                    "name": str(row.get('name', '')),
                                    "price": _safe_float(row.get('price')),
                                    "pre_close": _safe_float(row.get('pre_close')),
                                    "open": _safe_float(row.get('open')),
                                    "high": _safe_float(row.get('high')),
                                    "low": _safe_float(row.get('low')),
                                    "volume": _safe_float(row.get('volume')),
                                    "amount": _safe_float(row.get('amount')),
                                    "_hithink_fallback": True,
                                }
                        logging.info("[HiThink fallback] 补齐 %s 只", len(missing))
        except Exception as e:
            logging.debug("[HiThink fallback] 失败: %s", e)

    return rt_map


def fetch_realtime_batch(codes):
    """
    👑 老法师封装：同步包装器 (Drop-in Replacement)
    外部调用方(如旧版引擎或UI)无需任何修改，直接调用此函数。
    内部会自动建立独立的事件循环，全速压榨异步并发性能。
    """
    if not codes:
        return {}

    # 【F0-2-B 修复】非交易日/长假/数据库长时间未同步：直接返回空 dict，
    # 避免调用腾讯/新浪被限流导致 1109 只票全部 rt 为空而被 single_stock 拦在「📡实时快照为空」。
    # 三层判定：weekday（必准） + DuckDB anchor gap（节假日准） + 兜底（都拿不到就放行）。
    try:
        from datetime import datetime, timedelta, timezone as _tz
        _today = datetime.now(_tz(timedelta(hours=8))).date()
        _weekday = _today.weekday()
        if _weekday >= 5:
            logging.info("[fetch_realtime_batch] 周末(weekday=%d) 跳过实时抓取", _weekday)
            return {c: {} for c in codes}

        from data.db_core._trade_dates import get_latest_daily_data_trade_date_yyyymmdd
        _anchor = (get_latest_daily_data_trade_date_yyyymmdd() or "").strip()
        if _anchor and len(_anchor) == 8 and _anchor.isdigit():
            _anchor_dt = datetime.strptime(_anchor, "%Y%m%d").date()
            _gap = (_today - _anchor_dt).days
            if _gap >= 4:
                logging.info("[fetch_realtime_batch] 非交易日/长假 (anchor=%s, today=%s, gap=%dd), 跳过实时抓取", _anchor, _today.isoformat(), _gap)
                return {c: {} for c in codes}
    except Exception as _e_frt:
        logging.debug("[fetch_realtime_batch] 非交易日探测异常，按交易日处理: %s", _e_frt)

    # Daemon/后台路径：严格不碰 Streamlit ScriptRunContext，直接走纯后端异步执行。
    if os.environ.get("XIAOJIE_DAEMON_MODE", "").strip().lower() in ("1", "true", "yes", "on"):
        try:
            return asyncio.run(_fetch_realtime_batch_async(codes))
        except Exception:
            logging.exception("fetch_realtime_batch: daemon 模式异步抓取失败，返回空 dict")
            return {}

    # 【审计修复】维度5-实时批量抓取顶层兜底，异常时返回空映射避免调用链中断
    try:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            # 当前线程无运行中的事件循环：直接用 asyncio.run（Python 3.7+ 推荐路径，避免弃用 get_event_loop）
            return asyncio.run(_fetch_realtime_batch_async(codes))

        # UI 等环境已有运行中的 loop：子线程内 asyncio.run，避免与主线程 loop 冲突。
        # 仅在明确非 daemon 模式下尝试挂载 ScriptRunContext。
        parent_ctx = None
        try:
            from streamlit.runtime.scriptrunner_utils.script_run_context import get_script_run_ctx

            parent_ctx = get_script_run_ctx(suppress_warning=True)
        except Exception:
            parent_ctx = None

        def _run_async_in_worker():
            if parent_ctx is not None:
                try:
                    from streamlit.runtime.scriptrunner import add_script_run_ctx

                    add_script_run_ctx(threading.current_thread(), parent_ctx)
                except Exception:
                    pass
            return asyncio.run(_fetch_realtime_batch_async(codes))

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(_run_async_in_worker)
            return future.result()
    except Exception:
        logging.exception("fetch_realtime_batch: 异步抓取失败，返回空 dict")
        return {}


if __name__ == "__main__":
    # 极速测试小跑
    test_codes = ["600519.SH", "000858.SZ", "300308.SZ"]
    import time
    t1 = time.time()
    res = fetch_realtime_batch(test_codes)
    print(f"✅ 异步雷达测试完毕, 耗时: {time.time()-t1:.3f}秒, 抓取数据: {len(res)} 条")
