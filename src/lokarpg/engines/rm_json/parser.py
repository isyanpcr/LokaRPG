"""Structured extractor and injector for RPG Maker MV events and System.json."""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from lokarpg._paths import EN_ID_DATA_DIR, JA_ID_DATA_DIR
from lokarpg.core.models import (
    ChoiceGroup,
    ChoiceItem,
    CommandLocation,
    DatabaseMessageEntry,
    DialogueBlock,
    EncryptedOrCorruptDataError,
    LogicScanReport,
    MapDisplayNameEntry,
    ParsedProject,
    ProjectProfile,
    ScrollBlock,
    SystemTranslationReport,
    TextSegment,
    TextUnit,
    UnitBucket,
)
from lokarpg.core.script_detect import _JP_SCRIPT_RE, has_translatable_script
from lokarpg.core.shield import (
    _SPEAKER_TAG_RE,
    _STANDALONE_NAMEBOX_RE,
    _ChoiceDirectiveScanner,
    _skip_js_quote,
    extract_inline_speaker_prefix,
    strip_ruby_tags,
    tokenize_mv_escapes,
)
from lokarpg.core.validator import (
    StructureAnomaly,
    collect_command_skeleton,
    validate_translation,
)
from lokarpg.engines.rm_json.inspector import (
    _ensure_within_base,
    _is_reparse_or_symlink,
    find_child_ci,
    has_image_menu_plugin,
    is_asset_bound_command,
    iter_json_files_ci,
    read_mv_json,
    write_mv_json,
)
from lokarpg.engines.rm_json.logic_scanner import (
    _safe_row_id,
    dedup_entity_key,
    scan_project_logic,
)


def _is_block_index_sensitive(block_id: str, index_sensitive: frozenset[str]) -> bool:
    """Return True if a dialogue/scroll block belongs to an index-sensitive scene key."""
    if not index_sensitive:
        return False
    return block_id.rsplit(":cmd", 1)[0] in index_sensitive


def _is_jp_actor_placeholder(
    val: Any,
    source_lang: str,
    *,
    custom_tags: Sequence[str] = (),
    enable_mz_slug_macros: bool = True,
) -> bool:
    """Return True for JP Actors.json name/nickname placeholders (`未使用`, `*_N`)."""
    if not isinstance(val, str) or not val.strip():
        return False
    if source_lang not in ("ja", "auto"):
        return False
    if source_lang == "auto" and not _JP_SCRIPT_RE.search(val):
        return False
    plain_stripped = _clean_jp_label_plain(
        val,
        custom_tags=custom_tags,
        enable_mz_slug_macros=enable_mz_slug_macros,
    )
    plain_norm = plain_stripped.translate(_FULLWIDTH_DIGIT_TRANS)
    return plain_stripped == "未使用" or re.search(r"_\d+$", plain_norm) is not None


DEFAULT_SYSTEM_DICT_PATH = EN_ID_DATA_DIR / "system_messages_id.json"

_MAP_FILE_RE = re.compile(r"^Map\d{3,}\.json$", re.IGNORECASE)
_SYMMETRIC_BULLET_RE = re.compile(r"^-\s+.+\s+-$")
_BULLET_OR_NUM_RE = re.compile(r"^(?:[-•*▪◦]\s+\S|\d+[.)]\s+\S)")
_EMOTE_DASH_RE = re.compile(r"^-[a-z]+-$")
_VERSE_REF_RE = re.compile(r"^[A-Z][A-Za-z]*(?:\s+[A-Z][A-Za-z]*){0,2}\s+\d+:\d+(?:-\d+)?$")
_SHORT_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9\s]{1,24}:$")
_HEADER_DATE_OR_SECTION_RE = re.compile(
    r"(?:\d{1,2}[:.]\d{2}"
    r"|\b(?:JANUARY|FEBRUARY|MARCH|APRIL|MAY|JUNE|JULY|AUGUST|SEPTEMBER|OCTOBER|NOVEMBER|DECEMBER"
    r"|JAN|FEB|MAR|APR|JUN|JUL|AUG|SEP|SEPT|OCT|NOV|DEC)\b"
    r"|\bDAY\s+\d+\b"
    r"|\bCHAPTER\b)"
)
_TERMINAL_PUNCT_RE = re.compile(r"[.!?。！？…][\"')\]”’」』）]*$")
_BLOCK_BOUNDARY_TAG_RE = re.compile(
    r"<(?:/?(?:center|left|right|wordwrap)|nowordwrap|next\s+page"
    r"|(?:position|coordinates|dimensions):[^>\r\n]+|auto[^>\r\n]*)>"
    r"|(?<!\\)(?:\\\\)*\\(?:ta|align|px|py|mx|my|pop|ignoreautolinebreak)\[[^\]\r\n]*\]",
    re.IGNORECASE,
)
_LEADING_BOX_POS_OR_DIM_RE = re.compile(
    r"^\s*<(?:position|dimensions):[^>\r\n]+>",
    re.IGNORECASE,
)
_INLINE_BR_TAG_RE = re.compile(r"<(?:br\s*/?|line\s+break)>", re.IGNORECASE)
_INLINE_POSITION_TAG_RE = re.compile(
    r"<position:\s*([^,>\r\n]+),\s*([^,>\r\n]+),\s*([^,>\r\n]+),\s*([^>\r\n]+)>",
    re.IGNORECASE,
)
_NEXT_PAGE_TAG_RE = re.compile(r"<next\s+page>", re.IGNORECASE)
_TRAILING_BR_TAG_RE = re.compile(r"<(?:br\s*/?|line\s+break)>\s*$", re.IGNORECASE)
_YEP_MSG_ROWS_CMD_RE = re.compile(r"^MessageRows\s+(\d+)$", re.IGNORECASE)
_YEP_MSG_WIDTH_CMD_RE = re.compile(r"^MessageWidth\s+(\d+)$", re.IGNORECASE)
_UNKNOWN_CHOICE_TAG_RE = re.compile(
    r"^<(?:if|cond|hide|disable|show|enable)\b[^>]*>",
    re.IGNORECASE,
)
_UNKNOWN_CHOICE_CALL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\(")
_SHORT_SCROLL_LIMIT = 30
_DATABASE_MESSAGE_FIELDS: tuple[
    tuple[Literal["Skills.json", "States.json"], tuple[str, ...]], ...
] = (
    ("Skills.json", ("message1", "message2")),
    ("States.json", ("message1", "message2", "message3", "message4")),
)
_FULL_DB_DISPLAY_FIELDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Actors.json", ("name", "nickname", "profile")),
    ("Classes.json", ("name",)),
    ("Skills.json", ("name", "description")),
    ("Items.json", ("name", "description")),
    ("Weapons.json", ("name", "description")),
    ("Armors.json", ("name", "description")),
    ("Enemies.json", ("name",)),
    ("States.json", ("name",)),
)
_HELP_DESC_RE = re.compile(
    r"(<Help\s+Description>\r?\n?)(.*?)(\r?\n?</Help\s+Description>)",
    re.IGNORECASE | re.DOTALL,
)
_HELP_DESC_LOC_RE = re.compile(r"^([A-Za-z]+)\[(\d+)\]\.note#help_description(?::(\d+))?$")
_DB_FIELD_LOC_RE = re.compile(
    r"^(Actors|Classes|Skills|Items|Weapons|Armors|Enemies|States)\[(\d+)\]"
    r"\.(name|nickname|profile|description)$",
    re.IGNORECASE,
)
_MZ_357_LOC_RE = re.compile(
    r"^(?:events\[(\d+)\]\.pages\[(\d+)\]"
    r"|commonEvents\[(\d+)\]"
    r"|troops\[(\d+)\]\.pages\[(\d+)\])\.list\[(\d+)\]\.parameters\[3\]\."
)
_JP_ACTOR_FIELDS: tuple[str, ...] = ("name", "nickname")
_PURE_ACTOR_REF_RE = re.compile(r"^\s*(?:\\[nN]\[\d+\]\s*)+$")
_FULLWIDTH_DIGIT_TRANS = str.maketrans("０１２３４５６７８９＿", "0123456789_")
_JP_CODE_LABEL_RE = re.compile(r"^(?=.*[A-Z])(?=.*\d)[A-Z0-9_]+$")
_INLINE_PLUGIN_TAG_RE = re.compile(r"<[^>\r\n]+>")
_ACTOR_LOCATION_RE = re.compile(r"^Actors\[(\d+)\]\.(name|nickname)$")
_CHANGE_NAME_LOCATION_RE = re.compile(
    r"^(?:events\[(\d+)\]\.pages\[(\d+)\]"
    r"|commonEvents\[(\d+)\]"
    r"|troops\[(\d+)\]\.pages\[(\d+)\])\.list\[(\d+)\]\.parameters\[1\]$"
)


def parse_mpp_choice_affixes(raw_choice: str) -> tuple[str, str, str, bool]:
    """Separate leading chained and trailing/glued MPP_ChoiceEX `if(...)`/`en(...)` affixes."""
    pos = 0
    length = len(raw_choice)
    scanner = _ChoiceDirectiveScanner(raw_choice)

    while pos < length:
        ws_pos = pos
        while ws_pos < length and raw_choice[ws_pos].isspace():
            ws_pos += 1

        if not raw_choice.startswith(("if(", "en("), ws_pos):
            break

        lead_hit = scanner.match_at(ws_pos)
        if lead_hit is None:
            if scanner._find_close_end(ws_pos + 2) is None and scanner._has_cond(
                ws_pos + 3, length, glued_left=False
            ):
                return "", raw_choice, "", False
            break
        pos = lead_hit[1]

    prefix = raw_choice[:pos]
    remainder = raw_choice[pos:]
    rem_len = len(remainder)

    scan = 0
    while scan < rem_len:
        abs_scan = pos + scan
        if not raw_choice.startswith(("if(", "en("), abs_scan):
            scan += 1
            continue

        hit = scanner.match_at(abs_scan)
        if hit is None:
            if scanner._find_close_end(abs_scan + 2) is None and scanner._has_cond(
                abs_scan + 3, length, glued_left=False
            ):
                return "", raw_choice, "", False
            scan += 1
            continue

        cur_abs = hit[1]
        while True:
            ws_abs = cur_abs
            while ws_abs < length and raw_choice[ws_abs].isspace():
                ws_abs += 1
            if ws_abs == length:
                suffix_start = scan
                while suffix_start > 0 and remainder[suffix_start - 1].isspace():
                    suffix_start -= 1
                return prefix, remainder[:suffix_start], remainder[suffix_start:], True
            if raw_choice.startswith(("if(", "en("), ws_abs):
                nxt = scanner.match_at(ws_abs)
                if nxt is not None:
                    cur_abs = nxt[1]
                    continue
                if scanner._find_close_end(ws_abs + 2) is None and scanner._has_cond(
                    ws_abs + 3, length, glued_left=False
                ):
                    return "", raw_choice, "", False
            break

        scan = cur_abs - pos

    return prefix, remainder, "", True


def parse_mpp_choice_prefix(raw_choice: str) -> tuple[str, str, bool]:
    """Backward-compatible wrapper returning `(prefix, rest, balanced)` for leading directives."""
    prefix, visible, suffix, balanced = parse_mpp_choice_affixes(raw_choice)
    if not balanced:
        return "", raw_choice, False
    return prefix, f"{visible}{suffix}", True


