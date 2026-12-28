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
import html
import json
import math
import os
import re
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

_WHITESPACE_RE = re.compile(r"\s+")
_EDGE_NON_ALNUM_RE = re.compile(r"^[^a-zA-Z0-9]+|[^a-zA-Z0-9]+$")

# 불규칙 동사/표현 원형↔변화형 매핑 (구동사·숙어 원문 정확 정렬용)
_IRREGULAR_GROUPS: tuple[tuple[str, ...], ...] = (
    ("be", "am", "is", "are", "was", "were", "been", "being"),
    ("begin", "began", "begun", "beginning"),
    ("break", "broke", "broken", "breaking"),
    ("bring", "brought", "bringing"),
    ("build", "built", "building"),
    ("buy", "bought", "buying"),
    ("catch", "caught", "catching"),
    ("choose", "chose", "chosen", "choosing"),
    ("come", "came", "coming"),
    ("cut", "cutting"),
    ("deal", "dealt", "dealing"),
    ("do", "does", "did", "done", "doing"),
    ("draw", "drew", "drawn", "drawing"),
    ("drive", "drove", "driven", "driving"),
    ("eat", "ate", "eaten", "eating"),
    ("fall", "fell", "fallen", "falling"),
    ("feel", "felt", "feeling"),
    ("fight", "fought", "fighting"),
    ("find", "found", "finding"),
    ("fly", "flew", "flown", "flying"),
    ("forget", "forgot", "forgotten", "forgetting"),
    ("freeze", "froze", "frozen", "freezing"),
    ("get", "got", "gotten", "getting"),
    ("give", "gave", "given", "giving"),
    ("go", "goes", "went", "gone", "going"),
    ("grow", "grew", "grown", "growing"),
    ("have", "has", "had", "having"),
    ("hear", "heard", "hearing"),
    ("hide", "hid", "hidden", "hiding"),
    ("hold", "held", "holding"),
    ("keep", "kept", "keeping"),
    ("know", "knew", "known", "knowing"),
    ("lay", "laid", "laying"),
    ("lead", "led", "leading"),
    ("leave", "left", "leaving"),
    ("lend", "lent", "lending"),
    ("let", "letting"),
    ("lie", "lay", "lain", "lying"),
    ("lose", "lost", "losing"),
    ("make", "made", "making"),
    ("mean", "meant", "meaning"),
    ("meet", "met", "meeting"),
    ("pay", "paid", "paying"),
    ("put", "putting"),
    ("rise", "rose", "risen", "rising"),
    ("run", "ran", "running"),
    ("say", "said", "saying"),
    ("see", "saw", "seen", "seeing"),
    ("seek", "sought", "seeking"),
    ("sell", "sold", "selling"),
    ("send", "sent", "sending"),
    ("set", "setting"),
    ("shake", "shook", "shaken", "shaking"),
    ("shoot", "shot", "shooting"),
    ("show", "showed", "shown", "showing"),
    ("shrink", "shrank", "shrunk", "shrinking"),
    ("shut", "shutting"),
    ("sing", "sang", "sung", "singing"),
    ("sink", "sank", "sunk", "sinking"),
    ("sit", "sat", "sitting"),
    ("sleep", "slept", "sleeping"),
    ("slide", "slid", "sliding"),
    ("speak", "spoke", "spoken", "speaking"),
    ("spend", "spent", "spending"),
    ("stand", "stood", "standing"),
    ("steal", "stole", "stolen", "stealing"),
    ("stick", "stuck", "sticking"),
    ("strike", "struck", "striking"),
    ("swear", "swore", "sworn", "swearing"),
    ("sweep", "swept", "sweeping"),
    ("take", "took", "taken", "taking"),
    ("teach", "taught", "teaching"),
    ("tear", "tore", "torn", "tearing"),
    ("tell", "told", "telling"),
    ("think", "thought", "thinking"),
    ("throw", "threw", "thrown", "throwing"),
    ("understand", "understood", "understanding"),
    ("wake", "woke", "woken", "waking"),
    ("wear", "wore", "worn", "wearing"),
    ("win", "won", "winning"),
    ("withdraw", "withdrew", "withdrawn", "withdrawing"),
    ("write", "wrote", "written", "writing"),
)
_IRREGULAR_LEMMA_MAP: dict[str, str] = {}
for _grp in _IRREGULAR_GROUPS:
    _root = _grp[0]
    for _form in _grp:
        _IRREGULAR_LEMMA_MAP[_form] = _root


