"""End-to-end CLI entrypoint `mv-id` for scan, translate, export, import-xlsx, and delta."""

from __future__ import annotations

import argparse
import logging
import os
import re
import sys
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from lokarpg import __version__
from lokarpg.cli_ui import (
    CliConsole,
    CliProgress,
    LokaHelpFormatter,
    format_clock_mmss,
    group_qa_flagged_rows,
    safe_configure_stdio,
)

if TYPE_CHECKING:
    import httpx
    from pydantic import SecretStr

    from lokarpg.core.cache import TranslationCache
    from lokarpg.core.models import AIProviderKind, GameStyleProfile, TranslationItem

_DEFAULT_WEB_HOST = "127.0.0.1"
_DEFAULT_WEB_PORT = 18470
_CLI_FREE_CHUNK_SIZE = 160
_FALLBACK_SECRET_RE = re.compile(
    r"(?:AIza[0-9A-Za-z_\-]{12,}"
    r"|sk-(?:ant-|or-v1-|proj-)?[A-Za-z0-9._\-]{8,}"
    r"|csk-[A-Za-z0-9._\-]{8,}"
    r"|(?:gsk|fw|hf)_[A-Za-z0-9._\-]{8,}"
    r"|tgp_v1_[A-Za-z0-9._\-]{8,}"
    r"|xai-[A-Za-z0-9._\-]{8,}"
    r"|(?:Bearer|ApiKey)\s+[^\s,;\"']{6,})",
    re.IGNORECASE,
)

_ASCII_BANNER_ART = (
    " _          _         ____  ____   ____ \n"
    "| |    ___ | | ____ _|  _ \\|  _ \\ / ___|\n"
    "| |   / _ \\| |/ / _` | |_) | |_) | |  _ \n"
    "| |__| (_) |   < (_| |  _ <|  __/| |_| |\n"
    "|_____\\___/|_|\\_\\__,_|_| \\_\\_|    \\____|"
)


class _MissingApiKeyError(ValueError):
    """Structured error carrying provider name and expected env key names."""

    def __init__(self, provider: str, expected_keys: str) -> None:
        self.provider = provider
        self.expected_keys = expected_keys
        super().__init__(
            f"Kunci API untuk penyedia '{provider}' belum terpasang ({expected_keys})."
        )


def build_cli_header(version: str | None = None, *, ascii_only: bool = False) -> str:
    """Return a clean single-line LokaRPG header safe for 80-column terminals."""
    ver = version or __version__
    sep = "-" if ascii_only else "\u00b7"
    arrow = "->" if ascii_only else "\u2192"
    if not ascii_only:
        enc = getattr(sys.stdout, "encoding", None)
        if isinstance(enc, str) and enc:
            try:
                sep.encode(enc)
            except (UnicodeEncodeError, LookupError):
                sep = "-"
            try:
                arrow.encode(enc)
            except (UnicodeEncodeError, LookupError):
                arrow = "->"
    return f"LokaRPG v{ver} {sep} Penerjemah Game RPG Maker MV & MZ (EN/JP {arrow} ID)"


def build_ascii_banner(version: str | None = None) -> str:
    """Compatibility helper returning a pure 7-bit ASCII banner (<= 72 columns)."""
    ver = version or __version__
    tagline = f"  LokaRPG v{ver} - RPG Maker MV/MZ (EN/JP -> ID) Localizer"
    return f"{_ASCII_BANNER_ART}\n{tagline}\n"


def _has_banner_suppressor(raw_args: Sequence[str]) -> bool:
    return any(tok in ("-q", "--quiet", "--json", "-V", "--version") for tok in raw_args)


def _should_show_banner(
    raw_args: Sequence[str],
    *,
    stream: Any = None,
) -> bool:
    if raw_args and "mcp" in raw_args:
        return False
    if os.environ.get("LOKARPG_NO_BANNER", "").strip().lower() in ("1", "true", "yes"):
        return False
    target = sys.stdout if stream is None else stream
    try:
        if not target.isatty():
            return False
    except Exception:  # noqa: BLE001
        return False
    return not _has_banner_suppressor(raw_args)


def _resolve_cached_translations(*args: Any, **kwargs: Any) -> Any:
    from lokarpg.core.builder import resolve_cached_translations

    return resolve_cached_translations(*args, **kwargs)


_ACTIVE_CLI_SECRETS: set[str] = set()


def _install_cli_secret_redaction_filter() -> None:
    """Attach SecretRedactingFilter idempotently to root logger and handlers for CLI runs."""
    import logging

    from lokarpg.web.security import SecretRedactingFilter

    redactor = SecretRedactingFilter(secret_getter=lambda: list(_ACTIVE_CLI_SECRETS))
    root_logger = logging.getLogger()
    root_logger.filters = [
        f for f in root_logger.filters if not isinstance(f, SecretRedactingFilter)
    ]
    root_logger.addFilter(redactor)
    for handler in root_logger.handlers:
        handler.filters = [f for f in handler.filters if not isinstance(f, SecretRedactingFilter)]
        handler.addFilter(redactor)


def _collect_cli_secrets(*configs: Any) -> tuple[str, ...]:
    out: list[str] = []
    seen: set[str] = set()
    for cfg in configs:
        if cfg is None:
            continue
        keys = cfg.resolved_api_keys() if hasattr(cfg, "resolved_api_keys") else ()
        for item in keys:
            val = item.get_secret_value() if hasattr(item, "get_secret_value") else str(item)
            if val and len(val) >= 4 and val not in seen:
                seen.add(val)
                out.append(val)
    for item in _ACTIVE_CLI_SECRETS:
        if item and len(item) >= 4 and item not in seen:
            seen.add(item)
            out.append(item)
    return tuple(out)


def _sanitize_cli_text(
    text: str,
    *,
    extra_secrets: Sequence[str] | set[str] | None = None,
) -> str:
    combined: list[str] = list(_ACTIVE_CLI_SECRETS)
    if extra_secrets is not None:
        combined.extend(s for s in extra_secrets if s)
    try:
        from lokarpg.translators.ai_client import sanitize_error_text

        return sanitize_error_text(text, extra_secrets=combined or None)
    except Exception:  # noqa: BLE001
        cleaned = text
        for secret in sorted(set(combined), key=len, reverse=True):
            if len(secret) >= 4:
                cleaned = cleaned.replace(secret, "[REDACTED]")
        return _FALLBACK_SECRET_RE.sub("[REDACTED]", cleaned)


def _resolve_api_keys(
    provider: AIProviderKind,
    *,
    store: Any | None = None,
) -> tuple[SecretStr, ...]:
    if store is None:
        from lokarpg.web.security import CredentialStore

        store = CredentialStore()
    return tuple(store.get_keys(provider))


def _resolve_api_key(provider: AIProviderKind) -> SecretStr | None:
    keys = _resolve_api_keys(provider)
    return keys[0] if keys else None


def _default_work_dir(game_dir: Path) -> Path:
    from lokarpg._paths import resolve_game_work_dir

    return resolve_game_work_dir(game_dir, validate=True)


def _assert_safe_cli_workspace_path(
    path: Path,
    game_dir: Path,
    *,
    is_default: bool,
    label: str,
) -> Path:
    if is_default:
        from lokarpg.web.security import assert_safe_workspace_path

        return assert_safe_workspace_path(path, game_dir.resolve(), label=label)
    return path


def _load_style_profile(
    profile_path: Path | None,
    *,
    project_root: Path | None = None,
) -> GameStyleProfile | None:
    if profile_path is not None and (profile_path.is_symlink() or profile_path.is_file()):
        from lokarpg.core.models import GameStyleProfile

        inferred_root = project_root
        if inferred_root is None:
            from lokarpg._paths import infer_workspace_project_root

            inferred_root = infer_workspace_project_root(profile_path)
        if inferred_root is not None:
            from lokarpg.web.security import MAX_RULES_YAML_BYTES, read_bounded_workspace_text

            raw_yaml = read_bounded_workspace_text(
                profile_path if profile_path.is_absolute() else inferred_root / profile_path,
                inferred_root,
                max_bytes=MAX_RULES_YAML_BYTES,
                encoding="utf-8",
                label="style_profile.yaml",
            )
            return GameStyleProfile.from_yaml(raw_yaml)
        return GameStyleProfile.load_yaml(profile_path)
    return None


def _resolve_project_source_lang(
    parsed: Any,
    requested: str | None = "auto",
    *,
    items: Sequence[TranslationItem] | None = None,
) -> str:
    req = str(requested or "auto")
    if req == "auto":
        from lokarpg.core.script_detect import detect_project_source_lang
        from lokarpg.translators.ai_translator import translation_items_from_parsed

        source_items = translation_items_from_parsed(parsed) if items is None else items
        # Prefer story prose buckets so untranslated EN DB stubs do not skew JP auto-detection.
        story_items = [it for it in source_items if it.bucket in ("DIALOGUE", "CHOICE", "SCROLL")]
        probe_items = story_items if story_items else source_items
        return detect_project_source_lang(it.source_text for it in probe_items)[0]
    return req if req in ("en", "ja") else "en"


def _format_source_lang_mismatch_warning(mismatch: Mapping[str, Any]) -> str | None:
    level = str(mismatch.get("level", "ok"))
    if level == "unsupported_script":
        det = str(mismatch.get("detected_lang", "")).upper()
        sel = str(mismatch.get("selected_lang", "en")).upper()
        return (
            f"Peringatan bahasa sumber: skrip dominan '{det}' belum didukung penuh "
            f"(dipakai: {sel})."
        )
    if level == "strong_mismatch":
        sel = str(mismatch.get("selected_lang", "en")).upper()
        suggested = str(mismatch.get("suggested_lang") or mismatch.get("detected_lang", "")).upper()
        return (
            f"Peringatan bahasa sumber: pilihan --source {sel.lower()} tidak cocok "
            f"dengan teks dominan {suggested} (saran: --source {suggested.lower()})."
        )
    return None


def _cmd_scan(args: argparse.Namespace) -> int:
    import json

    from lokarpg.core.script_detect import (
        detect_project_source_lang,
        evaluate_source_lang_mismatch,
    )
    from lokarpg.engines.rm_json.inspector import inspect_project
    from lokarpg.engines.rm_json.parser import extract_project
    from lokarpg.translators.ai_client import DEFAULT_MODEL_BY_PROVIDER, estimate_translation_cost
    from lokarpg.translators.ai_translator import translation_items_from_parsed

    req_source_lang = str(getattr(args, "source", "auto") or "auto")
    profile = inspect_project(Path(args.game_dir), source_lang=req_source_lang)
    parsed = extract_project(profile, source_lang=req_source_lang)
    provider: AIProviderKind = args.provider
    model_id = args.model or DEFAULT_MODEL_BY_PROVIDER[provider]
    items = translation_items_from_parsed(parsed)
    det_lang, det_counts = detect_project_source_lang(it.source_text for it in items)
    scan_source_lang = (
        ("ja" if det_lang == "ja" else "en")
        if req_source_lang == "auto"
        else (req_source_lang if req_source_lang in ("en", "ja") else "en")
    )
    mismatch = evaluate_source_lang_mismatch(scan_source_lang, det_lang, det_counts)
    mismatch_warning = _format_source_lang_mismatch_warning(mismatch)
    cost = estimate_translation_cost(
        items, provider=provider, model_id=model_id, source_lang=scan_source_lang
    )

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
        "source_lang_mismatch": mismatch,
    }
    console = CliConsole(
        no_color=bool(getattr(args, "no_color", False)),
        quiet=bool(getattr(args, "quiet", False)),
        verbose=bool(getattr(args, "verbose", False)),
        no_progress=bool(getattr(args, "no_progress", False)),
    )
    if args.json:
        stdout_enc = (
            (getattr(sys.stdout, "encoding", None) or "").lower().replace("-", "").replace("_", "")
        )
        print(json.dumps(summary, ensure_ascii=(stdout_enc != "utf8"), indent=2))
        if mismatch_warning:
            console.status("warn", mismatch_warning, to_stderr=True)
    else:
        if mismatch_warning:
            console.status("warn", mismatch_warning, to_stderr=True)
        console.rule("Hasil Pindai Game")
        console.kv_grid(
            [
                ("Game", f"{profile.game_title} ({profile.engine_display_name})"),
                ("Folder data", str(profile.data_dir)),
                (
                    "Total teks",
                    (
                        f"{len(items)} ({len(parsed.dialogue_blocks)} dialog, "
                        f"{len(parsed.choice_groups)} pilihan, "
                        f"{len(parsed.scroll_blocks)} teks gulir)"
                    ),
                ),
                (
                    "Skrip aman",
                    f"{parsed.logic_scan.untouched_english_like_total} baris dilindungi",
                ),
                (
                    "Perkiraan AI",
                    (
                        f"${cost.min_usd:.4f} - ${cost.max_usd:.4f} "
                        f"({provider}: {model_id}, {cost.input_tokens} token)"
                    ),
                ),
            ]
        )
        if not console.quiet:
            console.rule("Langkah Berikutnya")
            console.print(f'  Gratis Otomatis : lokarpg translate "{args.game_dir}" --mode free')
            console.print(
                f'  Campuran Pintar : lokarpg translate "{args.game_dir}" '
                f"--mode hybrid --provider {provider}"
            )
    return 0


def _parse_fallback_spec(raw: str) -> tuple[AIProviderKind, str | None]:
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError("Isian penyedia cadangan (--fallback) tidak boleh kosong.")
    if ":" in cleaned:
        prov_part, model_part = cleaned.split(":", 1)
        prov_str = prov_part.strip()
        model_id = model_part.strip() or None
    else:
        prov_str = cleaned
        model_id = None
    if prov_str not in _PROVIDER_CHOICES:
        raise ValueError(f"Penyedia cadangan tidak dikenal: {prov_str!r}")
    return prov_str, model_id  # type: ignore[return-value]


