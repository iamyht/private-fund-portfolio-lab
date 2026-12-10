@echo off
rem Reproducible launcher for crawl_loop.py.
rem All content is ASCII; the working directory is resolved via %~dp0.
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo [ERROR] .venv\Scripts\python.exe not found
  pause
  exit /b 1
)
echo Starting crawl_loop.py -- press Ctrl+C to stop
.venv\Scripts\python.exe -u crawl_loop.py
echo.
echo crawl_loop.py exited with code %errorlevel%
pause
