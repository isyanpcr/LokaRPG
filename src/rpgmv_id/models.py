"""Pydantic models and exceptions for MV inspection, parsing, shielding, and validation."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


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
    hime_large_choices: bool = False
    mog_plugins: tuple[str, ...] = ()
    active_plugins: tuple[str, ...] = ()
    plugin_params: dict[str, dict[str, Any]] = Field(default_factory=dict)


class FontInfo(BaseModel):
    """Font metadata extracted from fonts/gamefont.css."""

    model_config = ConfigDict(frozen=True)

    css_path: Path | None = None
    font_filename: str | None = None
    font_path: Path | None = None


class DatabaseTerms(BaseModel):
    """Actor lookup tables and protected database names from data/*.json."""

    model_config = ConfigDict(frozen=True)

    actor_names_by_id: dict[int, str] = Field(default_factory=dict)
    actor_names_by_face: dict[tuple[str, int], str] = Field(default_factory=dict)
    ambiguous_faces: tuple[tuple[str, int], ...] = ()
    terms_by_table: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    protected_terms: frozenset[str] = Field(default_factory=frozenset)
    loaded_tables: tuple[str, ...] = ()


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


LogicSourceKind = Literal["conditional_branch", "script_call", "note", "plugin_param"]
UnitBucket = Literal["DIALOGUE", "CHOICE", "SCROLL", "UI_MENU", "BATTLE_LOG"]
ContainerKind = Literal["map_display_name", "map_event", "common_event", "troop_page"]
ShieldMode = Literal["free_html", "free_plain", "ai"]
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
    unsupported: bool = False
    unsupported_reason: str | None = None
    location: str
    choice_prefix: str = ""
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


class ChoiceItem(BaseModel):
    """Individual option inside a 102 Show Choices block and its paired 402 branch."""

    model_config = ConfigDict(frozen=True)

    index: int
    raw_text: str
    prefix: str = ""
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


class SystemTranslationReport(BaseModel):
    """Counts of exact-matched System.json translations vs untouched custom entries."""

    model_config = ConfigDict(frozen=True)

    messages_translated: int = 0
    messages_skipped_custom: int = 0
    commands_translated: int = 0
    commands_skipped_custom: int = 0
    commands_null_preserved: int = 0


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


class EscapeToken(BaseModel):
    """Single tokenized plain-text span or MV/Yanfly escape control code."""

    model_config = ConfigDict(frozen=True)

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
    pair_map: dict[str, tuple[str, str, bool, bool]] = Field(default_factory=dict)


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


class TranslationItem(BaseModel):
    """Input unit handed to a TranslatorBackend implementation."""

    model_config = ConfigDict(frozen=True)

    unit_id: str
    source_text: str
    bucket: UnitBucket
    speaker: str = "NARRATOR"
    speaker_style: str | None = None
    protected_terms: tuple[str, ...] = ()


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
