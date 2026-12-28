@echo off
setlocal
set "PROJ=%~dp0.."
set "PY=%PROJ%\.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
if "%~1"=="--force" (
  "%PY%" "%PROJ%\src\run_daily.py" --force
) else (
  "%PY%" "%PROJ%\src\run_daily.py" --once-per-day
)
if errorlevel 1 (
  echo [%date% %time%] run failed >> "%PROJ%\logs\startup.log"
) else (
  echo [%date% %time%] run ok >> "%PROJ%\logs\startup.log"
)
endlocal