def _is_pauseable_cli_error(exc: BaseException) -> bool:
    from lokarpg.translators.base import PauseableBackendError, TranslationBackendError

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
    *,
    custom_tags: Iterable[str] = (),
    source_lang: str = "en",
    enable_mz_slug_macros: bool = True,
) -> tuple[int, int]:
    """Sync any cached translations from `active_items` into `job_unit_progress`."""
    from lokarpg.core.models import UnitProgressRecord
    from lokarpg.core.shield import normalize_for_translation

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
        if normalize_for_translation(
            it.source_text,
            bucket=it.bucket,
            custom_tags=custom_tags,
            source_lang=source_lang,
            enable_mz_slug_macros=enable_mz_slug_macros,
        ).skip_translation:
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
    import asyncio
    import contextlib
    import signal
    import threading

    cancel_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    saved_sigint: Any = None
    sigint_installed = False
    sigint_count = 0

    if threading.current_thread() is threading.main_thread():
        with contextlib.suppress(ValueError, OSError):
            saved_sigint = signal.getsignal(signal.SIGINT)

            def _on_sigint(_signum: int, _frame: Any) -> None:
                nonlocal sigint_count
                sigint_count += 1
                if sigint_count >= 2:
                    raise KeyboardInterrupt
                if not loop.is_closed():
                    with contextlib.suppress(RuntimeError):
                        loop.call_soon_threadsafe(cancel_event.set)
                else:
                    cancel_event.set()

            signal.signal(signal.SIGINT, _on_sigint)
            sigint_installed = True
    try:
        return await _run_translate_async_impl(
            args,
            transport=transport,
            cancel_event=cancel_event,
        )
    except Exception as exc:
        if _ACTIVE_CLI_SECRETS:
            # Preserve active secrets for main()'s error redactor before clearing global state.
            try:
                exc._lokarpg_active_secrets = tuple(_ACTIVE_CLI_SECRETS)  # type: ignore[attr-defined]
            except (AttributeError, TypeError):
                pass
        raise
    finally:
        if sigint_installed:
            with contextlib.suppress(ValueError, OSError):
                signal.signal(signal.SIGINT, saved_sigint)
        _ACTIVE_CLI_SECRETS.clear()


