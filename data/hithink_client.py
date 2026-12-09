# -*- coding: utf-8 -*-
"""
小杰系统 V26.88 — HiThink 同花顺金融数据服务客户端
============================================

【目标】
  - 作为 Tushare/腾讯/东财/新浪 的「主用 + fallback」补充数据源
  - 接入 HiThink (fuyao.aicubes.cn) 提供的 A 股实时行情、历史 K、财务、估值、特色数据
  - 完整封装：HTTP REST / CLI / MCP 三种接入方式
  - 内置限流熔断器（与 tushare_rate_limiter 同架构，复用滑动窗口 + 连续失败熔断 + 指数退避）
  - 与现有 Tushare 字段名对齐（thscode → ts_code 等），下游代码无感知切换

【V26.88+ 接入说明】
  - 注册地址：https://fuyao.aicubes.cn/admin/
  - Base URL：https://fuyao.aicubes.cn
  - 鉴权头：X-api-key: <your-api-key>
  - MCP 接入：~/.cursor/mcp.json 配置 6 个 fuyao-* 服务端点
  - 不限制累计调用次数，但建议控制频率（429/code=4001 表示触发限流）

【限流】
  - 默认每 60 秒最多 60 次调用（保守策略，官方未明确限制）
  - 连续失败 5 次进入 30 秒熔断
  - 指数退避：0.5s → 1s → 2s → 4s → 8s（封顶 15s）

【兼容性】
  - 当 hithink.enabled=false（配置项）时，所有方法立即返回 None，不发任何网络请求
  - 当 hithink.api_key 为空时，自动降级为 disabled 状态
  - 缺包时（requests/aiohttp）自动降级为 disabled（不抛错，避免影响主程序）

【字段对齐】thscode (HiThink) → ts_code (Tushare)：
  - thscode: '600519.SH' / '000001.SZ' （已与 Tushare 一致，无需转换）
  - 后续调用 normalize_thscode_for_tushare_schema() 保证统一

【使用示例】
    from data.hithink_client import HithinkClient
    client = HithinkClient()
    if client.is_enabled:
        df = client.prices_snapshot(['600519.SH', '000001.SZ'])
        if df is not None:
            print(df.head())
    else:
        log.warning('HiThink 未启用，跳过调用')
"""
from __future__ import annotations

import functools
import json
import logging
import os
import random
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

# ==================== 可选依赖（缺包时降级为 disabled） ====================
try:
    import requests  # type: ignore

    _HAS_REQUESTS = True
except ImportError:
    _HAS_REQUESTS = False
    logger.debug("[HiThink] requests 未安装，HTTP 模式降级")

try:
    import yaml  # type: ignore

    _HAS_YAML = True
except ImportError:
    _HAS_YAML = False


# ==================== HithinkConfig 配置中心（V26.88+9-22 重构） ====================
# 优先级：环境变量 > config.yaml > 字段默认值
# 所有 Hithink 相关可调参数统一收敛到这里，不再有模块级常量外泄。


@dataclass(frozen=True)
class HithinkConfig:
    """HiThink 客户端配置：单一可信来源。"""
    enabled: bool = False
    api_key: str = ""
    base_url: str = "https://fuyao.aicubes.cn"
    timeout_seconds: float = 8.0
    max_retry: int = 3
    backoff_base: float = 0.5
    backoff_cap: float = 15.0
    # 【V26.88+ 9-30】朋友1指出 window_calls_per_min=60 在 09:25 集合竞价集中调用会熔断
    # 调高到 90 与官方"不限制累计但建议控制频率"对齐；保留 fail_threshold/cooldown 不变
    window_calls_per_min: int = 90
    window_seconds: int = 60
    fail_threshold: int = 5
    cooldown_seconds: int = 30
    persist: bool = True

    @classmethod
    def load(cls) -> "HithinkConfig":
        """从 yaml + 环境变量加载；env > yaml > 默认值。"""
        # 1. yaml 兜底
        yaml_cfg = _load_yaml_section("hithink", required_keys=False) or {}
        if not isinstance(yaml_cfg, dict):
            yaml_cfg = {}

        # 2. 字段映射：env 优先于 yaml，yaml 缺省走字段默认值
        def pick(env_name, yaml_key, default, cast=lambda x: x):
            env_val = os.getenv(env_name)
            if env_val is not None:
                return cast(env_val)
            yml_val = yaml_cfg.get(yaml_key)
            if yml_val is not None and yml_val != "":
                return cast(yml_val)
            return default

        cfg = cls(
            enabled=pick("XIAOJIE_HITHINK_ENABLED", "enabled", False,
                         lambda v: str(v).lower() in ("1", "true", "yes")),
            api_key=pick("HITHINK_FINANCE_API_KEY", "api_key", ""),
            base_url=pick("HITHINK_BASE_URL", "base_url", "https://fuyao.aicubes.cn"),
            timeout_seconds=pick("XIAOJIE_HITHINK_TIMEOUT", "timeout_seconds", 8.0, float),
            max_retry=pick("XIAOJIE_HITHINK_BACKOFF_RETRIES", "max_retry", 3, int),
            backoff_base=pick("XIAOJIE_HITHINK_BACKOFF_BASE", "backoff_base", 0.5, float),
            backoff_cap=pick("XIAOJIE_HITHINK_BACKOFF_MAX", "backoff_cap", 15.0, float),
            window_calls_per_min=pick("XIAOJIE_HITHINK_WINDOW_CALLS", "window_calls_per_min", 60, int),
            window_seconds=pick("XIAOJIE_HITHINK_WINDOW_SECONDS", "window_seconds", 60, int),
            fail_threshold=pick("XIAOJIE_HITHINK_FAIL_THRESHOLD", "fail_threshold", 5, int),
            cooldown_seconds=pick("XIAOJIE_HITHINK_COOLDOWN", "cooldown_seconds", 30, int),
            persist=pick("XIAOJIE_HITHINK_PERSIST", "persist", True,
                         lambda v: str(v).lower() in ("1", "true", "yes")),
        )
        # 兜底：只要有 api_key 就强制 enabled
        if cfg.api_key and not cfg.enabled:
            return cls(**{**cfg.__dict__, "enabled": True})
        return cfg


def _load_yaml_section(section: str, required_keys: bool = False) -> Optional[Dict[str, Any]]:
    """从 config.yaml 加载指定 section；缺包/缺文件返回 None。"""
    if not _HAS_YAML:
        return None
    try:
        cfg_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "config.yaml")
        if not os.path.exists(cfg_path):
            return None
        with open(cfg_path, "r", encoding="utf-8") as f:
            full = yaml.safe_load(f) or {}
        sect = full.get(section) if isinstance(full, dict) else None
        if sect is None and required_keys:
            logger.debug("[HiThink] config.yaml 缺 %s section", section)
        return sect if isinstance(sect, dict) else None
    except Exception as e:
        logger.debug("[HiThink] 配置加载失败: %s", e)
        return None


