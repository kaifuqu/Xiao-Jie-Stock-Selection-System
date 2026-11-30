@echo off
REM start_daemon_24x7.bat - ASCII REM only for cmd.exe compatibility on Chinese Windows.
REM 7x24 daemon watchdog. No >> or > redirect to data\runtime logs - Python RotatingFileHandler needs exclusive rename.
setlocal EnableExtensions
cd /d "%~dp0"

chcp 65001 >nul 2>&1

if not exist "data\runtime" mkdir "data\runtime"
if not exist "data\runtime\state" mkdir "data\runtime\state"

REM [V29 go-live fix 2026-10-15] Interpreter priority: project venv -> py -> python.
REM Root cause: on this machine the "py" launcher resolves to
REM D:\xiaojie\_pyenv\py312\python.exe (the bare base interpreter that only exists
REM to create the venv; it has NO site-packages). Running verify_system.py with it
REM produced 37 FAILs / "No module named 'duckdb'", and the watchdog only saw a
REM non-zero exit code with no readable cause.
REM Fix: prefer the project venv interpreter, fall back to the original py/python
REM logic. Watchdog behaviour is otherwise unchanged.
set "PY_EXE=%~dp0_pyenv\venv\Scripts\python.exe"
if exist "%PY_EXE%" goto PY_EXE_READY
set "PY_EXE=py"
where py >nul 2>&1 || set "PY_EXE=python"
REM probe: broken py launcher (e.g. stale pyenv target) - fall back to python
"%PY_EXE%" -c "import sys" >nul 2>&1 || set "PY_EXE=python"
:PY_EXE_READY

"%PY_EXE%" -c "import sys" 2>nul
if errorlevel 1 goto :NO_PY

REM ---------------------------------------------------------------------------
REM V26.88+ 10-14: Strict mutual exclusion with UI (start_server.bat).
REM ---------------------------------------------------------------------------
REM DuckDB single-writer rule: this daemon will refuse to start if UI is
REM detected to be live (or recently crashed). Pass --force to bypass when
REM you are confident UI is dead.
set "ORCH_FORCE=0"
if /i "%1"=="--force" set "ORCH_FORCE=1"
if /i "%2"=="--force" set "ORCH_FORCE=1"

REM [2026-11-17] One-off safety valve: --skip-verify for a CONTROLLED recovery start.
REM Use ONLY when verify [FAIL] items are known-recoverable DATA LAG (e.g. the machine
REM was off during one evening, so the 19:45/19:55/20:05 chain never ran and the
REM pipeline markers are stale). Tonight's evening chain re-runs and heals the state;
REM next morning verify passes again. This flag never weakens any runtime gate.
REM Parsed after UNATTENDED below: unattended (external watchdog) launches NEVER skip.
set "SKIP_VERIFY=0"
if /i "%1"=="--skip-verify" set "SKIP_VERIFY=1"
if /i "%2"=="--skip-verify" set "SKIP_VERIFY=1"
if /i "%3"=="--skip-verify" set "SKIP_VERIFY=1"

REM [P0 fix 2026-11-13] Unattended launches must never sit on 'pause'.
REM The external watchdog re-launches this bat every ~20 min while the daemon is down.
REM If verify_system.py keeps failing, an interactive 'pause' would leave one dead
REM window per retry, piling up forever. Pass --unattended to get log-and-exit instead.
set "UNATTENDED=0"
if /i "%1"=="--unattended" set "UNATTENDED=1"
if /i "%2"=="--unattended" set "UNATTENDED=1"
if /i "%3"=="--unattended" set "UNATTENDED=1"

REM [2026-11-17] --skip-verify never applies to unattended (watchdog/autostart) launches.
REM [2026-11-19] Exception: verify exit=3 (= ONLY data-lag FAILs) IS auto-allowed for unattended
REM self-heal (see verify block below); the explicit --skip-verify flag stays manual-only.
if "%UNATTENDED%"=="1" set "SKIP_VERIFY=0"

REM [2026-11-15] User Ctrl+C stop flag: auto_sniper_daemon.py writes
REM data\runtime\state\user_manual_stop.json when the user presses Ctrl+C.
REM Machine-side starts (--unattended: external watchdog / logon autostart) MUST
REM respect it - the user asked: once Ctrl+C-ed, do NOT come back automatically.
REM A manual run (double-click, no --unattended) is explicit go-live intent: clear it.
set "USER_STOP_FLAG=%~dp0data\runtime\state\user_manual_stop.json"
if exist "%USER_STOP_FLAG%" (
    if "%UNATTENDED%"=="1" (
        echo [SKIP] User Ctrl+C stop flag found - not restarting. Start manually to resume.
        exit /b 0
    )
    echo [INFO] Clearing previous user Ctrl+C stop flag - manual start = go-live intent.
    del /q "%USER_STOP_FLAG%" >nul 2>&1
)

REM [2026-11-19] verify exit contract: 0=all pass / 1=hard FAIL / 3=ONLY data-lag FAILs /
REM 4=dependency DLL locked by another process (early abort, no cascade). Self-heal rule:
REM exit=3 is auto-allowed ONLY for --unattended launches (evening chain heals markers);
REM exit=1/4 always block; manual launches still need explicit --skip-verify for exit=3.
set "VERIFY_EC=0"
if "%SKIP_VERIFY%"=="1" (
    echo [WARN] --skip-verify: SKIPPING verify_system.py gate for this manual start.
    echo [WARN] Only sane when FAIL items are recoverable DATA LAG; the 19:45/19:55/20:05
    echo [WARN] evening chain will heal the pipeline markers tonight. Do not use this daily.
    goto :VERIFY_OK
)
echo [CHECK] verify_system.py - once before starting ...
"%PY_EXE%" "%~dp0verify_system.py"
set "VERIFY_EC=%errorlevel%"
if "%VERIFY_EC%"=="0" goto :VERIFY_OK
REM [MANUAL MODE] verify exit=3 = ONLY data-lag class FAILs. A manual start is
REM explicit go-live intent, so allow it (the 19:45/19:55/20:05 evening chain
REM re-syncs data and clears those markers). Hard fails (1/4) still block.
if "%VERIFY_EC%"=="3" goto :VERIFY_DATALAG_HEAL
goto :VERIFY_FAIL