def clean_subtitle_text(raw: Any) -> str:
    """HTML 엔티티(&#39; 등)와 스마트 따옴표·중복 공백을 표준 ASCII 텍스트로 정리합니다."""
    s = html.unescape(str(raw or ""))
    s = s.replace("\u2018", "'").replace("\u2019", "'")
    s = s.replace("\u201c", '"').replace("\u201d", '"')
    s = s.replace("\u00a0", " ")
    return _WHITESPACE_RE.sub(" ", s).strip()


def normalize_match_token(raw: Any) -> str:
    """index.html의 normalizeMatchToken()과 동일한 기준으로 단어 토큰을 정규화합니다."""
    s = clean_subtitle_text(raw).lower()
    return _EDGE_NON_ALNUM_RE.sub("", s).strip()


def _strip_outer_punct(text: str) -> str:
    return _EDGE_NON_ALNUM_RE.sub("", clean_subtitle_text(text)).strip()


def _is_inflection_pair(base: str, form: str) -> bool:
    if base == form:
        return True
    if len(base) < 3 or len(form) < 3:
        return False
    # 소유격('s) 허용
    if form == f"{base}'s" or form == f"{base}s'":
        return True
    # 불규칙 동사군 일치
    r_base = _IRREGULAR_LEMMA_MAP.get(base)
    r_form = _IRREGULAR_LEMMA_MAP.get(form)
    if r_base and r_base == r_form:
        return True
    # 규칙 활용 (s, es, d, ed, ing, er, est)
    if form in (f"{base}s", f"{base}es", f"{base}d", f"{base}ed", f"{base}ing", f"{base}er", f"{base}est"):
        return True
    if base.endswith("e") and len(base) >= 4:
        stem = base[:-1]
        if form in (f"{stem}ing", f"{stem}ed", f"{stem}er", f"{stem}est"):
            return True
    if base.endswith("y") and len(base) >= 4 and base[-2] not in "aeiou":
        stem = base[:-1]
        if form in (f"{stem}ies", f"{stem}ied", f"{stem}ier", f"{stem}iest"):
            return True
    if len(base) >= 3 and base[-1] in "bdfgklmnprtz" and base[-2] in "aeiou":
        doubled = base + base[-1]
        if form in (f"{doubled}ing", f"{doubled}ed", f"{doubled}er", f"{doubled}est"):
            return True
    return False


def _tokens_match_flexible(en_tok: str, vocab_tok: str) -> bool:
    if not en_tok or not vocab_tok:
        return False
    if en_tok == vocab_tok:
        return True
    # 하이픈/아포스트로피 단순화 비교
    if en_tok.replace("-", "") == vocab_tok.replace("-", ""):
        return True
    # 1~2글자 기능어(in, on, up, to 등)는 정확 일치만 허용해 오매칭 방지
    if len(en_tok) < 3 or len(vocab_tok) < 3:
        return False
    return _is_inflection_pair(vocab_tok, en_tok) or _is_inflection_pair(en_tok, vocab_tok)