async def _run_translate_async_impl(
    args: argparse.Namespace,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    cancel_event: Any = None,
) -> int:
    import asyncio
    import contextlib
    import inspect
    import json
    import sqlite3
    import time
    import uuid
    from typing import get_args

    from lokarpg.core.cache import TranslationCache, WorkspaceJobLock
    from lokarpg.core.custom_rules import (
        compute_free_rules_hash,
        load_custom_glossary,
        load_custom_qa_rules,
        merge_custom_glossary,
    )
    from lokarpg.core.models import (
        AIProviderKind,
        BillingTier,
        JobUnitStatus,
        TranslatedItemResult,
        TranslationMode,
        UnitProgressRecord,
        is_active_keep_glossary_term,
        is_exempt_keep_category,
    )
    from lokarpg.core.qa import build_script_leak_exempt_terms
    from lokarpg.core.shield import is_common_english_term, normalize_for_translation
    from lokarpg.engines.rm_json.inspector import inspect_project
    from lokarpg.engines.rm_json.parser import extract_project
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
        KeyPoolState,
        build_token_bucket_pacer,
        provider_requires_api_key,
        recommended_batch_sizing,
        sanitize_error_text,
    )
    from lokarpg.translators.ai_translator import (
        AITranslator,
        classify_hybrid_route,
        translation_items_from_parsed,
    )
    from lokarpg.translators.base import (
        CircuitBreakerOpenError,
        PauseableBackendError,
        TranslationBackendError,
    )
    from lokarpg.translators.free_google import (
        FreeGoogleTranslator,
        fold_unlocked_actors_into_rules_hash,
        seed_free_ja_actor_profile,
    )
    from lokarpg.translators.profiler import GameStyleProfiler

    started_at = time.monotonic()
    console = CliConsole(
        no_color=bool(getattr(args, "no_color", False)),
        quiet=bool(getattr(args, "quiet", False)),
        verbose=bool(getattr(args, "verbose", False)),
        no_progress=bool(getattr(args, "no_progress", False)),
    )
    custom_glossary_arg = getattr(args, "glossary", None)
    custom_qa_rules_arg = getattr(args, "qa_rules", None)
    custom_glossary = (
        load_custom_glossary(Path(custom_glossary_arg)) if custom_glossary_arg else None
    )
    custom_qa_rules = (
        load_custom_qa_rules(Path(custom_qa_rules_arg)) if custom_qa_rules_arg else None
    )
    if getattr(args, "layout_profile", "default") != "default" or bool(
        getattr(args, "save_safe", False)
    ):
        console.status(
            "warn",
            "Catatan: --layout-profile dan --save-safe diabaikan pada perintah 'translate' "
            "(no-op); gunakan flag tersebut saat menjalankan 'lokarpg export'.",
            to_stderr=True,
        )

    game_dir = Path(args.game_dir)
    work_dir = _default_work_dir(game_dir)
    db_path = _assert_safe_cli_workspace_path(
        Path(args.db) if args.db else work_dir / "cache.db",
        game_dir,
        is_default=not bool(args.db),
        label="cache.db",
    )
    for suffix in ("-wal", "-shm", "-journal"):
        _assert_safe_cli_workspace_path(
            Path(f"{db_path}{suffix}"),
            game_dir,
            is_default=not bool(args.db),
            label=f"cache.db{suffix}",
        )
    profile_path = _assert_safe_cli_workspace_path(
        Path(args.profile) if args.profile else work_dir / "style_profile.yaml",
        game_dir,
        is_default=not bool(args.profile),
        label="style_profile.yaml",
    )

    with CliProgress(console) as progress:
        progress.start_stage(1, "Pindai Game")
        req_source_lang = str(getattr(args, "source", "auto") or "auto")
        project_profile = inspect_project(game_dir, source_lang=req_source_lang)
        parsed = extract_project(project_profile, source_lang=req_source_lang)
        items = translation_items_from_parsed(parsed)
        resume_job_id: str | None = getattr(args, "resume", None)

        valid_providers = set(get_args(AIProviderKind))
        req_billing_tier: Any = getattr(args, "billing_tier", None)
        req_temperature: Any = getattr(args, "temperature", None)
        raw_extra_params: Any = getattr(args, "extra_params", None)
        parsed_extra_params: dict[str, Any] | None = None
        if raw_extra_params is not None:
            try:
                loaded_extra = json.loads(raw_extra_params)
            except json.JSONDecodeError as exc:
                raise ValueError(f"--extra-params harus berupa JSON valid: {exc.msg}") from exc
            if not isinstance(loaded_extra, dict):
                raise ValueError(
                    "--extra-params harus berupa objek JSON (contoh: '{\"top_p\": 0.9}')."
                )
            parsed_extra_params = loaded_extra

        created_job = False
        eff_jp_entity_mode: str = str(getattr(args, "jp_entity_mode", "default") or "default")
        eff_auto_repair: bool = not bool(getattr(args, "no_auto_repair", False))
        jp_entity_explicit = bool(getattr(args, "_jp_entity_mode_explicit", False))
        no_auto_repair_flag = bool(getattr(args, "no_auto_repair", False))
        with (
            WorkspaceJobLock(
                project_profile.project_root,
                source="cli",
                work_dir=work_dir,
            ),
            TranslationCache(db_path) as cache,
        ):
            cache.recover_stale_running_jobs()
            eff_base_url: str | None = args.base_url
            eff_temperature: float | None = (
                float(req_temperature) if req_temperature is not None else None
            )
            eff_extra_params: dict[str, Any] = (
                dict(parsed_extra_params) if parsed_extra_params is not None else {}
            )
            prev_cfg: dict[str, Any] = {}
            resume_missing_units = False
            if resume_job_id:
                existing_job = cache.get_job(resume_job_id)
                if existing_job is None:
                    raise ValueError(f"ID tugas tidak ditemukan: {resume_job_id}")
                if existing_job.status in ("completed", "cancelled"):
                    raise ValueError(
                        f"Tugas {resume_job_id} tidak bisa dilanjutkan karena berstatus "
                        f"{existing_job.status!r}"
                    )
                job_id = resume_job_id
                created_job = True
                resume_missing_units = (
                    existing_job.total_units > 0 and len(cache.list_job_progress(job_id)) == 0
                )
                if existing_job.config_json:
                    with_cfg = json.loads(existing_job.config_json)
                    if isinstance(with_cfg, dict):
                        prev_cfg = with_cfg
                if args.mode is not None:
                    mode: TranslationMode = args.mode
                elif existing_job.mode in ("free_html", "free_plain"):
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
                    or existing_job.mode in ("free", "free_html", "free_plain")
                    or not existing_job.model_id
                    or existing_job.model_id in ("clients5+gtx", "chrome-translator-api")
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

                if (
                    eff_temperature is None
                    and isinstance(prev_cfg.get("temperature"), (int, float))
                    and not isinstance(prev_cfg.get("temperature"), bool)
                ):
                    eff_temperature = float(prev_cfg["temperature"])

                if parsed_extra_params is None and isinstance(prev_cfg.get("extra_params"), dict):
                    eff_extra_params = dict(prev_cfg["extra_params"])

                if not jp_entity_explicit and prev_cfg.get("jp_entity_mode") in (
                    "default",
                    "prereplace",
                ):
                    eff_jp_entity_mode = str(prev_cfg["jp_entity_mode"])

                if not no_auto_repair_flag and isinstance(prev_cfg.get("auto_repair"), bool):
                    eff_auto_repair = bool(prev_cfg["auto_repair"])

                register: RegisterKind | None = args.register
                if register is None:
                    prev_reg = (
                        prev_cfg.get("register") or prev_cfg.get("free_register")
                        if mode == "free"
                        else prev_cfg.get("register")
                    )
                    if prev_reg in ("santai", "netral", "formal"):
                        register = prev_reg
            else:
                if args.mode is None:
                    raise ValueError(
                        "Pilih cara terjemah dengan '--mode' (atau gunakan '--resume <job_id>')."
                    )
                mode = args.mode
                provider = args.provider or "gemini"
                req_model = args.model
                billing_tier = req_billing_tier if req_billing_tier in ("free", "paid") else "free"
                register = args.register
                job_id = f"job-{uuid.uuid4().hex[:12]}"

            from lokarpg.core.script_detect import (
                detect_project_source_lang,
                evaluate_source_lang_mismatch,
            )

            det_lang, det_counts = detect_project_source_lang(it.source_text for it in items)
            source_explicit = bool(
                getattr(args, "_source_explicit", req_source_lang in ("en", "ja"))
            )
            prev_source_lang = prev_cfg.get("source_lang")
            if source_explicit and req_source_lang in ("en", "ja"):
                resolved_source_lang = req_source_lang
            elif resume_job_id and prev_source_lang in ("en", "ja"):
                resolved_source_lang = str(prev_source_lang)
            elif req_source_lang == "auto":
                resolved_source_lang = "ja" if det_lang == "ja" else "en"
            else:
                resolved_source_lang = req_source_lang if req_source_lang in ("en", "ja") else "en"
            if (
                resume_job_id
                and not source_explicit
                and prev_source_lang in ("en", "ja")
                and resolved_source_lang != req_source_lang
            ):
                parsed = extract_project(project_profile, source_lang=resolved_source_lang)
                items = translation_items_from_parsed(parsed, source_lang=resolved_source_lang)
            elif resolved_source_lang != "en":
                items = translation_items_from_parsed(parsed, source_lang=resolved_source_lang)

            mismatch = evaluate_source_lang_mismatch(resolved_source_lang, det_lang, det_counts)
            mismatch_level = str(mismatch.get("level", "ok"))
            mismatch_warning = _format_source_lang_mismatch_warning(mismatch)
            if mismatch_warning:
                force_source = bool(
                    getattr(args, "yes", False) or getattr(args, "force_source", False)
                )
                try:
                    is_tty = bool(sys.stdin.isatty())
                except Exception:  # noqa: BLE001
                    is_tty = False
                progress.clear_bar()
                console.status("warn", mismatch_warning, to_stderr=True)
                if mismatch_level == "strong_mismatch" and is_tty and not force_source:
                    suggested = str(mismatch.get("suggested_lang") or det_lang).lower()
                    try:
                        reply = input(
                            f"Tetap lanjut dengan --source {resolved_source_lang}? "
                            f"(Saran: --source {suggested}) [y/N]: "
                        )
                    except (EOFError, KeyboardInterrupt):
                        reply = ""
                    if reply.strip().lower() not in ("y", "yes", "ya"):
                        console.status(
                            "info",
                            "Dibatalkan oleh pengguna. Tidak ada perubahan pada proyek.",
                            to_stderr=True,
                        )
                        return 0

            source_lang_flipped = bool(
                resume_job_id
                and prev_source_lang in ("en", "ja")
                and resolved_source_lang != prev_source_lang
            )
            if resume_job_id:
                if source_lang_flipped:
                    existing_ids = {r.unit_id for r in cache.list_job_progress(job_id)}
                    new_ids = {it.unit_id for it in items}
                    pending_keys = {it.unit_id: f"pending:{it.unit_id}" for it in items}
                    if existing_ids != new_ids:
                        rebuilt_mode = (
                            (
                                existing_job.mode
                                if existing_job.mode in ("free_html", "free_plain")
                                else "free_html"
                            )
                            if mode == "free"
                            else ("hybrid" if mode == "hybrid" else "ai_cerdas")
                        )
                        rebuilt_cfg = {
                            **prev_cfg,
                            "source_lang": resolved_source_lang,
                            "jp_entity_mode": eff_jp_entity_mode,
                            "auto_repair": eff_auto_repair,
                        }
                        cache.replace_job_units(
                            job_id,
                            [
                                UnitProgressRecord(
                                    job_id=job_id,
                                    unit_id=it.unit_id,
                                    file_name=it.file_name,
                                    cache_key=pending_keys[it.unit_id],
                                    status="pending",
                                )
                                for it in items
                            ],
                            mode=rebuilt_mode,
                            provider=provider if mode in ("ai", "hybrid") else "",
                            model_id=(
                                req_model or DEFAULT_MODEL_BY_PROVIDER[provider]
                                if mode in ("ai", "hybrid")
                                else ""
                            ),
                            config=rebuilt_cfg,
                        )
                        resume_missing_units = False
                    else:
                        cache.reset_job_progress(job_id, unit_keys=pending_keys)
                if source_lang_flipped or resume_missing_units:
                    if resume_missing_units:
                        # Recover jobs interrupted before initial unit registration completed.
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
                    active_items = list(items)
                else:
                    resumable_rows = cache.get_resumable_units(job_id)
                    if not resumable_rows:
                        q_rows = cache.get_resumable_units(job_id, include_quarantined=True)
                        if q_rows:
                            cache.reset_quarantined_units(job_id)
                            resumable_rows = q_rows
                    resumable_ids = {r.unit_id for r in resumable_rows}
                    active_items = [it for it in items if it.unit_id in resumable_ids]
            else:
                active_items = list(items)
            ai_cfg: AIProviderConfig | None = None
            fallback_cfgs: list[AIProviderConfig] = []
            if mode in ("ai", "hybrid"):
                from lokarpg.web.security import CredentialStore

                cred_store = CredentialStore()
                model_id = req_model or DEFAULT_MODEL_BY_PROVIDER[provider]
                api_keys = _resolve_api_keys(provider, store=cred_store)
                api_key = api_keys[0] if api_keys else None
                if provider_requires_api_key(provider, eff_base_url) and api_key is None:
                    expected = ", ".join(ENV_KEY_BY_PROVIDER.get(provider, ()))
                    raise _MissingApiKeyError(provider, expected)
                eff_temp_value = 0.2 if eff_temperature is None else eff_temperature
                req_batch_api = getattr(args, "batch_api", None)
                if isinstance(req_batch_api, bool):
                    eff_use_batch_api = req_batch_api
                elif resume_job_id and isinstance(prev_cfg.get("use_batch_api"), bool):
                    eff_use_batch_api = bool(prev_cfg["use_batch_api"])
                else:
                    eff_use_batch_api = False
                ai_cfg = AIProviderConfig(
                    provider=provider,
                    model_id=model_id,
                    api_key=api_key,
                    api_keys=api_keys,
                    base_url=eff_base_url,
                    billing_tier=billing_tier,
                    temperature=eff_temp_value,
                    extra_params=eff_extra_params,
                    use_batch_api=eff_use_batch_api,
                )
                from lokarpg.core.models import MAX_FALLBACK_CHAIN

                raw_fallbacks = list(getattr(args, "fallback", ()) or ())
                if len(raw_fallbacks) > MAX_FALLBACK_CHAIN:
                    raise ValueError(
                        f"Maksimal {MAX_FALLBACK_CHAIN} penyedia cadangan (--fallback) "
                        "yang diizinkan."
                    )
                for fb_raw in raw_fallbacks:
                    fb_prov, fb_model = _parse_fallback_spec(fb_raw)
                    fb_keys = _resolve_api_keys(fb_prov, store=cred_store)
                    fb_key = fb_keys[0] if fb_keys else None
                    fb_base_url = eff_base_url if fb_prov == provider else None
                    if provider_requires_api_key(fb_prov, fb_base_url) and fb_key is None:
                        expected = ", ".join(ENV_KEY_BY_PROVIDER.get(fb_prov, ()))
                        raise _MissingApiKeyError(fb_prov, expected)
                    fallback_cfgs.append(
                        AIProviderConfig(
                            provider=fb_prov,
                            model_id=fb_model or DEFAULT_MODEL_BY_PROVIDER[fb_prov],
                            api_key=fb_key,
                            api_keys=fb_keys,
                            base_url=fb_base_url,
                            billing_tier=billing_tier,
                            temperature=eff_temp_value,
                            extra_params=dict(eff_extra_params),
                        )
                    )

            mode_labels = {
                "free": "Gratis Otomatis",
                "hybrid": "Campuran Pintar",
                "ai": "AI Penuh",
            }
            mode_display = mode_labels.get(mode, mode)
            progress.set_total(len(active_items))

            def _on_free_progress(delta: int, fname: str) -> None:
                progress.update(delta=delta, current_file=fname)

            def _on_ai_subbatch_done(count: int, fname: str | None) -> None:
                progress.update(delta=count, current_file=fname or "")

            def _on_ai_cooldown(wait_sec: float, cycle: int, max_cycles: int, reason: str) -> None:
                progress.notify(
                    f"Jeda batas kuota ({reason}), menunggu {wait_sec:.0f} dtk "
                    f"(siklus {cycle}/{max_cycles})...",
                    kind="warn",
                )

            def _invoke_free(free_tr: Any, sub: Sequence[Any]) -> Any:
                if "on_progress" in inspect.signature(free_tr.translate_batch).parameters:
                    return free_tr.translate_batch(sub, on_progress=_on_free_progress)
                return free_tr.translate_batch(sub)

            def _invoke_ai(ai_tr: Any, sub: Sequence[Any]) -> Any:
                sig = inspect.signature(ai_tr.translate_batch).parameters
                kw: dict[str, Any] = {"context_items": items}
                if "on_subbatch_done" in sig:
                    kw["on_subbatch_done"] = _on_ai_subbatch_done
                if "on_cooldown_wait" in sig:
                    kw["on_cooldown_wait"] = _on_ai_cooldown
                return ai_tr.translate_batch(sub, **kw)

            def _mark_chunk_progress(chunk_items: Sequence[Any]) -> None:
                chunk_updates: list[UnitProgressRecord] = []
                for it in chunk_items:
                    res = results_by_unit.get(it.unit_id)
                    if res is None:
                        continue
                    is_noise = normalize_for_translation(
                        it.source_text,
                        bucket=it.bucket,
                        custom_tags=project_profile.plugins.custom_text_macros,
                        enable_mz_slug_macros=(project_profile.engine != "mv"),
                        source_lang=resolved_source_lang,
                    ).skip_translation
                    if res.quarantined:
                        c_status: JobUnitStatus = "quarantined"
                        c_detail = ",".join(res.qa_flags) if res.qa_flags else "quarantined"
                    elif is_noise:
                        c_status = "skipped"
                        c_detail = "skip_translation"
                    else:
                        c_status = "translated"
                        c_detail = None
                    chunk_updates.append(
                        UnitProgressRecord(
                            job_id=job_id,
                            unit_id=it.unit_id,
                            file_name=it.file_name,
                            cache_key=key_for_item[it.unit_id],
                            status=c_status,
                            error_detail=c_detail,
                        )
                    )
                if chunk_updates:
                    cache.mark_unit_progress(chunk_updates)

            def _create_job_with_units(
                *,
                job_mode: str,
                job_provider: str,
                job_model_id: str,
                job_config: dict[str, Any],
                job_status: str = "running",
                unit_keys: dict[str, str] | None = None,
            ) -> None:
                cache.create_job(
                    job_id,
                    project_profile.project_root,
                    mode=job_mode,
                    provider=job_provider,
                    model_id=job_model_id,
                    config=job_config,
                    status=job_status,
                    total_units=len(items),
                )
                try:
                    cache.register_job_units(
                        job_id,
                        [
                            UnitProgressRecord(
                                job_id=job_id,
                                unit_id=it.unit_id,
                                file_name=it.file_name,
                                cache_key=(
                                    unit_keys[it.unit_id]
                                    if unit_keys is not None
                                    else f"pending:{it.unit_id}"
                                ),
                                status="pending",
                            )
                            for it in items
                        ],
                    )
                except BaseException as reg_exc:
                    # Mark partial jobs paused/failed so resume does not skip them.
                    fallback_status = (
                        "paused"
                        if job_status == "paused"
                        or isinstance(reg_exc, (KeyboardInterrupt, asyncio.CancelledError))
                        else "failed"
                    )
                    with contextlib.suppress(sqlite3.Error):
                        cache.update_job_status(job_id, fallback_status)
                    raise

            key_for_item: dict[str, str] = {}
            try:
                if resume_job_id and not active_items:
                    cache.update_job_status(job_id, "completed")
                    console.status(
                        "ok",
                        f"Tugas {job_id} sudah selesai sebelumnya (0 teks tersisa).",
                    )
                    return 0

                if mode == "free":
                    free_profile = (
                        None if source_lang_flipped else _load_style_profile(profile_path)
                    )
                    if custom_glossary:
                        free_profile = merge_custom_glossary(free_profile, custom_glossary)
                    free_unlocked_actors: tuple[str, ...] = ()
                    if resolved_source_lang == "ja":
                        free_profile, free_unlocked_actors = seed_free_ja_actor_profile(
                            free_profile,
                            project_profile.database.terms_by_table.get("Actors", ()),
                            source_lang=resolved_source_lang,
                            game_title=project_profile.game_title,
                        )
                    free_register: RegisterKind = derive_free_register(register, free_profile)
                    free_glossary_hash = fold_unlocked_actors_into_rules_hash(
                        compute_free_rules_hash(free_profile, custom_qa_rules),
                        free_unlocked_actors,
                    )
                    free_keep_terms = (
                        tuple(
                            term
                            for term, entry in free_profile.glossary.items()
                            if is_active_keep_glossary_term(entry, resolved_source_lang)
                            and (
                                is_exempt_keep_category(entry.category)
                                or resolved_source_lang == "ja"
                                or not is_common_english_term(term)
                            )
                        )
                        if free_profile
                        else ()
                    )
                    post_editor = PostEditor(
                        default_register=free_register,
                        extra_replacements=custom_qa_rules.replacements if custom_qa_rules else (),
                        source_lang=resolved_source_lang,
                    )
                    async with FreeGoogleTranslator(
                        cache=cache,
                        transport=transport,
                        post_editor=post_editor,
                        glossary_hash=free_glossary_hash,
                        glossary_keep_terms=free_keep_terms,
                        style_profile=free_profile,
                        style_guide_hash=build_free_style_guide_hash(free_register, free_profile),
                        custom_tags=project_profile.plugins.custom_text_macros,
                        enable_mz_slug_macros=(project_profile.engine != "mv"),
                        source_lang=resolved_source_lang,
                        unlocked_actor_terms=free_unlocked_actors,
                        jp_entity_mode=eff_jp_entity_mode,  # type: ignore[arg-type]
                        cancel_event=cancel_event,
                    ) as free_tr:
                        cfg_meta: dict[str, Any] = {
                            "mode": "free",
                            "register": free_register,
                            "source_lang": resolved_source_lang,
                            "jp_entity_mode": eff_jp_entity_mode,
                            "auto_repair": eff_auto_repair,
                        }
                        key_for_item = {
                            item.unit_id: free_tr._build_key(item, "free_html")
                            for item in active_items
                        }
                        if not resume_job_id:
                            _create_job_with_units(
                                job_mode="free_html",
                                job_provider=free_tr.provider_name,
                                job_model_id=free_tr.model_id,
                                job_config=cfg_meta,
                                unit_keys=key_for_item,
                            )
                            created_job = True
                        else:
                            cache.update_job_config(
                                job_id,
                                mode="free_html",
                                provider=free_tr.provider_name,
                                model_id=free_tr.model_id,
                                config=cfg_meta,
                            )
                            cache.update_job_status(job_id, "running")
                        progress.start_stage(
                            3, "Terjemah", detail=f"{mode_display} - {len(active_items)} teks"
                        )
                        results_by_unit = {}
                        merged_free_stats: dict[str, int] = {}
                        for chunk_start in range(0, len(active_items), _CLI_FREE_CHUNK_SIZE):
                            if cancel_event is not None and cancel_event.is_set():
                                raise asyncio.CancelledError("CLI translate cancelled")
                            free_chunk = active_items[
                                chunk_start : chunk_start + _CLI_FREE_CHUNK_SIZE
                            ]
                            chunk_res = await _invoke_free(free_tr, free_chunk)
                            for r in chunk_res.results:
                                results_by_unit[r.unit_id] = r
                            for stat_k, stat_v in chunk_res.stats.items():
                                merged_free_stats[stat_k] = merged_free_stats.get(stat_k, 0) + int(
                                    stat_v
                                )
                            _mark_chunk_progress(free_chunk)
                        from lokarpg.core.models import BatchTranslationResult

                        batch_res = BatchTranslationResult(
                            results=tuple(
                                results_by_unit[it.unit_id]
                                for it in active_items
                                if it.unit_id in results_by_unit
                            ),
                            stats=merged_free_stats,
                        )
                else:
                    assert ai_cfg is not None
                    cfg_chain = [ai_cfg, *fallback_cfgs]
                    _ACTIVE_CLI_SECRETS.update(_collect_cli_secrets(*cfg_chain))
                    repair_ai_cfg = ai_cfg
                    repair_pacer: Any = None
                    repair_key_pool: Any = None
                    repair_style_profile = None
                    style_profile = (
                        None if source_lang_flipped else _load_style_profile(profile_path)
                    )
                    results_by_unit = {}

                    for chain_idx, active_cfg in enumerate(cfg_chain):
                        has_more = chain_idx + 1 < len(cfg_chain)
                        if not active_items:
                            break
                        shared_pacer = build_token_bucket_pacer(active_cfg)
                        shared_key_pool = (
                            KeyPoolState(
                                active_cfg,
                                on_event=lambda ev: progress.notify(ev, kind="warn"),
                            )
                            if len(active_cfg.resolved_api_keys()) > 1
                            else None
                        )
                        sizing = recommended_batch_sizing(
                            active_cfg,
                            source_lang=resolved_source_lang,
                        )
                        try:
                            if mode == "ai":
                                if style_profile is None:
                                    progress.start_stage(2, "Profil & Glosarium")
                                    profiler = GameStyleProfiler(
                                        active_cfg,
                                        transport=transport,
                                        pacer=shared_pacer,
                                        source_lang=resolved_source_lang,
                                        cancel_event=cancel_event,
                                    )
                                    style_profile = await profiler.profile_project(parsed)
                                    profile_path.parent.mkdir(parents=True, exist_ok=True)
                                    style_profile.save_yaml(profile_path)
                                if custom_glossary:
                                    style_profile = merge_custom_glossary(
                                        style_profile, custom_glossary
                                    )
                                if custom_qa_rules and custom_qa_rules.prompt_avoid_words:
                                    merged_avoid = tuple(
                                        dict.fromkeys(
                                            (
                                                *style_profile.prompt_avoid_words,
                                                *custom_qa_rules.prompt_avoid_words,
                                            )
                                        )
                                    )
                                    style_profile = style_profile.model_copy(
                                        update={"prompt_avoid_words": merged_avoid}
                                    )

                                async with AITranslator(
                                    active_cfg,
                                    style_profile=style_profile,
                                    cache=cache,
                                    transport=transport,
                                    work_dir=work_dir,
                                    job_id=job_id,
                                    pacer=shared_pacer,
                                    key_pool=shared_key_pool,
                                    max_batch_items=sizing.max_batch_items,
                                    max_batch_tokens=sizing.max_batch_tokens,
                                    micro_scene_max_items=sizing.micro_scene_max_items,
                                    register=register,
                                    custom_qa_rules=custom_qa_rules,
                                    raise_on_breaker_exhausted=has_more,
                                    cancel_event=cancel_event,
                                    custom_tags=project_profile.plugins.custom_text_macros,
                                    enable_mz_slug_macros=(project_profile.engine != "mv"),
                                    source_lang=resolved_source_lang,
                                    jp_entity_mode=eff_jp_entity_mode,  # type: ignore[arg-type]
                                    script_leak_exempt_terms=build_script_leak_exempt_terms(
                                        project_profile.database.terms_by_table,
                                        style_profile,
                                        resolved_source_lang,
                                    ),
                                ) as ai_tr:
                                    safe_cfg: dict[str, Any] = active_cfg.to_safe_config()
                                    safe_cfg["mode"] = "ai"
                                    safe_cfg["register"] = register or "profile"
                                    safe_cfg["source_lang"] = resolved_source_lang
                                    safe_cfg["jp_entity_mode"] = eff_jp_entity_mode
                                    safe_cfg["auto_repair"] = eff_auto_repair
                                    for it in active_items:
                                        key_for_item[it.unit_id] = ai_tr._build_key(it)
                                    if not created_job:
                                        _create_job_with_units(
                                            job_mode="ai_cerdas",
                                            job_provider=active_cfg.provider,
                                            job_model_id=active_cfg.model_id,
                                            job_config=safe_cfg,
                                            unit_keys=key_for_item,
                                        )
                                        created_job = True
                                    else:
                                        cache.update_job_config(
                                            job_id,
                                            mode="ai_cerdas",
                                            provider=active_cfg.provider,
                                            model_id=active_cfg.model_id,
                                            config=safe_cfg,
                                        )
                                        cache.update_job_status(job_id, "running")
                                    progress.start_stage(
                                        3,
                                        "Terjemah",
                                        detail=f"{mode_display} ({active_cfg.provider})",
                                    )
                                    batch_res = await _invoke_ai(ai_tr, active_items)
                                    for r in batch_res.results:
                                        results_by_unit[r.unit_id] = r
                            else:
                                ai_needed = any(
                                    not normalize_for_translation(
                                        it.source_text,
                                        bucket=it.bucket,
                                        custom_tags=project_profile.plugins.custom_text_macros,
                                        enable_mz_slug_macros=(project_profile.engine != "mv"),
                                        source_lang=resolved_source_lang,
                                    ).skip_translation
                                    and classify_hybrid_route(it, source_lang=resolved_source_lang)
                                    == "ai"
                                    for it in active_items
                                )
                                if style_profile is None and ai_needed:
                                    progress.start_stage(2, "Profil & Glosarium")
                                    profiler = GameStyleProfiler(
                                        active_cfg,
                                        transport=transport,
                                        pacer=shared_pacer,
                                        source_lang=resolved_source_lang,
                                        cancel_event=cancel_event,
                                    )
                                    style_profile = await profiler.profile_project(parsed)
                                    profile_path.parent.mkdir(parents=True, exist_ok=True)
                                    style_profile.save_yaml(profile_path)
                                if custom_glossary:
                                    style_profile = merge_custom_glossary(
                                        style_profile, custom_glossary
                                    )
                                if (
                                    style_profile is not None
                                    and custom_qa_rules
                                    and custom_qa_rules.prompt_avoid_words
                                ):
                                    merged_avoid = tuple(
                                        dict.fromkeys(
                                            (
                                                *style_profile.prompt_avoid_words,
                                                *custom_qa_rules.prompt_avoid_words,
                                            )
                                        )
                                    )
                                    style_profile = style_profile.model_copy(
                                        update={"prompt_avoid_words": merged_avoid}
                                    )

                                free_register = derive_free_register(register, style_profile)
                                hybrid_free_profile = style_profile
                                hybrid_unlocked_actors: tuple[str, ...] = ()
                                if resolved_source_lang == "ja":
                                    hybrid_free_profile, hybrid_unlocked_actors = (
                                        seed_free_ja_actor_profile(
                                            hybrid_free_profile,
                                            project_profile.database.terms_by_table.get(
                                                "Actors", ()
                                            ),
                                            source_lang=resolved_source_lang,
                                            game_title=project_profile.game_title,
                                        )
                                    )
                                hybrid_glossary_hash = fold_unlocked_actors_into_rules_hash(
                                    compute_free_rules_hash(hybrid_free_profile, custom_qa_rules),
                                    hybrid_unlocked_actors,
                                )
                                hybrid_keep_terms = (
                                    tuple(
                                        term
                                        for term, entry in hybrid_free_profile.glossary.items()
                                        if is_active_keep_glossary_term(entry, resolved_source_lang)
                                        and (
                                            is_exempt_keep_category(entry.category)
                                            or resolved_source_lang == "ja"
                                            or not is_common_english_term(term)
                                        )
                                    )
                                    if hybrid_free_profile
                                    else ()
                                )
                                post_editor = PostEditor(
                                    default_register=free_register,
                                    extra_replacements=(
                                        custom_qa_rules.replacements if custom_qa_rules else ()
                                    ),
                                    source_lang=resolved_source_lang,
                                )
                                async with (
                                    FreeGoogleTranslator(
                                        cache=cache,
                                        transport=transport,
                                        post_editor=post_editor,
                                        glossary_hash=hybrid_glossary_hash,
                                        glossary_keep_terms=hybrid_keep_terms,
                                        style_profile=hybrid_free_profile,
                                        style_guide_hash=build_free_style_guide_hash(
                                            free_register, hybrid_free_profile
                                        ),
                                        custom_tags=project_profile.plugins.custom_text_macros,
                                        enable_mz_slug_macros=(project_profile.engine != "mv"),
                                        source_lang=resolved_source_lang,
                                        unlocked_actor_terms=hybrid_unlocked_actors,
                                        jp_entity_mode=eff_jp_entity_mode,  # type: ignore[arg-type]
                                        cancel_event=cancel_event,
                                    ) as free_tr,
                                    AITranslator(
                                        active_cfg,
                                        style_profile=style_profile,
                                        cache=cache,
                                        transport=transport,
                                        work_dir=work_dir,
                                        job_id=job_id,
                                        pacer=shared_pacer,
                                        key_pool=shared_key_pool,
                                        max_batch_items=sizing.max_batch_items,
                                        max_batch_tokens=sizing.max_batch_tokens,
                                        micro_scene_max_items=sizing.micro_scene_max_items,
                                        register=register,
                                        custom_qa_rules=custom_qa_rules,
                                        raise_on_breaker_exhausted=has_more,
                                        custom_tags=project_profile.plugins.custom_text_macros,
                                        enable_mz_slug_macros=(project_profile.engine != "mv"),
                                        source_lang=resolved_source_lang,
                                        jp_entity_mode=eff_jp_entity_mode,  # type: ignore[arg-type]
                                        script_leak_exempt_terms=build_script_leak_exempt_terms(
                                            project_profile.database.terms_by_table,
                                            style_profile,
                                            resolved_source_lang,
                                        ),
                                        cancel_event=cancel_event,
                                    ) as ai_tr,
                                ):
                                    safe_cfg = active_cfg.to_safe_config()
                                    safe_cfg["mode"] = "hybrid"
                                    safe_cfg["register"] = register or "profile"
                                    safe_cfg["free_register"] = free_register
                                    safe_cfg["source_lang"] = resolved_source_lang
                                    safe_cfg["jp_entity_mode"] = eff_jp_entity_mode
                                    safe_cfg["auto_repair"] = eff_auto_repair

                                    free_sub: list[Any] = []
                                    ai_sub: list[Any] = []
                                    for it in active_items:
                                        if normalize_for_translation(
                                            it.source_text,
                                            bucket=it.bucket,
                                            custom_tags=project_profile.plugins.custom_text_macros,
                                            enable_mz_slug_macros=(project_profile.engine != "mv"),
                                            source_lang=resolved_source_lang,
                                        ).skip_translation:
                                            key_for_item[it.unit_id] = free_tr._build_key(
                                                it, "free_html"
                                            )
                                            results_by_unit[it.unit_id] = TranslatedItemResult(
                                                unit_id=it.unit_id,
                                                source_text=it.source_text,
                                                translated_text=it.source_text,
                                                origin="draft_mt",
                                            )
                                        elif (
                                            classify_hybrid_route(
                                                it, source_lang=resolved_source_lang
                                            )
                                            == "free"
                                        ):
                                            key_for_item[it.unit_id] = free_tr._build_key(
                                                it, "free_html"
                                            )
                                            free_sub.append(it)
                                        else:
                                            key_for_item[it.unit_id] = ai_tr._build_key(it)
                                            ai_sub.append(it)

                                    if not created_job:
                                        _create_job_with_units(
                                            job_mode="hybrid",
                                            job_provider=active_cfg.provider,
                                            job_model_id=active_cfg.model_id,
                                            job_config=safe_cfg,
                                            unit_keys=key_for_item,
                                        )
                                        created_job = True
                                    else:
                                        cache.update_job_config(
                                            job_id,
                                            mode="hybrid",
                                            provider=active_cfg.provider,
                                            model_id=active_cfg.model_id,
                                            config=safe_cfg,
                                        )
                                        cache.update_job_status(job_id, "running")

                                    progress.start_stage(
                                        3,
                                        "Terjemah",
                                        detail=f"{mode_display} ({active_cfg.provider})",
                                    )

                                    async def _run_free_lane(
                                        cur_free: Sequence[Any] = free_sub,
                                        cur_cfg: AIProviderConfig = active_cfg,
                                    ) -> None:
                                        if cancel_event is not None and cancel_event.is_set():
                                            raise asyncio.CancelledError("CLI free lane cancelled")
                                        if not cur_free:
                                            return
                                        for chunk_start in range(
                                            0, len(cur_free), _CLI_FREE_CHUNK_SIZE
                                        ):
                                            if cancel_event is not None and cancel_event.is_set():
                                                raise asyncio.CancelledError(
                                                    "CLI free lane cancelled"
                                                )
                                            free_chunk = cur_free[
                                                chunk_start : chunk_start + _CLI_FREE_CHUNK_SIZE
                                            ]
                                            try:
                                                free_res = await _invoke_free(free_tr, free_chunk)
                                            except asyncio.CancelledError:
                                                raise
                                            except Exception as free_exc:  # noqa: BLE001
                                                remaining = cur_free[chunk_start:]
                                                safe_exc = sanitize_error_text(
                                                    str(free_exc),
                                                    extra_secrets=_collect_cli_secrets(cur_cfg),
                                                )
                                                progress.notify(
                                                    f"Jalur gratis gagal, {len(remaining)} teks "
                                                    f"dikarantina: {safe_exc}",
                                                    kind="warn",
                                                )
                                                for it in remaining:
                                                    if it.unit_id not in results_by_unit:
                                                        results_by_unit[it.unit_id] = (
                                                            TranslatedItemResult(
                                                                unit_id=it.unit_id,
                                                                source_text=it.source_text,
                                                                translated_text=it.source_text,
                                                                origin="draft_mt",
                                                                qa_flags=("free_lane_error",),
                                                                quarantined=True,
                                                            )
                                                        )
                                                _mark_chunk_progress(remaining)
                                                break
                                            for r in free_res.results:
                                                results_by_unit[r.unit_id] = r
                                            _mark_chunk_progress(free_chunk)

                                    async def _run_ai_lane(
                                        cur_ai: Sequence[Any] = ai_sub,
                                    ) -> None:
                                        if not cur_ai:
                                            return
                                        ai_res = await _invoke_ai(ai_tr, cur_ai)
                                        for r in ai_res.results:
                                            results_by_unit[r.unit_id] = r
                                        quarantined_fb = [
                                            it
                                            for it in cur_ai
                                            if it.bucket in ("BATTLE_LOG", "DIALOGUE")
                                            and (ai_r := results_by_unit.get(it.unit_id))
                                            is not None
                                            and (
                                                ai_r.quarantined or not ai_r.translated_text.strip()
                                            )
                                        ]
                                        if quarantined_fb and not (
                                            cancel_event is not None and cancel_event.is_set()
                                        ):
                                            fb_batch = None
                                            try:
                                                fb_batch = await _invoke_free(
                                                    free_tr, quarantined_fb
                                                )
                                            except asyncio.CancelledError:
                                                raise
                                            except Exception as fb_exc:  # noqa: BLE001
                                                logging.getLogger(__name__).debug(
                                                    "Hybrid AI->Free fallback failed: %s",
                                                    fb_exc,
                                                )
                                                fb_batch = None
                                            if fb_batch is not None:
                                                fb_map = {r.unit_id: r for r in fb_batch.results}
                                                for it in quarantined_fb:
                                                    fb_r = fb_map.get(it.unit_id)
                                                    if (
                                                        fb_r is not None
                                                        and not fb_r.quarantined
                                                        and fb_r.translated_text.strip()
                                                    ):
                                                        results_by_unit[it.unit_id] = fb_r
                                                        key_for_item[it.unit_id] = (
                                                            free_tr._build_key(it, "free_html")
                                                        )

                                    lane_tasks = [
                                        asyncio.create_task(_run_free_lane()),
                                        asyncio.create_task(_run_ai_lane()),
                                    ]
                                    try:
                                        await asyncio.gather(*lane_tasks)
                                    except BaseException:
                                        for t in lane_tasks:
                                            if not t.done():
                                                t.cancel()
                                        await asyncio.gather(*lane_tasks, return_exceptions=True)
                                        raise
                            repair_ai_cfg = active_cfg
                            repair_pacer = shared_pacer
                            repair_key_pool = shared_key_pool
                            repair_style_profile = style_profile
                            break
                        except (
                            PauseableBackendError,
                            TranslationBackendError,
                            CircuitBreakerOpenError,
                        ) as exc:
                            can_fb = has_more and (
                                _is_pauseable_cli_error(exc)
                                or isinstance(exc, CircuitBreakerOpenError)
                            )
                            if not can_fb:
                                ai_cfg = active_cfg
                                raise
                            if created_job:
                                _sync_cli_partial_progress(
                                    cache,
                                    job_id,
                                    active_items,
                                    key_for_item,
                                    custom_tags=project_profile.plugins.custom_text_macros,
                                    enable_mz_slug_macros=(project_profile.engine != "mv"),
                                    source_lang=resolved_source_lang,
                                )
                                resumable_ids = {
                                    r.unit_id for r in cache.get_resumable_units(job_id)
                                }
                                active_items = [it for it in items if it.unit_id in resumable_ids]
                            next_cfg = cfg_chain[chain_idx + 1]
                            chain_secrets = _collect_cli_secrets(active_cfg, next_cfg, *cfg_chain)
                            _ACTIVE_CLI_SECRETS.update(chain_secrets)
                            safe_exc = sanitize_error_text(str(exc), extra_secrets=chain_secrets)
                            progress.notify(
                                f"Kuota {active_cfg.provider} habis/bermasalah, beralih ke "
                                f"{next_cfg.provider} ({next_cfg.model_id}): {safe_exc}",
                                kind="warn",
                            )
                            continue

                    from lokarpg.core.models import BatchTranslationResult

                    final_results = tuple(
                        results_by_unit[it.unit_id] for it in items if it.unit_id in results_by_unit
                    )
                    batch_res = BatchTranslationResult(
                        results=final_results,
                        stats={"quarantined": sum(1 for r in final_results if r.quarantined)},
                    )
                    active_items = [it for it in items if it.unit_id in results_by_unit]

                progress_updates: list[UnitProgressRecord] = []
                for it in active_items:
                    res = results_by_unit[it.unit_id]
                    is_noise = normalize_for_translation(
                        it.source_text,
                        bucket=it.bucket,
                        custom_tags=project_profile.plugins.custom_text_macros,
                        enable_mz_slug_macros=(project_profile.engine != "mv"),
                        source_lang=resolved_source_lang,
                    ).skip_translation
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
                    console.error_box(
                        "Semua teks perlu dicek ulang",
                        (
                            f"Seluruh {total_non_skipped} teks terkarantina karena kendala "
                            "aturan kode game."
                        ),
                        "Coba ulangi dengan penyedia AI lain atau periksa log hasil terjemahan.",
                    )
                    return 1
                if mode in ("ai", "hybrid") and eff_auto_repair and repair_ai_cfg is not None:
                    try:
                        from lokarpg.translators.ai_client import AIClient
                        from lokarpg.translators.auto_repair import run_auto_repair_pass

                        repair_post_editor = PostEditor(
                            default_register=derive_free_register(register, repair_style_profile),
                            extra_replacements=(
                                custom_qa_rules.replacements if custom_qa_rules else ()
                            ),
                            source_lang=resolved_source_lang,
                        )
                        async with AIClient(
                            repair_ai_cfg,
                            transport=transport,
                            pacer=repair_pacer,
                            key_pool=repair_key_pool,
                            cancel_event=cancel_event,
                        ) as repair_client:
                            repair_summary = await run_auto_repair_pass(
                                parsed,
                                cache,
                                ai_client=repair_client,
                                job_id=job_id,
                                source_lang=resolved_source_lang,
                                style_profile=repair_style_profile,
                                extra_forbidden_words=(
                                    custom_qa_rules.qa_forbidden_words if custom_qa_rules else ()
                                ),
                                cancel_event=cancel_event,
                                post_editor=repair_post_editor,
                            )
                        if repair_summary.attempted > 0:
                            progress.notify(
                                f"Auto-repair QA: {repair_summary.accepted} diterima / "
                                f"{repair_summary.attempted} dicoba",
                                kind="info",
                            )
                    except Exception as exc:  # noqa: BLE001
                        safe_exc = sanitize_error_text(
                            str(exc),
                            extra_secrets=_collect_cli_secrets(repair_ai_cfg),
                        )
                        progress.notify(
                            f"Auto-repair QA dilewati (non-fatal): {safe_exc}",
                            kind="warn",
                        )
                cache.update_job_status(job_id, "completed")
            except (PauseableBackendError, TranslationBackendError, CircuitBreakerOpenError) as exc:
                if not _is_pauseable_cli_error(exc):
                    if created_job:
                        cache.update_job_status(job_id, "failed")
                    raise
                if not created_job and ai_cfg is not None:
                    pause_cfg: dict[str, Any] = ai_cfg.to_safe_config()
                    pause_cfg["mode"] = mode
                    pause_cfg["register"] = register or "profile"
                    pause_cfg["source_lang"] = resolved_source_lang
                    pause_cfg["jp_entity_mode"] = eff_jp_entity_mode
                    pause_cfg["auto_repair"] = eff_auto_repair
                    if mode == "hybrid":
                        pause_cfg["free_register"] = register or "santai"
                    _create_job_with_units(
                        job_mode="hybrid" if mode == "hybrid" else "ai_cerdas",
                        job_provider=ai_cfg.provider,
                        job_model_id=ai_cfg.model_id,
                        job_config=pause_cfg,
                        job_status="paused",
                    )
                    created_job = True
                done_count, total_count = _sync_cli_partial_progress(
                    cache,
                    job_id,
                    active_items,
                    key_for_item,
                    custom_tags=project_profile.plugins.custom_text_macros,
                    enable_mz_slug_macros=(project_profile.engine != "mv"),
                    source_lang=resolved_source_lang,
                )
                cache.update_job_status(job_id, "paused")
                progress.clear_bar()
                console.error_box(
                    f"Penerjemahan dijeda sementara ({done_count}/{total_count} teks tersimpan)",
                    sanitize_error_text(str(exc), extra_secrets=_collect_cli_secrets(ai_cfg)),
                    (
                        f'Lanjutkan lagi: lokarpg translate "{game_dir}" --resume {job_id} '
                        f"(atau beralih ke gratis: --mode free --resume {job_id})"
                    ),
                )
                return 1
            except (KeyboardInterrupt, asyncio.CancelledError) as kb_exc:
                progress.clear_bar()
                if created_job:
                    done_count, total_count = _sync_cli_partial_progress(
                        cache,
                        job_id,
                        active_items,
                        key_for_item,
                        custom_tags=project_profile.plugins.custom_text_macros,
                        enable_mz_slug_macros=(project_profile.engine != "mv"),
                        source_lang=resolved_source_lang,
                    )
                    cache.update_job_status(job_id, "paused")
                    console.status(
                        "warn",
                        f"Proses dijeda ({done_count}/{total_count} teks tersimpan). "
                        f'Lanjutkan nanti: lokarpg translate "{game_dir}" --resume {job_id}',
                        to_stderr=True,
                    )
                if isinstance(kb_exc, asyncio.CancelledError) and not (
                    cancel_event is not None and cancel_event.is_set()
                ):
                    raise
                raise KeyboardInterrupt() from kb_exc
            except BaseException:
                if created_job:
                    cache.update_job_status(job_id, "failed")
                raise

    elapsed_str = format_clock_mmss(time.monotonic() - started_at)
    translated_ok = sum(1 for r in batch_res.results if not r.quarantined)
    cache_hits = sum(1 for r in batch_res.results if getattr(r, "from_cache", False))
    quarantined_cnt = int(batch_res.stats.get("quarantined", 0))
    console.rule("Hasil Terjemahan")
    console.kv_grid(
        [
            ("Game", f"{project_profile.game_title} ({project_profile.engine_display_name})"),
            ("Cara terjemah", mode_display),
            ("Selesai", f"{translated_ok}/{len(active_items)} teks"),
            ("Dari memori", str(cache_hits)),
            ("Perlu dicek", str(quarantined_cnt)),
            ("Waktu", elapsed_str),
        ]
    )
    if not console.quiet:
        console.rule("Langkah Berikutnya")
        console.print(f'  Buat file patch siap pasang: lokarpg export "{game_dir}"')
    return 0


