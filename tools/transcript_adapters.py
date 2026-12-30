#!/usr/bin/env python3
"""YouTube 영어 자막 추출 어댑터 계층 (PC CLI & 향후 Cloudflare Worker 확장 공용 설계).

추출 폴백 순서 (기본):
  1. YtDlpCookieFreeAdapter      — 쿠키 없음(--cookies-from-browser 미사용), en 단일 트랙 .json3 (단어별 정밀 타임스탬프)
  2. YouTubeTranscriptApiAdapter — 쿠키 없음, 단일 요청, 가정용 PC에서 빠르고 안정적
  3. SupadataTranscriptAdapter   — 외부 자막 API (SUPADATA_API_KEY 설정 시 활성화; 향후 서버리스 Worker 동일 규격)
  4. FasterWhisperSttAdapter     — 자막 비활성화/자동생성 없음(CNN 등) 시 오디오 다운로드(tools/tmp/) → faster-whisper STT 자동 폴백
"""

from __future__ import annotations

import html
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

import requests

# 리포지토리 루트의 extract_words.py 파서 재사용
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from extract_words import (  # noqa: E402
    ABBREVIATIONS,
    CLAUSE_STARTERS,
    CONTRACTION_SUFFIX_RE,
    TRAILING_PUNCT_RE,
    build_subtitles,
    download_subtitle_json3,
    parse_json3_words,
)

TOOLS_DIR = Path(__file__).resolve().parent
DEFAULT_STT_TMP_ROOT = TOOLS_DIR / "tmp"
DEFAULT_WHISPER_MODEL = "base.en"
DEFAULT_WHISPER_DEVICE = "auto"
DEFAULT_WHISPER_COMPUTE_TYPE = "auto"
AUDIO_EXTENSIONS = (".m4a", ".webm", ".opus", ".ogg", ".mp3", ".wav", ".aac", ".flac", ".mp4", ".mkv")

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


