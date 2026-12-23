#!/usr/bin/env python3
"""YouTube 영어 자동 자막(.json3)에서 단어별 시작 시간과 문장별 JSON을 추출하는 스크립트.

사용법:
    python3 extract_words.py "https://www.youtube.com/watch?v=VIDEO_ID"
    python3 extract_words.py  # 터미널에서 URL 직접 입력
    python3 extract_words.py "URL" -o custom_output.json
"""

from __future__ import annotations

import argparse
import html
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

# 문장 끝 마침표로 취급하지 않을 약어 목록
ABBREVIATIONS = {
    "mr.", "mrs.", "ms.", "dr.", "prof.", "sr.", "jr.",
    "st.", "vs.", "etc.", "e.g.", "i.e.", "u.s.", "u.k.",
    "a.m.", "p.m.", "inc.", "ltd.", "corp.", "no.", "fig.",
}

# 긴 문장을 끊을 때 앞에서 끊기 좋은 접속사/절 시작 단어
CLAUSE_STARTERS = {
    "and", "but", "or", "so", "yet", "nor",
    "because", "although", "though", "while", "whereas",
    "when", "whenever", "where", "wherever", "if", "unless",
    "until", "since", "before", "after", "which", "that", "who", "however",
}

TRAILING_PUNCT_RE = re.compile(r"^[.,?!;:%)\]}\"”’]+$")
CONTRACTION_SUFFIX_RE = re.compile(r"^['’](?:s|t|re|ve|ll|m|d)\b", re.IGNORECASE)
INVISIBLE_CHARS_RE = re.compile(r"[\u200b\u200c\u200d\ufeff]")
YOUTUBE_ID_RE = re.compile(
    r"(?:v=|youtu\.be/|youtube\.com/(?:embed|shorts|live)/)([A-Za-z0-9_-]{11})"
)


def extract_video_id_from_url(url: str) -> str:
    """URL에서 11자리 유튜브 영상 ID를 추출합니다(보조 수단)."""
    match = YOUTUBE_ID_RE.search(url)
    return match.group(1) if match else ""


def download_subtitle_json3(url: str, tmpdir: Path) -> tuple[str, str, Path]:
    """yt-dlp로 영어 자동 자막(.json3)과 영상 메타데이터를 임시 디렉토리에 다운로드합니다."""
    if shutil.which("yt-dlp") is None:
        raise RuntimeError(
            "yt-dlp가 설치되어 있지 않습니다. 'pip install yt-dlp' 등으로 먼저 설치해 주세요."
        )

    output_template = str(tmpdir / "%(id)s.%(ext)s")
    cmd = [
        "yt-dlp",
        "--write-auto-sub",
        "--sub-lang",
        "en",
        "--sub-format",
        "json3",
        "--skip-download",
        "--write-info-json",
        "--no-playlist",
        "-o",
        output_template,
        url,
    ]

    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        err_msg = (result.stderr or result.stdout).strip()
        raise RuntimeError(f"yt-dlp 실행 실패:\n{err_msg}")

    # 메타데이터(.info.json)에서 videoId와 title 읽기
    video_id = ""
    title = ""
    info_files = sorted(tmpdir.glob("*.info.json"))
    if info_files:
        with info_files[0].open("r", encoding="utf-8") as f:
            info = json.load(f)
        video_id = str(info.get("id") or "")
        title = str(info.get("title") or "")

    # 다운로드된 .json3 파일 찾기 (en.json3 우선)
    json3_files = sorted(tmpdir.glob("*.en.json3"))
    if not json3_files:
        json3_files = sorted(tmpdir.glob("*.json3"))
    if not json3_files:
        raise FileNotFoundError(
            "영어 자동 자막(.json3) 파일을 찾을 수 없습니다. 해당 영상에 영어 자동 자막이 있는지 확인해 주세요."
        )

    json3_path = json3_files[0]
    if not video_id:
        # 파일명 예: <11자리ID>.en.json3
        video_id = json3_path.name.split(".")[0] or extract_video_id_from_url(url)

    return video_id, title, json3_path


def parse_json3_words(json3_data: dict[str, Any]) -> list[dict[str, Any]]:
    """json3 데이터의 events/segs에서 단어별 텍스트와 시작 시간(초)을 추출합니다."""
    words: list[dict[str, Any]] = []
    events = json3_data.get("events", [])

    for event in events:
        t_start_ms = event.get("tStartMs")
        segs = event.get("segs")
        if t_start_ms is None or not segs:
            continue

        for seg_idx, seg in enumerate(segs):
            raw_text = seg.get("utf8")
            if not raw_text:
                continue

            # HTML 엔티티 복원 및 보이지 않는 문자 제거
            unescaped = INVISIBLE_CHARS_RE.sub("", html.unescape(raw_text))
            has_leading_space = bool(unescaped) and unescaped[0].isspace()

            # 줄바꿈(\n) 및 중복 공백 정리 후 단어 분리
            tokens = unescaped.split()
            if not tokens:
                continue

            t_offset_ms = seg.get("tOffsetMs", 0) or 0
            start_sec = round(max(0, t_start_ms + t_offset_ms) / 1000.0, 2)

            for tok_idx, token in enumerate(tokens):
                # 단독 문장부호나 앞 공백 없는 축약어 접미사는 직전 단어에 결합
                if words and tok_idx == 0 and (
                    TRAILING_PUNCT_RE.match(token)
                    or (
                        seg_idx > 0
                        and not has_leading_space
                        and CONTRACTION_SUFFIX_RE.match(token)
                    )
                ):
                    words[-1]["word"] += token
                    continue

                words.append({"word": token, "time": start_sec})

    return words


