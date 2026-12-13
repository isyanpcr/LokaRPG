"""Escape-code tokenizer, reversible normalizer, dual-mode shield, and dedup keys."""

from __future__ import annotations

import html
import re
from collections.abc import Iterable, Mapping, Sequence

from lokarpg.core.models import (
    DatabaseTerms,
    EscapeToken,
    EscapeTokenKind,
    NormalizationState,
    ShieldedPayload,
    ShieldMode,
    StutterMarker,
    UnitBucket,
)

SHIELD_TERM_TABLES: tuple[str, ...] = (
    "Items",
    "Skills",
    "Enemies",
    "Classes",
    "States",
    "MapInfos",
)

STAT_ACRONYMS: frozenset[str] = frozenset(
    {"HP", "MP", "TP", "EXP", "ATK", "DEF", "MAT", "MDF", "AGI", "LUK"}
)

COMMON_ENGLISH_TERMS: frozenset[str] = frozenset(
    {
        "apple",
        "badge",
        "bag",
        "book",
        "box",
        "bread",
        "cake",
        "candy",
        "card",
        "city",
        "cloud",
        "coat",
        "coffee",
        "coin",
        "crown",
        "crystal",
        "cup",
        "dark",
        "day",
        "death",
        "diary",
        "doll",
        "dream",
        "dress",
        "eye",
        "fire",
        "flower",
        "forest",
        "gem",
        "gift",
        "glass",
        "gold",
        "hand",
        "hat",
        "heart",
        "home",
        "hope",
        "house",
        "key",
        "letter",
        "life",
        "light",
        "love",
        "magic",
        "map",
        "medal",
        "memory",
        "milk",
        "mind",
        "moon",
        "night",
        "note",
        "photo",
        "picture",
        "plate",
        "potion",
        "power",
        "present",
        "rain",
        "ring",
        "river",
        "room",
        "sea",
        "secret",
        "shadow",
        "shield",
        "shirt",
        "shoe",
        "silver",
        "sky",
        "smile",
        "snow",
        "song",
        "soul",
        "spirit",
        "star",
        "stone",
        "story",
        "sun",
        "sword",
        "tea",
        "ticket",
        "time",
        "town",
        "toy",
        "tree",
        "water",
        "wind",
        "world",
        "angel",
        "boss",
        "boy",
        "cat",
        "dad",
        "demon",
        "doctor",
        "dog",
        "father",
        "ghost",
        "girl",
        "guard",
        "hero",
        "king",
        "knight",
        "mage",
        "man",
        "mom",
        "mother",
        "player",
        "prince",
        "princess",
        "queen",
        "soldier",
        "stranger",
        "thief",
        "witch",
        "woman",
    }
)


def is_common_english_term(term: str) -> bool:
    """Return True for single everyday English nouns/adjectives that shouldn't auto-lock."""
    cleaned = term.strip()
    if not cleaned or any(ch.isspace() for ch in cleaned):
        return False
    lower = cleaned.lower()
    if lower in COMMON_ENGLISH_TERMS:
        return True
    if len(lower) > 4 and lower.endswith("s") and not lower.endswith("ss"):
        return lower[:-1] in COMMON_ENGLISH_TERMS
    return False


_DUMMY_NAMES: tuple[str, ...] = (
    "Alex",
    "Maya",
    "Kevin",
    "Clara",
    "Oscar",
    "Bruno",
    "Victor",
    "Elena",
)

