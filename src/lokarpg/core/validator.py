"""3-layer EN->ID token validator, row quarantine, and structure invariant checks."""

from __future__ import annotations

import logging
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from lokarpg.core.models import (
    EscapeToken,
    ParsedProject,
    QuarantinedUnit,
    UnitBucket,
    ValidationBatchReport,
    ValidationIssue,
    ValidationResult,
)
from lokarpg.core.script_detect import _JP_SCRIPT_RE, has_translatable_script
from lokarpg.core.shield import (
    _LEADING_NAMEBOX_RE,
    _LEADING_ORNAMENTS_RE,
    _slice_tokens_range,
    extract_executable_syntax_tokens,
    normalize_for_translation,
    strip_inline_speaker_for_check,
    strip_ruby_tags,
    strip_trailing_ornaments,
    tokenize_mv_escapes,
)

_VAL_ALPHA_RE = re.compile(r"[A-Za-z]")
_VAL_ALNUM_RE = re.compile(r"[A-Za-z0-9]")
_ASCII_LATIN_WORD_RE = re.compile(r"(?<![\\A-Za-z])[A-Za-z]{2,}(?![A-Za-z0-9])")
_INTERNAL_TAG_RE = re.compile(
    r"</?(?:"
    r"\s*[TNVCPIGFY]\d{1,6}(?!\d)(?:[^<>\r\n]{0,80}>|\s*[:=][^<>\r\n]{0,80}|(?![0-9A-Za-z]))"
    r"|\s*[TNVCPIGFY]\*(?:[^<>\r\n]{0,80}>|\s*[:=][^<>\r\n]{0,80})?"
    r"|\s*T\s*:[^<>\r\n]{0,80}>"
    r"|(?:b|i|strong|x)\s+id\s*=\s*['\"]?\d{1,6}['\"]?\s*/?>"
    r")",
    re.IGNORECASE,
)
_ZXC_LEAK_RE = re.compile(r"\bZXC\s*\d{2,4}\b", re.IGNORECASE)
_UNEXPECTED_ANGLE_TAG_RE = re.compile(r"</?[A-Za-z][^<>\r\n]{0,60}>")
_FACE_TAG_RE = re.compile(r"\[face:[^\]\r\n]+\]", re.IGNORECASE)
_SPACED_MATH_RHS_RE = re.compile(r"\s+(?:\d+(?:[.,]\d+)?|[A-Za-z]\b)")
_DELIMITED_CLOSING_KEYS: frozenset[str] = frozenset({"\\c[0]", "\\}"})
_UNDELIMITED_CLOSING_KEYS: frozenset[str] = frozenset(
    {"\\c", "\\fr", "\\resetcolor", "\\resetfont", "\\fi", "\\fb"}
)
_ID_RIGHT_CLITIC_RE = re.compile(r"^(?:ku|mu|nya|lah|kah|pun)(?![A-Za-z])", re.IGNORECASE)
_MIDWORD_RAW_UNDELIMITED_RE = re.compile(
    r"[A-Za-z](\\(?:c(?!\[)|fr|resetcolor|resetfont|fi|fb))(?=[A-Za-z])",
    re.IGNORECASE,
)
_PAUSE_CODE_KEYS: frozenset[str] = frozenset({r"\.", r"\|", r"\!"})
_WORD_CHAR_RE = re.compile(r"\w")

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class StructureAnomaly:
    """Structural issue bound to its skeleton index and local command state."""

    key: tuple[Any, ...]
    issue: ValidationIssue


def _is_spaced_math_comparison(text: str, start: int, end: int) -> bool:
    """Ignore space-padded `< T1 >` inside binary comparisons such as `x < T1 > 0`."""
    matched = text[start:end]
    if len(matched) < 5 or matched.startswith("</") or not matched[1].isspace():
        return False
    if not matched[-2].isspace():
        return False
    inner = matched[1:-1].strip()
    if not (len(inner) >= 2 and inner[0].isalpha() and inner[1:].isdigit()):
        return False
    if start < 2 or not text[start - 1].isspace():
        return False
    if not (text[start - 2].isalnum() or text[start - 2] in "_])"):
        return False
    return _SPACED_MATH_RHS_RE.match(text, end) is not None


def _extract_plain_tags(
    tokens: Sequence[EscapeToken],
) -> tuple[Counter[str], Counter[str], Counter[str]]:
    internal_tags: Counter[str] = Counter()
    angle_tags: Counter[str] = Counter()
    face_tags: Counter[str] = Counter()
    for tok in tokens:
        if tok.kind != "TEXT" or not tok.raw:
            continue
        text = tok.raw
        if "<" in text:
            # Mask matched internal tags before scanning generic angle tags to avoid duplicates.
            masked_chars = list(text)
            for match in _INTERNAL_TAG_RE.finditer(text):
                if _is_spaced_math_comparison(text, match.start(), match.end()):
                    continue
                internal_tags[match.group(0)] += 1
                for idx in range(match.start(), match.end()):
                    masked_chars[idx] = " "
            for match in _UNEXPECTED_ANGLE_TAG_RE.finditer("".join(masked_chars)):
                angle_tags[match.group(0)] += 1
        if "[" in text:
            for match in _FACE_TAG_RE.finditer(text):
                face_tags[match.group(0).lower()] += 1
        if "zxc" in text.lower():
            for match in _ZXC_LEAK_RE.finditer(text):
                internal_tags[match.group(0)] += 1
    return internal_tags, angle_tags, face_tags


