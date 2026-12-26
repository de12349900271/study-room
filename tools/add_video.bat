@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0\.."

echo ========================================================
echo   study-room 원클릭 유튜브 영상 추가 (PC)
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

if "%~1"=="" (
  %PY_CMD% tools\add_video.py
) else (
  %PY_CMD% tools\add_video.py "%~1"
)

echo.
pause
