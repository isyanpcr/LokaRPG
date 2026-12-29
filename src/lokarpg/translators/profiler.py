"""Stage 1 Auto-Profiler: stratified MV sampling, glossary defaults, and YAML style guide."""

from __future__ import annotations

import asyncio
import inspect
import json
import random
import re
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, Self

import httpx

from lokarpg.core.models import (
    DirectedPronounRule,
    GameStyleProfile,
    GlossaryConfidence,
    GlossaryMode,
    GlossaryTerm,
    ParsedProject,
    PronounRule,
    TextUnit,
    sanitize_style_profile,
)
from lokarpg.core.script_detect import _ASCII_ALPHA_RE, _JP_SCRIPT_RE
from lokarpg.core.shield import (
    SHIELD_TERM_TABLES,
    collect_safe_ja_speaker_names,
    expand_conjunction_shield_terms,
    has_standalone_conjunction,
    is_common_english_term,
    is_common_function_word,
    normalize_for_translation,
    tokenize_mv_escapes,
)
from lokarpg.l10n.ja_id.romanize import (
    expand_jp_actor_name_entries,
    extract_furigana_readings,
    romanize_katakana,
)
from lokarpg.translators.ai_client import (
    AIClient,
    AIProviderConfig,
    AIRefusalError,
    UnsupportedModelStageError,
    is_translategemma,
    openrouter_prefers_prompt_json,
    strip_code_fences,
)
from lokarpg.translators.base import TokenBucketPacer, TranslationBackendError

_MAP_NUM_RE = re.compile(r"^Map(\d{3,})\.json$")
_PROFILER_PRONOUN_RE = re.compile(r"\b(?:I|you|me|my|your|we)\b", re.IGNORECASE)
_PROFILER_JA_PRONOUN_RE = re.compile(
    r"(?:私|わたくし|わたし|あたし|僕|ぼく|ボク|俺|おれ|オレ|わし|拙者"
    r"|あなた|あんた|君|きみ|お前|おまえ|てめえ|貴様"
    r"|です|ます|ございます|だぜ|だぞ|わよ|かしら|ですわ|ござる|じゃ)"
)
_PROFILER_TERM_TABLES: tuple[str, ...] = ("Actors", *SHIELD_TERM_TABLES)
_JA_DEV_NOTE_NAME_RE = re.compile(r"_\d+$|(?:まで使用|使用可能|未使用|テスト用|予備|ダミー)")
_JA_DEV_NOTE_LONG_RE = re.compile(r"(?:できる|可能|禁止)$")
_JP_PURE_NAME_RE = re.compile(r"^[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\u30fc\u30fb \t\u3000]+$")
_JP_SPACE_RUN_RE = re.compile(r"[ \t\u3000]+")
_JA_RECURRING_TERM_RE = re.compile(
    r"[\u30A1-\u30FA\u30FC]{2,}(?:・[\u30A1-\u30FA\u30FC]{2,})+"
    r"|[\u30A1-\u30FA\u30FC]{3,}"
    r"|[\u4E00-\u9FFF]{2,6}"
)
_JA_RECURRING_NO_PHRASE_RE = re.compile(
    r"(?:(?<=[はがをにでとへも])[\u3041-\u3096]{2,6}"
    r"|(?<![\u3041-\u3096\u30A1-\u30FA\u30FC\u4E00-\u9FFF])[\u3041-\u3096]{2,6}"
    r"|[\u4E00-\u9FFF]{2,6}"
    r"|[\u30A1-\u30FA\u30FC]{2,8})の"
    r"[\u30A1-\u30FA\u30FC]{3,}(?:・[\u30A1-\u30FA\u30FC]{2,})*"
)
_JA_NO_PHRASE_PRONOUN_PREFIXES: frozenset[str] = frozenset(
    {
        "あなた",
        "わたし",
        "わたくし",
        "あたし",
        "みんな",
        "おれ",
        "ぼく",
        "きみ",
        "おまえ",
        "あんた",
        "あいつ",
        "こいつ",
        "そいつ",
        "かれ",
        "かのじょ",
        "じぶん",
        "これ",
        "それ",
        "あれ",
        "どれ",
        "ここ",
        "そこ",
        "あそこ",
        "どこ",
        "こちら",
        "そちら",
        "あちら",
        "どちら",
        "だれ",
        "だれか",
        "なに",
        "なにか",
    }
)
_JA_RECURRING_BUCKETS: frozenset[str] = frozenset({"DIALOGUE", "CHOICE", "SCROLL"})
_JA_RECURRING_STOPWORDS: frozenset[str] = frozenset(
    {
        "今日",
        "昨日",
        "明日",
        "毎日",
        "最近",
        "今回",
        "今度",
        "本当",
        "自分",
        "名前",
        "時間",
        "大丈夫",
        "一番",
        "一緒",
        "最初",
        "最後",
        "全員",
        "全部",
        "普通",
        "特別",
        "突然",
        "絶対",
        "全然",
        "多分",
        "一応",
        "一体",
        "実際",
        "以上",
        "以下",
        "以外",
        "以前",
        "以後",
        "理由",
        "意味",
        "必要",
        "可能",
        "問題",
        "結果",
        "場所",
        "人間",
        "言葉",
        "結構",
        "非常",
        "ゲーム",
        "レベル",
        "アイテム",
        "スキル",
        "セーブ",
        "ロード",
        "メニュー",
        "システム",
        "イベント",
        "ポイント",
        "メッセージ",
        "ステータス",
        "パーティ",
        "パーティー",
        "バトル",
        "ターン",
        "ダメージ",
        "キャラ",
        "キャラクター",
        "マップ",
        "テスト",
        "チェック",
        "スタート",
        "クリア",
        "リセット",
        "エラー",
        "ゴゴゴ",
        "ドンドン",
        "バンバン",
        "ドキドキ",
        "ワクワク",
        "ガタガタ",
        "キラキラ",
        "ニコニコ",
        "ハハハ",
        "フフフ",
        "アハハ",
        "ウフフ",
        "エヘヘ",
        "オホホ",
        "キャー",
        "ギャー",
        "ウワー",
        "ワーイ",
        "オーイ",
        "ヘーイ",
        "オイオイ",
        "ダメダメ",
        "ホント",
        "テレビ",
        "ラジオ",
        "カメラ",
        "スマホ",
        "メール",
        "パソコン",
        "ネット",
        "トイレ",
        "ベッド",
        "テーブル",
        "ソファ",
        "カーテン",
        "エレベーター",
    }
)