def find_tag_leak_issues(
    source_text: str,
    translated_text: str,
    *,
    src_tokens: Sequence[EscapeToken] | None = None,
    dst_tokens: Sequence[EscapeToken] | None = None,
    custom_tags: Sequence[str] = (),
    enable_mz_slug_macros: bool = True,
) -> list[ValidationIssue]:
    """Detect leaked internal shield tags, face tags, or invented angle tags in TEXT tokens."""
    dst_lower = translated_text.lower()
    if "<" not in translated_text and "[face:" not in dst_lower and "zxc" not in dst_lower:
        return []
    resolved_dst = (
        dst_tokens
        if dst_tokens is not None
        else tokenize_mv_escapes(
            translated_text,
            custom_tags=custom_tags,
            enable_mz_slug_macros=enable_mz_slug_macros,
        )
    )
    if not any(
        tok.kind == "TEXT"
        and ("<" in tok.raw or "[face:" in tok.raw.lower() or "zxc" in tok.raw.lower())
        for tok in resolved_dst
    ):
        return []

    dst_internal, dst_angle, dst_face = _extract_plain_tags(resolved_dst)
    if not dst_internal and not dst_angle and not dst_face:
        return []

    resolved_src = (
        src_tokens
        if src_tokens is not None
        else tokenize_mv_escapes(
            source_text,
            custom_tags=custom_tags,
            enable_mz_slug_macros=enable_mz_slug_macros,
        )
    )
    src_internal, src_angle, src_face = _extract_plain_tags(resolved_src)

    issues: list[ValidationIssue] = []
    excess_internal = dst_internal - src_internal
    if excess_internal:
        leaked = ", ".join(repr(tag) for tag in excess_internal)
        issues.append(
            ValidationIssue(
                layer=1,
                code="internal_tag_leak",
                message=f"Leaked or mutated internal placeholder tag(s): {leaked}",
            )
        )

    excess_face = dst_face - src_face
    if excess_face:
        leaked_face = ", ".join(repr(tag) for tag in excess_face)
        issues.append(
            ValidationIssue(
                layer=1,
                code="internal_tag_leak",
                message=f"Leaked speaker face metadata tag(s): {leaked_face}",
            )
        )

    excess_angle = dst_angle - src_angle
    if excess_angle:
        invented = ", ".join(repr(tag) for tag in excess_angle)
        issues.append(
            ValidationIssue(
                layer=1,
                code="unexpected_angle_tag",
                message=f"Unexpected angle tag(s) in translation: {invented}",
            )
        )
    return issues


def _extract_unwrapped_body_plain(
    text: str,
    *,
    bucket: UnitBucket,
    expected_speaker_prefix: str = "",
    tokens: Sequence[EscapeToken] | None = None,
    custom_tags: Sequence[str] = (),
    enable_mz_slug_macros: bool = True,
) -> str:
    lead_ws = len(text) - len(text.lstrip())
    work = text.strip()
    start = lead_ws
    end = lead_ws + len(work)
    namebox_match = _LEADING_NAMEBOX_RE.match(work)
    if namebox_match is not None:
        nb_len = len(namebox_match.group(0))
        work = work[nb_len:]
        start += nb_len
        ws_len = len(work) - len(work.lstrip(" \t"))
        work = work[ws_len:]
        start += ws_len
    if bucket == "DIALOGUE":
        _, stripped = strip_inline_speaker_for_check(work, expected_prefix=expected_speaker_prefix)
        if stripped != work:
            if work.endswith(stripped):
                start += len(work) - len(stripped)
            else:
                tokens = None
            work = stripped
    resolved = (
        _slice_tokens_range(tokens, start, end)
        if tokens is not None
        else tokenize_mv_escapes(
            work,
            custom_tags=custom_tags,
            enable_mz_slug_macros=enable_mz_slug_macros,
        )
    )
    if resolved and resolved[-1].kind == "ESCAPE_CARET":
        trimmed = work[: -len(resolved[-1].raw)].rstrip()
        end -= len(work) - len(trimmed)
        work = trimmed
    lead_orn = _LEADING_ORNAMENTS_RE.match(work)
    if lead_orn is not None:
        orn_len = len(lead_orn.group(1))
        work = work[orn_len:]
        start += orn_len
    stripped_trail = strip_trailing_ornaments(work)
    if len(stripped_trail) != len(work):
        end -= len(work) - len(stripped_trail)
        work = stripped_trail
    body_tokens = (
        _slice_tokens_range(tokens, start, end)
        if tokens is not None
        else tokenize_mv_escapes(
            work,
            custom_tags=custom_tags,
            enable_mz_slug_macros=enable_mz_slug_macros,
        )
    )
    return "".join(t.raw for t in body_tokens if t.kind == "TEXT")


def _is_layer1_token(tok: EscapeToken) -> bool:
    return tok.kind in (
        "ESCAPE_PRINTF",
        "ESCAPE_CORE",
        "ESCAPE_NESTED",
        "ESCAPE_CHOICE_COND",
    )


def _extract_choice_directives(text: str) -> Counter[str]:
    counts: Counter[str] = Counter()
    if "if(" not in text and "en(" not in text:
        return counts
    from lokarpg.core.shield import _ChoiceDirectiveScanner

    length = len(text)
    scanner = _ChoiceDirectiveScanner(text)
    pos = 0
    next_if = text.find("if(", 0)
    next_en = text.find("en(", 0)
    while pos < length:
        if next_if != -1 and next_if < pos:
            next_if = text.find("if(", pos)
        if next_en != -1 and next_en < pos:
            next_en = text.find("en(", pos)
        if next_if == -1 and next_en == -1:
            break
        if next_if == -1:
            pos = next_en
        elif next_en == -1:
            pos = next_if
        else:
            pos = min(next_en, next_if)
        hit = scanner.match_at(pos)
        if hit is not None:
            raw, end_pos = hit
            counts[raw] += 1
            pos = end_pos
            continue
        pos += 3
    return counts