_BRACKET_PREFIX_RE = re.compile(
    r"\\(c|v|n|p|i|w|fs|px|py|oc|ow|af|pf|ii|iw|ia|is|it|ni|nw|na|ns|nt|nc|ac|an|pc|pn|ta)\[",
    re.IGNORECASE,
)
_BRACKET_NUM_ARG_RE = re.compile(r"[-+]?\d+\]")
_BRACKET_HEX_ARG_RE = re.compile(r"#[0-9A-Fa-f]{3}(?:[0-9A-Fa-f]{3})?\]")
_YANFLY_ANGLE_RE = re.compile(r"\\(?:nd[cr]?|nt[cr]?|n[cr]?|fn)<[^>]+>", re.IGNORECASE)
_YANFLY_FLAG_RE = re.compile(r"\\(?:fi|fb|fr)", re.IGNORECASE)
_HTML_LAYOUT_RE = re.compile(r"</?WordWrap>|<br>", re.IGNORECASE)
_VISUMZ_ANGLE_RE = re.compile(
    r"\\(?:FontChange|HexColor|CenterPicture|ChangeFace|picture)<[^>\r\n]+>",
    re.IGNORECASE,
)
_VISUMZ_STYLE_BRACKET_RE = re.compile(
    r"\\(?:OutlineColor|OutlineWidth|ActorFace|PartyFace|FaceIndex|TextDelay|Wait|CommonEvent)"
    r"\[[^\]\r\n]+\]",
    re.IGNORECASE,
)
_VISUMZ_WORD_FLAG_RE = re.compile(
    r"\\(?:ResetFont|ResetColor|NormalBG|DimBG|TransparentBG)(?!\w)",
    re.IGNORECASE,
)
_VISUMZ_CORE_BRACKET_RE = re.compile(
    r"\\(?:Class(?:Name)?|Skill(?:Name)?|Item(?:Name|Quantity)?|Weapon(?:Name|Quantity)?"
    r"|Armor(?:Name|Quantity)?|State(?:Name)?|Enemy(?:Name)?|Troop(?:Name)?)\[[^\]\r\n]+\]",
    re.IGNORECASE,
)
_VISUMZ_CORE_WORD_RE = re.compile(r"\\LastGainObj(?:Name)?(?!\w)", re.IGNORECASE)
_LOCALIZE_BRACE_RE = re.compile(
    r"\\(?:translate|tl|localize|locale|loc)\{[^\}\r\n]+\}",
    re.IGNORECASE,
)
_VISUMZ_ANGLE_TAG_RE = re.compile(
    r"<(?:"
    r"/?(?:b|i|Help|RNG|left|center|right|Caps|Upper|Lower|Alt|Chaos|ColorLock)"
    r"|line break|Next Page|Show|Hide|Enable|Disable"
    r"|(?:Auto|Shuffle)[^>\r\n]*"
    r"|(?:Position|Coordinates|Dimensions|Offset|Choice Width|Choice Indent|BgColor):[^>\r\n]+"
    r"|(?:BgImg|FgImg)[^>\r\n]*:[^>\r\n]+"
    r")>",
    re.IGNORECASE,
)
_PRINTF_RE = re.compile(r"%\d+")
_LEADING_NAMEBOX_RE = re.compile(r"^(?:\\(?:nd[cr]?|nt[cr]?|n[cr]?)<[^>]+>)", re.IGNORECASE)
_LEADING_ORNAMENTS_RE = re.compile(r"^((?:\.\.\.|…|[~♪])(?:\s*(?:\.\.\.|…|[~♪]))*\s*)")
_TRAILING_ORNAMENTS_RE = re.compile(r"(\s*(?:\.\.\.|…|[~♪])(?:\s*(?:\.\.\.|…|[~♪]))*)$")
_SENTENCE_SPLIT_RE = re.compile(
    r"((?:(?<!\bMr)(?<!\bMs)(?<!\bDr)(?<!\bJr)(?<!\bSr)(?<!\bSt)"
    r"(?<!\bMrs)(?<!\bProf)\.(?!\.)"
    r"|[.!?…]{2,}|[!?…]+)(?:\s+|$))",
    re.IGNORECASE,
)
_HONORIFIC_PROPER_NOUN_RE = re.compile(
    r"\b(?:(?:Mr|Mrs|Ms|Dr|Prof)\.|Sir)\s+([A-Z][a-zA-Z'-]{1,}(?:\s+[A-Z][a-zA-Z'-]{1,})?)"
)
_STUTTER_RE = re.compile(r"\b([A-Za-z])(?:-\1)+([A-Za-z]*)\b", re.IGNORECASE)
_ACRONYM_SPLIT_RE = re.compile(
    r"(\b(?:" + "|".join(sorted(STAT_ACRONYMS, key=len, reverse=True)) + r")\b)"
)
_FIRST_WORD_RE = re.compile(r"\b([A-Za-z][A-Za-z']*)\b")
_HYPHEN_WORD_RE = re.compile(r"\b([A-Za-z][A-Za-z']*(?:-[A-Za-z']+)*)\b")
_HTML_BOLD_RE = re.compile(
    r"<\s*(b|i|strong)\s+id\s*=\s*['\"]?(\d+)['\"]?\s*>(.*?)<\s*/\s*\1\s*>",
    re.IGNORECASE | re.DOTALL,
)
_HTML_BOLD_SPLIT_RE = re.compile(
    r"(<\s*(b|i|strong)\s+id\s*=\s*['\"]?\d+['\"]?\s*>.*?<\s*/\s*\2\s*>)",
    re.IGNORECASE | re.DOTALL,
)
_HTML_VOID_RE = re.compile(r"<\s*x\s+id\s*=\s*['\"]?(\d+)['\"]?\s*/?\s*>", re.IGNORECASE)
_HTML_VOID_SPLIT_RE = re.compile(r"(<\s*x\s+id\s*=\s*['\"]?\d+['\"]?\s*/?\s*>)", re.IGNORECASE)
_AI_TAG_RE = re.compile(r"<\s*([A-Za-z]+\d+)\s*>")


def _match_bracket_code(
    text: str,
    pos: int,
    *,
    depth: int = 0,
    max_depth: int = 1,
) -> tuple[str, str, int] | None:
    match = _BRACKET_PREFIX_RE.match(text, pos)
    if match is None:
        return None

    prefix = match.group(1).lower()
    arg_pos = match.end()
    if arg_pos >= len(text):
        return None

    if text[arg_pos] == "\\":
        if depth >= max_depth:
            return None
        nested = _match_bracket_code(text, arg_pos, depth=depth + 1, max_depth=max_depth)
        if nested is None:
            return None
        _, _, nested_end = nested
        if nested_end >= len(text) or text[nested_end] != "]":
            return None
        end_pos = nested_end + 1
        return prefix, text[pos:end_pos], end_pos

    num_match = _BRACKET_NUM_ARG_RE.match(text, arg_pos)
    if num_match is not None:
        end_pos = num_match.end()
        return prefix, text[pos:end_pos], end_pos

    if prefix in ("c", "oc"):
        hex_match = _BRACKET_HEX_ARG_RE.match(text, arg_pos)
        if hex_match is not None:
            end_pos = hex_match.end()
            return prefix, text[pos:end_pos], end_pos

    return None


def _classify_bracket_kind(prefix: str, raw: str) -> EscapeTokenKind:
    if prefix == "c":
        return "ESCAPE_COLOR"
    if "\\" in raw[1:]:
        return "ESCAPE_NESTED"
    if prefix in ("v", "n", "p", "i"):
        return "ESCAPE_CORE"
    return "ESCAPE_YANFLY"