def _compact_jp_name(text: str) -> str:
    stripped = text.strip()
    if not stripped or _JP_SPACE_RUN_RE.search(stripped) is None:
        return stripped
    if _JP_PURE_NAME_RE.fullmatch(stripped) is None:
        return stripped
    return _JP_SPACE_RUN_RE.sub("", stripped)


def _harvest_ja_actor_nicknames(parsed: ParsedProject) -> tuple[str, ...]:
    """Harvest JA Actors.json nicknames for Stage-1 profiling without touching EN database terms."""
    out: list[str] = []
    seen_cf: set[str] = set()
    for unit in parsed.units:
        if unit.protected_logic or unit.unsupported:
            continue
        if not (
            unit.file_name == "Actors.json"
            and (unit.unit_id.endswith(":nickname") or unit.location.endswith(".nickname"))
        ):
            continue
        nick = unit.source_text.strip()
        if not nick:
            continue
        if (
            nick == "未使用"
            or _JA_DEV_NOTE_NAME_RE.search(nick) is not None
            or (len(nick) >= 8 and _JA_DEV_NOTE_LONG_RE.search(nick) is not None)
        ):
            continue
        cf = nick.casefold()
        if cf not in seen_cf:
            seen_cf.add(cf)
            out.append(nick)
    return tuple(out)


def _extract_recurring_ja_dialogue_terms(
    parsed: ParsedProject,
    existing_terms: set[str],
    *,
    limit: int = 30,
) -> list[str]:
    counts: Counter[str] = Counter()
    unit_sets: dict[str, set[str]] = {}
    file_sets: dict[str, set[str]] = {}
    distinct_files: set[str] = set()
    for unit in parsed.units:
        if unit.bucket not in _JA_RECURRING_BUCKETS or unit.protected_logic or unit.unsupported:
            continue
        distinct_files.add(unit.file_name)
        src = unit.source_text
        if "\\" in src or "<" in src:
            src = "".join(tok.raw for tok in tokenize_mv_escapes(src) if tok.kind == "TEXT")
        for regex in (_JA_RECURRING_TERM_RE, _JA_RECURRING_NO_PHRASE_RE):
            for match in regex.finditer(src):
                term = match.group(0)
                if term in existing_terms or term in _JA_RECURRING_STOPWORDS:
                    continue
                if regex is _JA_RECURRING_NO_PHRASE_RE:
                    prefix = term.partition("の")[0]
                    if prefix in _JA_NO_PHRASE_PRONOUN_PREFIXES:
                        continue
                counts[term] += 1
                unit_sets.setdefault(term, set()).add(unit.unit_id)
                file_sets.setdefault(term, set()).add(unit.file_name)
    min_files = 2 if len(distinct_files) >= 2 else 1
    ranked = [
        (term, counts[term], len(unit_sets[term]), len(file_sets[term]))
        for term in counts
        if counts[term] >= 3 and len(file_sets[term]) >= min_files and len(unit_sets[term]) >= 2
    ]
    ranked.sort(key=lambda row: (-row[3], -row[2], -row[1], row[0]))
    return [row[0] for row in ranked[:limit]]


_PROFILER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "genre_and_tone": {"type": "string"},
        "default_casualness_tier": {
            "type": "string",
            "enum": [
                "tier_1_sopan_santai",
                "tier_2_santai_natural",
                "tier_3_sangat_gaul",
            ],
        },
        "genre_guard": {"type": "string"},
        "pronoun_entries": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "speaker_id": {"type": "string"},
                    "self_pronoun": {"type": "string"},
                    "other_pronoun": {"type": "string"},
                    "tone": {"type": "string"},
                    "casualness_tier": {
                        "type": "string",
                        "enum": [
                            "tier_1_sopan_santai",
                            "tier_2_santai_natural",
                            "tier_3_sangat_gaul",
                        ],
                    },
                    "voice_archetype": {
                        "type": "string",
                        "enum": [
                            "neutral",
                            "noble_formal",
                            "casual_buddy",
                            "rough_tsundere",
                            "elder_archaic",
                            "shy_polite",
                            "cold_stoic",
                        ],
                    },
                    "emotional_style_shifts": {"type": "string"},
                    "addressee_overrides": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "addressee_id": {"type": "string"},
                                "self_pronoun": {"type": "string"},
                                "other_pronoun": {"type": "string"},
                                "tone": {"type": "string"},
                            },
                            "required": [
                                "addressee_id",
                                "self_pronoun",
                                "other_pronoun",
                                "tone",
                            ],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": [
                    "speaker_id",
                    "self_pronoun",
                    "other_pronoun",
                    "tone",
                    "casualness_tier",
                    "voice_archetype",
                    "emotional_style_shifts",
                    "addressee_overrides",
                ],
                "additionalProperties": False,
            },
        },
        "glossary_entries": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "term": {"type": "string"},
                    "target": {"type": "string"},
                    "mode": {"type": "string"},
                    "confidence": {"type": "string"},
                    "category": {"type": "string"},
                },
                "required": ["term", "target", "mode", "confidence", "category"],
                "additionalProperties": False,
            },
        },
        "formal_speakers": {"type": "array", "items": {"type": "string"}},
        "sfx_mode": {"type": "string", "enum": ["localize", "keep", "hybrid"]},
        "slang_allowlist": {"type": "array", "items": {"type": "string"}},
    },
    "required": [
        "genre_and_tone",
        "default_casualness_tier",
        "genre_guard",
        "pronoun_entries",
        "glossary_entries",
        "formal_speakers",
        "sfx_mode",
        "slang_allowlist",
    ],
    "additionalProperties": False,
}


class AIProfilerError(RuntimeError):
    """Raised when Stage 1 Auto-Profiler fails to produce a valid style profile."""


def _pick_diverse_units(units: list[TextUnit], limit: int) -> list[TextUnit]:
    """Select units deterministically across distinct files and speakers."""
    if limit <= 0 or not units:
        return []
    by_group: dict[tuple[str, str], list[TextUnit]] = {}
    for unit in units:
        by_group.setdefault((unit.file_name, unit.speaker), []).append(unit)

    selected: list[TextUnit] = []
    offsets = {key: 0 for key in by_group}
    keys = list(by_group.keys())
    while len(selected) < limit:
        added_round = False
        for key in keys:
            idx = offsets[key]
            bucket = by_group[key]
            if idx < len(bucket):
                selected.append(bucket[idx])
                offsets[key] = idx + 1
                added_round = True
                if len(selected) >= limit:
                    break
        if not added_round:
            break
    return selected