def _cmd_export(
    args: argparse.Namespace,
    *,
    _job_id: str | None = None,
    _repair_summary: Any = None,
) -> int:
    import contextlib
    import json
    import tempfile

    from lokarpg.core.builder import (
        _replace_with_retry,
        build_coverage_report,
        build_patch_zip,
        export_delta_patch,
        export_gettext_po,
        export_mtool_json,
        export_review_xlsx,
    )
    from lokarpg.core.cache import TranslationCache
    from lokarpg.core.custom_rules import load_custom_qa_rules
    from lokarpg.core.layout import apply_layout
    from lokarpg.core.models import ProjectInspectionError, SystemTranslationReport
    from lokarpg.core.qa import run_qa
    from lokarpg.engines.rm_json.inspector import inspect_project
    from lokarpg.engines.rm_json.parser import (
        extract_project,
        resolve_system_command_protection,
        translate_system_json,
    )

    console = CliConsole(
        no_color=bool(getattr(args, "no_color", False)),
        quiet=bool(getattr(args, "quiet", False)),
        verbose=bool(getattr(args, "verbose", False)),
        no_progress=bool(getattr(args, "no_progress", False)),
    )
    custom_qa_rules_arg = getattr(args, "qa_rules", None)
    custom_qa_rules = (
        load_custom_qa_rules(Path(custom_qa_rules_arg)) if custom_qa_rules_arg else None
    )
    glossary_template_arg = getattr(args, "export_glossary_template", None)
    game_dir = Path(args.game_dir)
    work_dir = _default_work_dir(game_dir)
    db_path = _assert_safe_cli_workspace_path(
        Path(args.db) if args.db else work_dir / "cache.db",
        game_dir,
        is_default=not bool(args.db),
        label="cache.db",
    )
    for suffix in ("-wal", "-shm", "-journal"):
        _assert_safe_cli_workspace_path(
            Path(f"{db_path}{suffix}"),
            game_dir,
            is_default=not bool(args.db),
            label=f"cache.db{suffix}",
        )
    profile_path = _assert_safe_cli_workspace_path(
        Path(args.profile) if args.profile else work_dir / "style_profile.yaml",
        game_dir,
        is_default=not bool(args.profile),
        label="style_profile.yaml",
    )

    written_template: tuple[str, str] | None = None
    _cached_project_profile = None
    _cached_parsed = None
    if glossary_template_arg:
        from lokarpg.core.custom_rules import render_glossary_template_yaml

        template_path = Path(glossary_template_arg)
        tpl_profile = _load_style_profile(profile_path)
        req_tpl_lang = str(getattr(args, "source", "auto") or "auto")
        if req_tpl_lang == "auto":
            tpl_source_lang = "en"
            try:
                _cached_project_profile = inspect_project(game_dir, source_lang="auto")
                _cached_parsed = extract_project(_cached_project_profile, source_lang=req_tpl_lang)
                detected_tpl = _resolve_project_source_lang(_cached_parsed, "auto")
                if detected_tpl in ("en", "ja"):
                    tpl_source_lang = detected_tpl
            except (OSError, ValueError, ProjectInspectionError):
                _cached_project_profile = None
                _cached_parsed = None
                tpl_source_lang = "en"
        else:
            tpl_source_lang = req_tpl_lang if req_tpl_lang in ("en", "ja") else "en"
        template_yaml = render_glossary_template_yaml(
            tpl_profile,
            source_lang=tpl_source_lang,
        )
        template_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{template_path.name}.",
            suffix=".tmp",
            dir=str(template_path.parent),
        )
        tmp_tpl = Path(tmp_name)
        fd_owned = False
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fd_owned = True
                fh.write(template_yaml)
                fh.flush()
                os.fsync(fh.fileno())
            _replace_with_retry(tmp_tpl, template_path)
        except BaseException:
            if not fd_owned:
                with contextlib.suppress(OSError):
                    os.close(fd)
            with contextlib.suppress(OSError):
                tmp_tpl.unlink(missing_ok=True)
            raise
        written_template = ("Templat Kamus", str(template_path))
        if not any(
            (args.zip, args.delta, args.xlsx, args.report, args.mtool, getattr(args, "po", None))
        ):
            console.rule("Templat Kamus Kustom")
            console.kv_grid(
                [
                    ("Profil sumber", str(profile_path) if profile_path.is_file() else "(kosong)"),
                    ("Bahasa sumber", tpl_source_lang),
                    written_template,
                ]
            )
            return 0

    with CliProgress(console) as progress:
        progress.start_stage(1, "Pindai Game")
        req_source_lang = str(getattr(args, "source", "auto") or "auto")
        if _cached_project_profile is not None and _cached_parsed is not None:
            project_profile = _cached_project_profile
            parsed = _cached_parsed
        else:
            project_profile = inspect_project(game_dir, source_lang=req_source_lang)
            parsed = extract_project(project_profile, source_lang=req_source_lang)
        export_source_lang = _resolve_project_source_lang(parsed, req_source_lang)
        style_profile = _load_style_profile(profile_path)

        with TranslationCache(db_path) as cache:
            resolved_repair_summary = _repair_summary
            raw_translations, quarantined_items = _resolve_cached_translations(
                parsed,
                cache,
                job_id=_job_id,
                source_lang=export_source_lang,
            )
            if resolved_repair_summary is None:
                eff_job_id = _job_id
                if eff_job_id is None:
                    latest_job = cache.get_latest_job_for_project(
                        parsed.profile.project_root,
                        prefer_completed=True,
                    )
                    eff_job_id = latest_job.job_id if latest_job is not None else None
                if eff_job_id is not None:
                    repair_rows = cache.list_unit_repairs(
                        eff_job_id, source_lang=export_source_lang
                    )
                    if repair_rows:
                        from lokarpg.translators.auto_repair import summarize_unit_repairs

                        resolved_repair_summary = summarize_unit_repairs(repair_rows)

        progress.start_stage(4, "Cek Kualitas")
        font_override = Path(args.font) if args.font else None
        force_fallback = bool(args.force_fallback_font)
        eff_layout_profile = getattr(args, "layout_profile", "default") or "default"
        eff_save_safe = bool(getattr(args, "save_safe", False))
        plan = apply_layout(
            parsed,
            raw_translations,
            font_path_override=font_override,
            force_fallback_font=force_fallback,
            layout_profile=eff_layout_profile,
            save_safe=eff_save_safe,
        )
        qa_report = run_qa(
            parsed,
            plan.translations,
            style_profile=style_profile,
            extra_forbidden_words=custom_qa_rules.qa_forbidden_words if custom_qa_rules else (),
            source_lang=export_source_lang,
        )
        quarantined_ids = {q.unit_id for q in quarantined_items}

        from lokarpg._paths import build_patch_zip_filename

        any_explicit = any(
            (args.zip, args.delta, args.xlsx, args.report, args.mtool, getattr(args, "po", None))
        )
        default_zip_name = build_patch_zip_filename(
            project_profile.game_title,
            project_profile.project_root,
        )
        zip_out = (
            Path(args.zip)
            if args.zip
            else (work_dir / default_zip_name if not any_explicit else None)
        )
        report_out = (
            Path(args.report)
            if args.report
            else (work_dir / "coverage_report.json" if not any_explicit else None)
        )

        progress.start_stage(5, "Rakit Patch")
        written_files: list[tuple[str, str]] = [written_template] if written_template else []
        sys_report: SystemTranslationReport | None = None
        if zip_out is not None:
            _, manifest = build_patch_zip(
                parsed,
                raw_translations,
                zip_out,
                layout_plan=plan,
                font_path_override=font_override,
                force_fallback_font=force_fallback,
                source_lang=export_source_lang,
                layout_profile=eff_layout_profile,
                save_safe=eff_save_safe,
            )
            sys_data = manifest.get("system_report")
            if isinstance(sys_data, dict):
                sys_report = SystemTranslationReport.model_validate(sys_data)
            written_files.append(("Patch ZIP", str(zip_out)))

        if args.delta:
            delta_path = Path(args.delta)
            export_delta_patch(parsed, raw_translations, delta_path)
            written_files.append(("Patch Ringkas", str(delta_path)))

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
                repair_summary=resolved_repair_summary,
            )
            written_files.append(("Excel Review", str(xlsx_path)))

        if args.mtool:
            mtool_path = Path(args.mtool)
            export_mtool_json(parsed, raw_translations, mtool_path)
            written_files.append(("MTool JSON", str(mtool_path)))

        po_arg = getattr(args, "po", None)
        if po_arg:
            po_path = Path(po_arg)
            export_gettext_po(
                parsed,
                raw_translations,
                po_path,
                source_lang=export_source_lang,
                qa_flags_by_unit=qa_report.unit_flags,
            )
            written_files.append(("Gettext PO", str(po_path)))

        if sys_report is None:
            from lokarpg.engines.rm_json.inspector import find_child_ci

            sys_path = (
                find_child_ci(project_profile.data_dir, "System.json", want_dir=False)
                or project_profile.data_dir / "System.json"
            )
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
                    source_lang=export_source_lang,
                )

        cov = build_coverage_report(
            parsed,
            plan.translations,
            qa_report=qa_report,
            quarantined_items=quarantined_items,
            system_report=sys_report,
            layout_report=plan.report,
        )
        if report_out is not None:
            report_out.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(cov.model_dump(mode="json"), ensure_ascii=False, indent=2)
            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{report_out.name}.",
                suffix=".tmp",
                dir=str(report_out.parent),
            )
            tmp_path = Path(tmp_name)
            fd_owned = False
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                    fd_owned = True
                    fh.write(payload)
                    fh.flush()
                    os.fsync(fh.fileno())
                _replace_with_retry(tmp_path, report_out)
            except BaseException:
                if not fd_owned:
                    with contextlib.suppress(OSError):
                        os.close(fd)
                with contextlib.suppress(OSError):
                    tmp_path.unlink(missing_ok=True)
                raise
            written_files.append(("Laporan JSON", str(report_out)))

    unit_by_id = {u.unit_id: u for u in parsed.units}
    qa_flagged_items = [
        {
            "file_name": unit_by_id[uid].file_name if uid in unit_by_id else "-",
            "location": unit_by_id[uid].location if uid in unit_by_id else uid,
            "flags": flags,
            "translation_id": plan.translations.get(uid, "-"),
        }
        for uid, flags in qa_report.unit_flags.items()
    ]
    from lokarpg.core.qa import count_qa_severities

    grouped_qa = group_qa_flagged_rows(cov.quarantined_items, qa_flagged_items)
    qa_high, qa_med, qa_low = count_qa_severities(qa_report.unit_flags)
    qa_summary_val = f"{cov.qa_flagged_count} (Perlu Dicek: {cov.quarantined_count})"
    if cov.qa_flagged_count > 0:
        qa_summary_val = (
            f"{cov.qa_flagged_count} "
            f"(Tinggi: {qa_high} · Sedang: {qa_med} · Rendah: {qa_low}; "
            f"Perlu Dicek: {cov.quarantined_count})"
        )

    console.rule("Ringkasan Hasil Patch")
    summary_rows: list[tuple[str, str]] = [
        ("Game", f"{project_profile.game_title} ({project_profile.engine_display_name})"),
        ("Cakupan", f"{cov.translated_percent}% ({cov.translated_units}/{cov.total_units} teks)"),
        ("Daftar Map Aman", "Ya (Utuh)" if cov.mapinfos_untouched else "Dimodifikasi"),
        ("Skrip Game Utuh", str(cov.untouched_logic_total)),
        ("Catatan Kualitas", qa_summary_val),
        *written_files,
    ]
    console.kv_grid(summary_rows)

    if grouped_qa and not console.quiet:
        console.rule("Catatan Kualitas (Ringkas)")
        top_rows = [
            [grp.file_summary, grp.location_summary, grp.reason_summary, grp.badge]
            for grp in grouped_qa[:5]
        ]
        console.simple_table(["File", "Lokasi", "Catatan", "Jml"], top_rows)
        if len(grouped_qa) > 5:
            console.print(f"  ... dan {len(grouped_qa) - 5} kelompok lainnya (lihat review.xlsx).")

    console.rule("Langkah Berikutnya (Cara Pasang Patch)")
    install_zip_name = zip_out.name if zip_out is not None else default_zip_name
    if project_profile.engine == "mz":
        console.print(
            f"  Cadangkan folder data/ asli game, lalu ekstrak {install_zip_name} ke folder "
            "utama game (sejajar file .exe) untuk menimpa data/."
        )
    else:
        console.print(
            f"  Cadangkan folder www/data/ asli game, lalu ekstrak {install_zip_name} ke folder "
            "utama game untuk menimpa www/data/ (atau data/ pada proyek datar)."
        )
    return 0