def _match_escape_at(text: str, pos: int) -> EscapeToken | None:
    ch = text[pos]
    if ch == "\\":
        if text.startswith("\\\\", pos):
            return EscapeToken(kind="ESCAPE_LITERAL", raw="\\\\", code_key="\\\\")

        for core_re in (_VISUMZ_CORE_BRACKET_RE, _VISUMZ_CORE_WORD_RE, _LOCALIZE_BRACE_RE):
            core_hit = core_re.match(text, pos)
            if core_hit is not None:
                raw = core_hit.group(0)
                return EscapeToken(kind="ESCAPE_CORE", raw=raw, code_key=raw.lower())

        for yanfly_re in (_VISUMZ_ANGLE_RE, _VISUMZ_STYLE_BRACKET_RE, _VISUMZ_WORD_FLAG_RE):
            yanfly_hit = yanfly_re.match(text, pos)
            if yanfly_hit is not None:
                raw = yanfly_hit.group(0)
                return EscapeToken(kind="ESCAPE_YANFLY", raw=raw, code_key=raw.lower())

        angle_match = _YANFLY_ANGLE_RE.match(text, pos)
        if angle_match is not None:
            raw = angle_match.group(0)
            return EscapeToken(kind="ESCAPE_YANFLY", raw=raw, code_key=raw.lower())

        bracket_hit = _match_bracket_code(text, pos)
        if bracket_hit is not None:
            prefix, raw, _ = bracket_hit
            return EscapeToken(
                kind=_classify_bracket_kind(prefix, raw),
                raw=raw,
                code_key=raw.lower(),
            )

        flag_match = _YANFLY_FLAG_RE.match(text, pos)
        if flag_match is not None:
            raw = flag_match.group(0)
            return EscapeToken(kind="ESCAPE_YANFLY", raw=raw, code_key=raw.lower())

        if pos + 1 < len(text):
            nxt = text[pos + 1]
            raw = text[pos : pos + 2]
            if nxt in ("g", "G", "$"):
                return EscapeToken(kind="ESCAPE_CORE", raw=raw, code_key=raw.lower())
            if nxt in (".", "|", "!"):
                return EscapeToken(kind="ESCAPE_YANFLY", raw=raw, code_key=raw)
            if nxt in (">", "<"):
                return EscapeToken(kind="ESCAPE_WAIT_PAIR", raw=raw, code_key=raw)
            if nxt == "^":
                return EscapeToken(kind="ESCAPE_CARET", raw=raw, code_key=raw)
            if nxt in ("{", "}"):
                return EscapeToken(kind="ESCAPE_SIZE", raw=raw, code_key=raw)
        return None

    if ch == "<":
        for tag_re in (_HTML_LAYOUT_RE, _VISUMZ_ANGLE_TAG_RE):
            html_match = tag_re.match(text, pos)
            if html_match is not None:
                raw = html_match.group(0)
                return EscapeToken(kind="ESCAPE_YANFLY", raw=raw, code_key=raw.lower())
        return None

    if ch == "%":
        printf_match = _PRINTF_RE.match(text, pos)
        if printf_match is not None:
            raw = printf_match.group(0)
            return EscapeToken(kind="ESCAPE_PRINTF", raw=raw, code_key=raw)
        return None

    return None


def tokenize_mv_escapes(text: str) -> tuple[EscapeToken, ...]:
    """Tokenize MV core, nested, printf, and Yanfly escape codes deterministically."""
    tokens: list[EscapeToken] = []
    text_buf: list[str] = []
    pos = 0
    length = len(text)

    while pos < length:
        if text[pos] in ("\\", "<", "%"):
            matched = _match_escape_at(text, pos)
            if matched is not None:
                if text_buf:
                    tokens.append(EscapeToken(kind="TEXT", raw="".join(text_buf)))
                    text_buf.clear()
                tokens.append(matched)
                pos += len(matched.raw)
                continue
        text_buf.append(text[pos])
        pos += 1

    if text_buf:
        tokens.append(EscapeToken(kind="TEXT", raw="".join(text_buf)))

    return tuple(tokens)


def _sentence_case_segment(segment: str, capitalize_start: bool) -> tuple[str, bool]:
    """Convert an ALL-CAPS prose segment to sentence case while preserving stat acronyms."""
    parts = _ACRONYM_SPLIT_RE.split(segment)
    out: list[str] = []
    need_cap = capitalize_start

    for idx, part in enumerate(parts):
        if idx % 2 == 1:
            out.append(part)
            need_cap = False
            continue

        chars = list(part.lower())
        for pos, ch in enumerate(chars):
            if ch.isalpha():
                if need_cap:
                    chars[pos] = ch.upper()
                    need_cap = False
            elif ch in (".", "!", "?", "…"):
                need_cap = True
        out.append("".join(chars))

    return "".join(out), need_cap


def _normalize_all_caps(text: str) -> tuple[str, bool]:
    tokens = tokenize_mv_escapes(text)
    plain_text = "".join(t.raw for t in tokens if t.kind == "TEXT")
    prose_without_acronyms = _ACRONYM_SPLIT_RE.sub("", plain_text)
    upper_count = sum(1 for ch in prose_without_acronyms if ch.isupper())
    lower_count = sum(1 for ch in prose_without_acronyms if ch.islower())

    if upper_count <= 3 or lower_count > 0:
        return text, False

    out: list[str] = []
    need_cap = True
    for tok in tokens:
        if tok.kind == "TEXT":
            converted, need_cap = _sentence_case_segment(tok.raw, need_cap)
            out.append(converted)
        else:
            out.append(tok.raw)
    return "".join(out), True


def _split_tokens_by_sentence(tokens: Sequence[EscapeToken]) -> list[list[EscapeToken]]:
    """Group tokens into sentences, splitting only within TEXT spans (never inside escapes)."""
    sentences: list[list[EscapeToken]] = [[]]
    for tok in tokens:
        if tok.kind != "TEXT":
            sentences[-1].append(tok)
            continue

        parts = _SENTENCE_SPLIT_RE.split(tok.raw)
        for idx in range(0, len(parts), 2):
            body_part = parts[idx]
            delim_part = parts[idx + 1] if idx + 1 < len(parts) else ""
            if body_part or delim_part:
                sentences[-1].append(EscapeToken(kind="TEXT", raw=body_part + delim_part))
            if delim_part:
                sentences.append([])

    if len(sentences) > 1 and not sentences[-1]:
        sentences.pop()
    return sentences


