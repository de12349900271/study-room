#!/usr/bin/env python3
"""study-room PC 원클릭 유튜브 영상 추가 & 무료 대기열(pendingLinks) 일괄 처리 도구.

사용법:
    # 1) 단일 유튜브 링크 즉시 추가 (자동 추출 -> 10분 분할 -> Gemini 번역 -> Firebase 저장)
    python tools/add_video.py "https://www.youtube.com/watch?v=VIDEO_ID"

    # 2) 폰에서 저장해 둔 무료 대기열(studyRoom/pendingLinks) 일괄 처리
    python tools/add_video.py --queue

    # 3) 로컬 테스트 (--dry-run: Firebase 저장 없이 로컬 JSON만 확인)
    python tools/add_video.py "https://youtu.be/VIDEO_ID" --dry-run
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from pathlib import Path
from typing import Any

import requests

# .env 로드 (tools/.env 우선, 없으면 리포 루트 .env)
TOOLS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TOOLS_DIR.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

try:
    from dotenv import load_dotenv

    if (TOOLS_DIR / ".env").exists():
        load_dotenv(TOOLS_DIR / ".env")
    elif (REPO_ROOT / ".env").exists():
        load_dotenv(REPO_ROOT / ".env")
except ImportError:
    pass

from transcript_adapters import (  # noqa: E402
    TranscriptResult,
    extract_transcript_with_fallback,
    extract_youtube_id,
)

DEFAULT_FIREBASE_DB_URL = "https://my-english-study-f1043-default-rtdb.firebaseio.com"
DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"
DEFAULT_SPLIT_MINUTES = 10
DEFAULT_SPLIT_THRESHOLD_MINUTES = 12
DEFAULT_CHUNK_SIZE = 45


# ==================== 1. 긴 영상 자동 분할 (10분 단위) ====================

def build_video_entries(
    transcript: TranscriptResult,
    *,
    custom_title: str = "",
    split_minutes: int = DEFAULT_SPLIT_MINUTES,
    split_threshold_minutes: int = DEFAULT_SPLIT_THRESHOLD_MINUTES,
) -> list[dict[str, Any]]:
    """추출된 자막을 단일 엔트리 또는 10분 단위 멀티파트 엔트리 목록으로 구성합니다."""
    subs = transcript.subtitles
    if not subs:
        raise ValueError("분할할 자막 배열이 비어 있습니다.")

    base_title = (custom_title or transcript.title or f"YouTube ({transcript.video_id})").strip()
    last_time = float(subs[-1].get("time", 0.0))
    total_sec = int(math.ceil(last_time + 5.0))

    # 짧은 영상이거나 분할 비활성화 시 기존 단일 스키마 그대로 반환
    if split_minutes <= 0 or total_sec <= split_threshold_minutes * 60:
        return [
            {
                "videoId": transcript.video_id,
                "title": base_title,
                "subtitles": subs,
            }
        ]

    part_len = split_minutes * 60
    min_tail_sec = max(180, int(part_len * 0.3))  # 마지막 조각이 3분 미만이면 이전 파트에 합침

    # 문장 시작 시각 기준으로 자연스러운 분할 지점 계산
    raw_groups: list[list[dict[str, Any]]] = []
    cur_group: list[dict[str, Any]] = []
    cur_start = 0.0

    for sub in subs:
        t = float(sub.get("time", 0.0))
        remaining = total_sec - t
        if cur_group and (t - cur_start >= part_len) and remaining >= min_tail_sec:
            raw_groups.append(cur_group)
            cur_group = [sub]
            cur_start = t
        else:
            cur_group.append(sub)
    if cur_group:
        raw_groups.append(cur_group)

    if len(raw_groups) == 1:
        return [
            {
                "videoId": transcript.video_id,
                "title": base_title,
                "subtitles": subs,
            }
        ]

    total_parts = len(raw_groups)
    entries: list[dict[str, Any]] = []
    for idx, group in enumerate(raw_groups):
        part_num = idx + 1
        start_sec = 0 if idx == 0 else int(math.floor(float(group[0]["time"])))
        if idx + 1 < total_parts:
            end_sec = int(math.floor(float(raw_groups[idx + 1][0]["time"])))
        else:
            end_sec = max(total_sec, start_sec + 10)

        entries.append(
            {
                "videoId": f"{transcript.video_id}_p{part_num}",
                "youtubeId": transcript.video_id,
                "startSec": start_sec,
                "endSec": end_sec,
                "title": f"[Part {part_num}/{total_parts}] {base_title}",
                "subtitles": group,
            }
        )

    return entries


# ==================== 2. Gemini API 번역 & 핵심 표현 생성 ====================

def _call_gemini_json(prompt: str, api_key: str, model: str, timeout: float = 120.0) -> Any:
    """Gemini API를 호출해 순수 JSON 응답을 파싱합니다(google-genai SDK 또는 REST 폴백)."""
    # 1) google-genai SDK 우선 사용
    try:
        from google import genai  # type: ignore
        from google.genai import types  # type: ignore

        client = genai.Client(api_key=api_key)
        resp = client.models.generate_content(
            model=model,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                temperature=0.25,
            ),
        )
        raw_text = (resp.text or "").strip()
        if not raw_text:
            raise RuntimeError("Gemini SDK 응답이 비어 있습니다.")
        return json.loads(raw_text)
    except ImportError:
        pass

    # 2) google-genai 미설치 시 공식 REST 엔드포인트 직접 호출
    endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": api_key,
    }
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "temperature": 0.25,
        },
    }
    res = requests.post(endpoint, headers=headers, json=body, timeout=timeout)
    if not res.ok:
        raise RuntimeError(f"Gemini API HTTP {res.status_code}: {res.text[:260]}")
    payload = res.json()
    candidates = payload.get("candidates") or []
    if not candidates:
        raise RuntimeError(f"Gemini 응답에 candidates가 없습니다: {str(payload)[:200]}")
    parts = ((candidates[0].get("content") or {}).get("parts")) or []
    raw_text = "".join(str(p.get("text") or "") for p in parts).strip()
    if raw_text.startswith("```"):
        raw_text = raw_text.strip("`")
        if raw_text.lower().startswith("json"):
            raw_text = raw_text[4:].strip()
    return json.loads(raw_text)


def _build_translation_prompt(
    title: str,
    chunk_items: list[dict[str, Any]],
    prev_context: list[str],
) -> str:
    context_block = (
        "\n".join(f"- {line}" for line in prev_context)
        if prev_context
        else "(첫 구간)"
    )
    items_json = json.dumps(chunk_items, ensure_ascii=False)
    return f"""You are a senior English-to-Korean subtitle translator and English coach for Korean learners.
