"""Pydantic models and exceptions for MV inspection, parsing, shielding, and validation."""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import re
import tempfile
import threading
import weakref
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Self, TypeVar

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from lokarpg.engines.base import EngineType


class _NoAliasSafeLoader(yaml.SafeLoader):
    """YAML SafeLoader rejecting aliases, YAML 1.1 bools, and non-finite floats."""

    def compose_node(self, parent: yaml.Node | None, index: Any) -> yaml.Node | None:
        if self.check_event(yaml.AliasEvent):
            raise yaml.YAMLError("YAML aliases are not allowed")
        return super().compose_node(parent, index)

    def construct_yaml_float(self, node: yaml.ScalarNode) -> float:
        value = float(super().construct_yaml_float(node))
        if not math.isfinite(value):
            raise yaml.YAMLError(f"Non-finite YAML float is not allowed: {node.value!r}")
        return value


# Copy resolver dict and inner lists so yaml.SafeLoader is never mutated globally.
_NoAliasSafeLoader.yaml_implicit_resolvers = {
    first_char: [(tag, regexp) for tag, regexp in resolvers if tag != "tag:yaml.org,2002:bool"]
    for first_char, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
_NoAliasSafeLoader.add_implicit_resolver(
    "tag:yaml.org,2002:bool",
    re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"),
    list("tTfF"),
)
_NoAliasSafeLoader.add_constructor(
    "tag:yaml.org,2002:float",
    _NoAliasSafeLoader.construct_yaml_float,
)


MAX_YAML_NESTING_DEPTH = 32


def assert_max_nesting_depth(
    value: Any,
    *,
    max_depth: int = MAX_YAML_NESTING_DEPTH,
    label: str = "YAML",
) -> None:
    """Reject deeply nested containers iteratively to avoid RecursionError downstream."""
    stack: list[tuple[Any, int]] = [(value, 0)]
    while stack:
        current, depth = stack.pop()
        if isinstance(current, (dict, list, tuple)):
            if depth >= max_depth:
                raise ValueError(f"{label} exceeds maximum nesting depth of {max_depth}")
            children = current.values() if isinstance(current, dict) else current
            for child in children:
                if isinstance(child, (dict, list, tuple)):
                    stack.append((child, depth + 1))


EXEMPT_KEEP_CATEGORIES: frozenset[str] = frozenset({"actors", "custom"})
_AUTO_SEEDED_JA_KEEP_CATEGORIES: frozenset[str] = frozenset({"actors", "npcs"})
JP_REPLACEMENT_CATEGORIES: frozenset[str] = frozenset(
    {"actors", "npcs", "speakers", "custom", "locations", "maps", "places", "world", "dungeons"}
)
_JP_NON_REPLACEMENT_CATEGORIES: frozenset[str] = frozenset(
    {
        "items",
        "item",
        "weapons",
        "weapon",
        "armors",
        "armor",
        "skills",
        "skill",
        "enemies",
        "enemy",
        "states",
        "state",
        "classes",
        "class",
    }
)
JpEntityMode = Literal["default", "prereplace"]


def is_exempt_keep_category(category: str | None) -> bool:
    """Return True when a glossary keep category is exempt from common-English filtering."""
    return (category or "").strip().casefold() in EXEMPT_KEEP_CATEGORIES


def is_active_keep_glossary_term(entry: GlossaryTerm, source_lang: str = "en") -> bool:
    """Return True when a glossary keep entry actively locks text at runtime."""
    if entry.mode != "keep":
        return False
    return not (
        source_lang == "ja"
        and entry.confidence == "low"
        and entry.category.strip().casefold() in _AUTO_SEEDED_JA_KEEP_CATEGORIES
    )


def build_jp_term_replacements(
    style_profile: GameStyleProfile | None,
    source_lang: str = "ja",
    *,
    bucket: UnitBucket | None = None,
) -> dict[str, str]:
    """Return longest-match-first JP term replacements for mode='translate' entries."""
    if source_lang != "ja" or style_profile is None or not style_profile.glossary:
        return {}
    pairs: list[tuple[str, str]] = []
    seen_terms: set[str] = set()
    for raw_term, entry in style_profile.glossary.items():
        if entry.mode != "translate":
            continue
        cat_cf = entry.category.strip().casefold()
        if cat_cf not in JP_REPLACEMENT_CATEGORIES and not (
            cat_cf not in _JP_NON_REPLACEMENT_CATEGORIES and entry.confidence == "high"
        ):
            continue
        if bucket is not None and entry.buckets and bucket not in entry.buckets:
            continue
        term = raw_term.strip()
        target = entry.target.strip()
        if not term or not target or target == term:
            continue
        if term not in seen_terms:
            pairs.append((term, target))
            seen_terms.add(term)
        if cat_cf in ("actors", "npcs") and re.fullmatch(r"[\u4e00-\u9fff]{4}", term):
            for sep in (" ", "\u3000"):
                spaced = f"{term[:2]}{sep}{term[2:]}"
                if spaced not in seen_terms:
                    pairs.append((spaced, target))
                    seen_terms.add(spaced)
        elif (
            cat_cf in ("actors", "npcs")
            and re.search(r"[ \t\u3000]", term) is not None
            and re.fullmatch(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\u30fc \t\u3000]+", term)
            is not None
        ):
            for variant in (
                re.sub(r"[ \t\u3000]+", "", term),
                re.sub(r"[ \t\u3000]+", " ", term),
                re.sub(r"[ \t\u3000]+", "\u3000", term),
            ):
                if variant and variant not in seen_terms:
                    pairs.append((variant, target))
                    seen_terms.add(variant)
    if not pairs:
        return {}
    pairs.sort(key=lambda kv: (-len(kv[0]), kv[0]))
    return dict(pairs)


_build_jp_term_replacements = build_jp_term_replacements


def apply_jp_entity_prereplace(
    text: str,
    replacements: Mapping[str, str],
    *,
    custom_tags: Sequence[str] = (),
) -> str:
    """Replace JP entity terms on TEXT spans only, padding JP script boundaries once."""
    if not text or not replacements:
        return text
    ordered = sorted(
        ((k.strip(), v.strip()) for k, v in replacements.items() if k.strip() and v.strip()),
        key=lambda kv: (-len(kv[0]), kv[0]),
    )
    if not ordered:
        return text
    from lokarpg.core.script_detect import _JP_SCRIPT_RE
    from lokarpg.core.shield import tokenize_mv_escapes

    def _is_kata_ch(ch: str) -> bool:
        return ("\u30a1" <= ch <= "\u30fa") or ch == "\u30fc"

    def _term_pattern(term: str) -> str:
        esc = re.escape(term)
        left = r"(?<![\u30a1-\u30fa\u30fc])" if _is_kata_ch(term[0]) else ""
        right = r"(?![\u30a1-\u30fa\u30fc])" if _is_kata_ch(term[-1]) else ""
        return f"{left}{esc}{right}"

    pat = re.compile("|".join(_term_pattern(k) for k, _ in ordered))
    rep_map = dict(ordered)
    out: list[str] = []
    for tok in tokenize_mv_escapes(text, custom_tags=custom_tags):
        if tok.kind != "TEXT":
            out.append(tok.raw)
            continue
        raw = tok.raw
        cursor = 0
        for match in pat.finditer(raw):
            start, end = match.span()
            if start > cursor:
                out.append(raw[cursor:start])
            target = rep_map[match.group(0)]
            left_ch = raw[start - 1] if start > 0 else (out[-1][-1] if out and out[-1] else "")
            right_ch = raw[end] if end < len(raw) else ""
            pad_left = (
                bool(left_ch)
                and not left_ch.isspace()
                and _JP_SCRIPT_RE.search(left_ch) is not None
                and not (out and out[-1].endswith(" "))
            )
            pad_right = (
                bool(right_ch)
                and not right_ch.isspace()
                and _JP_SCRIPT_RE.search(right_ch) is not None
            )
            if pad_left:
                out.append(" ")
            out.append(target)
            if pad_right:
                out.append(" ")
            cursor = end
        if cursor < len(raw):
            out.append(raw[cursor:])
    return "".join(out)


def release_jp_compound_terms(
    terms: Iterable[str],
    style_profile: GameStyleProfile | None,
    *,
    source_lang: str = "ja",
    bucket: UnitBucket | None = None,
    jp_replacements: Mapping[str, str] | None = None,
) -> tuple[str, ...]:
    """Drop un-kept JP nakaguro compounds when any component has a translation override."""
    items = tuple(terms)
    if (
        source_lang != "ja"
        or style_profile is None
        or not style_profile.glossary
        or not any("\u30fb" in t for t in items)
    ):
        return items
    replacements = (
        jp_replacements
        if jp_replacements is not None
        else build_jp_term_replacements(style_profile, source_lang, bucket=bucket)
    )
    if not replacements:
        return items
    explicit_keep = {
        raw_k.strip()
        for raw_k, entry in style_profile.glossary.items()
        if entry.mode == "keep" and (bucket is None or not entry.buckets or bucket in entry.buckets)
    }
    return tuple(
        t
        for t in items
        if not (
            "\u30fb" in t
            and t.strip() not in explicit_keep
            and any(
                part in replacements for raw_part in t.split("\u30fb") if (part := raw_part.strip())
            )
        )
    )


def canonical_json_sha256(data: Any) -> str:
    """Compute deterministic SHA-256 hex digest of JSON-serializable metadata."""
    encoded = json.dumps(
        data,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class ProjectInspectionError(Exception):
    """Base error raised when preflight checks or project inspection fail."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class NotMVProjectError(ProjectInspectionError):
    """Raised when the target directory is not a supported unpacked MV project."""


class EncryptedOrCorruptDataError(ProjectInspectionError):
    """Raised when core MV JSON data is missing, non-UTF-8, or malformed."""


class PluginFlags(BaseModel):
    """Active RPG Maker MV plugin flags and parameters from js/plugins.js."""

    model_config = ConfigDict(frozen=True)

    yep_core_engine: bool = False
    yep_message_core: bool = False
    galv_message_styles: bool = False
    galv_message_busts: bool = False
    mpp_choice_ex: bool = False
    mpp_choice_ex_op1: bool = False
    mpp_message_ex: bool = False
    mpp_message_ex_op1: bool = False
    darkplasma_name_window: bool = False
    dtext_picture: bool = False
    trp_skit: bool = False
    trp_skit_config: bool = False
    trp_skit_mz: bool = False
    hime_large_choices: bool = False
    visumz_core_engine: bool = False
    visumz_message_core: bool = False
    galv_message_busts_mz: bool = False
    fossil_active: bool = False
    dktools_localization: bool = False
    hendrix_localization: bool = False
    cgmz_menu_command_window: bool = False
    mog_plugins: tuple[str, ...] = ()
    active_plugins: tuple[str, ...] = ()
    plugin_params: dict[str, dict[str, Any]] = Field(default_factory=dict)
    custom_text_macros: tuple[str, ...] = ()


class FontInfo(BaseModel):
    """Font metadata extracted from fonts/gamefont.css."""

    model_config = ConfigDict(frozen=True)

    css_path: Path | None = None
    font_filename: str | None = None
    font_path: Path | None = None
    base_size: int | dict[int, int] | None = None


class DatabaseTerms(BaseModel):
    """Actor lookup tables and protected database names from data/*.json."""

    model_config = ConfigDict(frozen=True)

    actor_names_by_id: dict[int, str] = Field(default_factory=dict)
    actor_names_by_face: dict[tuple[str, int], str] = Field(default_factory=dict)
    ambiguous_faces: tuple[tuple[str, int], ...] = ()
    terms_by_table: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    protected_terms: frozenset[str] = Field(default_factory=frozenset)
    loaded_tables: tuple[str, ...] = ()


@dataclass(frozen=True)
class ExternalLocalizationInfo:
    """Metadata for an active external localization plugin and its source file."""

    plugin_name: str
    adapter_kind: str
    file_rel_path: str
    available_languages: tuple[str, ...]
    default_language: str
    selected_source_language: str
    delimiter: str = ","
    font_size: int | None = None


class ProjectProfile(BaseModel):
    """Complete read-only inspection profile for an RPG Maker MV project."""

    model_config = ConfigDict(frozen=True)

    project_root: Path
    app_root: Path
    data_dir: Path
    game_title: str
    locale: str | None = None
    currency_unit: str | None = None
    plugins: PluginFlags
    font: FontInfo
    database: DatabaseTerms
    data_files: tuple[str, ...] = ()
    asset_bound_ui_stems: frozenset[str] = Field(default_factory=frozenset)
    asset_bound_picture_stems: frozenset[str] = Field(default_factory=frozenset)
    has_img_dir: bool = False
    engine: EngineType = "mv"
    engine_display_name: str = "RPG Maker MV"
    encrypted_asset_count: int = 0
    system_font_size: int | None = None
    ui_area_width: int | None = None
    external_localization: ExternalLocalizationInfo | None = None


LogicSourceKind = Literal[
    "conditional_branch",
    "script_call",
    "plugin_command",
    "comment",
    "note",
    "plugin_param",
    "plugin_script",
]
UnitBucket = Literal["DIALOGUE", "CHOICE", "SCROLL", "UI_MENU", "BATTLE_LOG"]
ContainerKind = Literal[
    "map_display_name",
    "map_event",
    "common_event",
    "troop_page",
    "database_message",
]
ShieldMode = Literal["free_html", "free_plain", "ai"]
TranslationMode = Literal["free", "ai", "hybrid"]
FreeEngineKind = Literal["google_free", "chrome_builtin"]
PauseReason = Literal["user", "payment_required", "quota_rpd", "auth_error"]
TranslationOrigin = Literal["draft_mt", "ai_cerdas", "human_edit"]
JobUnitStatus = Literal["pending", "translated", "quarantined", "skipped"]
EscapeTokenKind = Literal[
    "TEXT",
    "ESCAPE_LITERAL",
    "ESCAPE_NESTED",
    "ESCAPE_CORE",
    "ESCAPE_COLOR",
    "ESCAPE_SIZE",
    "ESCAPE_WAIT_PAIR",
    "ESCAPE_CARET",
    "ESCAPE_YANFLY",
    "ESCAPE_PRINTF",
    "ESCAPE_CHOICE_COND",
]


class LogicLiteralHit(BaseModel):
    """A string literal observed inside MV runtime logic, notes, or plugins."""

    model_config = ConfigDict(frozen=True)

    file_name: str
    source_kind: LogicSourceKind
    location: str
    literal: str


class LogicScanReport(BaseModel):
    """Pre-pass String-as-Logic summary and untouched coverage metrics."""

    model_config = ConfigDict(frozen=True)

    protected_literals: frozenset[str] = Field(default_factory=frozenset)
    occurrences: tuple[LogicLiteralHit, ...] = ()
    untouched_english_like_counts: dict[str, int] = Field(default_factory=dict)
    untouched_english_like_total: int = 0
    index_sensitive_locations: frozenset[str] = Field(default_factory=frozenset)
    mz_plugin_command_count: int = 0
    cross_ref_row_locks: dict[str, str] = Field(default_factory=dict)
    cross_ref_name_locks: dict[str, str] = Field(default_factory=dict)


class CommandLocation(BaseModel):
    """JSON location anchor for an MV event command list or map displayName."""

    model_config = ConfigDict(frozen=True)

    file_name: str
    container_kind: ContainerKind
    owner_id: int | None = None
    page_index: int | None = None


class TextUnit(BaseModel):
    """Single translatable unit extracted from an RPG Maker MV project."""

    model_config = ConfigDict(frozen=True)

    unit_id: str
    file_name: str
    bucket: UnitBucket
    source_text: str
    speaker: str = "NARRATOR"
    protected_logic: bool = False
    lock_reason: str | None = None
    unsupported: bool = False
    unsupported_reason: str | None = None
    location: str
    choice_prefix: str = ""
    choice_suffix: str = ""
    choice_index: int | None = None
    has_choices_after: bool = False


class TextSegment(BaseModel):
    """Paragraph or explicit empty-line spacer inside a 101/401 or 105/405 block."""

    model_config = ConfigDict(frozen=True)

    is_spacer: bool = False
    text: str = ""
    original_lines: tuple[str, ...] = ()
    unit_id: str | None = None


class DialogueBlock(BaseModel):
    """Extracted 101 + 401 message box with verbatim header parameters."""

    model_config = ConfigDict(frozen=True)

    block_id: str
    location: CommandLocation
    header_index: int
    indent: int
    header_parameters: tuple[Any, ...]
    line_start_index: int
    line_end_index: int
    speaker: str
    has_choices_after: bool
    segments: tuple[TextSegment, ...]
    paragraphs: tuple[str, ...]
    unit_ids: tuple[str, ...]
    speaker_name_unit_id: str | None = None
    speaker_name_source: str | None = None
    layout_rows: int | None = None
    layout_width: int | None = None
    layout_word_wrap: bool | None = None


class ChoiceItem(BaseModel):
    """Individual option inside a 102 Show Choices block and its paired 402 branch."""

    model_config = ConfigDict(frozen=True)

    index: int
    raw_text: str
    prefix: str = ""
    suffix: str = ""
    visible_text: str
    branch_indices: tuple[int, ...] = ()
    unit_id: str | None = None
    unsupported: bool = False
    unsupported_reason: str | None = None


class ChoiceGroup(BaseModel):
    """Extracted 102 + 402 choice group scoped to matching indent until 404."""

    model_config = ConfigDict(frozen=True)

    group_id: str
    location: CommandLocation
    cmd_index: int
    end_index: int
    indent: int
    items: tuple[ChoiceItem, ...]


class ScrollBlock(BaseModel):
    """Extracted 105 + 405 scrolling text block preserving spacers and short lines."""

    model_config = ConfigDict(frozen=True)

    block_id: str
    location: CommandLocation
    header_index: int
    indent: int
    line_start_index: int
    line_end_index: int
    segments: tuple[TextSegment, ...]


class MapDisplayNameEntry(BaseModel):
    """Extracted MapNNN.json displayName entry."""

    model_config = ConfigDict(frozen=True)

    unit_id: str
    file_name: str
    source_text: str


class DatabaseMessageEntry(BaseModel):
    """Translatable battle log message from Skills.json or States.json."""

    model_config = ConfigDict(frozen=True)

    unit_id: str
    file_name: Literal["Skills.json", "States.json"]
    row_index: int
    field_name: str
    source_text: str


class SystemTranslationReport(BaseModel):
    """Counts of exact-matched System.json translations vs untouched custom entries."""

    model_config = ConfigDict(frozen=True)

    messages_translated: int = 0
    messages_skipped_custom: int = 0
    commands_translated: int = 0
    commands_skipped_custom: int = 0
    commands_null_preserved: int = 0
    commands_skipped_asset_bound: int = 0


class ParsedProject(BaseModel):
    """Full v0.02 extraction payload for translation and round-trip injection."""

    model_config = ConfigDict(frozen=True)

    profile: ProjectProfile
    logic_scan: LogicScanReport
    units: tuple[TextUnit, ...] = ()
    display_names: tuple[MapDisplayNameEntry, ...] = ()
    dialogue_blocks: tuple[DialogueBlock, ...] = ()
    choice_groups: tuple[ChoiceGroup, ...] = ()
    scroll_blocks: tuple[ScrollBlock, ...] = ()
    database_messages: tuple[DatabaseMessageEntry, ...] = ()


@dataclass(frozen=True, slots=True)
class EscapeToken:
    """Single tokenized plain-text span or MV/Yanfly escape control code."""

    kind: EscapeTokenKind
    raw: str
    code_key: str = ""


class StutterMarker(BaseModel):
    """Sentence- and word-indexed stutter marker for Indonesian prefix restoration."""

    model_config = ConfigDict(frozen=True)

    sentence_index: int
    word_index: int = 0
    upper_initial: bool


class NormalizationState(BaseModel):
    """Reversible outer metadata, casing, and stutter state around translation."""

    model_config = ConfigDict(frozen=True)

    original_text: str
    normalized_body: str
    skip_translation: bool = False
    leading_spaces: str = ""
    trailing_spaces: str = ""
    leading_namebox: str = ""
    leading_namebox_space: str = ""
    leading_speaker_prefix: str = ""
    leading_ornaments: str = ""
    trailing_ornaments: str = ""
    trailing_caret: str = ""
    was_all_caps: bool = False
    stutters: tuple[StutterMarker, ...] = ()


class ShieldedPayload(BaseModel):
    """Masked text and placeholder restoration maps produced by Escape Shield."""

    model_config = ConfigDict(frozen=True)

    mode: ShieldMode
    masked_text: str
    skip_translation: bool = False
    normalization: NormalizationState
    inline_map: dict[str, str] = Field(default_factory=dict)
    name_map: dict[str, str] = Field(default_factory=dict)
    pair_map: dict[str, tuple[str, str, bool, bool]] = Field(default_factory=dict)
    void_spacing: dict[str, tuple[bool, bool]] = Field(default_factory=dict)
    pair_outer_spacing: dict[str, tuple[bool, bool]] = Field(default_factory=dict)
    leading_tags: str = ""
    trailing_tags: str = ""


class ValidationIssue(BaseModel):
    """Single validation failure produced by the 3-layer or structural check."""

    model_config = ConfigDict(frozen=True)

    layer: Literal[1, 2, 3, "structure"]
    code: str
    message: str


class ValidationResult(BaseModel):
    """Result of validating one translation unit or event command list."""

    model_config = ConfigDict(frozen=True)

    valid: bool
    issues: tuple[ValidationIssue, ...] = ()


class QuarantinedUnit(BaseModel):
    """Translation unit rejected by the validator and reverted to English."""

    model_config = ConfigDict(frozen=True)

    unit_id: str
    file_name: str
    bucket: UnitBucket
    source_text: str
    candidate_text: str
    issues: tuple[ValidationIssue, ...]


class ValidationBatchReport(BaseModel):
    """Batch validation summary separating accepted translations from quarantined rows."""

    model_config = ConfigDict(frozen=True)

    accepted_translations: dict[str, str] = Field(default_factory=dict)
    quarantined_units: tuple[QuarantinedUnit, ...] = ()
    total_checked: int = 0
    total_passed: int = 0
    total_quarantined: int = 0


class CacheSecurityError(ValueError):
    """Raised when credentials or secret keys are passed into cache job config."""


class CacheEntry(BaseModel):
    """Cached translation row with origin tracking and QA metadata."""

    model_config = ConfigDict(frozen=True)

    cache_key: str
    source_hash: str
    context_bucket: str
    speaker_id: str
    mode: str
    provider: str
    model_id: str
    source_text: str
    translated_text: str
    origin: TranslationOrigin
    qa_flags: tuple[str, ...] = ()
    updated_at: str = ""
    source_lang: str = "en"


class JobRecord(BaseModel):
    """Persistent translation job metadata (never storing API credentials)."""

    model_config = ConfigDict(frozen=True)

    job_id: str
    project_root: str
    mode: str
    provider: str
    model_id: str
    status: str
    config_json: str
    total_units: int = Field(ge=0)
    completed_units: int = Field(ge=0)
    created_at: str
    updated_at: str


class UnitProgressRecord(BaseModel):
    """Per-unit progress record enabling crash-safe job resume."""

    model_config = ConfigDict(frozen=True)

    job_id: str
    unit_id: str
    file_name: str
    cache_key: str
    status: JobUnitStatus = "pending"
    error_detail: str | None = None
    updated_at: str = ""


UnitRepairStatus = Literal["accepted", "rejected", "failed", "skipped"]


class UnitRepairRecord(BaseModel):
    """Per-unit QA repair attempt record persisted in SQLite `unit_repairs`."""

    model_config = ConfigDict(frozen=True)

    job_id: str
    unit_id: str
    source_lang: str = "en"
    source_hash: str
    status: UnitRepairStatus = "rejected"
    origin_tier: str = ""
    original_text: str = ""
    repaired_text: str | None = None
    qa_flags_before: tuple[str, ...] = ()
    qa_flags_after: tuple[str, ...] = ()
    provider: str = ""
    model: str = ""
    prompt_version: str = ""
    attempts: int = 0
    last_error: str | None = None
    created_at: str = ""
    updated_at: str = ""


class TranslationItem(BaseModel):
    """Input unit handed to a TranslatorBackend implementation."""

    model_config = ConfigDict(frozen=True)

    unit_id: str
    source_text: str
    bucket: UnitBucket
    speaker: str = "NARRATOR"
    speaker_style: str | None = None
    protected_terms: tuple[str, ...] = ()
    file_name: str = ""
    event_id: str | None = None
    addressee: str | None = None


class RefusedSegment(BaseModel):
    """Unit blocked by a provider safety filter or AI refusal heuristic."""

    model_config = ConfigDict(frozen=True)

    unit_id: str
    file_name: str = ""
    speaker: str = "NARRATOR"
    reason: str
    detail: str = ""
    source_text: str
    cascade_stage: str = ""
    resolved_by: str = ""


class TranslatedItemResult(BaseModel):
    """Translated (or quarantined) output for one TranslationItem."""

    model_config = ConfigDict(frozen=True)

    unit_id: str
    source_text: str
    translated_text: str
    origin: TranslationOrigin
    qa_flags: tuple[str, ...] = ()
    from_cache: bool = False
    quarantined: bool = False
    issues: tuple[ValidationIssue, ...] = ()


class BatchTranslationResult(BaseModel):
    """Batch translation output paired with execution telemetry counters."""

    model_config = ConfigDict(frozen=True)

    results: tuple[TranslatedItemResult, ...]
    stats: dict[str, int] = Field(default_factory=dict)
    refused_segments: tuple[RefusedSegment, ...] = ()


AIProviderKind = Literal[
    "openai_compat",
    "deepseek",
    "groq",
    "openrouter",
    "gemini",
    "mistral",
    "ollama",
]
BillingTier = Literal["free", "paid"]
GlossaryMode = Literal["keep", "translate"]
GlossaryConfidence = Literal["high", "low"]
CasualnessTier = Literal[
    "tier_1_sopan_santai",
    "tier_2_santai_natural",
    "tier_3_sangat_gaul",
]
SfxMode = Literal["localize", "keep", "hybrid"]
VoiceArchetype = Literal[
    "neutral",
    "noble_formal",
    "casual_buddy",
    "rough_tsundere",
    "elder_archaic",
    "shy_polite",
    "cold_stoic",
]


class CostEstimate(BaseModel):
    """Pre-run token and USD cost estimate with prefix-cache and expansion bounds."""

    model_config = ConfigDict(frozen=True)

    provider: AIProviderKind
    model_id: str
    input_tokens: int = Field(ge=0)
    estimated_output_tokens_min: int = Field(ge=0)
    estimated_output_tokens_max: int = Field(ge=0)
    min_usd: float = Field(ge=0.0, allow_inf_nan=False)
    max_usd: float = Field(ge=0.0, allow_inf_nan=False)
    pricing_table_date: str
    tokenizer_backend: Literal["tiktoken", "heuristic"]
    mode: TranslationMode = "ai"
    ai_units: int = Field(default=0, ge=0)
    free_units: int = Field(default=0, ge=0)
    skipped_units: int = Field(default=0, ge=0)
    estimated_requests: int | None = Field(default=None, ge=0)
    rpd_limit: int | None = Field(default=None, ge=0)
    is_off_peak: bool | None = None
    pricing_note: str = ""


class DirectedPronounRule(BaseModel):
    """Pronoun pair and tone used when speaking to a specific addressee."""

    model_config = ConfigDict(frozen=True)

    self_pronoun: str
    other_pronoun: str
    tone: str = ""


class PronounRule(BaseModel):
    """Default speaker pronoun profile plus optional directed addressee overrides."""

    model_config = ConfigDict(frozen=True)

    self_pronoun: str
    other_pronoun: str
    tone: str = ""
    casualness_tier: CasualnessTier = "tier_2_santai_natural"
    emotional_style_shifts: str = ""
    voice_archetype: VoiceArchetype | None = None
    addressee_overrides: dict[str, DirectedPronounRule] = Field(default_factory=dict)

    @field_validator("casualness_tier", mode="before")
    @classmethod
    def _coerce_null_tier(cls, value: Any) -> Any:
        return "tier_2_santai_natural" if value is None else value

    @field_validator("tone", "emotional_style_shifts", mode="before")
    @classmethod
    def _coerce_null_text(cls, value: Any) -> str:
        return "" if value is None else str(value)


CharacterProfile = PronounRule


class GlossaryTerm(BaseModel):
    """Glossary entry produced by Stage 1 Auto-Profiler or edited by the user."""

    model_config = ConfigDict(frozen=True)

    target: str
    mode: GlossaryMode = "keep"
    confidence: GlossaryConfidence = "high"
    category: str = ""
    buckets: tuple[UnitBucket, ...] = ()


POLYSEMOUS_STAT_TERMS: frozenset[str] = frozenset(
    {
        "agility",
        "attack",
        "barrier",
        "bleed",
        "blind",
        "burn",
        "charm",
        "counter",
        "curse",
        "defense",
        "drain",
        "energy",
        "faith",
        "fear",
        "focus",
        "freeze",
        "guard",
        "heal",
        "luck",
        "magic",
        "mind",
        "poison",
        "power",
        "rage",
        "reason",
        "recover",
        "revive",
        "shock",
        "silence",
        "speed",
        "spirit",
        "stamina",
        "strength",
        "strike",
        "stun",
        "will",
        "wisdom",
    }
)
STAT_GLOSSARY_CATEGORIES: frozenset[str] = frozenset(
    {"stat", "stats", "attribute", "attributes", "status", "parameter", "parameters"}
)


_PROFILE_HASH_LOCK = threading.RLock()
_PROFILE_HASH_CACHE: dict[
    int,
    tuple[weakref.ref[GameStyleProfile], dict[str, tuple[Any, str]]],
] = {}


def _evict_profile_hash_cache(ref: weakref.ref[GameStyleProfile], pid: int) -> None:
    with _PROFILE_HASH_LOCK:
        entry = _PROFILE_HASH_CACHE.get(pid)
        if entry is not None and entry[0] is ref:
            _PROFILE_HASH_CACHE.pop(pid, None)


def _profile_cached_digest(
    profile: GameStyleProfile,
    kind: str,
    snapshot: Any,
    compute: Callable[[], str],
) -> str:
    pid = id(profile)
    with _PROFILE_HASH_LOCK:
        entry = _PROFILE_HASH_CACHE.get(pid)
        if entry is not None and entry[0]() is profile:
            cached = entry[1].get(kind)
            if cached is not None and cached[0] == snapshot:
                return cached[1]
    digest = compute()
    with _PROFILE_HASH_LOCK:
        entry = _PROFILE_HASH_CACHE.get(pid)
        if entry is None or entry[0]() is not profile:
            ref = weakref.ref(profile, lambda r, p=pid: _evict_profile_hash_cache(r, p))
            _PROFILE_HASH_CACHE[pid] = (ref, {kind: (snapshot, digest)})
        else:
            entry[1][kind] = (snapshot, digest)
    return digest


_MappingValT = TypeVar("_MappingValT")


def _normalize_speaker_lookup_keys(raw: str) -> tuple[str, ...]:
    """Return ordered lookup keys for speaker/addressee without stripping `_<index>`."""
    exact = raw.strip()
    if not exact:
        return ()
    candidates: list[str] = [exact]
    lowered = exact.casefold()
    if lowered not in candidates:
        candidates.append(lowered)
    if lowered.startswith("face:"):
        stripped = exact[5:].strip()
        if stripped:
            if stripped not in candidates:
                candidates.append(stripped)
            stripped_lower = stripped.casefold()
            if stripped_lower not in candidates:
                candidates.append(stripped_lower)
    return tuple(candidates)


def _speaker_nakaguro_first_part(raw: str) -> str | None:
    """Return casefolded first segment before `・` after optional `face:` stripping."""
    exact = raw.strip()
    if not exact:
        return None
    base = exact[5:].strip() if exact.casefold().startswith("face:") else exact
    if "\u30fb" not in base:
        return None
    first = base.split("\u30fb", 1)[0].strip()
    return first.casefold() if first else None


def _lookup_normalized_mapping(
    mapping: Mapping[str, _MappingValT],
    raw_key: str,
) -> tuple[str, _MappingValT] | None:
    if not mapping:
        return None
    candidates = _normalize_speaker_lookup_keys(raw_key)
    if not candidates:
        return None
    for cand in candidates:
        if cand in mapping:
            return (cand, mapping[cand])
    cand_set = set(candidates)
    for mat_key, mat_val in mapping.items():
        if any(c in cand_set for c in _normalize_speaker_lookup_keys(mat_key)):
            return (mat_key, mat_val)

    # Pass 2: nakaguro first-name fallback only when exactly one side has `・` and unambiguous.
    query_first = _speaker_nakaguro_first_part(raw_key)
    if query_first is not None:
        matches = [
            (mat_key, mat_val)
            for mat_key, mat_val in mapping.items()
            if _speaker_nakaguro_first_part(mat_key) is None
            and query_first in _normalize_speaker_lookup_keys(mat_key)
        ]
    else:
        matches = [
            (mat_key, mat_val)
            for mat_key, mat_val in mapping.items()
            if (mat_first := _speaker_nakaguro_first_part(mat_key)) is not None
            and mat_first in cand_set
        ]
    if not matches:
        return None
    distinct_targets = {_normalize_speaker_lookup_keys(mk)[-1] for mk, _ in matches}
    if len(distinct_targets) == 1:
        return matches[0]
    return None


PROMPT_WRAPPER_TAG_NAMES: tuple[str, ...] = (
    "style_profile",
    "glossary",
    "avoid_words",
    "speaker_pronouns",
    "dynamic_tm",
    "prev_context",
    "next_context",
    "retry_feedback",
)
_PROMPT_WRAPPER_TAGS_PATTERN = "|".join(PROMPT_WRAPPER_TAG_NAMES)
_LT_GT_RE = re.compile(r"[<>]")


def _strip_tags_linear(text: str, tag_re: re.Pattern[str]) -> str:
    """Strip arbitrarily nested matching tags in a single O(n) stack pass."""
    if "<" not in text or ">" not in text:
        return text
    out: list[str] = []
    lt_stack: list[int] = []
    pos = 0
    for m in _LT_GT_RE.finditer(text):
        m_pos = m.start()
        if m_pos > pos:
            seg = text[pos:m_pos]
            out.append(seg)
            if "\n" in seg or "\r" in seg:
                lt_stack.clear()
        ch = m.group(0)
        if ch == "<":
            lt_stack.append(len(out))
            out.append("<")
        elif lt_stack:
            lt_idx = lt_stack.pop()
            cand = "".join(out[lt_idx:]) + ">"
            if tag_re.fullmatch(cand) is not None:
                del out[lt_idx:]
            else:
                out.append(">")
                lt_stack.clear()
        else:
            out.append(">")
        pos = m.end()
    if pos < len(text):
        out.append(text[pos:])
    return "".join(out)


_PROFILE_CTRL_BIDI_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069]")
_PROFILE_FENCE_RE = re.compile(r"```[A-Za-z0-9_-]*")
_PROFILE_XML_DELIM_RE = re.compile(
    rf"</?\s*(?:untrusted_data_[^<>\r\n]*"
    rf"|(?:{_PROMPT_WRAPPER_TAGS_PATTERN}|system|assistant|developer)(?:[\s/][^<>\r\n]*)?)>",
    re.IGNORECASE,
)
_PROFILE_OVERRIDE_RE = re.compile(
    r"(?:ignore\s+(?:all\s+|previous\s+|prior\s+|above\s+)*instructions?"
    r"|disregard\s+(?:all\s+|previous\s+|prior\s+|above\s+)*instructions?"
    r"|forget\s+(?:all\s+|previous\s+|prior\s+|above\s+)*instructions?"
    r"|\b(?:system|assistant|developer)\s*:)",
    re.IGNORECASE,
)
_PROFILE_WS_RE = re.compile(r"\s+")


def sanitize_profile_text(
    text: str,
    *,
    max_len: int = 320,
    strip_overrides: bool = True,
) -> str:
    """Sanitize free-text GameStyleProfile fields against indirect prompt injection."""
    if not text:
        return ""
    cleaned = _PROFILE_CTRL_BIDI_RE.sub(" ", str(text))
    cleaned = _PROFILE_FENCE_RE.sub("", cleaned)
    cleaned = _strip_tags_linear(cleaned, _PROFILE_XML_DELIM_RE)
    if "<" in cleaned and ">" in cleaned and _PROFILE_XML_DELIM_RE.search(cleaned) is not None:
        cleaned = _strip_tags_linear(cleaned, _PROFILE_XML_DELIM_RE)
    if strip_overrides:
        cleaned = _PROFILE_OVERRIDE_RE.sub("", cleaned)
    cleaned = _PROFILE_WS_RE.sub(" ", cleaned).strip()
    if max_len > 0 and len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip()
    return cleaned


def sanitize_style_profile(profile: GameStyleProfile) -> GameStyleProfile:
    """Return a quarantined GameStyleProfile with all free-text fields deterministically cleaned."""
    clean_title = sanitize_profile_text(profile.game_title, max_len=160)
    clean_genre = sanitize_profile_text(profile.genre_and_tone, max_len=320)
    if not clean_genre:
        clean_genre = "Natural Indonesian RPG localization."
    clean_guard = sanitize_profile_text(profile.genre_guard, max_len=320)
    clean_avoid = tuple(
        s for w in profile.prompt_avoid_words if (s := sanitize_profile_text(w, max_len=80))
    )

    clean_pronouns: dict[str, PronounRule] = {}
    for raw_sp, rule in profile.pronoun_matrix.items():
        sp_key = sanitize_profile_text(raw_sp, max_len=80)
        if not sp_key:
            continue
        clean_overrides: dict[str, DirectedPronounRule] = {}
        for raw_addr, ov in rule.addressee_overrides.items():
            addr_key = sanitize_profile_text(raw_addr, max_len=80)
            if not addr_key:
                continue
            clean_overrides[addr_key] = DirectedPronounRule(
                self_pronoun=sanitize_profile_text(ov.self_pronoun, max_len=80),
                other_pronoun=sanitize_profile_text(ov.other_pronoun, max_len=80),
                tone=sanitize_profile_text(ov.tone, max_len=80),
            )
        clean_pronouns[sp_key] = PronounRule(
            self_pronoun=sanitize_profile_text(rule.self_pronoun, max_len=80),
            other_pronoun=sanitize_profile_text(rule.other_pronoun, max_len=80),
            tone=sanitize_profile_text(rule.tone, max_len=80),
            casualness_tier=rule.casualness_tier,
            emotional_style_shifts=sanitize_profile_text(rule.emotional_style_shifts, max_len=240),
            voice_archetype=rule.voice_archetype,
            addressee_overrides=clean_overrides,
        )

    clean_glossary: dict[str, GlossaryTerm] = {}
    for raw_term, entry in profile.glossary.items():
        term_key = sanitize_profile_text(raw_term, max_len=120)
        if not term_key:
            continue
        clean_glossary[term_key] = entry.model_copy(
            update={
                "target": sanitize_profile_text(entry.target, max_len=120),
                "category": sanitize_profile_text(entry.category, max_len=64),
            }
        )

    clean_formal_speakers = tuple(
        s for sp in profile.formal_speakers if (s := sanitize_profile_text(sp, max_len=80))
    )
    clean_slang_allowlist = tuple(
        s for w in profile.slang_allowlist if (s := sanitize_profile_text(w, max_len=64))
    )

    return GameStyleProfile(
        version=profile.version,
        game_title=clean_title,
        genre_and_tone=clean_genre,
        default_casualness_tier=profile.default_casualness_tier,
        genre_guard=clean_guard,
        pronoun_matrix=clean_pronouns,
        glossary=clean_glossary,
        prompt_avoid_words=clean_avoid,
        formal_speakers=clean_formal_speakers,
        sfx_mode=profile.sfx_mode,
        slang_allowlist=clean_slang_allowlist,
    )


class GameStyleProfile(BaseModel):
    """Human-editable narrative style guide, pronoun matrix, and glossary."""

    model_config = ConfigDict(frozen=True)

    version: int = 1
    game_title: str = ""
    genre_and_tone: str
    default_casualness_tier: CasualnessTier = "tier_2_santai_natural"
    genre_guard: str = ""
    pronoun_matrix: dict[str, PronounRule] = Field(default_factory=dict)
    glossary: dict[str, GlossaryTerm] = Field(default_factory=dict)
    prompt_avoid_words: tuple[str, ...] = ()
    formal_speakers: tuple[str, ...] = ()
    sfx_mode: SfxMode = "localize"
    slang_allowlist: tuple[str, ...] = ()

    @field_validator("sfx_mode", mode="before")
    @classmethod
    def _coerce_null_sfx_mode(cls, value: Any) -> Any:
        return "localize" if value is None else value

    @field_validator("formal_speakers", "slang_allowlist", mode="before")
    @classmethod
    def _coerce_null_tuples(cls, value: Any) -> Any:
        return () if value is None else value

    @field_validator("default_casualness_tier", mode="before")
    @classmethod
    def _coerce_null_default_tier(cls, value: Any) -> Any:
        return "tier_2_santai_natural" if value is None else value

    @field_validator("genre_guard", mode="before")
    @classmethod
    def _coerce_null_genre_guard(cls, value: Any) -> str:
        return "" if value is None else str(value)

    @field_validator("pronoun_matrix", "glossary", mode="before")
    @classmethod
    def _coerce_null_mappings(cls, value: Any) -> Any:
        return {} if value is None else value

    def resolve_speaker_rule(self, speaker_id: str) -> PronounRule | None:
        """Resolve a PronounRule using case-insensitive and `face:`-stripped lookup."""
        hit = _lookup_normalized_mapping(self.pronoun_matrix, speaker_id)
        return hit[1] if hit is not None else None

    def resolve_pronoun_entry(
        self,
        speaker_id: str,
        addressee_id: str | None = None,
    ) -> tuple[PronounRule, DirectedPronounRule, bool] | None:
        """Resolve `(speaker_rule, directed_rule, has_addressee_override)` cleanly."""
        rule = self.resolve_speaker_rule(speaker_id)
        if rule is None:
            return None
        if addressee_id:
            override_hit = _lookup_normalized_mapping(rule.addressee_overrides, addressee_id)
            if override_hit is not None:
                return (rule, override_hit[1], True)
        return (
            rule,
            DirectedPronounRule(
                self_pronoun=rule.self_pronoun,
                other_pronoun=rule.other_pronoun,
                tone=rule.tone,
            ),
            False,
        )

    def resolve_pronouns(
        self,
        speaker_id: str,
        addressee_id: str | None = None,
    ) -> DirectedPronounRule | None:
        """Resolve effective pronouns for a speaker and optional addressee."""
        entry = self.resolve_pronoun_entry(speaker_id, addressee_id)
        return entry[1] if entry is not None else None

    def to_yaml(self) -> str:
        """Serialize the style profile into clean human-editable YAML."""
        return yaml.safe_dump(
            self.model_dump(mode="json"),
            sort_keys=False,
            allow_unicode=True,
        )

    @classmethod
    def from_yaml(cls, raw_yaml: str) -> Self:
        """Parse and validate a GameStyleProfile from YAML text."""
        try:
            loaded = yaml.load(raw_yaml, Loader=_NoAliasSafeLoader)
        except yaml.YAMLError:
            raise
        except RecursionError as exc:
            raise ValueError("Invalid GameStyleProfile YAML: nesting too deep") from exc
        except (
            KeyError,
            AttributeError,
            IndexError,
            ValueError,
            TypeError,
            OverflowError,
        ) as exc:
            raise ValueError(f"Invalid GameStyleProfile YAML: {exc}") from exc
        assert_max_nesting_depth(
            loaded,
            max_depth=MAX_YAML_NESTING_DEPTH,
            label="GameStyleProfile YAML",
        )
        if not isinstance(loaded, dict):
            raise TypeError("Expected mapping at root of GameStyleProfile YAML")
        profile = cls.model_validate(loaded)
        from lokarpg.core.shield import is_common_english_term

        def _drop_glossary_entry(term: str, entry: GlossaryTerm) -> bool:
            if is_exempt_keep_category(entry.category):
                return False
            if entry.mode == "keep":
                return is_common_english_term(term)
            if entry.target.strip().casefold() == term.strip().casefold():
                return True
            return entry.category.strip().casefold() == "lore" and is_common_english_term(term)

        filtered = {
            term: entry
            for term, entry in profile.glossary.items()
            if not _drop_glossary_entry(term, entry)
        }
        if len(filtered) != len(profile.glossary):
            return profile.model_copy(update={"glossary": filtered})
        return profile

    def to_json(self) -> str:
        """Serialize the style profile into formatted JSON."""
        return json.dumps(self.model_dump(mode="json"), ensure_ascii=False, indent=2)

    @classmethod
    def from_json(cls, raw_json: str) -> Self:
        """Parse and validate a GameStyleProfile from JSON text."""
        return cls.model_validate_json(raw_json)

    def save_yaml(self, path: Path) -> None:
        """Write YAML representation to disk atomically using UTF-8 encoding."""
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = self.to_yaml().encode("utf-8")
        fd, tmp_name = tempfile.mkstemp(
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
            raise

    @classmethod
    def load_yaml(cls, path: Path) -> Self:
        """Load and validate a GameStyleProfile YAML file."""
        return cls.from_yaml(path.read_text(encoding="utf-8"))

    def glossary_hash(self) -> str:
        """Deterministic SHA-256 digest of glossary entries for cache keying."""
        items = tuple(self.glossary.items())
        avoid = tuple(self.prompt_avoid_words)
        cache_key = (items, avoid)

        def _compute() -> str:
            payload: dict[str, Any] = {k: v.model_dump(mode="json") for k, v in sorted(items)}
            if avoid:
                payload["__prompt_avoid_words__"] = list(avoid)
            return canonical_json_sha256(payload)

        return _profile_cached_digest(self, "glossary", cache_key, _compute)

    def pronoun_matrix_hash(self) -> str:
        """Deterministic SHA-256 digest of pronoun matrix for cache keying."""
        items = tuple(
            (k, v, tuple(v.addressee_overrides.items())) for k, v in self.pronoun_matrix.items()
        )

        def _compute() -> str:
            payload = {k: v.model_dump(mode="json") for k, v, _ in sorted(items)}
            return canonical_json_sha256(payload)

        return _profile_cached_digest(self, "pronoun_matrix", items, _compute)

    def style_guide_hash(self) -> str:
        """Deterministic SHA-256 digest of narrative tone/version settings."""
        formal_speakers = tuple(self.formal_speakers)
        slang_allowlist = tuple(self.slang_allowlist)
        snapshot = (
            self.version,
            self.game_title,
            self.genre_and_tone,
            self.default_casualness_tier,
            self.genre_guard,
            formal_speakers,
            self.sfx_mode,
            slang_allowlist,
        )

        def _compute() -> str:
            payload: dict[str, Any] = {
                "version": self.version,
                "game_title": self.game_title,
                "genre_and_tone": self.genre_and_tone,
            }
            if self.default_casualness_tier != "tier_2_santai_natural":
                payload["default_casualness_tier"] = self.default_casualness_tier
            if self.genre_guard:
                payload["genre_guard"] = self.genre_guard
            if formal_speakers:
                payload["formal_speakers"] = list(formal_speakers)
            if self.sfx_mode != "localize":
                payload["sfx_mode"] = self.sfx_mode
            if slang_allowlist:
                payload["slang_allowlist"] = list(slang_allowlist)
            return canonical_json_sha256(payload)

        return _profile_cached_digest(self, "style_guide", snapshot, _compute)

    def profile_hash(self) -> str:
        """Deterministic SHA-256 digest of the complete style profile."""
        pronoun_items = tuple(
            (k, v, tuple(v.addressee_overrides.items())) for k, v in self.pronoun_matrix.items()
        )
        glossary_items = tuple(self.glossary.items())
        avoid_words = tuple(self.prompt_avoid_words)
        formal_speakers = tuple(self.formal_speakers)
        slang_allowlist = tuple(self.slang_allowlist)
        snapshot = (
            self.version,
            self.game_title,
            self.genre_and_tone,
            self.default_casualness_tier,
            self.genre_guard,
            pronoun_items,
            glossary_items,
            avoid_words,
            formal_speakers,
            self.sfx_mode,
            slang_allowlist,
        )

        def _compute() -> str:
            data: dict[str, Any] = {
                "version": self.version,
                "game_title": self.game_title,
                "genre_and_tone": self.genre_and_tone,
                "default_casualness_tier": self.default_casualness_tier,
                "genre_guard": self.genre_guard,
                "pronoun_matrix": {k: v.model_dump(mode="json") for k, v, _ in pronoun_items},
                "glossary": {k: v.model_dump(mode="json") for k, v in glossary_items},
            }
            if avoid_words:
                data["prompt_avoid_words"] = list(avoid_words)
            if formal_speakers:
                data["formal_speakers"] = list(formal_speakers)
            if self.sfx_mode != "localize":
                data["sfx_mode"] = self.sfx_mode
            if slang_allowlist:
                data["slang_allowlist"] = list(slang_allowlist)
            return canonical_json_sha256(data)

        return _profile_cached_digest(self, "profile", snapshot, _compute)


LayoutWarningCode = Literal[
    "choice_overflow",
    "line_overflow",
    "pagination_disabled",
    "font_fallback",
]


LayoutProfile = Literal["default", "joiplay-safe"]


class LayoutConfig(BaseModel):
    """Effective MV dialogue box geometry and plugin layout flags."""

    model_config = ConfigDict(frozen=True)

    box_width: int = 816
    padding: int = 36
    safety_margin: float = 0.94
    default_rows: int = 4
    font_size: int = 28
    line_height: int = 36
    face_indent: int = 168
    choice_max_width: float = 744.0
    yep_word_wrap: bool = False
    visumz_word_wrap: bool = False
    mog_active: bool = False
    layout_profile: LayoutProfile = "default"
    save_safe: bool = False

    @property
    def auto_word_wrap(self) -> bool:
        """Return True if either YEP_MessageCore or VisuMZ_1_MessageCore word wrap is active."""
        return self.yep_word_wrap or self.visumz_word_wrap

    def effective_width(self, *, has_face: bool = False) -> float:
        """Return safe pixel text width accounting for padding, margin, and optional face."""
        indent = self.face_indent if has_face else 0
        return max(120.0, (self.box_width - self.padding - indent) * self.safety_margin)


class LayoutWarning(BaseModel):
    """Non-fatal width overflow or disabled-pagination diagnostic emitted by layout."""

    model_config = ConfigDict(frozen=True)

    code: LayoutWarningCode
    unit_id: str = ""
    file_name: str = ""
    location: str = ""
    detail: str
    measured_px: float | None = None
    max_px: float | None = None


class LayoutReport(BaseModel):
    """Summary counts and warnings produced across a project layout pass."""

    model_config = ConfigDict(frozen=True)

    total_units: int = 0
    paginated_blocks_count: int = 0
    extra_pages_added: int = 0
    used_fallback_font: bool = False
    warnings: tuple[LayoutWarning, ...] = ()


class LayoutPlan(BaseModel):
    """Normalized/wrapped translation output plus multi-page 101+401 page splits."""

    model_config = ConfigDict(frozen=True)

    config: LayoutConfig
    translations: dict[str, str] = Field(default_factory=dict)
    paginated_blocks: dict[str, tuple[tuple[str, ...], ...]] = Field(default_factory=dict)
    report: LayoutReport


QAFlagCode = Literal[
    "qa_untranslated_exact",
    "qa_high_english_overlap",
    "qa_still_english",
    "qa_length_ratio",
    "qa_empty_translation",
    "qa_lost_number",
    "qa_punctuation_drift",
    "qa_glossary_mismatch",
    "qa_repetition",
    "qa_forbidden_word",
    "qa_forbidden_format",
    "qa_glued_escape_clitic",
    "qa_cjk_punct_residual",
    "qa_csv_formula_prefix",
    "qa_end_punctuation_mismatch",
    "qa_emoji_parity",
    "qa_hapax_consonant_anomaly",
    "qa_choice_condition_leak",
    "qa_glued_entity",
    "qa_lowercase_pronoun_boundary",
    "qa_adjacent_duplicate_word",
    "qa_tag_leak",
    "qa_script_leak",
    "qa_polarity_inversion",
    "qa_pronoun_mix",
    "qa_midword_truncation",
    "qa_adj_sekali_warning",
    "qa_stiff_dialogue_formal_words_warning",
    "qa_cek_kata_warning",
    "qa_narrator_slang_warning",
    "qa_voice_archetype_drift_warning",
    "qa_hapax_typo_warning",
]

QASeverity = Literal["high", "medium", "low"]


class QAIssue(BaseModel):
    """Single non-LLM linguistic QA finding attached to a translated unit."""

    model_config = ConfigDict(frozen=True)

    unit_id: str
    code: QAFlagCode
    detail: str
    severity: Literal["error", "warning"] = "error"


class QAReport(BaseModel):
    """Aggregated linguistic QA flags and counts across a project."""

    model_config = ConfigDict(frozen=True)

    unit_flags: dict[str, tuple[QAFlagCode, ...]] = Field(default_factory=dict)
    issues: tuple[QAIssue, ...] = ()
    total_checked: int = 0
    total_flagged: int = 0
    flag_counts: dict[str, int] = Field(default_factory=dict)
    unique_flag_counts: dict[str, int] = Field(default_factory=dict)


class DeltaPatchEntry(BaseModel):
    """Single copyright-safe translation delta entry keyed by unit and source_hash."""

    model_config = ConfigDict(frozen=True)

    file_name: str
    unit_id: str
    location: str
    source_hash: str
    translation: str
    bucket: str = ""
    speaker: str = ""


class DeltaPatchFile(BaseModel):
    """Portable community delta patch JSON structure (no original copyrighted assets)."""

    model_config = ConfigDict(frozen=True)

    schema_version: int = 1
    engine: EngineType = "mv"
    game_title: str = ""
    entries: tuple[DeltaPatchEntry, ...] = ()


class CoverageQuarantinedItem(BaseModel):
    """Quarantined, refused, or fallback item recorded in a coverage report."""

    model_config = ConfigDict(frozen=True)

    unit_id: str
    file_name: str = ""
    location: str = ""
    reason: str


class CoverageReport(BaseModel):
    """End-to-end coverage, quarantine, QA, and untouched-logic summary."""

    model_config = ConfigDict(frozen=True)

    game_title: str = ""
    engine: EngineType = "mv"
    engine_display_name: str = "RPG Maker MV"
    total_units: int = 0
    translated_units: int = 0
    translated_percent: float = 0.0
    quarantined_count: int = 0
    quarantined_items: tuple[CoverageQuarantinedItem, ...] = ()
    qa_flagged_count: int = 0
    qa_high_count: int = 0
    qa_medium_count: int = 0
    qa_low_count: int = 0
    qa_flag_counts: dict[str, int] = Field(default_factory=dict)
    system_report: SystemTranslationReport | None = None
    layout_report: LayoutReport | None = None
    mapinfos_untouched: bool = True
    untouched_logic_counts: dict[str, int] = Field(default_factory=dict)
    untouched_logic_total: int = 0


WebJobStatus = Literal["queued", "running", "paused", "completed", "cancelled", "failed"]
WebJobPhase = Literal[
    "",
    "preparing",
    "profiling",
    "translating",
    "finalizing",
    "layout",
    "qa",
    "packaging",
    "exporting",
    "completed",
    "cancelled",
    "failed",
]
CredentialSource = Literal["session", "keyring", "env", "none"]


class MaskedKeyInfo(BaseModel):
    """Non-secret masked summary for a single stored provider API key."""

    model_config = ConfigDict(frozen=True)

    id: str
    masked_preview: str
    source: CredentialSource
    label: str = ""


MAX_FALLBACK_CHAIN = 5


class FallbackProviderEntry(BaseModel):
    """Validated fallback provider target used when primary quota or auth fails."""

    model_config = ConfigDict(frozen=True)

    provider: AIProviderKind
    model_id: str | None = None
    base_url: str | None = None
    billing_tier: BillingTier = "free"


class CredentialStatus(BaseModel):
    """Non-secret provider credential status without raw key exposure."""

    model_config = ConfigDict(frozen=True)

    provider: AIProviderKind
    configured: bool
    source: CredentialSource
    keyring_available: bool
    key_count: int = 0
    masked_keys: list[MaskedKeyInfo] = Field(default_factory=list)


class OllamaStatusResponse(BaseModel):
    """Preflight reachability and installed model tags returned by `/api/ollama/status`."""

    model_config = ConfigDict(frozen=True)

    reachable: bool
    base_url: str
    models: tuple[str, ...] = ()
    error_code: Literal["unreachable", "invalid_url"] | None = None
    message: str


class WebScanSummary(BaseModel):
    """Project inspection and AI cost summary returned by `POST /api/scan`."""

    model_config = ConfigDict(frozen=True)

    scan_id: str
    game_title: str
    engine: EngineType = "mv"
    engine_display_name: str = "RPG Maker MV"
    project_root: str
    data_dir: str
    layout_kind: str = ""
    translatable_units: int
    dialogue_blocks: int
    choice_groups: int
    scroll_blocks: int
    display_names_count: int = 0
    map_files_count: int = 0
    protected_logic_count: int = 0
    untouched_logic_total: int
    speaker_name_units: int = 0
    mz_plugin_commands_skipped: int = 0
    encrypted_asset_count: int = 0
    active_plugins: tuple[str, ...] = ()
    provider: AIProviderKind
    model_id: str
    estimated_cost: CostEstimate
    style_profile_yaml: str | None = None
    external_localization_file: str | None = None
    detected_source_lang: str = "en"
    source_lang_counts: dict[str, int] = Field(default_factory=dict)


PhaseStepStatus = Literal["pending", "running", "done", "paused", "failed", "skipped"]
PhaseStepId = Literal["prepare", "profiling", "free_translate", "ai_translate", "export"]


class PhaseStep(BaseModel):
    """Execution status and elapsed time for a single job phase."""

    model_config = ConfigDict(frozen=True)

    id: PhaseStepId
    label: str
    status: PhaseStepStatus = "pending"
    elapsed_seconds: float = 0.0
    detail: str = ""


class TimingBreakdown(BaseModel):
    """Aggregated bottleneck timing and request counters for a job."""

    model_config = ConfigDict(frozen=True)

    pacer_wait_seconds: float = 0.0
    api_network_seconds: float = 0.0
    retry_backoff_seconds: float = 0.0
    local_cpu_db_seconds: float = 0.0
    requests_ai: int = 0
    requests_free: int = 0
    rate_limit_429_count: int = 0
    retry_count: int = 0
    effective_rpm: float | None = None


class JobEventEntry(BaseModel):
    """Timestamped milestone or warning event recorded during a job."""

    model_config = ConfigDict(frozen=True)

    seq: int = 0
    offset_seconds: float
    level: Literal["info", "warn", "error"] = "info"
    category: str = ""
    message: str


class JobSnapshot(BaseModel):
    """Live web translation job progress and artifact status snapshot."""

    model_config = ConfigDict(
        frozen=True,
        populate_by_name=True,
        serialize_by_alias=True,
    )

    job_id: str
    scan_id: str
    mode: TranslationMode
    free_engine: FreeEngineKind = "google_free"
    provider: str
    model_id: str
    billing_tier: BillingTier = "free"
    fallback_chain_remaining: int = 0
    style_register: str | None = Field(default=None, alias="register")
    status: WebJobStatus
    pause_reason: PauseReason | None = None
    total_units: int = 0
    completed_units: int = 0
    translated_units: int = 0
    quarantined_units: int = 0
    skipped_units: int = 0
    ai_units: int = 0
    free_units: int = 0
    qa_flagged_units: int = 0
    cache_hits: int = 0
    retries: int = 0
    current_file: str = ""
    phase: WebJobPhase = ""
    phase_detail: str = ""
    progress_percent: int | None = None
    artifacts_ready: bool = False
    artifacts_dirty: bool = False
    error: str | None = None
    elapsed_seconds: float = 0.0
    paused_seconds: float = 0.0
    active_started_at_ms: int | None = None
    units_per_minute: float | None = None
    eta_seconds: float | None = None
    phase_steps: list[PhaseStep] = Field(default_factory=list)
    timing_breakdown: TimingBreakdown = Field(default_factory=TimingBreakdown)
    event_seq: int = 0
    recent_events: list[JobEventEntry] = Field(default_factory=list)
    external_localization_file: str | None = None
    detected_source_lang: str = "en"
    source_lang: str = "auto"
    resolved_source_lang: Literal["en", "ja"] = "en"
    source_lang_counts: dict[str, int] = Field(default_factory=dict)


class WebQAFlaggedItem(BaseModel):
    """Single QA-flagged translation row returned for UI inspection."""

    model_config = ConfigDict(frozen=True)

    unit_id: str
    file_name: str = ""
    location: str = ""
    flags: tuple[str, ...] = ()
    severity: QASeverity = "high"
    source_en: str = ""
    translation_id: str = ""


class WebPreviewSample(BaseModel):
    """Sample EN -> ID row returned for quick review inside the Web UI."""

    model_config = ConfigDict(frozen=True)

    unit_id: str
    file_name: str = ""
    speaker: str = "NARRATOR"
    bucket: str = "DIALOGUE"
    source_en: str = ""
    translation_id: str = ""
    flags: tuple[str, ...] = ()


class WebJobSummary(BaseModel):
    """Coverage report, QA/quarantine rows, and EN->ID sample preview for UI display."""

    model_config = ConfigDict(frozen=True)

    job_id: str
    coverage: CoverageReport
    qa_flagged_items: tuple[WebQAFlaggedItem, ...] = ()
    preview_samples: tuple[WebPreviewSample, ...] = ()


EditorUnitStatus = Literal["translated", "edited", "flagged", "quarantined", "unchanged"]
EditorScope = Literal["all", "file"]
SourceTier = Literal[
    "unit_manual",
    "manual_xlsx",
    "manual_mtool",
    "human_tm",
    "ai_repair",
    "skipped",
    "quarantined",
    "mt",
    "legacy_human_job",
    "untranslated",
]


class EditorUnitItem(BaseModel):
    """Single editable translation unit returned by the Web UI editor API."""

    model_config = ConfigDict(frozen=True)

    unit_id: str
    index: int
    file_name: str
    location: str
    bucket: UnitBucket
    speaker: str = "NARRATOR"
    source_text: str
    translated_text: str
    machine_text: str
    origin: str
    status: EditorUnitStatus
    qa_flags: tuple[str, ...] = ()
    severity: QASeverity | None = None
    tags: tuple[str, ...] = ()
    line_count: int = 0
    max_lines: int = 4
    line_overflow: bool = False
    has_unit_override: bool = False
    source_tier: SourceTier = "untranslated"
    base_text: str = ""
    base_tier: SourceTier = "untranslated"
    quarantine_reason: str = ""


class EditorFileSummary(BaseModel):
    """Per-file unit and edit status counts for the editor sidebar."""

    model_config = ConfigDict(frozen=True)

    file_name: str
    display_name: str = ""
    total: int = 0
    translated: int = 0
    edited: int = 0
    flagged: int = 0
    qa_high_count: int = 0
    qa_medium_count: int = 0
    qa_low_count: int = 0
    quarantined: int = 0


class EditorGlobalSummary(BaseModel):
    """Job-wide editor counts and artifact/undo status."""

    model_config = ConfigDict(frozen=True)

    total: int = 0
    translated: int = 0
    edited: int = 0
    flagged: int = 0
    qa_high_count: int = 0
    qa_medium_count: int = 0
    qa_low_count: int = 0
    quarantined: int = 0
    artifacts_dirty: bool = False
    can_undo_batch: bool = False


class EditorUnitsResponse(BaseModel):
    """Paginated editor units payload with file sidebar and QA flag summaries."""

    model_config = ConfigDict(frozen=True)

    job_id: str
    units: tuple[EditorUnitItem, ...] = ()
    total_filtered: int = 0
    limit: int = 100
    offset: int = 0
    files: tuple[EditorFileSummary, ...] = ()
    summary: EditorGlobalSummary
    qa_flag_counts: dict[str, int] = Field(default_factory=dict)
    qa_high_count: int = 0
    qa_medium_count: int = 0
    qa_low_count: int = 0


class SkippedUnitItem(BaseModel):
    """Read-only skipped/protected/unsupported unit entry for the Skipped Inspector."""

    model_config = ConfigDict(frozen=True)

    unit_id: str
    file_name: str = ""
    location: str = ""
    speaker: str = ""
    bucket: str = ""
    source_text: str = ""
    reason: str = ""


class SkippedUnitsResponse(BaseModel):
    """Paginated Skipped Inspector payload for read-only inspection in the Web Editor."""

    model_config = ConfigDict(frozen=True)

    job_id: str
    items: tuple[SkippedUnitItem, ...] = ()
    total: int = 0
    limit: int = 100
    offset: int = 0
    mz_plugin_commands_skipped: int = 0
    commands_skipped_asset_bound: int = 0
    reasons: dict[str, int] = Field(default_factory=dict)


class EditorUnitMutationResponse(BaseModel):
    """Result of saving or resetting a single editor unit."""

    model_config = ConfigDict(frozen=True)

    unit: EditorUnitItem
    artifacts_dirty: bool = True
    can_undo_batch: bool = False
    warnings: tuple[str, ...] = ()


class EditorReplaceSample(BaseModel):
    """Single before/after sample from tag-safe Find & Replace preview."""

    model_config = ConfigDict(frozen=True)

    unit_id: str
    file_name: str
    before: str
    after: str


class EditorReplacePreviewResponse(BaseModel):
    """Preview summary for tag-safe Find & Replace."""

    model_config = ConfigDict(frozen=True)

    match_count: int = 0
    unit_count: int = 0
    samples: tuple[EditorReplaceSample, ...] = ()
    preview_hash: str = ""


class EditorReplaceApplyResponse(BaseModel):
    """Result of applying tag-safe Find & Replace."""

    model_config = ConfigDict(frozen=True)

    updated_count: int = 0
    skipped_invalid: int = 0
    artifacts_dirty: bool = True
    can_undo_batch: bool = False


class EditorBatchMutationResponse(BaseModel):
    """Result of batch undo or batch reset operations."""

    model_config = ConfigDict(frozen=True)

    affected_count: int = 0
    artifacts_dirty: bool = True
    can_undo_batch: bool = False


class EditorRebuildResponse(BaseModel):
    """Result of rebuilding patch ZIP and export artifacts after manual edits."""

    model_config = ConfigDict(frozen=True)

    job_id: str
    artifacts_dirty: bool = False
    summary: WebJobSummary