def _is_unknown_choice_directive(text: str) -> bool:
    stripped = text.lstrip()
    if _UNKNOWN_CHOICE_TAG_RE.match(stripped):
        return True
    call_match = _UNKNOWN_CHOICE_CALL_RE.match(stripped)
    if call_match is None:
        return False

    scan = call_match.end()
    depth = 1
    length = len(stripped)
    while scan < length and depth > 0:
        ch = stripped[scan]
        if ch in ("'", '"', "`"):
            scan = _skip_js_quote(stripped, scan)
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        scan += 1

    if depth != 0:
        return False

    inner = stripped[call_match.end() : scan - 1]
    rest = stripped[scan:]
    has_code_syntax = any(tok in inner for tok in ("$", ".", "(", "=", "<", ">", "!"))
    # Avoid false positives on choices like "Item(s)" or "Potion(s) x2".
    return bool(rest.strip()) and (not rest[0].isspace() or has_code_syntax)


def _has_escape_trigger(text: str) -> bool:
    return (
        "\\" in text or "<" in text or "%" in text or "[" in text or "if(" in text or "en(" in text
    )


def _parse_choice_text(
    raw_choice: str,
    mpp_active: bool,
    *,
    enable_mz_slug_macros: bool = True,
) -> tuple[str, str, str, bool, str | None]:
    prefix, visible, suffix, balanced = parse_mpp_choice_affixes(raw_choice)
    if not balanced:
        if not mpp_active:
            return "", raw_choice, "", True, "choice_condition_without_mpp_choice_ex"
        return "", raw_choice, "", True, "unbalanced_mpp_choice_condition"

    if prefix or suffix:
        if not mpp_active:
            return "", raw_choice, "", True, "choice_condition_without_mpp_choice_ex"
        if _is_unknown_choice_directive(visible):
            return "", raw_choice, "", True, "unknown_choice_plugin_pattern"
        return prefix, visible, suffix, False, None

    if (
        not mpp_active
        and ("if(" in raw_choice or "en(" in raw_choice)
        and any(
            tok.kind == "ESCAPE_CHOICE_COND"
            for tok in tokenize_mv_escapes(
                raw_choice,
                enable_mz_slug_macros=enable_mz_slug_macros,
            )
        )
    ):
        return "", raw_choice, "", True, "choice_condition_without_mpp_choice_ex"

    if _is_unknown_choice_directive(raw_choice):
        return "", raw_choice, "", True, "unknown_choice_plugin_pattern"

    return "", raw_choice, "", False, None


def _is_protected_text(text: str, protected_literals: frozenset[str]) -> bool:
    stripped = text.strip()
    if not stripped:
        return False
    if stripped in protected_literals:
        return True
    without_tag = _SPEAKER_TAG_RE.sub("", stripped, count=1).strip()
    return bool(without_tag and without_tag in protected_literals)


def _is_cjk_join_char(ch: str) -> bool:
    cp = ord(ch)
    return (
        0x3000 <= cp <= 0x303F
        or 0x3040 <= cp <= 0x30FF
        or 0x3400 <= cp <= 0x4DBF
        or 0x4E00 <= cp <= 0x9FFF
        or 0xF900 <= cp <= 0xFAFF
        or 0xFF00 <= cp <= 0xFFEF
        or cp in (0x2015, 0x2026)
    )


def _join_adjacent_lines(
    lines: Sequence[str],
    *,
    enable_mz_slug_macros: bool = True,
) -> str:
    parts = [line.strip() for line in lines if line.strip()]
    if not parts:
        return ""
    out = [parts[0]]
    prev_plain = (
        "".join(
            t.raw
            for t in tokenize_mv_escapes(parts[0], enable_mz_slug_macros=enable_mz_slug_macros)
            if t.kind == "TEXT"
        ).strip()
        if _has_escape_trigger(parts[0])
        else parts[0]
    )
    for part in parts[1:]:
        cur_plain = (
            "".join(
                t.raw
                for t in tokenize_mv_escapes(part, enable_mz_slug_macros=enable_mz_slug_macros)
                if t.kind == "TEXT"
            ).strip()
            if _has_escape_trigger(part)
            else part
        )
        if (
            prev_plain
            and cur_plain
            and _is_cjk_join_char(prev_plain[-1])
            and _is_cjk_join_char(cur_plain[0])
        ):
            out.append(part)
        else:
            out.append(" ")
            out.append(part)
        if cur_plain:
            prev_plain = cur_plain
    return "".join(out)


def _is_pure_actor_ref(text: str) -> bool:
    stripped = _INLINE_PLUGIN_TAG_RE.sub("", text)
    return bool(_PURE_ACTOR_REF_RE.fullmatch(stripped))


def _clean_jp_label_plain(
    raw_text: str,
    *,
    custom_tags: Iterable[str] = (),
    enable_mz_slug_macros: bool = True,
) -> str:
    return _INLINE_PLUGIN_TAG_RE.sub(
        "",
        _canonicalize_mz_speaker_name(
            raw_text,
            {},
            custom_tags=custom_tags,
            enable_mz_slug_macros=enable_mz_slug_macros,
        ),
    ).strip()


def _is_extractable_jp_label(
    raw_text: Any,
    source_lang: str,
    *,
    custom_tags: Iterable[str] = (),
    enable_mz_slug_macros: bool = True,
) -> tuple[bool, str]:
    if (
        source_lang not in ("ja", "auto")
        or not isinstance(raw_text, str)
        or not raw_text.strip()
        or _is_pure_actor_ref(raw_text)
    ):
        return False, ""
    plain = _clean_jp_label_plain(
        raw_text,
        custom_tags=custom_tags,
        enable_mz_slug_macros=enable_mz_slug_macros,
    )
    if not plain:
        return False, ""
    if _JP_CODE_LABEL_RE.fullmatch(plain.translate(_FULLWIDTH_DIGIT_TRANS)):
        return False, ""
    is_jp = source_lang == "ja" or _JP_SCRIPT_RE.search(plain) is not None
    return is_jp and has_translatable_script(plain, "ja"), plain


def _format_change_name_location(loc: CommandLocation, cmd_idx: int) -> str:
    if loc.container_kind == "map_event":
        return f"events[{loc.owner_id}].pages[{loc.page_index}].list[{cmd_idx}].parameters[1]"
    if loc.container_kind == "common_event":
        return f"commonEvents[{loc.owner_id}].list[{cmd_idx}].parameters[1]"
    return f"troops[{loc.owner_id}].pages[{loc.page_index}].list[{cmd_idx}].parameters[1]"


def _parse_change_name_location(
    file_name: str,
    location: str,
) -> tuple[CommandLocation, int] | None:
    match = _CHANGE_NAME_LOCATION_RE.fullmatch(location)
    if match is None:
        return None
    ev_id, ev_page, ce_id, tr_id, tr_page, cmd_idx = match.groups()
    if ev_id is not None and ev_page is not None:
        return (
            CommandLocation(
                file_name=file_name,
                container_kind="map_event",
                owner_id=int(ev_id),
                page_index=int(ev_page),
            ),
            int(cmd_idx),
        )
    if ce_id is not None:
        return (
            CommandLocation(
                file_name=file_name,
                container_kind="common_event",
                owner_id=int(ce_id),
            ),
            int(cmd_idx),
        )
    assert tr_id is not None and tr_page is not None
    return (
        CommandLocation(
            file_name=file_name,
            container_kind="troop_page",
            owner_id=int(tr_id),
            page_index=int(tr_page),
        ),
        int(cmd_idx),
    )


def _canonicalize_mz_speaker_name(
    raw_speaker: str,
    actor_names_by_id: Mapping[int, str],
    *,
    custom_tags: Iterable[str] = (),
    enable_mz_slug_macros: bool = True,
) -> str:
    """Resolve `\\N[id]` references and strip visual escapes from MZ 101[4] speakerName."""
    speaker_no_ruby = strip_ruby_tags(raw_speaker)
    parts: list[str] = []
    for tok in tokenize_mv_escapes(
        speaker_no_ruby,
        custom_tags=custom_tags,
        enable_mz_slug_macros=enable_mz_slug_macros,
    ):
        if tok.kind == "TEXT":
            parts.append(tok.raw)
        elif tok.kind == "ESCAPE_LITERAL":
            parts.append("\\")
        elif tok.kind == "ESCAPE_CORE" and tok.code_key.startswith("\\n["):
            inner = tok.code_key[3:-1]
            if inner.lstrip("+-").isdigit():
                actor_name = actor_names_by_id.get(int(inner))
                if actor_name:
                    parts.append(actor_name)
    return "".join(parts).strip()


def _resolve_speaker(
    header_params: Sequence[Any],
    raw_lines: Sequence[str],
    profile: ProjectProfile,
) -> str:
    enable_mz_slug = profile.engine != "mv"
    if (
        profile.engine == "mz"
        and len(header_params) >= 5
        and isinstance(header_params[4], str)
        and header_params[4].strip()
    ):
        cleaned = _canonicalize_mz_speaker_name(
            header_params[4],
            profile.database.actor_names_by_id,
            custom_tags=profile.plugins.custom_text_macros,
            enable_mz_slug_macros=enable_mz_slug,
        )
        if cleaned:
            return cleaned
        if any(
            tok.kind == "ESCAPE_CORE" and tok.raw.startswith("[")
            for tok in tokenize_mv_escapes(
                header_params[4],
                custom_tags=profile.plugins.custom_text_macros,
                enable_mz_slug_macros=enable_mz_slug,
            )
        ):
            return header_params[4].strip()

    combined = "\n".join(raw_lines)
    tag_match = _SPEAKER_TAG_RE.search(combined)
    if tag_match:
        tag_speaker = tag_match.group(1).strip()
        if tag_speaker:
            return tag_speaker

    face_name = (
        header_params[0] if len(header_params) > 0 and isinstance(header_params[0], str) else ""
    )
    face_index = (
        header_params[1] if len(header_params) > 1 and type(header_params[1]) is int else None
    )

    if face_name and face_index is not None:
        face_key = (face_name, face_index)
        if face_key not in profile.database.ambiguous_faces:
            actor_name = profile.database.actor_names_by_face.get(face_key)
            if actor_name:
                return actor_name

    first_non_empty = next((line.strip() for line in raw_lines if line.strip()), "")
    if first_non_empty:
        _, inline_speaker = extract_inline_speaker_prefix(first_non_empty)
        if inline_speaker and not inline_speaker.lstrip().startswith("?"):
            resolved_inline = _canonicalize_mz_speaker_name(
                inline_speaker,
                profile.database.actor_names_by_id,
                custom_tags=profile.plugins.custom_text_macros,
                enable_mz_slug_macros=enable_mz_slug,
            )
            return resolved_inline or inline_speaker

    if face_name and face_index is not None:
        return f"face:{face_name}_{face_index}"

    return "NARRATOR"


def _strip_inline_escapes_for_structure(
    line: str,
    *,
    enable_mz_slug_macros: bool = True,
) -> str:
    if not _has_escape_trigger(line):
        return line.strip()
    return "".join(
        tok.raw
        for tok in tokenize_mv_escapes(line, enable_mz_slug_macros=enable_mz_slug_macros)
        if tok.kind == "TEXT"
    ).strip()


def _is_bullet_or_numbered(vis: str) -> bool:
    if vis.startswith("--") or _EMOTE_DASH_RE.match(vis):
        return False
    return bool(_BULLET_OR_NUM_RE.match(vis))


