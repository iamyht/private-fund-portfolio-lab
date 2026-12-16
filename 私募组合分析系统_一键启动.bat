@echo off
setlocal EnableExtensions
title Private Fund Portfolio System

set "PYTHON=C:\Python315\python.exe"
set "PYTHONW=C:\Python315\pythonw.exe"
set "URL=http://127.0.0.1:8766"
set "ROOT="

for /d %%D in ("D:\mysw\*") do (
  if exist "%%D\portfolio_system\server.py" set "ROOT=%%D"
)

if not defined ROOT (
  echo [ERROR] Project directory was not found under D:\mysw.
  pause
  exit /b 1
)

if not exist "%PYTHON%" (
  echo [ERROR] Python was not found: %PYTHON%
  pause
  exit /b 1
)

if not exist "%PYTHONW%" (
  echo [ERROR] pythonw was not found: %PYTHONW%
  pause
  exit /b 1
)

cd /d "%ROOT%"
set "DB=%ROOT%\data\portfolio_system\private_fund_analysis.db"

echo Checking local service...
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$ProgressPreference='SilentlyContinue'; try { $r=Invoke-RestMethod -TimeoutSec 2 -Uri '%URL%/api/health'; if ($r.app_version -eq '2.0.0-dev.5') { exit 0 }; exit 2 } catch {}; exit 1"
if errorlevel 2 goto stop_stale_service
if not errorlevel 1 goto open_browser
goto check_database

:stop_stale_service
echo Old local service detected. Restarting with V1.4...
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$connections=Get-NetTCPConnection -LocalPort 8766 -State Listen -ErrorAction SilentlyContinue; $connections | ForEach-Object { Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue }"
timeout /t 1 /nobreak >nul

:check_database
if exist "%DB%" goto start_service

echo Unified database not found. Building it for the first time...
"%PYTHON%" -m portfolio_system.integrate --build
if errorlevel 1 (
  echo [ERROR] Database build failed.
  pause
  exit /b 1
)

echo Computing product and portfolio metrics...
"%PYTHON%" -m portfolio_system.analytics compute
if errorlevel 1 (
  echo [ERROR] Metric computation failed.
  pause
  exit /b 1
)

:start_service
echo Starting the private-fund portfolio system...
start "" "%PYTHONW%" -m portfolio_system.server --host 127.0.0.1 --port 8766

set /a WAIT_COUNT=0
:wait_for_service
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$ProgressPreference='SilentlyContinue'; try { $r=Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 -Uri '%URL%/api/health'; if ($r.StatusCode -eq 200) { exit 0 } } catch {}; exit 1"
if not errorlevel 1 goto open_browser

set /a WAIT_COUNT+=1
if %WAIT_COUNT% GEQ 30 (
  echo [ERROR] Service startup timed out.
  echo Check whether port 8766 is already in use.
  pause
  exit /b 1
)

timeout /t 1 /nobreak >nul
goto wait_for_service

:open_browser
echo Service is ready. Opening the browser...
start "" "%URL%"
exit /b 0