def align_vocab_word_to_en(raw_word: Any, en_text: str) -> str:
    """vocab.word를 해당 문장(en) 안에 실제 존재하는 정확한 연속 토큰 문자열로 정렬합니다.

    index.html의 matchVocabRangesInWords()는 공백 단위 토큰의 정확 일치를 우선하므로,
    Gemini가 원형("break down")이나 하이픈 변형("state of the art")을 내더라도
    문장 원문("breaking down", "state-of-the-art") 그대로 맞춰 저장해야 하이라이트가 100% 표시됩니다.
    """
    clean_w = clean_subtitle_text(raw_word)
    clean_en = clean_subtitle_text(en_text)
    if not clean_w or not clean_en:
        return ""

    en_tokens = clean_en.split()
    en_norms = [normalize_match_token(t) for t in en_tokens]
    n = len(en_tokens)
    if n == 0:
        return ""

    phrase_tokens = [normalize_match_token(t) for t in clean_w.split()]
    phrase_tokens = [t for t in phrase_tokens if t]
    if not phrase_tokens:
        return ""
    m = len(phrase_tokens)

    # Pass 1: 공백 단위 정확 일치 (index.html과 100% 동일)
    if m <= n:
        for i in range(n - m + 1):
            if en_norms[i : i + m] == phrase_tokens:
                return _strip_outer_punct(" ".join(en_tokens[i : i + m]))

    # Pass 2: 하이픈↔공백 차이 흡수 (예: "state of the art" <-> "state-of-the-art")
    flat_en: list[tuple[str, int]] = []
    for idx, tok in enumerate(en_norms):
        if not tok:
            continue
        subparts = [p for p in tok.split("-") if p]
        for sp in subparts:
            flat_en.append((sp, idx))
    flat_phrase: list[str] = []
    for pt in phrase_tokens:
        flat_phrase.extend(p for p in pt.split("-") if p)

    if flat_phrase and len(flat_phrase) <= len(flat_en):
        fm = len(flat_phrase)
        for i in range(len(flat_en) - fm + 1):
            if [flat_en[i + k][0] for k in range(fm)] == flat_phrase:
                start_orig = flat_en[i][1]
                end_orig = flat_en[i + fm - 1][1]
                return _strip_outer_punct(" ".join(en_tokens[start_orig : end_orig + 1]))

    # Pass 3: 안전한 굴절형/불규칙 동사 원형 정렬 (예: "work" -> "working", "break down" -> "broke down")
    if m <= n:
        for i in range(n - m + 1):
            if all(_tokens_match_flexible(en_norms[i + k], phrase_tokens[k]) for k in range(m)):
                return _strip_outer_punct(" ".join(en_tokens[i : i + m]))

    # Pass 4: 하이픈 분해 + 굴절형 정렬
    if flat_phrase and len(flat_phrase) <= len(flat_en):
        fm = len(flat_phrase)
        for i in range(len(flat_en) - fm + 1):
            if all(_tokens_match_flexible(flat_en[i + k][0], flat_phrase[k]) for k in range(fm)):
                start_orig = flat_en[i][1]
                end_orig = flat_en[i + fm - 1][1]
                return _strip_outer_punct(" ".join(en_tokens[start_orig : end_orig + 1]))

    return ""


def normalize_vocab_entries(raw_vocab: Any, en_text: str, *, max_items: int = 4) -> list[dict[str, str]]:
    """배열 또는 Firebase 객체 맵 형태의 vocab을 기존 영상과 동일한 [{word, meaning, note}]로 정규화합니다."""
    if isinstance(raw_vocab, dict):
        items = [
            v
            for _, v in sorted(
                raw_vocab.items(),
                key=lambda kv: (0, int(kv[0])) if str(kv[0]).isdigit() else (1, str(kv[0])),
            )
        ]
    elif isinstance(raw_vocab, list):
        items = raw_vocab
    else:
        items = []

    result: list[dict[str, str]] = []
    seen_keys: set[str] = set()
    for v in items:
        if not isinstance(v, dict):
            continue
        raw_w = (
            v.get("word")
            or v.get("expression")
            or v.get("term")
            or v.get("phrase")
            or v.get("idiom")
            or ""
        )
        raw_m = (
            v.get("meaning")
            or v.get("ko")
            or v.get("definition")
            or v.get("korean")
            or v.get("translation")
            or ""
        )
        raw_n = (
            v.get("note")
            or v.get("explanation")
            or v.get("usage")
            or v.get("nuance")
            or v.get("desc")
            or ""
        )
        m = clean_subtitle_text(raw_m)
        n = clean_subtitle_text(raw_n)
        aligned_w = align_vocab_word_to_en(raw_w, en_text)
        if not aligned_w or not m:
            continue
        dedup_key = aligned_w.lower()
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)
        result.append({"word": aligned_w, "meaning": m, "note": n or m})
        if len(result) >= max_items:
            break
    return result


