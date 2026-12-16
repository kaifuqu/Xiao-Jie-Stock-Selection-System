@echo off
REM ============================================================================
REM Start the read-only live panel (daemon keeps running, no lock conflict).
REM ASCII-only on purpose: this .bat is parsed in the system code page.
REM ============================================================================
setlocal EnableExtensions
chcp 65001 > nul 2>&1
cd /d "%~dp0.."

REM Prefer the project venv, but it may lack fastapi/uvicorn; fall back to any
REM python that can import both.
set "PY_EXE="
for %%P in ("%~dp0..\_pyenv\venv\Scripts\python.exe" "py" "python") do (
    if not defined PY_EXE (
        %%~P -c "import fastapi, uvicorn" >nul 2>&1 && set "PY_EXE=%%~P"
    )
)
if not defined PY_EXE (
    echo [ERROR] No Python with fastapi+uvicorn found.
    echo         pip install fastapi uvicorn
    pause
    exit /b 1
)

set "PYTHONIOENCODING=utf-8"
set "PYTHONUTF8=1"
REM Snapshot rebuild cadence in seconds. 180 = one VSS full copy per 3 min
REM (each copy is ~245 MB of disk I/O; 60s would push ~14 GB/hour).
set "LIVE_PANEL_REFRESH_SEC=180"

echo [PANEL] Starting live panel on http://127.0.0.1:8787  (Ctrl+C to stop)
echo [PANEL] Reading a VSS snapshot copy of DuckDB; daemon is untouched.
"%PY_EXE%" "%~dp0server.py" --host 127.0.0.1 --port 8787

echo [PANEL] Panel exited.
pause
endlocal
exit /b 0