def _is_short_all_caps_header(vis: str) -> bool:
    if len(vis) < 4 or _TERMINAL_PUNCT_RE.search(vis):
        return False
    if any(ch.islower() for ch in vis):
        return False
    return sum(1 for ch in vis if ch.isupper()) >= 2


def _is_structured_dialogue_line(
    line: str,
    raw_lines: Sequence[str],
    idx: int,
    *,
    enable_mz_slug_macros: bool = True,
) -> bool:
    vis = _strip_inline_escapes_for_structure(
        line,
        enable_mz_slug_macros=enable_mz_slug_macros,
    )
    if not vis:
        return False
    if _SYMMETRIC_BULLET_RE.match(vis):
        return True
    if _is_bullet_or_numbered(vis):
        for n_idx in (idx - 1, idx + 1):
            if 0 <= n_idx < len(raw_lines):
                n_vis = _strip_inline_escapes_for_structure(
                    raw_lines[n_idx],
                    enable_mz_slug_macros=enable_mz_slug_macros,
                )
                if n_vis and _is_bullet_or_numbered(n_vis):
                    return True
    if _VERSE_REF_RE.match(vis):
        return True
    if _SHORT_LABEL_RE.match(vis) and any(
        raw_lines[j].strip() for j in range(idx + 1, len(raw_lines))
    ):
        return True
    if _is_short_all_caps_header(vis):
        if _HEADER_DATE_OR_SECTION_RE.search(vis):
            return True
        for n_idx in (idx - 1, idx + 1):
            if 0 <= n_idx < len(raw_lines):
                n_vis = _strip_inline_escapes_for_structure(
                    raw_lines[n_idx],
                    enable_mz_slug_macros=enable_mz_slug_macros,
                )
                if n_vis and _is_short_all_caps_header(n_vis):
                    return True
    return False


def _group_dialogue_lines(
    raw_lines: Sequence[str],
    block_id: str,
    location_str: str,
    file_name: str,
    speaker: str,
    has_choices_after: bool,
    protected_literals: frozenset[str],
    *,
    enable_mz_slug_macros: bool = True,
) -> tuple[list[TextSegment], list[TextUnit]]:
    segments: list[TextSegment] = []
    units: list[TextUnit] = []
    buffer: list[str] = []
    active_speaker = speaker

    def flush_buffer() -> None:
        if not buffer:
            return
        joined = _join_adjacent_lines(
            buffer,
            enable_mz_slug_macros=enable_mz_slug_macros,
        )
        if not joined:
            segments.append(
                TextSegment(is_spacer=True, text="", original_lines=tuple(buffer), unit_id=None)
            )
            buffer.clear()
            return
        unit_id = f"{block_id}:p{len(units)}"
        protected = _is_protected_text(joined, protected_literals)
        segments.append(
            TextSegment(
                is_spacer=False,
                text=joined,
                original_lines=tuple(buffer),
                unit_id=unit_id,
            )
        )
        units.append(
            TextUnit(
                unit_id=unit_id,
                file_name=file_name,
                bucket="DIALOGUE",
                source_text=joined,
                speaker=active_speaker,
                protected_logic=protected,
                location=location_str,
                has_choices_after=has_choices_after,
            )
        )
        buffer.clear()

    for idx, line in enumerate(raw_lines):
        if not line.strip():
            flush_buffer()
            segments.append(
                TextSegment(is_spacer=True, text="", original_lines=(line,), unit_id=None)
            )
            continue
        namebox_m = _STANDALONE_NAMEBOX_RE.match(line)
        if namebox_m is not None:
            flush_buffer()
            extracted_speaker = namebox_m.group(1).strip()
            if extracted_speaker:
                active_speaker = extracted_speaker
            segments.append(
                TextSegment(is_spacer=True, text="", original_lines=(line,), unit_id=None)
            )
            continue
        box_m = _LEADING_BOX_POS_OR_DIM_RE.match(line)
        if box_m is not None:
            rest = line[box_m.end() :]
            if (
                rest.strip()
                and _BLOCK_BOUNDARY_TAG_RE.search(rest) is None
                and _INLINE_BR_TAG_RE.search(rest) is None
                and not _is_structured_dialogue_line(
                    line,
                    raw_lines,
                    idx,
                    enable_mz_slug_macros=enable_mz_slug_macros,
                )
            ):
                flush_buffer()
                buffer.append(line)
                continue
        if _BLOCK_BOUNDARY_TAG_RE.search(line) is not None:
            flush_buffer()
            buffer.append(line)
            flush_buffer()
            continue
        if _is_structured_dialogue_line(
            line,
            raw_lines,
            idx,
            enable_mz_slug_macros=enable_mz_slug_macros,
        ):
            flush_buffer()
            buffer.append(line)
            flush_buffer()
            continue
        buffer.append(line)
        if _TRAILING_BR_TAG_RE.search(line) is not None:
            flush_buffer()

    flush_buffer()
    return segments, units


def _is_short_unmerged_scroll_line(line: str) -> bool:
    stripped = line.strip()
    return len(stripped) < _SHORT_SCROLL_LIMIT and not _TERMINAL_PUNCT_RE.search(stripped)


def _group_scroll_lines(
    raw_lines: Sequence[str],
    block_id: str,
    location_str: str,
    file_name: str,
    protected_literals: frozenset[str],
    *,
    enable_mz_slug_macros: bool = True,
) -> tuple[list[TextSegment], list[TextUnit]]:
    segments: list[TextSegment] = []
    units: list[TextUnit] = []
    buffer: list[str] = []

    def flush_lines(lines_to_emit: list[str]) -> None:
        if not lines_to_emit:
            return
        joined = _join_adjacent_lines(
            lines_to_emit,
            enable_mz_slug_macros=enable_mz_slug_macros,
        )
        if not joined:
            segments.append(
                TextSegment(
                    is_spacer=True,
                    text="",
                    original_lines=tuple(lines_to_emit),
                    unit_id=None,
                )
            )
            return
        unit_id = f"{block_id}:p{len(units)}"
        protected = _is_protected_text(joined, protected_literals)
        segments.append(
            TextSegment(
                is_spacer=False,
                text=joined,
                original_lines=tuple(lines_to_emit),
                unit_id=unit_id,
            )
        )
        units.append(
            TextUnit(
                unit_id=unit_id,
                file_name=file_name,
                bucket="SCROLL",
                source_text=joined,
                speaker="NARRATOR",
                protected_logic=protected,
                location=location_str,
            )
        )

    for line in raw_lines:
        if line == "":
            flush_lines(buffer)
            buffer.clear()
            segments.append(
                TextSegment(is_spacer=True, text="", original_lines=("",), unit_id=None)
            )
        elif _is_short_unmerged_scroll_line(line):
            flush_lines(buffer)
            buffer.clear()
            flush_lines([line])
        else:
            buffer.append(line)

    flush_lines(buffer)
    return segments, units


def _parse_positive_int_prop(raw: Any) -> int | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    if isinstance(raw, str):
        stripped = raw.strip()
        if stripped.isdigit():
            val = int(stripped)
            return val if val > 0 else None
    return None


def _update_page_layout_state(
    code: Any,
    params: list[Any],
    layout_rows: int | None,
    layout_width: int | None,
    layout_word_wrap: bool | None,
) -> tuple[int | None, int | None, bool | None]:
    if code == 357:
        if (
            len(params) >= 4
            and params[0] == "VisuMZ_1_MessageCore"
            and params[1] == "MessageWindowProperties"
            and isinstance(params[3], Mapping)
        ):
            props = params[3]
            raw_rows = props.get("Rows:num") if "Rows:num" in props else props.get("Rows")
            parsed_rows = _parse_positive_int_prop(raw_rows)
            if parsed_rows is not None:
                layout_rows = parsed_rows

            raw_width = props.get("Width:num") if "Width:num" in props else props.get("Width")
            parsed_width = _parse_positive_int_prop(raw_width)
            if parsed_width is not None:
                layout_width = parsed_width

            if "WordWrap:str" in props:
                raw_ww = props.get("WordWrap:str")
            elif "WordWrap:eval" in props:
                raw_ww = props.get("WordWrap:eval")
            else:
                raw_ww = props.get("WordWrap")
            if isinstance(raw_ww, bool):
                layout_word_wrap = raw_ww
            elif isinstance(raw_ww, str):
                low = raw_ww.strip().lower()
                if low == "true":
                    layout_word_wrap = True
                elif low == "false":
                    layout_word_wrap = False
    elif code == 356:
        cmd_str = params[0].strip() if params and isinstance(params[0], str) else ""
        if cmd_str:
            m_rows = _YEP_MSG_ROWS_CMD_RE.match(cmd_str)
            if m_rows is not None:
                val = int(m_rows.group(1))
                if val > 0:
                    layout_rows = val
                return layout_rows, layout_width, layout_word_wrap
            m_width = _YEP_MSG_WIDTH_CMD_RE.match(cmd_str)
            if m_width is not None:
                val = int(m_width.group(1))
                if val > 0:
                    layout_width = val
                return layout_rows, layout_width, layout_word_wrap
            low = cmd_str.lower()
            if low == "enablewordwrap":
                layout_word_wrap = True
            elif low == "disablewordwrap":
                layout_word_wrap = False
            elif low == "resetmessagerows":
                layout_rows = None
            elif low == "resetmessagewidth":
                layout_width = None
    return layout_rows, layout_width, layout_word_wrap


def _extract_inline_position_width(raw_lines: Sequence[str]) -> int | None:
    found: int | None = None
    for line in raw_lines:
        for match in _INLINE_POSITION_TAG_RE.finditer(line):
            raw_w = match.group(3).strip()
            if not raw_w:
                continue
            try:
                val = round(float(raw_w))
            except ValueError:
                continue
            if val > 0:
                found = val
    return found


