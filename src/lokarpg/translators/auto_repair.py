"""Best-effort stateless single-unit QA auto-repair pass (Wave 2B)."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict

from lokarpg.core.builder import resolve_cached_translations
from lokarpg.core.cache import TranslationCache, hash_source_text
from lokarpg.core.models import (
    GameStyleProfile,
    ParsedProject,
    QAReport,
    TextUnit,
    UnitRepairRecord,
    UnitRepairStatus,
    ValidationResult,
)
from lokarpg.core.qa import check_unit_qa, get_qa_flag_severity, run_qa
from lokarpg.core.validator import validate_translation
from lokarpg.l10n.en_id.postedit import PostEditor
from lokarpg.translators.ai_client import AIClient
from lokarpg.translators.base import (
    CircuitBreaker,
    CircuitBreakerOpenError,
    TranslationBackendError,
)

_LOGGER = logging.getLogger("lokarpg.translators.auto_repair")

_REFUSAL_META_RE = re.compile(
    r"(?:"
    r"\bas\s+an\s+ai\b"
    r"|\bi\s+cannot\s+translate\b"
    r"|\bi\s+can['’]t\s+translate\b"
    r"|\bhere\s+is\s+the\s+translation\s*:"
    r"|\bsebagai\s+model\s+bahasa\s+ai\b"
    r"|\bmaaf,?\s+saya\s+tidak\s+dapat\s+menerjemahkan\b"
    r"|\bberikut\s+terjemahannya\s*:"
    r")",
    re.IGNORECASE,
)
_THINK_TAG_RE = re.compile(r"<\s*/?\s*think\s*>", re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"```")
_REPAIR_SYSTEM_PROMPT = (
    "You are an RPG Maker localization QA repair assistant. "
    "Fix ONLY the translation defects listed for the single line below. "
    "Translate faithfully into natural Indonesian. "
    "Preserve every RPG Maker escape code (e.g. \\C[n], \\N[n], \\V[n], \\I[n], \\!, \\^, %1), "
    "spacing around text-printing escapes (never glue -ku/-mu/-nya onto \\N[n]/\\V[n]/\\G/%1), "
    "numbers, and line structure verbatim. "
    "Output ONLY the repaired Indonesian line with no explanations, quotes, or markdown."
)


class AutoRepairConfig(BaseModel):
    """Configuration for the best-effort stateless QA auto-repair pass."""

    model_config = ConfigDict(frozen=True)

    enabled: bool = True
    max_attempts_per_unit: int = 2
    max_tokens: int = 512
    temperature: float = 0.15
    timeout_seconds: float = 20.0
    ollama_timeout_seconds: float = 30.0
    consecutive_transient_limit: int = 5
    budget_ratio: float = 0.10
    budget_cap: int = 250
    max_yellow_increase: int = 2
    prompt_version: str = "repair-v1"


class AutoRepairSummary(BaseModel):
    """Structured telemetry summary of a QA auto-repair pass."""

    model_config = ConfigDict(frozen=True)

    enabled: bool = True
    eligible: int = 0
    budget: int = 0
    attempted: int = 0
    accepted: int = 0
    rejected: int = 0
    failed: int = 0
    skipped: int = 0
    aborted_reason: str = ""
    elapsed_seconds: float = 0.0


@dataclass(frozen=True)
class RepairCandidate:
    """Single MT unit eligible for QA auto-repair."""

    unit: TextUnit
    source_hash: str
    original_text: str
    flags_before: tuple[str, ...]
    previous_attempts: int = 0


def compute_repair_budget(
    total_eligible_units: int,
    *,
    ratio: float = 0.10,
    cap: int = 250,
) -> int:
    """Return bounded repair attempt budget `min(cap, max(1, floor(N * ratio)))`."""
    if total_eligible_units <= 0:
        return 0
    return min(max(0, cap), max(1, math.floor(total_eligible_units * ratio)))


def _looks_like_refusal_or_meta_talk(candidate: str, *, source_text: str = "") -> bool:
    """Detect AI refusal/meta-talk, leaked `<think>` tags, or injected code fences."""
    if not candidate or not candidate.strip():
        return True
    if _THINK_TAG_RE.search(candidate) is not None:
        return True
    if _CODE_FENCE_RE.search(candidate) is not None and _CODE_FENCE_RE.search(source_text) is None:
        return True
    return _REFUSAL_META_RE.search(candidate) is not None


def select_repair_candidates(
    parsed: ParsedProject,
    cache: TranslationCache,
    *,
    job_id: str,
    source_lang: str,
    qa_report: QAReport,
    winner_tiers: Mapping[str, str],
    config: AutoRepairConfig,
) -> list[RepairCandidate]:
    """Select only MT-won units with >=1 RED ('high') QA flag within budget and attempt cap."""
    translatable = [u for u in parsed.units if not u.protected_logic and not u.unsupported]
    budget = compute_repair_budget(
        len(translatable),
        ratio=config.budget_ratio,
        cap=config.budget_cap,
    )
    if budget <= 0:
        return []

    eligible_units = [u for u in translatable if winner_tiers.get(u.unit_id) == "mt"]
    if not eligible_units:
        return []

    # Read current effective text via winner job progress cache keys if needed by caller.
    prog_map = cache.get_unit_progress_map(job_id)
    job_entries = cache.get_translations_batch(
        [rec.cache_key for rec in prog_map.values() if rec.cache_key]
    )
    repair_keys = [(u.unit_id, hash_source_text(u.source_text)) for u in eligible_units]
    existing_repairs = cache.get_unit_repairs_batch(job_id, source_lang, repair_keys)

    candidates: list[RepairCandidate] = []
    for unit in eligible_units:
        flags = qa_report.unit_flags.get(unit.unit_id, ())
        if not any(get_qa_flag_severity(f) == "high" for f in flags):
            continue
        shash = hash_source_text(unit.source_text)
        prev = existing_repairs.get((unit.unit_id, shash))
        if prev is not None and (
            prev.status == "accepted" or prev.attempts >= config.max_attempts_per_unit
        ):
            continue
        prog = prog_map.get(unit.unit_id)
        entry = job_entries.get(prog.cache_key) if prog else None
        original_text = entry.translated_text if entry is not None else ""
        if not original_text:
            continue
        candidates.append(
            RepairCandidate(
                unit=unit,
                source_hash=shash,
                original_text=original_text,
                flags_before=tuple(flags),
                previous_attempts=prev.attempts if prev is not None else 0,
            )
        )
        if len(candidates) >= budget:
            break
    return candidates


def evaluate_monotonic_gate(
    source_text: str,
    original_text: str,
    candidate_text: str,
    *,
    flags_before: Sequence[str],
    flags_after: Sequence[str],
    validation: ValidationResult,
    refused: bool,
    max_yellow_increase: int = 2,
) -> tuple[bool, str]:
    """Accept a repair only if RED drops to 0 with zero new RED, valid escapes, and <=+2 YELLOW."""
    del original_text
    if refused or _looks_like_refusal_or_meta_talk(candidate_text, source_text=source_text):
        return False, "refusal_or_meta_talk"
    if not validation.valid:
        return False, "placeholder_mismatch"

    high_before = {f for f in flags_before if get_qa_flag_severity(f) == "high"}
    high_after = {f for f in flags_after if get_qa_flag_severity(f) == "high"}
    if high_after - high_before:
        return False, "new_red_flag"
    if high_after:
        return False, "red_not_cleared"

    med_before = sum(1 for f in flags_before if get_qa_flag_severity(f) == "medium")
    med_after = sum(1 for f in flags_after if get_qa_flag_severity(f) == "medium")
    if (med_after - med_before) > max_yellow_increase:
        return False, "yellow_increase_exceeded"
    return True, "accepted"


def _build_repair_user_prompt(candidate: RepairCandidate, *, source_lang: str) -> str:
    flags_str = ", ".join(candidate.flags_before)
    return (
        f"Source language: {source_lang}\n"
        f"Bucket: {candidate.unit.bucket}\n"
        f"Defects to fix: {flags_str}\n"
        f"Source text:\n{candidate.unit.source_text}\n\n"
        f"Current draft translation:\n{candidate.original_text}\n\n"
        "Return ONLY the repaired Indonesian line:"
    )


def summarize_unit_repairs(records: Sequence[UnitRepairRecord]) -> AutoRepairSummary:
    """Aggregate persisted `unit_repairs` records into an `AutoRepairSummary`."""
    counts: dict[UnitRepairStatus, int] = {
        "accepted": 0,
        "rejected": 0,
        "failed": 0,
        "skipped": 0,
    }
    for rec in records:
        if rec.status in counts:
            counts[rec.status] += 1
    attempted = counts["accepted"] + counts["rejected"] + counts["failed"]
    return AutoRepairSummary(
        enabled=True,
        eligible=len(records),
        budget=len(records),
        attempted=attempted,
        accepted=counts["accepted"],
        rejected=counts["rejected"],
        failed=counts["failed"],
        skipped=counts["skipped"],
    )


def _emit_telemetry_log(summary: AutoRepairSummary, *, job_id: str, source_lang: str) -> None:
    payload = {
        "event": "auto_repair_summary",
        "job_id": job_id,
        "source_lang": source_lang,
        **summary.model_dump(mode="json"),
    }
    _LOGGER.info("%s", json.dumps(payload, ensure_ascii=False, sort_keys=True))


async def run_auto_repair_pass(
    parsed: ParsedProject,
    cache: TranslationCache,
    *,
    ai_client: AIClient,
    job_id: str,
    source_lang: str = "en",
    style_profile: GameStyleProfile | None = None,
    extra_forbidden_words: Sequence[str | Mapping[str, Any]] = (),
    config: AutoRepairConfig | None = None,
    cancel_event: asyncio.Event | None = None,
    force_no_lingua: bool = False,
) -> AutoRepairSummary:
    """Run best-effort single-unit stateless auto-repair on MT units with RED QA flags."""
    cfg = config or AutoRepairConfig()
    if not cfg.enabled:
        return AutoRepairSummary(enabled=False, aborted_reason="disabled")

    started = time.monotonic()
    eligible = 0
    budget = 0
    attempted = 0
    accepted = 0
    rejected = 0
    failed = 0
    skipped = 0
    aborted_reason = ""
    consecutive_transient = 0

    def _build_summary() -> AutoRepairSummary:
        return AutoRepairSummary(
            enabled=True,
            eligible=eligible,
            budget=budget,
            attempted=attempted,
            accepted=accepted,
            rejected=rejected,
            failed=failed,
            skipped=skipped,
            aborted_reason=aborted_reason,
            elapsed_seconds=round(max(0.0, time.monotonic() - started), 3),
        )

    orig_breaker = ai_client.circuit_breaker
    local_breaker: CircuitBreaker | None = None
    if (
        ai_client._key_pool is None
        and orig_breaker.failure_threshold < cfg.consecutive_transient_limit
    ):
        local_breaker = CircuitBreaker(
            failure_threshold=cfg.consecutive_transient_limit,
            cooldown_seconds=orig_breaker.cooldown_seconds,
            jitter_ratio=orig_breaker.jitter_ratio,
        )
        ai_client.circuit_breaker = local_breaker

    try:
        winner_tiers: dict[str, str] = {}
        resolved_tr, _ = await asyncio.to_thread(
            resolve_cached_translations,
            parsed,
            cache,
            job_id=job_id,
            source_lang=source_lang,
            out_winner_tiers=winner_tiers,
        )
        if not resolved_tr:
            return _build_summary()

        qa_report = await asyncio.to_thread(
            run_qa,
            parsed,
            resolved_tr,
            style_profile=style_profile,
            force_no_lingua=force_no_lingua,
            extra_forbidden_words=extra_forbidden_words,
            source_lang=source_lang,
        )
        translatable_count = sum(
            1 for u in parsed.units if not u.protected_logic and not u.unsupported
        )
        budget = compute_repair_budget(
            translatable_count,
            ratio=cfg.budget_ratio,
            cap=cfg.budget_cap,
        )
        candidates = await asyncio.to_thread(
            select_repair_candidates,
            parsed,
            cache,
            job_id=job_id,
            source_lang=source_lang,
            qa_report=qa_report,
            winner_tiers=winner_tiers,
            config=cfg,
        )
        eligible = len(candidates)
        if not candidates:
            summary = _build_summary()
            _emit_telemetry_log(summary, job_id=job_id, source_lang=source_lang)
            return summary

        enable_mz_slug = getattr(parsed.profile, "engine", "mv") != "mv"
        custom_tags = parsed.profile.plugins.custom_text_macros
        post_editor = PostEditor(source_lang=source_lang)
        provider_name = ai_client.config.provider
        model_id = ai_client.config.model_id
        timeout_val = (
            cfg.ollama_timeout_seconds if provider_name == "ollama" else cfg.timeout_seconds
        )
        eff_max_tokens = min(512, max(1, cfg.max_tokens))

        for cand in candidates:
            if cancel_event is not None and cancel_event.is_set():
                aborted_reason = "cancelled"
                break

            attempted += 1
            attempts_now = cand.previous_attempts + 1
            try:
                res = await ai_client.complete(
                    system_prompt=_REPAIR_SYSTEM_PROMPT,
                    user_prompt=_build_repair_user_prompt(cand, source_lang=source_lang),
                    stage="repair",
                    temperature_override=cfg.temperature,
                    max_retries_override=0,
                    max_tokens=eff_max_tokens,
                    timeout_override=timeout_val,
                )
            except asyncio.CancelledError:
                aborted_reason = "cancelled"
                break
            except CircuitBreakerOpenError as exc:
                failed += 1
                aborted_reason = "transient_breaker_open"
                await asyncio.to_thread(
                    cache.upsert_unit_repairs,
                    [
                        UnitRepairRecord(
                            job_id=job_id,
                            unit_id=cand.unit.unit_id,
                            source_lang=source_lang,
                            source_hash=cand.source_hash,
                            status="failed",
                            origin_tier="mt",
                            original_text=cand.original_text,
                            qa_flags_before=cand.flags_before,
                            provider=provider_name,
                            model=model_id,
                            prompt_version=cfg.prompt_version,
                            attempts=attempts_now,
                            last_error=str(exc)[:300],
                        )
                    ],
                )
                break
            except TranslationBackendError as exc:
                failed += 1
                status_code = exc.status_code
                await asyncio.to_thread(
                    cache.upsert_unit_repairs,
                    [
                        UnitRepairRecord(
                            job_id=job_id,
                            unit_id=cand.unit.unit_id,
                            source_lang=source_lang,
                            source_hash=cand.source_hash,
                            status="failed",
                            origin_tier="mt",
                            original_text=cand.original_text,
                            qa_flags_before=cand.flags_before,
                            provider=provider_name,
                            model=model_id,
                            prompt_version=cfg.prompt_version,
                            attempts=attempts_now,
                            last_error=str(exc)[:300],
                        )
                    ],
                )
                # Fast-fail non-429 HTTP 4xx errors immediately without burning remaining budget.
                if status_code is not None and 400 <= status_code < 500 and status_code != 429:
                    aborted_reason = f"http_{status_code}"
                    break
                consecutive_transient += 1
                if consecutive_transient >= cfg.consecutive_transient_limit:
                    aborted_reason = "transient_breaker_open"
                    break
                continue
            except Exception as exc:  # noqa: BLE001
                failed += 1
                await asyncio.to_thread(
                    cache.upsert_unit_repairs,
                    [
                        UnitRepairRecord(
                            job_id=job_id,
                            unit_id=cand.unit.unit_id,
                            source_lang=source_lang,
                            source_hash=cand.source_hash,
                            status="failed",
                            origin_tier="mt",
                            original_text=cand.original_text,
                            qa_flags_before=cand.flags_before,
                            provider=provider_name,
                            model=model_id,
                            prompt_version=cfg.prompt_version,
                            attempts=attempts_now,
                            last_error=str(exc)[:300],
                        )
                    ],
                )
                consecutive_transient += 1
                if consecutive_transient >= cfg.consecutive_transient_limit:
                    aborted_reason = "transient_breaker_open"
                    break
                continue

            consecutive_transient = 0
            raw_reply = (res.text or "").strip()
            if res.refused or _looks_like_refusal_or_meta_talk(
                raw_reply, source_text=cand.unit.source_text
            ):
                rejected += 1
                await asyncio.to_thread(
                    cache.upsert_unit_repairs,
                    [
                        UnitRepairRecord(
                            job_id=job_id,
                            unit_id=cand.unit.unit_id,
                            source_lang=source_lang,
                            source_hash=cand.source_hash,
                            status="rejected",
                            origin_tier="mt",
                            original_text=cand.original_text,
                            qa_flags_before=cand.flags_before,
                            qa_flags_after=cand.flags_before,
                            provider=provider_name,
                            model=model_id,
                            prompt_version=cfg.prompt_version,
                            attempts=attempts_now,
                            last_error="refusal_or_meta_talk",
                        )
                    ],
                )
                continue

            repaired_text = post_editor.postedit(
                raw_reply,
                bucket=cand.unit.bucket,
                speaker=cand.unit.speaker,
                protected_terms=parsed.profile.database.protected_terms,
                source_text=cand.unit.source_text,
                style_profile=style_profile,
                source_lang=source_lang,
                custom_tags=custom_tags,
                enable_mz_slug_macros=enable_mz_slug,
            )
            validation = validate_translation(
                cand.unit.source_text,
                repaired_text,
                bucket=cand.unit.bucket,
                source_lang=source_lang,
                custom_tags=custom_tags,
                enable_mz_slug_macros=enable_mz_slug,
            )
            qa_after = check_unit_qa(
                cand.unit,
                repaired_text,
                style_profile=style_profile,
                protected_terms=parsed.profile.database.protected_terms,
                force_no_lingua=force_no_lingua,
                extra_forbidden_words=extra_forbidden_words,
                source_lang=source_lang,
                custom_tags=custom_tags,
                enable_mz_slug_macros=enable_mz_slug,
            )
            flags_after = tuple(dict.fromkeys(iss.code for iss in qa_after))
            is_ok, gate_reason = evaluate_monotonic_gate(
                cand.unit.source_text,
                cand.original_text,
                repaired_text,
                flags_before=cand.flags_before,
                flags_after=flags_after,
                validation=validation,
                refused=False,
                max_yellow_increase=cfg.max_yellow_increase,
            )
            if is_ok:
                accepted += 1
                rec_status: UnitRepairStatus = "accepted"
                last_err: str | None = None
            else:
                rejected += 1
                rec_status = "rejected"
                last_err = gate_reason

            await asyncio.to_thread(
                cache.upsert_unit_repairs,
                [
                    UnitRepairRecord(
                        job_id=job_id,
                        unit_id=cand.unit.unit_id,
                        source_lang=source_lang,
                        source_hash=cand.source_hash,
                        status=rec_status,
                        origin_tier="mt",
                        original_text=cand.original_text,
                        repaired_text=repaired_text if is_ok else None,
                        qa_flags_before=cand.flags_before,
                        qa_flags_after=flags_after,
                        provider=provider_name,
                        model=model_id,
                        prompt_version=cfg.prompt_version,
                        attempts=attempts_now,
                        last_error=last_err,
                    )
                ],
            )
    except asyncio.CancelledError:
        aborted_reason = "cancelled"
    except Exception as exc:  # noqa: BLE001
        aborted_reason = f"unexpected_error:{type(exc).__name__}"
        _LOGGER.warning("Auto-repair pass aborted non-fatally: %s", exc)
    finally:
        if local_breaker is not None:
            ai_client.circuit_breaker = orig_breaker

    summary = _build_summary()
    _emit_telemetry_log(summary, job_id=job_id, source_lang=source_lang)
    return summary
