#!/usr/bin/env python3
"""YouTube 영어 자막(자동 + 공식, .json3)에서 단어별 시작 시간과 문장별 JSON을 추출하는 스크립트.

사용법:
    python3 extract_words.py "https://www.youtube.com/watch?v=VIDEO_ID"
    python3 extract_words.py  # 터미널에서 URL 직접 입력
    python3 extract_words.py "URL" -o custom_output.json
    python3 extract_words.py "URL" --cookies-from-browser chrome --sleep-subtitles 5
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

DEFAULT_SUB_LANG = "en.*"
DEFAULT_SLEEP_SUBTITLES = 3.0


def extract_video_id_from_url(url: str) -> str:
    """URL에서 11자리 유튜브 영상 ID를 추출합니다(보조 수단)."""
    match = YOUTUBE_ID_RE.search(url)
    return match.group(1) if match else ""


def _lang_priority(json3_path: Path) -> int:
    """파일명(<id>.<lang>.json3)에서 언어 코드 우선순위를 계산합니다."""
    parts = json3_path.name.split(".")
    lang = parts[-2].lower() if len(parts) >= 3 else ""
    if lang == "en-orig":
        return 5
    if lang == "en":
        return 4
    if lang == "en-us":
        return 3
    if lang == "en-gb":
        return 2
    if lang.startswith("en"):
        return 1
    return 0


def select_best_json3(json3_files: list[Path]) -> tuple[Path, dict[str, Any], bool]:
    """여러 .json3 파일 중 단어별 tOffsetMs가 포함된 영어 자막을 우선 선택합니다."""
    best_score: tuple[int, int, int, int] = (-1, -1, -1, -1)
    best_choice: tuple[Path, dict[str, Any], bool] | None = None

    for path in json3_files:
        try:
            with path.open("r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            continue

        events = data.get("events", [])
        if not isinstance(events, list):
            continue

        offset_seg_count = 0
        text_seg_count = 0
        for ev in events:
            segs = ev.get("segs")
            if not segs:
                continue
            for seg in segs:
                utf8 = seg.get("utf8")
                if utf8 and utf8.strip():
                    text_seg_count += 1
                    if seg.get("tOffsetMs") is not None:
                        offset_seg_count += 1

        if text_seg_count == 0:
            continue

        has_word_timing = offset_seg_count > 0
        score = (1 if has_word_timing else 0, _lang_priority(path), offset_seg_count, text_seg_count)
        if score > best_score:
            best_score = score
            best_choice = (path, data, has_word_timing)

    if best_choice is None:
        raise FileNotFoundError(
            "유효한 텍스트가 들어 있는 영어 자막(.json3) 파일을 찾지 못했습니다."
        )
    return best_choice


def download_subtitle_json3(
    url: str,
    tmpdir: Path,
    *,
    sub_lang: str = DEFAULT_SUB_LANG,
    sleep_subtitles: float = DEFAULT_SLEEP_SUBTITLES,
    cookies_from_browser: str | None = None,
    cookies: str | None = None,
) -> tuple[str, str, Path, dict[str, Any], bool]:
    """yt-dlp로 영어 자동/공식 자막(.json3)과 영상 메타데이터를 임시 디렉토리에 다운로드합니다."""
    if shutil.which("yt-dlp") is None:
        raise RuntimeError(
            "yt-dlp가 설치되어 있지 않습니다. 'pip install yt-dlp' 등으로 먼저 설치해 주세요."
        )

    output_template = str(tmpdir / "%(id)s.%(ext)s")
    cmd = [
        "yt-dlp",
        "--write-auto-sub",
        "--write-sub",
        "--sub-lang",
        sub_lang,
        "--sub-format",
        "json3",
        "--skip-download",
        "--write-info-json",
        "--no-playlist",
    ]

    if sleep_subtitles and sleep_subtitles > 0:
        sleep_val = str(int(sleep_subtitles) if float(sleep_subtitles).is_integer() else sleep_subtitles)
        cmd.extend(["--sleep-subtitles", sleep_val, "--sleep-requests", "1"])

    if cookies_from_browser:
        cmd.extend(["--cookies-from-browser", cookies_from_browser])

    if cookies:
        cmd.extend(["--cookies", cookies])

    cmd.extend(["-o", output_template, url])

    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )

    json3_files = sorted(tmpdir.glob("*.json3"))

    if result.returncode != 0 and not json3_files:
        err_msg = (result.stderr or result.stdout).strip()
        hint = ""
        lower_err = err_msg.lower()
        if "429" in lower_err or "too many requests" in lower_err or "not a bot" in lower_err or "sign in" in lower_err:
            hint = (
                "\n\n[팁] 유튜브 429/봇 확인 차단이 발생한 경우 아래처럼 브라우저 쿠키와 대기 시간을 함께 사용해 보세요:\n"
                "  python3 extract_words.py \"URL\" --cookies-from-browser chrome --sleep-subtitles 5"
            )
        raise RuntimeError(f"yt-dlp 실행 실패:\n{err_msg}{hint}")

    if result.returncode != 0 and json3_files:
        print(
            "경고: 일부 자막 트랙 다운로드 중 오류가 있었지만, 성공적으로 받은 .json3 파일로 계속 진행합니다.",
            file=sys.stderr,
        )

    # 메타데이터(.info.json)에서 videoId와 title 읽기
    video_id = ""
    title = ""
    info_files = sorted(tmpdir.glob("*.info.json"))
    if info_files:
        with info_files[0].open("r", encoding="utf-8") as f:
            info = json.load(f)
        video_id = str(info.get("id") or "")
        title = str(info.get("title") or "")

    if not json3_files:
        raise FileNotFoundError(
            f"영어 자막(.json3) 파일을 찾을 수 없습니다 (검색 언어: {sub_lang}). "
            "해당 영상에 영어 자동/공식 자막이 있는지 확인하거나 --cookies-from-browser 옵션을 시도해 주세요."
        )

    json3_path, json3_data, has_word_timing = select_best_json3(json3_files)
    if not video_id:
        # 파일명 예: <11자리ID>.en.json3
        video_id = json3_path.name.split(".")[0] or extract_video_id_from_url(url)

    return video_id, title, json3_path, json3_data, has_word_timing


def parse_json3_words(json3_data: dict[str, Any]) -> list[dict[str, Any]]:
    """json3 데이터의 events/segs에서 단어별 텍스트와 시작 시간(초)을 추출합니다."""
    words: list[dict[str, Any]] = []
    events = json3_data.get("events", [])

    for event in events:
        t_start_ms = event.get("tStartMs")
        segs = event.get("segs")
        if t_start_ms is None or not segs:
            continue

        d_duration_ms = event.get("dDurationMs") or 0
        event_has_offsets = any(seg.get("tOffsetMs") is not None for seg in segs)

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
            base_ms = max(0, t_start_ms + t_offset_ms)

            # 공식(수동) 자막처럼 tOffsetMs 없이 한 seg에 여러 단어가 들어온 경우 dDurationMs 기준으로 부드럽게 보간
            should_interpolate = (
                not event_has_offsets
                and len(segs) == 1
                and len(tokens) > 1
                and isinstance(d_duration_ms, (int, float))
                and d_duration_ms > 0
            )
            total_weight = sum(max(len(t), 1) for t in tokens) if should_interpolate else 1
            acc_weight = 0

            for tok_idx, token in enumerate(tokens):
                if should_interpolate:
                    tok_ms = base_ms + (d_duration_ms * (acc_weight / total_weight))
                    acc_weight += max(len(token), 1)
                else:
                    tok_ms = base_ms

                start_sec = round(max(0.0, tok_ms) / 1000.0, 2)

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
    *,
    sub_lang: str = DEFAULT_SUB_LANG,
    sleep_subtitles: float = DEFAULT_SLEEP_SUBTITLES,
    cookies_from_browser: str | None = None,
    cookies: str | None = None,
) -> dict[str, Any]:
    """유튜브 URL에서 자막을 받아 변환하고 JSON 파일로 저장합니다."""
    # TemporaryDirectory를 사용하여 임시 .json3 및 .info.json 파일을 항상 안전하게 삭제
    with tempfile.TemporaryDirectory(prefix="yt_json3_") as tmp_str:
        tmpdir = Path(tmp_str)
        video_id, title, json3_path, json3_data, has_word_timing = download_subtitle_json3(
            url,
            tmpdir,
            sub_lang=sub_lang,
            sleep_subtitles=sleep_subtitles,
            cookies_from_browser=cookies_from_browser,
            cookies=cookies,
        )
        selected_name = json3_path.name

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

    timing_mode = "단어별 정밀 타임스탬프" if has_word_timing else "공식 자막 단어 시간 보간"
    print(f"선택된 자막 트랙: {selected_name} ({timing_mode})")

    return result


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="유튜브 영어 자막(자동/공식 .json3)을 단어별 시간 포함 JSON으로 변환합니다."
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
    parser.add_argument(
        "--sub-lang",
        default=DEFAULT_SUB_LANG,
        help=f"yt-dlp --sub-lang 패턴 (기본값: {DEFAULT_SUB_LANG}, 예: en,en-US,en-GB,en-orig)",
    )
    parser.add_argument(
        "--sleep-subtitles",
        type=float,
        default=DEFAULT_SLEEP_SUBTITLES,
        help="자막 다운로드 전 대기 시간(초) — 429 차단 방지용 (기본값: 3, 0이면 비활성화)",
    )
    parser.add_argument(
        "--cookies-from-browser",
        default=None,
        help="브라우저 로그인 쿠키 사용 (예: chrome, edge, firefox, safari, brave, chrome:Default)",
    )
    parser.add_argument(
        "--cookies",
        default=None,
        help="Netscape 형식 cookies.txt 파일 경로 (선택)",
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
        data = convert_youtube_to_words_json(
            url,
            output_path,
            sub_lang=args.sub_lang,
            sleep_subtitles=args.sleep_subtitles,
            cookies_from_browser=args.cookies_from_browser,
            cookies=args.cookies,
        )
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
