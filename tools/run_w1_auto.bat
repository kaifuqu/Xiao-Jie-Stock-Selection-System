@echo off
rem W1 window autorun wrapper - 2026-11-21 Saturday 10:00 (registered via Task Scheduler)
rem Runs v1.3 orchestrator unattended; on gate failure restarts daemon for weekend safety.
setlocal
set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1
cd /d D:\xiaojie
if not exist logs mkdir logs
set LOG=logs\w1_auto_20261121.log
echo [%date% %time%] ==== W1 autorun start ==== >> "%LOG%"
D:\xiaojie\_pyenv\venv\Scripts\python.exe -B tools\w1_window.py >> "%LOG%" 2>&1
set RC=%ERRORLEVEL%
echo [%date% %time%] ==== W1 exit=%RC% ==== >> "%LOG%"
if not "%RC%"=="0" (
  echo [%date% %time%] W1 FAILED at a gate. Auto-restarting daemon for weekend safety. >> "%LOG%"
  echo [%date% %time%] DB untouched-or-migrated per log above; NO rollback auto-applied (manual decision required). >> "%LOG%"
  cmd /c start "" start_daemon_24x7.bat
  echo [%date% %time%] daemon restart issued, verify heartbeat within 5 min. >> "%LOG%"
) else (
  echo [%date% %time%] W1 ALL PASS. Daemon restarted by orchestrator. >> "%LOG%"
)
echo [%date% %time%] ==== W1 autorun end ==== >> "%LOG%"
exit /b %RC%
