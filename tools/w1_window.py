# -*- coding: utf-8 -*-
"""tools/w1_window.py — W1 窗口半自动执行器（v1.3 定稿 · 2026-11-20 终审版）

单命令执行 v1.3 时序，每步硬 gate：FAIL 即停、绝不往下走、打印回滚指引。
  [0] 预检环境 → [1] 停守护（lock/心跳 pid + 命令行匹配双杀）→ [2] 三重门禁（进程清查 +
      读写连接 SELECT1/CHECKPOINT/close 全链，锁释放的确定性判据）→ [3] bak_1430（迁移前）
  → [4] 迁移（v_trade + is_reject，不建索引）→ [5] 主库复核（动态口径）→ [6] bak_1445
  → [7] 已知答案验证（迁移后副本跑 twr_replay，[验收1/2/2b/3] 全 PASS）
  → [8] A7 回填（无写者窗口内写主库，剩余空 mfe 必须为 0）→ [9] 重启守护（90s 内 lock pid 存活）
  → [10] 报告页（含 15:05 首测清单 + C2 shadow 未接线→W3 的明示偏离）

用法：
  python tools/w1_window.py --dry-run          # 演练：只在审计副本上走 4/5/7/8（不碰守护/主库）
  python tools/w1_window.py                    # 实跑（明日 14:30 停守护后）
  python tools/w1_window.py --rollback 1430    # 回滚到迁移前（需守护已停）
  python tools/w1_window.py --rollback 1445    # 回滚到"迁移后、结算前"
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

DB = ROOT / "data" / "quant_data.duckdb"
AUDIT = ROOT / "data" / "_audit_20261119.duckdb"
BACKUP_ROOT = ROOT / "data" / "backups"
RUNTIME = ROOT / "data" / "runtime"
VALIDATE_COPY = RUNTIME / "w1_validate.duckdb"
PYEXE = sys.executable

RESULTS: list[tuple[str, bool, str]] = []


def gate(name: str, ok: bool, note: str = "", halt: bool = True) -> None:
    RESULTS.append((name, ok, note))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name} {('— ' + note) if note else ''}")
    if not ok and halt:
        print("\n!! 硬 gate 未通过，已停止。回滚指引:")
        print("   bak_1430（迁移前）: python tools/w1_window.py --rollback 1430")
        print("   bak_1445（迁移后、结算前）: python tools/w1_window.py --rollback 1445")
        _final_matrix(partial=True)
        raise SystemExit(2)


# ---------------- 守护进程控制 ----------------

def _ps(cmd: str) -> str:
    r = subprocess.run(["powershell", "-NoProfile", "-Command", cmd],
                       capture_output=True, text=True, timeout=60,
                       encoding="utf-8", errors="replace",
                       env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    return r.stdout or ""


_PS_EXCLUDE = ("-and $_.Name -ne 'powershell.exe' -and $_.Name -ne 'pwsh.exe'"
               " -and $_.Name -ne 'conhost.exe' -and $_.ProcessId -ne $PID")


def _daemon_pids() -> list[int]:
    # 2026-11-22 修复两个致命细节：
    # 1) 必须同时匹配承载监控循环的 cmd 窗口 (cmd.exe /c start_daemon_24x7.bat)。
    #    只匹配 auto_sniper_daemon 时，bat 看门狗本身不会被杀，30s 后会把守护重新拉起。
    # 2) 必须排除 powershell 自身。查询命令的 CommandLine 里含有
    #    'auto_sniper_daemon|daemon_watchdog|start_daemon_24x7' 这段字面量，
    #    不排除的话每次都会把自己当成"残留 PID"，导致停守护永远不收敛
    #    （2026-11-21 残留 143684 与本次连续重试残留都是这个自匹配造成的）。
    out = _ps("Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match "
              "'auto_sniper_daemon|daemon_watchdog|start_daemon_24x7' " + _PS_EXCLUDE +
              " } | Select-Object -ExpandProperty ProcessId")
    return [int(x) for x in re.findall(r"\d+", out)]


def _find_lock_pid() -> list[int]:
    pids = []
    for p in [ROOT / "data" / "daemon.lock", RUNTIME / "daemon.lock"] + sorted((ROOT / "data").glob("*daemon*.lock")):
        if p.exists():
            try:
                blob = p.read_text(encoding="utf-8", errors="ignore")
                m = re.search(r'"pid"\s*:\s*(\d+)', blob) or re.search(r"(\d{3,})", blob)
                if m:
                    pids.append(int(m.group(1)))
            except Exception:
                pass
    return pids


# ---- 计划任务闸门（2026-11-22 新增）----
# 根因：QuantDaemon_Watchdog 每 10 分钟把守护拉回来，与"停守护"形成竞态，
# 2026-11-21 10:00 的 W1 实跑就是卡在第 1 步（残留 pid 143684）。
# 规则：凡是需要在无写者窗口内操作数据库的流程，必须先 Disable 计划任务，
# 收尾时无条件恢复（用 try/finally 保证异常路径也恢复）。

SCHED_TASKS = ("QuantDaemon_Watchdog", "QuantDaemon_AutoStart")


def _schtasks(args: list[str]) -> tuple[bool, str]:
    r = subprocess.run(["schtasks"] + args, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    return r.returncode == 0, (r.stdout or "") + (r.stderr or "")


def pause_scheduled_tasks() -> dict[str, bool]:
    """禁用自动拉起类计划任务，返回 {task: 原先是启用状态?}。"""
    prev: dict[str, bool] = {}
    for t in SCHED_TASKS:
        ok_q, out_q = _schtasks(["/Query", "/TN", t])
        if not ok_q:
            print(f"  [skip] 计划任务 {t} 不存在")
            continue
        prev[t] = "Ready" in out_q or "Running" in out_q or "就绪" in out_q
        ok, out = _schtasks(["/Change", "/TN", t, "/DISABLE"])
        print(f"  [{'paused' if ok else 'FAILED'}] 计划任务 {t}"
              + ("" if ok else f" — {out.strip()[:160]}"))
    return prev


def resume_scheduled_tasks(prev: dict[str, bool]) -> None:
    """恢复此前被禁用的计划任务（只恢复原本启用的，避免改变用户配置）。"""
    for t, was_enabled in prev.items():
        if not was_enabled:
            continue
        ok, out = _schtasks(["/Change", "/TN", t, "/ENABLE"])
        print(f"  [{'resumed' if ok else 'FAILED'}] 计划任务 {t}"
              + ("" if ok else f" — {out.strip()[:160]}"))


def _kill_tree_of_roots(pids: set[int]) -> None:
    """只对「根」pid 执行 taskkill /T：根 = 父进程不在同一集合内。
    关键：必须先连 bat 看门狗窗口一起杀。只杀 daemon 子进程的话，
    监控循环会在 30s 后把它重新拉起，停守护永远清不干净。"""
    if not pids:
        return
    listing = _ps("Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match "
                  "'auto_sniper_daemon|daemon_watchdog|start_daemon_24x7' " + _PS_EXCLUDE +
                  " } | ForEach-Object { \"$($_.ProcessId),$($_.ParentProcessId)\" }")
    parents: dict[int, int] = {}
    for ln in listing.splitlines():
        parts = re.findall(r"\d+", ln)
        if len(parts) >= 2:
            parents[int(parts[0])] = int(parts[1])
    roots = [pid for pid in pids if parents.get(pid) not in pids]
    for pid in (roots or sorted(pids)):
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True)


def stop_daemon() -> None:
    """停守护：先断自动拉起的源头，再杀进程树，最后校验无残留。"""
    print("  [0] 暂停自动拉起计划任务（防 10 分钟竞态）")
    prev = pause_scheduled_tasks()
    # 记到全局，供 main 的 finally 恢复
    globals()["_SCHED_PREV"] = prev

    pids = set(_daemon_pids()) | set(_find_lock_pid())
    print(f"  目标进程: {sorted(pids) or '无'}")
    _kill_tree_of_roots(pids)
    for _ in range(10):
        time.sleep(1.5)
        left = _daemon_pids()
        if not left:
            break
        print(f"  重试杀: {sorted(left)}")
        _kill_tree_of_roots(set(left))
    left = _daemon_pids()
    gate("停守护（daemon+watchdog+bat窗口 全清，计划任务已暂停）", not left,
         f"残留 {left}" if left else "")


def triple_gate() -> None:
    import duckdb
    try:
        con = duckdb.connect(str(DB))  # 读写模式直连 = 锁释放的确定性判据
        con.execute("SELECT 1")
        con.execute("CHECKPOINT")
        con.close()
        gate("三重门禁：读写连接/SELECT/CHECKPOINT/close 全链", True, "写锁确已释放")
    except Exception as e:  # noqa: BLE001
        gate("三重门禁：读写连接/SELECT/CHECKPOINT/close 全链", False,
             f"仍有写句柄或锁占用: {e}")


def restart_daemon() -> None:
    # 先恢复计划任务闸门再重启：否则看门狗处于 Disabled，守护只靠这一个窗口撑
    prev = globals().get("_SCHED_PREV")
    if prev:
        print("  [restore] 恢复自动拉起计划任务")
        resume_scheduled_tasks(prev)
        globals()["_SCHED_PREV"] = {}
    # 用 --unattended 重启：verify exit=3（仅数据滞后类 FAIL）自动放行并走 AUTO-HEAL，
    # 且不会落进 pause（手动启动遇 exit=3 会停在 pause，第 9 步将永远检测不到进程）。
    # 注意 argv 语义：--unattended 会强制 SKIP_VERIFY=0，即 verify 照跑，硬 FAIL(1/4) 仍阻断。
    subprocess.Popen(["cmd", "/c", "start", "", "start_daemon_24x7.bat", "--unattended"],
                     cwd=str(ROOT))
    ok = False
    for _ in range(30):
        time.sleep(3)
        if _daemon_pids() or _find_lock_pid():
            ok = True
            break
    gate("重启守护（90s 内进程存活）", ok, "" if ok else "未检测到 daemon/watchdog，请人工确认心跳")


# ---------------- 备份 / 迁移 / 复核 ----------------

def backup(tag: str) -> Path:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    dst = BACKUP_ROOT / f"w1_{stamp}_{tag}"
    dst.mkdir(parents=True, exist_ok=True)
    stem = DB.name
    for p in DB.parent.glob(stem + "*"):
        if p.name.startswith(stem):  # .duckdb / .wal / .shm 等同一数据库文件族
            shutil.copyfile(p, dst / p.name)
    import duckdb
    con = duckdb.connect(str(dst / stem), read_only=True)
    manifest = {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for t in ("signal_log", "paper_order", "paper_equity_daily")}
    con.close()
    (dst / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"  备份 → {dst}（文件族 {stem}*，manifest {manifest}）")
    return dst


def migrate_main() -> None:
    import verify_metric_fix_v2 as vm
    vm.migrate(str(DB), with_index=False)
    vm.migrate(str(DB), with_index=False)  # 幂等复核
    print("  迁移完成（v_trade + is_reject，不建索引；二次执行幂等）")


def verify_main(target: Path | str = DB) -> None:
    import duckdb
    con = duckdb.connect(str(target), read_only=True)
    dup = con.execute("SELECT COUNT(*) FROM (SELECT ts_code, log_date, pool, COUNT(*) c "
                      "FROM signal_log GROUP BY 1,2,3 HAVING c>1)").fetchone()[0]
    vt = con.execute("SELECT COUNT(*) FROM v_trade").fetchone()[0]
    live = con.execute("SELECT COUNT(DISTINCT ts_code || '|' || CAST(log_date AS VARCHAR)) "
                       "FROM signal_log").fetchone()[0]
    skip = con.execute("SELECT COUNT(*) FROM paper_order WHERE side='SKIP'").fetchone()[0]
    rej = con.execute("SELECT COUNT(*) FROM paper_order WHERE is_reject").fetchone()[0]
    mis = con.execute("SELECT COUNT(*) FROM paper_order WHERE is_reject AND side != 'SKIP'").fetchone()[0]
    con.close()
    gate("同池重复推送 = 0", dup == 0, f"dup={dup}")
    gate("v_trade == 实时 Trade 去重数", vt == live, f"v_trade={vt} vs 实时={live}")
    gate("is_reject == 实时 SKIP 数", rej == skip, f"{rej} vs {skip}")
    gate("非 SKIP 误标拒绝 = 0", mis == 0, f"mis={mis}")
    return vt, live


def replay_gate(copy_db: Path) -> None:
    print(f"  在迁移后副本上验证已知答案: {copy_db}")
    r = subprocess.run([PYEXE, "-B", str(ROOT / "tools" / "twr_replay.py"), "--db", str(copy_db)],
                       capture_output=True, text=True, cwd=str(ROOT), timeout=600,
                       encoding="utf-8", errors="replace",
                       env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    out = (r.stdout or "") + (r.stderr or "")
    checks = {}
    for tok in ("[验收1]", "[验收2]", "[验收2b]", "[验收3]"):
        line = next((ln for ln in out.splitlines() if ln.strip().startswith(tok)), "")
        ok = "PASS" in line
        checks[tok] = ok
        print("   " + (line or f"{tok} 无输出"))
    gate("已知答案逐位一致（11-18 r≈0 / 11-19 cum≈-3.8% / 11-16 r≈-3.44%·cum≈-3.93% / stale）",
         all(checks.values()), "")


def run_a7(target: Path, doc: Path) -> None:
    r = subprocess.run([PYEXE, "-B", str(ROOT / "tools" / "a7_mfe_mae_backfill.py"),
                        "--db", str(target), "--doc", str(doc)],
                       capture_output=True, text=True, cwd=str(ROOT), timeout=600,
                       encoding="utf-8", errors="replace",
                       env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    out = (r.stdout or "") + (r.stderr or "")
    print(out.strip("\n") and "\n".join("   " + ln for ln in out.splitlines()))
    gate("A7 回填：剩余空 mfe = 0", r.returncode == 0, f"exit={r.returncode}")


# ---------------- 两条主路径 ----------------

def run_live() -> None:
    print("== W1 实跑（v1.3）==")
    gate("预检：主库存在", DB.exists(), str(DB), halt=True)
    gate("预检：今日无人工改动承诺（你只需不干预，本脚本不会要求你按任何键）", True, "")
    print("[1] 停守护"); stop_daemon()
    print("[2] 三重门禁"); triple_gate()
    print("[3] bak_1430（迁移前）"); backup("bak1430")
    print("[4] 迁移（不建索引）"); migrate_main()
    print("[5] 主库复核"); verify_main()
    print("[6] bak_1445（结算前）"); backup("bak1445")
    print("[7] 已知答案验证（迁移后副本）")
    if VALIDATE_COPY.exists():
        VALIDATE_COPY.unlink()
    shutil.copyfile(DB, VALIDATE_COPY)
    replay_gate(VALIDATE_COPY)
    print("[8] A7 回填（写主库，无写者窗口内）")
    run_a7(DB, ROOT / "docs" / "A7_MFE_MAE_W1.md")
    print("[9] 重启守护"); restart_daemon()
    print("[10] C2 shadow：SKIPPED —— 影子评估工具尚未接线（W1 计划内明示偏离，转 W3 落地，生产 yaml 保持 -1.2 不动）")
    gate("C2 shadow 接线", False, "工具未建 → 延期 W3（明示偏离，非故障）", halt=False)
    _final_matrix()
    print("\n15:05 首测清单（脚本只能打印，需你 2 分钟目检）:")
    for ln in ("  1. heartbeat 文件 mtime 在刷新（data/runtime/*.jsonl）",
               "  2. 15:05 后 paper_equity_daily 出现今日行，且 daily_pnl_pct 与 twr_replay 的 r_t 一致",
               "  3. 微信通道收到一条测试推送（如有）"):
        print(ln)


def run_dry() -> None:
    print("== W1 演练（只碰审计副本，不碰守护/主库）==")
    gate("预检：审计副本存在", AUDIT.exists(), str(AUDIT))
    if VALIDATE_COPY.exists():
        VALIDATE_COPY.unlink()
    shutil.copyfile(AUDIT, VALIDATE_COPY)
    import verify_metric_fix_v2 as vm
    vm.migrate(str(VALIDATE_COPY), with_index=False)
    verify_main(VALIDATE_COPY)
    replay_gate(VALIDATE_COPY)
    run_a7(VALIDATE_COPY, ROOT / "docs" / "_w1_dryrun_A7.md")
    _final_matrix()
    print(f"\n演练产物: {VALIDATE_COPY} 与 docs/_w1_dryrun_A7.md（可留作对照，不影响主库）")


def rollback(tag: str) -> int:
    print(f"== 回滚 {tag} ==")
    stop_daemon()
    cand = sorted(BACKUP_ROOT.glob(f"w1_*_{tag}"))
    if not cand:
        raise SystemExit(f"找不到备份目录 {BACKUP_ROOT}/w1_*_{tag}")
    src = cand[-1]
    stem = DB.name
    for p in src.glob(stem + "*"):
        shutil.copyfile(p, DB.parent / p.name)
    print(f"已恢复 {src} → {DB.parent}；请人工确认后重启守护: start_daemon_24x7.bat")
    # 回滚后计划任务必须恢复，否则自动自愈永久失效
    prev = globals().get("_SCHED_PREV") or {}
    if prev:
        print("  [restore] 恢复自动拉起计划任务")
        resume_scheduled_tasks(prev)
        globals()["_SCHED_PREV"] = {}
    return 0


def _final_matrix(partial: bool = False) -> None:
    print("\n== 验收页 ==")
    for name, ok, note in RESULTS:
        print(f" {'PASS' if ok else 'FAIL'}  {name}" + (f"  [{note}]" if note else ""))
    if not partial:
        n_fail = sum(1 for name, ok, _ in RESULTS if not ok and "shadow" not in name)
        print(f"\n结论: {'全 PASS — W1 完成' if n_fail == 0 else f'{n_fail} 项 FAIL — 见上方回滚指引'}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--rollback", default="")
    a = ap.parse_args()

    globals()["_SCHED_PREV"] = {}
    try:
        if a.rollback:
            return rollback(a.rollback)
        return run_dry() if a.dry_run else run_live()
    finally:
        # 兜底：任何异常/中途退出路径都必须把计划任务恢复，否则守护永久停止自愈
        prev = globals().get("_SCHED_PREV") or {}
        if prev:
            print("\n[finally] 恢复自动拉起计划任务（异常退出兜底）")
            resume_scheduled_tasks(prev)
            globals()["_SCHED_PREV"] = {}


if __name__ == "__main__":
    sys.exit(main())
