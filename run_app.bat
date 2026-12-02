@echo off
chcp 65001 > nul
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8

echo ============================================================
echo  경력직 채용공고 검색 대시보드 (Streamlit) 실행 중...
echo ============================================================

where python > nul 2>&1
if %errorlevel%==0 (
    python -m streamlit run app.py
) else (
    py -m streamlit run app.py
)

if errorlevel 1 (
    echo.
    echo [오류] Streamlit 실행에 실패했습니다. Python 환경 및 패키지 설치를 확인하세요.
    pause
)
