"""手动模式监督器：意外退出自动重启，Ctrl+C 人工停止则不重启。

判定依据（与 auto_sniper_daemon.py 的既有约定一致）：
  * 人工停止标记 data/runtime/state/user_manual_stop.json 存在 → 不重启。
    该文件只在 KeyboardInterrupt（Ctrl+C）时写入；崩溃 / taskkill / 段错误都不会写。
  * 退出码 2 → 已有另一个实例持有数据库锁，本监督器直接退出（避免双开抢锁）。
  * 其余情况（含退出码 0 的计划内每日主动重启）→ 自动重启。

双重保险：本监督器自身收到 Ctrl+C 时也会补写停止标记，
即使子进程没来得及写（例如被打断在原生库调用里），也不会错误重启。

用法：
    python tools/manual_supervisor.py
    python tools/manual_supervisor.py --no-restart      # 只跑一次，不监督
    python tools/manual_supervisor.py --max-fast-failures 3
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent
DAEMON = ROOT / "auto_sniper_daemon.py"
STOP_FLAG = ROOT / "data" / "runtime" / "state" / "user_manual_stop.json"
SUPERVISOR_LOG = ROOT / "data" / "runtime" / "supervisor.log"

DEFAULT_BASE_BACKOFF_SEC = 15
DEFAULT_MAX_BACKOFF_SEC = 300
DEFAULT_FAST_FAILURE_SEC = 180
DEFAULT_MAX_FAST_FAILURES = 10

EXIT_OK = 0
EXIT_STOPPED_BY_USER = 0
EXIT_ALREADY_RUNNING = 2
EXIT_GAVE_UP = 3


def _now_bj() -> str:
    try:
        from zoneinfo import ZoneInfo

        from datetime import datetime

        return datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        from datetime import datetime

        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def log(msg: str) -> None:
    line = f"{_now_bj()} [supervisor] {msg}"
    try:
        print(line, flush=True)
    except Exception:
        pass
    try:
        SUPERVISOR_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(SUPERVISOR_LOG, "a", encoding="utf-8", errors="replace") as f:
            f.write(line + "\n")
    except Exception:
        pass


def write_stop_flag(reason: str) -> None:
    try:
        STOP_FLAG.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "epoch": time.time(),
            "bj": _now_bj(),
            "pid": os.getpid(),
            "reason": reason,
            "by": "manual_supervisor",
        }
        tmp = str(STOP_FLAG) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, STOP_FLAG)
    except Exception as e:
        log(f"写入人工停止标记失败（忽略）: {e}")


def stop_flag_exists() -> bool:
    return STOP_FLAG.is_file()


def clear_stop_flag() -> bool:
    try:
        if STOP_FLAG.is_file():
            STOP_FLAG.unlink()
            return True
    except Exception as e:
        log(f"清理旧的人工停止标记失败（忽略）: {e}")
    return False


def terminate_child(proc: Optional[subprocess.Popen], grace_sec: float = 15.0) -> None:
    if proc is None or proc.poll() is not None:
        return
    log(f"正在结束子进程 pid={proc.pid} ...")
    try:
        proc.terminate()
    except Exception as e:
        log(f"terminate 失败（忽略）: {e}")
    try:
        proc.wait(timeout=grace_sec)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def install_sigbreak_handler() -> None:
    """Ctrl+Break 也按人工停止处理（与 Ctrl+C 语义一致）。"""
    if not hasattr(signal, "SIGBREAK"):
        return

    def _handler(signum, frame):
        raise KeyboardInterrupt

    try:
        signal.signal(signal.SIGBREAK, _handler)
    except Exception:
        pass


# 当前子进程句柄，供控制台关闭回调使用（回调在独立线程里，不能闭包捕获循环变量）。
_CURRENT_CHILD: dict[str, Optional[subprocess.Popen]] = {"proc": None}


def install_console_close_handler() -> None:
    """点窗口 X / 注销 / 关机 = 人工停止，写标记并结束子进程。

    控制台一旦关闭，进程本身无法再自我复活，所以这里做诚实的处理：
    干净退出 + 落停止标记，避免留下后台孤儿进程。
    CTRL_C / CTRL_BREAK 返回 FALSE，交回 Python，仍按 KeyboardInterrupt 处理。
    """
    if os.name != "nt":
        return
    try:
        import ctypes
        from ctypes import wintypes

        ctrl_c = 0
        ctrl_break = 1
        ctrl_close = 2
        ctrl_logoff = 5
        ctrl_shutdown = 6
        stopping = {ctrl_close, ctrl_logoff, ctrl_shutdown}

        handler_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

        def _handler(ctrl_type):
            if ctrl_type in (ctrl_c, ctrl_break):
                return False
            if ctrl_type in stopping:
                reason = {
                    ctrl_close: "console_close",
                    ctrl_logoff: "console_logoff",
                    ctrl_shutdown: "console_shutdown",
                }[ctrl_type]
                log(f"收到控制台关闭事件（{reason}）—— 视为人工停止，写入停止标记")
                write_stop_flag(reason)
                terminate_child(_CURRENT_CHILD.get("proc"), grace_sec=3.0)
                return True
            return False

        callback = handler_type(_handler)
        ctypes.windll.kernel32.SetConsoleCtrlHandler(callback, True)
        # 必须留住引用，否则回调被 GC 后进程会在收到事件时崩溃
        globals()["_CONSOLE_CLOSE_CALLBACK"] = callback
    except Exception as e:
        log(f"安装控制台关闭处理器失败（忽略，不影响 Ctrl+C）: {e}")


def run_daemon() -> tuple[subprocess.Popen, float]:
    cmd = [sys.executable, "-u", str(DAEMON)]
    proc = subprocess.Popen(cmd, cwd=str(ROOT), env=dict(os.environ))
    _CURRENT_CHILD["proc"] = proc
    return proc, time.monotonic()


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Xiaojie daemon manual-mode supervisor")
    ap.add_argument("--no-restart", action="store_true", help="只运行一次，退出后不重启")
    ap.add_argument("--base-backoff", type=int, default=DEFAULT_BASE_BACKOFF_SEC)
    ap.add_argument("--max-backoff", type=int, default=DEFAULT_MAX_BACKOFF_SEC)
    ap.add_argument("--fast-failure-sec", type=int, default=DEFAULT_FAST_FAILURE_SEC,
                    help="运行时长低于该秒数视为快速失败，触发退避")
    ap.add_argument("--max-fast-failures", type=int, default=DEFAULT_MAX_FAST_FAILURES,
                    help="连续快速失败达到该次数后放弃自动重启")
    args = ap.parse_args(argv)

    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    if not DAEMON.is_file():
        log(f"[ERROR] 找不到守护进程脚本: {DAEMON}")
        return 1

    install_sigbreak_handler()
    install_console_close_handler()

    if clear_stop_flag():
        log("已清除上一次的 Ctrl+C 停止标记（本次人工启动 = 上线意图）")

    consecutive_fast_failures = 0
    attempt = 0

    while True:
        attempt += 1
        log(f"启动守护进程（第 {attempt} 次尝试）| 解释器={sys.executable}")

        proc: Optional[subprocess.Popen] = None
        try:
            proc, started = run_daemon()
            rc = proc.wait()
        except KeyboardInterrupt:
            log("收到 Ctrl+C / Ctrl+Break —— 视为人工停止，写入停止标记，不自动重启")
            write_stop_flag("supervisor_keyboard_interrupt")
            terminate_child(proc)
            log("已人工停止。下次双击 start_manual.bat 即可重新启动。")
            return EXIT_STOPPED_BY_USER

        duration = time.monotonic() - started
        log(f"守护进程已退出 | exit={rc} | 本次运行 {duration:.0f}s")

        # ---- 1) 人工停止：绝不重启 ----
        if stop_flag_exists():
            log("检测到人工停止标记 user_manual_stop.json —— 不自动重启。")
            log("下次双击 start_manual.bat 即可重新启动。")
            return EXIT_STOPPED_BY_USER

        # ---- 2) 已有其他实例持锁：不重启，避免抢锁空转 ----
        if rc == EXIT_ALREADY_RUNNING:
            log("退出码 2 = 已有另一个守护进程实例在运行 —— 本监督器不再重启。")
            return EXIT_ALREADY_RUNNING

        if args.no_restart:
            log("--no-restart 已启用 —— 不再重启。")
            return rc

        # ---- 3) 意外退出：准备重启 ----
        if duration < args.fast_failure_sec:
            consecutive_fast_failures += 1
        else:
            consecutive_fast_failures = 0

        if rc == 0:
            log("退出码 0 = 计划内退出（例如每日主动重启）—— 立即重启。")
        else:
            log(f"退出码 {rc} = 非计划内退出（崩溃/被强杀）—— 自动重启。")

        if consecutive_fast_failures >= args.max_fast_failures:
            log(
                f"[ABORT] 连续 {consecutive_fast_failures} 次启动后很快退出，"
                f"自动重启无法解决问题——停止监督。"
            )
            log("[ABORT] 请查看 data/runtime/sniper.log，修复后重新双击 start_manual.bat。")
            return EXIT_GAVE_UP

        if consecutive_fast_failures <= 0:
            backoff = args.base_backoff
        else:
            backoff = min(
                args.base_backoff * (2 ** (consecutive_fast_failures - 1)),
                args.max_backoff,
            )

        log(f"{backoff}s 后重启（连续快速失败 {consecutive_fast_failures} 次）")
        try:
            time.sleep(backoff)
        except KeyboardInterrupt:
            log("等待重启期间收到 Ctrl+C —— 视为人工停止，不重启")
            write_stop_flag("supervisor_keyboard_interrupt")
            return EXIT_STOPPED_BY_USER


if __name__ == "__main__":
    raise SystemExit(main())
