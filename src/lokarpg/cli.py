"""End-to-end CLI entrypoint `mv-id` for scan, translate, export, import-xlsx, and delta."""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import logging
import os
import secrets
import sys
import tempfile
import uuid
import webbrowser
from collections.abc import Sequence
from pathlib import Path
from typing import Any, get_args

import httpx
from pydantic import SecretStr

from lokarpg import __version__
from lokarpg.core.builder import (
    OutputBuildError,
    apply_delta_patch,
    build_coverage_report,
    build_patch_zip,
    export_delta_patch,
    export_mtool_json,
    export_review_xlsx,
    import_mtool_json,
    import_review_xlsx,
    resolve_cached_translations,
)
from lokarpg.core.cache import TranslationCache
from lokarpg.core.custom_rules import (
    compute_free_rules_hash,
    load_custom_glossary,
    load_custom_qa_rules,
    merge_custom_glossary,
)
from lokarpg.core.layout import apply_layout
from lokarpg.core.models import (
    AIProviderKind,
    BillingTier,
    CacheSecurityError,
    EncryptedOrCorruptDataError,
    GameStyleProfile,
    JobUnitStatus,
    NotMVProjectError,
    SystemTranslationReport,
    TranslatedItemResult,
    TranslationItem,
    TranslationMode,
    UnitProgressRecord,
)
from lokarpg.core.qa import run_qa
from lokarpg.core.shield import is_common_english_term, normalize_for_translation
from lokarpg.engines.rm_json.inspector import inspect_project
from lokarpg.engines.rm_json.parser import (
    extract_project,
    resolve_system_command_protection,
    translate_system_json,
)
from lokarpg.l10n.en_id.postedit import (
    PostEditor,
    RegisterKind,
    build_free_style_guide_hash,
    derive_free_register,
)
from lokarpg.translators.ai_client import (
    DEFAULT_MODEL_BY_PROVIDER,
    ENV_KEY_BY_PROVIDER,
    AIProviderConfig,
    AIRefusalError,
    UnsupportedModelStageError,
    build_token_bucket_pacer,
    estimate_translation_cost,
    recommended_batch_sizing,
    sanitize_error_text,
)
from lokarpg.translators.ai_translator import (
    AITranslator,
    classify_hybrid_route,
    translation_items_from_parsed,
)
from lokarpg.translators.base import PauseableBackendError, TranslationBackendError
from lokarpg.translators.free_google import FreeGoogleTranslator
from lokarpg.translators.profiler import AIProfilerError, GameStyleProfiler
from lokarpg.web.security import (
    DEFAULT_WEB_HOST,
    DEFAULT_WEB_PORT,
    CredentialStore,
    SecretRedactingFilter,
    find_available_port,
)
from lokarpg.web.server import create_app

_ASCII_BANNER_ART = (
    " _          _         ____  ____   ____ \n"
    "| |    ___ | | ____ _|  _ \\|  _ \\ / ___|\n"
    "| |   / _ \\| |/ / _` | |_) | |_) | |  _ \n"
    "| |__| (_) |   < (_| |  _ <|  __/| |_| |\n"
    "|_____\\___/|_|\\_\\__,_|_| \\_\\_|    \\____|"
)


def build_ascii_banner(version: str | None = None) -> str:
    """Return a pure 7-bit ASCII banner (<= 72 columns) with the active version."""
    ver = version or __version__
    tagline = f"  LokaRPG v{ver} - RPG Maker MV/MZ (EN -> ID) Localizer"
    return f"{_ASCII_BANNER_ART}\n{tagline}\n"


def _has_banner_suppressor(raw_args: Sequence[str]) -> bool:
    return any(tok in ("-q", "--quiet", "--json", "-V", "--version") for tok in raw_args)


def _should_show_banner(
    raw_args: Sequence[str],
    *,
    stream: Any = None,
) -> bool:
    if os.environ.get("LOKARPG_NO_BANNER", "").strip().lower() in ("1", "true", "yes"):
        return False
    target = sys.stdout if stream is None else stream
    try:
        if not target.isatty():
            return False
    except Exception:  # noqa: BLE001
        return False
    return not _has_banner_suppressor(raw_args)


_resolve_cached_translations = resolve_cached_translations


def _resolve_api_key(provider: AIProviderKind) -> SecretStr | None:
    for env_name in ENV_KEY_BY_PROVIDER.get(provider, ()):
        raw = os.environ.get(env_name, "").strip()
        if raw:
            return SecretStr(raw)
    return None


def _default_work_dir(game_dir: Path) -> Path:
    return game_dir.resolve() / ".rpgmv_id"


def _load_style_profile(profile_path: Path | None) -> GameStyleProfile | None:
    if profile_path is not None and profile_path.is_file():
        return GameStyleProfile.load_yaml(profile_path)
    return None