:VERIFY_DATALAG_HEAL
echo [AUTO-HEAL] verify exit=3: ONLY data-lag class FAILs (freshness / pipeline markers / valuation).
echo [AUTO-HEAL] Manual start allowed; evening chain 19:45/19:55/20:05 heals the markers tonight.
echo [AUTO-HEAL] Hard fails remain blocking - this exception never covers exit=1/4.

:VERIFY_OK

echo [ORCH] Checking if UI (run_lab.py / ui/app.py) is currently running...
"%PY_EXE%" -c "from core.process_orchestrator import main_check, UI_LOCK_FILE; raise SystemExit(main_check(UI_LOCK_FILE, 'daemon', 'UI', force=bool(int('%ORCH_FORCE%'))))"
set "ORCH_EC=%errorlevel%"

if "%ORCH_EC%"=="1" goto :UI_ACTIVE
if "%ORCH_EC%"=="2" echo [ORCH] Stale UI sentinel was cleaned.
if "%ORCH_EC%"=="3" echo [WARN] --force: will start daemon even if UI appears active. Expect DuckDB lock collisions.

set "XIAOJIE_EMBED_UI_SCAN_WORKER=0"
set "PYTHONUNBUFFERED=1"

REM [V26.88+ 10-01] Win11 Smart App Control blocks pyarrow._compute.pyd (WinError 4551);
REM the shim in core/_pyarrow_compat.py is what lets the daemon boot. See that file for the
REM root-cause and the long-term fix (disable SAC or add pyarrow DLL to WDAC allow-list).
set "XIAOJIE_DISABLE_PYARROW=1"

echo.
echo [WATCHDOG] Rotating log: data\runtime\sniper.log - see core\log_config.py
echo [WARN] One daemon only. Do not run start_server.bat or second copy on same DB.
echo [STOP] Press Ctrl+C to stop this window.
echo.

:LOOP
REM NOTE: never put a bare ">" in an echo line - cmd treats it as a redirect and
REM truncates the target file (on 2026-11-27 this line wiped auto_sniper_daemon.py
REM down to 22 bytes). Use "to" or a caret-escaped text instead.
echo [START] supervisor launches auto_sniper_daemon.py
echo [MODE] Unexpected exit = auto-restart. Ctrl+C = manual stop, NO restart.
echo.

REM [MANUAL MODE 2026-11-27] Restart policy now lives in tools/manual_supervisor.py:
REM   * daemon exits because of a crash / kill / daily planned restart -> restart it
REM   * Ctrl+C (daemon or supervisor receives it) -> write user_manual_stop.json -> stop
REM   * exit code 2 = another instance owns the DB lock -> stop, no restart loop
REM   * too many rapid failures -> give up instead of spinning forever
"%PY_EXE%" -u "%~dp0tools\manual_supervisor.py"
set "SUPERVISOR_EC=%errorlevel%"

echo.
if "%SUPERVISOR_EC%"=="0" (
    echo [STOP] Manual stop ^(Ctrl+C^) or clean finish. Not restarting.
    echo [STOP] Double-click this file again when you want it running.
) else if "%SUPERVISOR_EC%"=="2" (
    echo [SKIP] Another daemon instance already owns the database lock.
) else if "%SUPERVISOR_EC%"=="3" (
    echo [ABORT] Supervisor gave up after repeated rapid failures.
    echo [ABORT] Check data\runtime\sniper.log, fix the cause, then start again.
) else (
    echo Supervisor exited with code %SUPERVISOR_EC%.
)
echo Log: data\runtime\sniper.log   ^|   Supervisor log: data\runtime\supervisor.log
echo.
pause
exit /b %SUPERVISOR_EC%

:ALREADY_RUNNING
echo.
echo [SKIP] Another auto_sniper_daemon instance is already running (exit code 2).
echo [SKIP] Only one instance may hold the database lock. This window exits.
exit /b 0

:UI_ACTIVE
echo.
echo [ABORT] UI session is still active. Daemon cannot start in single-writer mode.
echo [ABORT] Please close the Streamlit window first - press Ctrl+C there, then re-run start_daemon_24x7.bat.
echo [ABORT] If UI is truly dead but sentinel stuck, retry with:  start_daemon_24x7.bat --force
if not "%UNATTENDED%"=="1" pause
exit /b 1

:NO_PY
echo [ERROR] Python not found. Install Python 3 and add py or python to PATH.
echo Then: py -m pip install -r requirements.txt -r requirements-daemon.txt
if not "%UNATTENDED%"=="1" pause
exit /b 1

:VERIFY_FAIL
if "%VERIFY_EC%"=="3" (
    echo [ERROR] verify failed (exit=3): all FAILs are DATA-LAG class - manual start needs explicit opt-in:
    echo [ERROR]   start_daemon_24x7.bat --skip-verify
) else if "%VERIFY_EC%"=="4" (
    echo [ERROR] verify aborted (exit=4): a dependency DLL is locked by another process (sharing violation).
    echo [ERROR] Close antivirus scans / stray python processes, then re-run this bat.
) else (
    echo [ERROR] verify_system.py failed (exit=%VERIFY_EC%). Fix errors above, then run this bat again.
)
if not "%UNATTENDED%"=="1" pause
exit /b 1