def _strip_stutters(text: str) -> tuple[str, tuple[StutterMarker, ...]]:
    sentences = _split_tokens_by_sentence(tokenize_mv_escapes(text))
    rebuilt: list[str] = []
    markers: list[StutterMarker] = []

    for s_idx, sent_tokens in enumerate(sentences):
        word_counter = 0
        for tok in sent_tokens:
            if tok.kind != "TEXT":
                rebuilt.append(tok.raw)
                continue

            last = 0
            out_chunks: list[str] = []
            for word_match in _HYPHEN_WORD_RE.finditer(tok.raw):
                stutter_match = _STUTTER_RE.fullmatch(word_match.group(1))
                if stutter_match is not None:
                    first, rest = stutter_match.group(1), stutter_match.group(2)
                    markers.append(
                        StutterMarker(
                            sentence_index=s_idx,
                            word_index=word_counter,
                            upper_initial=first.isupper(),
                        )
                    )
                    out_chunks.append(tok.raw[last : word_match.start()])
                    out_chunks.append(f"{first}{rest}")
                    last = word_match.end()
                word_counter += 1

            out_chunks.append(tok.raw[last:])
            rebuilt.append("".join(out_chunks))

    return "".join(rebuilt), tuple(markers)


def _apply_stutter_to_word(word: str, upper_initial: bool) -> str:
    if not word:
        return word
    keep_upper = upper_initial or word[0].isupper()
    lead = word[0].upper() if keep_upper else word[0].lower()
    return f"{lead}-{word.lower()}"


def _restore_stutters(text: str, markers: tuple[StutterMarker, ...]) -> str:
    if not markers:
        return text

    sentences = _split_tokens_by_sentence(tokenize_mv_escapes(text))
    by_sentence: dict[int, list[StutterMarker]] = {}
    for marker in markers:
        by_sentence.setdefault(marker.sentence_index, []).append(marker)

    rebuilt: list[str] = []
    for s_idx, sent_tokens in enumerate(sentences):
        sent_markers = by_sentence.get(s_idx)
        if not sent_markers:
            rebuilt.extend(t.raw for t in sent_tokens)
            continue

        word_positions: list[tuple[int, int, int, str]] = []
        for t_idx, tok in enumerate(sent_tokens):
            if tok.kind != "TEXT":
                continue
            for m in _FIRST_WORD_RE.finditer(tok.raw):
                word_positions.append((t_idx, m.start(), m.end(), m.group(1)))

        if not word_positions:
            rebuilt.extend(t.raw for t in sent_tokens)
            continue

        replacements: dict[tuple[int, int], tuple[int, str]] = {}
        used_word_slots: set[int] = set()
        for marker in sent_markers:
            slot = min(marker.word_index, len(word_positions) - 1)
            while slot in used_word_slots and slot + 1 < len(word_positions):
                slot += 1
            if slot in used_word_slots:
                continue
            used_word_slots.add(slot)
            t_idx, start, end, word = word_positions[slot]
            replacements[(t_idx, start)] = (
                end,
                _apply_stutter_to_word(word, marker.upper_initial),
            )

        for t_idx, tok in enumerate(sent_tokens):
            if tok.kind != "TEXT":
                rebuilt.append(tok.raw)
                continue
            token_edits = [
                (start, end, rep)
                for (et_idx, start), (end, rep) in replacements.items()
                if et_idx == t_idx
            ]
            if not token_edits:
                rebuilt.append(tok.raw)
                continue
            token_edits.sort()
            last = 0
            for start, end, rep in token_edits:
                rebuilt.append(tok.raw[last:start])
                rebuilt.append(rep)
                last = end
            rebuilt.append(tok.raw[last:])

    return "".join(rebuilt)


def normalize_for_translation(text: str) -> NormalizationState:
    """Filter non-translatable noise and strip outer metadata, ALL CAPS, and stutters."""
    tokens = tokenize_mv_escapes(text)
    plain = "".join(t.raw for t in tokens if t.kind == "TEXT")
    if not re.search(r"[A-Za-z]", plain):
        return NormalizationState(
            original_text=text,
            normalized_body="",
            skip_translation=True,
        )

    lead_len = len(text) - len(text.lstrip())
    leading_spaces = text[:lead_len]
    stripped = text[lead_len:]
    trail_len = len(stripped) - len(stripped.rstrip())
    trailing_spaces = stripped[len(stripped) - trail_len :] if trail_len else ""
    work = stripped[: len(stripped) - trail_len] if trail_len else stripped

    leading_namebox = ""
    namebox_match = _LEADING_NAMEBOX_RE.match(work)
    if namebox_match is not None:
        leading_namebox = namebox_match.group(0)
        work = work[len(leading_namebox) :]

    trailing_caret = ""
    work_tokens = tokenize_mv_escapes(work)
    if work_tokens and work_tokens[-1].kind == "ESCAPE_CARET":
        trailing_caret = work_tokens[-1].raw
        raw_prefix = work[: -len(trailing_caret)]
        # Preserve optional spaces right before trailing \^ inside trailing_caret.
        trimmed_prefix = raw_prefix.rstrip()
        trailing_caret = raw_prefix[len(trimmed_prefix) :] + trailing_caret
        work = trimmed_prefix

    leading_ornaments = ""
    lead_orn_match = _LEADING_ORNAMENTS_RE.match(work)
    if lead_orn_match is not None:
        leading_ornaments = lead_orn_match.group(1)
        work = work[len(leading_ornaments) :]

    trailing_ornaments = ""
    trail_orn_match = _TRAILING_ORNAMENTS_RE.search(work)
    if trail_orn_match is not None:
        trailing_ornaments = trail_orn_match.group(1)
        work = work[: trail_orn_match.start()]

    work, was_all_caps = _normalize_all_caps(work)
    work, stutters = _strip_stutters(work)

    return NormalizationState(
        original_text=text,
        normalized_body=work,
        skip_translation=False,
        leading_spaces=leading_spaces,
        trailing_spaces=trailing_spaces,
        leading_namebox=leading_namebox,
        leading_ornaments=leading_ornaments,
        trailing_ornaments=trailing_ornaments,
        trailing_caret=trailing_caret,
        was_all_caps=was_all_caps,
        stutters=stutters,
    )


