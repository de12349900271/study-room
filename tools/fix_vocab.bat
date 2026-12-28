@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0\.."

echo ============================================================
echo   study-room 핵심 표현(vocab) 하이라이트 진단 및 무비용 보정
echo   (기본 실행: Gemini 재번역 없이 Firebase 기존 데이터만 보정)
echo ============================================================
echo.

if not exist "tools\.env" (
  echo [안내] tools\.env 파일이 아직 없습니다!
  echo tools\.env.example 을 tools\.env 로 복사해 Firebase 정보를 입력해 주세요.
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

%PY_CMD% tools\fix_vocab_highlights.py %*

echo.
pause