# 单例缓存（避免每次重复读 yaml）
_CONFIG_SINGLETON: Optional[HithinkConfig] = None


def _get_config() -> HithinkConfig:
    global _CONFIG_SINGLETON
    if _CONFIG_SINGLETON is None:
        _CONFIG_SINGLETON = HithinkConfig.load()
    return _CONFIG_SINGLETON


# ==================== 限流异常 ====================


class HithinkRateLimitError(RuntimeError):
    """HiThink 限流熔断激活时的友好异常。"""

    def __init__(self, message: str, cooldown_remaining: float = 0.0):
        super().__init__(message)
        self.cooldown_remaining = float(cooldown_remaining)


class HithinkDisabledError(RuntimeError):
    """HiThink 未启用（hithink.enabled=false 或缺 API Key）时的友好提示。"""


class HithinkApiError(RuntimeError):
    """HiThink API 返回业务错误码（如 code=4001）时的友好异常。"""

    def __init__(self, code: int, message: str):
        super().__init__(f"HiThink API error code={code}: {message}")
        self.code = code
        self.message = message


# ==================== 限流器主体 ====================


class _HithinkRateLimiter:
    """
    滑动窗口 + 连续失败熔断。

    设计参考 data.tushare_rate_limiter.TushareRateLimiter：
      - 内存态用于本进程快速判定
      - DuckDB 持久化用于跨进程共享熔断信号
      - 单进程内线程安全（threading.RLock）
    """

    def __init__(self, cfg: Optional[HithinkConfig] = None) -> None:
        self._cfg = cfg or _get_config()
        self._lock = threading.RLock()
        self._call_times: deque = deque(maxlen=max(self._cfg.window_calls_per_min * 2, 500))
        # 【端点级隔离 2026-11】熔断状态按端点维护：
        # 旧实现全局共享计数，一个端点连续超时会把所有端点一起熔断
        # （实测 reason=limit_break_pool 却把健康的 limit_up_pool 一并挡掉）。
        # _consec_fail / _circuit_open_since 保留为聚合镜像（仅供展示兼容）。
        self._consec_fail_by: Dict[str, int] = {}
        self._open_since_by: Dict[str, float] = {}
        self._consec_fail = 0
        self._circuit_open_since = 0.0
        self._last_circuit_reason = ""

    @staticmethod
    def _time_aware_window_calls_per_min(base: int, now: Optional[datetime] = None) -> int:
        """
        【V26.88+10-1 P1-3 优化】HiThink 时段化限流。

        09:15-09:30 集合竞价集中调用窗口：降到 30（避免被官方限流封禁）
        09:30-14:50 盘中平稳期：保留 base（默认 90）
        14:50-15:00 尾盘涨停炸板高频：限制 60（防止抖动熔断）
        其他时段：保留 base

        返回当前时段的有效限流值。
        """
        if now is None:
            now = datetime.now()
        hhmm = now.hour * 60 + now.minute
        # 09:15-09:30 集合竞价
        if 9 * 60 + 15 <= hhmm < 9 * 60 + 30:
            return min(base, 30)
        # 14:50-15:00 尾盘
        if 14 * 60 + 50 <= hhmm < 15 * 60:
            return min(base, 60)
        return base

    def _wait_for_slot(self) -> None:
        """若当前窗口已满，等待到有空位。【V26.88+10-1 P1-3】窗口容量按当前时段动态调整。"""
        # 时段化限流：当前时段的有效窗口配额
        effective_limit = self._time_aware_window_calls_per_min(self._cfg.window_calls_per_min)
        while True:
            with self._lock:
                now = time.time()
                while self._call_times and (now - self._call_times[0]) > self._cfg.window_seconds:
                    self._call_times.popleft()
                if len(self._call_times) < effective_limit:
                    self._call_times.append(now)
                    return
                wait_sec = self._cfg.window_seconds - (now - self._call_times[0]) + 0.05
            if wait_sec > 0:
                logger.debug(
                    "[HiThinkLimiter] 窗口满，等待 %.2fs（时段化限流 effective=%d base=%d）",
                    wait_sec, effective_limit, self._cfg.window_calls_per_min,
                )
                time.sleep(wait_sec)

    @staticmethod
    def _ep_key(endpoint: str = "") -> str:
        """端点归一：熔断隔离的最小粒度就是端点名本身。"""
        return (endpoint or "").strip().lower() or "default"

    def _consec_fail_of(self, endpoint: str = "") -> int:
        with self._lock:
            return int(self._consec_fail_by.get(self._ep_key(endpoint), 0))

    def _bump_fail(self, endpoint: str = "") -> int:
        with self._lock:
            ep = self._ep_key(endpoint)
            self._consec_fail_by[ep] = int(self._consec_fail_by.get(ep, 0)) + 1
            self._consec_fail = max(self._consec_fail_by.values(), default=0)
            return self._consec_fail_by[ep]

    def _is_circuit_open(self, endpoint: str = "") -> Tuple[bool, float]:
        """返回 (是否熔断, 剩余冷却秒数)。

        【端点级隔离 2026-11】
          - 传 endpoint：只看该端点自己的熔断状态（互不株连）；
          - 不传（状态展示/兼容旧调用）：返回「任一端点熔断」的聚合视图。
        """
        now = time.time()
        with self._lock:
            # 清理已过冷却期的端点熔断
            for ep in list(self._open_since_by.keys()):
                if now - self._open_since_by[ep] >= self._cfg.cooldown_seconds:
                    del self._open_since_by[ep]
                    self._consec_fail_by[ep] = 0
                    logger.info("[HiThinkLimiter] 端点 %s 熔断冷却结束，恢复调用", ep)
            self._consec_fail = max(self._consec_fail_by.values(), default=0)
            if self._open_since_by:
                self._circuit_open_since = max(self._open_since_by.values())
            else:
                self._circuit_open_since = 0.0
            if endpoint:
                since = self._open_since_by.get(self._ep_key(endpoint), 0.0)
                if since > 0:
                    return True, self._cfg.cooldown_seconds - (now - since)
                return False, 0.0
            # 聚合视图（兼容无参调用）：任一端点打开即视为打开
            if not self._open_since_by:
                return False, 0.0
            remain = max(self._cfg.cooldown_seconds - (now - s) for s in self._open_since_by.values())
            return True, max(remain, 0.0)

    def _open_circuit(self, reason: str, endpoint: str = "") -> None:
        ep = self._ep_key(endpoint)
        with self._lock:
            if self._open_since_by.get(ep, 0.0) > 0:
                return
            now = time.time()
            self._open_since_by[ep] = now
            self._last_circuit_reason = reason
            self._circuit_open_since = max(self._open_since_by.values())
            self._consec_fail = max(self._consec_fail_by.values(), default=0)
            logger.warning("[HiThinkLimiter] 熔断激活 endpoint=%s reason=%s cooldown=%ds",
                           ep, reason, self._cfg.cooldown_seconds)
        if self._cfg.persist:
            try:
                self._persist_circuit_state(True, reason, endpoint=ep)
            except Exception:
                logger.debug("[HiThinkLimiter] 持久化熔断状态失败", exc_info=True)

    def _close_circuit_on_success(self, endpoint: str = "") -> bool:
        """记录一次成功：仅清零该端点的失败计数。返回是否清掉了脏状态。"""
        ep = self._ep_key(endpoint)
        with self._lock:
            had = (self._consec_fail_by.get(ep, 0) > 0) or (self._open_since_by.get(ep, 0.0) > 0)
            if self._consec_fail_by.get(ep, 0) > 0:
                logger.debug("[HiThinkLimiter] 端点 %s 连续失败计数清零 (was %d)",
                             ep, self._consec_fail_by.get(ep, 0))
            self._consec_fail_by[ep] = 0
            self._open_since_by.pop(ep, None)
            self._consec_fail = max(self._consec_fail_by.values(), default=0)
            self._circuit_open_since = max(self._open_since_by.values(), default=0.0)
            return had

    @staticmethod
    def _persist_circuit_state(open_state: bool, reason: str = "", endpoint: str = "") -> None:
        """将熔断状态写入 DuckDB，供其他进程感知（端点级隔离，2026-11）。

        键格式：circuit_open:<endpoint> / circuit_reason:<endpoint>。
        旧版全局键 circuit_open / circuit_reason 不再写入（避免再次全局熔断），
        读取侧对旧键做短时窗兼容（见 read_persisted_circuit）。
        """
        ep = (endpoint or "").strip().lower() or "default"

        def _do_persist(c):
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS hithink_rate_state (
                    key VARCHAR PRIMARY KEY,
                    value VARCHAR,
                    updated_at VARCHAR
                )
                """
            )
            now_s = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            c.execute(
                """
                INSERT OR REPLACE INTO hithink_rate_state (key, value, updated_at)
                VALUES (?, ?, ?)
                """,
                [f"circuit_open:{ep}", "1" if open_state else "0", now_s],
            )
            c.execute(
                """
                INSERT OR REPLACE INTO hithink_rate_state (key, value, updated_at)
                VALUES (?, ?, ?)
                """,
                [f"circuit_reason:{ep}", reason or "", now_s],
            )

        try:
            # 【V26.88+ 9-30 ST-P0-12 修复】原代码「优先复用 daemon 全局写单例」会让
            # hithink_client（可能在独立线程调）与 daemon 主线程并发使用同一写句柄 →
            # DuckDB 单写连接不允许并发事务 → Connection Error: Connection already closed!
            # 统一走短连接 context manager，与 daemon 全局连接完全隔离。
            from data.db_core import get_write_conn
            with get_write_conn() as c:
                _do_persist(c)
        except Exception:
            # 【V26.88+9-27 修复 DS-P1-12】死代码：第二个 except 永远不触发，会让一次异常吃掉告警。
            # 合并到此处，记录可观测的异常（debug 级别即可，熔断同步失败不应影响热路径）。
            logger.debug("[HiThinkLimiter] 持久化熔断状态异常（调试）", exc_info=True)

    @staticmethod
    def read_persisted_circuit(max_age_seconds: Optional[float] = None,
                               endpoint: str = "") -> Optional[Dict[str, str]]:
        """读取跨进程熔断状态（端点级隔离，2026-11）。

        - 传 endpoint：只认该端点自己的熔断键 `circuit_open:<ep>`；
          旧版全局键 circuit_open 仅在极短窗口（120s）内兼容 ——
          覆盖「升级前旧进程刚写下全局熔断」的新旧混跑过渡期，之后自动失效。
        - 不传（状态展示/兼容旧调用）：沿用旧全局键语义。
        - updated_at 超过 max_age_seconds 的记录一律视为过期并放行（默认 15 分钟），
          治愈历史上「永久熔断」问题。

        历史背景（V30 修复）：原实现忽略 updated_at → 熔断标记可能永久留在
        DuckDB 里，所有进程被永久熔断（2026-10-15 实测陈旧 2 天仍拦截）。
        """
        try:
            from data.db_core import get_read_conn
            with get_read_conn(read_only=True) as con:
                rows = con.execute(
                    "SELECT key, value, updated_at FROM hithink_rate_state"
                ).fetchall()
            if not rows:
                return None
            kv = {str(r[0]): (str(r[1] or ""), str(r[2] or "")) for r in rows}

            def _age_sec(updated_at: str) -> Optional[float]:
                if not updated_at:
                    return None
                try:
                    from datetime import datetime

                    ts = datetime.strptime(updated_at, "%Y-%m-%d %H:%M:%S").astimezone()
                    return datetime.now().timestamp() - ts.timestamp()
                except Exception:
                    return None

            def _assemble(open_key: str, reason_key: str) -> Optional[Dict[str, str]]:
                ov = kv.get(open_key)
                if ov is None:
                    return None
                state = {
                    "circuit_open": ov[0],
                    "circuit_reason": (kv.get(reason_key) or ("", ""))[0],
                }
                if state["circuit_open"] != "1":
                    return state
                lim = 15 * 60.0 if max_age_seconds is None else float(max_age_seconds)
                age = _age_sec(ov[1])
                if age is not None and age > lim:
                    logger.info(
                        "[HiThinkLimiter] 忽略陈旧熔断记录 %s（%.0f 秒前，阈值 %.0fs），放行",
                        open_key, age, lim,
                    )
                    state["circuit_open"] = "0"
                return state

            ep = (endpoint or "").strip().lower()
            if ep:
                st = _assemble(f"circuit_open:{ep}", f"circuit_reason:{ep}")
                if st is not None:
                    return st
                # 端点无独立记录：旧全局键仅在 120s 过渡窗口内生效
                legacy = _assemble("circuit_open", "circuit_reason")
                if legacy and legacy.get("circuit_open") == "1":
                    age = _age_sec((kv.get("circuit_open") or ("", ""))[1])
                    if age is not None and age <= 120.0:
                        return legacy
                return {"circuit_open": "0", "circuit_reason": ""}
            return _assemble("circuit_open", "circuit_reason")
        except Exception:
            return None

    @staticmethod
    def _is_rate_error(e: Exception) -> bool:
        msg = str(e).lower()
        rate_keys = (
            "429", "4001", "too many", "频率", "限速", "限流",
            "访问过快", "quota", "rate limit",
        )
        return any(k in msg.lower() for k in rate_keys)


_global_limiter: Optional[_HithinkRateLimiter] = None
_global_lock = threading.Lock()


def get_limiter(cfg: Optional[HithinkConfig] = None) -> _HithinkRateLimiter:
    global _global_limiter
    if _global_limiter is None:
        with _global_lock:
            if _global_limiter is None:
                _global_limiter = _HithinkRateLimiter(cfg or _get_config())
    return _global_limiter


def _check_cross_process_circuit(cfg: HithinkConfig, endpoint: str = "") -> None:
    """跨进程熔断检查（端点级隔离，2026-11）。"""
    if not cfg.persist:
        return
    state = _HithinkRateLimiter.read_persisted_circuit(endpoint=endpoint)
    if not state:
        return
    if state.get("circuit_open") == "1":
        reason = state.get("circuit_reason", "其他进程触发")
        raise HithinkRateLimitError(
            f"检测到其他进程触发的 HiThink 熔断（{endpoint or '全局'}）：{reason}（冷却中）",
            cooldown_remaining=float(cfg.cooldown_seconds),
        )


def rate_limited_call(
    func: Callable[[], Any],
    endpoint: str = "",
    cfg: Optional[HithinkConfig] = None,
    max_retries: Optional[int] = None,
) -> Any:
    """HiThink 调用限流封装（与 tushare_rate_limiter.rate_limited_call 行为一致）。

    【端点级隔离 2026-11】熔断计数与状态按 endpoint 维护：
    一个端点连续失败只熔断它自己，不再株连其它健康端点。
    """
    cfg = cfg or _get_config()
    retries = max_retries if max_retries is not None else cfg.max_retry
    limiter = get_limiter(cfg)
    _check_cross_process_circuit(cfg, endpoint)

    is_open, cooldown_remaining = limiter._is_circuit_open(endpoint)
    if is_open:
        raise HithinkRateLimitError(
            f"HiThink 熔断中（{endpoint or 'unknown'}），剩余冷却 {cooldown_remaining:.1f}s",
            cooldown_remaining=cooldown_remaining,
        )

    limiter._wait_for_slot()

    last_exc: Optional[Exception] = None
    for attempt in range(retries + 1):
        try:
            result = func()
            cleared = limiter._close_circuit_on_success(endpoint)
            if cfg.persist and cleared:
                try:
                    _HithinkRateLimiter._persist_circuit_state(False, "", endpoint=endpoint)
                except Exception:
                    pass
            return result
        except Exception as e:
            last_exc = e
            is_rate = limiter._is_rate_error(e)
            if is_rate:
                # 【V26.88+9-27 修复 ST-P1-08】限速响应必须独立长退避，避免普通指数退避（0.5s→1s→2s）
                # 持续触发服务端限速（HiThink 限速窗口通常为 60s，常规退避完全不够）。
                # 限速命中时不计入熔断计数器（限速不是服务故障，避免一次密集任务把熔断烧穿）。
                rate_pause = max(cfg.backoff_cap, 60.0)  # 至少与冷却时间一致
                if attempt >= retries:
                    logger.warning(
                        "[HiThinkLimiter] %s 限速且已用尽重试，等待 %.1fs 后抛出: %s",
                        endpoint or "API", rate_pause, e,
                    )
                    time.sleep(rate_pause)
                    break
                logger.warning(
                    "[HiThinkLimiter] %s 触发限速，强制等待 %.1fs 后重试 (%d/%d): %s",
                    endpoint or "API", rate_pause, attempt + 1, retries, e,
                )
                time.sleep(rate_pause)
                continue
            cur_fail = limiter._consec_fail_of(endpoint)
            if cur_fail >= cfg.fail_threshold:
                # 仅当真正的「失败」累计到阈值才开熔断，限速不再额外贡献计数。
                # 熔断只作用于当前端点（端点级隔离）。
                limiter._open_circuit(
                    f"连续 {cur_fail} 次失败 {endpoint}", endpoint
                )
                raise HithinkRateLimitError(
                    f"连续 {cfg.fail_threshold} 次失败，已触发熔断（{endpoint}）",
                    cooldown_remaining=float(cfg.cooldown_seconds),
                ) from e
            limiter._bump_fail(endpoint)
            if attempt >= retries:
                break
            # 【P0-2 加速 2026-11-14】本机 loopback 代理端口已死 → 不再空烧剩余退避
            # 重试（每轮 ~0.5-4s），直接快速失败由上层默认值降级接管。
            # 判据以端口级探测为主（WinError 10061 积极拒绝不是 timeout 类，字符串判据会漏）。
            try:
                from data.fetcher._client import (
                    _dead_loopback_proxy_now as _hlp_dead_now,
                    _error_suggests_dead_loopback_proxy as _hlp_dead_proxy,
                )
                if _hlp_dead_proxy(e) or _hlp_dead_now():
                    logger.warning(
                        "[HiThinkLimiter] %s：本机代理端口已死，跳过剩余重试快速失败",
                        endpoint or "API",
                    )
                    break
            except Exception:
                pass
            delay = min(cfg.backoff_base * (2 ** attempt), cfg.backoff_cap)
            logger.warning(
                "[HiThinkLimiter] %s 调用失败 (attempt %d/%d)，%.2fs 后重试: %s",
                endpoint or "API", attempt + 1, retries, delay, e,
            )
            time.sleep(delay)

    raise last_exc if last_exc else RuntimeError("未知错误")


# ==================== 配置加载 ====================
# 配置加载已迁移到 HithinkConfig.load()（顶部 dataclass）；此处留注释。


# ==================== HTTP 客户端 ====================

# 【2026-11-14 直连兜底】与 data/fetcher/_client.py 同款「代理失联快速直连窗口」。
# 实测 fuyao.aicubes.cn 本机直连可达（HTTP 200）：系统代理死亡时不应让 HiThink
# 全程降级（大盘锚恒 1.0 / 涨停池恒 0 会静默侵蚀 P1 溢价与 P2/P3/P4 注入信号）。
_HT_DIRECT_ONLY_UNTIL = 0.0
_HT_DIRECT_ONLY_SEC = 600.0


def _ht_get_with_fallback(url, params, headers, timeout):
    """单次 GET：代理失联时自动直连兜底，并维持 10 分钟快速直连窗口。

    【2026-11-14 修正】死代理判据用「端口级探测 _dead_loopback_proxy_now」为主：
    WinError 10061（积极拒绝）不含 "timeout" 字样，_error_suggests_dead_loopback_proxy
    只认超时类错误 → 之前兜底全被漏判。端口探测对"拒绝"和"超时"一律覆盖。
    """
    from data.fetcher._client import (  # lazy：避免循环依赖
        _dead_loopback_proxy_now,
        _error_suggests_dead_loopback_proxy,
        _no_proxy_env,
    )

    global _HT_DIRECT_ONLY_UNTIL
    if time.time() < _HT_DIRECT_ONLY_UNTIL:
        try:
            with _no_proxy_env():
                r = requests.get(url, params=params, headers=headers, timeout=timeout)
            _HT_DIRECT_ONLY_UNTIL = time.time() + _HT_DIRECT_ONLY_SEC
            return r
        except Exception as e:
            _HT_DIRECT_ONLY_UNTIL = 0.0  # 直连也挂 → 退出窗口回常规链路
            logger.debug("[HiThink] 直连窗口内调用失败，回常规链路: %s", e)
    try:
        return requests.get(url, params=params, headers=headers, timeout=timeout)
    except Exception as e:
        if not _error_suggests_dead_loopback_proxy(e) and not _dead_loopback_proxy_now():
            raise
        logger.warning("[HiThink] 本机代理端口已死，尝试一次直连兜底")
        with _no_proxy_env():
            r = requests.get(url, params=params, headers=headers, timeout=timeout)
        _HT_DIRECT_ONLY_UNTIL = time.time() + _HT_DIRECT_ONLY_SEC
        logger.warning("[HiThink] 直连兜底成功，进入快速直连窗口 %.0fs", _HT_DIRECT_ONLY_SEC)
        return r


def _http_get(path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """
    HiThink REST 调用底层封装。
    - Base URL：HithinkConfig.base_url
    - 鉴权头：X-api-key
    - 统一返回 {"code": int, "data": ..., "message": str}
    """
    if not _HAS_REQUESTS:
        raise HithinkDisabledError("requests 未安装，无法调用 HiThink HTTP")
    cfg = _get_config()
    api_key = cfg.api_key
    if not api_key:
        raise HithinkDisabledError("HiThink API Key 未配置")
    base_url = cfg.base_url
    url = f"{base_url.rstrip('/')}{path}"
    headers = {"X-api-key": api_key, "Accept": "application/json"}
    resp = _ht_get_with_fallback(url, params, headers, cfg.timeout_seconds)
    if resp.status_code == 429:
        raise HithinkRateLimitError(f"HTTP 429 from {path}")
    resp.raise_for_status()
    body = resp.json() if resp.content else {}
    code = body.get("code", 0)
    if code in (4001,):
        raise HithinkRateLimitError(f"HiThink 业务限流 code={code}")
    if code in (2001, 2003):
        raise HithinkApiError(code, body.get("message", "鉴权失败"))
    if code != 0:
        raise HithinkApiError(code, body.get("message", f"业务错误 code={code}"))
    return body


# ==================== 主客户端 ====================


class HithinkClient:
    """
    HiThink 主客户端（仅 A 股行情域，期货/期权/基金不在 V26.88 范围）。

    方法一览（以 REST 路径对应）：
      - health_check()           健康检查（拉一次最近的 calendar 替代，性能开销低）
      - prices_snapshot()        A 股行情快照（批量 thscodes / 全市场分页）
      - prices_historical()      A 股历史 K 线（thscode + 时间区间）
      - prices_intraday_5min()   ⚠️ 当前版本暂不可用（高频动向未对外开放）
      - auctions_snapshot()      A 股集合竞价快照
      - valuations_snapshot()    A 股估值快照（pe_ttm / pb_mrq / ps_ttm / pc_ttm）
      - financials_income_statements()       利润表（多期）
      - financials_balance_sheets()          资产负债表（多期）
      - financials_cash_flow_statements()    现金流量表（多期）
      - financials_indicators()              财务指标（成长/盈利/偿债/营运/现金流五类）
      - corporate_actions_adjustment_factors()  复权因子事件流
      - calendar_trading_days()     交易日历
      - special_data_limit_up_pool()       涨停池
      - special_data_limit_down_pool()     跌停池
      - special_data_limit_break_pool()    炸板池
      - special_data_limit_up_ladder()     涨停天梯
      - special_data_hot_stock_list()      热股榜
      - special_data_hot_stock_list_history() 历史热股榜
      - special_data_anomaly_analysis()    个股异动原因
      - special_data_skyrocket_list()      飙升榜
      - special_data_dragon_tiger_list()   龙虎榜
      - index_prices_snapshot()            指数/板块行情快照
      - index_prices_historical()          指数/板块历史 K 线
    """

    def __init__(self, api_key: str = "", base_url: str = "", mode: str = "http") -> None:
        """
        Args:
            api_key: 显式传入 API Key（优先于配置）
            base_url: 显式传入 Base URL（优先于配置）
            mode: 'http'（默认） / 'cli' / 'mcp'
                  - http: 直接调用 REST API
                  - cli:  通过 hithink-finance CLI 子进程（V26.88+ 备用）
                  - mcp:  通过 MCP 客户端（V26.88+ Step 5 启用）
        """
        cfg = _get_config()
        self._config = {
            "enabled": bool(cfg.enabled) or bool(api_key),
            "api_key": api_key or cfg.api_key,
            "base_url": base_url or cfg.base_url,
            "mode": mode,
        }

    @property
    def is_enabled(self) -> bool:
        """是否启用（API Key 存在 + 配置允许）"""
        return bool(self._config["enabled"]) and bool(self._config["api_key"])

    @property
    def mode(self) -> str:
        return self._config["mode"]

    @property
    def base_url(self) -> str:
        return self._config["base_url"]

    # ==================== 健康检查 ====================

    def health_check(self) -> Dict[str, Any]:
        """
        健康检查。
        Returns:
            {"ok": bool, "mode": str, "latency_ms": float, "code": int, "message": str}
        """
        t0 = time.time()
        if not self.is_enabled:
            return {
                "ok": False,
                "mode": self.mode,
                "latency_ms": 0.0,
                "code": -1,
                "message": "HiThink 未启用或 API Key 缺失",
            }
        try:
            cfg = _get_config()
            _check_cross_process_circuit(cfg, "health_check.calendar")
            body = rate_limited_call(
                lambda: _http_get("/api/a-share/calendar/trading-days"),
                endpoint="health_check.calendar",
                max_retries=0,
            )
            latency_ms = (time.time() - t0) * 1000.0
            return {
                "ok": True,
                "mode": self.mode,
                "latency_ms": round(latency_ms, 2),
                "code": body.get("code", 0),
                "message": "ok",
            }
        except HithinkRateLimitError as e:
            return {
                "ok": False,
                "mode": self.mode,
                "latency_ms": (time.time() - t0) * 1000.0,
                "code": 429,
                "message": f"限流中：{e}",
            }
        except Exception as e:
            return {
                "ok": False,
                "mode": self.mode,
                "latency_ms": (time.time() - t0) * 1000.0,
                "code": -1,
                "message": f"{type(e).__name__}: {str(e)[:200]}",
            }

    # ==================== A 股行情域 ====================

    def prices_snapshot(
        self,
        thscodes: Optional[Iterable[str]] = None,
        page: int = 1,
        size: int = 200,
    ) -> Optional["pd.DataFrame"]:  # noqa: F821
        """
        A 股最新行情快照（实时盘口主用，替代腾讯/东财/新浪实时接口）。

        Args:
            thscodes: 标的代码列表（如 ['600519.SH', '000001.SZ']）；
                      None 时走「全市场分页」模式（慎用，建议 size<=50）
            page: 页码（仅全市场模式有效）
            size: 分页大小（1-200）

        Returns:
            DataFrame 或 None（调用失败 / 未启用）
        """
        if not self.is_enabled:
            return None
        try:
            import pandas as pd

            params: Dict[str, Any] = {"page": page, "size": size}
            if thscodes is not None:
                params["thscodes"] = ",".join(thscodes)
            body = rate_limited_call(
                lambda: _http_get("/api/a-share/prices/snapshot", params),
                endpoint="prices.snapshot",
            )
            return _to_dataframe(body.get("data"))
        except HithinkRateLimitError as e:
            logger.warning("[HiThink] prices_snapshot 限流: %s", e)
            return None
        except Exception as e:
            logger.debug("[HiThink] prices_snapshot 失败: %s", e)
            return None

    def prices_historical(
        self,
        thscode: str,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        interval: str = "1d",
        adjust: Optional[str] = None,
    ) -> Optional["pd.DataFrame"]:  # noqa: F821
        """
        A 股历史 K 线（替代 Tushare pro.daily + pro.adj_factor）。

        Args:
            thscode: 如 '600519.SH'
            start_date / end_date: 'YYYY-MM-DD' 或 None（默认近 1 年）
            interval: '1d' / '1w' / '1m'（日 / 周 / 月）
            adjust: 'none' / 'forward' / 'backward'（前复权 / 后复权 / 不复权）
                    当 adjust='forward' 同时取复权因子事件流合并

        Returns:
            DataFrame（columns 含 date/open/high/low/close/volume/turnover/...)
            或 None
        """
        if not self.is_enabled:
            return None
        try:
            import pandas as pd

            params: Dict[str, Any] = {"thscode": thscode, "interval": interval}
            if start_date:
                params["start_date"] = start_date
            if end_date:
                params["end_date"] = end_date
            if adjust:
                params["adjust"] = adjust
            body = rate_limited_call(
                lambda: _http_get("/api/a-share/prices/historical", params),
                endpoint="prices.historical",
            )
            return _to_dataframe(body.get("data"))
        except HithinkRateLimitError as e:
            logger.warning("[HiThink] prices_historical 限流: %s", e)
            return None
        except Exception as e:
            logger.debug("[HiThink] prices_historical 失败: %s", e)
            return None

    def auctions_snapshot(
        self, thscodes: Optional[Iterable[str]] = None
    ) -> Optional["pd.DataFrame"]:  # noqa: F821
        """
        A 股集合竞价快照（替代腾讯/东财竞价数据，含未匹配买卖量）。

        Args:
            thscodes: 标的列表；None 时按字段约定处理

        Returns:
            DataFrame 或 None
        """
        if not self.is_enabled:
            return None
        try:
            import pandas as pd

            params: Dict[str, Any] = {}
            if thscodes is not None:
                params["thscodes"] = ",".join(thscodes)
            body = rate_limited_call(
                lambda: _http_get("/api/a-share/auctions/snapshot", params),
                endpoint="auctions.snapshot",
            )
            return _to_dataframe(body.get("data"))
        except Exception as e:
            logger.debug("[HiThink] auctions_snapshot 失败: %s", e)
            return None

    def valuations_snapshot(
        self, thscodes: Optional[Iterable[str]] = None
    ) -> Optional["pd.DataFrame"]:  # noqa: F821
        """
        A 股估值快照（替代 Tushare pro.daily_basic）。

        固定返回：
          - pe_ttm（市盈率 TTM）
          - pb_mrq（市净率 MRQ，最新季报）
          - ps_ttm（市销率 TTM）
          - pc_ttm（市现率 TTM）
          - dividend_yield（股息率，HiThink 额外字段）

        Args:
            thscodes: 标的列表；None 时表示全市场

        Returns:
            DataFrame 或 None
        """
        if not self.is_enabled:
            return None
        try:
            import pandas as pd

            params: Dict[str, Any] = {}
            if thscodes is not None:
                params["thscodes"] = ",".join(thscodes)
            body = rate_limited_call(
                lambda: _http_get("/api/a-share/valuations/snapshot", params),
                endpoint="valuations.snapshot",
            )
            return _to_dataframe(body.get("data"))
        except Exception as e:
            logger.debug("[HiThink] valuations_snapshot 失败: %s", e)
            return None

    # ==================== 财务域 ====================

    def financials_income_statements(
        self, thscode: str, limit: int = 8
    ) -> Optional["pd.DataFrame"]:  # noqa: F821
        """A 股利润表（多期）。"""
        if not self.is_enabled:
            return None
        try:
            body = rate_limited_call(
                lambda: _http_get(
                    "/api/a-share/financials/income-statements",
                    {"thscode": thscode, "limit": limit},
                ),
                endpoint="financials.income",
            )
            return _to_dataframe(body.get("data"))
        except Exception as e:
            logger.debug("[HiThink] financials.income 失败: %s", e)
            return None

    def financials_balance_sheets(
        self, thscode: str, limit: int = 8
    ) -> Optional["pd.DataFrame"]:  # noqa: F821
        """A 股资产负债表（多期）。"""
        if not self.is_enabled:
            return None
        try:
            body = rate_limited_call(
                lambda: _http_get(
                    "/api/a-share/financials/balance-sheets",
                    {"thscode": thscode, "limit": limit},
                ),
                endpoint="financials.balance",
            )
            return _to_dataframe(body.get("data"))
        except Exception as e:
            logger.debug("[HiThink] financials.balance 失败: %s", e)
            return None

    def financials_cash_flow_statements(
        self, thscode: str, limit: int = 8
    ) -> Optional["pd.DataFrame"]:  # noqa: F821
        """A 股现金流量表（多期）。"""
        if not self.is_enabled:
            return None
        try:
            body = rate_limited_call(
                lambda: _http_get(
                    "/api/a-share/financials/cash-flow-statements",
                    {"thscode": thscode, "limit": limit},
                ),
                endpoint="financials.cashflow",
            )
            return _to_dataframe(body.get("data"))
        except Exception as e:
            logger.debug("[HiThink] financials.cashflow 失败: %s", e)
            return None

    def financials_indicators(
        self, thscode: str
    ) -> Optional["pd.DataFrame"]:  # noqa: F821
        """
        A 股财务指标数据（一次返回成长/盈利/偿债/营运/现金流五类指标）。
        替代 Tushare pro.fina_indicator。
        """
        if not self.is_enabled:
            return None
        try:
            body = rate_limited_call(
                lambda: _http_get(
                    "/api/a-share/financials/indicators", {"thscode": thscode}
                ),
                endpoint="financials.indicators",
            )
            return _to_dataframe(body.get("data"))
        except Exception as e:
            logger.debug("[HiThink] financials.indicators 失败: %s", e)
            return None

    def corporate_actions_adjustment_factors(
        self, thscode: str
    ) -> Optional["pd.DataFrame"]:  # noqa: F821
        """复权因子事件流（替代 Tushare pro.adj_factor）。"""
        if not self.is_enabled:
            return None
        try:
            body = rate_limited_call(
                lambda: _http_get(
                    "/api/a-share/corporate-actions/adjustment-factors",
                    {"thscode": thscode},
                ),
                endpoint="corporate_actions.adjustment",
            )
            return _to_dataframe(body.get("data"))
        except Exception as e:
            logger.debug("[HiThink] corporate_actions 失败: %s", e)
            return None

    # ==================== 日历 ====================

    def calendar_trading_days(self) -> Optional["pd.DataFrame"]:  # noqa: F821
        """A 股近一年交易日序列（替代 Tushare pro.trade_cal）。"""
        if not self.is_enabled:
            return None
        try:
            body = rate_limited_call(
                lambda: _http_get("/api/a-share/calendar/trading-days"),
                endpoint="calendar.trading_days",
            )
            return _to_dataframe(body.get("data"))
        except Exception as e:
            logger.debug("[HiThink] calendar.trading_days 失败: %s", e)
            return None

    # ==================== 特色数据 ====================

    def special_data_limit_up_pool(
        self,
        date_ms: Optional[int] = None,
        page: int = 1,
        size: int = 50,
        sort_field: str = "limit_up_time",
        sort_dir: str = "desc",
    ) -> Optional["pd.DataFrame"]:  # noqa: F821
        """A 股涨停池（替代 Tushare pro.limit_list_d）。"""
        if not self.is_enabled:
            return None
        try:
            params: Dict[str, Any] = {
                "page": page,
                "size": size,
                "sort_field": sort_field,
                "sort_dir": sort_dir,
            }
            if date_ms is not None:
                params["date_ms"] = date_ms
            body = rate_limited_call(
                lambda: _http_get("/api/a-share/special-data/limit-up-pool", params),
                endpoint="special_data.limit_up_pool",
            )
            return _to_dataframe(body.get("data"))
        except Exception as e:
            logger.debug("[HiThink] limit_up_pool 失败: %s", e)
            return None

    def special_data_limit_down_pool(
        self,
        date_ms: Optional[int] = None,
        page: int = 1,
        size: int = 50,
    ) -> Optional["pd.DataFrame"]:  # noqa: F821
        """A 股跌停池。"""
        if not self.is_enabled:
            return None
        try:
            params: Dict[str, Any] = {"page": page, "size": size}
            if date_ms is not None:
                params["date_ms"] = date_ms
            body = rate_limited_call(
                lambda: _http_get("/api/a-share/special-data/limit-down-pool", params),
                endpoint="special_data.limit_down_pool",
            )
            return _to_dataframe(body.get("data"))
        except Exception as e:
            logger.debug("[HiThink] limit_down_pool 失败: %s", e)
            return None

    def special_data_limit_break_pool(
        self,
        date_ms: Optional[int] = None,
        page: int = 1,
        size: int = 50,
    ) -> Optional["pd.DataFrame"]:  # noqa: F821
        """A 股炸板池。"""
        if not self.is_enabled:
            return None
        try:
            params: Dict[str, Any] = {"page": page, "size": size}
            if date_ms is not None:
                params["date_ms"] = date_ms
            body = rate_limited_call(
                lambda: _http_get("/api/a-share/special-data/limit-break-pool", params),
                endpoint="special_data.limit_break_pool",
            )
            return _to_dataframe(body.get("data"))
        except Exception as e:
            logger.debug("[HiThink] limit_break_pool 失败: %s", e)
            return None

    def special_data_limit_up_ladder(self) -> Optional["pd.DataFrame"]:  # noqa: F821
        """A 股涨停天梯（连板梯队矩阵，近 30 个交易日）。"""
        if not self.is_enabled:
            return None
        try:
            body = rate_limited_call(
                lambda: _http_get("/api/a-share/special-data/limit-up-ladder"),
                endpoint="special_data.limit_up_ladder",
            )
            return _to_dataframe(body.get("data"))
        except Exception as e:
            logger.debug("[HiThink] limit_up_ladder 失败: %s", e)
            return None

    def special_data_hot_stock_list(self) -> Optional["pd.DataFrame"]:  # noqa: F821
        """A 股热股榜（实时）。"""
        if not self.is_enabled:
            return None
        try:
            body = rate_limited_call(
                lambda: _http_get("/api/a-share/special-data/hot-stock-list"),
                endpoint="special_data.hot_stock_list",
            )
            return _to_dataframe(body.get("data"))
        except Exception as e:
            logger.debug("[HiThink] hot_stock_list 失败: %s", e)
            return None

    def special_data_hot_stock_list_history(
        self,
        date_ms: Optional[int] = None,
    ) -> Optional["pd.DataFrame"]:  # noqa: F821
        """A 股历史热股榜（按自然日）。"""
        if not self.is_enabled:
            return None
        try:
            params: Dict[str, Any] = {}
            if date_ms is not None:
                params["date_ms"] = date_ms
            body = rate_limited_call(
                lambda: _http_get(
                    "/api/a-share/special-data/hot-stock-list-history", params
                ),
                endpoint="special_data.hot_stock_list_history",
            )
            return _to_dataframe(body.get("data"))
        except Exception as e:
            logger.debug("[HiThink] hot_stock_list_history 失败: %s", e)
            return None

    def special_data_anomaly_analysis(
        self, thscodes: Optional[Iterable[str]] = None
    ) -> Optional["pd.DataFrame"]:  # noqa: F821
        """A 股个股异动原因。"""
        if not self.is_enabled:
            return None
        try:
            params: Dict[str, Any] = {}
            if thscodes is not None:
                params["thscodes"] = ",".join(thscodes)
            body = rate_limited_call(
                lambda: _http_get("/api/a-share/special-data/anomaly-analysis", params),
                endpoint="special_data.anomaly_analysis",
            )
            return _to_dataframe(body.get("data"))
        except Exception as e:
            logger.debug("[HiThink] anomaly_analysis 失败: %s", e)
            return None

    def special_data_dragon_tiger_list(
        self, date_ms: Optional[int] = None
    ) -> Optional["pd.DataFrame"]:  # noqa: F821
        """A 股龙虎榜（覆盖全部/机构榜/游资榜）。"""
        if not self.is_enabled:
            return None
        try:
            params: Dict[str, Any] = {}
            if date_ms is not None:
                params["date_ms"] = date_ms
            body = rate_limited_call(
                lambda: _http_get("/api/a-share/special-data/dragon-tiger-list", params),
                endpoint="special_data.dragon_tiger_list",
            )
            return _to_dataframe(body.get("data"))
        except Exception as e:
            logger.debug("[HiThink] dragon_tiger_list 失败: %s", e)
            return None

    def special_data_skyrocket_list(self) -> Optional["pd.DataFrame"]:  # noqa: F821
        """A 股飙升热榜。"""
        if not self.is_enabled:
            return None
        try:
            body = rate_limited_call(
                lambda: _http_get("/api/a-share/special-data/skyrocket-list"),
                endpoint="special_data.skyrocket_list",
            )
            return _to_dataframe(body.get("data"))
        except Exception as e:
            logger.debug("[HiThink] skyrocket_list 失败: %s", e)
            return None

    # ==================== 指数 / 板块 ====================

    def index_prices_snapshot(
        self, thscodes: Optional[Iterable[str]] = None
    ) -> Optional["pd.DataFrame"]:  # noqa: F821
        """A 股指数/同花顺板块行情快照。"""
        if not self.is_enabled:
            return None
        try:
            params: Dict[str, Any] = {}
            if thscodes is not None:
                params["thscodes"] = ",".join(thscodes)
            body = rate_limited_call(
                lambda: _http_get("/api/a-share-index/prices/snapshot", params),
                endpoint="index.prices_snapshot",
            )
            return _to_dataframe(body.get("data"))
        except Exception as e:
            logger.debug("[HiThink] index.snapshot 失败: %s", e)
            return None

    def index_prices_historical(
        self,
        thscode: str,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        interval: str = "1d",
    ) -> Optional["pd.DataFrame"]:  # noqa: F821
        """A 股指数/板块历史 K 线。"""
        if not self.is_enabled:
            return None
        try:
            params: Dict[str, Any] = {"thscode": thscode, "interval": interval}
            if start_date:
                params["start_date"] = start_date
            if end_date:
                params["end_date"] = end_date
            body = rate_limited_call(
                lambda: _http_get("/api/a-share-index/prices/historical", params),
                endpoint="index.prices_historical",
            )
            return _to_dataframe(body.get("data"))
        except Exception as e:
            logger.debug("[HiThink] index.historical 失败: %s", e)
            return None

    # ==================== 分钟线 ⚠️ 当前不可用 ====================

    def prices_intraday_5min(self, thscode: str, date: Optional[str] = None):
        """
        ⚠️  V26.88+ 9-21 已知：高频动向模块当前版本「暂不可用」，需后续 HiThink 客户端版。
        调用此方法会立即抛 NotImplementedError，避免假装可用。

        历史原因：
          - P3 战法分钟线 Z-Score 仍依赖 Tushare pro.stk_mins
          - HiThink 升级开放后，本方法将由「真正接入」覆盖

        【V26.88+9-27 修复 DS-P2-08】首次调用前打 INFO 级别日志 + 一次性 usage warning。
        若调用方静默 try/except (not NotImplementedError) 吞了异常，会丢业务上的"分钟线来源缺失"信号；
        现在默认在抛 NotImplementedError 前先 logger.warning 一次，留出排查痕迹。
        """
        if not getattr(self, "_prices_intraday_5min_warned", False):
            logger.warning(
                "[HiThink] prices_intraday_5min 当前版本不可用 → 抛 NotImplementedError。"
                "thscode=%s date=%s（首次调用，已后续 suppress）；"
                "P3 分钟线请走 Tushare pro.stk_mins。",
                thscode, date,
            )
            self._prices_intraday_5min_warned = True
        raise NotImplementedError(
            "HiThink 高频动向（5min/1min K 线）当前版本暂未对外开放，"
            "请继续依赖 Tushare pro.stk_mins（P3 Z-Score 主用）。"
        )


# ==================== 工具函数 ====================


def _to_dataframe(data: Any) -> Optional["pd.DataFrame"]:  # noqa: F821
    """
    把 HiThink 返回的 data 自动转换为 DataFrame。
    接受以下 data 结构：
      - None
      - list[dict]        → DataFrame(list)
      - dict with item[]  → DataFrame(item)
      - 其它              → 包装成单行 DataFrame
    """
    if data is None:
        return None
    try:
        import pandas as pd

        if isinstance(data, list):
            if not data:
                return pd.DataFrame()
            return pd.DataFrame(data)
        if isinstance(data, dict):
            if "item" in data and isinstance(data["item"], list):
                if not data["item"]:
                    return pd.DataFrame()
                return pd.DataFrame(data["item"])
            # 普通 dict 包装成单行
            return pd.DataFrame([data])
        # 兜底
        return pd.DataFrame({"value": [data]})
    except Exception as e:
        logger.debug("[HiThink] _to_dataframe 失败: %s", e)
        return None


def normalize_thscode_for_tushare_schema(thscode: str) -> str:
    """
    字段对齐工具：thscode（HiThink / 标准同花顺码） 与 ts_code（Tushare）已经格式一致。
    本函数保留出口以备未来格式变更时统一适配。

    当前格式：'600519.SH' / '000001.SZ' / '301236.SZ' 等同花顺 9 位码
    """
    if not thscode:
        return thscode
    code, _, suffix = thscode.partition(".")
    if not suffix:
        # 仅有 6 位代码，约定 SZ 优先（与 Tushare 行为一致，但建议传入完整码）
        return f"{code}.SZ"
    return f"{code}.{suffix.upper()}"


# ==================== 自检入口 ====================


def _self_test() -> int:
    """自检：禁用状态下应返回 disabled 状态（不发网络请求）。"""
    print("[HiThinkClient] 开始自检（禁用状态下） ...")
    client = HithinkClient(api_key="")  # 无 key → disabled
    assert client.is_enabled is False, "未传 API Key 应禁用"
    print("[OK] 空 API Key 自动禁用")

    h = client.health_check()
    print(f"[health] {h}")
    assert h["ok"] is False, "未启用时 health_check 不应 ok"
    print("[OK] health_check 在禁用状态返回禁用信息")

    df = client.prices_snapshot(["600519.SH"])
    assert df is None, "未启用时不应发请求"
    print("[OK] 未启用时 prices_snapshot 直接返回 None（不发网络请求）")

    try:
        client.prices_intraday_5min("600519.SH")
    except NotImplementedError:
        print("[OK] prices_intraday_5min 触发 NotImplementedError（分钟线能力缺失）")
    else:
        print("[FAIL] prices_intraday_5min 应抛 NotImplementedError")
        return 1

    print("[OK] 自检全部通过（dry-run，未调用真实 API）")
    return 0


if __name__ == "__main__":
    raise SystemExit(_self_test())
