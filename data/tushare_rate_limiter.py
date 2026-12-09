# -*- coding: utf-8 -*-
"""
小杰系统 V26.88 — Tushare API 限流熔断器（P1 高优先级）

【问题】
原 data_fetcher._is_rate_or_network_backoff() 仅做错误字符串匹配，
没有「调用频次控制」，导致：
  1. 高频循环拉取 → Tushare 直接返回 429/限流 → 整批扫描失败
  2. 多个守护进程 + UI 进程同时拉 → 雪崩效应
  3. 重试时无指数退避 → 容易被持续限流

【本模块】
提供统一的限流 + 熔断器：
  1. 滑动窗口限流（常规数据默认 400 调用/分钟，匹配 Tushare 10000 积分档官方配额 500/min，
     留 100/min 缓冲防 429；特色数据默认 250 调用/分钟，上限 300/min）
  2. 连续失败熔断：连续 N 次失败（如 429/超时）进入冷却期（默认 60s）
  3. 指数退避：第 N 次重试等待 2^N * base_delay 秒
  4. 跨进程共享状态：基于 DuckDB 表 tushare_rate_state 持久化
     → 守护进程触发限流后，UI 进程也会"感知"到熔断，避免重复触发
  5. 与 DataFetchCriticalError 联动：熔断激活时抛该异常触发企微告警

【使用方式】
from data.tushare_rate_limiter import rate_limited_call

result = rate_limited_call(
    lambda: pro.daily(ts_code='000001.SZ', start_date='20250101'),
    endpoint='daily',
)
"""
from __future__ import annotations

import functools
import logging
import os
import threading
import time
from collections import deque
from datetime import datetime
from typing import Any, Callable, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

# ==================== 可调参数（可通过环境变量覆盖） ====================

# 常规数据：Tushare 10000 积分档官方配额 500/分钟；本系统默认 400/分钟（留 100/分钟安全缓冲）。
# 原 200/分钟严重低估配额，导致每天累计 30% 以上的请求被不必要地排队等待。
WINDOW_MAX_CALLS = int(os.getenv("XIAOJIE_TS_WINDOW_CALLS", "400"))
# 滑动窗口长度（秒）
WINDOW_SECONDS = int(os.getenv("XIAOJIE_TS_WINDOW_SECONDS", "60"))

# 特色数据：Tushare 10000 积分档官方配额 300/分钟；本系统默认 250/分钟（留 50/分钟缓冲）。
# 涵盖：cyq_perf / hk_hold（历史）/ margin_detail / top_list / top_inst / moneyflow 等。
SPECIAL_FEATURE_WINDOW_MAX_CALLS = int(os.getenv("XIAOJIE_TS_FEATURE_WINDOW_CALLS", "250"))
SPECIAL_FEATURE_WINDOW_SECONDS = int(os.getenv("XIAOJIE_TS_FEATURE_WINDOW_SECONDS", "60"))

# 哪些 endpoint 走特色数据限流（粗匹配 endpoint 名字）
SPECIAL_FEATURE_ENDPOINTS = frozenset({
    "cyq_perf",           # 每日筹码/胜率
    "cyq_chips",          # 筹码分布
    "margin_detail",      # 融资融券明细
    "margin",             # 融资融券汇总
    "top_list",           # 龙虎榜
    "top_inst",           # 龙虎榜机构
    "moneyflow",          # 资金流向（资金类与基础行情不同限频档，按保守归类）
    "hk_hold",            # 北向持股（仅历史，V26.88+9-23 已移除实时）
    "stk_holdernumber",   # 股东人数
    "stk_holdertrade",    # 股东增减持
    "fina_indicator",     # 财务指标（部分接口属于特色档）
})

# 连续失败熔断阈值
CIRCUIT_FAIL_THRESHOLD = int(os.getenv("XIAOJIE_TS_FAIL_THRESHOLD", "5"))
# 熔断冷却时间（秒）
CIRCUIT_COOLDOWN_SECONDS = int(os.getenv("XIAOJIE_TS_COOLDOWN", "60"))