def _is_layer2_token(tok: EscapeToken) -> bool:
    return tok.kind in ("ESCAPE_COLOR", "ESCAPE_SIZE", "ESCAPE_YANFLY", "ESCAPE_LITERAL")


def _count_midword_closing_tags(
    tokens: Sequence[EscapeToken],
    *,
    allow_id_clitic: bool,
) -> Counter[str]:
    counts: Counter[str] = Counter()
    for idx, tok in enumerate(tokens):
        if tok.kind == "TEXT":
            if "\\" in tok.raw:
                for hit in _MIDWORD_RAW_UNDELIMITED_RE.finditer(tok.raw):
                    counts[hit.group(1).lower()] += 1
            continue
        if (
            tok.code_key not in _DELIMITED_CLOSING_KEYS
            and tok.code_key not in _UNDELIMITED_CLOSING_KEYS
        ):
            continue
        if idx == 0 or idx + 1 >= len(tokens):
            continue
        prev_tok = tokens[idx - 1]
        next_tok = tokens[idx + 1]
        if prev_tok.kind != "TEXT" or next_tok.kind != "TEXT":
            continue
        if not prev_tok.raw or not next_tok.raw:
            continue
        if not (prev_tok.raw[-1].isascii() and prev_tok.raw[-1].isalpha()):
            continue
        if not (next_tok.raw[0].isascii() and next_tok.raw[0].isalpha()):
            continue
        if (
            allow_id_clitic
            and tok.code_key in _DELIMITED_CLOSING_KEYS
            and _ID_RIGHT_CLITIC_RE.match(next_tok.raw) is not None
        ):
            continue
        counts[tok.code_key] += 1
    return counts


def _is_visible_token_for_color(tok: EscapeToken) -> bool:
    if tok.kind == "TEXT":
        return bool(tok.raw.strip())
    return tok.kind in (
        "ESCAPE_CORE",
        "ESCAPE_PRINTF",
        "ESCAPE_NESTED",
        "ESCAPE_LITERAL",
    )


def _find_dangling_opening_color_tags(tokens: Sequence[EscapeToken]) -> list[str]:
    dangling: list[str] = []
    open_color: str | None = None
    has_visible = False
    for tok in tokens:
        if tok.kind == "ESCAPE_COLOR" or tok.code_key == "\\resetcolor":
            if open_color is not None and not has_visible:
                dangling.append(open_color)
            if tok.kind == "ESCAPE_COLOR" and tok.code_key not in (
                "\\c[0]",
                "\\c",
                "\\resetcolor",
            ):
                open_color = tok.raw
                has_visible = False
            else:
                open_color = None
                has_visible = False
        elif open_color is not None and _is_visible_token_for_color(tok):
            has_visible = True
    if open_color is not None and not has_visible:
        dangling.append(open_color)
    return dangling


def _count_dangling_opening_color_tags(tokens: Sequence[EscapeToken]) -> int:
    """Count non-reset ESCAPE_COLOR tags lacking visible tokens before next color or EOL."""
    return len(_find_dangling_opening_color_tags(tokens))


def _is_wait_pair_balanced(tokens: Sequence[EscapeToken]) -> bool:
    depth = 0
    for tok in tokens:
        if tok.kind != "ESCAPE_WAIT_PAIR":
            continue
        if tok.code_key == "\\>":
            depth += 1
        elif tok.code_key == "\\<":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


def _is_visible_token_for_pause(tok: EscapeToken) -> bool:
    if tok.kind == "TEXT":
        return bool(tok.raw.strip())
    if tok.kind in ("ESCAPE_PRINTF", "ESCAPE_NESTED", "ESCAPE_LITERAL"):
        return True
    if tok.kind == "ESCAPE_CORE":
        return not tok.code_key.startswith(("\\i[", "\\ii[", "\\iw[", "\\ia[", "\\is[", "\\it["))
    return False


def _classify_pause_zones(
    text: str,
    *,
    bucket: UnitBucket = "DIALOGUE",
    tokens: Sequence[EscapeToken] | None = None,
    custom_tags: Sequence[str] = (),
    enable_mz_slug_macros: bool = True,
) -> Counter[str]:
    lead_ws = len(text) - len(text.lstrip())
    work = text[lead_ws:]
    start = lead_ws
    nb_match = _LEADING_NAMEBOX_RE.match(work)
    if nb_match is not None:
        nb_len = len(nb_match.group(0))
        work = work[nb_len:]
        start += nb_len
        ws_len = len(work) - len(work.lstrip())
        work = work[ws_len:]
        start += ws_len
    if bucket == "DIALOGUE":
        _, stripped = strip_inline_speaker_for_check(work)
        if stripped != work:
            stripped = stripped.lstrip()
            if work.endswith(stripped):
                start += len(work) - len(stripped)
            else:
                tokens = None
            work = stripped
    resolved = (
        _slice_tokens_range(tokens, start, len(text))
        if tokens is not None
        else tokenize_mv_escapes(
            work,
            custom_tags=custom_tags,
            enable_mz_slug_macros=enable_mz_slug_macros,
        )
    )
    first_vis = len(resolved)
    last_vis = -1
    for idx, tok in enumerate(resolved):
        if _is_visible_token_for_pause(tok):
            if first_vis == len(resolved):
                first_vis = idx
            last_vis = idx
    zones: Counter[str] = Counter()
    for idx, tok in enumerate(resolved):
        if tok.kind != "ESCAPE_YANFLY" or tok.code_key not in _PAUSE_CODE_KEYS:
            continue
        has_before = first_vis < idx
        has_after = last_vis > idx
        if not has_before:
            zones["LEADING"] += 1
        elif not has_after:
            zones["TRAILING"] += 1
        else:
            zones["INTERIOR"] += 1
    return zones