def _pick_informative_speaker_units(
    speaker_units: Sequence[TextUnit],
    limit: int,
    *,
    source_lang: str = "en",
) -> list[TextUnit]:
    """Select up to `limit` informative units for a speaker, preferring distinct files."""
    if limit <= 0 or not speaker_units:
        return []
    pronoun_re = _PROFILER_JA_PRONOUN_RE if source_lang == "ja" else _PROFILER_PRONOUN_RE
    min_len = 8 if source_lang == "ja" else 20

    def _score(
        unit: TextUnit, orig_idx: int, *, preferred_diff_file: str | None = None
    ) -> tuple[int, int, int, int, int]:
        stripped = unit.source_text.strip()
        has_pronoun = 1 if pronoun_re.search(stripped) is not None else 0
        is_informative = 1 if (len(stripped) >= min_len or has_pronoun) else 0
        diff_file = (
            1 if (preferred_diff_file is not None and unit.file_name != preferred_diff_file) else 0
        )
        return (is_informative, diff_file, has_pronoun, len(stripped), -orig_idx)

    indexed = list(enumerate(speaker_units))
    first_idx, first_unit = max(indexed, key=lambda pair: _score(pair[1], pair[0]))
    picked = [first_unit]
    if limit == 1 or len(indexed) == 1:
        return picked

    remaining = [(idx, u) for idx, u in indexed if idx != first_idx]
    _, second_unit = max(
        remaining,
        key=lambda pair: _score(pair[1], pair[0], preferred_diff_file=first_unit.file_name),
    )
    picked.append(second_unit)
    return picked


_FORMAL_EN_RE = re.compile(
    r"\b(?:sir|madam|lord|lady|majesty|highness|please|thank you|forgive|honor|honour|shall)\b",
    re.IGNORECASE,
)
_SLANG_EN_RE = re.compile(
    r"\b(?:dude|bro|gonna|wanna|kinda|yeah|yep|nope|hey|yo|ain't|c'mon|nah|heck)\b",
    re.IGNORECASE,
)
_FORMAL_JA_RE = re.compile(r"(?:です|ます|ございます|殿|様|陛下|恐れ入ります|ください)")
_SLANG_JA_RE = re.compile(r"(?:だぜ|だろ|じゃねぇ|マジ|ヤバい|おい|なぁ|ってば|っす)")
_ENTITY_CAP_RE = re.compile(r"(?<!^)\b[A-Z][a-z]{2,}\b")


def _extract_set_cover_features(
    unit: TextUnit,
    *,
    arc_label: str,
    source_lang: str,
) -> frozenset[str]:
    text = unit.source_text.strip()
    feats: set[str] = {
        f"file:{unit.file_name}",
        f"arc:{arc_label}",
        f"bucket:{unit.bucket}",
    }
    sp = unit.speaker.strip()
    if sp:
        feats.add(f"speaker:{sp}")
    if source_lang == "ja":
        if _PROFILER_JA_PRONOUN_RE.search(text):
            feats.add("lang:pronoun")
        if _FORMAL_JA_RE.search(text):
            feats.add("lang:formal")
        if _SLANG_JA_RE.search(text):
            feats.add("lang:slang")
    else:
        if _PROFILER_PRONOUN_RE.search(text):
            feats.add("lang:pronoun")
        if _FORMAL_EN_RE.search(text):
            feats.add("lang:formal")
        if _SLANG_EN_RE.search(text):
            feats.add("lang:slang")
        if _ENTITY_CAP_RE.search(text):
            feats.add("lang:entity_cap")
    return frozenset(feats)