def restore_normalization(translated_body: str, state: NormalizationState) -> str:
    """Re-apply stutters, ALL CAPS casing, ornaments, namebox, caret, and outer spaces."""
    if state.skip_translation:
        return state.original_text

    body = _restore_stutters(translated_body, state.stutters)
    if state.was_all_caps:
        tokens = tokenize_mv_escapes(body)
        body = "".join(t.raw.upper() if t.kind == "TEXT" else t.raw for t in tokens)

    return (
        f"{state.leading_spaces}"
        f"{state.leading_namebox}"
        f"{state.leading_ornaments}"
        f"{body}"
        f"{state.trailing_ornaments}"
        f"{state.trailing_caret}"
        f"{state.trailing_spaces}"
    )


def collect_shield_terms(database: DatabaseTerms) -> tuple[str, ...]:
    """Collect protected database terms (excluding Actors and common words) sorted longest-first."""
    terms: set[str] = set()
    for table in SHIELD_TERM_TABLES:
        for term in database.terms_by_table.get(table, ()):
            cleaned = term.strip()
            if (
                cleaned
                and cleaned.upper() not in STAT_ACRONYMS
                and not is_common_english_term(cleaned)
            ):
                terms.add(cleaned)
    return tuple(sorted(terms, key=lambda t: (-len(t), t)))


def collect_actor_shield_terms(database: DatabaseTerms) -> tuple[str, ...]:
    """Collect non-generic Actor names from database sorted longest-first."""
    terms: set[str] = set()
    for term in database.terms_by_table.get("Actors", ()):
        cleaned = term.strip()
        if cleaned and cleaned.upper() not in STAT_ACRONYMS and not is_common_english_term(cleaned):
            terms.add(cleaned)
    return tuple(sorted(terms, key=lambda t: (-len(t), t)))


def _protect_honorific_proper_nouns(
    items: Sequence[tuple[bool, EscapeToken | str]],
) -> list[tuple[bool, EscapeToken | str]]:
    out: list[tuple[bool, EscapeToken | str]] = []
    for is_term, payload in items:
        if is_term:
            out.append((is_term, payload))
            continue
        assert isinstance(payload, EscapeToken)
        if payload.kind != "TEXT":
            out.append((is_term, payload))
            continue
        last = 0
        for match in _HONORIFIC_PROPER_NOUN_RE.finditer(payload.raw):
            tail_start, tail_end = match.span(1)
            if tail_start > last:
                out.append((False, EscapeToken(kind="TEXT", raw=payload.raw[last:tail_start])))
            out.append((True, match.group(1)))
            last = tail_end
        if last < len(payload.raw):
            out.append((False, EscapeToken(kind="TEXT", raw=payload.raw[last:])))
    return out


def split_text_with_terms(
    tokens: Sequence[EscapeToken],
    terms: Sequence[str],
    *,
    ignore_case: bool = False,
) -> list[tuple[bool, EscapeToken | str]]:
    """Expand tokens into `(is_protected_term, token_or_term_str)` items."""
    if not terms:
        return [(False, tok) for tok in tokens]

    flags = re.IGNORECASE if ignore_case else 0
    term_re = re.compile(
        r"(?<!\w)(?:" + "|".join(re.escape(t) for t in terms) + r")(?!\w)",
        flags,
    )
    items: list[tuple[bool, EscapeToken | str]] = []
    for tok in tokens:
        if tok.kind != "TEXT":
            items.append((False, tok))
            continue

        last = 0
        for m in term_re.finditer(tok.raw):
            if m.start() > last:
                items.append((False, EscapeToken(kind="TEXT", raw=tok.raw[last : m.start()])))
            items.append((True, m.group(0)))
            last = m.end()
        if last < len(tok.raw):
            items.append((False, EscapeToken(kind="TEXT", raw=tok.raw[last:])))

    return items


def _find_matching_color_reset(
    items: Sequence[tuple[bool, EscapeToken | str]],
    open_idx: int,
    close_indices: Mapping[int, tuple[str, str]] | None = None,
) -> int | None:
    r"""Find matching `\C[0]` only if no intervening color change or outer close precedes it."""
    for j in range(open_idx + 1, len(items)):
        if close_indices and j in close_indices:
            return None
        is_term, payload = items[j]
        if is_term:
            continue
        assert isinstance(payload, EscapeToken)
        if payload.kind == "ESCAPE_COLOR":
            if payload.code_key == "\\c[0]":
                return j
            return None
    return None


def _find_matching_style_reset(
    items: Sequence[tuple[bool, EscapeToken | str]],
    open_idx: int,
    close_indices: Mapping[int, tuple[str, str]],
) -> int | None:
    r"""Find matching `\fr` for `\fi`/`\fb` without intervening styles or crossing tags."""
    for j in range(open_idx + 1, len(items)):
        if j in close_indices:
            return None
        is_term, payload = items[j]
        if is_term:
            continue
        assert isinstance(payload, EscapeToken)
        if payload.kind == "ESCAPE_YANFLY":
            if payload.code_key == "\\fr":
                return j
            if payload.code_key in ("\\fi", "\\fb"):
                return None
    return None


def _item_ends_with_space(item: tuple[bool, EscapeToken | str]) -> bool:
    is_term, payload = item
    if is_term:
        return False
    assert isinstance(payload, EscapeToken)
    return payload.kind == "TEXT" and bool(payload.raw) and payload.raw[-1].isspace()


def _item_starts_with_space(item: tuple[bool, EscapeToken | str]) -> bool:
    is_term, payload = item
    if is_term:
        return False
    assert isinstance(payload, EscapeToken)
    return payload.kind == "TEXT" and bool(payload.raw) and payload.raw[0].isspace()