def _count_midword_pauses(tokens: Sequence[EscapeToken]) -> int:
    count = 0
    for idx, tok in enumerate(tokens):
        if tok.kind != "ESCAPE_YANFLY" or tok.code_key not in _PAUSE_CODE_KEYS:
            continue
        if idx == 0 or idx + 1 >= len(tokens):
            continue
        prev_tok = tokens[idx - 1]
        next_tok = tokens[idx + 1]
        if prev_tok.kind != "TEXT" or next_tok.kind != "TEXT":
            continue
        if not prev_tok.raw or not next_tok.raw:
            continue
        if _WORD_CHAR_RE.match(prev_tok.raw[-1]) and _WORD_CHAR_RE.match(next_tok.raw[0]):
            count += 1
    return count


def validate_translation(
    source_text: str,
    translated_text: str,
    *,
    bucket: UnitBucket = "DIALOGUE",
    source_lang: str | None = None,
    custom_tags: Sequence[str] = (),
    enable_mz_slug_macros: bool = True,
) -> ValidationResult:
    """Validate EN->ID escape token survival, color/style preservation, and placement."""
    issues: list[ValidationIssue] = []
    if source_lang == "auto" or source_lang is None:
        raw_src_tokens = tokenize_mv_escapes(
            source_text,
            custom_tags=custom_tags,
            enable_mz_slug_macros=enable_mz_slug_macros,
        )
        plain_src = " ".join(tok.raw for tok in raw_src_tokens if tok.kind == "TEXT")
        has_latin_word = _ASCII_LATIN_WORD_RE.search(plain_src) is not None
        has_jp_script = _JP_SCRIPT_RE.search(plain_src) is not None
        has_jp_in_ruby = False
        ruby_stripped_source: str | None = None
        stripped_tokens: Sequence[EscapeToken] | None = None
        src_lower = source_text.lower()
        if (
            "\\r" in src_lower
            or "\\\uff52" in src_lower
            or "\uff3cr" in src_lower
            or "\uff3c\uff52" in src_lower
            or "\uffe5r" in src_lower
            or "\uffe5\uff52" in src_lower
            or "\u00a5r" in src_lower
            or "\u00a5\uff52" in src_lower
            or "{" in source_text
            or "\uff5b" in source_text
        ):
            candidate_stripped = strip_ruby_tags(source_text)
            if candidate_stripped != source_text:
                cand_tokens = tokenize_mv_escapes(
                    candidate_stripped,
                    custom_tags=custom_tags,
                    enable_mz_slug_macros=enable_mz_slug_macros,
                )
                stripped_plain = " ".join(tok.raw for tok in cand_tokens if tok.kind == "TEXT")
                if len(_JP_SCRIPT_RE.findall(stripped_plain)) > len(
                    _JP_SCRIPT_RE.findall(plain_src)
                ):
                    has_jp_script = True
                    has_jp_in_ruby = True
                    ruby_stripped_source = candidate_stripped
                    stripped_tokens = cand_tokens
        # Treat JP ruby bases and JP-dominant mixed lines (e.g. BOSSを倒した！) as ja;
        # keep Latin lines with isolated kana (e.g. Shrug ツ) as en.
        jp_char_count = len(_JP_SCRIPT_RE.findall(plain_src))
        latin_word_count = len(_ASCII_LATIN_WORD_RE.findall(plain_src))
        effective_lang = (
            "ja"
            if (
                has_jp_in_ruby
                or (has_jp_script and (not has_latin_word or jp_char_count > latin_word_count))
            )
            else "en"
        )
        # Match normalize_for_translation() so stripped JA ruby tags do not mismatch tokens.
        if effective_lang == "ja":
            if stripped_tokens is not None and ruby_stripped_source is not None:
                src_tokens = stripped_tokens
            else:
                ruby_stripped_source = strip_ruby_tags(source_text)
                src_tokens = (
                    raw_src_tokens
                    if ruby_stripped_source == source_text
                    else tokenize_mv_escapes(
                        ruby_stripped_source,
                        custom_tags=custom_tags,
                        enable_mz_slug_macros=enable_mz_slug_macros,
                    )
                )
        else:
            ruby_stripped_source = source_text
            src_tokens = raw_src_tokens
    else:
        effective_lang = source_lang
        ruby_stripped_source = (
            strip_ruby_tags(source_text) if effective_lang == "ja" else source_text
        )
        src_tokens = tokenize_mv_escapes(
            ruby_stripped_source,
            custom_tags=custom_tags,
            enable_mz_slug_macros=enable_mz_slug_macros,
        )
    dst_tokens = tokenize_mv_escapes(
        translated_text,
        custom_tags=custom_tags,
        enable_mz_slug_macros=enable_mz_slug_macros,
    )

    # Layer 1: differential executable-syntax gate (blocks injected eval/js/script/${...}).
    src_exec = Counter(extract_executable_syntax_tokens(ruby_stripped_source))
    dst_exec = Counter(extract_executable_syntax_tokens(translated_text))
    injected_exec = dst_exec - src_exec
    if injected_exec:
        issues.append(
            ValidationIssue(
                layer=1,
                code="injected_executable_syntax",
                message=(
                    "Executable JS/eval syntax added or mutated in translation: "
                    f"{sorted(injected_exec.keys())}"
                ),
            )
        )

    # Layer 1: order-free multiset check for semantic/variable/printf tokens.
    src_l1 = Counter(t.code_key for t in src_tokens if _is_layer1_token(t))
    dst_l1 = Counter(t.code_key for t in dst_tokens if _is_layer1_token(t))
    if src_l1 != dst_l1:
        issues.append(
            ValidationIssue(
                layer=1,
                code="layer1_token_mismatch",
                message=f"Semantic token mismatch: expected {dict(src_l1)}, got {dict(dst_l1)}",
            )
        )

    if bucket == "CHOICE":
        src_conds = _extract_choice_directives(ruby_stripped_source)
        dst_conds = _extract_choice_directives(translated_text)
        if src_conds != dst_conds:
            issues.append(
                ValidationIssue(
                    layer=1,
                    code="choice_condition_mismatch",
                    message=(
                        f"Choice condition directive mismatch: expected {dict(src_conds)}, "
                        f"got {dict(dst_conds)}"
                    ),
                )
            )

    issues.extend(
        find_tag_leak_issues(
            source_text,
            translated_text,
            src_tokens=src_tokens,
            dst_tokens=dst_tokens,
            custom_tags=custom_tags,
            enable_mz_slug_macros=enable_mz_slug_macros,
        )
    )

    # Layer 2: source-matched color, size, and Yanfly style multiset without requiring balance.
    src_l2 = Counter(t.code_key for t in src_tokens if _is_layer2_token(t))
    dst_l2 = Counter(t.code_key for t in dst_tokens if _is_layer2_token(t))
    if src_l2 != dst_l2:
        issues.append(
            ValidationIssue(
                layer=2,
                code="layer2_style_mismatch",
                message=f"Style/color token mismatch: expected {dict(src_l2)}, got {dict(dst_l2)}",
            )
        )

    src_midword = _count_midword_closing_tags(src_tokens, allow_id_clitic=False)
    dst_midword = _count_midword_closing_tags(dst_tokens, allow_id_clitic=True)
    excess_midword = dst_midword - src_midword
    if excess_midword:
        bad_tags = ", ".join(repr(tag) for tag in excess_midword)
        issues.append(
            ValidationIssue(
                layer=2,
                code="midword_closing_tag",
                message=f"Closing/reset escape tag splits a Latin word: {bad_tags}",
            )
        )

    src_dangling_colors = _find_dangling_opening_color_tags(src_tokens)
    dst_dangling_colors = _find_dangling_opening_color_tags(dst_tokens)
    if len(dst_dangling_colors) > len(src_dangling_colors):
        excess_colors = list(
            (
                Counter(t.lower() for t in dst_dangling_colors)
                - Counter(t.lower() for t in src_dangling_colors)
            ).elements()
        )
        bad_display = [
            next((raw for raw in dst_dangling_colors if raw.lower() == low), low)
            for low in dict.fromkeys(excess_colors)
        ] or list(dict.fromkeys(dst_dangling_colors))
        bad_tags = ", ".join(repr(tag) for tag in bad_display)
        issues.append(
            ValidationIssue(
                layer=2,
                code="dangling_color_tag",
                message=(
                    f"Opening color tag(s) {bad_tags} have no visible text after them; "
                    "place them before the colored phrase"
                ),
            )
        )

    # Layer 3: trailing \^ position, raw newline prohibition, and \>...\< pairing.
    src_carets = sum(1 for t in src_tokens if t.kind == "ESCAPE_CARET")
    dst_caret_indices = [i for i, t in enumerate(dst_tokens) if t.kind == "ESCAPE_CARET"]
    dst_carets = len(dst_caret_indices)
    if src_carets != dst_carets:
        issues.append(
            ValidationIssue(
                layer=3,
                code="caret_count_mismatch",
                message=f"Expected {src_carets} '\\^' token(s), got {dst_carets}",
            )
        )
    elif dst_carets > 0:
        last_idx = dst_caret_indices[0]
        at_end = last_idx == len(dst_tokens) - 1 or (
            last_idx == len(dst_tokens) - 2
            and dst_tokens[-1].kind == "TEXT"
            and dst_tokens[-1].raw.strip() == ""
        )
        if (
            not at_end
            and dst_carets == 1
            and src_carets == 1
            and last_idx == len(dst_tokens) - 2
            and dst_tokens[-1].kind == "TEXT"
            and src_tokens[-1].kind == "TEXT"
            and dst_tokens[-1].raw.strip() == src_tokens[-1].raw.strip()
        ):
            src_caret_idx = next(
                idx for idx, tok in enumerate(src_tokens) if tok.kind == "ESCAPE_CARET"
            )
            at_end = src_caret_idx == len(src_tokens) - 2
        if dst_carets > 1 or not at_end:
            issues.append(
                ValidationIssue(
                    layer=3,
                    code="caret_not_at_end",
                    message=r"'\^' must appear only at the end of the text",
                )
            )

    if ("\n" in translated_text or "\r" in translated_text) and (
        "\n" not in source_text and "\r" not in source_text
    ):
        issues.append(
            ValidationIssue(
                layer=3,
                code="raw_newline_forbidden",
                message="Raw newline characters are forbidden before layout wrapping",
            )
        )

    src_wait = Counter(t.code_key for t in src_tokens if t.kind == "ESCAPE_WAIT_PAIR")
    dst_wait = Counter(t.code_key for t in dst_tokens if t.kind == "ESCAPE_WAIT_PAIR")
    if src_wait != dst_wait:
        issues.append(
            ValidationIssue(
                layer=3,
                code="wait_pair_count_mismatch",
                message=(
                    f"Wait pair count mismatch: expected {dict(src_wait)}, got {dict(dst_wait)}"
                ),
            )
        )
    elif src_wait and _is_wait_pair_balanced(src_tokens) and not _is_wait_pair_balanced(dst_tokens):
        issues.append(
            ValidationIssue(
                layer=3,
                code="wait_pair_unbalanced",
                message=r"Paired '\>...\<' markers became unbalanced or inverted",
            )
        )

    src_pause_zones = _classify_pause_zones(
        ruby_stripped_source,
        bucket=bucket,
        tokens=src_tokens,
        custom_tags=custom_tags,
        enable_mz_slug_macros=enable_mz_slug_macros,
    )
    dst_pause_zones = _classify_pause_zones(
        translated_text,
        bucket=bucket,
        tokens=dst_tokens,
        custom_tags=custom_tags,
        enable_mz_slug_macros=enable_mz_slug_macros,
    )
    if dst_pause_zones["LEADING"] > src_pause_zones["LEADING"]:
        issues.append(
            ValidationIssue(
                layer=3,
                code="pause_shifted_to_start",
                message=(
                    "Pause marker (\\., \\|, \\!) shifted to sentence start "
                    f"(expected <= {src_pause_zones['LEADING']} leading, "
                    f"got {dst_pause_zones['LEADING']})"
                ),
            )
        )

    src_midword_pauses = _count_midword_pauses(src_tokens)
    dst_midword_pauses = _count_midword_pauses(dst_tokens)
    if dst_midword_pauses > src_midword_pauses:
        issues.append(
            ValidationIssue(
                layer=3,
                code="pause_mid_word",
                message=(
                    "Pause marker (\\., \\|, \\!) splits a word "
                    f"(expected <= {src_midword_pauses}, got {dst_midword_pauses})"
                ),
            )
        )

    src_state = normalize_for_translation(
        source_text,
        bucket=bucket,
        source_lang=effective_lang,
        custom_tags=custom_tags,
        enable_mz_slug_macros=enable_mz_slug_macros,
        _precomputed_tokens=src_tokens,
    )
    if not src_state.skip_translation:
        src_body_start = (
            len(src_state.leading_spaces)
            + len(src_state.leading_namebox)
            + len(src_state.leading_namebox_space)
            + len(src_state.leading_speaker_prefix)
            + len(src_state.leading_ornaments)
        )
        src_body_end = len(ruby_stripped_source) - (
            len(src_state.trailing_ornaments)
            + len(src_state.trailing_caret)
            + len(src_state.trailing_spaces)
        )
        src_body_plain = "".join(
            t.raw
            for t in _slice_tokens_range(src_tokens, src_body_start, src_body_end)
            if t.kind == "TEXT"
        )
        if _VAL_ALPHA_RE.search(src_body_plain) or (
            effective_lang == "ja" and has_translatable_script(src_body_plain, "ja")
        ):
            dst_body_plain = _extract_unwrapped_body_plain(
                translated_text,
                bucket=bucket,
                expected_speaker_prefix=src_state.leading_speaker_prefix,
                tokens=dst_tokens,
                custom_tags=custom_tags,
                enable_mz_slug_macros=enable_mz_slug_macros,
            )
            if not _VAL_ALNUM_RE.search(dst_body_plain) and not (
                effective_lang == "ja" and has_translatable_script(dst_body_plain, "ja")
            ):
                issues.append(
                    ValidationIssue(
                        layer=1,
                        code="empty_translation_body",
                        message="Translated body is empty or lacks alphanumeric characters",
                    )
                )

    return ValidationResult(valid=not issues, issues=tuple(issues))


