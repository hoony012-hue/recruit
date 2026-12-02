@echo off
chcp 65001 > nul
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8

if not exist "logs" mkdir "logs"

echo ============================================================================ >> "logs\scheduler.log"
echo [%date% %time%] 무인 자동 수집 시작 (run_crawl.bat) >> "logs\scheduler.log"
echo ============================================================================ >> "logs\scheduler.log"

where python > nul 2>&1
if %errorlevel%==0 (
    python -u main.py >> "logs\scheduler.log" 2>&1
) else (
    py -u main.py >> "logs\scheduler.log" 2>&1
)

set EXIT_CODE=%errorlevel%
echo [%date% %time%] 무인 자동 수집 종료 (ExitCode=%EXIT_CODE%) >> "logs\scheduler.log"
echo. >> "logs\scheduler.log"
exit /b %EXIT_CODE%
