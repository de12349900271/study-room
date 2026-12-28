#!/usr/bin/env python3
"""study-room Firebase 영상 데이터 구조 비교 & 핵심 표현(vocab) 하이라이트 무비용 보정 도구.

특징:
  - 기본 실행 시 Gemini API를 전혀 호출하지 않고(비용 0원),
    Firebase studyRoom/videos에 이미 저장된 핵심 표현(vocab)과 자막(en/words)을 분석·보정합니다.
  - 수정 전 전체 studyRoom/videos 원본을 tools/_backup_videos_<timestamp>.json에 자동 백업합니다.

사용법:
  # 1) 전체 영상 구조 비교 + 기존 저장 데이터로 즉시 보정 (Gemini 호출 없음)
  python tools/fix_vocab_highlights.py

  # 2) 특정 영상(예: js9Q337i6yI_p1~p5)만 집중 비교/보정
  python tools/fix_vocab_highlights.py --video-prefix js9Q337i6yI

  # 3) 수정 없이 기존 영상 vs 새 영상 Firebase 구조 차이만 진단 출력
  python tools/fix_vocab_highlights.py --inspect-only

  # 4) (선택) Firebase에 vocab 배열 자체가 완전히 0개로 비어 있는 영상만
  #    기존 ko 번역은 그대로 두고 vocab만 보충하고 싶을 때
  python tools/fix_vocab_highlights.py --video-prefix js9Q337i6yI --fill-missing-vocab
"""

from __future__ import annotations

import argparse
import copy
import datetime
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from add_video import (  # noqa: E402
    DEFAULT_GEMINI_MODEL,
    _call_gemini_json,
    _extract_gemini_rows,
    align_vocab_word_to_en,
    build_firebase_client_from_env,
    clean_subtitle_text,
    normalize_match_token,
    normalize_vocab_entries,
)

HTML_ENTITY_RE = re.compile(r"&(?:#\d+|#x[0-9a-fA-F]+|[a-zA-Z]+);")
VOCAB_CONTAINER_KEYS = ("vocab", "vocabulary", "expressions", "keywords")


def _as_list(raw: Any) -> list[Any]:
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict):
        return [
            v
            for _, v in sorted(
                raw.items(),
                key=lambda kv: (0, int(kv[0])) if str(kv[0]).isdigit() else (1, str(kv[0])),
            )
        ]
    return []


def _get_effective_word_tokens(seg: dict[str, Any]) -> list[str]:
    raw_words = _as_list(seg.get("words"))
    if raw_words:
        toks = []
        for w in raw_words:
            if isinstance(w, dict):
                label = w.get("word", w.get("text", w.get("w", "")))
                s = str(label or "").strip()
                if s:
                    toks.append(s)
        if toks:
            return toks
    return str(seg.get("en") or "").strip().split()


def _exact_matches_in_tokens(word_str: str, tokens: list[str]) -> bool:
    """index.html의 matchVocabRangesInWords() Pass 1(공백 단위 정확 일치) 시뮬레이션."""
    norm_words = [normalize_match_token(t) for t in tokens]
    phrase_tokens = [normalize_match_token(t) for t in str(word_str or "").replace("\u2018", "'").replace("\u2019", "'").split()]
    phrase_tokens = [t for t in phrase_tokens if t]
    m = len(phrase_tokens)
    n = len(norm_words)
    if m == 0 or m > n:
        return False
    for i in range(n - m + 1):
        if norm_words[i : i + m] == phrase_tokens:
            return True
    return False