def _same_indent(actual: Any, expected: Any) -> bool:
    if isinstance(actual, bool) or isinstance(expected, bool):
        return type(actual) is type(expected) and actual == expected
    return actual == expected


def _freeze_indent(val: Any) -> Any:
    return (type(val).__name__, val) if isinstance(val, bool) else val


def _freeze_value(val: Any) -> Any:
    if isinstance(val, list):
        return ("list", tuple(_freeze_value(item) for item in val))
    if isinstance(val, dict):
        items = sorted(
            ((k, _freeze_value(v)) for k, v in val.items()),
            key=lambda kv: (type(kv[0]).__name__, str(kv[0])),
        )
        return ("dict", tuple(items))
    return (type(val).__name__, val)


def _validate_continuation_line(
    cmd: Any,
    expected_code: int,
    expected_indent: Any,
    idx: int,
    issues: list[tuple[tuple[Any, ...], ValidationIssue]],
    side_label: str,
    rel_offset: int,
) -> bool:
    if not isinstance(cmd, dict) or cmd.get("code") != expected_code:
        return False
    frozen_line_state = (
        _freeze_value(cmd.get("indent")),
        _freeze_value(cmd.get("parameters")),
    )
    if not _same_indent(cmd.get("indent"), expected_indent):
        issue = ValidationIssue(
            layer="structure",
            code="continuation_indent_mismatch",
            message=(
                f"[{side_label}] code {expected_code} at cmd {idx} indent drifted "
                f"from {expected_indent!r}"
            ),
        )
        issues.append(((issue.code, rel_offset, frozen_line_state), issue))
    params = cmd.get("parameters")
    if not isinstance(params, list) or not params or not isinstance(params[0], str):
        issue = ValidationIssue(
            layer="structure",
            code="malformed_continuation_line",
            message=f"[{side_label}] malformed parameters on code {expected_code} at cmd {idx}",
        )
        issues.append(((issue.code, rel_offset, frozen_line_state), issue))
    return True