def _extract_command_list(
    cmd_list: list[Any],
    loc: CommandLocation,
    loc_prefix: str,
    profile: ProjectProfile,
    protected_literals: frozenset[str],
    units_out: list[TextUnit],
    dialogue_out: list[DialogueBlock],
    choices_out: list[ChoiceGroup],
    scroll_out: list[ScrollBlock],
    *,
    source_lang: str = "en",
    plugin_protected_literals: frozenset[str] = frozenset(),
) -> None:
    idx = 0
    length = len(cmd_list)
    layout_rows: int | None = None
    layout_width: int | None = None
    layout_word_wrap: bool | None = None
    layout_stack: dict[int, tuple[int | None, int | None, bool | None]] = {}
    pos_inherit_width: int | None = None
    pos_inherit_rows_used: int = 0
    enable_mz_slug = profile.engine != "mv"
    protected_terms_cf = frozenset(t.strip().casefold() for t in profile.database.protected_terms)
    actor_names_cf = frozenset(
        n.strip().casefold() for n in profile.database.actor_names_by_id.values() if n.strip()
    )

    while idx < length:
        cmd = cmd_list[idx]
        if not isinstance(cmd, dict):
            idx += 1
            continue

        code = cmd.get("code")
        indent = cmd.get("indent", 0)
        params = cmd.get("parameters")
        if not isinstance(params, list):
            params = []

        if code == 101:
            end_idx = idx + 1
            raw_lines: list[str] = []
            while end_idx < length:
                nxt = cmd_list[end_idx]
                if not isinstance(nxt, dict) or nxt.get("code") != 401:
                    break
                nxt_params = nxt.get("parameters")
                line = (
                    nxt_params[0]
                    if isinstance(nxt_params, list)
                    and nxt_params
                    and isinstance(nxt_params[0], str)
                    else ""
                )
                raw_lines.append(line)
                end_idx += 1

            if not raw_lines or all(line.strip() == "" for line in raw_lines):
                pos_inherit_width = None
                pos_inherit_rows_used = 0
                idx = end_idx
                continue

            next_cmd = cmd_list[end_idx] if end_idx < length else None
            has_choices_after = (
                isinstance(next_cmd, dict)
                and next_cmd.get("code") in (102, 103, 104)
                and next_cmd.get("indent") == indent
            )
            speaker = _resolve_speaker(params, raw_lines, profile)
            block_id = f"{loc_prefix}:cmd{idx}:101"
            cmd_loc_str = f"{loc_prefix}.list[{idx}]"
            speaker_name_source: str | None = None
            speaker_name_unit_id: str | None = None
            speaker_unit: TextUnit | None = None
            if (
                profile.engine == "mz"
                and len(params) >= 5
                and isinstance(params[4], str)
                and params[4].strip()
            ):
                raw_sp = params[4]
                speaker_name_source = raw_sp
                plain_sp = _canonicalize_mz_speaker_name(
                    raw_sp,
                    {},
                    custom_tags=profile.plugins.custom_text_macros,
                    enable_mz_slug_macros=enable_mz_slug,
                )
                if source_lang == "auto":
                    has_alpha = has_translatable_script(plain_sp, "en") or has_translatable_script(
                        plain_sp, "ja"
                    )
                else:
                    has_alpha = has_translatable_script(plain_sp, source_lang)
                is_jp_speaker = source_lang == "ja" or (
                    source_lang == "auto" and _JP_SCRIPT_RE.search(plain_sp) is not None
                )
                if is_jp_speaker:
                    # Allow JP actor names while rejecting code-like labels (e.g. END2).
                    extractable_jp, _ = _is_extractable_jp_label(
                        raw_sp,
                        source_lang,
                        custom_tags=profile.plugins.custom_text_macros,
                        enable_mz_slug_macros=enable_mz_slug,
                    )
                    has_alpha = extractable_jp
                    is_protected_db = False
                else:
                    if source_lang == "auto" and _JP_CODE_LABEL_RE.fullmatch(
                        plain_sp.translate(_FULLWIDTH_DIGIT_TRANS)
                    ):
                        has_alpha = False
                    is_protected_db = (
                        raw_sp.strip().casefold() in protected_terms_cf
                        or plain_sp.casefold() in protected_terms_cf
                        or raw_sp.strip().casefold() in actor_names_cf
                        or plain_sp.casefold() in actor_names_cf
                    )
                is_protected_logic = _is_protected_text(raw_sp, protected_literals) or (
                    bool(plain_sp) and _is_protected_text(plain_sp, protected_literals)
                )
                if has_alpha and not is_protected_db and not is_protected_logic:
                    speaker_name_unit_id = f"{block_id}:speaker"
                    speaker_unit = TextUnit(
                        unit_id=speaker_name_unit_id,
                        file_name=loc.file_name,
                        bucket="UI_MENU",
                        source_text=raw_sp,
                        speaker=speaker,
                        protected_logic=False,
                        location=f"{loc_prefix}/101[{idx}].speaker",
                    )

            has_next_page = any(_NEXT_PAGE_TAG_RE.search(line) is not None for line in raw_lines)
            inline_pos_width = _extract_inline_position_width(raw_lines)
            block_layout_width = layout_width
            block_layout_word_wrap = layout_word_wrap
            if (
                pos_inherit_width is not None
                and layout_rows is not None
                and layout_rows > 4
                and inline_pos_width is None
            ):
                block_layout_width = pos_inherit_width
                block_layout_word_wrap = False

            segments, new_units = _group_dialogue_lines(
                raw_lines=raw_lines,
                block_id=block_id,
                location_str=cmd_loc_str,
                file_name=loc.file_name,
                speaker=speaker,
                has_choices_after=has_choices_after,
                protected_literals=protected_literals,
                enable_mz_slug_macros=enable_mz_slug,
            )
            dialogue_out.append(
                DialogueBlock(
                    block_id=block_id,
                    location=loc,
                    header_index=idx,
                    indent=indent,
                    header_parameters=tuple(params),
                    line_start_index=idx + 1,
                    line_end_index=end_idx,
                    speaker=speaker,
                    has_choices_after=has_choices_after,
                    segments=tuple(segments),
                    paragraphs=tuple(seg.text for seg in segments if not seg.is_spacer),
                    unit_ids=tuple(u.unit_id for u in new_units),
                    speaker_name_unit_id=speaker_name_unit_id,
                    speaker_name_source=speaker_name_source,
                    layout_rows=layout_rows,
                    layout_width=block_layout_width,
                    layout_word_wrap=block_layout_word_wrap,
                )
            )
            if has_next_page or has_choices_after or layout_rows is None or layout_rows <= 4:
                pos_inherit_width = None
                pos_inherit_rows_used = 0
            elif inline_pos_width is not None:
                if len(raw_lines) < layout_rows:
                    pos_inherit_width = inline_pos_width
                    pos_inherit_rows_used = len(raw_lines)
                else:
                    pos_inherit_width = None
                    pos_inherit_rows_used = 0
            elif pos_inherit_width is not None:
                pos_inherit_rows_used += len(raw_lines)
                if pos_inherit_rows_used >= layout_rows:
                    pos_inherit_width = None
                    pos_inherit_rows_used = 0
            if speaker_unit is not None:
                units_out.append(speaker_unit)
            units_out.extend(new_units)
            idx = end_idx
            continue

        pos_inherit_width = None
        pos_inherit_rows_used = 0

        if code in (111, 102):
            layout_stack[indent] = (layout_rows, layout_width, layout_word_wrap)
        elif code in (411, 402, 403):
            if indent in layout_stack:
                layout_rows, layout_width, layout_word_wrap = layout_stack[indent]
        elif code in (412, 404) and indent in layout_stack:
            layout_rows, layout_width, layout_word_wrap = layout_stack.pop(indent)

        if code == 102:
            raw_choices = params[0] if params and isinstance(params[0], list) else []
            branches_by_choice: dict[int, list[int]] = {}
            end_404 = length - 1
            scan = idx + 1
            while scan < length:
                candidate = cmd_list[scan]
                if isinstance(candidate, dict) and candidate.get("indent") == indent:
                    cand_code = candidate.get("code")
                    if cand_code == 102:
                        break
                    if cand_code == 404:
                        end_404 = scan
                        break
                    if cand_code == 402:
                        c_params = candidate.get("parameters")
                        if (
                            isinstance(c_params, list)
                            and len(c_params) >= 2
                            and type(c_params[0]) is int
                        ):
                            branches_by_choice.setdefault(c_params[0], []).append(scan)
                scan += 1

            group_id = f"{loc_prefix}:cmd{idx}:102"
            items: list[ChoiceItem] = []
            for c_idx, raw_choice in enumerate(raw_choices):
                raw_str = raw_choice if isinstance(raw_choice, str) else ""
                prefix, visible, suffix, unsupported, reason = _parse_choice_text(
                    raw_str,
                    mpp_active=profile.plugins.mpp_choice_ex,
                    enable_mz_slug_macros=enable_mz_slug,
                )
                unit_id = f"{group_id}:c{c_idx}"
                protected = _is_protected_text(visible, protected_literals)
                items.append(
                    ChoiceItem(
                        index=c_idx,
                        raw_text=raw_str,
                        prefix=prefix,
                        suffix=suffix,
                        visible_text=visible,
                        branch_indices=tuple(branches_by_choice.get(c_idx, ())),
                        unit_id=unit_id,
                        unsupported=unsupported,
                        unsupported_reason=reason,
                    )
                )
                units_out.append(
                    TextUnit(
                        unit_id=unit_id,
                        file_name=loc.file_name,
                        bucket="CHOICE",
                        source_text=visible,
                        speaker="NARRATOR",
                        protected_logic=protected,
                        unsupported=unsupported,
                        unsupported_reason=reason,
                        location=f"{loc_prefix}.list[{idx}].choices[{c_idx}]",
                        choice_prefix=prefix,
                        choice_suffix=suffix,
                        choice_index=c_idx,
                    )
                )

            choices_out.append(
                ChoiceGroup(
                    group_id=group_id,
                    location=loc,
                    cmd_index=idx,
                    end_index=end_404,
                    indent=indent,
                    items=tuple(items),
                )
            )
            idx += 1
            continue

        if code == 105:
            end_idx = idx + 1
            raw_lines = []
            while end_idx < length:
                nxt = cmd_list[end_idx]
                if not isinstance(nxt, dict) or nxt.get("code") != 405:
                    break
                nxt_params = nxt.get("parameters")
                line = (
                    nxt_params[0]
                    if isinstance(nxt_params, list)
                    and nxt_params
                    and isinstance(nxt_params[0], str)
                    else ""
                )
                raw_lines.append(line)
                end_idx += 1

            if not raw_lines or all(line.strip() == "" for line in raw_lines):
                idx = end_idx
                continue

            block_id = f"{loc_prefix}:cmd{idx}:105"
            segments, new_units = _group_scroll_lines(
                raw_lines=raw_lines,
                block_id=block_id,
                location_str=f"{loc_prefix}.list[{idx}]",
                file_name=loc.file_name,
                protected_literals=protected_literals,
                enable_mz_slug_macros=enable_mz_slug,
            )
            scroll_out.append(
                ScrollBlock(
                    block_id=block_id,
                    location=loc,
                    header_index=idx,
                    indent=indent,
                    line_start_index=idx + 1,
                    line_end_index=end_idx,
                    segments=tuple(segments),
                )
            )
            units_out.extend(new_units)
            idx = end_idx
            continue

        if code in (320, 324) and source_lang in ("ja", "auto") and len(params) >= 2:
            raw_name = params[1]
            extractable, plain_name = _is_extractable_jp_label(
                raw_name,
                source_lang,
                custom_tags=profile.plugins.custom_text_macros,
                enable_mz_slug_macros=enable_mz_slug,
            )
            if extractable:
                actor_speaker = (
                    profile.database.actor_names_by_id.get(params[0], "NARRATOR")
                    if type(params[0]) is int
                    else "NARRATOR"
                )
                protected = _is_protected_text(raw_name, protected_literals) or (
                    bool(plain_name) and _is_protected_text(plain_name, protected_literals)
                )
                units_out.append(
                    TextUnit(
                        unit_id=f"{loc_prefix}:cmd{idx}:{code}",
                        file_name=loc.file_name,
                        bucket="UI_MENU",
                        source_text=raw_name,
                        speaker=actor_speaker,
                        protected_logic=protected,
                        location=_format_change_name_location(loc, idx),
                    )
                )
            idx += 1
            continue

        if code == 657:
            # MZ command 657 is an editor-only preview continuation line; always skip.
            idx += 1
            continue

        if code in (356, 357):
            layout_rows, layout_width, layout_word_wrap = _update_page_layout_state(
                code,
                params,
                layout_rows,
                layout_width,
                layout_word_wrap,
            )
            if code == 357 and len(params) >= 4 and isinstance(params[3], Mapping):
                from lokarpg.engines.rm_json.plugins_parser import extract_mz_357_units

                extract_mz_357_units(
                    params,
                    file_name=loc.file_name,
                    unit_prefix=f"{loc_prefix}:cmd{idx}",
                    loc_prefix=f"{_format_container_loc(loc)}.list[{idx}]",
                    protected_literals=plugin_protected_literals,
                    out=units_out,
                )

        idx += 1


