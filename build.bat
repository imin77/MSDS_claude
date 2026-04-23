@echo off
:: ============================================================
:: MSDS PDF Downloader – Windows Build Script
:: Requirements: Python 3.9+ with pip accessible in PATH
:: ============================================================

setlocal

set SCRIPT_DIR=%~dp0
cd /d "%SCRIPT_DIR%"

echo [1/3] 의존성 설치 중...
pip install -r requirements.txt
if errorlevel 1 (
    echo 오류: 의존성 설치에 실패했습니다.
    pause
    exit /b 1
)

echo [2/3] 실행 파일 빌드 중...
pyinstaller msds_downloader.spec --noconfirm
if errorlevel 1 (
    echo 오류: 빌드에 실패했습니다.
    pause
    exit /b 1
)

echo [3/3] 완료!
echo 실행 파일 위치: %SCRIPT_DIR%dist\MSDS_Downloader.exe
echo.
pause
endlocal
