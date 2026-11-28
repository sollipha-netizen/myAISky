@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not defined KMA_SERVICE_KEY (
    echo [경고] KMA_SERVICE_KEY 환경변수가 없습니다. 기상청 데이터 조회가 실패합니다.
    echo        PowerShell: $env:KMA_SERVICE_KEY="^<인증키^>"
    echo.
)

python -m uvicorn backend.main:app --reload
pause