def _format_container_loc(loc: CommandLocation) -> str:
    if loc.container_kind == "map_event":
        return f"events[{loc.owner_id}].pages[{loc.page_index}]"
    if loc.container_kind == "common_event":
        return f"commonEvents[{loc.owner_id}]"
    if loc.container_kind == "troop_page":
        return f"troops[{loc.owner_id}].pages[{loc.page_index}]"
    return loc.file_name


def _extract_full_db_display_units(
    data_dir: Path,
    profile: ProjectProfile,
    scan: LogicScanReport,
    units_out: list[TextUnit],
    *,
    source_lang: str,
    _read_json: Any = None,
) -> None:
    """Extract DB display fields and <Help Description> blocks with Cross-Ref Locks applied."""
    read_fn = _read_json if _read_json is not None else read_mv_json
    resolved_data_dir = data_dir.resolve()
    existing_ids = {u.unit_id for u in units_out}
    protected = scan.protected_literals
    row_locks = scan.cross_ref_row_locks
    name_locks = scan.cross_ref_name_locks

    for file_name, fields in _FULL_DB_DISPLAY_FIELDS:
        db_path = find_child_ci(data_dir, file_name, want_dir=False)
        if db_path is None:
            continue
        if _is_reparse_or_symlink(db_path) or db_path.exists():
            _ensure_within_base(db_path, resolved_data_dir, db_path.name)
        if not db_path.is_file():
            continue
        rows = read_fn(db_path)
        if not isinstance(rows, list):
            continue
        stem = Path(file_name).stem
        enable_mz_slug = profile.engine != "mv"
        seen_row_ids: set[int | str] = set()
        for row_index, row in enumerate(rows):
            if not isinstance(row, dict):
                continue
            row_id = _safe_row_id(row.get("id"), row_index)
            row_key = dedup_entity_key(row_id, row_index, seen_row_ids)
            row_lock_reason = row_locks.get(f"{file_name}:{row_id}")

            for field in fields:
                val = row.get(field)
                if not isinstance(val, str) or not val.strip():
                    continue
                if (
                    file_name == "Actors.json"
                    and field in ("name", "nickname")
                    and _is_jp_actor_placeholder(
                        val,
                        source_lang,
                        custom_tags=profile.plugins.custom_text_macros,
                        enable_mz_slug_macros=enable_mz_slug,
                    )
                ):
                    continue
                unit_id = f"{stem}:{row_key}:{field}"
                if unit_id in existing_ids:
                    continue
                if field == "name":
                    lock_reason = row_lock_reason or name_locks.get(val.strip().casefold())
                else:
                    lock_reason = None
                is_prot = bool(lock_reason) or _is_protected_text(val, protected)
                units_out.append(
                    TextUnit(
                        unit_id=unit_id,
                        file_name=file_name,
                        bucket="UI_MENU",
                        source_text=val,
                        speaker="NARRATOR",
                        location=f"{stem}[{row_index}].{field}",
                        protected_logic=is_prot,
                        lock_reason=lock_reason,
                    )
                )
                existing_ids.add(unit_id)

            note_val = row.get("note")
            if isinstance(note_val, str) and "<" in note_val:
                for b_idx, m_help in enumerate(_HELP_DESC_RE.finditer(note_val)):
                    inner = m_help.group(2)
                    if not inner.strip():
                        continue
                    unit_id = (
                        f"{stem}:{row_key}:note:help_description"
                        if b_idx == 0
                        else f"{stem}:{row_key}:note:help_description:{b_idx}"
                    )
                    loc = (
                        f"{stem}[{row_index}].note#help_description"
                        if b_idx == 0
                        else f"{stem}[{row_index}].note#help_description:{b_idx}"
                    )
                    if unit_id not in existing_ids:
                        units_out.append(
                            TextUnit(
                                unit_id=unit_id,
                                file_name=file_name,
                                bucket="UI_MENU",
                                source_text=inner,
                                speaker="NARRATOR",
                                location=loc,
                                protected_logic=_is_protected_text(inner, protected),
                            )
                        )
                        existing_ids.add(unit_id)


def _extract_database_messages(
    data_dir: Path,
    protected_literals: frozenset[str],
    units_out: list[TextUnit],
    db_messages_out: list[DatabaseMessageEntry],
    *,
    _read_json: Any = None,
) -> None:
    """Extract translatable battle messages from Skills.json and States.json."""
    read_fn = _read_json if _read_json is not None else read_mv_json
    resolved_data_dir = data_dir.resolve()
    for file_name, fields in _DATABASE_MESSAGE_FIELDS:
        db_path = find_child_ci(data_dir, file_name, want_dir=False)
        if db_path is None:
            continue
        if _is_reparse_or_symlink(db_path) or db_path.exists():
            _ensure_within_base(db_path, resolved_data_dir, db_path.name)
        if not db_path.is_file():
            continue
        rows = read_fn(db_path)
        if not isinstance(rows, list):
            continue
        stem = Path(file_name).stem
        seen_row_ids: set[int | str] = set()
        for row_index, row in enumerate(rows):
            if not isinstance(row, dict):
                continue
            row_id = _safe_row_id(row.get("id"), row_index)
            row_key = dedup_entity_key(row_id, row_index, seen_row_ids)
            for field in fields:
                val = row.get(field)
                if not isinstance(val, str) or not val.strip():
                    continue
                unit_id = f"{stem}:{row_key}:{field}"
                location = f"{stem}[{row_key}].{field}"
                db_messages_out.append(
                    DatabaseMessageEntry(
                        unit_id=unit_id,
                        file_name=file_name,
                        row_index=row_index,
                        field_name=field,
                        source_text=val,
                    )
                )
                units_out.append(
                    TextUnit(
                        unit_id=unit_id,
                        file_name=file_name,
                        bucket="BATTLE_LOG",
                        source_text=val,
                        speaker="NARRATOR",
                        location=location,
                        protected_logic=_is_protected_text(val, protected_literals),
                    )
                )


def _extract_jp_actor_units(
    data_dir: Path,
    profile: ProjectProfile,
    protected_literals: frozenset[str],
    units_out: list[TextUnit],
    *,
    source_lang: str,
    cross_ref_row_locks: Mapping[str, str] | None = None,
    cross_ref_name_locks: Mapping[str, str] | None = None,
    _read_json: Any = None,
) -> None:
    """Extract JP Actors.json name and nickname fields without altering array indices."""
    if source_lang not in ("ja", "auto"):
        return
    actor_path = find_child_ci(data_dir, "Actors.json", want_dir=False)
    if actor_path is None:
        return
    resolved_data_dir = data_dir.resolve()
    if _is_reparse_or_symlink(actor_path) or actor_path.exists():
        _ensure_within_base(actor_path, resolved_data_dir, actor_path.name)
    if not actor_path.is_file():
        return
    read_fn = _read_json if _read_json is not None else read_mv_json
    rows = read_fn(actor_path)
    if not isinstance(rows, list):
        return
    enable_mz_slug = profile.engine != "mv"
    seen_row_ids: set[int | str] = set()
    for row_index, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        row_id = _safe_row_id(row.get("id"), row_index)
        row_key = dedup_entity_key(row_id, row_index, seen_row_ids)
        for field in _JP_ACTOR_FIELDS:
            val = row.get(field)
            extractable, plain = _is_extractable_jp_label(
                val,
                source_lang,
                custom_tags=profile.plugins.custom_text_macros,
                enable_mz_slug_macros=enable_mz_slug,
            )
            if not extractable:
                continue
            if _is_jp_actor_placeholder(
                val,
                source_lang,
                custom_tags=profile.plugins.custom_text_macros,
                enable_mz_slug_macros=enable_mz_slug,
            ):
                continue
            lock_reason: str | None = None
            if field == "name":
                if cross_ref_row_locks:
                    lock_reason = cross_ref_row_locks.get(f"Actors.json:{row_id}")
                if not lock_reason and cross_ref_name_locks:
                    lock_reason = cross_ref_name_locks.get(val.strip().casefold())
            protected = (
                bool(lock_reason)
                or _is_protected_text(val, protected_literals)
                or (bool(plain) and _is_protected_text(plain, protected_literals))
            )
            units_out.append(
                TextUnit(
                    unit_id=f"Actors:{row_key}:{field}",
                    file_name="Actors.json",
                    bucket="UI_MENU",
                    source_text=val,
                    speaker="NARRATOR",
                    location=f"Actors[{row_index}].{field}",
                    protected_logic=protected,
                    lock_reason=lock_reason,
                )
            )


