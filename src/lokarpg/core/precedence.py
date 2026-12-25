"""Canonical 6-tier translation precedence shared by builder export and Web UI editor."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from lokarpg.core.cache import build_cache_key
from lokarpg.core.models import (
    CacheEntry,
    SourceTier,
    TextUnit,
    UnitProgressRecord,
    UnitRepairRecord,
)
from lokarpg.core.shield import resolve_skipped_unit_text

WinnerBucket = Literal["human", "repair", "skipped", "quarantined", "mt", "untranslated"]


@dataclass(frozen=True)
class EffectiveTranslation:
    """Resolved effective translation with winning tier and underlying base fallback."""

    text: str
    tier: SourceTier
    origin: str
    winner_bucket: WinnerBucket
    has_unit_override: bool
    base_text: str
    base_tier: SourceTier
    is_edited: bool
    is_quarantined: bool
    quarantine_reason: str | None = None


def build_unit_manual_xlsx_key(
    unit_id: str,
    speaker_id: str,
    context_bucket: str,
    source_text: str,
    *,
    source_lang: str = "en",
) -> str:
    """Build the T1 per-unit manual override cache key."""
    return build_cache_key(
        mode="human",
        provider="manual",
        model_id="xlsx",
        prompt_ver=f"v1:unit:{unit_id}",
        glossary_hash="none",
        pronoun_matrix_hash="none",
        style_guide_hash="none",
        speaker_id=speaker_id,
        context_bucket=context_bucket,
        normalized_source=source_text,
        source_lang=source_lang,
    )


def build_unit_manual_keys(
    unit: TextUnit,
    *,
    source_lang: str = "en",
) -> tuple[str, str, str]:
    """Return `(k_unit_xlsx, k_xlsx, k_mtool)` cache keys for T1, T2, and T3 lookups."""
    k_unit_xlsx = build_unit_manual_xlsx_key(
        unit.unit_id,
        unit.speaker,
        unit.bucket,
        unit.source_text,
        source_lang=source_lang,
    )
    k_xlsx = build_cache_key(
        mode="human",
        provider="manual",
        model_id="xlsx",
        prompt_ver="v1",
        glossary_hash="none",
        pronoun_matrix_hash="none",
        style_guide_hash="none",
        speaker_id=unit.speaker,
        context_bucket=unit.bucket,
        normalized_source=unit.source_text,
        source_lang=source_lang,
    )
    k_mtool = build_cache_key(
        mode="human",
        provider="manual",
        model_id="mtool",
        prompt_ver="v1",
        glossary_hash="none",
        pronoun_matrix_hash="none",
        style_guide_hash="none",
        speaker_id=unit.speaker,
        context_bucket=unit.bucket,
        normalized_source=unit.source_text,
        source_lang=source_lang,
    )
    return k_unit_xlsx, k_xlsx, k_mtool


def _resolve_base_tiers(
    unit: TextUnit,
    *,
    xlsx_entry: CacheEntry | None,
    mtool_entry: CacheEntry | None,
    tm_entry: CacheEntry | None,
    repair_entry: UnitRepairRecord | None,
    prog: UnitProgressRecord | None,
    job_entry: CacheEntry | None,
    source_lang: str,
) -> tuple[str, SourceTier, str, WinnerBucket, bool, bool, str | None]:
    """Resolve T2..T6 fallback chain (everything beneath T1 unit_manual_key)."""
    if xlsx_entry is not None:
        return (
            xlsx_entry.translated_text,
            "manual_xlsx",
            "human_edit",
            "human",
            True,
            False,
            None,
        )
    if mtool_entry is not None:
        return (
            mtool_entry.translated_text,
            "manual_mtool",
            "human_edit",
            "human",
            True,
            False,
            None,
        )
    if tm_entry is not None:
        return (
            tm_entry.translated_text,
            "human_tm",
            "human_edit",
            "human",
            True,
            False,
            None,
        )
    if (
        repair_entry is not None
        and repair_entry.status == "accepted"
        and repair_entry.repaired_text is not None
    ):
        return (
            repair_entry.repaired_text,
            "ai_repair",
            "ai_repair",
            "repair",
            False,
            False,
            None,
        )
    if prog is not None and prog.status == "skipped":
        skipped_text = resolve_skipped_unit_text(
            unit.source_text,
            source_lang=source_lang,
            job_entry_text=job_entry.translated_text if job_entry is not None else None,
        )
        return (
            skipped_text,
            "skipped",
            "skipped",
            "skipped",
            False,
            False,
            None,
        )
    if prog is not None and prog.status == "quarantined":
        return (
            "",
            "quarantined",
            "quarantined",
            "quarantined",
            False,
            True,
            prog.error_detail or "quarantined",
        )
    if job_entry is not None:
        if job_entry.origin == "human_edit":
            return (
                job_entry.translated_text,
                "legacy_human_job",
                "human_edit",
                "human",
                True,
                False,
                None,
            )
        return (
            job_entry.translated_text,
            "mt",
            job_entry.origin,
            "mt",
            False,
            False,
            None,
        )
    return ("", "untranslated", "untranslated", "untranslated", False, False, None)


def resolve_effective_translation(
    unit: TextUnit,
    *,
    unit_manual_entry: CacheEntry | None = None,
    xlsx_entry: CacheEntry | None = None,
    mtool_entry: CacheEntry | None = None,
    tm_entry: CacheEntry | None = None,
    repair_entry: UnitRepairRecord | None = None,
    prog: UnitProgressRecord | None = None,
    job_entry: CacheEntry | None = None,
    source_lang: str = "en",
) -> EffectiveTranslation:
    """Resolve effective translation using the canonical 6-tier precedence chain.

    Order:
    T1 unit_manual_key -> T2 k_xlsx -> T3 k_mtool -> T4 human_tm
    -> T5 unit_repairs (accepted) -> T6 skipped / quarantined / job_entry / untranslated.
    """
    (
        base_text,
        base_tier,
        base_origin,
        base_winner,
        base_edited,
        base_quarantined,
        base_q_reason,
    ) = _resolve_base_tiers(
        unit,
        xlsx_entry=xlsx_entry,
        mtool_entry=mtool_entry,
        tm_entry=tm_entry,
        repair_entry=repair_entry,
        prog=prog,
        job_entry=job_entry,
        source_lang=source_lang,
    )
    if unit_manual_entry is not None:
        return EffectiveTranslation(
            text=unit_manual_entry.translated_text,
            tier="unit_manual",
            origin="human_edit",
            winner_bucket="human",
            has_unit_override=True,
            base_text=base_text,
            base_tier=base_tier,
            is_edited=True,
            is_quarantined=False,
            quarantine_reason=None,
        )
    return EffectiveTranslation(
        text=base_text,
        tier=base_tier,
        origin=base_origin,
        winner_bucket=base_winner,
        has_unit_override=False,
        base_text=base_text,
        base_tier=base_tier,
        is_edited=base_edited,
        is_quarantined=base_quarantined,
        quarantine_reason=base_q_reason,
    )


__all__ = [
    "EffectiveTranslation",
    "SourceTier",
    "WinnerBucket",
    "build_unit_manual_keys",
    "build_unit_manual_xlsx_key",
    "resolve_effective_translation",
]