def _mask_free_html(
    items: Sequence[tuple[bool, EscapeToken | str]],
) -> tuple[
    str,
    dict[str, str],
    dict[str, tuple[str, str, bool, bool]],
    dict[str, tuple[bool, bool]],
    dict[str, tuple[bool, bool]],
]:
    next_id = 0
    inline_map: dict[str, str] = {}
    pair_map: dict[str, tuple[str, str, bool, bool]] = {}
    void_spacing: dict[str, tuple[bool, bool]] = {}
    pair_outer_spacing: dict[str, tuple[bool, bool]] = {}
    close_indices: dict[int, tuple[str, str]] = {}
    open_stack: list[tuple[str, str]] = []
    out: list[str] = []

    for idx, (is_term, payload) in enumerate(items):
        if idx in close_indices:
            _, html_tag = open_stack.pop()
            out.append(f"</{html_tag}>")
            continue

        if is_term:
            assert isinstance(payload, str)
            tag_id = str(next_id)
            next_id += 1
            inline_map[tag_id] = payload
            void_spacing[tag_id] = (
                _item_ends_with_space(items[idx - 1]) if idx > 0 else False,
                _item_starts_with_space(items[idx + 1]) if idx + 1 < len(items) else False,
            )
            out.append(f'<x id="{tag_id}"/>')
            continue

        assert isinstance(payload, EscapeToken)
        if payload.kind == "TEXT":
            out.append(payload.raw)
            continue

        close_idx: int | None = None
        html_tag: str | None = None
        if payload.kind == "ESCAPE_COLOR" and payload.code_key != "\\c[0]":
            close_idx = _find_matching_color_reset(items, idx, close_indices)
            html_tag = "b"
        elif payload.kind == "ESCAPE_YANFLY" and payload.code_key in ("\\fi", "\\fb"):
            close_idx = _find_matching_style_reset(items, idx, close_indices)
            html_tag = "i" if payload.code_key == "\\fi" else "strong"

        if close_idx is not None and html_tag is not None:
            close_tok = items[close_idx][1]
            assert isinstance(close_tok, EscapeToken)
            tag_id = str(next_id)
            next_id += 1
            inner_parts = [
                it[1].raw if isinstance(it[1], EscapeToken) else it[1]
                for it in items[idx + 1 : close_idx]
            ]
            inner_joined = "".join(inner_parts)
            had_lead = inner_joined.startswith(" ")
            had_trail = inner_joined.endswith(" ")
            pair_map[tag_id] = (payload.raw, close_tok.raw, had_lead, had_trail)
            pair_outer_spacing[tag_id] = (
                _item_ends_with_space(items[idx - 1]) if idx > 0 else False,
                _item_starts_with_space(items[close_idx + 1])
                if close_idx + 1 < len(items)
                else False,
            )
            close_indices[close_idx] = (tag_id, html_tag)
            open_stack.append((tag_id, html_tag))
            out.append(f'<{html_tag} id="{tag_id}">')
            continue

        tag_id = str(next_id)
        next_id += 1
        inline_map[tag_id] = payload.raw
        void_spacing[tag_id] = (
            _item_ends_with_space(items[idx - 1]) if idx > 0 else False,
            _item_starts_with_space(items[idx + 1]) if idx + 1 < len(items) else False,
        )
        out.append(f'<x id="{tag_id}"/>')

    return "".join(out), inline_map, pair_map, void_spacing, pair_outer_spacing


def _text_token_ends_alnum(item: tuple[bool, EscapeToken | str]) -> bool:
    is_term, payload = item
    if is_term:
        return False
    assert isinstance(payload, EscapeToken)
    return payload.kind == "TEXT" and bool(payload.raw) and payload.raw[-1].isalnum()


def _text_token_starts_alnum(item: tuple[bool, EscapeToken | str]) -> bool:
    is_term, payload = item
    if is_term:
        return False
    assert isinstance(payload, EscapeToken)
    return payload.kind == "TEXT" and bool(payload.raw) and payload.raw[0].isalnum()


def _mask_free_plain(
    items: Sequence[tuple[bool, EscapeToken | str]],
    source_text: str,
) -> tuple[str, dict[str, str], dict[str, tuple[bool, bool]]]:
    inline_map: dict[str, str] = {}
    void_spacing: dict[str, tuple[bool, bool]] = {}
    used_tokens: set[str] = set()
    source_lower = source_text.lower()
    name_idx = 0
    num_val = 7391
    opaque_idx = 0
    out: list[str] = []

    def next_opaque() -> str:
        nonlocal opaque_idx
        while True:
            cand = f"ZXC{opaque_idx:02d}"
            opaque_idx += 1
            if cand.lower() not in source_lower and cand not in used_tokens:
                used_tokens.add(cand)
                return cand

    def next_dummy_name() -> str:
        nonlocal name_idx
        while name_idx < len(_DUMMY_NAMES):
            cand = _DUMMY_NAMES[name_idx]
            name_idx += 1
            if (
                not re.search(rf"\b{re.escape(cand)}\b", source_text, re.IGNORECASE)
                and cand not in used_tokens
            ):
                used_tokens.add(cand)
                return cand
        return next_opaque()

    def next_sentinel_num() -> str:
        nonlocal num_val
        while str(num_val) in source_text or str(num_val) in used_tokens:
            num_val += 1
        cand = str(num_val)
        num_val += 1
        used_tokens.add(cand)
        return cand

    def emit_opaque(idx: int, raw_value: str) -> None:
        tok = next_opaque()
        inline_map[tok] = raw_value
        pad_before = _text_token_ends_alnum(items[idx - 1]) if idx > 0 else False
        pad_after = _text_token_starts_alnum(items[idx + 1]) if idx + 1 < len(items) else False
        void_spacing[tok] = (pad_before, pad_after)
        if pad_before:
            out.append(" ")
        out.append(tok)
        if pad_after:
            out.append(" ")

    for idx, (is_term, payload) in enumerate(items):
        if is_term:
            assert isinstance(payload, str)
            emit_opaque(idx, payload)
            continue

        assert isinstance(payload, EscapeToken)
        if payload.kind == "TEXT":
            out.append(payload.raw)
            continue

        lower = payload.code_key
        if lower.startswith(("\\n[", "\\p[")):
            tok = next_dummy_name()
            inline_map[tok] = payload.raw
            out.append(tok)
        elif lower.startswith("\\v[") or payload.kind == "ESCAPE_PRINTF":
            tok = next_sentinel_num()
            inline_map[tok] = payload.raw
            out.append(tok)
        else:
            emit_opaque(idx, payload.raw)

    return "".join(out), inline_map, void_spacing


