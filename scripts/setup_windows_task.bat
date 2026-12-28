@echo off
setlocal
set "PROJ=%~dp0.."
set "STARTUP=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup"
set "LAUNCHER=%PROJ%\scripts\launch_daily.bat"

if not exist "%STARTUP%" mkdir "%STARTUP%"
copy /Y "%LAUNCHER%" "%STARTUP%\StockDailyKB.bat" >nul
echo [OK] Startup entry installed: %STARTUP%\StockDailyKB.bat

schtasks /Create /TN "StockDailyKB" /TR "\"%LAUNCHER%\"" /SC DAILY /ST 16:35 /F >nul
if errorlevel 1 (
  echo [WARN] Daily task creation failed; run this script as Administrator.
) else (
  echo [OK] Daily task created: StockDailyKB at 16:35
)
echo Note: both triggers share a once-per-day guard in data\last_run_date.txt.
endlocal