def inspect_video(video: dict[str, Any]) -> dict[str, Any]:
    """단일 영상 엔트리의 Firebase 스키마와 하이라이트 매칭률을 진단합니다."""
    vid = str(video.get("videoId") or "(unknown)")
    subs = _as_list(video.get("subtitles"))
    sub_keys: set[str] = set()
    vocab_item_keys: set[str] = set()

    subs_with_vocab = 0
    total_vocab = 0
    exact_matched = 0
    unmatched = 0
    non_array_vocab = 0
    alias_vocab_container = 0
    alias_vocab_fields = 0
    html_entity_subs = 0
    words_en_mismatch = 0
    samples_unmatched: list[dict[str, str]] = []

    for idx, seg in enumerate(subs):
        if not isinstance(seg, dict):
            continue
        sub_keys.update(seg.keys())
        en_raw = str(seg.get("en") or "")
        if HTML_ENTITY_RE.search(en_raw):
            html_entity_subs += 1

        tokens = _get_effective_word_tokens(seg)
        if isinstance(seg.get("words"), list) and seg["words"]:
            joined_words = " ".join(tokens)
            if HTML_ENTITY_RE.search(joined_words):
                html_entity_subs += 1
            if clean_subtitle_text(joined_words).lower() != clean_subtitle_text(en_raw).lower():
                words_en_mismatch += 1

        raw_vocab = seg.get("vocab")
        if raw_vocab is None:
            for alt_k in VOCAB_CONTAINER_KEYS[1:]:
                if seg.get(alt_k) is not None:
                    raw_vocab = seg.get(alt_k)
                    alias_vocab_container += 1
                    break

        if raw_vocab is not None and not isinstance(raw_vocab, list):
            non_array_vocab += 1

        vocab_items = _as_list(raw_vocab)
        valid_in_sub = 0
        for v in vocab_items:
            if not isinstance(v, dict):
                continue
            vocab_item_keys.update(v.keys())
            if not v.get("word") and any(v.get(k) for k in ("expression", "term", "phrase", "idiom")):
                alias_vocab_fields += 1
            if not v.get("meaning") and any(v.get(k) for k in ("ko", "definition", "korean", "translation")):
                alias_vocab_fields += 1
            w = str(
                v.get("word")
                or v.get("expression")
                or v.get("term")
                or v.get("phrase")
                or v.get("idiom")
                or ""
            ).strip()
            if not w:
                continue
            valid_in_sub += 1
            total_vocab += 1
            if _exact_matches_in_tokens(w, tokens):
                exact_matched += 1
            else:
                unmatched += 1
                if len(samples_unmatched) < 5:
                    samples_unmatched.append({"idx": str(idx), "word": w, "en": en_raw[:95]})
        if valid_in_sub > 0:
            subs_with_vocab += 1

    return {
        "videoId": vid,
        "title": str(video.get("title") or ""),
        "topKeys": sorted(video.keys()),
        "subKeys": sorted(sub_keys),
        "vocabItemKeys": sorted(vocab_item_keys),
        "subCount": len(subs),
        "subsWithVocab": subs_with_vocab,
        "totalVocab": total_vocab,
        "exactMatched": exact_matched,
        "unmatched": unmatched,
        "nonArrayVocab": non_array_vocab,
        "aliasVocabContainer": alias_vocab_container,
        "aliasVocabFields": alias_vocab_fields,
        "htmlEntityHits": html_entity_subs,
        "wordsEnMismatch": words_en_mismatch,
        "samplesUnmatched": samples_unmatched,
    }