def build_profiler_sample(
    parsed: ParsedProject,
    max_samples: int = 128,
    *,
    source_lang: str = "en",
) -> list[TextUnit]:
    """Build a deterministic deduplicated greedy set-cover sample (default 128 units)."""
    if max_samples <= 0:
        return []

    primary_buckets = frozenset({"DIALOGUE", "CHOICE", "SCROLL", "UI_MENU", "BATTLE_LOG"})
    raw_eligible = [
        (idx, u)
        for idx, u in enumerate(parsed.units)
        if u.bucket in primary_buckets
        and not u.protected_logic
        and not u.unsupported
        and not normalize_for_translation(
            u.source_text, bucket=u.bucket, source_lang=source_lang
        ).skip_translation
    ]
    if not raw_eligible:
        return []

    # Deduplicate identical normalized source texts (prefer DIALOGUE, then longer text).
    dedup_map: dict[str, tuple[int, TextUnit]] = {}
    for idx, unit in raw_eligible:
        norm_key = " ".join(unit.source_text.lower().split())
        if not norm_key:
            continue
        prev = dedup_map.get(norm_key)
        if prev is None:
            dedup_map[norm_key] = (idx, unit)
            continue
        _, prev_u = prev
        cur_rank = (1 if unit.bucket == "DIALOGUE" else 0, len(unit.source_text.strip()))
        prev_rank = (1 if prev_u.bucket == "DIALOGUE" else 0, len(prev_u.source_text.strip()))
        if cur_rank > prev_rank:
            dedup_map[norm_key] = (idx, unit)

    candidates = sorted(dedup_map.values(), key=lambda pair: pair[0])
    if len(candidates) <= max_samples:
        return [u for _, u in candidates]

    map_names = sorted(
        {u.file_name for _, u in candidates if _MAP_NUM_RE.fullmatch(u.file_name)},
        key=_natural_map_sort_key,
    )
    map_arc: dict[str, str] = {}
    if len(map_names) == 1:
        map_arc[map_names[0]] = "early"
    elif len(map_names) == 2:
        map_arc[map_names[0]] = "early"
        map_arc[map_names[1]] = "late"
    elif len(map_names) >= 3:
        m = len(map_names)
        cut1 = m // 3
        cut2 = (2 * m) // 3
        for pos, fname in enumerate(map_names):
            map_arc[fname] = "early" if pos < cut1 else ("mid" if pos < cut2 else "late")

    feature_sets: list[frozenset[str]] = []
    for _idx, unit in candidates:
        if unit.file_name in map_arc:
            arc = map_arc[unit.file_name]
        elif unit.file_name == "CommonEvents.json":
            arc = "common"
        elif unit.file_name == "Troops.json":
            arc = "troop"
        else:
            arc = "db"
        feature_sets.append(
            _extract_set_cover_features(unit, arc_label=arc, source_lang=source_lang)
        )

    covered: set[str] = set()
    used_indices: set[int] = set()
    chosen: list[TextUnit] = []
    min_len = 8 if source_lang == "ja" else 20

    # Phase A seed: up to 2 informative units per recurring non-NARRATOR speaker
    # (capped at max_samples // 2) so recurring character voices always get depth.
    if max_samples >= 4:
        speaker_budget = max_samples // 2
        by_speaker: dict[str, list[tuple[int, TextUnit]]] = {}
        for pos, (_orig_idx, unit) in enumerate(candidates):
            if (
                unit.bucket == "DIALOGUE"
                and bool(unit.speaker.strip())
                and unit.speaker.strip().upper() != "NARRATOR"
            ):
                by_speaker.setdefault(unit.speaker, []).append((pos, unit))
        recurring = sorted(
            ((sp, pairs) for sp, pairs in by_speaker.items() if len(pairs) >= 2),
            key=lambda kv: (-len(kv[1]), kv[0]),
        )
        max_speakers = max(1, speaker_budget // 2)
        pos_by_id = {u.unit_id: p for p, (_oi, u) in enumerate(candidates)}
        for _sp, pairs in recurring[:max_speakers]:
            if len(chosen) >= speaker_budget:
                break
            quota = min(2, speaker_budget - len(chosen))
            for unit in _pick_informative_speaker_units(
                [u for _, u in pairs], quota, source_lang=source_lang
            ):
                p = pos_by_id.get(unit.unit_id)
                if p is not None and p not in used_indices:
                    used_indices.add(p)
                    covered.update(feature_sets[p])
                    chosen.append(unit)

    while len(chosen) < max_samples:
        best_pos = -1
        best_key: tuple[int, int, int, int, int] = (-1, -1, -1, -1, 0)
        for pos, (orig_idx, unit) in enumerate(candidates):
            if pos in used_indices:
                continue
            feats = feature_sets[pos]
            gain = len(feats - covered)
            is_dialogue = 1 if unit.bucket == "DIALOGUE" else 0
            text_len = len(unit.source_text.strip())
            is_informative = 1 if text_len >= min_len else 0
            cand_key = (gain, is_dialogue, is_informative, text_len, -orig_idx)
            if cand_key > best_key:
                best_key = cand_key
                best_pos = pos
        if best_pos < 0:
            break
        used_indices.add(best_pos)
        covered.update(feature_sets[best_pos])
        chosen.append(candidates[best_pos][1])

    return chosen


def _natural_map_sort_key(file_name: str) -> tuple[int, str]:
    match = re.fullmatch(r"Map(\d+)\.json", file_name, re.IGNORECASE)
    if match is None:
        return (10**9, file_name.lower())
    return (int(match.group(1)), file_name.lower())


def collect_speaker_roster(parsed: ParsedProject) -> dict[str, int]:
    """Collect dialogue speaker frequencies from extracted units."""
    counts = Counter(
        u.speaker
        for u in parsed.units
        if u.bucket == "DIALOGUE"
        and bool(u.speaker.strip())
        and not u.protected_logic
        and not u.unsupported
    )
    return dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))


_CASUALNESS_TIERS: frozenset[str] = frozenset(
    {
        "tier_1_sopan_santai",
        "tier_2_santai_natural",
        "tier_3_sangat_gaul",
    }
)


def _normalize_casualness_tier(val: Any, default: str = "tier_2_santai_natural") -> str:
    cleaned = str(val or "").strip().lower()
    if cleaned in _CASUALNESS_TIERS:
        return cleaned
    if cleaned in {"1", "tier_1", "tier1", "sopan", "sopan_santai"}:
        return "tier_1_sopan_santai"
    if cleaned in {"3", "tier_3", "tier3", "gaul", "sangat_gaul"}:
        return "tier_3_sangat_gaul"
    if cleaned in {"2", "tier_2", "tier2", "santai", "santai_natural"}:
        return "tier_2_santai_natural"
    return default


def _parse_pronoun_rule(
    raw: Mapping[str, Any],
    *,
    default_tier: str = "tier_2_santai_natural",
) -> PronounRule:
    overrides_raw = raw.get("addressee_overrides", {})
    overrides: dict[str, DirectedPronounRule] = {}
    if isinstance(overrides_raw, Mapping):
        for addressee, rule_val in overrides_raw.items():
            if isinstance(rule_val, Mapping):
                overrides[str(addressee)] = DirectedPronounRule(
                    self_pronoun=str(rule_val.get("self_pronoun") or "aku"),
                    other_pronoun=str(rule_val.get("other_pronoun") or "kamu"),
                    tone=str(rule_val.get("tone") or ""),
                )
    elif isinstance(overrides_raw, list):
        for item in overrides_raw:
            if isinstance(item, Mapping) and item.get("addressee_id"):
                overrides[str(item["addressee_id"])] = DirectedPronounRule(
                    self_pronoun=str(item.get("self_pronoun") or "aku"),
                    other_pronoun=str(item.get("other_pronoun") or "kamu"),
                    tone=str(item.get("tone") or ""),
                )

    raw_archetype = _normalize_voice_archetype(raw.get("voice_archetype"))
    return PronounRule(
        self_pronoun=str(raw.get("self_pronoun") or "aku"),
        other_pronoun=str(raw.get("other_pronoun") or "kamu"),
        tone=str(raw.get("tone") or ""),
        casualness_tier=_normalize_casualness_tier(
            raw.get("casualness_tier"),
            default=default_tier,
        ),
        emotional_style_shifts=str(raw.get("emotional_style_shifts") or "").strip(),
        voice_archetype=raw_archetype,
        addressee_overrides=overrides,
    )


_VALID_VOICE_ARCHETYPES: frozenset[str] = frozenset(
    {
        "neutral",
        "noble_formal",
        "casual_buddy",
        "rough_tsundere",
        "elder_archaic",
        "shy_polite",
        "cold_stoic",
    }
)
_VALID_SFX_MODES: frozenset[str] = frozenset({"localize", "keep", "hybrid"})


def _normalize_voice_archetype(val: Any) -> Any:
    cleaned = str(val or "").strip().lower()
    return cleaned if cleaned in _VALID_VOICE_ARCHETYPES else None


def _normalize_sfx_mode(val: Any) -> Any:
    cleaned = str(val or "").strip().lower()
    return cleaned if cleaned in _VALID_SFX_MODES else "localize"


def _normalize_mode(val: Any) -> GlossaryMode:
    normalized = str(val or "").strip().lower()
    return "translate" if normalized in ("translate", "terjemahkan") else "keep"


