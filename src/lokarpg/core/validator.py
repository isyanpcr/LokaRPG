"""3-layer EN->ID token validator, row quarantine, and structure invariant checks."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping, Sequence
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
from lokarpg.core.shield import (
    _LEADING_NAMEBOX_RE,
    _LEADING_ORNAMENTS_RE,
    _TRAILING_ORNAMENTS_RE,
    match_choice_directive_at,
    normalize_for_translation,
    strip_inline_speaker_for_check,
    tokenize_mv_escapes,
)

_VAL_ALPHA_RE = re.compile(r"[A-Za-z]")
_VAL_ALNUM_RE = re.compile(r"[A-Za-z0-9]")
_INTERNAL_TAG_RE = re.compile(
    r"</?(?:"
    r"T(?:\d+|\*|(?=\s*:))[^<>\r\n]*>"
    r"|[NVCPIGFY](?:\d+|\*)[^<>\r\n]*>"
    r"|[TNVCPIGFY](?:\d+|\*)(?:\s*[:=][^<>\r\n]*)?"
    r"|\s*[TNVCPIGFY](?:\d+|\*)(?:\s*[:=][^<>\r\n]*)?\s*>"
    r"|(?:b|i|strong|x)\s+id\s*=\s*['\"]?\d+['\"]?\s*/?>"
    r")",
    re.IGNORECASE,
)
_UNEXPECTED_ANGLE_TAG_RE = re.compile(r"</?[A-Za-z][^<>\r\n]{0,60}>")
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


def _extract_plain_tags(tokens: Sequence[EscapeToken]) -> tuple[Counter[str], Counter[str]]:
    internal_tags: Counter[str] = Counter()
    angle_tags: Counter[str] = Counter()
    for tok in tokens:
        if tok.kind != "TEXT" or not tok.raw or "<" not in tok.raw:
            continue
        text = tok.raw
        # Mask matched internal tags before scanning generic angle tags to avoid duplicate errors.
        masked_chars = list(text)
        for match in _INTERNAL_TAG_RE.finditer(text):
            if _is_spaced_math_comparison(text, match.start(), match.end()):
                continue
            internal_tags[match.group(0)] += 1
            for idx in range(match.start(), match.end()):
                masked_chars[idx] = " "
        for match in _UNEXPECTED_ANGLE_TAG_RE.finditer("".join(masked_chars)):
            angle_tags[match.group(0)] += 1
    return internal_tags, angle_tags


def find_tag_leak_issues(
    source_text: str,
    translated_text: str,
    *,
    src_tokens: Sequence[EscapeToken] | None = None,
    dst_tokens: Sequence[EscapeToken] | None = None,
) -> list[ValidationIssue]:
    """Detect leaked internal shield tags or newly invented angle tags in plain TEXT tokens."""
    if "<" not in translated_text:
        return []
    resolved_dst = dst_tokens if dst_tokens is not None else tokenize_mv_escapes(translated_text)
    if not any(tok.kind == "TEXT" and "<" in tok.raw for tok in resolved_dst):
        return []

    dst_internal, dst_angle = _extract_plain_tags(resolved_dst)
    if not dst_internal and not dst_angle:
        return []

    resolved_src = src_tokens if src_tokens is not None else tokenize_mv_escapes(source_text)
    src_internal, src_angle = _extract_plain_tags(resolved_src)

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
) -> str:
    work = text.strip()
    namebox_match = _LEADING_NAMEBOX_RE.match(work)
    if namebox_match is not None:
        work = work[len(namebox_match.group(0)) :]
    if bucket == "DIALOGUE":
        _, work = strip_inline_speaker_for_check(work, expected_prefix=expected_speaker_prefix)
    tokens = tokenize_mv_escapes(work)
    if tokens and tokens[-1].kind == "ESCAPE_CARET":
        work = work[: -len(tokens[-1].raw)].rstrip()
    lead_orn = _LEADING_ORNAMENTS_RE.match(work)
    if lead_orn is not None:
        work = work[len(lead_orn.group(1)) :]
    trail_orn = _TRAILING_ORNAMENTS_RE.search(work)
    if trail_orn is not None:
        work = work[: trail_orn.start()]
    return "".join(t.raw for t in tokenize_mv_escapes(work) if t.kind == "TEXT")


def _is_layer1_token(tok: EscapeToken) -> bool:
    return tok.kind in (
        "ESCAPE_PRINTF",
        "ESCAPE_CORE",
        "ESCAPE_NESTED",
        "ESCAPE_CHOICE_COND",
    )


def _extract_choice_directives(text: str) -> Counter[str]:
    counts: Counter[str] = Counter()
    pos = 0
    length = len(text)
    while pos < length:
        if text.startswith(("if(", "en("), pos):
            hit = match_choice_directive_at(text, pos)
            if hit is not None:
                raw, end_pos = hit
                counts[raw] += 1
                pos = end_pos
                continue
        pos += 1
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


def _is_wait_pair_balanced(tokens: Sequence[EscapeToken]) -> bool:
    depth = 0
    for tok in tokens:
        if tok.kind != "ESCAPE_WAIT_PAIR":
            continue
        if tok.raw == "\\>":
            depth += 1
        elif tok.raw == "\\<":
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
        return not tok.code_key.startswith("\\i[")
    return False


def _classify_pause_zones(text: str, *, bucket: UnitBucket = "DIALOGUE") -> Counter[str]:
    work = text.lstrip()
    nb_match = _LEADING_NAMEBOX_RE.match(work)
    if nb_match is not None:
        work = work[len(nb_match.group(0)) :].lstrip()
    if bucket == "DIALOGUE":
        _, work = strip_inline_speaker_for_check(work)
        work = work.lstrip()
    tokens = tokenize_mv_escapes(work)
    visible = [_is_visible_token_for_pause(tok) for tok in tokens]
    zones: Counter[str] = Counter()
    for idx, tok in enumerate(tokens):
        if tok.kind != "ESCAPE_YANFLY" or tok.raw not in _PAUSE_CODE_KEYS:
            continue
        has_before = any(visible[:idx])
        has_after = any(visible[idx + 1 :])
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
        if tok.kind != "ESCAPE_YANFLY" or tok.raw not in _PAUSE_CODE_KEYS:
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
) -> ValidationResult:
    """Validate EN->ID escape token survival, color/style preservation, and placement."""
    issues: list[ValidationIssue] = []
    src_tokens = tokenize_mv_escapes(source_text)
    dst_tokens = tokenize_mv_escapes(translated_text)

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
        src_conds = _extract_choice_directives(source_text)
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
        if dst_carets > 1 or not at_end:
            issues.append(
                ValidationIssue(
                    layer=3,
                    code="caret_not_at_end",
                    message=r"'\^' must appear only at the end of the text",
                )
            )

    if ("\n" in translated_text or "\r" in translated_text) and (
        bucket in ("DIALOGUE", "CHOICE", "SCROLL", "UI_MENU")
        or (bucket == "BATTLE_LOG" and "\n" not in source_text and "\r" not in source_text)
    ):
        issues.append(
            ValidationIssue(
                layer=3,
                code="raw_newline_forbidden",
                message="Raw newline characters are forbidden before layout wrapping",
            )
        )

    src_wait = Counter(t.raw for t in src_tokens if t.kind == "ESCAPE_WAIT_PAIR")
    dst_wait = Counter(t.raw for t in dst_tokens if t.kind == "ESCAPE_WAIT_PAIR")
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

    src_pause_zones = _classify_pause_zones(source_text, bucket=bucket)
    dst_pause_zones = _classify_pause_zones(translated_text, bucket=bucket)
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

    src_state = normalize_for_translation(source_text, bucket=bucket)
    if not src_state.skip_translation:
        src_body_plain = "".join(
            t.raw for t in tokenize_mv_escapes(src_state.normalized_body) if t.kind == "TEXT"
        )
        if _VAL_ALPHA_RE.search(src_body_plain):
            dst_body_plain = _extract_unwrapped_body_plain(
                translated_text,
                bucket=bucket,
                expected_speaker_prefix=src_state.leading_speaker_prefix,
            )
            if not _VAL_ALNUM_RE.search(dst_body_plain):
                issues.append(
                    ValidationIssue(
                        layer=1,
                        code="empty_translation_body",
                        message="Translated body is empty or lacks alphanumeric characters",
                    )
                )

    return ValidationResult(valid=not issues, issues=tuple(issues))


def _freeze_value(val: Any) -> Any:
    if isinstance(val, list):
        return ("list", tuple(_freeze_value(item) for item in val))
    if isinstance(val, dict):
        return ("dict", tuple((k, _freeze_value(v)) for k, v in val.items()))
    return (type(val).__name__, val)


def _validate_continuation_line(
    cmd: Any,
    expected_code: int,
    expected_indent: Any,
    idx: int,
    issues: list[ValidationIssue],
    side_label: str,
) -> bool:
    if not isinstance(cmd, dict) or cmd.get("code") != expected_code:
        return False
    if cmd.get("indent") != expected_indent:
        issues.append(
            ValidationIssue(
                layer="structure",
                code="continuation_indent_mismatch",
                message=(
                    f"[{side_label}] code {expected_code} at cmd {idx} indent drifted "
                    f"from {expected_indent!r}"
                ),
            )
        )
    params = cmd.get("parameters")
    if not isinstance(params, list) or not params or not isinstance(params[0], str):
        issues.append(
            ValidationIssue(
                layer="structure",
                code="malformed_continuation_line",
                message=f"[{side_label}] malformed parameters on code {expected_code} at cmd {idx}",
            )
        )
    return True


def _normalize_command_skeleton(
    cmd_list: Sequence[Any],
    issues: list[ValidationIssue],
    side_label: str,
) -> list[tuple[Any, ...]]:
    skeleton: list[tuple[Any, ...]] = []
    idx = 0
    length = len(cmd_list)

    while idx < length:
        cmd = cmd_list[idx]
        if not isinstance(cmd, dict):
            skeleton.append(("RAW", _freeze_value(cmd)))
            idx += 1
            continue

        code = cmd.get("code")
        indent = cmd.get("indent", 0)
        params = cmd.get("parameters")
        params_list = params if isinstance(params, list) else []

        if code == 101:
            scan = idx + 1
            while scan < length and _validate_continuation_line(
                cmd_list[scan], 401, indent, scan, issues, side_label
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
                indent,
                frozen_params,
            )
            # Collapse adjacent auto-paginated (101, 401+) boxes sharing identical indent & params.
            if not (has_401 and skeleton and skeleton[-1] == token):
                skeleton.append(token)
            idx = scan
            continue

        if code == 105:
            scan = idx + 1
            while scan < length and _validate_continuation_line(
                cmd_list[scan], 405, indent, scan, issues, side_label
            ):
                scan += 1
            skeleton.append(("SCROLL_BLOCK", indent, _freeze_value(params_list)))
            idx = scan
            continue

        if code == 102:
            choices = params_list[0] if params_list and isinstance(params_list[0], list) else []
            _verify_102_402_sync(cmd_list, idx, indent, choices, issues, side_label)
            skeleton.append(("CMD_102", indent, len(choices), _freeze_value(params_list[1:])))
            idx += 1
            continue

        if code == 402:
            choice_idx = params_list[0] if params_list else None
            skeleton.append(("CMD_402", indent, _freeze_value(choice_idx)))
            idx += 1
            continue

        skeleton.append(("CMD", code, indent, _freeze_value(params_list)))
        idx += 1

    return skeleton


def _verify_102_402_sync(
    cmd_list: Sequence[Any],
    start_idx: int,
    indent: Any,
    choices: Sequence[Any],
    issues: list[ValidationIssue],
    side_label: str,
) -> None:
    scan = start_idx + 1
    while scan < len(cmd_list):
        cand = cmd_list[scan]
        if isinstance(cand, dict) and cand.get("indent") == indent:
            cand_code = cand.get("code")
            if cand_code in (404, 102):
                break
            if cand_code == 402:
                c_params = cand.get("parameters")
                if not (
                    isinstance(c_params, list)
                    and len(c_params) >= 2
                    and type(c_params[0]) is int
                    and isinstance(c_params[1], str)
                ):
                    issues.append(
                        ValidationIssue(
                            layer="structure",
                            code="malformed_402_parameters",
                            message=f"[{side_label}] malformed 402 branch at cmd {scan}",
                        )
                    )
                else:
                    c_idx = c_params[0]
                    if not (0 <= c_idx < len(choices)) or c_params[1] != choices[c_idx]:
                        issues.append(
                            ValidationIssue(
                                layer="structure",
                                code="choice_402_label_desync",
                                message=(
                                    f"[{side_label}] 402 branch at cmd {scan} desynced from 102"
                                ),
                            )
                        )
        scan += 1


def verify_structure_invariant(
    orig_cmd_list: Sequence[Any],
    patched_cmd_list: Sequence[Any],
) -> ValidationResult:
    """Verify patched event commands preserve non-dialog structure and 102/402 sync."""
    issues: list[ValidationIssue] = []
    orig_skeleton = _normalize_command_skeleton(orig_cmd_list, issues, "orig")
    patched_skeleton = _normalize_command_skeleton(patched_cmd_list, issues, "patched")

    if orig_skeleton != patched_skeleton:
        issues.append(
            ValidationIssue(
                layer="structure",
                code="command_skeleton_mismatch",
                message=(
                    f"Command skeleton changed: orig len={len(orig_skeleton)}, "
                    f"patched len={len(patched_skeleton)}"
                ),
            )
        )

    return ValidationResult(valid=not issues, issues=tuple(issues))


def validate_batch(
    parsed: ParsedProject,
    candidate_translations: Mapping[str, str],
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
        result = validate_translation(unit.source_text, candidate, bucket=unit.bucket)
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