def collect_command_skeleton(
    cmd_list: Sequence[Any],
    side_label: str,
) -> tuple[list[tuple[Any, ...]], tuple[StructureAnomaly, ...]]:
    """Normalize event commands into a structural skeleton and keyed anomalies."""
    skeleton: list[tuple[Any, ...]] = []
    anomalies: list[StructureAnomaly] = []
    cmd_to_skel: dict[int, int] = {}
    pending_102: list[tuple[str, int, int, Any, Any, ValidationIssue]] = []
    idx = 0
    length = len(cmd_list)

    while idx < length:
        cmd = cmd_list[idx]
        if not isinstance(cmd, dict):
            cmd_to_skel[idx] = len(skeleton)
            skeleton.append(("RAW", _freeze_value(cmd)))
            idx += 1
            continue

        code = cmd.get("code")
        indent = cmd.get("indent", 0)
        indent_key = _freeze_indent(indent)
        params = cmd.get("parameters")
        params_list = params if isinstance(params, list) else []

        if code == 101:
            scan = idx + 1
            block_issues: list[tuple[tuple[Any, ...], ValidationIssue]] = []
            while scan < length and _validate_continuation_line(
                cmd_list[scan], 401, indent, scan, block_issues, side_label, scan - idx
            ):
                scan += 1

            has_401 = scan > idx + 1
            speaker_shape = (
                len(params_list),
                type(params_list[4]).__name__ if len(params_list) >= 5 else None,
            )
            frozen_params = (_freeze_value(params_list[:4]), speaker_shape)
            token = (
                "DIALOGUE_BLOCK" if has_401 else "FACE_ONLY_101",
                indent_key,
                frozen_params,
            )
            # Collapse adjacent (101, 401+) boxes sharing indent, params[:4], and speaker shape
            # so MZ speaker translations stay invariant across orig and patched skeletons.
            collapsed = has_401 and bool(skeleton) and skeleton[-1] == token
            block_skel_idx = len(skeleton) - 1 if collapsed else len(skeleton)
            for (issue_code, rel_offset, frozen_line_state), issue in block_issues:
                anomalies.append(
                    StructureAnomaly(
                        key=(issue_code, block_skel_idx, rel_offset, frozen_line_state),
                        issue=issue,
                    )
                )
            if not collapsed:
                skeleton.append(token)
            idx = scan
            continue

        if code == 105:
            scan = idx + 1
            block_issues = []
            while scan < length and _validate_continuation_line(
                cmd_list[scan], 405, indent, scan, block_issues, side_label, scan - idx
            ):
                scan += 1
            block_skel_idx = len(skeleton)
            for (issue_code, rel_offset, frozen_line_state), issue in block_issues:
                anomalies.append(
                    StructureAnomaly(
                        key=(issue_code, block_skel_idx, rel_offset, frozen_line_state),
                        issue=issue,
                    )
                )
            skeleton.append(("SCROLL_BLOCK", indent_key, _freeze_value(params_list)))
            idx = scan
            continue

        if code == 102:
            cmd102_skel_idx = len(skeleton)
            choices = params_list[0] if params_list and isinstance(params_list[0], list) else []
            frozen_choices = _freeze_value(params_list[0] if params_list else [])
            _verify_102_402_sync(
                cmd_list,
                idx,
                indent,
                choices,
                pending_102,
                side_label,
                cmd102_skel_idx,
                frozen_choices,
            )
            cmd_to_skel[idx] = cmd102_skel_idx
            skeleton.append(("CMD_102", indent_key, len(choices), _freeze_value(params_list[1:])))
            idx += 1
            continue

        if code == 402:
            cmd_to_skel[idx] = len(skeleton)
            choice_idx = params_list[0] if params_list else None
            skeleton.append(("CMD_402", indent_key, _freeze_value(choice_idx)))
            idx += 1
            continue

        cmd_to_skel[idx] = len(skeleton)
        # Keep actor ID and trailing parameters frozen while allowing translated name/nickname.
        if code in (320, 324) and len(params_list) >= 2 and isinstance(params_list[1], str):
            frozen_params: Any = (
                "list",
                (
                    _freeze_value(params_list[0]),
                    ("STR_SLOT",),
                    *(_freeze_value(item) for item in params_list[2:]),
                ),
            )
        elif code == 357 and len(params_list) >= 4 and isinstance(params_list[3], dict):
            from lokarpg.engines.rm_json.plugins_parser import (
                _try_parse_json_string,
                is_safe_plugin_display_key,
            )

            def _mask_357_val(val: Any, key_hint: str, depth: int = 0) -> Any:
                if depth > 16:
                    return _freeze_value(val)
                if isinstance(val, dict):
                    return (
                        "dict",
                        tuple(
                            (str(k), _mask_357_val(v, str(k), depth + 1))
                            for k, v in sorted(val.items(), key=lambda kv: str(kv[0]))
                        ),
                    )
                if isinstance(val, list):
                    return ("list", tuple(_mask_357_val(x, key_hint, depth + 1) for x in val))
                if isinstance(val, str):
                    ok, nested = _try_parse_json_string(val, label="357")
                    if ok:
                        return ("json_str", _mask_357_val(nested, key_hint, depth + 1))
                    if is_safe_plugin_display_key(key_hint):
                        return ("STR_SLOT",)
                return _freeze_value(val)

            frozen_params = (
                "list",
                (
                    _freeze_value(params_list[0]),
                    _freeze_value(params_list[1]),
                    _freeze_value(params_list[2]),
                    _mask_357_val(params_list[3], ""),
                    *(_freeze_value(item) for item in params_list[4:]),
                ),
            )
        else:
            frozen_params = _freeze_value(params_list)
        skeleton.append(("CMD", code, indent_key, frozen_params))
        idx += 1

    # Resolve 402 skeleton indices once the full command list has been mapped.
    for (
        issue_code,
        cmd102_skel_idx,
        scan_cmd_idx,
        frozen_choices,
        frozen_402_params,
        issue,
    ) in pending_102:
        cmd402_skel_idx = cmd_to_skel[scan_cmd_idx]
        anomalies.append(
            StructureAnomaly(
                key=(
                    issue_code,
                    cmd102_skel_idx,
                    cmd402_skel_idx,
                    frozen_choices,
                    frozen_402_params,
                ),
                issue=issue,
            )
        )

    return skeleton, tuple(anomalies)