def _normalize_confidence(val: Any) -> GlossaryConfidence:
    return "low" if str(val or "").strip().lower() == "low" else "high"


def _is_valid_latin_actor_target(term: str, target: str) -> bool:
    """Return True when target is a non-empty Latin romanization distinct from term."""
    cleaned = target.strip()
    if not cleaned or cleaned.casefold() == term.strip().casefold():
        return False
    if _JP_SCRIPT_RE.search(cleaned):
        return False
    return _ASCII_ALPHA_RE.search(cleaned) is not None


def _default_ja_actor_term(key: str, latin: str | None) -> GlossaryTerm:
    """Build default GlossaryTerm for a Japanese actor key without LLM output."""
    if latin is not None:
        return GlossaryTerm(
            target=latin,
            mode="translate",
            confidence="high",
            category="Actors",
        )
    # Keep kanji/mixed names low-confidence so nanori readings are never guessed.
    confidence: GlossaryConfidence = "low" if _JP_SCRIPT_RE.search(key) else "high"
    return GlossaryTerm(
        target=key,
        mode="keep",
        confidence=confidence,
        category="Actors",
    )


def _parse_profiler_response(
    raw_text: str,
    parsed: ParsedProject,
    *,
    source_lang: str = "en",
) -> GameStyleProfile:
    try:
        data = json.loads(strip_code_fences(raw_text))
    except json.JSONDecodeError as exc:
        raise AIProfilerError(f"Auto-Profiler returned invalid JSON: {exc}") from exc

    if not isinstance(data, dict):
        raise AIProfilerError("Auto-Profiler JSON root must be an object")

    genre = str(data.get("genre_and_tone") or "").strip()
    if not genre:
        raise AIProfilerError("Auto-Profiler omitted genre_and_tone")

    default_tier = _normalize_casualness_tier(data.get("default_casualness_tier"))
    genre_guard = str(data.get("genre_guard") or "").strip()

    pronoun_matrix: dict[str, PronounRule] = {}
    pm_dict = data.get("pronoun_matrix")
    pm_list = data.get("pronoun_entries")
    if isinstance(pm_dict, Mapping):
        for speaker, val in pm_dict.items():
            if isinstance(val, Mapping):
                pronoun_matrix[str(speaker)] = _parse_pronoun_rule(val, default_tier=default_tier)
    if isinstance(pm_list, list):
        for entry in pm_list:
            if isinstance(entry, Mapping) and entry.get("speaker_id"):
                pronoun_matrix[str(entry["speaker_id"])] = _parse_pronoun_rule(
                    entry,
                    default_tier=default_tier,
                )

    glossary: dict[str, GlossaryTerm] = {}
    gl_dict = data.get("glossary")
    gl_list = data.get("glossary_entries")
    if isinstance(gl_dict, Mapping):
        for term, val in gl_dict.items():
            cleaned = str(term).strip()
            if not cleaned or not isinstance(val, Mapping):
                continue
            glossary[cleaned] = GlossaryTerm(
                target=str(val.get("target") or cleaned),
                mode=_normalize_mode(val.get("mode", "keep")),
                confidence=_normalize_confidence(val.get("confidence", "high")),
                category=str(val.get("category") or ""),
            )
    if isinstance(gl_list, list):
        for entry in gl_list:
            if not isinstance(entry, Mapping):
                continue
            cleaned = str(entry.get("term") or "").strip()
            if not cleaned:
                continue
            glossary[cleaned] = GlossaryTerm(
                target=str(entry.get("target") or cleaned),
                mode=_normalize_mode(entry.get("mode", "keep")),
                confidence=_normalize_confidence(entry.get("confidence", "high")),
                category=str(entry.get("category") or ""),
            )

    # Drop generic English words and descriptive phrases returned by auto-profiler unless
    # they match an actual Actors table entry in the game database.
    raw_db_actors = parsed.profile.database.terms_by_table.get("Actors", ())
    ja_actor_nicknames = _harvest_ja_actor_nicknames(parsed) if source_lang == "ja" else ()
    raw_db_actors_cf = {a.strip().casefold() for a in raw_db_actors if a.strip()}
    ja_actor_defaults: dict[str, str | None] = {}
    ja_actor_defaults_cf: dict[str, str | None] = {}
    db_actors_compact_cf: dict[str, str] = {}
    if source_lang == "ja":
        for raw_actor in raw_db_actors:
            cleaned_actor = raw_actor.strip()
            if cleaned_actor:
                db_actors_compact_cf.setdefault(
                    _compact_jp_name(cleaned_actor).casefold(), cleaned_actor
                )
            for key, latin in expand_jp_actor_name_entries(raw_actor).items():
                key_cf = key.casefold()
                if key_cf not in ja_actor_defaults_cf:
                    ja_actor_defaults[key] = latin
                    ja_actor_defaults_cf[key_cf] = latin
                    db_actors_compact_cf.setdefault(_compact_jp_name(key).casefold(), key)
        for nick in ja_actor_nicknames:
            expanded_nick = expand_jp_actor_name_entries(nick)
            romanized_entries = {
                key: latin for key, latin in expanded_nick.items() if latin is not None
            }
            if not romanized_entries:
                continue
            nick_cf = nick.casefold()
            raw_db_actors_cf.add(nick_cf)
            db_actors_compact_cf.setdefault(_compact_jp_name(nick).casefold(), nick)
            for key, latin in romanized_entries.items():
                key_cf = key.casefold()
                if key_cf not in ja_actor_defaults_cf:
                    ja_actor_defaults[key] = latin
                    ja_actor_defaults_cf[key_cf] = latin
                    db_actors_compact_cf.setdefault(_compact_jp_name(key).casefold(), key)
    db_actors_cf = raw_db_actors_cf | set(ja_actor_defaults_cf)
    db_terms_cf = {
        t.strip().casefold()
        for values in parsed.profile.database.terms_by_table.values()
        for t in values
        if t.strip()
    }
    for term in list(glossary):
        entry = glossary[term]
        if is_common_function_word(term):
            glossary.pop(term, None)
            continue
        # LLM Stage 1 output may never inject category="custom" (reserved for user glossary).
        if entry.category.strip().casefold() == "custom":
            entry = entry.model_copy(update={"category": "general"})
            glossary[term] = entry
        is_custom = False
        term_cf = term.casefold()
        term_compact_cf = _compact_jp_name(term).casefold() if source_lang == "ja" else term_cf
        matched_ja_actor = source_lang == "ja" and (
            term_cf in db_actors_cf or term_compact_cf in db_actors_compact_cf
        )
        if matched_ja_actor and not is_custom:
            canonical_key = (
                term if term_cf in db_actors_cf else db_actors_compact_cf.get(term_compact_cf, term)
            )
            canonical_cf = canonical_key.casefold()
            if (
                canonical_key != term
                and canonical_key in glossary
                and glossary[canonical_key].mode == "translate"
                and _is_valid_latin_actor_target(canonical_key, glossary[canonical_key].target)
            ):
                glossary.pop(term, None)
                continue
            if _is_valid_latin_actor_target(term, entry.target):
                if canonical_key != term:
                    glossary.pop(term, None)
                glossary[canonical_key] = GlossaryTerm(
                    target=entry.target.strip(),
                    mode="translate",
                    confidence="high",
                    category="Actors",
                )
            elif canonical_cf in ja_actor_defaults_cf:
                latin = ja_actor_defaults_cf[canonical_cf]
                if latin is None:
                    latin = romanize_katakana(canonical_key)
                if canonical_key != term:
                    glossary.pop(term, None)
                glossary[canonical_key] = _default_ja_actor_term(canonical_key, latin)
            else:
                # Drop honorific-suffixed actor duplicates so expanded base keys win.
                glossary.pop(term, None)
            continue
        is_verified_actor = entry.category == "Actors" and term_cf in db_actors_cf
        is_db_translate_override = (
            entry.mode == "translate"
            and term_cf in db_terms_cf
            and entry.target.strip().casefold() != term_cf
        )
        if (
            source_lang == "ja"
            and entry.mode == "keep"
            and not is_custom
            and term_cf not in db_actors_cf
            and (term_cf in db_terms_cf or _JP_SCRIPT_RE.search(term) is not None)
        ):
            if _is_valid_latin_actor_target(term, entry.target):
                glossary[term] = entry.model_copy(
                    update={"target": entry.target.strip(), "mode": "translate"}
                )
            else:
                glossary.pop(term, None)
            continue
        if (
            source_lang == "ja"
            and entry.mode == "translate"
            and not is_custom
            and _JP_SCRIPT_RE.search(entry.target) is not None
        ):
            glossary.pop(term, None)
            continue
        if (
            source_lang != "ja"
            and not is_db_translate_override
            and not is_verified_actor
            and not is_custom
            and is_common_english_term(term)
        ):
            glossary.pop(term, None)
            continue
        if not is_custom and entry.mode == "keep" and has_standalone_conjunction(term):
            glossary.pop(term, None)
            glossary_cf = {k.casefold() for k in glossary}
            for sub in expand_conjunction_shield_terms(
                term, allow_common=(entry.category == "Actors")
            ):
                sub_cf = sub.casefold()
                if sub_cf not in glossary_cf:
                    glossary[sub] = GlossaryTerm(
                        target=sub,
                        mode="keep",
                        confidence=entry.confidence,
                        category=entry.category,
                    )
                    glossary_cf.add(sub_cf)

    # Seed missing DB entities (ja romanizes katakana Actors; en defaults to keep).
    existing_lower = {k.lower() for k in glossary}
    if source_lang == "ja":
        existing_compact_cf = {_compact_jp_name(k).casefold() for k in glossary}
        furigana_allowed_cf = db_actors_cf | {
            npc.strip().casefold() for npc in collect_safe_ja_speaker_names(parsed, min_count=1)
        }
        furigana_allowed_compact_cf = {_compact_jp_name(x).casefold() for x in furigana_allowed_cf}
        furigana_map = extract_furigana_readings(u.source_text for u in parsed.units)
        for kanji, latin in furigana_map.items():
            kanji_compact_cf = _compact_jp_name(kanji).casefold()
            if (
                kanji.casefold() not in furigana_allowed_cf
                and kanji_compact_cf not in furigana_allowed_compact_cf
            ):
                continue
            existing_key = next(
                (
                    k
                    for k in glossary
                    if k.casefold() == kanji.casefold()
                    or _compact_jp_name(k).casefold() == kanji_compact_cf
                ),
                None,
            )
            if (
                existing_key is not None
                and glossary[existing_key].category.strip().casefold() == "custom"
            ):
                continue
            if existing_key is not None and existing_key != kanji:
                glossary.pop(existing_key, None)
            glossary[kanji] = GlossaryTerm(
                target=latin,
                mode="translate",
                confidence="high",
                category="Actors",
            )
            existing_lower.add(kanji.lower())
            existing_compact_cf.add(kanji_compact_cf)
        raw_db_actor_expanded_compact_cf: set[str] = set()
        for raw_actor in raw_db_actors:
            cleaned_actor = raw_actor.strip()
            if cleaned_actor:
                raw_db_actor_expanded_compact_cf.add(_compact_jp_name(cleaned_actor).casefold())
            for expanded_key in expand_jp_actor_name_entries(raw_actor):
                raw_db_actor_expanded_compact_cf.add(_compact_jp_name(expanded_key).casefold())
        for key, latin in ja_actor_defaults.items():
            key_compact_cf = _compact_jp_name(key).casefold()
            if (
                key.lower() not in existing_lower
                and key_compact_cf not in existing_compact_cf
                and (key_compact_cf in raw_db_actor_expanded_compact_cf or latin is not None)
            ):
                glossary[key] = _default_ja_actor_term(key, latin)
                existing_lower.add(key.lower())
                existing_compact_cf.add(key_compact_cf)
        for npc in collect_safe_ja_speaker_names(parsed, min_count=2):
            npc_compact_cf = _compact_jp_name(npc).casefold()
            if npc.lower() not in existing_lower and npc_compact_cf not in existing_compact_cf:
                npc_latin = romanize_katakana(npc)
                if npc_latin is not None:
                    glossary[npc] = GlossaryTerm(
                        target=npc_latin,
                        mode="translate",
                        confidence="high",
                        category="NPCs",
                    )
                else:
                    glossary[npc] = GlossaryTerm(
                        target=npc,
                        mode="keep",
                        confidence="low",
                        category="NPCs",
                    )
                existing_lower.add(npc.lower())
                existing_compact_cf.add(npc_compact_cf)
    else:
        for table in _PROFILER_TERM_TABLES:
            for raw_term in parsed.profile.database.terms_by_table.get(table, ()):
                for term in expand_conjunction_shield_terms(
                    raw_term, allow_common=(table == "Actors")
                ):
                    if term.lower() not in existing_lower:
                        glossary[term] = GlossaryTerm(
                            target=term,
                            mode="keep",
                            confidence="high",
                            category=table,
                        )
                        existing_lower.add(term.lower())

    raw_formal_sp = data.get("formal_speakers")
    formal_speakers = (
        tuple(str(s).strip() for s in raw_formal_sp if isinstance(s, str) and s.strip())
        if isinstance(raw_formal_sp, list)
        else ()
    )
    sfx_mode = _normalize_sfx_mode(data.get("sfx_mode"))
    raw_slang_allow = data.get("slang_allowlist")
    slang_allowlist = (
        tuple(str(w).strip() for w in raw_slang_allow if isinstance(w, str) and w.strip())
        if isinstance(raw_slang_allow, list)
        else ()
    )

    return sanitize_style_profile(
        GameStyleProfile(
            version=1,
            game_title=parsed.profile.game_title,
            genre_and_tone=genre,
            default_casualness_tier=default_tier,
            genre_guard=genre_guard,
            pronoun_matrix=pronoun_matrix,
            glossary=glossary,
            formal_speakers=formal_speakers,
            sfx_mode=sfx_mode,
            slang_allowlist=slang_allowlist,
        )
    )