def _cmd_import_xlsx(args: argparse.Namespace) -> int:
    from lokarpg.core.builder import import_review_xlsx
    from lokarpg.core.cache import TranslationCache
    from lokarpg.engines.rm_json.inspector import inspect_project
    from lokarpg.engines.rm_json.parser import extract_project

    console = CliConsole(
        no_color=bool(getattr(args, "no_color", False)),
        quiet=bool(getattr(args, "quiet", False)),
        verbose=bool(getattr(args, "verbose", False)),
        no_progress=bool(getattr(args, "no_progress", False)),
    )
    game_dir = Path(args.game_dir)
    work_dir = _default_work_dir(game_dir)
    db_path = _assert_safe_cli_workspace_path(
        Path(args.db) if args.db else work_dir / "cache.db",
        game_dir,
        is_default=not bool(args.db),
        label="cache.db",
    )
    for suffix in ("-wal", "-shm", "-journal"):
        _assert_safe_cli_workspace_path(
            Path(f"{db_path}{suffix}"),
            game_dir,
            is_default=not bool(args.db),
            label=f"cache.db{suffix}",
        )
    req_source_lang = str(getattr(args, "source", "auto") or "auto")
    profile = inspect_project(game_dir, source_lang=req_source_lang)
    parsed = extract_project(profile, source_lang=req_source_lang)
    resolved_lang = _resolve_project_source_lang(parsed, req_source_lang)
    with TranslationCache(db_path) as cache:
        count = import_review_xlsx(
            Path(args.xlsx_path),
            cache,
            parsed=parsed,
            allow_overwrite_human=True,
            source_lang=resolved_lang,
        )
    console.status(
        "ok", f"{count} suntingan manual dari Excel disimpan ke memori lokal ({db_path})."
    )
    return 0