def repair_video_no_gemini(video: dict[str, Any]) -> tuple[dict[str, Any], dict[str, int]]:
    """Gemini 호출 없이 기존 Firebase 저장 데이터만으로 스키마·텍스트·vocab 정렬을 보정합니다."""
    out = copy.deepcopy(video)
    raw_subs = _as_list(out.get("subtitles"))
    repaired_subs: list[dict[str, Any]] = []

    stats = {
        "subs_cleaned": 0,
        "words_cleaned": 0,
        "vocab_realigned": 0,
        "vocab_container_fixed": 0,
        "vocab_preserved_unaligned": 0,
    }

    for seg in raw_subs:
        if not isinstance(seg, dict):
            continue
        new_seg = copy.deepcopy(seg)

        # 1) en 텍스트 HTML 엔티티/따옴표 정리
        orig_en = str(seg.get("en") or "")
        clean_en = clean_subtitle_text(orig_en)
        if clean_en != orig_en:
            new_seg["en"] = clean_en
            stats["subs_cleaned"] += 1

        # 2) words 배열 토큰 정리 (기존 time 값 100% 보존)
        raw_words = seg.get("words")
        if raw_words is not None:
            words_list = _as_list(raw_words)
            cleaned_words: list[dict[str, Any]] = []
            words_changed = not isinstance(raw_words, list)
            for w in words_list:
                if not isinstance(w, dict):
                    words_changed = True
                    continue
                raw_label = w.get("word", w.get("text", w.get("w", "")))
                clean_label = clean_subtitle_text(raw_label)
                raw_time = w.get("time", w.get("t", w.get("start", seg.get("time", 0.0))))
                try:
                    t_val = round(max(0.0, float(raw_time)), 2)
                except (TypeError, ValueError):
                    t_val = round(max(0.0, float(seg.get("time", 0.0) or 0.0)), 2)
                if not clean_label:
                    words_changed = True
                    continue
                if clean_label != raw_label or "word" not in w or "time" not in w:
                    words_changed = True
                cleaned_words.append({"word": clean_label, "time": t_val})
            if cleaned_words:
                new_seg["words"] = cleaned_words
                if words_changed:
                    stats["words_cleaned"] += 1

        # 3) vocab 컨테이너(배열/객체맵/별칭 키) 및 vocab[].word 원문 토큰 정렬
        raw_vocab = seg.get("vocab")
        used_alt_key = None
        if raw_vocab is None:
            for alt_k in VOCAB_CONTAINER_KEYS[1:]:
                if seg.get(alt_k) is not None:
                    raw_vocab = seg.get(alt_k)
                    used_alt_key = alt_k
                    break

        if used_alt_key:
            new_seg.pop(used_alt_key, None)
            stats["vocab_container_fixed"] += 1
        elif raw_vocab is not None and not isinstance(raw_vocab, list):
            stats["vocab_container_fixed"] += 1

        vocab_items = _as_list(raw_vocab)
        aligned_vocab = normalize_vocab_entries(vocab_items, clean_en, max_items=6)

        # 만약 기존 저장된 vocab 중 원문에 정렬되지 않은 항목이 있어도 데이터를 삭제하지 않고 안전 보존
        aligned_lower = {v["word"].lower() for v in aligned_vocab}
        for v in vocab_items:
            if not isinstance(v, dict):
                continue
            raw_w = clean_subtitle_text(
                v.get("word") or v.get("expression") or v.get("term") or v.get("phrase") or v.get("idiom") or ""
            )
            raw_m = clean_subtitle_text(
                v.get("meaning") or v.get("ko") or v.get("definition") or v.get("korean") or v.get("translation") or ""
            )
            raw_n = clean_subtitle_text(
                v.get("note") or v.get("explanation") or v.get("usage") or v.get("nuance") or v.get("desc") or ""
            )
            if not raw_w or not raw_m:
                continue
            already_aligned = align_vocab_word_to_en(raw_w, clean_en)
            if already_aligned and already_aligned.lower() in aligned_lower:
                if already_aligned != raw_w:
                    stats["vocab_realigned"] += 1
                continue
            if raw_w.lower() not in aligned_lower:
                aligned_lower.add(raw_w.lower())
                aligned_vocab.append({"word": raw_w, "meaning": raw_m, "note": raw_n or raw_m})
                stats["vocab_preserved_unaligned"] += 1

        new_seg["vocab"] = aligned_vocab
        repaired_subs.append(new_seg)

    out["subtitles"] = repaired_subs
    return out, stats