def extract_project(
    profile: ProjectProfile,
    *,
    logic_scan: LogicScanReport | None = None,
    source_lang: str = "en",
) -> ParsedProject:
    """Extract translatable units and structural blocks from MV Maps, CommonEvents, and Troops."""
    ext_info = profile.external_localization
    is_external = ext_info is not None and bool(ext_info.selected_source_language)
    json_cache: dict[str, Any] | None = None if (logic_scan is not None or is_external) else {}
    scan = (
        logic_scan
        if logic_scan is not None
        else scan_project_logic(profile, json_cache=json_cache, _read_json=read_mv_json)
    )
    if is_external:
        from lokarpg.engines.rm_json.external_l10n import extract_hendrix_csv

        ext_units, _ = extract_hendrix_csv(
            profile,
            protected_literals=scan.protected_literals,
        )
        return ParsedProject(
            profile=profile,
            logic_scan=scan,
            units=tuple(ext_units),
            display_names=(),
            dialogue_blocks=(),
            choice_groups=(),
            scroll_blocks=(),
            database_messages=(),
        )

    def load_json(path: Path) -> Any:
        if path.is_symlink() or path.exists():
            _ensure_within_base(path, resolved_data_dir, path.name)
        if json_cache is not None and path.name in json_cache:
            return json_cache.pop(path.name)
        return read_mv_json(path, allowed_base=resolved_data_dir)

    protected = scan.protected_literals
    non_plugin_protected = frozenset(
        h.literal
        for h in scan.occurrences
        if h.source_kind not in ("plugin_param", "plugin_command")
    )
    data_dir = profile.data_dir
    resolved_data_dir = data_dir.resolve()
    json_files = iter_json_files_ci(data_dir)
    for json_cand in json_files:
        if _is_reparse_or_symlink(json_cand) or json_cand.exists():
            _ensure_within_base(json_cand, resolved_data_dir, json_cand.name)

    units: list[TextUnit] = []
    display_names: list[MapDisplayNameEntry] = []
    dialogue_blocks: list[DialogueBlock] = []
    choice_groups: list[ChoiceGroup] = []
    scroll_blocks: list[ScrollBlock] = []
    database_messages: list[DatabaseMessageEntry] = []

    for path in json_files:
        if not path.is_file() or not _MAP_FILE_RE.fullmatch(path.name):
            continue
        map_data = load_json(path)
        if not isinstance(map_data, dict):
            continue

        map_stem = path.stem
        display_name = map_data.get("displayName")
        if isinstance(display_name, str) and display_name.strip():
            unit_id = f"{map_stem}:displayName"
            norm_display = display_name.strip().casefold()
            is_asset_bound_display = (
                norm_display in profile.asset_bound_ui_stems
                or norm_display in profile.asset_bound_picture_stems
            )
            display_names.append(
                MapDisplayNameEntry(
                    unit_id=unit_id,
                    file_name=path.name,
                    source_text=display_name,
                )
            )
            units.append(
                TextUnit(
                    unit_id=unit_id,
                    file_name=path.name,
                    bucket="UI_MENU",
                    source_text=display_name,
                    speaker="NARRATOR",
                    protected_logic=(
                        _is_protected_text(display_name, protected) or is_asset_bound_display
                    ),
                    location="displayName",
                )
            )

        events = map_data.get("events")
        if not isinstance(events, list):
            continue
        seen_ev_ids: set[int | str] = set()
        for ev_idx, event in enumerate(events):
            if not isinstance(event, dict):
                continue
            ev_id = _safe_row_id(event.get("id"), ev_idx)
            ev_key = dedup_entity_key(ev_id, ev_idx, seen_ev_ids)
            pages = event.get("pages")
            if not isinstance(pages, list):
                continue
            for page_idx, page in enumerate(pages):
                if not isinstance(page, dict) or not isinstance(page.get("list"), list):
                    continue
                loc = CommandLocation(
                    file_name=path.name,
                    container_kind="map_event",
                    owner_id=ev_idx,
                    page_index=page_idx,
                )
                _extract_command_list(
                    cmd_list=page["list"],
                    loc=loc,
                    loc_prefix=f"{map_stem}:ev{ev_key}:p{page_idx}",
                    profile=profile,
                    protected_literals=protected,
                    units_out=units,
                    dialogue_out=dialogue_blocks,
                    choices_out=choice_groups,
                    scroll_out=scroll_blocks,
                    source_lang=source_lang,
                    plugin_protected_literals=non_plugin_protected,
                )

    common_path = find_child_ci(data_dir, "CommonEvents.json", want_dir=False)
    if common_path is not None and common_path.is_file():
        common_events = load_json(common_path)
        if isinstance(common_events, list):
            seen_ce_ids: set[int | str] = set()
            for ce_idx, entry in enumerate(common_events):
                if not isinstance(entry, dict) or not isinstance(entry.get("list"), list):
                    continue
                ce_id = _safe_row_id(entry.get("id"), ce_idx)
                ce_key = dedup_entity_key(ce_id, ce_idx, seen_ce_ids)
                loc = CommandLocation(
                    file_name="CommonEvents.json",
                    container_kind="common_event",
                    owner_id=ce_idx,
                )
                _extract_command_list(
                    cmd_list=entry["list"],
                    loc=loc,
                    loc_prefix=f"CommonEvents:ce{ce_key}",
                    profile=profile,
                    protected_literals=protected,
                    units_out=units,
                    dialogue_out=dialogue_blocks,
                    choices_out=choice_groups,
                    scroll_out=scroll_blocks,
                    source_lang=source_lang,
                    plugin_protected_literals=non_plugin_protected,
                )

    troops_path = find_child_ci(data_dir, "Troops.json", want_dir=False)
    if troops_path is not None and troops_path.is_file():
        troops = load_json(troops_path)
        if isinstance(troops, list):
            seen_tr_ids: set[int | str] = set()
            for tr_idx, troop in enumerate(troops):
                if not isinstance(troop, dict) or not isinstance(troop.get("pages"), list):
                    continue
                tr_id = _safe_row_id(troop.get("id"), tr_idx)
                tr_key = dedup_entity_key(tr_id, tr_idx, seen_tr_ids)
                for page_idx, page in enumerate(troop["pages"]):
                    if not isinstance(page, dict) or not isinstance(page.get("list"), list):
                        continue
                    loc = CommandLocation(
                        file_name="Troops.json",
                        container_kind="troop_page",
                        owner_id=tr_idx,
                        page_index=page_idx,
                    )
                    _extract_command_list(
                        cmd_list=page["list"],
                        loc=loc,
                        loc_prefix=f"Troops:tr{tr_key}:p{page_idx}",
                        profile=profile,
                        protected_literals=protected,
                        units_out=units,
                        dialogue_out=dialogue_blocks,
                        choices_out=choice_groups,
                        scroll_out=scroll_blocks,
                        source_lang=source_lang,
                        plugin_protected_literals=non_plugin_protected,
                    )

    _extract_database_messages(
        data_dir,
        protected,
        units,
        database_messages,
        _read_json=load_json,
    )
    _extract_jp_actor_units(
        data_dir,
        profile,
        protected,
        units,
        source_lang=source_lang,
        cross_ref_row_locks=scan.cross_ref_row_locks,
        cross_ref_name_locks=scan.cross_ref_name_locks,
        _read_json=load_json,
    )
    _extract_full_db_display_units(
        data_dir,
        profile,
        scan,
        units,
        source_lang=source_lang,
        _read_json=load_json,
    )

    js_dir = find_child_ci(profile.app_root, "js", want_dir=True)
    plugins_js_path = find_child_ci(js_dir, "plugins.js", want_dir=False) if js_dir else None
    if plugins_js_path is not None and plugins_js_path.is_file():
        from lokarpg.engines.rm_json.plugins_parser import extract_plugins_js_units

        units.extend(
            extract_plugins_js_units(
                plugins_js_path,
                protected_literals=non_plugin_protected,
                allowed_base=profile.app_root.resolve(),
            )
        )

    return ParsedProject(
        profile=profile,
        logic_scan=scan,
        units=tuple(units),
        display_names=tuple(display_names),
        dialogue_blocks=tuple(dialogue_blocks),
        choice_groups=tuple(choice_groups),
        scroll_blocks=tuple(scroll_blocks),
        database_messages=tuple(database_messages),
    )


def resolve_system_command_protection(
    profile: ProjectProfile,
    system_path: Path | None = None,
) -> tuple[tuple[str, ...], bool]:
    """Compute asset-bound protected System.json commands and fail-safe skip flag."""
    skip_all_commands = (not profile.has_img_dir) and has_image_menu_plugin(profile.plugins)
    if skip_all_commands or (
        not profile.asset_bound_ui_stems and not profile.asset_bound_picture_stems
    ):
        return (), skip_all_commands

    target_path = (
        system_path
        or find_child_ci(profile.data_dir, "System.json", want_dir=False)
        or (profile.data_dir / "System.json")
    )
    allowed_sys_base = profile.data_dir.resolve() if system_path is None else None
    system_data = read_mv_json(target_path, allowed_base=allowed_sys_base)
    if not isinstance(system_data, dict):
        raise EncryptedOrCorruptDataError(
            "invalid_system_json",
            f"Expected JSON object in {target_path}",
        )

    terms = system_data.get("terms")
    commands = terms.get("commands") if isinstance(terms, dict) else None
    if not isinstance(commands, list):
        return (), skip_all_commands

    protected_commands = tuple(
        cmd
        for cmd in commands
        if isinstance(cmd, str)
        and is_asset_bound_command(
            cmd,
            profile.asset_bound_ui_stems,
            profile.asset_bound_picture_stems,
        )
    )
    return protected_commands, skip_all_commands


def _normalize_system_match_text(text: str) -> str:
    return re.sub(r"[\s\u3000]+", " ", text).strip()


def _system_entry_matches(entry: dict[str, Any], val: str, source_lang: str) -> bool:
    if source_lang == "ja":
        raw_ja = entry.get("ja")
        norm_val = _normalize_system_match_text(val)
        if isinstance(raw_ja, str):
            return _normalize_system_match_text(raw_ja) == norm_val
        if isinstance(raw_ja, list):
            return any(
                isinstance(cand, str) and _normalize_system_match_text(cand) == norm_val
                for cand in raw_ja
            )
        return False
    return entry.get("en") == val


def translate_system_json(
    system_path: Path,
    *,
    output_path: Path | None = None,
    system_dict_path: Path | None = None,
    protected_commands: Collection[str] = (),
    skip_all_commands: bool = False,
    source_lang: str = "en",
) -> SystemTranslationReport:
    """Apply 0-token exact-match Indonesian translations to System.json terms."""
    default_dict = (
        JA_ID_DATA_DIR / "system_messages_id.json"
        if source_lang == "ja"
        else DEFAULT_SYSTEM_DICT_PATH
    )
    dict_file = system_dict_path or default_dict
    dictionary = read_mv_json(dict_file)
    if not isinstance(dictionary, dict):
        raise EncryptedOrCorruptDataError(
            "invalid_system_dict",
            f"Expected JSON object in {dict_file}",
        )
    system_data = read_mv_json(system_path)
    if not isinstance(system_data, dict):
        raise EncryptedOrCorruptDataError(
            "invalid_system_json",
            f"Expected JSON object in {system_path}",
        )

    terms = system_data.get("terms")
    if not isinstance(terms, dict):
        return SystemTranslationReport()

    cmd_map: dict[str, str] = dictionary.get("commands", {})
    norm_cmd_map: dict[str, str] = (
        {_normalize_system_match_text(k): v for k, v in cmd_map.items() if isinstance(v, str)}
        if source_lang == "ja"
        else {}
    )
    msg_map: dict[str, dict[str, Any]] = dictionary.get("messages", {})
    protected_cmd_set = {c.strip().casefold() for c in protected_commands}

    messages_translated = 0
    messages_skipped_custom = 0
    commands_translated = 0
    commands_skipped_custom = 0
    commands_null_preserved = 0
    commands_skipped_asset_bound = 0
    changed = False

    commands = terms.get("commands")
    if isinstance(commands, list):
        for idx, val in enumerate(commands):
            if val is None:
                commands_null_preserved += 1
                continue
            if not isinstance(val, str):
                continue
            if skip_all_commands or val.strip().casefold() in protected_cmd_set:
                commands_skipped_asset_bound += 1
                continue
            if val in cmd_map and isinstance(cmd_map[val], str):
                commands[idx] = cmd_map[val]
                commands_translated += 1
                changed = True
            elif source_lang == "ja" and _normalize_system_match_text(val) in norm_cmd_map:
                commands[idx] = norm_cmd_map[_normalize_system_match_text(val)]
                commands_translated += 1
                changed = True
            else:
                commands_skipped_custom += 1

    messages = terms.get("messages")
    if isinstance(messages, dict):
        for key, val in list(messages.items()):
            if not isinstance(val, str):
                continue
            entry = msg_map.get(key)
            if (
                isinstance(entry, dict)
                and _system_entry_matches(entry, val, source_lang)
                and isinstance(entry.get("id"), str)
            ):
                messages[key] = entry["id"]
                messages_translated += 1
                changed = True
            else:
                messages_skipped_custom += 1

    target = output_path or system_path
    if changed or target.resolve() != system_path.resolve():
        write_mv_json(target, system_data)

    return SystemTranslationReport(
        messages_translated=messages_translated,
        messages_skipped_custom=messages_skipped_custom,
        commands_translated=commands_translated,
        commands_skipped_custom=commands_skipped_custom,
        commands_null_preserved=commands_null_preserved,
        commands_skipped_asset_bound=commands_skipped_asset_bound,
    )


def _resolve_line_replacement(
    translation: str | Sequence[str],
) -> list[str]:
    if isinstance(translation, str):
        return translation.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return [str(line) for line in translation]


