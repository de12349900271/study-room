#!/usr/bin/env python3
"""1회 추출한 YouTube 단어별 타임스탬프 JSON(*_words.json 또는 .json3)을
네트워크 요청 없이 로컬에서 지정된 구간(Part 1~N)으로 분할하는 유틸리티 스크립트.

사용법 예:
    python3 split_video_parts.py dkxgOV609ck_full_words.json \
        --youtube-id dkxgOV609ck \
        --out-dir data \
        --parts "0:487:Part 1 제목" "487:1103:Part 2 제목"
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

# 기존 extract_words.py 파서를 재사용하여 .json3 입력도 바로 지원
from extract_words import build_subtitles, parse_json3_words


def parse_timestamp_to_sec(raw: str) -> int:
    """'08:07', '00:18:23', 또는 '487' 형태를 정수 초로 변환합니다."""
    text = raw.strip()
    if text.isdigit():
        return int(text)
    parts = [int(p) for p in text.split(":")]
    if len(parts) == 2:
        return parts[0] * 60 + parts[1]
    if len(parts) == 3:
        return parts[0] * 3600 + parts[1] * 60 + parts[2]
    raise ValueError(f"지원하지 않는 타임스탬프 형식입니다: {raw!r}")


def load_source_words_data(
    input_path: Path,
    youtube_id: str | None = None,
    min_words: int = 10,
    max_words: int = 14,
) -> dict[str, Any]:
    """*_words.json 또는 YouTube timedtext .json3 원본 파일을 읽어 표준 스키마로 반환합니다."""
    with input_path.open("r", encoding="utf-8") as f:
        data = json.load(f)

    # YouTube raw .json3 (wireMagic / events) 입력인 경우 extract_words.py 파서로 변환
    if isinstance(data, dict) and "events" in data and "subtitles" not in data:
        words = parse_json3_words(data)
        subtitles = build_subtitles(words, min_words=min_words, max_words=max_words)
        return {
            "videoId": youtube_id or input_path.stem,
            "title": youtube_id or input_path.stem,
            "subtitles": subtitles,
        }

    if not isinstance(data, dict) or not isinstance(data.get("subtitles"), list):
        raise ValueError("지원되는 words JSON 또는 YouTube json3 형식이 아닙니다.")

    if youtube_id and not data.get("videoId"):
        data["videoId"] = youtube_id
    return data


def split_subtitles_into_parts(
    source_data: dict[str, Any],
    part_specs: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """원본 subtitles 배열을 [startSec, endSec) 반열린 구간 기준으로 중복·누락 없이 분할합니다."""
    youtube_id = str(source_data.get("youtubeId") or source_data.get("videoId") or "").strip()
    all_subs = list(source_data.get("subtitles") or [])

    results: list[dict[str, Any]] = []
    total_parts = len(part_specs)

    for idx, spec in enumerate(part_specs):
        part_num = idx + 1
        start_sec = int(spec["startSec"])
        end_sec = int(spec["endSec"])
        is_first = idx == 0
        is_last = idx == total_parts - 1

        part_subs: list[dict[str, Any]] = []
        for sub in all_subs:
            t = float(sub.get("time", 0))
            in_lower = True if is_first else (t >= start_sec)
            in_upper = True if is_last else (t < end_sec)
            if in_lower and in_upper:
                part_subs.append(sub)

        part_video_id = spec.get("videoId") or f"{youtube_id}_p{part_num}"
        results.append(
            {
                "videoId": part_video_id,
                "youtubeId": youtube_id,
                "startSec": start_sec,
                "endSec": end_sec,
                "title": spec["title"],
                "subtitles": part_subs,
            }
        )

    # 무결성 검증: 분할 합계 == 원본 문장 수
    merged_count = sum(len(p["subtitles"]) for p in results)
    if merged_count != len(all_subs):
        raise RuntimeError(
            f"분할 문장 수 불일치: 원본 {len(all_subs)}개 != 분할 합계 {merged_count}개"
        )
    return results


def parse_part_spec_arg(raw: str) -> dict[str, Any]:
    """'start:end:title' 형식 문자열을 파트 명세 딕셔너리로 파싱합니다."""
    tokens = raw.split("|") if "|" in raw else raw.split(":", 2)
    if len(tokens) != 3:
        raise ValueError(
            f"파트 지정 형식이 잘못되었습니다: {raw!r} (예: '0|487|제목' 또는 '0:487:제목')"
        )
    return {
        "startSec": parse_timestamp_to_sec(tokens[0]),
        "endSec": parse_timestamp_to_sec(tokens[1]),
        "title": tokens[2].strip(),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="1회 추출한 자막 파일(.json3 또는 *_words.json)을 로컬에서 여러 파트로 분할합니다."
    )
    parser.add_argument("input", help="원본 *_words.json 또는 YouTube timedtext .json3 파일 경로")
    parser.add_argument("--youtube-id", required=True, help="실제 YouTube 11자리 영상 ID")
    parser.add_argument("--out-dir", default="data", help="분할된 파트 JSON 저장 디렉토리 (기본값: data)")
    parser.add_argument(
        "--save-full",
        default=None,
        help="선택: .json3 입력 시 변환된 전체 원본 JSON을 저장할 임시 경로 (Git 밖 권장)",
    )
    parser.add_argument(
        "--parts",
        nargs="+",
        required=True,
        help="파트 구간 목록 ('시작초|종료초|제목' 형식, 예: '00:00:00|00:08:07|[Part 1/4] ...')",
    )
    args = parser.parse_args(argv)

    input_path = Path(args.input)
    source = load_source_words_data(input_path, youtube_id=args.youtube_id)

    if args.save_full:
        full_path = Path(args.save_full)
        full_path.parent.mkdir(parents=True, exist_ok=True)
        with full_path.open("w", encoding="utf-8") as f:
            json.dump(source, f, ensure_ascii=False, indent=2)
        print(f"전체 원본 저장(임시): {full_path} ({len(source['subtitles'])}문장)")

    part_specs = [parse_part_spec_arg(p) for p in args.parts]
    parts = split_subtitles_into_parts(source, part_specs)

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    for part in parts:
        out_path = out_dir / f"{part['videoId']}.json"
        with out_path.open("w", encoding="utf-8") as f:
            json.dump(part, f, ensure_ascii=False, indent=2)
        first_t = part["subtitles"][0]["time"] if part["subtitles"] else 0
        last_t = part["subtitles"][-1]["time"] if part["subtitles"] else 0
        words_cnt = sum(len(s.get("words") or []) for s in part["subtitles"])
        print(
            f"  - {out_path.name}: {len(part['subtitles'])}문장, {words_cnt}단어 "
            f"({first_t:.2f}s ~ {last_t:.2f}s, 구간 {part['startSec']}s~{part['endSec']}s)"
        )

    print(f"총 {len(source['subtitles'])}문장 → {len(parts)}개 파트 분할 완료 (중복·누락 0건)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
