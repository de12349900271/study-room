# study-room PC 원클릭 영상 추가 & 무료 대기열 도구 (`tools/`)

크롬 쿠키 잠금(`#7271`)이나 F12 수동 복사 없이, **유튜브 링크 1개** 또는 **폰에서 보낸 대기열(`studyRoom/pendingLinks`)**을 한 번에 추출·분할·번역해 Firebase Realtime Database에 자동 반영하는 도구입니다.

## 1. 최초 1회 PC 설정 (약 2분)

```powershell
# study-room 폴더에서 패키지 설치
pip install -r tools/requirements.txt

# 환경변수 파일 생성 (실제 키는 tools/.env에만 저장되며 Git에 커밋되지 않습니다)
Copy-Item tools\.env.example tools\.env
notepad tools\.env
```

`tools/.env`에 아래 항목을 입력합니다:
- `GEMINI_API_KEY`: [Google AI Studio](https://aistudio.google.com/apikey)에서 발급한 API 키
- `FIREBASE_WEB_API_KEY`, `FIREBASE_EMAIL`, `FIREBASE_PASSWORD`: study-room 앱에 로그인하는 본인 Firebase 계정 정보 *(Google 로그인만 사용 중이면 `FIREBASE_SERVICE_ACCOUNT_PATH`에 서비스 계정 JSON 경로 입력 + `pip install google-auth`)*
- `SUPADATA_API_KEY` *(선택)*: 무료 1·2단계가 모두 막힐 때를 대비한 외부 자막 API 폴백 키 (비워둬도 동작)

## 2. 일상 사용법

- **PC에서 바로 1개 추가**: `tools\add_video.bat` 더블클릭 → 유튜브 링크 붙여넣기 → Enter
- **폰에서 모아둔 링크 일괄 처리**:
  1. 폰 study-room 앱 → 상단 `+ 추가` → **`⚡ 유튜브 링크로 바로 추가`**에 링크 넣고 **`📥 대기열에 추가`** 터치
  2. PC 켰을 때 `tools\run_queue.bat` 더블클릭 → 대기열 전부 자동 처리 후 앱에 실시간 반영!

## 3. 자막 추출 폴백 순서 (어댑터 구조)

1. `YouTubeTranscriptApiAdapter` — 쿠키 없는 단일 요청 (가장 빠르고 안정적, 앱의 `getEffectiveKaraokeWords`로 자동 코노 싱크)
2. `YtDlpCookieFreeAdapter` — 크롬 쿠키 미사용, `en` 단일 트랙 `.json3` 단어별 밀리초 타이밍
3. `SupadataTranscriptAdapter` — `SUPADATA_API_KEY` 설정 시 활성화 (향후 Cloudflare Worker 서버리스와 동일 규격)

> 팁: 단어별 밀리초 타이밍을 1순위로 시도하고 싶으면 `python tools/add_video.py "URL" --prefer-word-timing` 옵션을 사용하세요(429 시 자동으로 `youtube-transcript-api`로 폴백됩니다).