def _verify_102_402_sync(
    cmd_list: Sequence[Any],
    start_idx: int,
    indent: Any,
    choices: Sequence[Any],
    pending_anomalies: list[tuple[str, int, int, Any, Any, ValidationIssue]],
    side_label: str,
    cmd102_skel_idx: int,
    frozen_choices: Any,
) -> None:
    scan = start_idx + 1
    while scan < len(cmd_list):
        cand = cmd_list[scan]
        if isinstance(cand, dict) and _same_indent(cand.get("indent", 0), indent):
            cand_code = cand.get("code")
            if cand_code in (404, 102):
                break
            if cand_code == 402:
                c_params = cand.get("parameters")
                frozen_402_params = _freeze_value(c_params)
                if not (
                    isinstance(c_params, list)
                    and len(c_params) >= 2
                    and type(c_params[0]) is int
                    and isinstance(c_params[1], str)
                ):
                    issue = ValidationIssue(
                        layer="structure",
                        code="malformed_402_parameters",
                        message=f"[{side_label}] malformed 402 branch at cmd {scan}",
                    )
                    pending_anomalies.append(
                        (
                            issue.code,
                            cmd102_skel_idx,
                            scan,
                            frozen_choices,
                            frozen_402_params,
                            issue,
                        )
                    )
                else:
                    c_idx = c_params[0]
                    if not (0 <= c_idx < len(choices)) or c_params[1] != choices[c_idx]:
                        issue = ValidationIssue(
                            layer="structure",
                            code="choice_402_label_desync",
                            message=f"[{side_label}] 402 branch at cmd {scan} desynced from 102",
                        )
                        pending_anomalies.append(
                            (
                                issue.code,
                                cmd102_skel_idx,
                                scan,
                                frozen_choices,
                                frozen_402_params,
                                issue,
                            )
                        )
        scan += 1