def _cmd_scan(args: argparse.Namespace) -> int:
    profile = inspect_project(Path(args.game_dir))
    parsed = extract_project(profile)
    provider: AIProviderKind = args.provider
    model_id = args.model or DEFAULT_MODEL_BY_PROVIDER[provider]
    items = translation_items_from_parsed(parsed)
    cost = estimate_translation_cost(items, provider=provider, model_id=model_id)

    summary = {
        "engine": profile.engine,
        "engine_display_name": profile.engine_display_name,
        "game_title": profile.game_title,
        "data_dir": str(profile.data_dir),
        "translatable_units": len(items),
        "dialogue_blocks": len(parsed.dialogue_blocks),
        "choice_groups": len(parsed.choice_groups),
        "scroll_blocks": len(parsed.scroll_blocks),
        "untouched_logic_total": parsed.logic_scan.untouched_english_like_total,
        "provider": provider,
        "model_id": model_id,
        "estimated_cost_usd": {"min": cost.min_usd, "max": cost.max_usd},
        "input_tokens": cost.input_tokens,
    }
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(f"[{profile.engine_display_name}] Game: {profile.game_title} ({profile.data_dir})")
        print(
            f"Units: {len(items)} | Dialogues: {len(parsed.dialogue_blocks)} | "
            f"Choices: {len(parsed.choice_groups)} | Scrolls: {len(parsed.scroll_blocks)}"
        )
        print(
            f"Estimated AI cost ({provider}/{model_id}): "
            f"${cost.min_usd:.6f} - ${cost.max_usd:.6f} ({cost.input_tokens} in tokens)"
        )
    return 0


def _is_pauseable_cli_error(exc: BaseException) -> bool:
    if getattr(exc, "fail_fast", False):
        return False
    return isinstance(exc, PauseableBackendError) or (
        isinstance(exc, TranslationBackendError) and exc.status_code == 401
    )


def _sync_cli_partial_progress(
    cache: TranslationCache,
    job_id: str,
    active_items: Sequence[TranslationItem],
    key_for_item: dict[str, str],
) -> tuple[int, int]:
    """Sync any cached translations from `active_items` into `job_unit_progress`."""
    if not active_items or not key_for_item:
        return 0, len(active_items)
    prog_map = cache.get_unit_progress_map(job_id)
    lookup_keys = [key_for_item[it.unit_id] for it in active_items if it.unit_id in key_for_item]
    cached_map = cache.get_translations_batch(lookup_keys) if lookup_keys else {}
    updates: list[UnitProgressRecord] = []
    for it in active_items:
        existing = prog_map.get(it.unit_id)
        if existing is not None and existing.status != "pending":
            continue
        item_key = key_for_item.get(it.unit_id)
        if item_key is None:
            continue
        if normalize_for_translation(it.source_text).skip_translation:
            updates.append(
                UnitProgressRecord(
                    job_id=job_id,
                    unit_id=it.unit_id,
                    file_name=it.file_name,
                    cache_key=item_key,
                    status="skipped",
                    error_detail="skip_translation",
                )
            )
        elif item_key in cached_map:
            updates.append(
                UnitProgressRecord(
                    job_id=job_id,
                    unit_id=it.unit_id,
                    file_name=it.file_name,
                    cache_key=item_key,
                    status="translated",
                    error_detail=None,
                )
            )
    if updates:
        cache.mark_unit_progress(updates)
    all_prog = cache.list_job_progress(job_id)
    done = sum(1 for r in all_prog if r.status in ("translated", "quarantined", "skipped"))
    return done, len(all_prog)