def _build_profiler_prompts(
    parsed: ParsedProject,
    sample: list[TextUnit],
    roster: dict[str, int],
    *,
    include_schema_shape: bool = False,
    source_lang: str = "en",
) -> tuple[str, str]:
    shape_hint = (
        ' Output keys: "genre_and_tone" (str), "default_casualness_tier" '
        '("tier_1_sopan_santai"|"tier_2_santai_natural"|"tier_3_sangat_gaul"), '
        '"genre_guard" (str), "formal_speakers" ([str]), '
        '"sfx_mode" ("localize"|"keep"|"hybrid"), "slang_allowlist" ([str]), '
        '"pronoun_entries" '
        '([{"speaker_id": str, "self_pronoun": str, "other_pronoun": str, "tone": str, '
        '"casualness_tier": "tier_1_sopan_santai"|"tier_2_santai_natural"|"tier_3_sangat_gaul", '
        '"voice_archetype": "neutral"|"noble_formal"|"casual_buddy"|"rough_tsundere"|'
        '"elder_archaic"|"shy_polite"|"cold_stoic", '
        '"emotional_style_shifts": str, '
        '"addressee_overrides": [{"addressee_id": str, "self_pronoun": str, '
        '"other_pronoun": str, "tone": str}]}]), and "glossary_entries" '
        '([{"term": str, "target": str, "mode": "keep"|"translate", '
        '"confidence": "high"|"low", "category": str}]).'
        if include_schema_shape
        else ""
    )
    if source_lang == "ja":
        system_prompt = (
            "You are an expert RPG localization director analyzing a Japanese RPG Maker MV/MZ game "
            "before translating it into natural Indonesian. Return ONLY valid JSON matching the "
            "schema using ONLY evidence from the dialogue sample and speaker/role clues (never "
            "invent unstated lore). Determine genre_and_tone, default_casualness_tier "
            "(tier_1_sopan_santai ONLY when dialogue is mostly formal/keigo/noble/archaic; "
            "tier_2_santai_natural for everyday conversational dialogue; tier_3_sangat_gaul for "
            "street/buddy slang), genre_guard (register/slang style limits only; never turn "
            "explicit modern objects/tech into archaic euphemisms), per-speaker Indonesian "
            "pronoun rules grounded in Japanese yakuwarigo and keigo (私/僕/俺/あたし/わし/拙者, "
            "です/ます, sentence-final particles) — lock each character's self_pronoun to a single "
            "consistent value (never mix 'aku/gue' or 'aku/gua', and keep emotional_style_shifts "
            "reverting to baseline without switching self_pronoun), addressee_overrides, "
            "and honorific conventions (-sama/-sensei/-senpai). For character names (Actors) and "
            "named non-Actor NPC speakers in 'speaker_counts' (both kanji and katakana personal "
            "names), output consistent Latin romanization with mode='translate' and "
            "confidence='high' (category='Actors' or 'NPCs'; never translate personal names "
            "literally, while still translating generic roles/occupations into Indonesian), "
            "including kanji nanori in family-name-first order "
            "(e.g. 蒼井海斗 -> Aoi Kaito). Preserve full katakana spelling of character names "
            "and nicknames (including trailing katakana such as ン); never truncate or merge "
            "them into a kanji reading. For map names in 'Maps' and recurring world/location "
            "terms in 'RecurringDialogueTerms', output consistent translation entries with "
            "category='Locations' or category='Terms', mode='translate', and confidence='high'. "
            "For katakana loanwords or modern borrowed "
            "terms (especially location/concept names in 'Maps'), keep the natural loanword or "
            "standard English spelling instead of translating them word-for-word literally. "
            "Focus mode='keep' ONLY on unique non-Actor "
            "proper nouns, factions, unique fictional locations, and quoted titles. NEVER lock "
            "common Japanese nouns or descriptive items/rooms/objects "
            "(such as 薬草, 鍵, 日記, 空き部屋, ポーション, 宝箱, 地図, 扉, 手紙) into 'keep'; "
            "mark them mode='translate' into natural Indonesian with D-M noun order, and mark "
            "uncertain invented lore terms as confidence='low'."
            f"{shape_hint}"
        )
    else:
        system_prompt = (
            "You are an expert RPG localization director analyzing an English RPG Maker MV game "
            "before translating it into natural Indonesian. Return ONLY valid JSON matching the "
            "schema using ONLY evidence from the dialogue sample and speaker/role clues (never "
            "invent unstated lore). Determine genre_and_tone, default_casualness_tier "
            "(use tier_1_sopan_santai ONLY when the majority of the game's dialogue is formal, "
            "noble, archaic, or historical preferring polite -kan/-i verbs like "
            "lupakan/memberikan; "
            "when everyday conversational/casual dialogue dominates—even if there are 1-2 elders, "
            "mentors, or neutral narration lines—choose tier_2_santai_natural mixing natural -in "
            "verbs; or tier_3_sangat_gaul for street/buddy/modern slang), genre_guard "
            "(register/slang style limits only, e.g. forbid modern internet slang in serious "
            "medieval fantasy; NEVER create rules that replace explicit modern objects, tech, or "
            "eras from the source text—such as phone, smartphone, selfie, email, 90s, mouse, or "
            "keyboard—with archaic or fantasy euphemisms), per-speaker Indonesian pronoun rules "
            "(self_pronoun, other_pronoun, "
            "tone, casualness_tier, emotional_style_shifts naming specific emotion triggers like "
            "anger/panic/teasing/vulnerability and noting tone must revert to baseline once the "
            "trigger ends, plus addressee_overrides when status/relationship differs, "
            "including age/relationship "
            "context for terms of endearment like sweetheart, kiddo, or buddy), and "
            "glossary entries. Focus mode='keep' ONLY on unique proper nouns, character names "
            "(Actors), factions, unique fictional locations, and quoted song or minigame titles "
            "(never lock common English words or descriptive item/room/object names such as "
            "Empty Plate, Mentor's Letter, Bonus Room, or My Diary into 'keep'—mark descriptive "
            "items, rooms, and objects as mode='translate' into natural Indonesian with D-M noun "
            "order), and mark uncertain invented lore terms as confidence='low'."
            f"{shape_hint}"
        )

    db_summary: dict[str, list[str]] = {
        table: filtered
        for table in _PROFILER_TERM_TABLES
        if (
            filtered := [
                t
                for t in parsed.profile.database.terms_by_table.get(table, ())
                if source_lang == "ja" or table == "Actors" or not is_common_english_term(t)
            ][:60]
        )
    }
    if source_lang == "ja":
        ja_nicknames = _harvest_ja_actor_nicknames(parsed)
        if ja_nicknames:
            merged_actors = list(dict.fromkeys((*db_summary.get("Actors", ()), *ja_nicknames)))[:60]
            db_summary["Actors"] = merged_actors
        map_names = list(
            dict.fromkeys(
                u.source_text.strip()
                for u in parsed.units
                if u.bucket == "UI_MENU" and u.location == "displayName" and u.source_text.strip()
            )
        )[:30]
        if map_names:
            db_summary["Maps"] = map_names
        existing_terms = {t for vals in db_summary.values() for t in vals}
        recurring_terms = _extract_recurring_ja_dialogue_terms(parsed, existing_terms)
        if recurring_terms:
            db_summary["RecurringDialogueTerms"] = recurring_terms
    sample_lines: list[dict[str, str]] = []
    total_sample_chars = 0
    max_per_sample_chars = 320
    max_total_sample_chars = 24_000
    for u in sample:
        trimmed = u.source_text[:max_per_sample_chars]
        if total_sample_chars + len(trimmed) > max_total_sample_chars:
            break
        sample_lines.append(
            {
                "file": u.file_name,
                "speaker": u.speaker,
                "text": trimmed,
            }
        )
        total_sample_chars += len(trimmed)
    user_payload = {
        "game_title": parsed.profile.game_title,
        "speaker_counts": roster,
        "database_terms": db_summary,
        "dialogue_sample": sample_lines,
    }
    return system_prompt, json.dumps(user_payload, ensure_ascii=False)


