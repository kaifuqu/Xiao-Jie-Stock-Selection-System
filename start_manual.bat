@echo off
REM ===========================================================================
REM start_manual.bat - MANUAL-ONLY launcher for the Xiaojie stock screener.
REM ---------------------------------------------------------------------------
REM This project runs in MANUAL mode:
REM   * no logon autostart task
REM   * no external watchdog task
REM   * no Windows service
REM
REM The daemon runs ONLY while this console window is open.
REM Press Ctrl+C (or close the window) to stop it. Nothing restarts it for you.
REM
REM Usage:
REM   double-click this file        -> run pre-flight checks, then start daemon
REM   start_manual.bat --check      -> run pre-flight checks only, do NOT start
REM
REM Keep this file ASCII-only: cmd.exe parses .bat as CP936 on Chinese Windows
REM before chcp has a chance to run, so CJK comment text would be garbled.
REM ===========================================================================
setlocal EnableExtensions
cd /d "%~dp0"
chcp 65001 >nul 2>&1
title Xiaojie Stock Screener - Manual Mode

set "CHECK_ONLY=0"
if /i "%1"=="--check" set "CHECK_ONLY=1"

if not exist "data\runtime" mkdir "data\runtime"
if not exist "data\runtime\state" mkdir "data\runtime\state"

REM ---------------------------------------------------------------------------
REM Step 1: resolve interpreter (project venv first, same order as the 24x7 bat)
REM ---------------------------------------------------------------------------
set "PY_EXE=%~dp0_pyenv\venv\Scripts\python.exe"
if exist "%PY_EXE%" goto :HAVE_PY
set "PY_EXE=py"
where py >nul 2>&1
if errorlevel 1 set "PY_EXE=python"
:HAVE_PY
"%PY_EXE%" -c "import sys" >nul 2>&1
if errorlevel 1 goto :NO_PY

REM ---------------------------------------------------------------------------
REM Step 2: refuse to start if the Streamlit UI holds the DuckDB file.
REM DuckDB is single-writer: UI and daemon must never run at the same time.
REM All comparisons are exact (string form) because "if errorlevel N" in
REM cmd.exe means "exit code >= N", which would misclassify these codes.
REM ---------------------------------------------------------------------------
echo [1/3] Checking whether the web UI is running ...
"%PY_EXE%" -c "from core.process_orchestrator import main_check, UI_LOCK_FILE; raise SystemExit(main_check(UI_LOCK_FILE, 'daemon', 'UI', force=False))"
set "ORCH_EC=%errorlevel%"

if "%ORCH_EC%"=="0" goto :ORCH_OK
if "%ORCH_EC%"=="1" goto :UI_ACTIVE
if "%ORCH_EC%"=="2" goto :ORCH_STALE
if "%ORCH_EC%"=="3" goto :ORCH_FORCED
goto :ORCH_UNKNOWN

:ORCH_STALE
echo [OK] Cleaned a stale UI sentinel (the UI did not close cleanly last time).
goto :ORCH_OK

:ORCH_FORCED
echo [WARN] UI lock check reported a forced override; continuing.

:ORCH_OK
echo [OK] No web UI is running.

REM ---------------------------------------------------------------------------
REM Step 3: health check.
REM   0 = all pass              -> start
REM   3 = ONLY data-lag fails   -> start anyway (evening chain heals it tonight)
REM   1 / 4 / anything else     -> block (real problem, must be fixed first)
REM ---------------------------------------------------------------------------
echo.
echo [2/3] Running verify_system.py (health gate) ...
"%PY_EXE%" "%~dp0verify_system.py"
set "VERIFY_EC=%errorlevel%"

if "%VERIFY_EC%"=="0" goto :VERIFY_OK
if "%VERIFY_EC%"=="3" goto :VERIFY_DATALAG
goto :VERIFY_FAIL

:VERIFY_DATALAG
echo.
echo [WARN] Health gate exit=3: only DATA-LAG issues remain
echo [WARN] (stale quotes / pipeline markers / index valuation).
echo [WARN] Starting anyway. Tonight 19:45 / 19:55 / 20:05 the evening chain
echo [WARN] re-syncs data and clears these markers automatically.
goto :VERIFY_OK

:VERIFY_OK
if "%CHECK_ONLY%"=="1" goto :CHECK_DONE

REM ---------------------------------------------------------------------------
REM Step 4: run the daemon under the manual supervisor, in THIS window.
REM Restart policy (see tools/manual_supervisor.py):
REM   * crash / kill / daily planned restart -> auto-restart with backoff
REM   * Ctrl+C -> manual stop, writes user_manual_stop.json, NO restart
REM ---------------------------------------------------------------------------
echo.
echo [3/3] Starting daemon under supervisor. Leave this window open.
echo       Ctrl+C = manual stop (will NOT auto-restart).
echo       Unexpected crash = auto-restart.
echo       Log: data\runtime\sniper.log
echo.
set "PYTHONUNBUFFERED=1"
set "PYTHONIOENCODING=utf-8"
set "XIAOJIE_EMBED_UI_SCAN_WORKER=0"
set "XIAOJIE_DISABLE_PYARROW=1"

"%PY_EXE%" -u "%~dp0tools\manual_supervisor.py"
set "SUPERVISOR_EC=%errorlevel%"

if "%SUPERVISOR_EC%"=="2" goto :ALREADY_RUNNING

echo.
if "%SUPERVISOR_EC%"=="0" (
    echo [STOP] Manual stop ^(Ctrl+C^) or clean finish. Not restarting.
) else if "%SUPERVISOR_EC%"=="3" (
    echo [ABORT] Supervisor gave up after repeated rapid failures.
) else (
    echo Supervisor exited with code %SUPERVISOR_EC%.
)
echo Log: data\runtime\sniper.log   ^|   Supervisor log: data\runtime\supervisor.log
echo Double-click this file again when you want it running.
echo.
pause
exit /b %SUPERVISOR_EC%

:CHECK_DONE
echo.
echo [OK] Pre-flight checks passed. Nothing was started (--check mode).
echo [OK] Double-click start_manual.bat to actually run the daemon.
echo.
pause
exit /b 0

:ALREADY_RUNNING
echo.
echo [STOP] Another daemon instance is already running (exit code 2).
echo [STOP] Only one instance may hold the database lock.
echo [STOP] Close the other daemon window first, then run this file again.
echo.
pause
exit /b 2

:UI_ACTIVE
echo.
echo [ABORT] The web UI is still running and holds the database file.
echo [ABORT] Close the Streamlit window / stop run_lab.py, then try again.
echo.
pause
exit /b 1

:ORCH_UNKNOWN
echo.
echo [ERROR] Unexpected exit code from the UI lock check: %ORCH_EC%
echo [ERROR] Inspect core/process_orchestrator.py, then try again.
echo.
pause
exit /b 1

:VERIFY_FAIL
echo.
if "%VERIFY_EC%"=="4" (
    echo [ERROR] Health check aborted: a dependency DLL is locked by another process.
    echo [ERROR] Close antivirus scans / stray python processes, then try again.
) else (
    echo [ERROR] Health check failed with exit=%VERIFY_EC% (not a data-lag issue).
    echo [ERROR] Fix the [FAIL] items printed above, then try again.
)
echo.
pause
exit /b 1

:NO_PY
echo.
echo [ERROR] Python not found.
echo [ERROR] Expected: D:\xiaojie\_pyenv\venv\Scripts\python.exe
echo.
pause
exit /b 1