def _get_command_list(root_data: Any, loc: CommandLocation) -> list[Any]:
    if loc.container_kind == "map_event":
        assert loc.owner_id is not None and loc.page_index is not None
        return root_data["events"][loc.owner_id]["pages"][loc.page_index]["list"]
    if loc.container_kind == "common_event":
        assert loc.owner_id is not None
        return root_data[loc.owner_id]["list"]
    if loc.container_kind == "troop_page":
        assert loc.owner_id is not None and loc.page_index is not None
        return root_data[loc.owner_id]["pages"][loc.page_index]["list"]
    raise ValueError(f"Unsupported container kind for command list: {loc.container_kind}")


def _serialize_mv_json(data: Any, label: str | Path) -> bytes:
    serialized = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    payload = serialized.encode("utf-8")
    if payload.startswith(b"\xef\xbb\xbf") or b"\n" in payload:
        raise ValueError(f"MV JSON serialization invariant violated for {label}")
    return payload


@dataclass(frozen=True, slots=True)
class EventStructureSnapshot:
    """Pre-mutation command-skeleton snapshot for event-bearing MV/MZ JSON files."""

    kind: Literal["common_events", "troops", "map"]
    top_len: int
    page_counts: dict[int, int]
    command_skeletons: dict[
        tuple[int, ...],
        tuple[list[tuple[Any, ...]], tuple[StructureAnomaly, ...]],
    ]


@dataclass(frozen=True, slots=True)
class InjectedEventFile:
    """In-memory captured payload and pre-mutation snapshot for a dirty event JSON file."""

    orig_snapshot: EventStructureSnapshot | None
    patched_data: Any
    patched_bytes: bytes


def snapshot_event_structure(orig: Any, file_name: str) -> EventStructureSnapshot | None:
    """Capture pre-mutation event array lengths, page counts, and command skeletons."""
    fname_cf = file_name.casefold()
    if fname_cf == "commonevents.json":
        if not isinstance(orig, list):
            return None
        command_skeletons: dict[
            tuple[int, ...],
            tuple[list[tuple[Any, ...]], tuple[StructureAnomaly, ...]],
        ] = {}
        for idx, o_ev in enumerate(orig):
            if isinstance(o_ev, dict) and isinstance(o_ev.get("list"), list):
                command_skeletons[(idx,)] = collect_command_skeleton(o_ev["list"], "orig")
        return EventStructureSnapshot(
            kind="common_events",
            top_len=len(orig),
            page_counts={},
            command_skeletons=command_skeletons,
        )

    if fname_cf == "troops.json":
        if not isinstance(orig, list):
            return None
        kind: Literal["troops", "map"] = "troops"
        items: Sequence[Any] = orig
    else:
        if not isinstance(orig, dict) or not isinstance(orig.get("events"), list):
            return None
        kind = "map"
        items = orig["events"]

    page_counts: dict[int, int] = {}
    command_skeletons = {}
    for idx, o_item in enumerate(items):
        if isinstance(o_item, dict) and isinstance(o_item.get("pages"), list):
            pages = o_item["pages"]
            page_counts[idx] = len(pages)
            for p_idx, o_pg in enumerate(pages):
                if isinstance(o_pg, dict) and isinstance(o_pg.get("list"), list):
                    command_skeletons[(idx, p_idx)] = collect_command_skeleton(o_pg["list"], "orig")

    return EventStructureSnapshot(
        kind=kind,
        top_len=len(items),
        page_counts=page_counts,
        command_skeletons=command_skeletons,
    )


def _fit_lines_to_slot_count(lines: Sequence[str], slot_count: int) -> list[str]:
    """Fit replacement lines into exact original 401/405 command count for Save-Safe mode."""
    if slot_count <= 0:
        return []
    if len(lines) == slot_count:
        return list(lines)
    if len(lines) < slot_count:
        return [*lines, *([""] * (slot_count - len(lines)))]
    return [*lines[: slot_count - 1], "\n".join(lines[slot_count - 1 :])]


_BLOCK_INJECTION_FATAL_CODES: frozenset[str] = frozenset(
    {
        "injected_executable_syntax",
        "internal_tag_leak",
        "unexpected_angle_tag",
    }
)


def _block_text_has_injection_issue(
    source_text: str,
    cand_text: str,
    *,
    bucket: UnitBucket,
    source_lang: str,
    custom_tags: Sequence[str],
    enable_mz_slug_macros: bool,
) -> bool:
    result = validate_translation(
        source_text,
        cand_text,
        bucket=bucket,
        source_lang=source_lang,
        custom_tags=custom_tags,
        enable_mz_slug_macros=enable_mz_slug_macros,
    )
    return any(iss.code in _BLOCK_INJECTION_FATAL_CODES for iss in result.issues)


