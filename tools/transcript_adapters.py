#!/usr/bin/env python3
"""YouTube 영어 자막 추출 어댑터 계층 (PC CLI & 향후 Cloudflare Worker 확장 공용 설계).

추출 폴백 순서 (기본):
  1. YouTubeTranscriptApiAdapter — 쿠키 없음, 단일 요청, 가정용 PC에서 빠르고 안정적
  2. YtDlpCookieFreeAdapter      — 쿠키 없음(--cookies-from-browser 미사용), en 단일 트랙 .json3 (단어별 정밀 타임스탬프)
  3. SupadataTranscriptAdapter   — 외부 자막 API (SUPADATA_API_KEY 설정 시 활성화; 향후 서버리스 Worker 동일 규격)
"""

from __future__ import annotations

import html
import os
import re
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import requests

# 리포지토리 루트의 extract_words.py 파서 재사용
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from extract_words import (  # noqa: E402
    ABBREVIATIONS,
    CLAUSE_STARTERS,
    build_subtitles,
    download_subtitle_json3,
    parse_json3_words,
)

YOUTUBE_ID_RE = re.compile(
    r"(?:v=|youtu\.be/|youtube\.com/(?:embed|shorts|live)/)([A-Za-z0-9_-]{11})"
)
BARE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
WHITESPACE_RE = re.compile(r"\s+")
SOUND_TAG_RE = re.compile(r"^\s*\[[^\]]{1,30}\]\s*$")


class TranscriptAdapterError(RuntimeError):
    """어댑터가 자막 추출에 실패했을 때 발생합니다."""


class AdapterUnavailableError(TranscriptAdapterError):
    """패키지 미설치 또는 API 키 미설정 등으로 어댑터를 건너뛸 때 발생합니다."""


@dataclass
class TranscriptResult:
    video_id: str
    title: str
    source: str
    has_word_timing: bool
    subtitles: list[dict[str, Any]] = field(default_factory=list)


def extract_youtube_id(url_or_id: str) -> str:
    """유튜브 URL 또는 11자리 영상 ID에서 표준 videoId를 추출합니다."""
    text = (url_or_id or "").strip()
    if BARE_ID_RE.match(text):
        return text
    m = YOUTUBE_ID_RE.search(text)
    if m:
        return m.group(1)
    raise ValueError(f"유효한 유튜브 링크 또는 11자리 영상 ID가 아닙니다: {url_or_id!r}")


def fetch_youtube_title(video_id: str, timeout: float = 10.0) -> str:
    """YouTube oEmbed 공개 엔드포인트로 영상 제목을 조회합니다(API 키·쿠키 불필요)."""
    url = "https://www.youtube.com/oembed"
    params = {
        "url": f"https://www.youtube.com/watch?v={video_id}",
        "format": "json",
    }
    try:
        res = requests.get(url, params=params, timeout=timeout)
        if res.ok:
            data = res.json()
            title = str(data.get("title") or "").strip()
            author = str(data.get("author_name") or "").strip()
            if title:
                if author and author.lower() not in title.lower():
                    return f"{author} - {title}"
                return title
    except Exception:
        pass
    return f"YouTube ({video_id})"


