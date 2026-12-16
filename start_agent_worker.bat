@echo off
REM ============================================================================
REM Start the agent research worker (ADR-20/22). Runs ALONGSIDE the daemon.
REM ASCII-only on purpose: this .bat is parsed in the system code page.
REM ============================================================================
setlocal EnableExtensions
chcp 65001 > nul 2>&1
cd /d "%~dp0"

set "PY_EXE=%~dp0_pyenv\venv\Scripts\python.exe"
if not exist "%PY_EXE%" set "PY_EXE=py"
where py > nul 2>&1 || set "PY_EXE=python"
"%PY_EXE%" -c "import sys" >nul 2>&1 || set "PY_EXE=python"

set "PYTHONIOENCODING=utf-8"
set "PYTHONUTF8=1"

REM Agent LLM: local vibe (OpenAI-compatible). One role = one dedicated model
REM (single-threaded constraint: never share one model across roles).
set "AGENT_LLM_BASE_URL=http://127.0.0.1:9182/v1"
set "AGENT_LLM_API_KEY=local"
set "AGENT_LLM_MODEL_REVIEW=glm-5.2-high"
set "AGENT_LLM_MODEL_POSTMORTEM=kimi-k3-high"
set "AGENT_LLM_MODEL_EXTRACT=deepseek-v4.1-flash"
set "AGENT_LLM_MODEL_DEFAULT=claude-haiku-5-5"

REM Multi-model consensus panel (3 top models -> >=2 small-position buy -> simulate buy).
REM Default OFF in code; switch on here so worker auto-runs when this script is used.
set "MODEL_PANEL_ENABLED=1"

echo [AGENT] Starting worker loop (news/cards/review/quiz). Ctrl+C to stop.
echo [AGENT] Read-only research layer; daemon is untouched.
"%PY_EXE%" "%~dp0agent_worker.py"

echo [AGENT] Worker exited.
pause
endlocal
exit /b 0