class GameStyleProfiler:
    """Stage 1 Auto-Profiler extracting narrative style, pronoun matrix, and glossary."""

    def __init__(
        self,
        config: AIProviderConfig,
        *,
        client: AIClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        pacer: TokenBucketPacer | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
        rng: Callable[[], float] = random.random,
        source_lang: str = "en",
        cancel_event: asyncio.Event | None = None,
    ) -> None:
        self.config = config
        self.source_lang = source_lang
        self._owns_client = client is None
        self._client = client
        self._transport = transport
        self._pacer = pacer
        self._sleep_fn = sleep_fn
        self._clock = clock
        self._rng = rng
        self._cancel_event = cancel_event

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def profile_project(
        self,
        parsed: ParsedProject,
        *,
        max_samples: int = 128,
    ) -> GameStyleProfile:
        """Analyze stratified dialogue samples and DB terms to build a GameStyleProfile."""
        if self.config.provider == "ollama" and is_translategemma(self.config.model_id):
            raise UnsupportedModelStageError(
                "translategemma cannot run Stage 1 Auto-Profiler; "
                "use a general reasoning/chat model"
            )

        openrouter_auto_schema = (
            self.config.provider == "openrouter"
            and not openrouter_prefers_prompt_json(self.config.model_id)
        )
        use_schema = self.config.output_format == "json_schema" or (
            self.config.output_format == "auto"
            and (self.config.provider in ("gemini", "ollama") or openrouter_auto_schema)
        )
        schema = _PROFILER_SCHEMA if use_schema else None
        sample = build_profiler_sample(
            parsed, max_samples=max_samples, source_lang=self.source_lang
        )
        roster = collect_speaker_roster(parsed)

        async def _call_profiler(active_schema: dict[str, Any] | None) -> Any:
            if self._cancel_event is not None and self._cancel_event.is_set():
                raise asyncio.CancelledError("Stage 1 profiler cancelled")
            sys_prompt, usr_prompt = _build_profiler_prompts(
                parsed,
                sample,
                roster,
                include_schema_shape=active_schema is None,
                source_lang=self.source_lang,
            )
            if self._client is not None:
                complete_kwargs: dict[str, Any] = {
                    "system_prompt": sys_prompt,
                    "user_prompt": usr_prompt,
                    "stage": "profiler",
                    "json_schema": active_schema,
                    "schema_name": "game_style_profile",
                }
                try:
                    sig = inspect.signature(self._client.complete)
                    params = sig.parameters
                    if "temperature_override" in params or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
                    ):
                        complete_kwargs["temperature_override"] = 0.0
                except (TypeError, ValueError):
                    pass
                return await self._client.complete(**complete_kwargs)
            async with AIClient(
                self.config,
                transport=self._transport,
                pacer=self._pacer,
                sleep_fn=self._sleep_fn,
                clock=self._clock,
                rng=self._rng,
                cancel_event=self._cancel_event,
            ) as client:
                return await client.complete(
                    system_prompt=sys_prompt,
                    user_prompt=usr_prompt,
                    stage="profiler",
                    json_schema=active_schema,
                    schema_name="game_style_profile",
                    temperature_override=0.0,
                )

        try:
            res = await _call_profiler(schema)
        except TranslationBackendError as exc:
            if (
                schema is not None
                and self.config.output_format == "auto"
                and not exc.fail_fast
                and exc.status_code in (400, 404, 422)
            ):
                res = await _call_profiler(None)
            else:
                raise

        if res.refused:
            raise AIRefusalError(
                res.refusal_reason or "profiler_refused",
                res.refusal_detail,
            )

        return _parse_profiler_response(res.text, parsed, source_lang=self.source_lang)