def inject_project(
    parsed: ParsedProject,
    translations: Mapping[str, str | Sequence[str]],
    output_data_dir: Path | None = None,
    *,
    translate_system: bool = True,
    system_dict_path: Path | None = None,
    paginated_blocks: Mapping[str, Sequence[Sequence[str]]] | None = None,
    capture_injected: dict[str, InjectedEventFile] | None = None,
    write_event_files: bool = True,
    source_lang: str = "en",
    save_safe: bool = False,
) -> SystemTranslationReport | None:
    """Inject eligible translations into Maps, CommonEvents, Troops, and optionally System.json."""
    src_dir = parsed.profile.data_dir
    dst_dir = output_data_dir.resolve() if output_data_dir is not None else src_dir

    eligible_ids = {
        u.unit_id
        for u in parsed.units
        if not u.protected_logic and not u.unsupported and u.unit_id in translations
    }

    loaded_files: dict[str, Any] = {}
    orig_snapshots: dict[str, EventStructureSnapshot | None] = {}
    orig_file_names: dict[str, str] = {}
    dirty_files: set[str] = set()

    enable_mz_slug = parsed.profile.engine != "mv"
    custom_tags = parsed.profile.plugins.custom_text_macros

    def ensure_loaded(file_name: str) -> Any:
        if file_name not in loaded_files:
            resolved_src = find_child_ci(src_dir, file_name, want_dir=False) or (
                src_dir / file_name
            )
            orig_file_names[file_name] = resolved_src.name
            data = read_mv_json(resolved_src, allowed_base=src_dir.resolve())
            if capture_injected is not None:
                orig_snapshots[file_name] = snapshot_event_structure(data, file_name)
            loaded_files[file_name] = data
        return loaded_files[file_name]

    for entry in parsed.display_names:
        if entry.unit_id not in eligible_ids:
            continue
        raw = translations[entry.unit_id]
        if not isinstance(raw, str):
            raise TypeError(f"displayName translation must be str: {entry.unit_id}")
        if not validate_translation(
            entry.source_text,
            raw,
            bucket="UI_MENU",
            source_lang=source_lang,
            custom_tags=custom_tags,
            enable_mz_slug_macros=enable_mz_slug,
        ).valid:
            continue
        data = ensure_loaded(entry.file_name)
        data["displayName"] = raw
        dirty_files.add(entry.file_name)

    for db_entry in parsed.database_messages:
        if db_entry.unit_id not in eligible_ids:
            continue
        raw = translations[db_entry.unit_id]
        if not isinstance(raw, str):
            raise TypeError(f"database_message translation must be str: {db_entry.unit_id}")
        if not validate_translation(
            db_entry.source_text,
            raw,
            bucket="BATTLE_LOG",
            source_lang=source_lang,
            custom_tags=custom_tags,
            enable_mz_slug_macros=enable_mz_slug,
        ).valid:
            continue
        data = ensure_loaded(db_entry.file_name)
        data[db_entry.row_index][db_entry.field_name] = raw
        dirty_files.add(db_entry.file_name)

    canonical_db_by_cf = {fname.casefold(): fname for fname, _fields in _FULL_DB_DISPLAY_FIELDS}
    help_desc_edits: dict[tuple[str, int], dict[int, str]] = {}

    for unit in parsed.units:
        if unit.unit_id not in eligible_ids:
            continue
        db_m = _DB_FIELD_LOC_RE.fullmatch(unit.location)
        if db_m is not None:
            raw_fname = f"{db_m.group(1)}.json"
            fname = canonical_db_by_cf.get(raw_fname.casefold(), raw_fname)
            stem = Path(fname).stem
            field_name = db_m.group(3).lower()
            if stem == "Actors" and field_name in ("name", "nickname"):
                continue
            row_idx = int(db_m.group(2))
            cand = translations[unit.unit_id]
            if not isinstance(cand, str) or not cand.strip():
                continue
            if not validate_translation(
                unit.source_text,
                cand,
                bucket=unit.bucket,
                source_lang=source_lang,
                custom_tags=custom_tags,
                enable_mz_slug_macros=enable_mz_slug,
            ).valid:
                continue
            data = ensure_loaded(fname)
            if (
                isinstance(data, list)
                and 0 <= row_idx < len(data)
                and isinstance(data[row_idx], dict)
                and isinstance(data[row_idx].get(field_name), str)
            ):
                data[row_idx][field_name] = cand
                dirty_files.add(fname)
            continue

        help_m = _HELP_DESC_LOC_RE.fullmatch(unit.location)
        if help_m is not None:
            raw_fname = f"{help_m.group(1)}.json"
            fname = canonical_db_by_cf.get(raw_fname.casefold(), raw_fname)
            row_idx = int(help_m.group(2))
            block_idx = int(help_m.group(3)) if help_m.group(3) is not None else 0
            cand = translations[unit.unit_id]
            if not isinstance(cand, str):
                continue
            if not validate_translation(
                unit.source_text,
                cand,
                bucket=unit.bucket,
                source_lang=source_lang,
                custom_tags=custom_tags,
                enable_mz_slug_macros=enable_mz_slug,
            ).valid:
                continue
            help_desc_edits.setdefault((fname, row_idx), {})[block_idx] = cand

    for (fname, row_idx), block_map in help_desc_edits.items():
        data = ensure_loaded(fname)
        if (
            isinstance(data, list)
            and 0 <= row_idx < len(data)
            and isinstance(data[row_idx], dict)
            and isinstance(data[row_idx].get("note"), str)
        ):
            orig_note = data[row_idx]["note"]
            counter = [0]

            def _replace_help_block(
                m: re.Match[str],
                _bm: dict[int, str] = block_map,
                _cnt: list[int] = counter,
            ) -> str:
                idx_now = _cnt[0]
                _cnt[0] += 1
                if idx_now in _bm:
                    return f"{m.group(1)}{_bm[idx_now]}{m.group(3)}"
                return m.group(0)

            new_note = _HELP_DESC_RE.sub(_replace_help_block, orig_note)
            if new_note != orig_note:
                data[row_idx]["note"] = new_note
                dirty_files.add(fname)

    # Apply MZ 357 safe display argument edits without touching 657 or non-display args.
    mz_357_groups: dict[tuple[str, str, int, int | None, int], list[TextUnit]] = {}
    for unit in parsed.units:
        if unit.unit_id not in eligible_ids:
            continue
        m357 = _MZ_357_LOC_RE.match(unit.location)
        if m357 is None:
            continue
        cmd_idx = int(m357.group(6))
        if m357.group(1) is not None:
            key = (unit.file_name, "map_event", int(m357.group(1)), int(m357.group(2)), cmd_idx)
        elif m357.group(3) is not None:
            key = (unit.file_name, "common_event", int(m357.group(3)), None, cmd_idx)
        else:
            key = (unit.file_name, "troop_page", int(m357.group(4)), int(m357.group(5)), cmd_idx)
        mz_357_groups.setdefault(key, []).append(unit)
    if mz_357_groups:
        from lokarpg.engines.rm_json.plugins_parser import patch_mz_357_args

        for (fname, ckind, oid, pidx, cmd_idx), g_units in mz_357_groups.items():
            loc = CommandLocation(
                file_name=fname,
                container_kind=ckind,  # type: ignore[arg-type]
                owner_id=oid,
                page_index=pidx,
            )
            data = ensure_loaded(fname)
            cmd_list = _get_command_list(data, loc)
            if 0 <= cmd_idx < len(cmd_list):
                cmd = cmd_list[cmd_idx]
                params = cmd.get("parameters") if isinstance(cmd, dict) else None
                if (
                    isinstance(cmd, dict)
                    and cmd.get("code") == 357
                    and isinstance(params, list)
                    and len(params) >= 4
                    and isinstance(params[3], dict)
                ):
                    u_prefix = g_units[0].unit_id.split(":357.", 1)[0]
                    filtered_357 = {
                        u.unit_id: translations[u.unit_id]
                        for u in g_units
                        if u.unit_id in translations
                    }
                    new_args, changed = patch_mz_357_args(
                        params[3],
                        unit_prefix=u_prefix,
                        translations=filtered_357,
                        source_lang=source_lang,
                        custom_tags=custom_tags,
                        enable_mz_slug_macros=enable_mz_slug,
                    )
                    if changed:
                        params[3] = new_args
                        dirty_files.add(fname)

    for unit in parsed.units:
        if unit.file_name != "Actors.json" or unit.unit_id not in eligible_ids:
            continue
        actor_match = _ACTOR_LOCATION_RE.fullmatch(unit.location)
        if actor_match is None:
            continue
        row_index = int(actor_match.group(1))
        field_name = actor_match.group(2)
        cand = translations[unit.unit_id]
        if not isinstance(cand, str) or not cand.strip():
            continue
        if not validate_translation(
            unit.source_text,
            cand,
            bucket="UI_MENU",
            source_lang=source_lang,
            custom_tags=custom_tags,
            enable_mz_slug_macros=enable_mz_slug,
        ).valid:
            continue
        data = ensure_loaded("Actors.json")
        if (
            isinstance(data, list)
            and 0 <= row_index < len(data)
            and isinstance(data[row_index], dict)
            and isinstance(data[row_index].get(field_name), str)
            and not _is_jp_actor_placeholder(
                data[row_index].get(field_name),
                source_lang,
                custom_tags=custom_tags,
                enable_mz_slug_macros=enable_mz_slug,
            )
        ):
            data[row_index][field_name] = cand
            dirty_files.add("Actors.json")

    # Apply 102/402 and 320/324 edits before slice replacements change command indices.
    for group in parsed.choice_groups:
        updates = [
            item for item in group.items if not item.unsupported and item.unit_id in eligible_ids
        ]
        if not updates:
            continue
        data = ensure_loaded(group.location.file_name)
        cmd_list = _get_command_list(data, group.location)
        cmd_102 = cmd_list[group.cmd_index]
        applied_choice = False
        for item in updates:
            assert item.unit_id is not None
            raw = translations[item.unit_id]
            if not isinstance(raw, str):
                raise TypeError(f"Choice translation must be str: {item.unit_id}")
            if not validate_translation(
                item.visible_text,
                raw,
                bucket="CHOICE",
                source_lang=source_lang,
                custom_tags=custom_tags,
                enable_mz_slug_macros=enable_mz_slug,
            ).valid:
                continue
            final_text = f"{item.prefix}{raw}{item.suffix}"
            cmd_102["parameters"][0][item.index] = final_text
            for branch_idx in item.branch_indices:
                cmd_list[branch_idx]["parameters"][1] = final_text
            applied_choice = True
        if applied_choice:
            dirty_files.add(group.location.file_name)

    for unit in parsed.units:
        if unit.unit_id not in eligible_ids or not unit.location.endswith(".parameters[1]"):
            continue
        parsed_loc = _parse_change_name_location(unit.file_name, unit.location)
        if parsed_loc is None:
            continue
        loc, cmd_idx = parsed_loc
        cand = translations[unit.unit_id]
        if not isinstance(cand, str) or not cand.strip():
            continue
        if not validate_translation(
            unit.source_text,
            cand,
            bucket="UI_MENU",
            source_lang=source_lang,
            custom_tags=custom_tags,
            enable_mz_slug_macros=enable_mz_slug,
        ).valid:
            continue
        data = ensure_loaded(unit.file_name)
        cmd_list = _get_command_list(data, loc)
        if 0 <= cmd_idx < len(cmd_list):
            cmd = cmd_list[cmd_idx]
            params = cmd.get("parameters") if isinstance(cmd, dict) else None
            if (
                isinstance(cmd, dict)
                and cmd.get("code") in (320, 324)
                and isinstance(params, list)
                and len(params) >= 2
                and isinstance(params[1], str)
            ):
                params[1] = cand
                dirty_files.add(unit.file_name)

    slice_blocks: list[tuple[DialogueBlock | ScrollBlock, int]] = [
        *((b, 401) for b in parsed.dialogue_blocks),
        *((b, 405) for b in parsed.scroll_blocks),
    ]
    slice_blocks.sort(
        key=lambda pair: (
            pair[0].location.file_name,
            pair[0].location.container_kind,
            pair[0].location.owner_id if pair[0].location.owner_id is not None else -1,
            pair[0].location.page_index if pair[0].location.page_index is not None else -1,
            -pair[0].line_start_index,
        )
    )

    for block, line_code in slice_blocks:
        seg_unit_ids = [seg.unit_id for seg in block.segments if seg.unit_id is not None]
        has_eligible = any(uid in eligible_ids for uid in seg_unit_ids)
        speaker_uid = block.speaker_name_unit_id if isinstance(block, DialogueBlock) else None
        speaker_translation: str | None = None
        if speaker_uid is not None and speaker_uid in eligible_ids:
            cand_speaker = translations[speaker_uid]
            if (
                isinstance(cand_speaker, str)
                and cand_speaker.strip()
                and isinstance(block, DialogueBlock)
                and len(block.header_parameters) >= 5
                and isinstance(block.header_parameters[4], str)
                and validate_translation(
                    block.speaker_name_source or block.header_parameters[4],
                    cand_speaker,
                    bucket="UI_MENU",
                    source_lang=source_lang,
                    custom_tags=custom_tags,
                    enable_mz_slug_macros=enable_mz_slug,
                ).valid
            ):
                speaker_translation = cand_speaker

        has_speaker_edit = speaker_translation is not None
        block_save_safe = save_safe or _is_block_index_sensitive(
            block.block_id, parsed.logic_scan.index_sensitive_locations
        )
        raw_pages = (
            [list(page) for page in paginated_blocks[block.block_id] if page]
            if not block_save_safe
            and has_eligible
            and paginated_blocks is not None
            and isinstance(block, DialogueBlock)
            and block.block_id in paginated_blocks
            else None
        )
        pages = raw_pages if raw_pages else None
        if pages is None and not has_eligible and not has_speaker_edit:
            continue

        new_commands: list[dict[str, Any]] = []
        line_bucket: UnitBucket = "DIALOGUE" if line_code == 401 else "SCROLL"
        valid_seg_translations: dict[str, list[str]] = {}
        has_invalid_seg = False
        for seg in block.segments:
            if seg.is_spacer or seg.unit_id is None or seg.unit_id not in eligible_ids:
                continue
            cand_text = translations[seg.unit_id]
            if not isinstance(cand_text, str) or _block_text_has_injection_issue(
                seg.text,
                cand_text,
                bucket=line_bucket,
                source_lang=source_lang,
                custom_tags=custom_tags,
                enable_mz_slug_macros=enable_mz_slug,
            ):
                has_invalid_seg = True
                continue
            valid_seg_translations[seg.unit_id] = _resolve_line_replacement(cand_text)

        if has_invalid_seg:
            pages = None
        elif pages is not None:
            block_src_text = "\n".join(
                seg.text if not seg.is_spacer else "\n".join(seg.original_lines or ("",))
                for seg in block.segments
            )
            pages_text = "\n".join(text_line for page_lines in pages for text_line in page_lines)
            if _block_text_has_injection_issue(
                block_src_text,
                pages_text,
                bucket=line_bucket,
                source_lang=source_lang,
                custom_tags=custom_tags,
                enable_mz_slug_macros=enable_mz_slug,
            ):
                pages = None

        if pages is None and not valid_seg_translations and not has_speaker_edit:
            continue

        data = ensure_loaded(block.location.file_name)
        cmd_list = _get_command_list(data, block.location)
        if has_speaker_edit and isinstance(block, DialogueBlock):
            orig_header = cmd_list[block.header_index]
            orig_params = orig_header.get("parameters") if isinstance(orig_header, dict) else None
            if (
                isinstance(orig_params, list)
                and len(orig_params) >= 5
                and isinstance(orig_params[4], str)
            ):
                orig_params[4] = speaker_translation

        if pages is None and not valid_seg_translations:
            dirty_files.add(block.location.file_name)
            continue

        if pages is not None and isinstance(block, DialogueBlock):
            header_params = copy.deepcopy(list(block.header_parameters))
            if has_speaker_edit and len(header_params) >= 5 and isinstance(header_params[4], str):
                header_params[4] = speaker_translation
            for page_idx, page_lines in enumerate(pages):
                if page_idx > 0:
                    new_commands.append(
                        {
                            "code": 101,
                            "indent": block.indent,
                            "parameters": copy.deepcopy(header_params),
                        }
                    )
                for text_line in page_lines:
                    new_commands.append(
                        {"code": 401, "indent": block.indent, "parameters": [text_line]}
                    )
        else:
            candidate_lines: list[str] = []
            for seg in block.segments:
                if seg.is_spacer:
                    candidate_lines.extend(seg.original_lines or ("",))
                elif seg.unit_id is not None and seg.unit_id in valid_seg_translations:
                    candidate_lines.extend(valid_seg_translations[seg.unit_id])
                else:
                    candidate_lines.extend(seg.original_lines)
            if block_save_safe:
                orig_slot_count = block.line_end_index - block.line_start_index
                candidate_lines = _fit_lines_to_slot_count(candidate_lines, orig_slot_count)
            for text_line in candidate_lines:
                new_commands.append(
                    {"code": line_code, "indent": block.indent, "parameters": [text_line]}
                )

        cmd_list[block.line_start_index : block.line_end_index] = new_commands
        dirty_files.add(block.location.file_name)

    for file_name in sorted(dirty_files):
        data = loaded_files[file_name]
        out_name = orig_file_names.get(file_name, file_name)
        if write_event_files:
            patched_bytes = write_mv_json(dst_dir / out_name, data)
        elif capture_injected is not None:
            patched_bytes = _serialize_mv_json(data, dst_dir / out_name)
        else:
            patched_bytes = b""

        if capture_injected is not None:
            capture_injected[out_name] = InjectedEventFile(
                orig_snapshot=orig_snapshots.get(file_name),
                patched_data=data,
                patched_bytes=patched_bytes,
            )

    if translate_system:
        sys_path = find_child_ci(src_dir, "System.json", want_dir=False) or (
            src_dir / "System.json"
        )
        protected_commands, skip_all_commands = resolve_system_command_protection(
            parsed.profile,
            sys_path,
        )
        return translate_system_json(
            sys_path,
            output_path=dst_dir / sys_path.name,
            system_dict_path=system_dict_path,
            protected_commands=protected_commands,
            skip_all_commands=skip_all_commands,
            source_lang=source_lang,
        )

    return None