Video title: {title}

Previous context lines (for reference only — DO NOT include these in output):
{context_block}

Translate EVERY item in the input JSON array below into natural, context-aware polite Korean (~해요 / ~합니다), and extract 0 to 2 useful English vocabulary/idiom items per sentence.

Strict output requirements:
1. Return ONLY a valid JSON array with EXACTLY {len(chunk_items)} objects, matching every input `idx` 1:1 in exact order. Zero omissions, zero merges.
2. Each object MUST have this exact structure:
   {{"idx": <int>, "ko": "<natural Korean translation>", "vocab": [{{"word": "<exact substring from that item's en>", "meaning": "<short Korean meaning>", "note": "<1-line Korean nuance/usage note>"}}]}}
3. Handle spoken sentence splits and minor ASR typos gracefully in the Korean translation so it reads smoothly in context.
4. Put 1-2 genuinely useful words/idioms in `vocab` on roughly 45-60% of lines; use `[]` on short filler lines. Every `vocab[].word` MUST appear verbatim (case-insensitive) inside that item's `en`.

Input items:
{items_json}
"""


def translate_subtitles_with_gemini(
    subtitles: list[dict[str, Any]],
    *,
    title: str,
    api_key: str,
    model: str = DEFAULT_GEMINI_MODEL,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    max_retries: int = 3,
) -> list[dict[str, Any]]:
    """자막 배열을 청크 단위로 Gemini API 번역 및 vocab 생성 후 1:1 병합합니다."""
    if not api_key:
        raise ValueError(
            "GEMINI_API_KEY가 설정되어 있지 않습니다. tools/.env 파일에 GEMINI_API_KEY를 입력해 주세요."
        )

    total = len(subtitles)
    total_chunks = math.ceil(total / chunk_size)
    translated_all: dict[int, dict[str, Any]] = {}

    for c_idx in range(total_chunks):
        start_i = c_idx * chunk_size
        end_i = min(total, start_i + chunk_size)
        chunk_input = [
            {"idx": i, "time": subtitles[i]["time"], "en": subtitles[i]["en"]}
            for i in range(start_i, end_i)
        ]
        prev_context = [subtitles[j]["en"] for j in range(max(0, start_i - 2), start_i)]
        prompt = _build_translation_prompt(title, chunk_input, prev_context)

        print(f"  [Gemini 번역] 청크 {c_idx + 1}/{total_chunks} ({start_i + 1}~{end_i}/{total}문장)...")
        last_err: Exception | None = None
        parsed: list[dict[str, Any]] | None = None

        for attempt in range(1, max_retries + 1):
            try:
                raw_resp = _call_gemini_json(prompt, api_key=api_key, model=model)
                if not isinstance(raw_resp, list):
                    raise ValueError("응답이 JSON 배열이 아닙니다.")
                by_idx: dict[int, dict[str, Any]] = {}
                for row in raw_resp:
                    if not isinstance(row, dict) or "idx" not in row:
                        continue
                    r_idx = int(row["idx"])
                    ko_text = str(row.get("ko") or "").strip()
                    if not ko_text:
                        continue
                    en_lower = subtitles[r_idx]["en"].lower() if 0 <= r_idx < total else ""
                    clean_vocab = []
                    for v in row.get("vocab") or []:
                        if not isinstance(v, dict):
                            continue
                        w = str(v.get("word") or "").strip()
                        m = str(v.get("meaning") or "").strip()
                        n = str(v.get("note") or "").strip()
                        if w and m and w.lower() in en_lower:
                            clean_vocab.append({"word": w, "meaning": m, "note": n or m})
                    by_idx[r_idx] = {"ko": ko_text, "vocab": clean_vocab[:2]}

                missing = [i for i in range(start_i, end_i) if i not in by_idx]
                if missing:
                    raise ValueError(f"누락된 문장 인덱스 {len(missing)}개: {missing[:5]}")
                parsed = [by_idx[i] for i in range(start_i, end_i)]
                for i in range(start_i, end_i):
                    translated_all[i] = by_idx[i]
                break
            except Exception as exc:
                last_err = exc
                print(f"    재시도 {attempt}/{max_retries} ({str(exc)[:120]})")
                time.sleep(min(6, attempt * 2))

        if parsed is None:
            raise RuntimeError(f"청크 {c_idx + 1} Gemini 번역 실패: {last_err}")

    merged: list[dict[str, Any]] = []
    for i, sub in enumerate(subtitles):
        tr = translated_all[i]
        out_sub = {
            "time": sub["time"],
            "en": sub["en"],
            "ko": tr["ko"],
            "vocab": tr["vocab"],
        }
        if sub.get("words"):
            out_sub["words"] = sub["words"]
        merged.append(out_sub)
    return merged


# ==================== 3. Firebase Realtime Database 클라이언트 ====================

class FirebaseStudyRoomClient:
    """my-english-study-f1043 RTDB 클라이언트 (Owner UID 보안 규칙 유지)."""

    def __init__(
        self,
        *,
        database_url: str = DEFAULT_FIREBASE_DB_URL,
        web_api_key: str = "",
        email: str = "",
        password: str = "",
        service_account_path: str = "",
    ) -> None:
        self.database_url = database_url.rstrip("/")
        self.web_api_key = web_api_key.strip()
        self.email = email.strip()
        self.password = password.strip()
        self.service_account_path = service_account_path.strip()
        self._auth_param_name: str | None = None
        self._auth_token: str | None = None
        self._token_expires_at: float = 0.0

    def _authenticate(self) -> None:
        now = time.time()
        if self._auth_token and now < self._token_expires_at - 60:
            return

        # 방식 1: Firebase Email/Password 로그인 (가장 간단, 기존 Owner UID 규칙 그대로 통과)
        if self.web_api_key and self.email and self.password:
            url = (
                "https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword"
                f"?key={self.web_api_key}"
            )
            res = requests.post(
                url,
                json={"email": self.email, "password": self.password, "returnSecureToken": True},
                timeout=15,
            )
            if not res.ok:
                raise RuntimeError(f"Firebase 로그인 실패 ({res.status_code}): {res.text[:220]}")
            data = res.json()
            self._auth_param_name = "auth"
            self._auth_token = str(data["idToken"])
            expires_in = int(data.get("expiresIn") or 3600)
            self._token_expires_at = now + expires_in
            return

        # 방식 2: Firebase Admin 서비스 계정 JSON (google-auth 설치 시)
        if self.service_account_path:
            sa_file = Path(self.service_account_path)
            if not sa_file.exists():
                raise FileNotFoundError(f"서비스 계정 파일을 찾을 수 없습니다: {sa_file}")
            try:
                from google.auth.transport.requests import Request as GoogleAuthRequest  # type: ignore
                from google.oauth2 import service_account  # type: ignore
            except ImportError as exc:
                raise RuntimeError(
                    "서비스 계정 인증에는 google-auth 패키지가 필요합니다 (pip install google-auth)"
                ) from exc

            scopes = [
                "https://www.googleapis.com/auth/userinfo.email",
                "https://www.googleapis.com/auth/firebase.database",
            ]
            creds = service_account.Credentials.from_service_account_file(str(sa_file), scopes=scopes)
            creds.refresh(GoogleAuthRequest())
            self._auth_param_name = "access_token"
            self._auth_token = str(creds.token)
            self._token_expires_at = now + 3000
            return

        raise RuntimeError(
            "Firebase 인증 정보가 없습니다. tools/.env에 "
            "(FIREBASE_WEB_API_KEY + FIREBASE_EMAIL + FIREBASE_PASSWORD) "
            "또는 FIREBASE_SERVICE_ACCOUNT_PATH를 설정해 주세요."
        )

    def _request(self, method: str, path: str, *, json_body: Any = None) -> Any:
        self._authenticate()
        clean_path = path.lstrip("/")
        url = f"{self.database_url}/{clean_path}.json"
        params = {self._auth_param_name: self._auth_token} if self._auth_token and self._auth_param_name else {}
        res = requests.request(method, url, params=params, json=json_body, timeout=30)
        if not res.ok:
            raise RuntimeError(f"Firebase {method} /{clean_path} 실패 ({res.status_code}): {res.text[:240]}")
        return res.json() if res.text else None

    def merge_and_save_videos(self, new_entries: list[dict[str, Any]]) -> int:
        """기존 studyRoom/videos를 유지하면서 새 영상(들)을 앞쪽에 안전하게 병합 저장합니다."""
        raw_existing = self._request("GET", "studyRoom/videos")
        if isinstance(raw_existing, list):
            existing_list = [v for v in raw_existing if isinstance(v, dict) and v.get("videoId")]
        elif isinstance(raw_existing, dict):
            existing_list = [v for v in raw_existing.values() if isinstance(v, dict) and v.get("videoId")]
        else:
            existing_list = []

        new_ids = {str(v["videoId"]) for v in new_entries}
        kept_existing = [v for v in existing_list if str(v.get("videoId")) not in new_ids]
        merged = list(new_entries) + kept_existing

        self._request(
            "PATCH",
            "studyRoom",
            json_body={
                "videos": merged,
                "updatedAt": int(time.time() * 1000),
            },
        )
        return len(merged)

    def get_pending_links(self) -> list[tuple[str, dict[str, Any]]]:
        """studyRoom/pendingLinks에서 status=='pending' 항목을 등록순으로 반환합니다."""
        raw = self._request("GET", "studyRoom/pendingLinks")
        if not isinstance(raw, dict):
            return []
        pending: list[tuple[str, dict[str, Any]]] = []
        for push_id, item in raw.items():
            if not isinstance(item, dict):
                continue
            if str(item.get("status") or "pending").lower() == "pending" and item.get("url"):
                pending.append((push_id, item))
        pending.sort(key=lambda pair: int(pair[1].get("createdAt") or 0))
        return pending

    def update_pending_link(self, push_id: str, patch: dict[str, Any]) -> None:
        patch_body = dict(patch)
        patch_body["updatedAt"] = int(time.time() * 1000)
        self._request("PATCH", f"studyRoom/pendingLinks/{push_id}", json_body=patch_body)


# ==================== 4. 파이프라인 실행 오케스트레이터 ====================

def process_single_url(
    url: str,
    *,
    custom_title: str = "",
    split_minutes: int = DEFAULT_SPLIT_MINUTES,
    prefer_word_timing: bool = False,
    no_translate: bool = False,
    dry_run: bool = False,
    gemini_api_key: str = "",
    gemini_model: str = DEFAULT_GEMINI_MODEL,
    supadata_api_key: str = "",
    time_offset_sec: float = 0.0,
    fb_client: FirebaseStudyRoomClient | None = None,
) -> list[dict[str, Any]]:
    vid = extract_youtube_id(url)
    print(f"\n▶ 영상 처리 시작: {vid} ({url})")

    # 1) 3단계 폴백 자막 추출 (기본: 단어별 밀리초 타이밍 json3 우선 -> 세그먼트 보간 -> Supadata)
    transcript = extract_transcript_with_fallback(
        vid,
        prefer_word_timing=prefer_word_timing,
        supadata_api_key=supadata_api_key or None,
        time_offset_sec=time_offset_sec,
    )

    # 2) 긴 영상 10분 자동 분할
    entries = build_video_entries(
        transcript,
        custom_title=custom_title,
        split_minutes=split_minutes,
    )
    print(
        f"  [분할 구성] 총 {len(transcript.subtitles)}문장 → "
        f"{len(entries)}개 엔트리 ({', '.join(e['videoId'] for e in entries)})"
    )

    # 3) Gemini API 번역 & 핵심 표현 생성
    if not no_translate:
        for e in entries:
            print(f"  [번역 시작] {e['videoId']} — {e['title']} ({len(e['subtitles'])}문장)")
            e["subtitles"] = translate_subtitles_with_gemini(
                e["subtitles"],
                title=e["title"],
                api_key=gemini_api_key,
                model=gemini_model,
            )
            vocab_cnt = sum(len(s.get("vocab") or []) for s in e["subtitles"])
            print(f"  [번역 완료] {e['videoId']}: {len(e['subtitles'])}문장, 핵심 표현 {vocab_cnt}개")
    else:
        print("  [알림] --no-translate 옵션으로 번역을 건너뛰었습니다.")

    # 4) 저장 (dry-run이면 로컬 preview 파일만 저장, 기본은 Firebase RTDB 직접 반영)
    if dry_run:
        out_dir = TOOLS_DIR / "_dry_run_output"
        out_dir.mkdir(parents=True, exist_ok=True)
        for e in entries:
            p = out_dir / f"{e['videoId']}.json"
            p.write_text(json.dumps(e, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"  [Dry-Run 저장] {p}")
    else:
        if fb_client is None:
            raise RuntimeError("Firebase 클라이언트가 초기화되지 않았습니다.")
        total_videos = fb_client.merge_and_save_videos(entries)
        print(
            f"  ✅ Firebase 저장 완료! ({len(entries)}개 추가/갱신, 전체 영상 목록 {total_videos}개)"
        )

    return entries


def build_firebase_client_from_env() -> FirebaseStudyRoomClient:
    return FirebaseStudyRoomClient(
        database_url=os.getenv("FIREBASE_DATABASE_URL", DEFAULT_FIREBASE_DB_URL),
        web_api_key=os.getenv("FIREBASE_WEB_API_KEY", ""),
        email=os.getenv("FIREBASE_EMAIL", ""),
        password=os.getenv("FIREBASE_PASSWORD", ""),
        service_account_path=os.getenv("FIREBASE_SERVICE_ACCOUNT_PATH", ""),
    )


def process_pending_queue(
    *,
    split_minutes: int,
    prefer_word_timing: bool,
    no_translate: bool,
    gemini_api_key: str,
    gemini_model: str,
    supadata_api_key: str,
    time_offset_sec: float,
    fb_client: FirebaseStudyRoomClient,
) -> int:
    print("📥 Firebase 무료 대기열(studyRoom/pendingLinks) 확인 중...")
    pending = fb_client.get_pending_links()
    if not pending:
        print("✨ 대기 중인 링크가 없습니다. 모두 최신 상태입니다!")
        return 0

    print(f"총 {len(pending)}건의 대기 링크를 순차 처리합니다.")
    success_count = 0
    for idx, (push_id, item) in enumerate(pending, start=1):
        url = str(item.get("url") or "").strip()
        custom_title = str(item.get("customTitle") or "").strip()
        print(f"\n[{idx}/{len(pending)}] 대기열 항목 처리 중 (id={push_id})")
        try:
            fb_client.update_pending_link(push_id, {"status": "processing", "errorMessage": ""})
            entries = process_single_url(
                url,
                custom_title=custom_title,
                split_minutes=split_minutes,
                prefer_word_timing=prefer_word_timing,
                no_translate=no_translate,
                dry_run=False,
                gemini_api_key=gemini_api_key,
                gemini_model=gemini_model,
                supadata_api_key=supadata_api_key,
                time_offset_sec=time_offset_sec,
                fb_client=fb_client,
            )
            fb_client.update_pending_link(
                push_id,
                {
                    "status": "done",
                    "resolvedTitle": entries[0]["title"],
                    "addedVideoIds": [e["videoId"] for e in entries],
                    "partCount": len(entries),
                    "completedAt": int(time.time() * 1000),
                    "errorMessage": "",
                },
            )
            success_count += 1
        except Exception as exc:
            err_text = str(exc)[:260]
            print(f"  ❌ 대기열 처리 실패 ({push_id}): {err_text}", file=sys.stderr)
            try:
                fb_client.update_pending_link(
                    push_id,
                    {"status": "error", "errorMessage": err_text},
                )
            except Exception:
                pass

    print(f"\n🎉 대기열 일괄 처리 종료: 성공 {success_count}/{len(pending)}건")
    return 0 if success_count == len(pending) else 1


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="study-room 원클릭 유튜브 영상 추가 및 무료 대기열(pendingLinks) 일괄 처리 도구"
    )
    parser.add_argument("url", nargs="?", help="추가할 유튜브 URL 또는 11자리 영상 ID")
    parser.add_argument("--queue", action="store_true", help="Firebase studyRoom/pendingLinks 대기열 일괄 처리")
    parser.add_argument("--title", default="", help="영상 제목 직접 지정 (생략 시 자동 조회)")
    parser.add_argument(
        "--split-minutes",
        type=int,
        default=int(os.getenv("SPLIT_MINUTES", str(DEFAULT_SPLIT_MINUTES))),
        help=f"긴 영상 자동 분할 기준(분, 기본값: {DEFAULT_SPLIT_MINUTES}, 0이면 분할 안 함)",
    )
    parser.add_argument("--no-split", action="store_true", help="긴 영상도 분할하지 않고 1개로 등록")
    parser.add_argument(
        "--prefer-word-timing",
        action="store_true",
        default=True,
        help="(기본 활성화) yt-dlp(무쿠키) .json3 단어별 밀리초 타이밍을 1순위로 시도",
    )
    parser.add_argument(
        "--fast-api-first",
        action="store_true",
        help="yt-dlp 대신 youtube-transcript-api를 1순위로 시도",
    )
    parser.add_argument(
        "--time-offset",
        type=float,
        default=float(os.getenv("DEFAULT_TIME_OFFSET", "0") or 0.0),
        help="자막 전체에 고정 시간 보정(초) 적용 (예: -0.2 또는 +0.2, 기본값: 0.0)",
    )
    parser.add_argument("--no-translate", action="store_true", help="Gemini 번역 없이 영어 자막만 추출(테스트용)")
    parser.add_argument("--dry-run", action="store_true", help="Firebase에 저장하지 않고 tools/_dry_run_output/에 JSON만 저장")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    split_minutes = 0 if args.no_split else max(0, int(args.split_minutes))
    prefer_word_timing = not args.fast_api_first
    time_offset_sec = round(float(args.time_offset or 0.0), 2)
    gemini_api_key = os.getenv("GEMINI_API_KEY", "").strip()
    gemini_model = os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL).strip() or DEFAULT_GEMINI_MODEL
    supadata_api_key = os.getenv("SUPADATA_API_KEY", "").strip()

    try:
        if args.queue:
            fb_client = build_firebase_client_from_env()
            return process_pending_queue(
                split_minutes=split_minutes,
                prefer_word_timing=prefer_word_timing,
                no_translate=args.no_translate,
                gemini_api_key=gemini_api_key,
                gemini_model=gemini_model,
                supadata_api_key=supadata_api_key,
                time_offset_sec=time_offset_sec,
                fb_client=fb_client,
            )

        url = (args.url or "").strip()
        if not url:
            try:
                url = input("추가할 유튜브 링크(또는 ID)를 붙여넣고 Enter를 누르세요: ").strip()
            except (EOFError, KeyboardInterrupt):
                print("\n취소되었습니다.")
                return 1
        if not url:
            print("오류: 유튜브 링크가 입력되지 않았습니다.", file=sys.stderr)
            return 1

        fb_client = None if args.dry_run else build_firebase_client_from_env()
        process_single_url(
            url,
            custom_title=args.title,
            split_minutes=split_minutes,
            prefer_word_timing=prefer_word_timing,
            no_translate=args.no_translate,
            dry_run=args.dry_run,
            gemini_api_key=gemini_api_key,
            gemini_model=gemini_model,
            supadata_api_key=supadata_api_key,
            time_offset_sec=time_offset_sec,
            fb_client=fb_client,
        )
        print("\n✨ 완료되었습니다! study-room 앱(PC/폰)에 자동으로 반영됩니다.")
        return 0
    except Exception as exc:
        print(f"\n❌ 오류 발생: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