def _get_field(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _clean_whisper_token(raw_tok: str) -> str:
    text = html.unescape(str(raw_tok or "")).replace("\n", " ")
    text = text.replace("\u2018", "'").replace("\u2019", "'")
    text = text.replace("\u201c", '"').replace("\u201d", '"')
    return WHITESPACE_RE.sub(" ", text).strip()


def build_subtitles_from_whisper_segments(
    segments: Iterable[Any],
    *,
    min_words: int = 7,
    max_words: int = 13,
    max_duration: float = 6.0,
) -> tuple[list[dict[str, Any]], bool]:
    """faster-whisper 세그먼트(start, end, text, words)를 study-room 자막 스키마로 변환합니다.

    - 단어별 타임스탬프(words)가 있으면 뉴스 호흡에 맞는 짧은 문장(7~13단어, 마침표 우선)으로
      분할하며 실제 단어별 밀리초 타이밍을 보존합니다.
    - 단어 타임스탬프가 없는 세그먼트만 있으면 (start, end, text) 기반으로 보간 변환합니다.
    """
    seg_list = list(segments)
    if not seg_list:
        return [], False

    word_items: list[dict[str, Any]] = []
    raw_segments: list[dict[str, Any]] = []
    last_wt = 0.0

    for seg in seg_list:
        seg_text = _clean_whisper_token(_get_field(seg, "text", ""))
        if not seg_text or SOUND_TAG_RE.match(seg_text):
            continue

        seg_start = round(max(0.0, float(_get_field(seg, "start", 0.0) or 0.0)), 2)
        seg_end = round(max(seg_start, float(_get_field(seg, "end", seg_start) or seg_start)), 2)
        raw_segments.append(
            {
                "time": seg_start,
                "text": seg_text,
                "duration": round(max(0.0, seg_end - seg_start), 2),
            }
        )

        seg_words = _get_field(seg, "words", None)
        if not seg_words:
            continue

        for w in seg_words:
            raw_w = str(_get_field(w, "word", "") or "")
            has_leading_space = bool(raw_w) and raw_w[0].isspace()
            cleaned = _clean_whisper_token(raw_w)
            if not cleaned or SOUND_TAG_RE.match(cleaned):
                continue

            w_start_raw = _get_field(w, "start", seg_start)
            w_start = round(max(0.0, float(w_start_raw if w_start_raw is not None else seg_start)), 2)
            if word_items and w_start < last_wt:
                w_start = last_wt

            tokens = cleaned.split()
            for tok_idx, tok in enumerate(tokens):
                if word_items and tok_idx == 0 and (
                    TRAILING_PUNCT_RE.match(tok)
                    or (not has_leading_space and CONTRACTION_SUFFIX_RE.match(tok))
                ):
                    word_items[-1]["word"] += tok
                    continue
                word_items.append({"word": tok, "time": w_start})
                last_wt = w_start

    if word_items:
        subtitles = build_subtitles(word_items, min_words=min_words, max_words=max_words)
        if subtitles:
            return subtitles, True

    if raw_segments:
        subtitles = group_segments_into_subtitles(
            raw_segments,
            min_words=min_words,
            max_words=max_words,
            max_duration=max_duration,
        )
        if subtitles:
            return subtitles, False

    return [], False


def _resolve_whisper_runtime(device: str, compute_type: str) -> tuple[str, str]:
    """실행 환경(CUDA 유무)에 맞춰 가장 안정적이고 빠른 faster-whisper device/compute_type을 결정합니다."""
    dev = (device or DEFAULT_WHISPER_DEVICE).strip().lower() or "auto"
    ctype = (compute_type or DEFAULT_WHISPER_COMPUTE_TYPE).strip().lower() or "auto"

    if dev == "auto":
        has_cuda = False
        try:
            import ctranslate2

            has_cuda = int(ctranslate2.get_cuda_device_count()) > 0
        except Exception:
            has_cuda = False
        dev = "cuda" if has_cuda else "cpu"

    if ctype == "auto":
        ctype = "float16" if dev == "cuda" else "int8"

    return dev, ctype


class FasterWhisperSttAdapter(BaseTranscriptAdapter):
    """Tier 4: 유튜브 자막 비활성화/자동생성 없음(CNN 등) 시 오디오 다운로드 → faster-whisper STT 자동 폴백.

    - 임시 오디오는 항상 tools/tmp/stt_<videoId>_<uuid>/ 에만 저장하며,
      성공/실패/중단 여부와 무관하게 finally 블록에서 즉시 삭제합니다.
    - yt-dlp가 원본 오디오 스트림(.m4a/.webm)만 직접 받고 faster-whisper(PyAV 내장)가 디코딩하므로
      시스템 ffmpeg가 없어도 Windows/Linux에서 바로 동작합니다.
    """

    name = "faster-whisper-stt"

    def __init__(
        self,
        *,
        model_size: str | None = None,
        device: str | None = None,
        compute_type: str | None = None,
        language: str = "en",
        tmp_root: Path | str | None = None,
        beam_size: int = 5,
        vad_filter: bool = True,
    ) -> None:
        self.model_size = (model_size or os.getenv("WHISPER_MODEL") or DEFAULT_WHISPER_MODEL).strip() or DEFAULT_WHISPER_MODEL
        self.device = (device or os.getenv("WHISPER_DEVICE") or DEFAULT_WHISPER_DEVICE).strip() or DEFAULT_WHISPER_DEVICE
        self.compute_type = (compute_type or os.getenv("WHISPER_COMPUTE_TYPE") or DEFAULT_WHISPER_COMPUTE_TYPE).strip() or DEFAULT_WHISPER_COMPUTE_TYPE
        self.language = (language or "en").strip()
        self.tmp_root = Path(tmp_root) if tmp_root else DEFAULT_STT_TMP_ROOT
        self.beam_size = max(1, int(beam_size))
        self.vad_filter = bool(vad_filter)

    def _resolve_yt_dlp_cmd(self) -> list[str]:
        if shutil.which("yt-dlp"):
            return ["yt-dlp"]
        if importlib.util.find_spec("yt_dlp") is not None:
            return [sys.executable, "-m", "yt_dlp"]
        raise AdapterUnavailableError(
            "yt-dlp 미설치 — 오디오 추출을 위해 'pip install yt-dlp'를 먼저 실행해 주세요."
        )

    def _check_dependencies(self) -> list[str]:
        if importlib.util.find_spec("faster_whisper") is None:
            raise AdapterUnavailableError(
                "faster-whisper 미설치 — 자막 없는 영상(CNN 등)의 음성 인식(STT) fallback을 사용하려면 "
                "'pip install faster-whisper'를 실행해 주세요."
            )
        return self._resolve_yt_dlp_cmd()

    def _detect_js_runtimes(self) -> list[str]:
        found: list[str] = []
        for rt in ("deno", "node", "bun"):
            if shutil.which(rt):
                found.append(rt)
        return found

    def _download_audio_stream(self, video_id: str, run_dir: Path, yt_dlp_cmd: list[str]) -> tuple[Path, str]:
        url = f"https://www.youtube.com/watch?v={video_id}"
        output_template = str(run_dir / "%(id)s.%(ext)s")
        cmd = [
            *yt_dlp_cmd,
            "-f",
            "bestaudio[ext=m4a]/bestaudio[ext=webm]/bestaudio",
            "--no-playlist",
            "--write-info-json",
            "--no-part",
            "--no-warnings",
        ]
        for rt in self._detect_js_runtimes():
            cmd.extend(["--js-runtimes", rt])
        cmd.extend(["-o", output_template, url])
        print(f"  [STT 1/2] yt-dlp로 오디오 스트림 임시 다운로드 중... ({run_dir.name})")
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

        audio_candidates = [
            p
            for p in sorted(run_dir.iterdir())
            if p.is_file()
            and not p.name.endswith(".info.json")
            and p.suffix.lower() in AUDIO_EXTENSIONS
        ]
        if not audio_candidates:
            # 알 수 없는 확장자라도 .json/.part 외 파일이 있으면 사용
            audio_candidates = [
                p
                for p in sorted(run_dir.iterdir())
                if p.is_file() and not p.name.endswith((".json", ".part", ".ytdl"))
            ]

        if result.returncode != 0 and not audio_candidates:
            err_msg = (result.stderr or result.stdout or "").strip()
            raise TranscriptAdapterError(f"STT 오디오 다운로드 실패: {err_msg[:260]}")

        if not audio_candidates:
            raise TranscriptAdapterError("STT 임시 오디오 파일을 찾지 못했습니다.")

        title = ""
        info_files = sorted(run_dir.glob("*.info.json"))
        if info_files:
            try:
                info = json.loads(info_files[0].read_text(encoding="utf-8"))
                raw_title = str(info.get("title") or "").strip()
                uploader = str(info.get("uploader") or info.get("channel") or "").strip()
                if raw_title:
                    if uploader and uploader.lower() not in raw_title.lower():
                        title = f"{uploader} - {raw_title}"
                    else:
                        title = raw_title
            except Exception:
                pass

        return audio_candidates[0], title

    def _decode_audio_to_16k_mono(self, audio_path: Path) -> Any:
        """PyAV 버전(11~19+)에 무관하게 m4a/webm/opus/wav 오디오를 16kHz mono float32 배열로 디코딩합니다.
        (faster-whisper 1.2.x가 PyAV 19+에서 metadata_errors 인자 오류를 내는 문제를 원천 방지)
        """
        try:
            import av
            import numpy as np

            resampler = av.audio.resampler.AudioResampler(
                format="s16",
                layout="mono",
                rate=16000,
            )
            chunks: list[np.ndarray] = []
            with av.open(str(audio_path), mode="r") as container:
                audio_stream = next((s for s in container.streams if s.type == "audio"), None)
                if audio_stream is None:
                    raise TranscriptAdapterError("오디오 스트림을 찾을 수 없습니다.")
                for frame in container.decode(audio_stream):
                    frame.pts = None
                    out_frames = resampler.resample(frame)
                    if not isinstance(out_frames, list):
                        out_frames = [out_frames]
                    for rf in out_frames:
                        arr = rf.to_ndarray().reshape(-1)
                        if arr.size:
                            chunks.append(arr)
                flushed = resampler.resample(None)
                if flushed:
                    if not isinstance(flushed, list):
                        flushed = [flushed]
                    for rf in flushed:
                        arr = rf.to_ndarray().reshape(-1)
                        if arr.size:
                            chunks.append(arr)

            if not chunks:
                raise TranscriptAdapterError("디코딩된 오디오 샘플이 비어 있습니다.")
            pcm16 = np.concatenate(chunks)
            return pcm16.astype(np.float32) / 32768.0
        except TranscriptAdapterError:
            raise
        except Exception:
            # PyAV 직접 디코딩이 실패하면 경로 문자열을 faster-whisper 기본 로더로 전달
            return str(audio_path)

    def _transcribe_audio_file(self, audio_path: Path) -> tuple[list[dict[str, Any]], bool]:
        from faster_whisper import WhisperModel

        dev, ctype = _resolve_whisper_runtime(self.device, self.compute_type)
        print(
            f"  [STT 2/2] faster-whisper 음성 인식 시작 "
            f"(model={self.model_size}, device={dev}, compute={ctype}, 첫 실행 시 모델 자동 다운로드)..."
        )
        try:
            model = WhisperModel(self.model_size, device=dev, compute_type=ctype)
        except Exception:
            if dev != "cpu" or ctype != "int8":
                print("  [STT 안내] GPU/지정 compute_type 초기화 실패 → CPU int8 모드로 자동 전환합니다.")
                model = WhisperModel(self.model_size, device="cpu", compute_type="int8")
            else:
                raise

        audio_input = self._decode_audio_to_16k_mono(audio_path)

        try:
            segments_iter, _info = model.transcribe(
                audio_input,
                language=self.language,
                beam_size=self.beam_size,
                vad_filter=self.vad_filter,
                vad_parameters={"min_silence_duration_ms": 450},
                word_timestamps=True,
                condition_on_previous_text=True,
            )
            segments = list(segments_iter)
        except Exception as exc:
            # onnxruntime/VAD 이슈 발생 시 vad_filter=False로 1회 안전 재시도
            if self.vad_filter and ("vad" in str(exc).lower() or "onnx" in str(exc).lower()):
                print("  [STT 안내] VAD 필터 초기화 실패 → VAD 없이 음성 인식을 재시도합니다.")
                segments_iter, _info = model.transcribe(
                    audio_input,
                    language=self.language,
                    beam_size=self.beam_size,
                    vad_filter=False,
                    word_timestamps=True,
                    condition_on_previous_text=True,
                )
                segments = list(segments_iter)
            else:
                raise

        subtitles, has_word_timing = build_subtitles_from_whisper_segments(
            segments,
            min_words=7,
            max_words=13,
            max_duration=6.0,
        )
        if not subtitles:
            raise TranscriptAdapterError("faster-whisper가 유효한 영어 음성을 인식하지 못했습니다.")
        return subtitles, has_word_timing

    def fetch(self, video_id: str) -> TranscriptResult:
        yt_dlp_cmd = self._check_dependencies()
        self.tmp_root.mkdir(parents=True, exist_ok=True)
        run_dir = self.tmp_root / f"stt_{video_id}_{uuid.uuid4().hex[:8]}"
        run_dir.mkdir(parents=True, exist_ok=True)

        try:
            audio_path, yt_title = self._download_audio_stream(video_id, run_dir, yt_dlp_cmd)
            subtitles, has_word_timing = self._transcribe_audio_file(audio_path)
            final_title = yt_title or fetch_youtube_title(video_id)
            return TranscriptResult(
                video_id=video_id,
                title=final_title,
                source=self.name,
                has_word_timing=has_word_timing,
                subtitles=subtitles,
            )
        except (AdapterUnavailableError, TranscriptAdapterError):
            raise
        except Exception as exc:
            raise TranscriptAdapterError(f"faster-whisper STT 실패: {exc}") from exc
        finally:
            if run_dir.exists():
                shutil.rmtree(run_dir, ignore_errors=True)
                print(f"  [임시 파일 정리] {run_dir.name} 임시 오디오 삭제 완료")


def _is_env_truthy(name: str, default: bool = True) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


def extract_transcript_with_fallback(
    url_or_id: str,
    *,
    prefer_word_timing: bool = True,
    supadata_api_key: str | None = None,
    time_offset_sec: float = 0.0,
    enable_stt_fallback: bool | None = None,
    force_stt: bool = False,
    whisper_model: str | None = None,
    whisper_device: str | None = None,
    whisper_compute_type: str | None = None,
) -> TranscriptResult:
    """4단계 어댑터 체인으로 유튜브 영어 자막을 자동 추출합니다.

    기본 순서 (prefer_word_timing=True):
      1. yt-dlp(무쿠키 단일트랙 .json3) — 실제 단어별 밀리초(tOffsetMs) 정밀 코노 타이밍
      2. youtube-transcript-api         — 세그먼트 경계 기반 단어 타이밍 정밀 보간
      3. Supadata API                   — 외부 자막 API 폴백 (SUPADATA_API_KEY 설정 시)
      4. faster-whisper STT             — 자막 비활성화/자동생성 없음(CNN 등) 시 오디오 임시 다운로드 → 음성 인식 자동 폴백
    """
    video_id = extract_youtube_id(url_or_id)
    stt_enabled = (
        _is_env_truthy("STT_FALLBACK_ENABLED", True)
        if enable_stt_fallback is None
        else bool(enable_stt_fallback)
    )

    yt_dlp = YtDlpCookieFreeAdapter(sub_lang="en", sleep_subtitles=3.0)
    yt_api = YouTubeTranscriptApiAdapter()
    supadata = SupadataTranscriptAdapter(api_key=supadata_api_key)
    stt = FasterWhisperSttAdapter(
        model_size=whisper_model,
        device=whisper_device,
        compute_type=whisper_compute_type,
    )

    if force_stt:
        adapters: list[BaseTranscriptAdapter] = [stt]
    else:
        adapters = [yt_dlp, yt_api, supadata] if prefer_word_timing else [yt_api, yt_dlp, supadata]
        if stt_enabled:
            adapters.append(stt)

    errors: list[str] = []
    for adapter in adapters:
        if adapter.name == FasterWhisperSttAdapter.name and not force_stt:
            print(
                "  🎙️ [STT 자동 Fallback] 유튜브 자막 비활성화/미제공으로 확인되어 "
                "오디오 음성 인식(faster-whisper) 단계로 자동 전환합니다..."
            )
        print(f"  [자막 추출] {adapter.name} 시도 중...")
        try:
            result = adapter.fetch(video_id)
            if time_offset_sec and abs(time_offset_sec) >= 1e-6:
                apply_time_offset_to_subtitles(result.subtitles, time_offset_sec)
            if result.source == FasterWhisperSttAdapter.name:
                timing_label = (
                    "음성 인식(STT) 단어별 밀리초 타이밍 (faster-whisper)"
                    if result.has_word_timing
                    else "음성 인식(STT) 세그먼트 타이밍 (faster-whisper)"
                )
            else:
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