# 指数退避
BACKOFF_BASE_DELAY = float(os.getenv("XIAOJIE_TS_BACKOFF_BASE", "1.0"))
BACKOFF_MAX_DELAY = float(os.getenv("XIAOJIE_TS_BACKOFF_MAX", "30.0"))
BACKOFF_MAX_RETRIES = int(os.getenv("XIAOJIE_TS_BACKOFF_RETRIES", "3"))

# 是否启用持久化（跨进程共享状态）
PERSIST_ENABLED = os.getenv("XIAOJIE_TS_PERSIST", "1") == "1"


# ==================== 限流异常 ====================


class TushareRateLimitError(RuntimeError):
    """Tushare 限流熔断激活时的友好异常。"""

    def __init__(self, message: str, cooldown_remaining: float = 0.0):
        super().__init__(message)
        self.cooldown_remaining = float(cooldown_remaining)


# ==================== 滑动窗口（按档位） ====================

def _wait_for_slot_with_cap(limiter: "TushareRateLimiter", cap: int, is_feature: bool) -> None:
    """
    按指定档位（常规/特色）等待窗口空位。
    【V26.88+9-27 修复 DS-P1-16】常规和特色数据共享一个 deque 会导致：
        实际限速被钳到 min(400, 250)=250 次/分钟（浪费 50% 配额）。
    现拆分为两个独立 deque _call_times_regular / _call_times_feature。
    """
    label = "feature" if is_feature else "regular"
    bucket_attr = "_call_times_feature" if is_feature else "_call_times_regular"
    while True:
        with limiter._lock:
            now = time.time()
            dq = getattr(limiter, bucket_attr)
            while dq and (now - dq[0]) > WINDOW_SECONDS:
                dq.popleft()
            if len(dq) < cap:
                dq.append(now)
                return
            wait_sec = WINDOW_SECONDS - (now - dq[0]) + 0.05
        if wait_sec > 0:
            logger.debug("[TushareLimiter] %s 窗口满，等待 %.2fs", label, wait_sec)
            time.sleep(wait_sec)


# ==================== 限流器主体 ====================