VALID_CATEGORIES: tuple[str, ...] = ("AI", "과학", "생물학", "연예가십", "기타")

_CATEGORY_KEYWORD_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "생물학",
        (
            "biology", "dna", "rna", "gene", "genetic", "genome", "crispr", "cell", "cells",
            "protein", "evolution", "brain", "neuro", "neuron", "cancer", "virus", "bacteria",
            "immune", "longevity", "aging", "medicine", "medical", "microbiome", "species",
            "organism", "anatomy", "hormone", "sleep", "생물", "유전", "세포", "뇌과학", "의학", "노화",
        ),
    ),
    (
        "과학",
        (
            "physics", "quantum", "universe", "cosmos", "space", "astronomy", "black hole",
            "relativity", "mathematics", "math", "chemistry", "nuclear", "fusion", "gravity",
            "particle", "atom", "thermodynamics", "nasa", "rocket", "planet", "science",
            "scientific", "experiment", "과학", "물리", "양자", "우주", "수학", "화학",
        ),
    ),
    (
        "AI",
        (
            "artificial intelligence", "openai", "anthropic", "deepmind", "claude", "chatgpt",
            "gpt-", "gpt2", "gpt3", "gpt4", "llm", "agi", "superintelligence", "machine learning",
            "neural network", "transformer", "whistleblower", "dario amodei", "sam altman",
            "gemini", "autonomous", "agentic", "ai engineer", "ai model", "ai safety", "nvidia",
            "compute", "alignment", "인공지능", "머신러닝", "딥러닝",
        ),
    ),
    (
        "연예가십",
        (
            "celebrity", "hollywood", "gossip", "scandal", "drama", "actor", "actress", "singer",
            "k-pop", "kpop", "idol", "oscar", "grammy", "paparazzi", "tmz", "breakup", "dating",
            "netflix", "showbiz", "movie star", "red carpet", "연예", "가십", "할리우드", "배우", "아이돌", "스캔들",
        ),
    ),
)


def normalize_category(raw: Any) -> str:
    s = clean_subtitle_text(raw)
    if s in VALID_CATEGORIES:
        return s
    low = s.lower()
    if low in ("ai", "tech", "인공지능"):
        return "AI"
    if low in ("science", "physics", "과학"):
        return "과학"
    if low in ("biology", "bio", "medicine", "생물", "생물학"):
        return "생물학"
    if low in ("gossip", "entertainment", "celebrity", "연예", "연예가십"):
        return "연예가십"
    return "기타"


def infer_category_from_text(title: str, sample_lines: list[str] | None = None) -> str:
    """제목과 초반 자막 키워드 기반으로 기본 카테고리(AI/과학/생물학/연예가십/기타)를 추론합니다."""
    blob = f"{title} " + " ".join((sample_lines or [])[:12])
    low = blob.lower()
    scores: dict[str, int] = {c: 0 for c in VALID_CATEGORIES}
    # AI 단독 약어는 단어 경계(\bai\b)로 체크해 오탐 방지
    if re.search(r"\bai\b", low):
        scores["AI"] += 3
    for cat, keywords in _CATEGORY_KEYWORD_RULES:
        for kw in keywords:
            if kw in low:
                scores[cat] += 2 if kw in title.lower() else 1
    best_cat = max(("AI", "과학", "생물학", "연예가십"), key=lambda c: scores[c])
    return best_cat if scores[best_cat] > 0 else "기타"


