# -*- coding: utf-8 -*-
"""live_panel.export_live — 只读快照导出器（VSS 卷影副本 → 本地缓存库）

daemon 以独占锁持有 data/quant_data.duckdb，任何进程（含只读连接）都无法打开
活动库。本模块用 Windows VSS 卷影副本造一个卷级只读时点视图，从影子路径拷贝
出 db(+wal)，回放 WAL 并 CHECKPOINT 到本地缓存 live.duckdb，供看板只读查询。
daemon 完全无感，缓存库与活动库物理隔离。

降级链：VSS 成功 → source=vss；daemon 未运行 → 直接拷贝 source=direct；
两者皆败 → 保留旧缓存并记录错误（看板按 as_of 展示陈旧度）。
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone

import duckdb

logger = logging.getLogger("live_panel.export")

BJ_TZ = timezone(timedelta(hours=8))
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PANEL_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(_PANEL_DIR, "cache")
LIVE_DB = os.path.join(CACHE_DIR, "live.duckdb")
META_JSON = os.path.join(CACHE_DIR, "meta.json")
SHADOW_STATE = os.path.join(CACHE_DIR, "shadow_state.json")

SRC_DB = os.path.join(_ROOT, "data", "quant_data.duckdb")
DAEMON_LOCK = os.path.join(_ROOT, "data", "runtime", "state", "daemon.lock")
HEARTBEAT = os.path.join(_ROOT, "data", "runtime", "observability", "daemon_heartbeat.jsonl")

_REFRESH_LOCK = threading.Lock()
_POWERSHELL_TIMEOUT = 90


# ---------------------------------------------------------------------------
# VSS 辅助
# ---------------------------------------------------------------------------
_PS_CREATE = """$ErrorActionPreference='Stop'
try {
  $sc=(Get-WmiObject -List Win32_ShadowCopy).Create('__VOL__','ClientAccessible')
  if ($sc.ReturnValue -ne 0) { Write-Output ('FAIL|'+$sc.ReturnValue); exit 2 }
  $info=Get-WmiObject Win32_ShadowCopy | Where-Object { $_.ID -eq $sc.ShadowID }
  Write-Output ('OK|'+$sc.ShadowID+'|'+$info.DeviceObject)
} catch { Write-Output ('ERR|'+$_.Exception.Message); exit 3 }
"""

_PS_DELETE = """$ErrorActionPreference='Stop'
$s=Get-WmiObject Win32_ShadowCopy | Where-Object { $_.ID -eq '__SID__' }
if ($s) { $rv=$s.Delete(); Write-Output ('DEL|'+$rv.ReturnValue) } else { Write-Output 'GONE' }
"""


def _run_powershell(script_text: str) -> str:
    fd, path = tempfile.mkstemp(suffix=".ps1", dir=CACHE_DIR)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(script_text)
        out = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", path],
            capture_output=True, text=True, timeout=_POWERSHELL_TIMEOUT,
        )
        return (out.stdout or "").strip()
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def _volume_of(path: str) -> str:
    drive, _ = os.path.splitdrive(path)
    return drive + "\\"


def _drive_relative(path: str) -> str:
    """D:\\xiaojie\\data\\x → \\xiaojie\\data\\x（卷内相对，供影子设备拼接）。"""
    _, rest = os.path.splitdrive(path)
    return rest


def _create_shadow() -> tuple[str, str]:
    out = _run_powershell(_PS_CREATE.replace("__VOL__", _volume_of(SRC_DB)))
    if not out.startswith("OK|"):
        raise RuntimeError(f"shadow create failed: {out[:200]}")
    _, shadow_id, device = out.split("|", 2)
    with open(SHADOW_STATE, "w", encoding="utf-8") as f:
        json.dump({"id": shadow_id, "ts": time.time()}, f)
    return shadow_id, device


def _delete_shadow(shadow_id: str) -> None:
    try:
        _run_powershell(_PS_DELETE.replace("__SID__", shadow_id))
    except Exception as exc:  # 泄漏一把影子不影响正确性，下次启动清理
        logger.warning("shadow delete failed: %s", exc)
    try:
        os.unlink(SHADOW_STATE)
    except OSError:
        pass


def _cleanup_stale_shadow() -> None:
    try:
        with open(SHADOW_STATE, "r", encoding="utf-8") as f:
            stale = json.load(f).get("id")
        if stale:
            _run_powershell(_PS_DELETE.replace("__SID__", stale))
            logger.info("cleaned stale shadow %s", stale)
    except FileNotFoundError:
        return
    except Exception as exc:
        logger.warning("stale shadow cleanup failed: %s", exc)
    try:
        os.unlink(SHADOW_STATE)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# daemon 存活判断（保守：锁文件 + 心跳年龄）
# ---------------------------------------------------------------------------
def daemon_alive() -> bool:
    """锁文件存在 + 心跳在 2 个周期内（心跳约 5 分钟一拍，阈值 15 分钟）。"""
    if not os.path.exists(DAEMON_LOCK):
        return False
    try:
        hb_age = time.time() - os.path.getmtime(HEARTBEAT)
    except OSError:
        return True
    return hb_age < 15 * 60


# ---------------------------------------------------------------------------
# 缓存构建
# ---------------------------------------------------------------------------
def _checkpoint_copy(path: str) -> None:
    """回放 WAL 并 CHECKPOINT 到主文件（副本是我们自己的文件，可写）。"""
    try:
        con = duckdb.connect(path)
        try:
            con.execute("CHECKPOINT")
        finally:
            con.close()
        return
    except Exception as exc:
        logger.warning("checkpoint copy failed (%s), fallback to read-only probe", exc)

    wal = path + ".wal"
    if os.path.exists(wal):
        try:
            con = duckdb.connect(path, read_only=True)
            con.execute("SELECT 1")
            con.close()
            return  # 只读也能读，保留 WAL
        except Exception:
            logger.warning("wal replay failed, dropping wal (state may lag)")
            try:
                os.unlink(wal)
            except OSError:
                pass
    con = duckdb.connect(path, read_only=True)
    con.execute("SELECT 1")
    con.close()


def _replace_with_retry(src: str, dst: str, attempts: int = 50) -> None:
    last = None
    for _ in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError as exc:  # 有读者正持有句柄
            last = exc
            time.sleep(0.2)
    raise last if last else RuntimeError("replace failed")


def _write_meta(meta: dict) -> None:
    tmp = META_JSON + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=1)
    os.replace(tmp, META_JSON)


def read_meta() -> dict:
    try:
        with open(META_JSON, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def refresh(force: bool = False) -> dict:
    """构建/更新缓存库。返回 meta（含 ok / source / 错误信息）。"""
    with _REFRESH_LOCK:
        os.makedirs(CACHE_DIR, exist_ok=True)
        t0 = time.time()
        now = datetime.now(BJ_TZ)
        meta = {
            "ts": now.strftime("%Y-%m-%d %H:%M:%S"),
            "ts_epoch": time.time(),
            "ok": False,
            "source": "none",
        }

        alive = daemon_alive()
        shadow_id = device = None

        tmp = LIVE_DB + ".refresh.tmp"
        tmp_wal = tmp + ".wal"

        def _try_copy(src_path: str) -> None:
            """从 src_path 复制 db(+wal) 到 tmp，并 checkpoint/原子替换到 LIVE_DB。失败抛异常。"""
            shutil.copyfile(src_path, tmp)
            wal_src = src_path + ".wal"
            meta["wal_copied"] = os.path.exists(wal_src)
            if meta["wal_copied"]:
                shutil.copyfile(wal_src, tmp_wal)
            _checkpoint_copy(tmp)
            _replace_with_retry(tmp, LIVE_DB)
            for leftover in (LIVE_DB + ".wal",):
                if os.path.exists(leftover):
                    try:
                        os.unlink(leftover)
                    except OSError:
                        pass

        # 【2026-12-23 稳健化】先试廉价直拷（daemon 未占库时最快）；一旦因主库被独占
        # （daemon 写锁 / 其它进程 / 心跳未刷新导致 daemon_alive 误判）而失败，自动升级到
        # VSS 卷影副本（对任何持有者都无感）。这样"采集 + 看板"能长期并存，不再依赖
        # daemon_alive 的时序判断。
        errs = []
        ok = False
        try:
            _try_copy(SRC_DB)
            meta["source"] = "direct"
            ok = True
        except Exception as exc_direct:
            errs.append(f"direct: {exc_direct}")
            logger.warning("direct copy failed (%s) -> 升级 VSS 卷影副本", exc_direct)
            try:
                shadow_id, device = _create_shadow()
                _try_copy(device + _drive_relative(SRC_DB))
                meta["source"] = "vss"
                ok = True
            except Exception as exc_vss:
                errs.append(f"vss: {exc_vss}")
                logger.warning("vss copy failed: %s", exc_vss)
            finally:
                if shadow_id:
                    _delete_shadow(shadow_id)
                    shadow_id = None

        if not ok:
            meta["error"] = "; ".join(errs)
            for leftover in (tmp, tmp_wal):
                try:
                    os.unlink(leftover)
                except OSError:
                    pass
            old = read_meta()
            old.update(ok=bool(os.path.exists(LIVE_DB)), refresh_error=meta["error"])
            _write_meta(old)
            logger.warning("snapshot refresh failed: %s", meta["error"])
            return old

        meta.update(ok=True, daemon_alive=alive,
                    db_mb=round(os.path.getsize(LIVE_DB) / 1048576.0, 1),
                    elapsed_s=round(time.time() - t0, 1))
        _write_meta(meta)
        return meta


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    _cleanup_stale_shadow()
    print(json.dumps(refresh(), ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