def is_sentence_end(word: str) -> bool:
    """단어가 문장 종결 부호(., ?, !)로 끝나는지 판별합니다."""
    cleaned = word.rstrip("\"'”’)]}")
    if not cleaned:
        return False
    if cleaned[-1] in ("?", "!"):
        return True
    if cleaned.endswith("."):
        return cleaned.lower() not in ABBREVIATIONS
    return False


def is_clause_pause(word: str) -> bool:
    """단어가 쉼표/세미콜론/콜론 등 절 구분 부호로 끝나는지 판별합니다."""
    cleaned = word.rstrip("\"'”’)]}")
    return bool(cleaned) and cleaned[-1] in (",", ";", ":", "—", "–")


def build_subtitles(
    words: list[dict[str, Any]],
    min_words: int = 10,
    max_words: int = 14,
) -> list[dict[str, Any]]:
    """단어 리스트를 문장 종결 부호(., ?, !) 또는 10~14단어 기준으로 나눕니다."""
    subtitles: list[dict[str, Any]] = []
    n = len(words)
    i = 0

    while i < n:
        end_limit = min(n, i + max_words)

        # 1) max_words 이내에 문장 종결 부호(., ?, !)가 있으면 거기서 문장을 끊음
        punct_idx = None
        for j in range(i, end_limit):
            if is_sentence_end(words[j]["word"]):
                punct_idx = j
                break

        if punct_idx is not None:
            chunk = words[i : punct_idx + 1]
            i = punct_idx + 1
        elif n - i <= max_words:
            # 2) 남은 단어가 max_words 이하면 그대로 마지막 문장으로 처리
            chunk = words[i:n]
            i = n
        else:
            # 3) 10~14단어 범위 안에서 가장 자연스러운 끊김 지점 선택
            #    직후 1~2단어 뒤에 마침표가 있으면 고아 단어를 피하도록 점수 보정
            near_sentence_end: int | None = None
            for lookahead in range(end_limit, min(n, end_limit + 2)):
                if is_sentence_end(words[lookahead]["word"]):
                    near_sentence_end = lookahead
                    break

            best_len = max_words
            best_score = float("-inf")
            preferred_mid = (min_words + max_words) / 2.0

            for length in range(min_words, max_words + 1):
                split_pos = i + length
                if split_pos >= n:
                    break

                prev_word = words[split_pos - 1]
                next_word = words[split_pos]
                score = 0.0

                # 절 구분 부호(, ; :) 뒤에서 끊기
                if is_clause_pause(prev_word["word"]):
                    score += 100.0

                # 발화 간격(휴지)이 긴 지점에서 끊기
                gap = next_word["time"] - prev_word["time"]
                if gap >= 0.5:
                    score += 60.0 + min(gap * 10.0, 30.0)
                elif gap >= 0.3:
                    score += 20.0

                # 접속사/절 시작 단어 앞에서 끊기
                next_clean = next_word["word"].lower().lstrip("\"'“‘([{")
                if next_clean in CLAUSE_STARTERS:
                    score += 35.0

                # 바로 뒤 문장 끝까지 1~2단어만 남는 경우 패널티
                if near_sentence_end is not None:
                    remaining_to_end = (near_sentence_end + 1) - split_pos
                    if 0 < remaining_to_end < 3:
                        score -= 40.0

                # 동점일 때 10~14의 중앙(12단어) 선호
                score -= abs(length - preferred_mid)

                if score > best_score:
                    best_score = score
                    best_len = length

            chunk = words[i : i + best_len]
            i += best_len

        sentence_en = " ".join(w["word"] for w in chunk)
        subtitles.append(
            {
                "time": chunk[0]["time"],
                "en": sentence_en,
                "ko": "",
                "vocab": [],
                "words": chunk,
            }
        )

    return subtitles


def convert_youtube_to_words_json(
    url: str,
    output_path: Path,
    min_words: int = 10,
    max_words: int = 14,
) -> dict[str, Any]:
    """유튜브 URL에서 자막을 받아 변환하고 JSON 파일로 저장합니다."""
    # TemporaryDirectory를 사용하여 임시 .json3 및 .info.json 파일을 항상 안전하게 삭제
    with tempfile.TemporaryDirectory(prefix="yt_json3_") as tmp_str:
        tmpdir = Path(tmp_str)
        video_id, title, json3_path = download_subtitle_json3(url, tmpdir)

        with json3_path.open("r", encoding="utf-8") as f:
            json3_data = json.load(f)

    words = parse_json3_words(json3_data)
    subtitles = build_subtitles(words, min_words=min_words, max_words=max_words)

    result = {
        "videoId": video_id,
        "title": title,
        "subtitles": subtitles,
    }

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)

    return result


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="유튜브 영어 자동 자막(.json3)을 단어별 시간 포함 JSON으로 변환합니다."
    )
    parser.add_argument(
        "url",
        nargs="?",
        help="유튜브 영상 URL (생략 시 터미널에서 입력받음)",
    )
    parser.add_argument(
        "-o",
        "--output",
        default="output_words.json",
        help="저장할 JSON 파일 경로 (기본값: output_words.json)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    url = (args.url or "").strip()

    if not url:
        try:
            url = input("유튜브 링크를 입력하세요: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n취소되었습니다.", file=sys.stderr)
            return 1

    if not url:
        print("오류: 유튜브 링크가 입력되지 않았습니다.", file=sys.stderr)
        return 1

    output_path = Path(args.output)
    try:
        data = convert_youtube_to_words_json(url, output_path)
    except Exception as exc:
        print(f"오류: {exc}", file=sys.stderr)
        return 1

    print(
        f"완료: '{output_path}' 저장됨 "
        f"(videoId={data['videoId']}, 문장 {len(data['subtitles'])}개)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