def fill_missing_vocab_only(
    video: dict[str, Any],
    *,
    api_key: str,
    model: str = DEFAULT_GEMINI_MODEL,
    chunk_size: int = 50,
) -> tuple[dict[str, Any], int]:
    """(선택 옵션 --fill-missing-vocab) 기존 ko 번역은 100% 유지한 채 비어 있는 vocab만 추출합니다."""
    if not api_key:
        raise ValueError("GEMINI_API_KEY가 필요합니다 (--fill-missing-vocab 옵션 사용 시).")
    out = copy.deepcopy(video)
    subs = _as_list(out.get("subtitles"))
    title = str(out.get("title") or out.get("videoId") or "")
    added_total = 0

    for start_i in range(0, len(subs), chunk_size):
        end_i = min(len(subs), start_i + chunk_size)
        chunk = [
            {"idx": i, "en": clean_subtitle_text(subs[i].get("en", "")), "ko": str(subs[i].get("ko") or "")}
            for i in range(start_i, end_i)
            if isinstance(subs[i], dict)
        ]
        prompt = f"""You are an English coach for Korean learners.
Video title: {title}

For each item below, DO NOT translate or change `ko`. ONLY extract 0 to 2 useful English vocabulary/idiom items per sentence.
Strict rules:
1. Return ONLY a JSON array of objects: {{"idx": <int>, "vocab": [{{"word": "<EXACT inflected whole word(s) from en>", "meaning": "<short Korean meaning>", "note": "<1-line Korean nuance>"}}]}}
2. Put 1-2 genuinely useful words/idioms on roughly 45-60% of lines; use `[]` on short filler lines.
3. `vocab[].word` MUST copy the EXACT inflected whole-word span from `en` (never lemmatize).

Items:
{json.dumps(chunk, ensure_ascii=False)}
"""
        print(f"  [vocab 보충] {out.get('videoId')} ({start_i + 1}~{end_i}/{len(subs)}문장)...")
        raw_resp = _call_gemini_json(prompt, api_key=api_key, model=model)
        rows = _extract_gemini_rows(raw_resp)
        for row in rows:
            if "idx" not in row:
                continue
            r_idx = int(row["idx"])
            if not (start_i <= r_idx < end_i):
                continue
            existing_v = _as_list(subs[r_idx].get("vocab"))
            if existing_v:
                continue
            raw_v = row.get("vocab") or row.get("vocabulary") or row.get("expressions") or []
            clean_v = normalize_vocab_entries(raw_v, clean_subtitle_text(subs[r_idx].get("en", "")), max_items=2)
            if clean_v:
                subs[r_idx]["vocab"] = clean_v
                added_total += len(clean_v)

    out["subtitles"] = subs
    return out, added_total