def _is_sentence_end(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return False
    if stripped[-1] in ("?", "!"):
        return True
    if stripped.endswith("."):
        last_word = stripped.split()[-1].lower().strip("\"'”’)]}")
        return last_word not in ABBREVIATIONS
    return False


def _interpolate_segment_words(
    text: str,
    start_time: float,
    end_time: float,
) -> list[dict[str, Any]]:
    """단일 2~4초 자막 세그먼트 내부에서 글자/구두점 가중치로 단어별 시작 시각을 정밀 보간합니다."""
    tokens = text.split()
    if not tokens:
        return []
    raw_span = max(0.0, end_time - start_time)
    max_natural = max(1.0, len(tokens) * 0.55)
    spoken = min(raw_span * 0.92, max_natural) if raw_span > 0.25 else max(0.35, len(tokens) * 0.30)

    weights: list[float] = []
    for tok in tokens:
        letters = sum(1 for ch in tok if ch.isalnum())
        punct_pause = 2.6 if tok[-1:] in ".!?" else (1.4 if tok[-1:] in ",;:-—" else 0.0)
        weights.append(max(1.6, letters * 0.85 + 1.1) + punct_pause)
    total_w = sum(weights) or float(len(tokens))

    cum = 0.0
    words: list[dict[str, Any]] = []
    for tok, w in zip(tokens, weights):
        wt = round(max(0.0, start_time + (cum / total_w) * spoken), 2)
        words.append({"word": tok, "time": wt})
        cum += w
    return words


def apply_time_offset_to_subtitles(
    subtitles: list[dict[str, Any]],
    offset_sec: float,
) -> list[dict[str, Any]]:
    """추출된 자막과 단어별 타임스탬프 전체에 고정 오프셋(초)을 적용합니다."""
    if not offset_sec or abs(offset_sec) < 1e-6:
        return subtitles
    for sub in subtitles:
        sub["time"] = round(max(0.0, float(sub.get("time", 0.0)) + offset_sec), 2)
        if isinstance(sub.get("words"), list):
            for w in sub["words"]:
                if isinstance(w, dict) and "time" in w:
                    w["time"] = round(max(0.0, float(w["time"]) + offset_sec), 2)
    return subtitles


def group_segments_into_subtitles(
    raw_segments: list[dict[str, Any]],
    *,
    min_words: int = 8,
    max_words: int = 16,
    max_duration: float = 7.5,
) -> list[dict[str, Any]]:
    """세그먼트 단위 자막([{time, text, duration}])을 1문장 단위(8~16단어, 3~7초)로 정리하고
    각 하위 세그먼트 경계 시각을 보존해 단어별 words 타이밍까지 정밀하게 생성합니다."""
    cleaned: list[dict[str, Any]] = []
    for seg in raw_segments:
        raw_text = html.unescape(str(seg.get("text") or "")).replace("\n", " ")
        raw_text = raw_text.replace("\u2018", "'").replace("\u2019", "'")
        text = WHITESPACE_RE.sub(" ", raw_text).strip()
        if not text or SOUND_TAG_RE.match(text):
            continue
        t = round(max(0.0, float(seg.get("time", 0.0))), 2)
        dur = max(0.0, float(seg.get("duration", 0.0)))
        cleaned.append({"time": t, "text": text, "duration": dur})

    if not cleaned:
        return []

    # 각 하위 세그먼트의 실제 종료 상한(다음 세그먼트 시작을 넘지 않도록) 계산
    for i, seg in enumerate(cleaned):
        est_end = seg["time"] + (seg["duration"] if seg["duration"] > 0.2 else max(1.2, len(seg["text"].split()) * 0.38))
        if i + 1 < len(cleaned) and cleaned[i + 1]["time"] > seg["time"]:
            seg["end"] = min(est_end, cleaned[i + 1]["time"])
        else:
            seg["end"] = est_end

    subtitles: list[dict[str, Any]] = []
    buf_segs: list[dict[str, Any]] = []
    buf_start = cleaned[0]["time"]
    buf_words = 0

    def flush() -> None:
        nonlocal buf_segs, buf_words
        if not buf_segs:
            return
        en_line = WHITESPACE_RE.sub(" ", " ".join(s["text"] for s in buf_segs)).strip()
        if en_line:
            merged_words: list[dict[str, Any]] = []
            last_wt = 0.0
            for seg_item in buf_segs:
                seg_words = _interpolate_segment_words(seg_item["text"], seg_item["time"], seg_item["end"])
                for sw in seg_words:
                    if merged_words and sw["time"] < last_wt:
                        sw["time"] = last_wt
                    last_wt = sw["time"]
                    merged_words.append(sw)
            subtitles.append(
                {
                    "time": round(buf_start, 2),
                    "en": en_line,
                    "ko": "",
                    "vocab": [],
                    "words": merged_words,
                }
            )
        buf_segs = []
        buf_words = 0

    for idx, seg in enumerate(cleaned):
        seg_words = len(seg["text"].split())
        if not buf_segs:
            buf_start = seg["time"]

        # 이전 버퍼가 충분히 찼고 새 세그먼트가 접속사/대문자로 시작하면 앞에서 끊기
        elapsed = seg["time"] - buf_start
        first_tok = seg["text"].split()[0].lower().strip("\"'“‘([") if seg["text"].split() else ""
        if buf_segs and (
            (buf_words + seg_words > max_words and buf_words >= min_words)
            or (elapsed >= max_duration and buf_words >= 6)
            or (buf_words >= min_words and first_tok in CLAUSE_STARTERS and buf_words + seg_words > 12)
        ):
            flush()
            buf_start = seg["time"]

        buf_segs.append(seg)
        buf_words += seg_words

        # 문장 끝 마침표/물음표/느낌표가 나오고 최소 길이를 채웠거나 다음 세그먼트와 1.8초 이상 간격이 있으면 flush
        next_gap = (
            cleaned[idx + 1]["time"] - (seg["time"] + seg["duration"])
            if idx + 1 < len(cleaned)
            else 99.0
        )
        if (_is_sentence_end(seg["text"]) and buf_words >= 5) or buf_words >= max_words or next_gap >= 1.8:
            flush()

    flush()
    return subtitles


class BaseTranscriptAdapter:
    name: str = "base"

    def fetch(self, video_id: str) -> TranscriptResult:
        raise NotImplementedError


class YouTubeTranscriptApiAdapter(BaseTranscriptAdapter):
    """Tier 1: youtube-transcript-api (쿠키 불필요, 0.6.x 및 1.x 모두 호환)."""

    name = "youtube-transcript-api"

    def __init__(self, languages: tuple[str, ...] = ("en", "en-US", "en-GB")) -> None:
        self.languages = languages

    def fetch(self, video_id: str) -> TranscriptResult:
        try:
            from youtube_transcript_api import YouTubeTranscriptApi
        except ImportError as exc:
            raise AdapterUnavailableError(
                "youtube-transcript-api 미설치 (pip install youtube-transcript-api)"
            ) from exc

        try:
            entries = self._fetch_raw_entries(YouTubeTranscriptApi, video_id)
        except Exception as exc:
            raise TranscriptAdapterError(f"youtube-transcript-api 실패: {exc}") from exc

        raw_segments: list[dict[str, Any]] = []
        for item in entries:
            if isinstance(item, dict):
                text = item.get("text", "")
                start = item.get("start", 0.0)
                duration = item.get("duration", 0.0)
            else:
                text = getattr(item, "text", "")
                start = getattr(item, "start", 0.0)
                duration = getattr(item, "duration", 0.0)
            raw_segments.append({"time": float(start), "text": str(text), "duration": float(duration)})

        subtitles = group_segments_into_subtitles(raw_segments)
        if not subtitles:
            raise TranscriptAdapterError("youtube-transcript-api에서 유효한 영어 자막을 찾지 못했습니다.")

        title = fetch_youtube_title(video_id)
        return TranscriptResult(
            video_id=video_id,
            title=title,
            source=self.name,
            has_word_timing=False,
            subtitles=subtitles,
        )

    def _fetch_raw_entries(self, api_cls: Any, video_id: str) -> list[Any]:
        # youtube-transcript-api v1.x 인스턴스 API 우선 시도
        if hasattr(api_cls, "fetch") or hasattr(api_cls, "list"):
            api = api_cls()
            try:
                tlist = api.list(video_id)
                try:
                    transcript = tlist.find_manually_created_transcript(list(self.languages))
                except Exception:
                    transcript = tlist.find_generated_transcript(list(self.languages))
                fetched = transcript.fetch()
                return list(fetched)
            except Exception:
                fetched = api.fetch(video_id, languages=list(self.languages))
                return list(fetched)

        # youtube-transcript-api v0.6.x 클래스 메서드 폴백
        if hasattr(api_cls, "list_transcripts"):
            tlist = api_cls.list_transcripts(video_id)
            try:
                transcript = tlist.find_manually_created_transcript(list(self.languages))
            except Exception:
                transcript = tlist.find_generated_transcript(list(self.languages))
            return list(transcript.fetch())

        return list(api_cls.get_transcript(video_id, languages=list(self.languages)))


class YtDlpCookieFreeAdapter(BaseTranscriptAdapter):
    """Tier 2: 쿠키 없는 yt-dlp 단일 트랙(--sub-lang en) .json3 추출 (단어별 밀리초 타이밍 지원)."""

    name = "yt-dlp"

    def __init__(self, sub_lang: str = "en", sleep_subtitles: float = 3.0) -> None:
        self.sub_lang = sub_lang
        self.sleep_subtitles = sleep_subtitles

    def fetch(self, video_id: str) -> TranscriptResult:
        url = f"https://www.youtube.com/watch?v={video_id}"
        try:
            with tempfile.TemporaryDirectory(prefix="yt_cf_") as tmp_str:
                tmpdir = Path(tmp_str)
                resolved_id, title, _json3_path, json3_data, has_word_timing = (
                    download_subtitle_json3(
                        url,
                        tmpdir,
                        sub_lang=self.sub_lang,
                        sleep_subtitles=self.sleep_subtitles,
                        cookies_from_browser=None,  # Chrome 쿠키 잠금(#7271) 방지: 절대 미사용
                        cookies=None,
                    )
                )
        except Exception as exc:
            raise TranscriptAdapterError(f"yt-dlp(무쿠키) 실패: {exc}") from exc

        words = parse_json3_words(json3_data)
        subtitles = build_subtitles(words, min_words=10, max_words=14)
        if not subtitles:
            raise TranscriptAdapterError("yt-dlp .json3에서 유효한 자막을 추출하지 못했습니다.")

        final_title = title.strip() if title and title.strip() else fetch_youtube_title(video_id)
        return TranscriptResult(
            video_id=resolved_id or video_id,
            title=final_title,
            source=self.name,
            has_word_timing=has_word_timing,
            subtitles=subtitles,
        )


class SupadataTranscriptAdapter(BaseTranscriptAdapter):
    """Tier 3: Supadata 외부 자막 API 어댑터 (SUPADATA_API_KEY 환경변수 사용, 서버리스 Worker와 동일 규격)."""

    name = "supadata"
    ENDPOINT = "https://api.supadata.ai/v1/youtube/transcript"

    def __init__(self, api_key: str | None = None, lang: str = "en", timeout: float = 30.0) -> None:
        self.api_key = (api_key or os.getenv("SUPADATA_API_KEY") or "").strip()
        self.lang = lang
        self.timeout = timeout

    def fetch(self, video_id: str) -> TranscriptResult:
        if not self.api_key:
            raise AdapterUnavailableError("SUPADATA_API_KEY 미설정 (건너뜀)")

        params = {
            "url": f"https://www.youtube.com/watch?v={video_id}",
            "lang": self.lang,
            "text": "false",
            "mode": "auto",
        }
        headers = {
            "x-api-key": self.api_key,
            "Accept": "application/json",
        }
        try:
            res = requests.get(self.ENDPOINT, params=params, headers=headers, timeout=self.timeout)
            if not res.ok:
                raise TranscriptAdapterError(
                    f"Supadata HTTP {res.status_code}: {res.text[:220]}"
                )
            data = res.json()
        except TranscriptAdapterError:
            raise
        except Exception as exc:
            raise TranscriptAdapterError(f"Supadata 요청 오류: {exc}") from exc

        content = data.get("content")
        if not isinstance(content, list) or not content:
            raise TranscriptAdapterError("Supadata 응답에 유효한 자막 content 배열이 없습니다.")

        raw_segments: list[dict[str, Any]] = []
        for item in content:
            if not isinstance(item, dict):
                continue
            text = str(item.get("text") or "").strip()
            if not text:
                continue
            # Supadata는 offset/duration을 밀리초(ms)로 반환
            offset_ms = float(item.get("offset") or 0.0)
            dur_ms = float(item.get("duration") or 0.0)
            raw_segments.append(
                {
                    "time": offset_ms / 1000.0,
                    "text": text,
                    "duration": dur_ms / 1000.0,
                }
            )

        subtitles = group_segments_into_subtitles(raw_segments)
        if not subtitles:
            raise TranscriptAdapterError("Supadata 자막을 문장으로 변환하지 못했습니다.")

        title = fetch_youtube_title(video_id)
        return TranscriptResult(
            video_id=video_id,
            title=title,
            source=self.name,
            has_word_timing=False,
            subtitles=subtitles,
        )


def extract_transcript_with_fallback(
    url_or_id: str,
    *,
    prefer_word_timing: bool = True,
    supadata_api_key: str | None = None,
    time_offset_sec: float = 0.0,
) -> TranscriptResult:
    """3단계 어댑터 체인으로 유튜브 영어 자막을 자동 추출합니다.

    기본 순서 (prefer_word_timing=True):
      1. yt-dlp(무쿠키 단일트랙 .json3) — 실제 단어별 밀리초(tOffsetMs) 정밀 코노 타이밍
      2. youtube-transcript-api         — 세그먼트 경계 기반 단어 타이밍 정밀 보간
      3. Supadata API                   — 외부 자막 API 폴백 (SUPADATA_API_KEY 설정 시)
    """
    video_id = extract_youtube_id(url_or_id)

    yt_dlp = YtDlpCookieFreeAdapter(sub_lang="en", sleep_subtitles=3.0)
    yt_api = YouTubeTranscriptApiAdapter()
    supadata = SupadataTranscriptAdapter(api_key=supadata_api_key)

    adapters: list[BaseTranscriptAdapter] = (
        [yt_dlp, yt_api, supadata] if prefer_word_timing else [yt_api, yt_dlp, supadata]
    )

    errors: list[str] = []
    for adapter in adapters:
        print(f"  [자막 추출] {adapter.name} 시도 중...")
        try:
            result = adapter.fetch(video_id)
            if time_offset_sec and abs(time_offset_sec) >= 1e-6:
                apply_time_offset_to_subtitles(result.subtitles, time_offset_sec)
            timing_label = (
                "실제 단어별 밀리초 타이밍 (.json3)"
                if result.has_word_timing
                else "세그먼트 경계 기반 정밀 보간 타이밍"
            )
            offset_note = f", 전체 오프셋 {time_offset_sec:+.1f}s 적용" if abs(time_offset_sec) >= 1e-6 else ""
            print(
                f"  [자막 추출 성공] {adapter.name} — {len(result.subtitles)}문장 ({timing_label}{offset_note})"
            )
            return result
        except AdapterUnavailableError as exc:
            print(f"  [건너뜀] {adapter.name}: {exc}")
            errors.append(f"{adapter.name}: {exc}")
        except TranscriptAdapterError as exc:
            print(f"  [폴백] {adapter.name} 실패 → 다음 어댑터 시도 ({str(exc)[:140]})")
            errors.append(f"{adapter.name}: {exc}")

    detail = "\n  - ".join(errors)
    raise TranscriptAdapterError(
        f"모든 자막 추출 어댑터가 실패했습니다 (videoId={video_id}):\n  - {detail}"
    )