def _cmd_import_mtool(args: argparse.Namespace) -> int:
    from lokarpg.core.builder import import_mtool_json
    from lokarpg.core.cache import TranslationCache
    from lokarpg.engines.rm_json.inspector import inspect_project
    from lokarpg.engines.rm_json.parser import extract_project

    console = CliConsole(
        no_color=bool(getattr(args, "no_color", False)),
        quiet=bool(getattr(args, "quiet", False)),
        verbose=bool(getattr(args, "verbose", False)),
        no_progress=bool(getattr(args, "no_progress", False)),
    )
    game_dir = Path(args.game_dir)
    work_dir = _default_work_dir(game_dir)
    db_path = _assert_safe_cli_workspace_path(
        Path(args.db) if args.db else work_dir / "cache.db",
        game_dir,
        is_default=not bool(args.db),
        label="cache.db",
    )
    for suffix in ("-wal", "-shm", "-journal"):
        _assert_safe_cli_workspace_path(
            Path(f"{db_path}{suffix}"),
            game_dir,
            is_default=not bool(args.db),
            label=f"cache.db{suffix}",
        )
    req_source_lang = str(getattr(args, "source", "auto") or "auto")
    profile = inspect_project(game_dir, source_lang=req_source_lang)
    parsed = extract_project(profile, source_lang=req_source_lang)
    resolved_lang = _resolve_project_source_lang(parsed, req_source_lang)
    with TranslationCache(db_path) as cache:
        mapped = import_mtool_json(
            Path(args.mtool_path),
            parsed,
            cache=cache,
            allow_overwrite_human=True,
            source_lang=resolved_lang,
        )
    console.status("ok", f"{len(mapped)} entri MTool disimpan ke memori lokal ({db_path}).")
    return 0


