@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0\.."

echo ========================================================
echo   study-room 무료 대기열(폰에서 보낸 링크) 일괄 처리
echo ========================================================
echo.

if not exist "tools\.env" (
  echo [안내] tools\.env 파일이 아직 없습니다!
  echo tools\.env.example 을 tools\.env 로 복사해 API 키와 Firebase 정보를 입력해 주세요.
  echo.
  pause
  exit /b 1
)

where python >nul 2>nul
if %errorlevel%==0 (
  set PY_CMD=python
) else (
  set PY_CMD=py
)

%PY_CMD% tools\add_video.py --queue

echo.
pause