def classify_video_category_with_gemini(
    title: str,
    sample_lines: list[str],
    *,
    api_key: str,
    model: str = DEFAULT_GEMINI_MODEL,
) -> str:
    """Gemini API로 영상 주제를 5개 표준 카테고리(AI/과학/생물학/연예가십/기타) 중 하나로 분류합니다."""
    fallback = infer_category_from_text(title, sample_lines)
    if not api_key:
        return fallback
    snippet = "\n".join(f"- {line}" for line in sample_lines[:15])
    prompt = f"""Classify the following YouTube video into EXACTLY ONE category from this list:
["AI", "과학", "생물학", "연예가십", "기타"]

Video title: {title}
Opening transcript excerpts:
{snippet}

Return ONLY a JSON object like: {{"category": "AI"}}
"""
    try:
        resp = _call_gemini_json(prompt, api_key=api_key, model=model, timeout=30.0)
        if isinstance(resp, dict) and resp.get("category"):
            return normalize_category(resp.get("category"))
    except Exception as exc:
        print(f"  [분류 폴백] Gemini 자동 분류 생략({str(exc)[:80]}) → 키워드 분류 사용: {fallback}")
    return fallback


# ==================== 1. 긴 영상 자동 분할 (10분 단위) ====================

def build_video_entries(
    transcript: TranscriptResult,
    *,
    custom_title: str = "",
    split_minutes: int = DEFAULT_SPLIT_MINUTES,
    split_threshold_minutes: int = DEFAULT_SPLIT_THRESHOLD_MINUTES,
    category: str = "",
    added_at: int | None = None,
    is_short: bool = False,
) -> list[dict[str, Any]]:
    """추출된 자막을 단일 엔트리 또는 10분 단위 멀티파트 엔트리 목록으로 구성합니다."""
    subs = transcript.subtitles
    if not subs:
        raise ValueError("분할할 자막 배열이 비어 있습니다.")

    base_title = (custom_title or transcript.title or f"YouTube ({transcript.video_id})").strip()
    last_time = float(subs[-1].get("time", 0.0))
    total_sec = int(math.ceil(last_time + 5.0))
    resolved_added_at = int(added_at) if added_at else int(time.time() * 1000)
    resolved_category = normalize_category(category) if category else infer_category_from_text(
        base_title, [str(s.get("en") or "") for s in subs[:12]]
    )

    def _stamp_meta(entry: dict[str, Any], *, short_flag: bool = False) -> dict[str, Any]:
        entry["category"] = resolved_category
        entry["addedAt"] = resolved_added_at
        if short_flag:
            entry["isShort"] = True
        return entry

    # 짧은 영상이거나 분할 비활성화 시 기존 단일 스키마 그대로 반환
    if split_minutes <= 0 or total_sec <= split_threshold_minutes * 60:
        detected_short = bool(is_short or total_sec <= 70)
        return [
            _stamp_meta(
                {
                    "videoId": transcript.video_id,
                    "title": base_title,
                    "subtitles": subs,
                },
                short_flag=detected_short,
            )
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
        detected_short = bool(is_short or total_sec <= 70)
        return [
            _stamp_meta(
                {
                    "videoId": transcript.video_id,
                    "title": base_title,
                    "subtitles": subs,
                },
                short_flag=detected_short,
            )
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
            _stamp_meta(
                {
                    "videoId": f"{transcript.video_id}_p{part_num}",
                    "youtubeId": transcript.video_id,
                    "startSec": start_sec,
                    "endSec": end_sec,
                    "title": f"[Part {part_num}/{total_parts}] {base_title}",
                    "subtitles": group,
                },
                short_flag=False,
            )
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
2. Each object MUST use ONLY these exact keys:
   {{"idx": <int>, "ko": "<natural Korean translation>", "vocab": [{{"word": "<EXACT whole word(s) copied verbatim from that item's en>", "meaning": "<short Korean meaning>", "note": "<1-line Korean nuance/usage note>"}}]}}
3. Handle spoken sentence splits and minor ASR typos gracefully in the Korean translation so it reads smoothly in context.
4. Put 1-2 genuinely useful words/idioms in `vocab` on roughly 45-60% of lines; use `[]` ONLY on short filler lines.
5. CRITICAL for inline highlighter matching: `vocab[].word` MUST copy the EXACT inflected whole-word span as written in that item's `en` (e.g., if `en` contains "breaking down" or "working", write "breaking down" or "working" — NEVER lemmatize to "break down" or "work", and NEVER extract partial substrings of a word).

Input items:
{items_json}
"""


def _extract_gemini_rows(raw_resp: Any) -> list[dict[str, Any]]:
    if isinstance(raw_resp, list):
        return [r for r in raw_resp if isinstance(r, dict)]
    if isinstance(raw_resp, dict):
        for key in ("items", "subtitles", "results", "data"):
            val = raw_resp.get(key)
            if isinstance(val, list):
                return [r for r in val if isinstance(r, dict)]
    raise ValueError("응답이 JSON 배열이 아닙니다.")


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

    # HTML 엔티티/스마트 따옴표를 사전 정리해 원문과 words 토큰을 통일
    cleaned_subs: list[dict[str, Any]] = []
    for sub in subtitles:
        clean_en = clean_subtitle_text(sub.get("en", ""))
        item: dict[str, Any] = {
            "time": round(max(0.0, float(sub.get("time", 0.0))), 2),
            "en": clean_en,
        }
        raw_words = sub.get("words")
        if isinstance(raw_words, list) and raw_words:
            clean_words = []
            for w in raw_words:
                if not isinstance(w, dict):
                    continue
                wt = clean_subtitle_text(w.get("word", w.get("text", w.get("w", ""))))
                if not wt:
                    continue
                t_val = round(max(0.0, float(w.get("time", w.get("t", w.get("start", item["time"]))))), 2)
                clean_words.append({"word": wt, "time": t_val})
            if clean_words:
                item["words"] = clean_words
        cleaned_subs.append(item)

    total = len(cleaned_subs)
    total_chunks = math.ceil(total / chunk_size)
    translated_all: dict[int, dict[str, Any]] = {}

    for c_idx in range(total_chunks):
        start_i = c_idx * chunk_size
        end_i = min(total, start_i + chunk_size)
        chunk_input = [
            {"idx": i, "time": cleaned_subs[i]["time"], "en": cleaned_subs[i]["en"]}
            for i in range(start_i, end_i)
        ]
        prev_context = [cleaned_subs[j]["en"] for j in range(max(0, start_i - 2), start_i)]
        prompt = _build_translation_prompt(title, chunk_input, prev_context)

        print(f"  [Gemini 번역] 청크 {c_idx + 1}/{total_chunks} ({start_i + 1}~{end_i}/{total}문장)...")
        last_err: Exception | None = None
        parsed: list[dict[str, Any]] | None = None

        for attempt in range(1, max_retries + 1):
            try:
                raw_resp = _call_gemini_json(prompt, api_key=api_key, model=model)
                rows = _extract_gemini_rows(raw_resp)
                by_idx: dict[int, dict[str, Any]] = {}
                for row in rows:
                    if "idx" not in row:
                        continue
                    r_idx = int(row["idx"])
                    if not (0 <= r_idx < total):
                        continue
                    ko_text = clean_subtitle_text(row.get("ko") or row.get("korean") or row.get("translation") or "")
                    if not ko_text:
                        continue
                    raw_vocab = (
                        row.get("vocab")
                        if row.get("vocab") is not None
                        else (row.get("vocabulary") or row.get("expressions") or row.get("keywords") or [])
                    )
                    clean_vocab = normalize_vocab_entries(raw_vocab, cleaned_subs[r_idx]["en"], max_items=2)
                    by_idx[r_idx] = {"ko": ko_text, "vocab": clean_vocab}

                missing = [i for i in range(start_i, end_i) if i not in by_idx]
                if missing:
                    raise ValueError(f"누락된 문장 인덱스 {len(missing)}개: {missing[:5]}")

                chunk_vocab_count = sum(len(by_idx[i]["vocab"]) for i in range(start_i, end_i))
                chunk_len = end_i - start_i
                if chunk_len >= 10 and chunk_vocab_count == 0 and attempt < max_retries:
                    raise ValueError(
                        f"청크({chunk_len}문장)에서 유효한 핵심 표현(vocab)이 0개 생성되어 재시도합니다."
                    )
                if chunk_len >= 10 and chunk_vocab_count == 0:
                    print(f"    ⚠️ 경고: 청크 {c_idx + 1}의 유효 vocab이 0개입니다.", file=sys.stderr)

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
    for i, sub in enumerate(cleaned_subs):
        tr = translated_all[i]
        out_sub: dict[str, Any] = {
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
    custom_category: str = "",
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
    is_shorts_url = "/shorts/" in str(url or "").lower()
    print(f"\n▶ 영상 처리 시작: {vid} ({url})")

    # 1) 3단계 폴백 자막 추출 (기본: 단어별 밀리초 타이밍 json3 우선 -> 세그먼트 보간 -> Supadata)
    transcript = extract_transcript_with_fallback(
        vid,
        prefer_word_timing=prefer_word_timing,
        supadata_api_key=supadata_api_key or None,
        time_offset_sec=time_offset_sec,
    )

    # 1.5) 카테고리 자동 분류 (수동 지정 -> Gemini 분류 -> 키워드 폴백)
    base_title = (custom_title or transcript.title or f"YouTube ({transcript.video_id})").strip()
    sample_en_lines = [clean_subtitle_text(s.get("en", "")) for s in transcript.subtitles[:15] if s.get("en")]
    if custom_category.strip():
        resolved_category = normalize_category(custom_category)
    elif not no_translate and gemini_api_key:
        resolved_category = classify_video_category_with_gemini(
            base_title,
            sample_en_lines,
            api_key=gemini_api_key,
            model=gemini_model,
        )
    else:
        resolved_category = infer_category_from_text(base_title, sample_en_lines)
    added_at_ms = int(time.time() * 1000)

    # 2) 긴 영상 10분 자동 분할 (+ addedAt, category, isShort 메타데이터 부여)
    entries = build_video_entries(
        transcript,
        custom_title=custom_title,
        split_minutes=split_minutes,
        category=resolved_category,
        added_at=added_at_ms,
        is_short=is_shorts_url,
    )
    print(
        f"  [분할/분류] 총 {len(transcript.subtitles)}문장 → "
        f"{len(entries)}개 엔트리 ({', '.join(e['videoId'] for e in entries)}) | "
        f"분류: {resolved_category}{' | Shorts' if entries[0].get('isShort') else ''}"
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
        custom_category = str(item.get("category") or "").strip()
        print(f"\n[{idx}/{len(pending)}] 대기열 항목 처리 중 (id={push_id})")
        try:
            fb_client.update_pending_link(push_id, {"status": "processing", "errorMessage": ""})
            entries = process_single_url(
                url,
                custom_title=custom_title,
                custom_category=custom_category,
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
                    "category": entries[0].get("category", "기타"),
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
        "--category",
        default="",
        help=f"영상 카테고리 직접 지정 ({'/'.join(VALID_CATEGORIES)}, 생략 시 Gemini 자동 분류)",
    )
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
            custom_category=args.category,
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