def _cmd_import_po(args: argparse.Namespace) -> int:
    from lokarpg.core.builder import import_gettext_po
    from lokarpg.core.cache import TranslationCache
    from lokarpg.engines.rm_json.inspector import inspect_project
    from lokarpg.engines.rm_json.parser import extract_project

    console = CliConsole(
        no_color=bool(getattr(args, "no_color", False)),
        quiet=bool(getattr(args, "quiet", False)),
        verbose=bool(getattr(args, "verbose", False)),
        no_progress=bool(getattr(args, "no_progress", False)),
    )
    game_dir = Path(args.game_dir)
    work_dir = _default_work_dir(game_dir)
    db_path = _assert_safe_cli_workspace_path(
        Path(args.db) if args.db else work_dir / "cache.db",
        game_dir,
        is_default=not bool(args.db),
        label="cache.db",
    )
    for suffix in ("-wal", "-shm", "-journal"):
        _assert_safe_cli_workspace_path(
            Path(f"{db_path}{suffix}"),
            game_dir,
            is_default=not bool(args.db),
            label=f"cache.db{suffix}",
        )
    req_source_lang = str(getattr(args, "source", "auto") or "auto")
    profile = inspect_project(game_dir, source_lang=req_source_lang)
    parsed = extract_project(profile, source_lang=req_source_lang)
    resolved_lang = _resolve_project_source_lang(parsed, req_source_lang)
    with TranslationCache(db_path) as cache:
        imported = import_gettext_po(
            parsed,
            Path(args.po_path),
            cache,
            source_lang=resolved_lang,
            allow_overwrite_human=bool(getattr(args, "overwrite_human", False)),
        )
    console.status("ok", f"{len(imported)} entri Gettext .po disimpan ke memori lokal ({db_path}).")
    return 0


def _cmd_mcp(args: argparse.Namespace) -> int:
    from lokarpg.mcp_server import main as mcp_main

    return int(mcp_main() or 0)


def _cmd_apply_delta(args: argparse.Namespace) -> int:
    from lokarpg.core.builder import apply_delta_patch
    from lokarpg.engines.rm_json.inspector import inspect_project
    from lokarpg.engines.rm_json.parser import extract_project

    console = CliConsole(
        no_color=bool(getattr(args, "no_color", False)),
        quiet=bool(getattr(args, "quiet", False)),
        verbose=bool(getattr(args, "verbose", False)),
        no_progress=bool(getattr(args, "no_progress", False)),
    )
    game_dir = Path(args.game_dir)
    req_source_lang = str(getattr(args, "source", "auto") or "auto")
    if req_source_lang == "auto":
        profile = inspect_project(game_dir, source_lang=req_source_lang)
        parsed = extract_project(profile, source_lang=req_source_lang)
        resolved_lang = _resolve_project_source_lang(parsed, req_source_lang)
    else:
        resolved_lang = _resolve_project_source_lang(None, req_source_lang)
    out_zip, _, matched = apply_delta_patch(
        game_dir,
        Path(args.delta_path),
        Path(args.out),
        font_path_override=Path(args.font) if args.font else None,
        force_fallback_font=bool(args.force_fallback_font),
        source_lang=resolved_lang,
    )
    console.status("ok", f"Berhasil memasang {matched} entri patch komunitas -> {out_zip}")
    return 0


def _cmd_web(
    args: argparse.Namespace,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> int:
    import copy
    import logging
    import secrets
    import socket
    import threading
    import time
    import webbrowser

    import uvicorn
    import uvicorn.config

    from lokarpg.web.security import (
        DEFAULT_WEB_HOST,
        CredentialStore,
        SecretRedactingFilter,
        find_available_port,
    )
    from lokarpg.web.server import create_app

    console = CliConsole(
        no_color=bool(getattr(args, "no_color", False)),
        quiet=bool(getattr(args, "quiet", False)),
        verbose=bool(getattr(args, "verbose", False)),
        no_progress=bool(getattr(args, "no_progress", False)),
    )
    host = str(args.host or DEFAULT_WEB_HOST).strip()
    if host not in ("127.0.0.1", "localhost"):
        raise ValueError(
            f"Alamat host '{host}' tidak diizinkan demi keamanan. Gunakan 127.0.0.1 atau localhost."
        )

    req_port = int(args.port)
    if not (0 <= req_port <= 65535):
        raise ValueError(f"Nomor port harus antara 0 sampai 65535 (diterima: {req_port}).")

    chosen_port = find_available_port(host, preferred=req_port)
    if req_port != 0 and chosen_port != req_port:
        console.status(
            "warn",
            f"Port {req_port} sedang digunakan; beralih ke port {chosen_port}.",
            to_stderr=True,
        )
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

    uv_level = "INFO" if bool(getattr(args, "verbose", False)) else "WARNING"
    for logger_name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        if logger_name in log_cfg.get("loggers", {}):
            log_cfg["loggers"][logger_name]["level"] = uv_level

    app = create_app(
        port=chosen_port,
        session_token=session_token,
        credential_store=store,
        transport=transport,
    )
    url = f"http://{host}:{chosen_port}"
    if not console.quiet:
        console.rule("LokaRPG Web UI Aktif")
        browser_note = (
            "Tidak dibuka otomatis (--no-browser)"
            if args.no_browser
            else "Dibuka otomatis di browser"
        )
        console.kv_grid(
            [
                ("Buka alamat", url),
                ("Browser", browser_note),
                ("Berhenti", "Tekan Ctrl+C atau tutup jendela ini"),
            ]
        )
    stop_browser_wait = threading.Event()
    if not args.no_browser:

        def _open_when_ready() -> None:
            deadline = time.monotonic() + 15.0
            while not stop_browser_wait.is_set() and time.monotonic() < deadline:
                try:
                    with socket.create_connection((host, chosen_port), timeout=0.2):
                        if not stop_browser_wait.is_set():
                            webbrowser.open(url)
                        return
                except OSError:
                    stop_browser_wait.wait(0.1)

        threading.Thread(target=_open_when_ready, name="lokarpg-open-browser", daemon=True).start()
    try:
        uvicorn.run(app, host=host, port=chosen_port, log_config=log_cfg)
    except KeyboardInterrupt:
        console.status("ok", "Server LokaRPG ditutup dengan aman. Sampai jumpa!")
        return 0
    finally:
        stop_browser_wait.set()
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


def _add_global_flags(target: argparse.ArgumentParser, *, suppress_defaults: bool) -> None:
    default_val: Any = argparse.SUPPRESS if suppress_defaults else False
    target.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        default=default_val,
        help="Tampilan ringkas tanpa header",
    )
    target.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        default=default_val,
        help="Tampilkan catatan rincian proses",
    )
    target.add_argument(
        "--no-color",
        action="store_true",
        default=default_val,
        help="Matikan warna teks terminal",
    )
    target.add_argument(
        "--no-progress",
        action="store_true",
        default=default_val,
        help="Matikan animasi baris progres",
    )
    target.add_argument(
        "--source",
        choices=("auto", "en", "ja"),
        default=argparse.SUPPRESS if suppress_defaults else "auto",
        help="Bahasa sumber game (auto, en, ja)",
    )


def build_parser() -> argparse.ArgumentParser:
    """Create the `lokarpg` / `mv-id` CLI parser with categorized beginner-friendly help."""
    root_flags = argparse.ArgumentParser(add_help=False)
    _add_global_flags(root_flags, suppress_defaults=False)

    sub_flags = argparse.ArgumentParser(add_help=False)
    _add_global_flags(sub_flags, suppress_defaults=True)

    root_epilog = (
        "Contoh Penggunaan:\n"
        "  lokarpg web\n"
        '  lokarpg scan "D:\\Games\\SilverbrookMV"\n'
        '  lokarpg translate "D:\\Games\\SilverbrookMV" --mode free --register santai\n'
        '  lokarpg translate "D:\\Games\\SilverbrookMV" --mode hybrid --provider gemini\n'
        '  lokarpg export "D:\\Games\\SilverbrookMV"\n'
    )
    parser = argparse.ArgumentParser(
        prog="lokarpg",
        description="Penerjemah game RPG Maker MV & MZ ke Bahasa Indonesia (EN/JP -> ID)",
        epilog=root_epilog,
        formatter_class=LokaHelpFormatter,
        parents=[root_flags],
    )
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"LokaRPG {__version__}",
    )
    sub = parser.add_subparsers(
        dest="command",
        required=True,
        title="Daftar Perintah",
        metavar="PERINTAH",
    )

    p_web = sub.add_parser(
        "web",
        aliases=("serve",),
        parents=[sub_flags],
        formatter_class=LokaHelpFormatter,
        help="Buka tampilan klik di browser (Direkomendasikan untuk pemula)",
    )
    p_web.add_argument(
        "--host",
        default=_DEFAULT_WEB_HOST,
        help="Alamat lokal server (127.0.0.1 atau localhost)",
    )
    p_web.add_argument(
        "--port",
        type=int,
        default=_DEFAULT_WEB_PORT,
        help="Nomor port lokal (bawaan: 18470)",
    )
    p_web.add_argument(
        "--no-browser",
        action="store_true",
        help="Jangan buka tab browser otomatis saat dinyalakan",
    )

    p_scan = sub.add_parser(
        "scan",
        aliases=("inspect",),
        parents=[sub_flags],
        formatter_class=LokaHelpFormatter,
        help="Periksa isi game dan perkiraan biaya terjemahan",
    )
    p_scan.add_argument("game_dir", help="Lokasi folder utama game (yang berisi Game.exe)")
    p_scan.add_argument(
        "--provider",
        choices=_PROVIDER_CHOICES,
        default="gemini",
        help="Penyedia AI untuk hitung perkiraan biaya",
    )
    p_scan.add_argument("--model", default=None, help="Nama model AI pilihan")
    p_scan.add_argument("--json", action="store_true", help="Tampilkan hasil pindai sebagai JSON")

    tr_epilog = (
        "Contoh Penggunaan:\n"
        '  lokarpg translate "D:\\Games\\SilverbrookMV" --mode free --register santai\n'
        '  lokarpg translate "D:\\Games\\SilverbrookMV" --mode hybrid --provider gemini\n'
        '  lokarpg translate "D:\\Games\\SilverbrookMV" --resume job-abc123\n'
    )
    p_tr = sub.add_parser(
        "translate",
        formatter_class=LokaHelpFormatter,
        epilog=tr_epilog,
        help="Terjemahkan teks game dan simpan ke memori lokal",
    )
    tr_basic = p_tr.add_argument_group("Dasar & Wajib")
    tr_basic.add_argument("game_dir", help="Lokasi folder utama game (yang berisi Game.exe)")
    tr_basic.add_argument(
        "--mode",
        choices=("free", "ai", "hybrid"),
        default=None,
        help=(
            "Pilih cara terjemah: free = Gratis Otomatis ($0), "
            "hybrid = Campuran Pintar (cerita AI, menu gratis), ai = AI Penuh"
        ),
    )
    tr_basic.add_argument(
        "--resume",
        default=None,
        help="Lanjutkan proses yang sempat dijeda memakai ID tugas sebelumnya",
    )

    tr_ai = p_tr.add_argument_group("Mode & Penyedia AI")
    tr_ai.add_argument(
        "--provider",
        choices=_PROVIDER_CHOICES,
        default=None,
        help="Penyedia layanan AI (mis. gemini, groq, deepseek, ollama)",
    )
    tr_ai.add_argument("--model", default=None, help="Nama model AI khusus (opsional)")
    tr_ai.add_argument(
        "--register",
        choices=("santai", "netral", "formal"),
        default=None,
        help="Gaya sapaan dialog: santai (Aku/Kamu), netral, atau formal (Saya/Anda)",
    )
    tr_ai.add_argument(
        "--jp-entity-mode",
        choices=("default", "prereplace"),
        default="default",
        help="Mode penggantian entitas JP: default (placeholder) atau prereplace (pra-substitusi)",
    )
    tr_ai.add_argument(
        "--billing-tier",
        choices=("free", "paid"),
        default=None,
        help="Paket kunci Gemini: free (batas normal) atau paid (lebih cepat)",
    )
    tr_ai.add_argument(
        "--fallback",
        action="append",
        default=[],
        metavar="PROVIDER[:MODEL]",
        help="Penyedia cadangan otomatis jika kuota utama habis (bisa diulang)",
    )
    tr_ai.add_argument(
        "--base-url",
        default=None,
        help="Alamat server AI lokal/kustom (mis. Ollama http://localhost:11434)",
    )
    tr_ai.add_argument(
        "--temperature",
        type=float,
        default=None,
        help="Suhu kreativitas model AI (0.0-2.0, bawaan 0.2)",
    )
    tr_ai.add_argument(
        "--extra-params",
        default=None,
        help="Parameter JSON tambahan untuk API AI (mis. '{\"top_p\": 0.9}')",
    )

    tr_qa = p_tr.add_argument_group("Kamus & Kualitas")
    tr_qa.add_argument(
        "--glossary",
        default=None,
        help="Berkas kamus istilah game tambahan (.yaml atau .json)",
    )
    tr_qa.add_argument(
        "--qa-rules",
        default=None,
        help="Berkas aturan kata terlarang & perbaikan otomatis (.yaml/.json)",
    )
    tr_qa.add_argument(
        "--profile",
        default=None,
        help="Berkas profil gaya bahasa & sapaan tokoh (style_profile.yaml)",
    )
    tr_qa.add_argument(
        "--no-auto-repair",
        action="store_true",
        default=False,
        help="Lewati perbaikan otomatis QA berbasis AI setelah terjemahan selesai",
    )

    tr_adv = p_tr.add_argument_group("Tampilan & Lanjutan")
    tr_adv.add_argument(
        "--db",
        default=None,
        help="Lokasi simpan berkas progres lokal (bawaan: .lokarpg/cache.db)",
    )
    tr_adv.add_argument(
        "--yes",
        action="store_true",
        help="Lanjutkan otomatis tanpa konfirmasi interaktif saat bahasa sumber tidak cocok",
    )
    tr_adv.add_argument(
        "--force-source",
        action="store_true",
        help="Paksa pakai pilihan --source tanpa konfirmasi meski skrip teks berbeda",
    )
    tr_adv.add_argument(
        "--layout-profile",
        choices=("default", "joiplay-safe"),
        default="default",
        help="Profil margin kotak dialog (joiplay-safe lebih aman untuk font Android/JoiPlay)",
    )
    tr_adv.add_argument(
        "--save-safe",
        action="store_true",
        default=False,
        help="Kunci jumlah slot 401/405 asli agar save file tengah-event tetap aman",
    )
    tr_adv.add_argument(
        "--batch-api",
        action="store_true",
        default=None,
        help="Gunakan Native Batch API Gemini/OpenAI (diskon 50%%, asinkron dengan resume state)",
    )
    tr_adv.add_argument(
        "--no-batch-api",
        action="store_false",
        dest="batch_api",
        help="Nonaktifkan Native Batch API (menimpa konfigurasi tugas saat --resume)",
    )
    _add_global_flags(tr_adv, suppress_defaults=True)

    exp_epilog = (
        "Contoh Penggunaan:\n"
        '  lokarpg export "D:\\Games\\SilverbrookMV"\n'
        '  lokarpg export "D:\\Games\\SilverbrookMV" --xlsx review.xlsx --collapsed-review\n'
    )
    p_exp = sub.add_parser(
        "export",
        formatter_class=LokaHelpFormatter,
        epilog=exp_epilog,
        help="Rakit patch siap pasang (ZIP), Excel review, dan laporan kualitas",
    )
    exp_basic = p_exp.add_argument_group("Dasar & Wajib")
    exp_basic.add_argument("game_dir", help="Lokasi folder utama game (yang berisi Game.exe)")

    exp_fmt = p_exp.add_argument_group("Format Hasil & Font")
    exp_fmt.add_argument(
        "--zip",
        default=None,
        help="Simpan berkas <NamaGame>_patch_id.zip ke lokasi tertentu",
    )
    exp_fmt.add_argument(
        "--delta", default=None, help="Simpan berkas patch ringkas komunitas (.json)"
    )
    exp_fmt.add_argument("--xlsx", default=None, help="Simpan berkas suntingan Excel (review.xlsx)")
    exp_fmt.add_argument(
        "--collapsed-review",
        action="store_true",
        help="Gabungkan kalimat identik dalam satu baris di Excel review",
    )
    exp_fmt.add_argument("--report", default=None, help="Simpan ringkasan cakupan & QA (.json)")
    exp_fmt.add_argument("--mtool", default=None, help="Ekspor format ManualTransFile.json (MTool)")
    exp_fmt.add_argument(
        "--po",
        default=None,
        help="Ekspor katalog Gettext (.po) untuk Poedit, Weblate, atau Crowdin",
    )
    exp_fmt.add_argument(
        "--font", default=None, help="Pakai berkas font (.ttf/.otf) pilihan untuk hitung baris"
    )
    exp_fmt.add_argument(
        "--force-fallback-font",
        action="store_true",
        help="Gunakan perkiraan lebar huruf bawaan tanpa membaca font game",
    )
    exp_fmt.add_argument(
        "--layout-profile",
        choices=("default", "joiplay-safe"),
        default="default",
        help="Profil margin kotak dialog (joiplay-safe lebih aman untuk font Android/JoiPlay)",
    )
    exp_fmt.add_argument(
        "--save-safe",
        action="store_true",
        default=False,
        help="Kunci jumlah slot 401/405 asli agar save file tengah-event tetap aman",
    )

    exp_qa = p_exp.add_argument_group("Kamus & Kualitas")
    exp_qa.add_argument(
        "--qa-rules",
        default=None,
        help="Berkas aturan kata terlarang untuk pemeriksaan akhir (.yaml/.json)",
    )
    exp_qa.add_argument(
        "--profile",
        default=None,
        help="Berkas profil gaya bahasa & kamus istilah (style_profile.yaml)",
    )
    exp_qa.add_argument(
        "--export-glossary-template",
        default=None,
        metavar="PATH",
        help="Simpan templat kamus kustom YAML dari style_profile.yaml (entri low dikomentari)",
    )

    exp_adv = p_exp.add_argument_group("Tampilan & Lanjutan")
    exp_adv.add_argument(
        "--db",
        default=None,
        help="Lokasi berkas progres terjemahan (bawaan: .lokarpg/cache.db)",
    )
    _add_global_flags(exp_adv, suppress_defaults=True)

    p_imp = sub.add_parser(
        "import-xlsx",
        parents=[sub_flags],
        formatter_class=LokaHelpFormatter,
        help="Terapkan hasil suntingan manual dari file Excel review",
    )
    p_imp.add_argument("game_dir", help="Lokasi folder utama game (yang berisi Game.exe)")
    p_imp.add_argument("xlsx_path", help="Lokasi berkas review.xlsx yang sudah disunting")
    p_imp.add_argument("--db", default=None, help="Lokasi simpan berkas progres lokal")

    p_mtool = sub.add_parser(
        "import-mtool",
        parents=[sub_flags],
        formatter_class=LokaHelpFormatter,
        help="Impor terjemahan dari file MTool (ManualTransFile.json)",
    )
    p_mtool.add_argument("game_dir", help="Lokasi folder utama game (yang berisi Game.exe)")
    p_mtool.add_argument("mtool_path", help="Lokasi berkas ManualTransFile.json")
    p_mtool.add_argument("--db", default=None, help="Lokasi simpan berkas progres lokal")

    p_po = sub.add_parser(
        "import-po",
        parents=[sub_flags],
        formatter_class=LokaHelpFormatter,
        help="Impor terjemahan dari file Gettext (.po) hasil Poedit/Weblate/Crowdin",
    )
    p_po.add_argument("game_dir", help="Lokasi folder utama game (yang berisi Game.exe)")
    p_po.add_argument("po_path", help="Lokasi berkas .po yang sudah disunting")
    p_po.add_argument("--db", default=None, help="Lokasi simpan berkas progres lokal")
    p_po.add_argument(
        "--overwrite-human",
        action="store_true",
        default=False,
        help="Izinkan menimpa suntingan manual sebelumnya",
    )

    sub.add_parser(
        "mcp",
        parents=[sub_flags],
        formatter_class=LokaHelpFormatter,
        help="Jalankan server MCP stdio read-only untuk inspeksi proyek",
    )

    p_delta = sub.add_parser(
        "apply-delta",
        parents=[sub_flags],
        formatter_class=LokaHelpFormatter,
        help="Pasang file patch-delta.json ke folder game versi lain",
    )
    p_delta.add_argument("game_dir", help="Lokasi folder utama game (yang berisi Game.exe)")
    p_delta.add_argument("delta_path", help="Lokasi berkas patch-delta.json")
    p_delta.add_argument(
        "--out", required=True, help="Lokasi tujuan file <NamaGame>_patch_id.zip baru"
    )
    p_delta.add_argument("--font", default=None, help="Berkas font (.ttf/.otf) opsional")
    p_delta.add_argument(
        "--force-fallback-font",
        action="store_true",
        help="Gunakan perkiraan lebar huruf bawaan",
    )

    return parser


