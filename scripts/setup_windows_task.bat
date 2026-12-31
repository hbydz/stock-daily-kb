@echo off
setlocal
set "PROJ=%~dp0.."
set "STARTUP=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup"
set "LAUNCHER=%PROJ%\scripts\launch_daily.bat"

if not exist "%STARTUP%" mkdir "%STARTUP%"
> "%STARTUP%\StockDailyKB.bat" echo @echo off
>> "%STARTUP%\StockDailyKB.bat" echo setlocal
>> "%STARTUP%\StockDailyKB.bat" echo set "PROJ=%PROJ%"
>> "%STARTUP%\StockDailyKB.bat" echo set "PY=%%PROJ%%\.venv\Scripts\python.exe"
>> "%STARTUP%\StockDailyKB.bat" echo if not exist "%%PY%%" set "PY=python"
>> "%STARTUP%\StockDailyKB.bat" echo "%%PY%%" "%%PROJ%%\src\run_daily.py" --once-per-day
>> "%STARTUP%\StockDailyKB.bat" echo if errorlevel 1 ^(
>> "%STARTUP%\StockDailyKB.bat" echo   echo [%%date%% %%time%%] run failed ^>^> "%%PROJ%%\logs\startup.log"
>> "%STARTUP%\StockDailyKB.bat" echo ^) else ^(
>> "%STARTUP%\StockDailyKB.bat" echo   echo [%%date%% %%time%%] run ok ^>^> "%%PROJ%%\logs\startup.log"
>> "%STARTUP%\StockDailyKB.bat" echo ^)
>> "%STARTUP%\StockDailyKB.bat" echo endlocal
echo [OK] Startup entry installed (absolute path): %STARTUP%\StockDailyKB.bat

schtasks /Create /TN "StockDailyKB" /TR "\"%LAUNCHER%\"" /SC DAILY /ST 16:35 /F >nul
if errorlevel 1 (
  echo [WARN] Daily task creation failed; run this script as Administrator.
) else (
  echo [OK] Daily task created: StockDailyKB at 16:35
)
echo Note: both triggers share a once-per-day guard in data\last_run_date.txt.
endlocal