def evaluate_structure_invariants(
    orig_skeleton: Sequence[tuple[Any, ...]],
    orig_anomalies: Sequence[StructureAnomaly],
    patched_skeleton: Sequence[tuple[Any, ...]],
    patched_anomalies: Sequence[StructureAnomaly],
) -> tuple[tuple[ValidationIssue, ...], tuple[ValidationIssue, ...]]:
    """Classify skeleton-aligned anomalies into fatal issues and non-fatal orig warnings."""
    fatal: list[ValidationIssue] = []
    warnings: list[ValidationIssue] = [anom.issue for anom in orig_anomalies]

    if list(orig_skeleton) != list(patched_skeleton):
        fatal.append(
            ValidationIssue(
                layer="structure",
                code="command_skeleton_mismatch",
                message=(
                    f"Command skeleton changed: orig len={len(orig_skeleton)}, "
                    f"patched len={len(patched_skeleton)}"
                ),
            )
        )
        fatal.extend(anom.issue for anom in patched_anomalies)
        return tuple(fatal), tuple(warnings)

    orig_key_counts = Counter(anom.key for anom in orig_anomalies)
    for anom in patched_anomalies:
        if orig_key_counts[anom.key] > 0:
            orig_key_counts[anom.key] -= 1
            continue
        fatal.append(anom.issue)

    return tuple(fatal), tuple(warnings)


def verify_structure_invariant(
    orig_cmd_list: Sequence[Any],
    patched_cmd_list: Sequence[Any],
) -> ValidationResult:
    """Verify patched event commands preserve non-dialog structure and 102/402 sync."""
    orig_skeleton, orig_anomalies = collect_command_skeleton(orig_cmd_list, "orig")
    patched_skeleton, patched_anomalies = collect_command_skeleton(patched_cmd_list, "patched")
    fatal, warnings = evaluate_structure_invariants(
        orig_skeleton,
        orig_anomalies,
        patched_skeleton,
        patched_anomalies,
    )
    for warn in warnings:
        logger.warning("Non-fatal structure anomaly (%s): %s", warn.code, warn.message)
    return ValidationResult(valid=not fatal, issues=fatal)


def validate_batch(
    parsed: ParsedProject,
    candidate_translations: Mapping[str, str],
    *,
    source_lang: str | None = None,
    custom_tags: Sequence[str] = (),
    enable_mz_slug_macros: bool = True,
) -> ValidationBatchReport:
    """Validate candidate translations unit-by-unit, quarantining only failed lines."""
    accepted: dict[str, str] = {}
    quarantined: list[QuarantinedUnit] = []
    checked = 0

    for unit in parsed.units:
        if unit.protected_logic or unit.unsupported:
            continue
        if unit.unit_id not in candidate_translations:
            continue

        checked += 1
        candidate = candidate_translations[unit.unit_id]
        result = validate_translation(
            unit.source_text,
            candidate,
            bucket=unit.bucket,
            source_lang=source_lang,
            custom_tags=custom_tags,
            enable_mz_slug_macros=enable_mz_slug_macros,
        )
        if result.valid:
            accepted[unit.unit_id] = candidate
        else:
            quarantined.append(
                QuarantinedUnit(
                    unit_id=unit.unit_id,
                    file_name=unit.file_name,
                    bucket=unit.bucket,
                    source_text=unit.source_text,
                    candidate_text=candidate,
                    issues=result.issues,
                )
            )

    return ValidationBatchReport(
        accepted_translations=accepted,
        quarantined_units=tuple(quarantined),
        total_checked=checked,
        total_passed=len(accepted),
        total_quarantined=len(quarantined),
    )