def print_inspection_report(reports: list[dict[str, Any]], target_prefix: str = "") -> None:
    print("\n================ Firebase studyRoom/videos 구조 & 하이라이트 진단 ================")
    working_refs = [r for r in reports if r["exactMatched"] > 0 and (not target_prefix or not r["videoId"].startswith(target_prefix))]
    if working_refs:
        ref = working_refs[0]
        print(
            f"[기준 정상 영상] {ref['videoId']} | topKeys={ref['topKeys']} | "
            f"subKeys={ref['subKeys']} | vocabKeys={ref['vocabItemKeys']}"
        )
        print(
            f"  → {ref['subCount']}문장 중 vocab 보유 {ref['subsWithVocab']}문장, "
            f"총 표현 {ref['totalVocab']}개 (정확 하이라이트 매칭 {ref['exactMatched']}개 / 불일치 {ref['unmatched']}개)"
        )
    print("-" * 82)
    for r in reports:
        if target_prefix and not r["videoId"].startswith(target_prefix):
            continue
        status = "✅ 정상" if (r["totalVocab"] > 0 and r["unmatched"] == 0 and r["htmlEntityHits"] == 0) else "⚠️ 점검필요"
        if r["totalVocab"] == 0:
            status = "❌ vocab 0개"
        print(
            f"{status} {r['videoId']:20s} | 문장 {r['subCount']:3d} | vocab보유 {r['subsWithVocab']:3d} | "
            f"표현 {r['totalVocab']:3d} (매칭 {r['exactMatched']:3d} / 불일치 {r['unmatched']:3d}) | "
            f"HTML엔티티 {r['htmlEntityHits']} | 비배열 {r['nonArrayVocab']} | 별칭키 {r['aliasVocabContainer'] + r['aliasVocabFields']}"
        )
        if r["samplesUnmatched"]:
            for s in r["samplesUnmatched"][:3]:
                print(f"    └ 불일치 예시 [#{s['idx']}] word=\"{s['word']}\" | en=\"{s['en']}\"")
    print("=" * 82)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Firebase studyRoom/videos 핵심 표현(vocab) 구조 진단 및 무비용 하이라이트 보정 도구"
    )
    parser.add_argument(
        "--video-prefix",
        default="",
        help="특정 videoId 접두사만 대상 지정 (예: js9Q337i6yI). 비우면 전체 영상 검사/보정",
    )
    parser.add_argument("--inspect-only", action="store_true", help="Firebase 수정 없이 구조 비교·진단만 출력")
    parser.add_argument("--dry-run", action="store_true", help="보정 결과 미리보기만 출력하고 Firebase에 저장하지 않음")
    parser.add_argument(
        "--fill-missing-vocab",
        action="store_true",
        help="(선택) vocab 자체가 0개로 비어 있는 대상 영상만 기존 ko를 유지한 채 Gemini로 vocab만 보충",
    )
    args = parser.parse_args(argv)

    fb = build_firebase_client_from_env()
    print("☁️ Firebase studyRoom/videos 불러오는 중...")
    raw_videos = fb._request("GET", "studyRoom/videos")
    videos = [v for v in _as_list(raw_videos) if isinstance(v, dict) and v.get("videoId")]
    if not videos:
        print("❌ Firebase studyRoom/videos에서 영상을 찾지 못했습니다.", file=sys.stderr)
        return 1

    before_reports = [inspect_video(v) for v in videos]
    print_inspection_report(before_reports, target_prefix=args.video_prefix)

    if args.inspect_only:
        return 0

    repaired_videos: list[dict[str, Any]] = []
    any_changed = False
    empty_vocab_targets: list[str] = []

    gemini_api_key = os.getenv("GEMINI_API_KEY", "").strip()
    gemini_model = os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL).strip() or DEFAULT_GEMINI_MODEL

    for v, before in zip(videos, before_reports):
        vid = str(v.get("videoId") or "")
        is_target = (not args.video_prefix) or vid.startswith(args.video_prefix)
        if not is_target:
            repaired_videos.append(v)
            continue

        fixed_v, stats = repair_video_no_gemini(v)
        after = inspect_video(fixed_v)

        if after["totalVocab"] == 0 and after["subCount"] > 0:
            if args.fill_missing_vocab:
                fixed_v, added = fill_missing_vocab_only(
                    fixed_v, api_key=gemini_api_key, model=gemini_model
                )
                after = inspect_video(fixed_v)
                print(f"  ✨ {vid}: 빈 vocab 보충 완료 (+{added}개, 매칭 {after['exactMatched']}개)")
            else:
                empty_vocab_targets.append(vid)

        if fixed_v != v:
            any_changed = True
            delta_match = after["exactMatched"] - before["exactMatched"]
            print(
                f"🔧 보정됨 [{vid}]: 매칭 {before['exactMatched']} → {after['exactMatched']} "
                f"({delta_match:+d}) | 텍스트정리 {stats['subs_cleaned']} | "
                f"words정리 {stats['words_cleaned']} | vocab원문정렬 {stats['vocab_realigned']} | "
                f"구조정규화 {stats['vocab_container_fixed']}"
            )
        repaired_videos.append(fixed_v)

    if empty_vocab_targets:
        print("\n⚠️ 안내: 아래 영상은 Firebase에 저장된 핵심 표현(vocab) 데이터 자체가 0개입니다:")
        print("   " + ", ".join(empty_vocab_targets))
        print("   기존 한국어 번역(ko)은 유지한 채 vocab만 채우려면 아래 명령을 실행하세요:")
        prefix_hint = args.video_prefix or empty_vocab_targets[0].split("_p")[0]
        print(f"   python tools/fix_vocab_highlights.py --video-prefix {prefix_hint} --fill-missing-vocab")

    if not any_changed:
        print("\n✅ Firebase 데이터에 추가로 보정할 스키마/정렬 불일치가 없습니다.")
        return 0

    if args.dry_run:
        print("\n[Dry-Run] 실제 Firebase 저장은 건너뛰었습니다.")
        return 0

    # 안전 백업 저장 (gitignore 대상)
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = TOOLS_DIR / f"_backup_videos_{ts}.json"
    backup_path.write_text(json.dumps(videos, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n💾 원본 백업 저장 완료: {backup_path}")

    fb._request(
        "PATCH",
        "studyRoom",
        json_body={
            "videos": repaired_videos,
            "updatedAt": int(time.time() * 1000),
        },
    )
    print("✅ Firebase studyRoom/videos 마이그레이션 반영 완료! (앱을 새로고침하면 즉시 반영됩니다)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