async def _run_translate_async(
    args: argparse.Namespace,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> int:
    custom_glossary_arg = getattr(args, "glossary", None)
    custom_qa_rules_arg = getattr(args, "qa_rules", None)
    custom_glossary = (
        load_custom_glossary(Path(custom_glossary_arg)) if custom_glossary_arg else None
    )
    custom_qa_rules = (
        load_custom_qa_rules(Path(custom_qa_rules_arg)) if custom_qa_rules_arg else None
    )

    game_dir = Path(args.game_dir)
    work_dir = _default_work_dir(game_dir)
    db_path = Path(args.db) if args.db else work_dir / "cache.db"
    profile_path = Path(args.profile) if args.profile else work_dir / "style_profile.yaml"

    project_profile = inspect_project(game_dir)
    parsed = extract_project(project_profile)
    items = translation_items_from_parsed(parsed)
    resume_job_id: str | None = getattr(args, "resume", None)

    valid_providers = set(get_args(AIProviderKind))
    req_billing_tier: Any = getattr(args, "billing_tier", None)
    created_job = False
    with TranslationCache(db_path) as cache:
        eff_base_url: str | None = args.base_url
        if resume_job_id:
            existing_job = cache.get_job(resume_job_id)
            if existing_job is None:
                raise ValueError(f"Unknown job_id: {resume_job_id}")
            if existing_job.status in ("completed", "cancelled"):
                raise ValueError(
                    f"Cannot resume job {resume_job_id} in status {existing_job.status!r}"
                )
            job_id = resume_job_id
            created_job = True
            prev_cfg: dict[str, Any] = {}
            if existing_job.config_json:
                with_cfg = json.loads(existing_job.config_json)
                if isinstance(with_cfg, dict):
                    prev_cfg = with_cfg
            if args.mode is not None:
                mode: TranslationMode = args.mode
            elif existing_job.mode == "free_html":
                mode = "free"
            elif existing_job.mode == "hybrid":
                mode = "hybrid"
            else:
                mode = "ai"

            if args.provider is not None:
                provider: AIProviderKind = args.provider
            elif existing_job.provider in valid_providers:
                provider = existing_job.provider  # type: ignore[assignment]
            else:
                provider = "gemini"

            if args.model is not None:
                req_model: str | None = args.model
            elif (
                (args.provider is not None and args.provider != existing_job.provider)
                or existing_job.mode in ("free", "free_html")
                or not existing_job.model_id
                or existing_job.model_id == "clients5+gtx"
            ):
                req_model = DEFAULT_MODEL_BY_PROVIDER[provider]
            else:
                req_model = existing_job.model_id

            if (
                eff_base_url is None
                and provider in ("ollama", "openai_compat")
                and prev_cfg.get("provider") == provider
                and isinstance(prev_cfg.get("base_url"), str)
            ):
                eff_base_url = prev_cfg["base_url"]

            if req_billing_tier in ("free", "paid"):
                billing_tier: BillingTier = req_billing_tier
            elif prev_cfg.get("billing_tier") in ("free", "paid"):
                billing_tier = prev_cfg["billing_tier"]
            else:
                billing_tier = "free"

            register: RegisterKind | None = args.register
            if register is None:
                prev_reg = (
                    prev_cfg.get("free_register") if mode == "free" else prev_cfg.get("register")
                )
                if prev_reg in ("santai", "netral", "formal"):
                    register = prev_reg
            resumable_ids = {r.unit_id for r in cache.get_resumable_units(job_id)}
            active_items = [it for it in items if it.unit_id in resumable_ids]
        else:
            if args.mode is None:
                raise ValueError("--mode is required unless --resume is provided")
            mode = args.mode
            provider = args.provider or "gemini"
            req_model = args.model
            billing_tier = req_billing_tier if req_billing_tier in ("free", "paid") else "free"
            register = args.register
            job_id = f"job-{uuid.uuid4().hex[:12]}"
            active_items = list(items)

        ai_cfg: AIProviderConfig | None = None
        if mode in ("ai", "hybrid"):
            model_id = req_model or DEFAULT_MODEL_BY_PROVIDER[provider]
            api_key = _resolve_api_key(provider)
            if provider != "ollama" and eff_base_url is None and api_key is None:
                expected = ", ".join(ENV_KEY_BY_PROVIDER.get(provider, ()))
                raise ValueError(
                    f"Missing API key environment variable ({expected}) for provider '{provider}'"
                )
            ai_cfg = AIProviderConfig(
                provider=provider,
                model_id=model_id,
                api_key=api_key,
                base_url=eff_base_url,
                billing_tier=billing_tier,
            )

        key_for_item: dict[str, str] = {}
        try:
            if resume_job_id and not active_items:
                cache.update_job_status(job_id, "completed")
                print(f"Job {job_id} already has 0 pending units (db={db_path})")
                return 0

            if mode == "free":
                free_profile = _load_style_profile(profile_path)
                if custom_glossary:
                    free_profile = merge_custom_glossary(free_profile, custom_glossary)
                free_register: RegisterKind = derive_free_register(register, free_profile)
                free_glossary_hash = compute_free_rules_hash(free_profile, custom_qa_rules)
                free_keep_terms = (
                    tuple(
                        term
                        for term, entry in free_profile.glossary.items()
                        if entry.mode == "keep" and not is_common_english_term(term)
                    )
                    if free_profile
                    else ()
                )
                post_editor = PostEditor(
                    default_register=free_register,
                    extra_replacements=custom_qa_rules.replacements if custom_qa_rules else (),
                )
                async with FreeGoogleTranslator(
                    cache=cache,
                    transport=transport,
                    post_editor=post_editor,
                    glossary_hash=free_glossary_hash,
                    glossary_keep_terms=free_keep_terms,
                    style_profile=free_profile,
                    style_guide_hash=build_free_style_guide_hash(free_register, free_profile),
                ) as free_tr:
                    cfg_meta: dict[str, Any] = {"mode": "free", "register": free_register}
                    key_for_item = {
                        item.unit_id: free_tr._build_key(item, "free_html") for item in active_items
                    }
                    if not resume_job_id:
                        cache.create_job(
                            job_id,
                            project_profile.project_root,
                            mode="free_html",
                            provider=free_tr.provider_name,
                            model_id=free_tr.model_id,
                            config=cfg_meta,
                            total_units=len(items),
                        )
                        created_job = True
                        cache.register_job_units(
                            job_id,
                            [
                                UnitProgressRecord(
                                    job_id=job_id,
                                    unit_id=it.unit_id,
                                    file_name=it.file_name,
                                    cache_key=key_for_item[it.unit_id],
                                    status="pending",
                                )
                                for it in items
                            ],
                        )
                    else:
                        cache.update_job_config(
                            job_id,
                            mode="free_html",
                            provider=free_tr.provider_name,
                            model_id=free_tr.model_id,
                            config=cfg_meta,
                        )
                        cache.update_job_status(job_id, "running")
                    batch_res = await free_tr.translate_batch(active_items)
                    results_by_unit = {r.unit_id: r for r in batch_res.results}
            elif mode == "ai":
                assert ai_cfg is not None
                shared_pacer = build_token_bucket_pacer(ai_cfg)
                style_profile = _load_style_profile(profile_path)
                if style_profile is None:
                    profiler = GameStyleProfiler(ai_cfg, transport=transport, pacer=shared_pacer)
                    style_profile = await profiler.profile_project(parsed)
                    profile_path.parent.mkdir(parents=True, exist_ok=True)
                    style_profile.save_yaml(profile_path)
                if custom_glossary:
                    style_profile = merge_custom_glossary(style_profile, custom_glossary)
                if custom_qa_rules and custom_qa_rules.prompt_avoid_words:
                    merged_avoid = tuple(
                        dict.fromkeys(
                            (*style_profile.prompt_avoid_words, *custom_qa_rules.prompt_avoid_words)
                        )
                    )
                    style_profile = style_profile.model_copy(
                        update={"prompt_avoid_words": merged_avoid}
                    )

                sizing = recommended_batch_sizing(ai_cfg)
                async with AITranslator(
                    ai_cfg,
                    style_profile=style_profile,
                    cache=cache,
                    transport=transport,
                    pacer=shared_pacer,
                    max_batch_items=sizing.max_batch_items,
                    max_batch_tokens=sizing.max_batch_tokens,
                    micro_scene_max_items=sizing.micro_scene_max_items,
                    register=register,
                    custom_qa_rules=custom_qa_rules,
                ) as ai_tr:
                    safe_cfg: dict[str, Any] = ai_cfg.to_safe_config()
                    safe_cfg["mode"] = "ai"
                    safe_cfg["register"] = register or "profile"
                    key_for_item = {it.unit_id: ai_tr._build_key(it) for it in active_items}
                    if not resume_job_id:
                        cache.create_job(
                            job_id,
                            project_profile.project_root,
                            mode="ai_cerdas",
                            provider=ai_cfg.provider,
                            model_id=ai_cfg.model_id,
                            config=safe_cfg,
                            total_units=len(items),
                        )
                        created_job = True
                        cache.register_job_units(
                            job_id,
                            [
                                UnitProgressRecord(
                                    job_id=job_id,
                                    unit_id=it.unit_id,
                                    file_name=it.file_name,
                                    cache_key=key_for_item[it.unit_id],
                                    status="pending",
                                )
                                for it in items
                            ],
                        )
                    else:
                        cache.update_job_config(
                            job_id,
                            mode="ai_cerdas",
                            provider=ai_cfg.provider,
                            model_id=ai_cfg.model_id,
                            config=safe_cfg,
                        )
                        cache.update_job_status(job_id, "running")
                    batch_res = await ai_tr.translate_batch(active_items, context_items=items)
                    results_by_unit = {r.unit_id: r for r in batch_res.results}
            else:
                # Hybrid mode: route non-dialogue / short-phrase / nonverbal to Free, rest to AI.
                assert ai_cfg is not None
                shared_pacer = build_token_bucket_pacer(ai_cfg)
                ai_needed = any(
                    not normalize_for_translation(it.source_text).skip_translation
                    and classify_hybrid_route(it) == "ai"
                    for it in active_items
                )
                style_profile = _load_style_profile(profile_path)
                if style_profile is None and ai_needed:
                    profiler = GameStyleProfiler(ai_cfg, transport=transport, pacer=shared_pacer)
                    style_profile = await profiler.profile_project(parsed)
                    profile_path.parent.mkdir(parents=True, exist_ok=True)
                    style_profile.save_yaml(profile_path)
                if custom_glossary:
                    style_profile = merge_custom_glossary(style_profile, custom_glossary)
                if (
                    style_profile is not None
                    and custom_qa_rules
                    and custom_qa_rules.prompt_avoid_words
                ):
                    merged_avoid = tuple(
                        dict.fromkeys(
                            (*style_profile.prompt_avoid_words, *custom_qa_rules.prompt_avoid_words)
                        )
                    )
                    style_profile = style_profile.model_copy(
                        update={"prompt_avoid_words": merged_avoid}
                    )

                free_register = derive_free_register(register, style_profile)
                hybrid_glossary_hash = compute_free_rules_hash(style_profile, custom_qa_rules)
                hybrid_keep_terms = (
                    tuple(
                        term
                        for term, entry in style_profile.glossary.items()
                        if entry.mode == "keep" and not is_common_english_term(term)
                    )
                    if style_profile
                    else ()
                )
                post_editor = PostEditor(
                    default_register=free_register,
                    extra_replacements=custom_qa_rules.replacements if custom_qa_rules else (),
                )
                sizing = recommended_batch_sizing(ai_cfg)
                async with (
                    FreeGoogleTranslator(
                        cache=cache,
                        transport=transport,
                        post_editor=post_editor,
                        glossary_hash=hybrid_glossary_hash,
                        glossary_keep_terms=hybrid_keep_terms,
                        style_profile=style_profile,
                        style_guide_hash=build_free_style_guide_hash(free_register, style_profile),
                    ) as free_tr,
                    AITranslator(
                        ai_cfg,
                        style_profile=style_profile,
                        cache=cache,
                        transport=transport,
                        pacer=shared_pacer,
                        max_batch_items=sizing.max_batch_items,
                        max_batch_tokens=sizing.max_batch_tokens,
                        micro_scene_max_items=sizing.micro_scene_max_items,
                        register=register,
                        custom_qa_rules=custom_qa_rules,
                    ) as ai_tr,
                ):
                    safe_cfg = ai_cfg.to_safe_config()
                    safe_cfg["mode"] = "hybrid"
                    safe_cfg["register"] = register or "profile"
                    safe_cfg["free_register"] = free_register

                    free_sub: list[TranslationItem] = []
                    ai_sub: list[TranslationItem] = []
                    results_by_unit: dict[str, TranslatedItemResult] = {}
                    for it in active_items:
                        if normalize_for_translation(it.source_text).skip_translation:
                            key_for_item[it.unit_id] = free_tr._build_key(it, "free_html")
                            results_by_unit[it.unit_id] = TranslatedItemResult(
                                unit_id=it.unit_id,
                                source_text=it.source_text,
                                translated_text=it.source_text,
                                origin="draft_mt",
                            )
                        elif classify_hybrid_route(it) == "free":
                            key_for_item[it.unit_id] = free_tr._build_key(it, "free_html")
                            free_sub.append(it)
                        else:
                            key_for_item[it.unit_id] = ai_tr._build_key(it)
                            ai_sub.append(it)

                    if not resume_job_id:
                        cache.create_job(
                            job_id,
                            project_profile.project_root,
                            mode="hybrid",
                            provider=ai_cfg.provider,
                            model_id=ai_cfg.model_id,
                            config=safe_cfg,
                            total_units=len(items),
                        )
                        created_job = True
                        cache.register_job_units(
                            job_id,
                            [
                                UnitProgressRecord(
                                    job_id=job_id,
                                    unit_id=it.unit_id,
                                    file_name=it.file_name,
                                    cache_key=key_for_item[it.unit_id],
                                    status="pending",
                                )
                                for it in items
                            ],
                        )
                    else:
                        cache.update_job_config(
                            job_id,
                            mode="hybrid",
                            provider=ai_cfg.provider,
                            model_id=ai_cfg.model_id,
                            config=safe_cfg,
                        )
                        cache.update_job_status(job_id, "running")

                    quarantined_stat = 0
                    if free_sub:
                        free_res = await free_tr.translate_batch(free_sub)
                        quarantined_stat += free_res.stats.get("quarantined", 0)
                        for r in free_res.results:
                            results_by_unit[r.unit_id] = r
                    if ai_sub:
                        ai_res = await ai_tr.translate_batch(ai_sub, context_items=items)
                        quarantined_stat += ai_res.stats.get("quarantined", 0)
                        for r in ai_res.results:
                            results_by_unit[r.unit_id] = r
                    from lokarpg.core.models import BatchTranslationResult

                    batch_res = BatchTranslationResult(
                        results=tuple(results_by_unit[it.unit_id] for it in active_items),
                        stats={"quarantined": quarantined_stat},
                    )

            progress_updates: list[UnitProgressRecord] = []
            for it in active_items:
                res = results_by_unit[it.unit_id]
                is_noise = normalize_for_translation(it.source_text).skip_translation
                if res.quarantined:
                    status: JobUnitStatus = "quarantined"
                    detail = ",".join(res.qa_flags) if res.qa_flags else "quarantined"
                elif is_noise:
                    status = "skipped"
                    detail = "skip_translation"
                else:
                    status = "translated"
                    detail = None
                progress_updates.append(
                    UnitProgressRecord(
                        job_id=job_id,
                        unit_id=it.unit_id,
                        file_name=it.file_name,
                        cache_key=key_for_item[it.unit_id],
                        status=status,
                        error_detail=detail,
                    )
                )
            cache.mark_unit_progress(progress_updates)

            all_progress = cache.list_job_progress(job_id)
            total_quarantined = sum(1 for r in all_progress if r.status == "quarantined")
            total_translated = sum(1 for r in all_progress if r.status == "translated")
            total_non_skipped = total_quarantined + total_translated
            if total_non_skipped > 0 and total_translated == 0:
                cache.update_job_status(job_id, "failed")
                print(
                    f"Error: All {total_non_skipped} translatable units quarantined (db={db_path})",
                    file=sys.stderr,
                )
                return 1
            cache.update_job_status(job_id, "completed")
        except (PauseableBackendError, TranslationBackendError) as exc:
            if not _is_pauseable_cli_error(exc):
                if created_job:
                    cache.update_job_status(job_id, "failed")
                raise
            if not created_job and ai_cfg is not None:
                pause_cfg: dict[str, Any] = ai_cfg.to_safe_config()
                pause_cfg["mode"] = mode
                pause_cfg["register"] = register or "profile"
                if mode == "hybrid":
                    pause_cfg["free_register"] = register or "santai"
                cache.create_job(
                    job_id,
                    project_profile.project_root,
                    mode="hybrid" if mode == "hybrid" else "ai_cerdas",
                    provider=ai_cfg.provider,
                    model_id=ai_cfg.model_id,
                    config=pause_cfg,
                    status="paused",
                    total_units=len(items),
                )
                created_job = True
                cache.register_job_units(
                    job_id,
                    [
                        UnitProgressRecord(
                            job_id=job_id,
                            unit_id=it.unit_id,
                            file_name=it.file_name,
                            cache_key=f"pending:{it.unit_id}",
                            status="pending",
                        )
                        for it in items
                    ],
                )
            done_count, total_count = _sync_cli_partial_progress(
                cache, job_id, active_items, key_for_item
            )
            cache.update_job_status(job_id, "paused")
            print(
                f"Paused job {job_id} ({done_count}/{total_count} units cached): "
                f"{sanitize_error_text(str(exc))}\n"
                f'Resume with: lokarpg translate "{game_dir}" --resume {job_id} '
                f"(or switch with --mode free --resume {job_id})",
                file=sys.stderr,
            )
            return 1
        except BaseException:
            if created_job:
                cache.update_job_status(job_id, "failed")
            raise

    translated_ok = sum(1 for r in batch_res.results if not r.quarantined)
    print(
        f"Translated {translated_ok}/{len(active_items)} units "
        f"(quarantined={batch_res.stats.get('quarantined', 0)}, db={db_path})"
    )
    return 0


def _cmd_export(args: argparse.Namespace) -> int:
    custom_qa_rules_arg = getattr(args, "qa_rules", None)
    custom_qa_rules = (
        load_custom_qa_rules(Path(custom_qa_rules_arg)) if custom_qa_rules_arg else None
    )
    game_dir = Path(args.game_dir)
    work_dir = _default_work_dir(game_dir)
    db_path = Path(args.db) if args.db else work_dir / "cache.db"
    profile_path = Path(args.profile) if args.profile else work_dir / "style_profile.yaml"

    project_profile = inspect_project(game_dir)
    parsed = extract_project(project_profile)
    style_profile = _load_style_profile(profile_path)

    with TranslationCache(db_path) as cache:
        raw_translations, quarantined_items = _resolve_cached_translations(parsed, cache)

    font_override = Path(args.font) if args.font else None
    force_fallback = bool(args.force_fallback_font)
    plan = apply_layout(
        parsed,
        raw_translations,
        font_path_override=font_override,
        force_fallback_font=force_fallback,
    )
    qa_report = run_qa(
        parsed,
        plan.translations,
        style_profile=style_profile,
        extra_forbidden_words=custom_qa_rules.qa_forbidden_words if custom_qa_rules else (),
    )
    quarantined_ids = {q.unit_id for q in quarantined_items}

    any_explicit = any((args.zip, args.delta, args.xlsx, args.report, args.mtool))
    zip_out = (
        Path(args.zip) if args.zip else (work_dir / "patch-id.zip" if not any_explicit else None)
    )
    report_out = (
        Path(args.report)
        if args.report
        else (work_dir / "coverage_report.json" if not any_explicit else None)
    )

    sys_report: SystemTranslationReport | None = None
    if zip_out is not None:
        _, manifest = build_patch_zip(
            parsed,
            raw_translations,
            zip_out,
            layout_plan=plan,
            font_path_override=font_override,
            force_fallback_font=force_fallback,
        )
        sys_data = manifest.get("system_report")
        if isinstance(sys_data, dict):
            sys_report = SystemTranslationReport.model_validate(sys_data)
        rel_prefix = manifest.get("data_prefix", "data")
        print(
            f"Wrote patch ZIP ({project_profile.engine_display_name}): {zip_out} "
            f"(ekstrak ke folder utama game untuk menimpa {rel_prefix}/)"
        )

    if args.delta:
        delta_path = Path(args.delta)
        export_delta_patch(parsed, raw_translations, delta_path)
        print(f"Wrote delta patch: {delta_path}")

    if args.xlsx:
        xlsx_path = Path(args.xlsx)
        export_review_xlsx(
            parsed,
            raw_translations,
            xlsx_path,
            qa_report=qa_report,
            quarantined_unit_ids=quarantined_ids,
            quarantined_items=quarantined_items,
            collapsed=bool(getattr(args, "collapsed_review", False)),
        )
        print(f"Wrote review XLSX: {xlsx_path}")

    if args.mtool:
        mtool_path = Path(args.mtool)
        export_mtool_json(parsed, raw_translations, mtool_path)
        print(f"Wrote MTool JSON: {mtool_path}")

    if report_out is not None:
        if sys_report is None:
            sys_path = project_profile.data_dir / "System.json"
            protected_commands, skip_all_commands = resolve_system_command_protection(
                project_profile,
                sys_path,
            )
            with tempfile.TemporaryDirectory() as tmp_dir_str:
                sys_report = translate_system_json(
                    sys_path,
                    output_path=Path(tmp_dir_str) / "System.json",
                    protected_commands=protected_commands,
                    skip_all_commands=skip_all_commands,
                )
        cov = build_coverage_report(
            parsed,
            plan.translations,
            qa_report=qa_report,
            quarantined_items=quarantined_items,
            system_report=sys_report,
            layout_report=plan.report,
        )
        report_out.parent.mkdir(parents=True, exist_ok=True)
        report_out.write_text(
            json.dumps(cov.model_dump(mode="json"), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(f"Wrote coverage report: {report_out}")

    return 0


def _cmd_import_xlsx(args: argparse.Namespace) -> int:
    game_dir = Path(args.game_dir)
    work_dir = _default_work_dir(game_dir)
    db_path = Path(args.db) if args.db else work_dir / "cache.db"
    profile = inspect_project(game_dir)
    parsed = extract_project(profile)
    with TranslationCache(db_path) as cache:
        count = import_review_xlsx(
            Path(args.xlsx_path),
            cache,
            parsed=parsed,
            allow_overwrite_human=True,
        )
    print(f"Imported {count} human-edited translation rows into {db_path}")
    return 0


def _cmd_import_mtool(args: argparse.Namespace) -> int:
    game_dir = Path(args.game_dir)
    work_dir = _default_work_dir(game_dir)
    db_path = Path(args.db) if args.db else work_dir / "cache.db"
    profile = inspect_project(game_dir)
    parsed = extract_project(profile)
    with TranslationCache(db_path) as cache:
        mapped = import_mtool_json(
            Path(args.mtool_path),
            parsed,
            cache=cache,
            allow_overwrite_human=True,
        )
    print(f"Imported {len(mapped)} MTool entries into {db_path}")
    return 0


def _cmd_apply_delta(args: argparse.Namespace) -> int:
    out_zip, _, matched = apply_delta_patch(
        Path(args.game_dir),
        Path(args.delta_path),
        Path(args.out),
        font_path_override=Path(args.font) if args.font else None,
        force_fallback_font=bool(args.force_fallback_font),
    )
    print(f"Applied {matched} delta entries -> {out_zip}")
    return 0


def _cmd_web(
    args: argparse.Namespace,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> int:
    import uvicorn
    import uvicorn.config

    host = str(args.host or DEFAULT_WEB_HOST).strip()
    if host not in ("127.0.0.1", "localhost"):
        raise ValueError(f"Refusing non-loopback host bind {host!r}; use 127.0.0.1 or localhost")

    req_port = int(args.port)
    if not (0 <= req_port <= 65535):
        raise ValueError(f"Port must be between 0 and 65535, got {req_port}")

    chosen_port = find_available_port(host, preferred=req_port)
    session_token = secrets.token_urlsafe(32)
    store = CredentialStore()
    redactor = SecretRedactingFilter(
        secret_getter=lambda: [session_token, *store.iter_active_secrets()]
    )

    root_logger = logging.getLogger()
    root_logger.filters = [
        f for f in root_logger.filters if not isinstance(f, SecretRedactingFilter)
    ]
    root_logger.addFilter(redactor)
    for handler in root_logger.handlers:
        handler.filters = [f for f in handler.filters if not isinstance(f, SecretRedactingFilter)]
        handler.addFilter(redactor)

    log_cfg = copy.deepcopy(uvicorn.config.LOGGING_CONFIG)
    log_cfg.setdefault("filters", {})["secret_redactor"] = {"()": lambda: redactor}
    for handler_cfg in log_cfg.get("handlers", {}).values():
        filters = list(handler_cfg.get("filters", []))
        filters.append("secret_redactor")
        handler_cfg["filters"] = filters

    app = create_app(
        port=chosen_port,
        session_token=session_token,
        credential_store=store,
        transport=transport,
    )
    url = f"http://{host}:{chosen_port}"
    print(f"Starting local server on {url}")
    if not args.no_browser:
        webbrowser.open(url)
    uvicorn.run(app, host=host, port=chosen_port, log_config=log_cfg)
    return 0


_PROVIDER_CHOICES = (
    "gemini",
    "deepseek",
    "groq",
    "openrouter",
    "openai_compat",
    "mistral",
    "ollama",
)


def build_parser() -> argparse.ArgumentParser:
    """Create the `mv-id` CLI parser with scan, translate, export, import, and delta."""
    common_flags = argparse.ArgumentParser(add_help=False)
    common_flags.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="Suppress decorative CLI banner output",
    )
    parser = argparse.ArgumentParser(
        prog="lokarpg",
        description="RPG Maker MV/MZ EN->ID translation pipeline CLI",
        parents=[common_flags],
    )
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"LokaRPG {__version__}",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_scan = sub.add_parser(
        "scan",
        aliases=("inspect",),
        parents=[common_flags],
        help="Inspect MV/MZ project and estimate translation cost",
    )
    p_scan.add_argument("game_dir", help="Path to unpacked RPG Maker MV/MZ project root")
    p_scan.add_argument(
        "--provider",
        choices=_PROVIDER_CHOICES,
        default="gemini",
    )
    p_scan.add_argument("--model", default=None)
    p_scan.add_argument("--json", action="store_true", help="Print scan summary as JSON")

    p_tr = sub.add_parser(
        "translate",
        parents=[common_flags],
        help="Translate extracted units into SQLite cache",
    )
    p_tr.add_argument("game_dir", help="Path to unpacked RPG Maker MV/MZ project root")
    p_tr.add_argument("--mode", choices=("free", "ai", "hybrid"), default=None)
    p_tr.add_argument("--resume", default=None, help="Existing job_id to resume")
    p_tr.add_argument("--register", choices=("santai", "netral", "formal"), default=None)
    p_tr.add_argument(
        "--provider",
        choices=_PROVIDER_CHOICES,
        default=None,
    )
    p_tr.add_argument("--model", default=None)
    p_tr.add_argument(
        "--billing-tier",
        choices=("free", "paid"),
        default=None,
        help="Gemini API billing tier (free=12 RPM, paid=150 RPM)",
    )
    p_tr.add_argument("--base-url", default=None)
    p_tr.add_argument("--db", default=None)
    p_tr.add_argument("--profile", default=None)
    p_tr.add_argument(
        "--glossary",
        default=None,
        help="Path to external custom glossary YAML/JSON file",
    )
    p_tr.add_argument(
        "--qa-rules",
        default=None,
        help="Path to external custom QA/post-edit rules YAML/JSON file",
    )

    p_exp = sub.add_parser(
        "export",
        parents=[common_flags],
        help="Run layout + QA and export patch ZIP/delta/XLSX/report",
    )
    p_exp.add_argument("game_dir", help="Path to unpacked RPG Maker MV/MZ project root")
    p_exp.add_argument("--db", default=None)
    p_exp.add_argument("--profile", default=None)
    p_exp.add_argument(
        "--qa-rules",
        default=None,
        help="Path to external custom QA rules YAML/JSON file",
    )
    p_exp.add_argument("--zip", default=None)
    p_exp.add_argument("--delta", default=None)
    p_exp.add_argument("--xlsx", default=None)
    p_exp.add_argument(
        "--collapsed-review",
        action="store_true",
        help="Collapse identical Review rows in XLSX with occurrence_count and unit_ids",
    )
    p_exp.add_argument("--report", default=None)
    p_exp.add_argument("--mtool", default=None)
    p_exp.add_argument("--font", default=None)
    p_exp.add_argument("--force-fallback-font", action="store_true")

    p_imp = sub.add_parser(
        "import-xlsx",
        parents=[common_flags],
        help="Import human-edited review XLSX into cache",
    )
    p_imp.add_argument("game_dir", help="Path to unpacked RPG Maker MV/MZ project root")
    p_imp.add_argument("xlsx_path", help="Path to edited review .xlsx file")
    p_imp.add_argument("--db", default=None)

    p_mtool = sub.add_parser(
        "import-mtool",
        parents=[common_flags],
        help="Import edited MTool ManualTransFile.json",
    )
    p_mtool.add_argument("game_dir", help="Path to unpacked RPG Maker MV/MZ project root")
    p_mtool.add_argument("mtool_path", help="Path to ManualTransFile.json")
    p_mtool.add_argument("--db", default=None)

    p_delta = sub.add_parser(
        "apply-delta",
        parents=[common_flags],
        help="Apply community delta JSON to build patch ZIP",
    )
    p_delta.add_argument("game_dir", help="Path to unpacked RPG Maker MV/MZ project root")
    p_delta.add_argument("delta_path", help="Path to patch-delta.json")
    p_delta.add_argument("--out", required=True, help="Output patch-id.zip path")
    p_delta.add_argument("--font", default=None)
    p_delta.add_argument("--force-fallback-font", action="store_true")

    p_web = sub.add_parser(
        "web",
        aliases=("serve",),
        parents=[common_flags],
        help="Launch local Web UI backend",
    )
    p_web.add_argument("--host", default=DEFAULT_WEB_HOST)
    p_web.add_argument("--port", type=int, default=DEFAULT_WEB_PORT)
    p_web.add_argument(
        "--no-browser",
        action="store_true",
        help="Do not open browser automatically",
    )

    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> int:
    """CLI entrypoint for `mv-id`."""
    raw_args = list(argv) if argv is not None else sys.argv[1:]
    if _should_show_banner(raw_args):
        print(build_ascii_banner())
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.command == "translate" and args.mode is None and not args.resume:
        parser.error("the following arguments are required: --mode (unless --resume is provided)")

    try:
        if args.command in ("scan", "inspect"):
            return _cmd_scan(args)
        if args.command == "translate":
            return asyncio.run(_run_translate_async(args, transport=transport))
        if args.command == "export":
            return _cmd_export(args)
        if args.command == "import-xlsx":
            return _cmd_import_xlsx(args)
        if args.command == "import-mtool":
            return _cmd_import_mtool(args)
        if args.command == "apply-delta":
            return _cmd_apply_delta(args)
        if args.command in ("web", "serve"):
            return _cmd_web(args, transport=transport)
    except (
        NotMVProjectError,
        EncryptedOrCorruptDataError,
        CacheSecurityError,
        AIProfilerError,
        AIRefusalError,
        UnsupportedModelStageError,
        TranslationBackendError,
        OutputBuildError,
        ValueError,
        TypeError,
        OSError,
    ) as exc:
        print(f"Error: {sanitize_error_text(str(exc))}", file=sys.stderr)
        return 1

    parser.print_help(sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