def _format_cli_error(
    exc: BaseException,
    *,
    extra_secrets: Sequence[str] | set[str] | None = None,
) -> tuple[str, str, str]:
    """Map exceptions into gamer-friendly Indonesian (title, cause, solution)."""
    msg = _sanitize_cli_text(str(exc), extra_secrets=extra_secrets).strip()
    exc_type = type(exc).__name__

    if isinstance(exc, _MissingApiKeyError):
        return (
            "Kunci API belum terpasang",
            f"Penyedia '{exc.provider}' membutuhkan kunci API ({exc.expected_keys}).",
            (
                f"Siapkan {exc.expected_keys} sebelum menjalankan, pakai '--mode free' "
                "(gratis tanpa kunci API), atau jalankan 'lokarpg web' untuk mengaturnya "
                "lewat browser."
            ),
        )
    if exc_type == "NotMVProjectError":
        return (
            "Folder game tidak dikenali",
            "Folder yang dipilih tidak berisi data RPG Maker MV (www/data/) atau MZ (data/)."
            + (f" ({msg})" if msg else ""),
            "Arahkan ke folder utama game (yang berisi Game.exe), lalu ulangi perintah.",
        )
    if exc_type == "EncryptedOrCorruptDataError":
        return (
            "Data game tidak bisa dibaca",
            f"Berkas data game tampak masih terkunci/terenkripsi atau rusak. ({msg})",
            "Pastikan game sudah diekstrak/didekripsi dan file JSON di folder data/ masih utuh.",
        )
    if isinstance(exc, FileNotFoundError):
        return (
            "File atau folder tidak ditemukan",
            msg or "Lokasi yang diminta tidak ditemukan.",
            (
                'Periksa kembali lokasi dan ejaan nama file/folder (pakai tanda kutip "..." '
                "jika ada spasi)."
            ),
        )
    if exc_type == "CacheSecurityError":
        return (
            "Penyimpanan lokal bermasalah",
            msg or "Gagal mengakses file progres lokal.",
            "Periksa izin folder game atau tentukan lokasi simpan lain dengan '--db'.",
        )
    if exc_type in (
        "AIProfilerError",
        "AIRefusalError",
        "UnsupportedModelStageError",
        "TranslationBackendError",
        "PauseableBackendError",
        "DailyQuotaExhaustedError",
        "PaymentRequiredError",
        "CircuitBreakerOpenError",
    ):
        return (
            "Layanan AI mengalami kendala",
            msg or "Sambungan ke layanan AI terputus atau ditolak.",
            (
                "Periksa koneksi internet dan kunci API Anda, coba model lain, atau lanjutkan "
                "dengan '--mode free' / '--fallback'."
            ),
        )
    if exc_type == "OutputBuildError":
        return (
            "Gagal menyusun file patch",
            msg or "Proses pembuatan file hasil mengalami gangguan.",
            "Pastikan folder data game asli utuh dan folder tujuan bisa ditulisi.",
        )
    if isinstance(exc, (ValueError, TypeError, OSError)):
        return (
            "Perintah atau pengaturan tidak valid",
            msg or "Ada isian perintah yang belum tepat.",
            "Periksa kembali argumen perintah Anda atau jalankan 'lokarpg --help' untuk contoh.",
        )
    return (
        "Terjadi kendala tak terduga",
        msg or "Proses berhenti karena kesalahan sistem.",
        (
            "Ulangi perintah Anda atau jalankan 'lokarpg web'. Tambahkan '-v' bila butuh "
            "catatan rincian."
        ),
    )


def _is_interactive_session() -> bool:
    try:
        return bool(sys.stdin.isatty() and sys.stdout.isatty())
    except Exception:  # noqa: BLE001
        return False


def main(
    argv: Sequence[str] | None = None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> int:
    """CLI entrypoint for `lokarpg` / `mv-id`."""
    safe_configure_stdio()
    raw_args = list(argv) if argv is not None else sys.argv[1:]
    early_quiet = any(tok in ("-q", "--quiet") for tok in raw_args)
    early_verbose = any(tok in ("-v", "--verbose") for tok in raw_args)
    early_no_color = "--no-color" in raw_args
    early_no_progress = "--no-progress" in raw_args
    console = CliConsole(
        no_color=early_no_color,
        quiet=early_quiet,
        verbose=early_verbose,
        no_progress=early_no_progress,
    )

    if not raw_args:
        if _is_interactive_session():
            console.quickstart(__version__)
            return 0
        console.non_tty_usage()
        return 2

    if _should_show_banner(raw_args):
        console.header(__version__)

    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    args._source_explicit = any(
        tok == "--source" or tok.startswith("--source=") for tok in raw_args
    )
    args._jp_entity_mode_explicit = any(
        tok == "--jp-entity-mode" or tok.startswith("--jp-entity-mode=") for tok in raw_args
    )
    console = CliConsole(
        no_color=bool(getattr(args, "no_color", False)),
        quiet=bool(getattr(args, "quiet", False)),
        verbose=bool(getattr(args, "verbose", False)),
        no_progress=bool(getattr(args, "no_progress", False)),
    )

    if args.command == "translate" and args.mode is None and not args.resume:
        parser.error("the following arguments are required: --mode (unless --resume is provided)")

    _ACTIVE_CLI_SECRETS.clear()
    try:
        if args.command in ("scan", "inspect"):
            return _cmd_scan(args)
        if args.command == "translate":
            import asyncio

            _install_cli_secret_redaction_filter()
            return asyncio.run(_run_translate_async(args, transport=transport))
        if args.command == "export":
            return _cmd_export(args)
        if args.command == "import-xlsx":
            return _cmd_import_xlsx(args)
        if args.command == "import-mtool":
            return _cmd_import_mtool(args)
        if args.command == "import-po":
            return _cmd_import_po(args)
        if args.command == "mcp":
            return _cmd_mcp(args)
        if args.command == "apply-delta":
            return _cmd_apply_delta(args)
        if args.command in ("web", "serve"):
            return _cmd_web(args, transport=transport)
    except KeyboardInterrupt:
        if args.command in ("web", "serve"):
            console.status("ok", "Server LokaRPG ditutup dengan aman. Sampai jumpa!")
            return 0
        console.status("warn", "Proses dihentikan oleh pengguna.", to_stderr=True)
        return 130
    except Exception as exc:  # noqa: BLE001
        captured = getattr(exc, "_lokarpg_active_secrets", ())
        active = tuple(dict.fromkeys((*_ACTIVE_CLI_SECRETS, *captured)))
        title, cause, solution = _format_cli_error(exc, extra_secrets=active)
        detail = None
        if console.verbose:
            import traceback

            detail = _sanitize_cli_text(traceback.format_exc(), extra_secrets=active)
        console.error_box(title, cause, solution, detail=detail)
        return 1
    finally:
        _ACTIVE_CLI_SECRETS.clear()

    parser.print_help(sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
