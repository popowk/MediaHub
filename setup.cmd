@echo off
cd /d "%~dp0"
where py >nul 2>&1
if errorlevel 1 (
  python launch.py --tray %*
) else (
  py -3 launch.py --tray %*
)
if errorlevel 1 (
  echo Startup failed. See the error above.
  pause
  exit /b 1
)