def _ai_tag_prefix(tok: EscapeToken) -> str:
    lower = tok.code_key
    if lower.startswith("\\n["):
        return "N"
    if lower.startswith("\\p["):
        return "P"
    if lower.startswith("\\v["):
        return "V"
    if tok.kind == "ESCAPE_COLOR":
        return "C"
    if lower.startswith("\\i["):
        return "I"
    if tok.kind == "ESCAPE_PRINTF":
        return "F"
    if lower in ("\\g", "\\$"):
        return "G"
    return "Y"


def _mask_ai(
    items: Sequence[tuple[bool, EscapeToken | str]],
    source_text: str,
) -> tuple[str, dict[str, str]]:
    inline_map: dict[str, str] = {}
    counters: dict[str, int] = {}
    term_idx = 0
    out: list[str] = []

    def alloc_tag(prefix: str, start_at: int) -> str:
        idx = counters.get(prefix, start_at)
        while True:
            tag = f"<{prefix}{idx}>"
            idx += 1
            if tag not in source_text and tag not in inline_map:
                counters[prefix] = idx
                return tag

    for is_term, payload in items:
        if is_term:
            assert isinstance(payload, str)
            tag = alloc_tag("T", term_idx)
            term_idx = counters["T"]
            inline_map[tag] = payload
            out.append(tag)
            continue

        assert isinstance(payload, EscapeToken)
        if payload.kind == "TEXT":
            out.append(payload.raw)
            continue

        tag = alloc_tag(_ai_tag_prefix(payload), 1)
        inline_map[tag] = payload.raw
        out.append(tag)

    return "".join(out), inline_map


def shield_text(
    text: str,
    *,
    mode: ShieldMode = "free_plain",
    protected_terms: Iterable[str] = (),
    normalize: bool = True,
    ignore_case: bool | None = None,
) -> ShieldedPayload:
    """Normalize and mask MV escape codes and optional database terms."""
    if normalize:
        state = normalize_for_translation(text)
    else:
        state = NormalizationState(original_text=text, normalized_body=text)
    if state.skip_translation:
        return ShieldedPayload(
            mode=mode,
            masked_text=text,
            skip_translation=True,
            normalization=state,
        )

    sorted_terms = tuple(
        sorted(
            {
                t.strip()
                for t in protected_terms
                if t.strip() and t.strip().upper() not in STAT_ACRONYMS
            },
            key=lambda t: (-len(t), t),
        )
    )
    tokens = tokenize_mv_escapes(state.normalized_body)
    case_insensitive = state.was_all_caps if ignore_case is None else ignore_case
    items = split_text_with_terms(tokens, sorted_terms, ignore_case=case_insensitive)
    if mode in ("free_html", "free_plain") and not case_insensitive:
        items = _protect_honorific_proper_nouns(items)

    pair_map: dict[str, tuple[str, str, bool, bool]] = {}
    void_spacing: dict[str, tuple[bool, bool]] = {}
    pair_outer_spacing: dict[str, tuple[bool, bool]] = {}
    if mode == "free_html":
        masked, inline_map, pair_map, void_spacing, pair_outer_spacing = _mask_free_html(items)
    elif mode == "free_plain":
        masked, inline_map, void_spacing = _mask_free_plain(items, state.normalized_body)
    elif mode == "ai":
        masked, inline_map = _mask_ai(items, state.normalized_body)
    else:
        raise ValueError(f"Unsupported shield mode: {mode}")

    return ShieldedPayload(
        mode=mode,
        masked_text=masked,
        skip_translation=False,
        normalization=state,
        inline_map=inline_map,
        pair_map=pair_map,
        void_spacing=void_spacing,
        pair_outer_spacing=pair_outer_spacing,
    )


def _needs_leading_space(prev_txt: str, had_before: bool) -> bool:
    return (
        had_before
        and bool(prev_txt)
        and not prev_txt[-1].isspace()
        and bool(re.search(r"[A-Za-z0-9,;:.!?)\]]$", prev_txt))
    )


def _needs_trailing_space(next_part: str, had_after: bool) -> bool:
    return had_after and bool(next_part) and not next_part[0].isspace() and next_part[0].isalnum()


def _split_html_paired_tags(body: str) -> list[str]:
    parts: list[str] = []
    last = 0
    for match in _HTML_BOLD_RE.finditer(body):
        parts.append(body[last : match.start()])
        parts.append(match.group(0))
        last = match.end()
    parts.append(body[last:])
    return parts


def _restore_bold_tags_with_spacing(
    body: str,
    pair_map: dict[str, tuple[str, str, bool, bool]],
    pair_outer_spacing: dict[str, tuple[bool, bool]],
) -> str:
    while _HTML_BOLD_RE.search(body):
        parts = _split_html_paired_tags(body)
        if len(parts) == 1:
            break
        rebuilt: list[str] = []
        changed = False
        for idx, part in enumerate(parts):
            if idx % 2 == 0:
                rebuilt.append(part)
                continue
            m = _HTML_BOLD_RE.fullmatch(part)
            if m is None:
                rebuilt.append(part)
                continue
            changed = True
            tag_id, inner = m.group(2), m.group(3)
            entry = pair_map.get(tag_id)
            if entry is None:
                rebuilt.append(inner)
                continue
            open_code, close_code, had_lead, had_trail = entry
            if not had_lead:
                inner = inner.lstrip(" ")
            if not had_trail:
                inner = inner.rstrip(" ")
            had_before, had_after = pair_outer_spacing.get(tag_id, (False, False))
            if _needs_leading_space("".join(rebuilt), had_before):
                rebuilt.append(" ")
            rebuilt.append(f"{open_code}{inner}{close_code}")
            next_part = parts[idx + 1] if idx + 1 < len(parts) else ""
            if _needs_trailing_space(next_part, had_after):
                rebuilt.append(" ")
        updated = "".join(rebuilt)
        if not changed or updated == body:
            break
        body = updated
    return body