class TushareRateLimiter:
    """
    滑动窗口 + 连续失败熔断。

    设计要点：
      - 内存态用于本进程快速判定（O(1) 滑动窗口）
      - DuckDB 持久化用于跨进程共享熔断信号
      - 单进程内线程安全（threading.Lock）
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()  # 允许同一线程在 with 块内调用 _open_circuit/_close_circuit_on_success，避免自死锁
        # 【V26.88+9-27 DS-P1-16】常规/特色两个独立 deque，各自按 400/250 容量滑动；
        # _call_times 保留为兼容旧测试/单元（落点自动指向 regular）。
        self._call_times_regular: deque = deque(maxlen=max(WINDOW_MAX_CALLS * 2, 500))
        self._call_times_feature: deque = deque(maxlen=max(SPECIAL_FEATURE_WINDOW_MAX_CALLS * 2, 400))
        self._call_times = self._call_times_regular  # 别名兼容
        # 连续失败计数
        self._consec_fail = 0
        # 熔断开始时间（0 = 未熔断）
        self._circuit_open_since = 0.0
        # 上次熔断原因（用于日志）
        self._last_circuit_reason = ""

    # ---------- 滑动窗口 ----------
    def _wait_for_slot(self) -> None:
        """若当前窗口已满，等待到有空位（默认使用全局 WINDOW_MAX_CALLS）。"""
        _wait_for_slot_with_cap(self, WINDOW_MAX_CALLS, is_feature=False)

    # ---------- 熔断器 ----------
    def _is_circuit_open(self) -> Tuple[bool, float]:
        """返回 (是否熔断, 剩余冷却秒数)。"""
        with self._lock:
            if self._circuit_open_since <= 0:
                return False, 0.0
            elapsed = time.time() - self._circuit_open_since
            if elapsed >= CIRCUIT_COOLDOWN_SECONDS:
                # 半开：冷却结束，重置状态（保留最近失败计数）
                self._circuit_open_since = 0.0
                self._consec_fail = 0
                logger.info("[TushareLimiter] 熔断冷却结束，恢复调用")
                return False, 0.0
            return True, CIRCUIT_COOLDOWN_SECONDS - elapsed

    def _open_circuit(self, reason: str) -> None:
        with self._lock:
            if self._circuit_open_since > 0:
                return  # 已在熔断中
            self._circuit_open_since = time.time()
            self._last_circuit_reason = reason
            logger.warning(
                "[TushareLimiter] 🚨 熔断激活 reason=%s cooldown=%ds",
                reason, CIRCUIT_COOLDOWN_SECONDS,
            )
        # 持久化到 DuckDB（异步触发，不阻塞主流程）
        if PERSIST_ENABLED:
            try:
                self._persist_circuit_state(True, reason)
            except Exception:
                logger.debug("[TushareLimiter] 持久化熔断状态失败", exc_info=True)

    def _close_circuit_on_success(self) -> None:
        """成功调用时重置连续失败计数。"""
        with self._lock:
            if self._consec_fail > 0:
                logger.debug("[TushareLimiter] 连续失败计数清零 (was %d)", self._consec_fail)
                self._consec_fail = 0

    # ---------- 持久化 ----------
    @staticmethod
    def _persist_circuit_state(open_state: bool, reason: str = "") -> None:
        """将熔断状态写入 DuckDB，供其他进程感知。"""
        try:
            # 【V26.88+ 9-30 ST-P0-12 修复】原代码 get_conn() 拿到 daemon 全局写单例后 close()，
            # 会让单例写连接被关闭 → 下次 get_conn() 拿到死引用 → ST-P0-12 自愈重建循环。
            # 改为走短连接 context manager，不触碰全局单例。
            from data.db_core import get_write_conn
            with get_write_conn() as con:
                con.execute(
                    """
                    CREATE TABLE IF NOT EXISTS tushare_rate_state (
                        key VARCHAR PRIMARY KEY,
                        value VARCHAR,
                        updated_at VARCHAR
                    )
                    """
                )
                con.execute(
                    """
                    INSERT OR REPLACE INTO tushare_rate_state (key, value, updated_at)
                    VALUES ('circuit_open', ?, ?)
                    """,
                    ["1" if open_state else "0", reason or ""],
                )
                con.execute(
                    """
                    INSERT OR REPLACE INTO tushare_rate_state (key, value, updated_at)
                    VALUES ('circuit_reason', ?, ?)
                    """,
                    [reason or "", datetime.now().strftime("%Y-%m-%d %H:%M:%S")],
                )
        except Exception:
            logger.debug("[TushareLimiter] 持久化熔断状态异常", exc_info=True)

    @staticmethod
    def read_persisted_circuit() -> Optional[Dict[str, str]]:
        """读取跨进程共享的熔断状态。"""
        try:
            # 【V26.88+ 9-30 ST-P0-12 修复】get_conn(read_only=True) 返回的是 daemon 读单例，
            # close() 后整个进程的读单例就死了。改为走 get_read_conn（不会关闭单例的版本）。
            from data.db_core import get_read_conn
            with get_read_conn(read_only=True) as con:
                rows = con.execute(
                    "SELECT key, value, updated_at FROM tushare_rate_state "
                    "WHERE key IN ('circuit_open', 'circuit_reason')"
                ).fetchall()
                if not rows:
                    return None
                return {r[0]: r[1] for r in rows}
        except Exception:
            return None

    # ---------- 判定错误类型 ----------
    @staticmethod
    def _is_rate_error(e: Exception) -> bool:
        """判断异常是否属于限流类（用于触发熔断）。"""
        msg = str(e).lower()
        rate_keys = (
            "429", "too many", "频率", "限速", "限流",
            "每分钟", "访问过快", "quota", "rate limit",
        )
        return any(k in msg.lower() for k in rate_keys)


# ==================== 全局单例 ====================

_global_limiter: Optional[TushareRateLimiter] = None
_global_lock = threading.Lock()


def get_limiter() -> TushareRateLimiter:
    global _global_limiter
    if _global_limiter is None:
        with _global_lock:
            if _global_limiter is None:
                _global_limiter = TushareRateLimiter()
    return _global_limiter


# ==================== 装饰器 + 函数式封装 ====================


def _check_cross_process_circuit() -> None:
    """检查其他进程是否已触发熔断（如守护进程触发 → UI 也应停止）。"""
    if not PERSIST_ENABLED:
        return
    state = TushareRateLimiter.read_persisted_circuit()
    if not state:
        return
    if state.get("circuit_open") == "1":
        # 检查时间戳是否在冷却期内（简化处理：直接相信持久化态 + 1 分钟默认冷却）
        reason = state.get("circuit_reason", "其他进程触发")
        raise TushareRateLimitError(
            f"检测到其他进程触发的 Tushare 熔断：{reason}（冷却中）",
            cooldown_remaining=float(CIRCUIT_COOLDOWN_SECONDS),
        )


def _is_special_feature_endpoint(endpoint: str) -> bool:
    """判断 endpoint 是否属于 Tushare 特色数据档（300/分钟配额）。"""
    if not endpoint:
        return False
    ep = str(endpoint).strip().lower()
    if ep in SPECIAL_FEATURE_ENDPOINTS:
        return True
    # 兼容 endpoint 写成 "pro.cyq_perf(...)" 这种形式
    for short in SPECIAL_FEATURE_ENDPOINTS:
        if short in ep:
            return True
    return False


def rate_limited_call(
    func: Callable[[], Any],
    endpoint: str = "",
    max_retries: int = BACKOFF_MAX_RETRIES,
) -> Any:
    """
    通用限流调用封装。

    Args:
        func: 无参数的可调用对象，返回 Tushare API 结果
        endpoint: 接口名（用于日志 + 自动判定走常规/特色限流档，可选）
        max_retries: 最大重试次数（指数退避）

    Returns:
        func() 的返回值

    Raises:
        TushareRateLimitError: 熔断激活
        Exception: 其他原始异常（重试耗尽后透传）
    """
    limiter = get_limiter()
    is_feature = _is_special_feature_endpoint(endpoint)
    window_cap = SPECIAL_FEATURE_WINDOW_MAX_CALLS if is_feature else WINDOW_MAX_CALLS

    # 1. 检查跨进程熔断
    _check_cross_process_circuit()

    # 2. 检查本进程熔断
    is_open, cooldown_remaining = limiter._is_circuit_open()
    if is_open:
        raise TushareRateLimitError(
            f"Tushare 熔断中（{endpoint or 'unknown'}），剩余冷却 {cooldown_remaining:.1f}s",
            cooldown_remaining=cooldown_remaining,
        )

    # 3. 滑动窗口等待（按 endpoint 选常规/特色档）
    _wait_for_slot_with_cap(limiter, window_cap, is_feature)

    # 4. 执行 + 指数退避
    last_exc: Optional[Exception] = None
    for attempt in range(max_retries + 1):
        try:
            result = func()
            limiter._close_circuit_on_success()
            if PERSIST_ENABLED and limiter._circuit_open_since <= 0:
                # 成功调用时确保持久化态也是"关闭"（覆盖其他进程残留）
                try:
                    TushareRateLimiter._persist_circuit_state(False)
                except Exception:
                    pass
            return result
        except Exception as e:
            last_exc = e
            is_rate = limiter._is_rate_error(e)
            if is_rate:
                # 限流类：累计失败计数
                with limiter._lock:
                    limiter._consec_fail += 1
                    if limiter._consec_fail >= CIRCUIT_FAIL_THRESHOLD:
                        limiter._open_circuit(
                            f"连续 {limiter._consec_fail} 次限流 {endpoint}"
                        )
                        raise TushareRateLimitError(
                            f"连续 {CIRCUIT_FAIL_THRESHOLD} 次限流，已触发熔断（{endpoint}）",
                            cooldown_remaining=float(CIRCUIT_COOLDOWN_SECONDS),
                        ) from e
            if attempt >= max_retries:
                break
            # 【P0-2 加速 2026-11-14】本机 loopback 代理进程已死（端口拒绝连接）时，
            # 继续重试只会空烧退避时间；立即透传给上层（fetcher 有直连兜底）。
            try:
                from data.fetcher._client import _dead_loopback_proxy_now

                if _dead_loopback_proxy_now():
                    logger.warning(
                        "[TushareLimiter] %s：本机代理端口已死，跳过剩余重试交上层直连兜底",
                        endpoint or "API",
                    )
                    break
            except Exception:
                pass
            # 指数退避：2^attempt * base_delay，封顶 max_delay
            delay = min(BACKOFF_BASE_DELAY * (2 ** attempt), BACKOFF_MAX_DELAY)
            logger.warning(
                "[TushareLimiter] %s 调用失败 (attempt %d/%d)，%.2fs 后重试: %s",
                endpoint or "API", attempt + 1, max_retries, delay, e,
            )
            time.sleep(delay)

    # 重试耗尽，透传最后一个异常
    raise last_exc if last_exc else RuntimeError("未知错误")


def rate_limited_call_testable(
    func: Callable[[], Any],
    endpoint: str = "",
    max_retries: Optional[int] = None,
    base_delay: Optional[float] = None,
    max_delay: Optional[float] = None,
) -> Any:
    """
    限流调用的「可参数化」版本（主要用于单元测试 / 动态配置覆盖）。
    生产代码应使用 rate_limited_call。
    """
    # 临时覆盖全局常量（只对本调用生效，避免污染其他调用）
    global BACKOFF_MAX_RETRIES, BACKOFF_BASE_DELAY, BACKOFF_MAX_DELAY
    _saved = (BACKOFF_MAX_RETRIES, BACKOFF_BASE_DELAY, BACKOFF_MAX_DELAY)
    try:
        if max_retries is not None:
            BACKOFF_MAX_RETRIES = max_retries
        if base_delay is not None:
            BACKOFF_BASE_DELAY = base_delay
        if max_delay is not None:
            BACKOFF_MAX_DELAY = max_delay
        return rate_limited_call(func, endpoint=endpoint, max_retries=BACKOFF_MAX_RETRIES)
    finally:
        BACKOFF_MAX_RETRIES, BACKOFF_BASE_DELAY, BACKOFF_MAX_DELAY = _saved


def rate_limited_endpoint(endpoint_name: str = ""):
    """
    装饰器形式：标记某个函数为「需要限流的 Tushare 调用」。

    Example:
        @rate_limited_endpoint("daily")
        def fetch_daily(pro, ts_code, start_date):
            return pro.daily(ts_code=ts_code, start_date=start_date)
    """

    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(func)
        def wrapper(*args, **kwargs) -> Any:
            return rate_limited_call(
                lambda: func(*args, **kwargs),
                endpoint=endpoint_name or func.__name__,
            )

        return wrapper

    return decorator


# ==================== 自检入口 ====================

def _self_test() -> int:
    """
    自检：验证限流器基本行为。

    Returns:
        0=OK, 1=FAIL
    """
    import random

    print("[TushareLimiter] 开始自检 ...")

    # 1. 滑动窗口：连续调用 WINDOW_MAX_CALLS+5 次，预期至少有一次等待
    lim = get_limiter()
    start = time.time()
    for i in range(WINDOW_MAX_CALLS + 5):
        lim._wait_for_slot()
    elapsed = time.time() - start
    print(f"[OK] 滑动窗口：{WINDOW_MAX_CALLS + 5} 次调用耗时 {elapsed:.2f}s")
    if elapsed < 0.5:
        print("[WARN] 滑动窗口似乎未生效，预期至少有一次等待")

    # 2. 熔断器：模拟连续 CIRCUIT_FAIL_THRESHOLD 次限流异常
    def _raise_rate():
        raise RuntimeError("429 too many requests")

    caught = 0
    for i in range(CIRCUIT_FAIL_THRESHOLD + 2):
        try:
            rate_limited_call(_raise_rate, endpoint="self_test_rate")
        except TushareRateLimitError:
            caught += 1
        except Exception:
            pass
    if caught >= 1:
        print(f"[OK] 熔断激活成功（捕获 {caught} 次 TushareRateLimitError）")
    else:
        print("[FAIL] 熔断器未生效")
        return 1

    # 3. 熔断后再次调用应立即抛错
    try:
        rate_limited_call(lambda: 42, endpoint="self_test_blocked")
        print("[FAIL] 熔断期间仍允许调用")
        return 1
    except TushareRateLimitError:
        print("[OK] 熔断期间调用被拦截")

    # 4. 重置限流器（方便后续自检可重复执行）
    with lim._lock:
        lim._consec_fail = 0
        lim._circuit_open_since = 0.0

    print("[OK] 自检全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(_self_test())
