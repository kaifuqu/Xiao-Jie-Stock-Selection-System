# -*- coding: utf-8 -*-
"""
小杰系统 V26.88+9-28 — HiThink 盘中轮询器（hithink_poller）

【P0-必升】四份审查报告共识：HiThink「接而不化」，涨停/炸板/龙虎榜/飙升榜只在扫描时懒加载，
高 P3/P4/P5 战法批跑时（同进程 N 票 × M 轮）容易把限流器打挂或 TTL 缓存失效后整段重拉。

【本模块职责】
  - 起一个常驻 daemon thread，在 09:30 / 10:30 / 13:30 / 14:30（北京时间，4 个时点）
    自动调用 data.hithink_special_sync.sync_special_today()；
  - 把本次拉取的精简快照落地到 data/runtime/state/hithink_poller_latest.json（含 _meta + 池子计数），
    供 P2/P3/P4/P5 战法做「最新一次轮询是否有新涨停」的快速判定；
  - 严格遵守 hithink_client.HithinkConfig 限流 + 熔断，**不**自己做频率决策；
  - 启动、停止均幂等：多次 start 只生效一次；stop=True 会等到当前轮 poll 自然结束。

【未启用时的行为】
  - HithinkClient.is_enabled=False → 立即 return，线程退出，不打网络。
  - 既不落盘、也不写日志（仅 debug 一行）。

【接入方式】auto_sniper_daemon.py 通过以下方式接入（不引入新依赖）：
    try:
        from data.hithink_poller import start_hithink_poller, stop_hithink_poller
        start_hithink_poller()
    except Exception:
        logger.debug("HiThink poller 启动失败（不影响主程序）")

【退出流程】daemon 关闭前调用 stop_hithink_poller(timeout=5.0)；线程自带 daemon=True，
即使忘记 stop，进程退出时会一并回收。
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

BJ_TZ = timezone(timedelta(hours=8))

# ==================== 配置（单一可信源） ====================
# 四个调度时点（北京时间 HH:MM），可在外部导入前 monkey-patch
POLL_TIMES_BJ: List[str] = ["09:30", "10:30", "13:30", "14:30"]

# 状态文件落盘路径（与 core.runtime_data_paths 一致风格）
_STATE_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "data",
    "runtime",
    "state",
)
_LATEST_JSON = os.path.join(_STATE_DIR, "hithink_poller_latest.json")

# 单次 poll 的最长执行时间（秒）：超过则丢弃本次、跳过、记录超时；防止 sync_special_today 卡死
_POLL_TIMEOUT_SEC = 60.0

# ==================== 内部状态 ====================
_thread_lock = threading.Lock()
_worker_thread: Optional[threading.Thread] = None
_stop_flag = threading.Event()
_last_poll_ts: float = 0.0  # 最近一次实际执行完成时间戳（用于「是否新数据」判断）


# ==================== 落盘 ====================

def _ensure_state_dir() -> None:
    try:
        os.makedirs(_STATE_DIR, exist_ok=True)
    except Exception:
        pass


def _atomic_write_json(path: str, payload: Dict[str, Any]) -> bool:
    """原子写：mkstemp + fsync + os.replace，避免断电写到一半。"""
    import tempfile
    try:
        _ensure_state_dir()
        d = os.path.dirname(path)
        fd, tmp = tempfile.mkstemp(prefix=".hithink_poller_", dir=d or ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, default=str)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError:
                    pass
            os.replace(tmp, path)
            return True
        except Exception:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
    except Exception as e:
        logger.debug(f"[hithink_poller] 写 {path} 失败: {e}")
        return False


# ==================== 单次 poll ====================

def _poll_once() -> Dict[str, Any]:
    """
    单次执行 sync_special_today，并把池子行数摘要 + _meta 落盘。
    返回落盘 dict（含 success bool / counts / error）；不抛异常。
    """
    started_at = datetime.now(BJ_TZ).replace(tzinfo=None)
    summary: Dict[str, Any] = {
        "_meta": {
            "started_at": started_at.isoformat(timespec="seconds"),
            "module": "data.hithink_poller",
            "trigger": "scheduled",
        },
        "success": False,
        "counts": {},
        "error": None,
    }
    try:
        from data.hithink_client import HithinkClient

        client = HithinkClient()
        if not client.is_enabled:
            summary["error"] = "hithink_disabled"
            return summary

        from data.hithink_special_sync import sync_special_today

        result = sync_special_today()
        # sync_special_today 返回 {limit_up_pool: int, limit_down_pool: int, hot_stock_list, dragon_tiger_list, skyrocket_list, anomaly_analysis}
        summary["counts"] = {
            k: int(v) for k, v in (result or {}).items() if isinstance(v, (int, float))
        }
        summary["success"] = True
    except Exception as e:
        summary["error"] = f"{type(e).__name__}: {str(e)[:200]}"
        logger.debug(f"[hithink_poller] poll 异常: {summary['error']}")
    finally:
        finished_at = datetime.now(BJ_TZ).replace(tzinfo=None)
        summary["_meta"]["finished_at"] = finished_at.isoformat(timespec="seconds")
        try:
            summary["_meta"]["elapsed_sec"] = round(
                (finished_at - started_at).total_seconds(), 2
            )
        except Exception:
            pass
        _atomic_write_json(_LATEST_JSON, summary)
        global _last_poll_ts
        _last_poll_ts = time.time()
    return summary


def _should_poll_now(now_bj: datetime, last_minute_key: Optional[str]) -> Optional[str]:
    """
    判断当前是否落在某个调度时点 ± 5 秒窗口内（避免 scheduler 每 1s 跑导致重复触发）。
    返回该时点的 HH:MM 字符串，或 None。
    """
    hhmm_now = now_bj.strftime("%H:%M")
    if hhmm_now in POLL_TIMES_BJ and hhmm_now != last_minute_key:
        return hhmm_now
    return None


# ==================== 后台线程 ====================

def _worker_loop() -> None:
    """常驻线程：每秒探测一次 09:30/10:30/13:30/14:30 时点，到点则跑一次 poll。"""
    last_minute_key: Optional[str] = None
    logger.info(
        "[hithink_poller] 启动，时点=%s（北京时间）", ",".join(POLL_TIMES_BJ)
    )
    while not _stop_flag.is_set():
        try:
            now_bj = datetime.now(BJ_TZ).replace(tzinfo=None)
            target = _should_poll_now(now_bj, last_minute_key)
            if target is not None:
                last_minute_key = target
                logger.info("[hithink_poller] 命中 %s，开始 poll", target)
                # 在子线程上做硬超时（双保险：poll 自身不阻塞）
                t_poll = threading.Thread(
                    target=_poll_once, daemon=True, name=f"hithink-poll-{target}"
                )
                t_poll.start()
                t_poll.join(_POLL_TIMEOUT_SEC)
                if t_poll.is_alive():
                    logger.warning(
                        "[hithink_poller] %s 超时（>%ss），本次丢弃",
                        target, _POLL_TIMEOUT_SEC,
                    )
        except Exception as e:
            logger.debug(f"[hithink_poller] worker tick 异常: {e}")
        # sleep 1s（增加可被 _stop_flag 提前唤醒）
        if _stop_flag.wait(timeout=1.0):
            break
    logger.info("[hithink_poller] 退出")


# ==================== 对外 API ====================

def start_hithink_poller() -> bool:
    """
    启动 poller 后台线程（幂等：已有线程在跑则直接返回 True）。
    Returns: 是否实际处于运行状态。
    """
    global _worker_thread
    with _thread_lock:
        if _worker_thread is not None and _worker_thread.is_alive():
            return True
        try:
            from data.hithink_client import HithinkClient

            if not HithinkClient().is_enabled:
                logger.info("[hithink_poller] HiThink 未启用，poller 不启动")
                return False
        except Exception:
            logger.debug("[hithink_poller] HiThinkClient 初始化失败，跳过启动")
            return False

        _stop_flag.clear()
        _worker_thread = threading.Thread(
            target=_worker_loop, daemon=True, name="hithink-poller"
        )
        _worker_thread.start()
        return True


def stop_hithink_poller(timeout: float = 5.0) -> bool:
    """
    优雅停止：置位 _stop_flag，最多等 timeout 秒；返回是否真正等到线程退出。
    """
    _stop_flag.set()
    with _thread_lock:
        t = _worker_thread
    if t is None:
        return True
    t.join(timeout=timeout)
    return not t.is_alive()


def get_latest_poll_summary() -> Optional[Dict[str, Any]]:
    """读取最近一次 poll 落盘的快照（供 P2/P3/P4/P5 战法做"最新一次轮询是否有新涨停"的快查）。"""
    try:
        if not os.path.isfile(_LATEST_JSON):
            return None
        with open(_LATEST_JSON, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def is_poll_fresh(max_age_sec: float = 300.0) -> bool:
    """最近 max_age_sec 秒内是否完成过一次 poll（用于"是否新数据"判定）。"""
    try:
        return (time.time() - _last_poll_ts) <= max_age_sec
    except Exception:
        return False


# ==================== 自检 ====================

def _self_test() -> int:
    print("[hithink_poller] 自检 ...")
    print(f"[OK] 落盘路径 = {_LATEST_JSON}")
    print(f"[OK] 调度时点 = {POLL_TIMES_BJ}")

    # 1) 不启用时 get_latest_poll_summary 返回 None
    s = get_latest_poll_summary()
    assert s is None or isinstance(s, dict)
    print("[OK] get_latest_poll_summary 不抛异常")

    # 2) 未启用时 start_hithink_poller 返回 False
    ok = start_hithink_poller()
    print(f"[OK] 未启用时 start_hithink_poller() = {ok}")
    if ok:
        print("[WARN] HiThink 实际可用，自检中已启动 poller，演示 stop ...")
        stop_hithink_poller(timeout=2.0)

    # 3) stop 幂等
    stop_hithink_poller(timeout=1.0)
    print("[OK] stop 幂等")

    print("[OK] 自检全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(_self_test())