_TIGHT_PREFIX_CODES: tuple[str, ...] = (
    "\\c[",
    "\\i[",
    "\\ii[",
    "\\iw[",
    "\\ia[",
    "\\is[",
    "\\fi",
    "\\fb",
    "\\fs[",
    "\\{",
    "\\}",
    "<b>",
    "<i>",
)


def _is_tight_prefix_escape(orig: str) -> bool:
    lower = orig.lower()
    if lower == "\\c[0]":
        return False
    return lower.startswith(_TIGHT_PREFIX_CODES)


def _restore_void_tags_with_spacing(
    body: str,
    inline_map: dict[str, str],
    void_spacing: dict[str, tuple[bool, bool]],
) -> str:
    parts = _HTML_VOID_SPLIT_RE.split(body)
    if len(parts) == 1:
        return body

    rebuilt: list[str] = []
    strip_next_leading_space = False
    for idx, part in enumerate(parts):
        if idx % 2 == 0:
            if strip_next_leading_space:
                strip_next_leading_space = False
                if part.startswith(" "):
                    stripped = part.lstrip(" ")
                    if stripped and not stripped.startswith(("\n", "\r")):
                        part = stripped
            rebuilt.append(part)
            continue
        id_match = _HTML_VOID_RE.fullmatch(part)
        if id_match is None:
            rebuilt.append(part)
            continue
        tag_id = id_match.group(1)
        orig = inline_map.get(tag_id)
        if orig is None:
            rebuilt.append(part)
            continue
        had_before, had_after = void_spacing.get(tag_id, (False, False))
        if _needs_leading_space("".join(rebuilt), had_before):
            rebuilt.append(" ")
        rebuilt.append(orig)
        next_part = parts[idx + 1] if idx + 1 < len(parts) else ""
        if _needs_trailing_space(next_part, had_after):
            rebuilt.append(" ")
        elif not had_after and _is_tight_prefix_escape(orig):
            strip_next_leading_space = True
    return "".join(rebuilt)


def unshield_text(
    translated_masked: str,
    payload: ShieldedPayload,
    *,
    restore_norm: bool = True,
) -> str:
    """Restore masked placeholders/tags and optionally re-apply normalization state."""
    if payload.skip_translation:
        return payload.normalization.original_text

    body = translated_masked
    if payload.mode == "free_html":
        body = html.unescape(body)
        body = _restore_bold_tags_with_spacing(
            body,
            payload.pair_map,
            payload.pair_outer_spacing,
        )
        body = _restore_void_tags_with_spacing(
            body,
            payload.inline_map,
            payload.void_spacing,
        )
    elif payload.mode == "free_plain":
        # Restore ZXC and sentinel digits before dummy names so adjacent tokens get word bounds.
        opaque_items = [(k, v) for k, v in payload.inline_map.items() if k.startswith("ZXC")]
        digit_items = [(k, v) for k, v in payload.inline_map.items() if k.isdigit()]
        name_items = [
            (k, v)
            for k, v in payload.inline_map.items()
            if not k.startswith("ZXC") and not k.isdigit()
        ]

        for placeholder, original in sorted(opaque_items, key=lambda kv: -len(kv[0])):
            suffix = placeholder[3:]
            pad_before, pad_after = payload.void_spacing.get(placeholder, (False, False))
            lead_ws = r"[ \t]?" if pad_before else ""
            trail_ws = r"[ \t]?" if pad_after else ""
            pat = re.compile(
                rf"{lead_ws}ZXC\s*{re.escape(suffix)}(?!\d){trail_ws}",
                re.IGNORECASE,
            )
            body = pat.sub(lambda _m, rep=original: rep, body)

        for placeholder, original in sorted(digit_items, key=lambda kv: -len(kv[0])):
            pat = re.compile(rf"(?<!\d){re.escape(placeholder)}(?!\d)")
            body = pat.sub(lambda _m, rep=original: rep, body)

        for placeholder, original in sorted(name_items, key=lambda kv: -len(kv[0])):
            exact_pat = re.compile(rf"\b{re.escape(placeholder)}\b")
            updated, count = exact_pat.subn(lambda _m, rep=original: rep, body)
            if count == 0:
                ci_pat = re.compile(rf"\b{re.escape(placeholder)}\b", re.IGNORECASE)
                updated = ci_pat.sub(lambda _m, rep=original: rep, body)
            body = updated
    elif payload.mode == "ai":
        lookup = {k.upper(): v for k, v in payload.inline_map.items()}
        body = _AI_TAG_RE.sub(
            lambda m: lookup.get(f"<{m.group(1).upper()}>", m.group(0)),
            body,
        )
    else:
        raise ValueError(f"Unsupported shield mode: {payload.mode}")

    if restore_norm:
        return restore_normalization(body, payload.normalization)
    return body


def make_dedup_key(
    bucket: UnitBucket,
    speaker: str,
    normalized_source: str,
    *,
    speaker_style: str | None = None,
) -> tuple[str, str, str]:
    """Build a context-scoped deduplication key preventing cross-bucket collisions."""
    if bucket == "DIALOGUE":
        register = speaker_style if speaker_style else speaker
    else:
        register = speaker_style if speaker_style else "neutral"
    return (bucket, register, normalized_source)
