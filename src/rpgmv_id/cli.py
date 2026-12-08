"""End-to-end CLI entrypoint `mv-id` for scan, translate, export, import-xlsx, and delta."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import SecretStr

from rpgmv_id.builder import (
    OutputBuildError,
    apply_delta_patch,
    build_coverage_report,
    build_patch_zip,
    export_delta_patch,
    export_mtool_json,
    export_review_xlsx,
    import_mtool_json,
    import_review_xlsx,
)
from rpgmv_id.cache import TranslationCache, build_cache_key, hash_source_text
from rpgmv_id.inspector import inspect_project
from rpgmv_id.layout import apply_layout
from rpgmv_id.models import (
    AIProviderKind,
    CacheEntry,
    CacheSecurityError,
    CoverageQuarantinedItem,
    EncryptedOrCorruptDataError,
    GameStyleProfile,
    JobUnitStatus,
    NotMVProjectError,
    ParsedProject,
    SystemTranslationReport,
    UnitProgressRecord,
)
from rpgmv_id.parser import extract_project, translate_system_json
from rpgmv_id.qa import run_qa
from rpgmv_id.shield import normalize_for_translation
from rpgmv_id.translators.ai_client import (
    AIProviderConfig,
    AIRefusalError,
    UnsupportedModelStageError,
    estimate_translation_cost,
    sanitize_error_text,
)
from rpgmv_id.translators.ai_translator import AITranslator, translation_items_from_parsed
from rpgmv_id.translators.base import TranslationBackendError
from rpgmv_id.translators.free_google import FreeGoogleTranslator
from rpgmv_id.translators.postedit_id import PostEditor, RegisterKind
from rpgmv_id.translators.profiler import AIProfilerError, GameStyleProfiler

ENV_KEY_BY_PROVIDER: dict[str, tuple[str, ...]] = {
    "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    "deepseek": ("DEEPSEEK_API_KEY",),
    "groq": ("GROQ_API_KEY",),
    "openrouter": ("OPENROUTER_API_KEY",),
    "openai_compat": ("OPENAI_API_KEY",),
    "ollama": (),
}

DEFAULT_MODEL_BY_PROVIDER: dict[AIProviderKind, str] = {
    "gemini": "gemini-2.5-flash-lite",
    "deepseek": "deepseek-flash",
    "groq": "openai/gpt-oss-20b",
    "openrouter": "google/gemini-2.5-flash-lite",
    "openai_compat": "gpt-4o-mini",
    "ollama": "qwen3:8b",
}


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


def _resolve_cached_translations(
    parsed: ParsedProject,
    cache: TranslationCache,
) -> tuple[dict[str, str], list[CoverageQuarantinedItem]]:
    latest_job = cache.get_latest_job_for_project(
        parsed.profile.project_root,
        prefer_completed=True,
    )
    prog_map = cache.get_unit_progress_map(latest_job.job_id) if latest_job else {}
    job_entries = cache.get_translations_batch([rec.cache_key for rec in prog_map.values()])
    human_tm = cache.get_human_edits_by_source_and_bucket()

    translations: dict[str, str] = {}
    quarantined_items: list[CoverageQuarantinedItem] = []

    manual_keys: dict[str, tuple[str, str]] = {}
    for unit in parsed.units:
        if unit.protected_logic or unit.unsupported:
            continue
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
        )
        manual_keys[unit.unit_id] = (k_xlsx, k_mtool)

    manual_batch = cache.get_translations_batch(
        [key for pair in manual_keys.values() for key in pair]
    )

    for unit in parsed.units:
        if unit.protected_logic or unit.unsupported:
            continue
        prog = prog_map.get(unit.unit_id)
        job_entry: CacheEntry | None = job_entries.get(prog.cache_key) if prog else None
        if job_entry is not None and job_entry.origin == "human_edit":
            translations[unit.unit_id] = job_entry.translated_text
            continue

        k_xlsx, k_mtool = manual_keys[unit.unit_id]
        manual_hit = manual_batch.get(k_xlsx) or manual_batch.get(k_mtool)
        if manual_hit is not None:
            translations[unit.unit_id] = manual_hit.translated_text
            continue

        tm_hit = human_tm.get((hash_source_text(unit.source_text), unit.bucket))
        if tm_hit is not None:
            translations[unit.unit_id] = tm_hit.translated_text
            continue

        if prog is not None and prog.status == "skipped":
            translations[unit.unit_id] = unit.source_text
            continue

        if prog is not None and prog.status == "quarantined":
            quarantined_items.append(
                CoverageQuarantinedItem(
                    unit_id=unit.unit_id,
                    file_name=unit.file_name,
                    location=unit.location,
                    reason=prog.error_detail or "quarantined",
                )
            )
            continue

        if job_entry is not None:
            translations[unit.unit_id] = job_entry.translated_text

    return translations, quarantined_items


def _cmd_scan(args: argparse.Namespace) -> int:
    profile = inspect_project(Path(args.game_dir))
    parsed = extract_project(profile)
    provider: AIProviderKind = args.provider
    model_id = args.model or DEFAULT_MODEL_BY_PROVIDER[provider]
    items = translation_items_from_parsed(parsed)
    cost = estimate_translation_cost(items, provider=provider, model_id=model_id)

    summary = {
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
        print(f"Game: {profile.game_title} ({profile.data_dir})")
        print(
            f"Units: {len(items)} | Dialogues: {len(parsed.dialogue_blocks)} | "
            f"Choices: {len(parsed.choice_groups)} | Scrolls: {len(parsed.scroll_blocks)}"
        )
        print(
            f"Estimated AI cost ({provider}/{model_id}): "
            f"${cost.min_usd:.6f} - ${cost.max_usd:.6f} ({cost.input_tokens} in tokens)"
        )
    return 0


async def _run_translate_async(
    args: argparse.Namespace,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> int:
    game_dir = Path(args.game_dir)
    work_dir = _default_work_dir(game_dir)
    db_path = Path(args.db) if args.db else work_dir / "cache.db"
    profile_path = Path(args.profile) if args.profile else work_dir / "style_profile.yaml"

    project_profile = inspect_project(game_dir)
    parsed = extract_project(project_profile)
    items = translation_items_from_parsed(parsed)
    mode: Literal["free", "ai"] = args.mode
    register: RegisterKind | None = args.register
    job_id = f"job-{uuid.uuid4().hex[:12]}"

    ai_cfg: AIProviderConfig | None = None
    if mode == "ai":
        provider: AIProviderKind = args.provider
        model_id = args.model or DEFAULT_MODEL_BY_PROVIDER[provider]
        api_key = _resolve_api_key(provider)
        if provider != "ollama" and args.base_url is None and api_key is None:
            expected = ", ".join(ENV_KEY_BY_PROVIDER.get(provider, ()))
            raise ValueError(
                f"Missing API key environment variable ({expected}) for provider '{provider}'"
            )
        ai_cfg = AIProviderConfig(
            provider=provider,
            model_id=model_id,
            api_key=api_key,
            base_url=args.base_url,
        )

    created_job = False
    with TranslationCache(db_path) as cache:
        try:
            if mode == "free":
                free_register: RegisterKind = register or "santai"
                post_editor = PostEditor(default_register=free_register)
                async with FreeGoogleTranslator(
                    cache=cache,
                    transport=transport,
                    post_editor=post_editor,
                    style_guide_hash=hash_source_text(f"register={free_register}"),
                ) as free_tr:
                    cache.create_job(
                        job_id,
                        project_profile.project_root,
                        mode="free_html",
                        provider=free_tr.provider_name,
                        model_id=free_tr.model_id,
                        config={"mode": "free", "register": free_register},
                        total_units=len(items),
                    )
                    created_job = True
                    key_for_item = {
                        item.unit_id: build_cache_key(
                            mode="free_html",
                            provider=free_tr.provider_name,
                            model_id=free_tr.model_id,
                            prompt_ver=free_tr.prompt_ver,
                            glossary_hash=free_tr.glossary_hash,
                            pronoun_matrix_hash=free_tr.pronoun_matrix_hash,
                            style_guide_hash=free_tr.style_guide_hash,
                            speaker_id=item.speaker,
                            context_bucket=item.bucket,
                            normalized_source=item.source_text,
                        )
                        for item in items
                    }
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
                    batch_res = await free_tr.translate_batch(items)
            else:
                assert ai_cfg is not None
                style_profile = _load_style_profile(profile_path)
                if style_profile is None:
                    profiler = GameStyleProfiler(ai_cfg, transport=transport)
                    style_profile = await profiler.profile_project(parsed)
                    profile_path.parent.mkdir(parents=True, exist_ok=True)
                    style_profile.save_yaml(profile_path)

                async with AITranslator(
                    ai_cfg,
                    style_profile=style_profile,
                    cache=cache,
                    transport=transport,
                    register=register,
                ) as ai_tr:
                    safe_cfg: dict[str, Any] = ai_cfg.to_safe_config()
                    safe_cfg["register"] = register or "profile"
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
                    key_for_item = {}
                    for it in items:
                        eff_speaker = (
                            f"{it.speaker}->{it.addressee}" if it.addressee else it.speaker
                        )
                        key_for_item[it.unit_id] = build_cache_key(
                            mode="ai_cerdas",
                            provider=ai_cfg.provider,
                            model_id=ai_cfg.model_id,
                            prompt_ver=ai_tr.effective_prompt_ver,
                            glossary_hash=style_profile.glossary_hash(),
                            pronoun_matrix_hash=style_profile.pronoun_matrix_hash(),
                            style_guide_hash=style_profile.style_guide_hash(),
                            speaker_id=eff_speaker,
                            context_bucket=it.bucket,
                            normalized_source=it.source_text,
                        )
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
                    batch_res = await ai_tr.translate_batch(items)

            item_by_uid = {it.unit_id: it for it in items}
            progress_updates: list[UnitProgressRecord] = []
            non_skipped_count = 0
            quarantined_count = 0
            for res in batch_res.results:
                it = item_by_uid[res.unit_id]
                is_noise = normalize_for_translation(it.source_text).skip_translation
                if res.quarantined:
                    status: JobUnitStatus = "quarantined"
                    quarantined_count += 1
                    non_skipped_count += 1
                    detail = ",".join(res.qa_flags) if res.qa_flags else "quarantined"
                elif is_noise:
                    status = "skipped"
                    detail = "skip_translation"
                else:
                    status = "translated"
                    non_skipped_count += 1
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
            if non_skipped_count > 0 and quarantined_count == non_skipped_count:
                cache.update_job_status(job_id, "failed")
                print(
                    f"Error: All {non_skipped_count} translatable units quarantined "
                    f"(db={db_path})",
                    file=sys.stderr,
                )
                return 1
            cache.update_job_status(job_id, "completed")
        except BaseException:
            if created_job:
                cache.update_job_status(job_id, "failed")
            raise

    translated_ok = sum(1 for r in batch_res.results if not r.quarantined)
    print(
        f"Translated {translated_ok}/{len(items)} units "
        f"(quarantined={batch_res.stats.get('quarantined', 0)}, db={db_path})"
    )
    return 0


def _cmd_export(args: argparse.Namespace) -> int:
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
    qa_report = run_qa(parsed, plan.translations, style_profile=style_profile)
    quarantined_ids = {q.unit_id for q in quarantined_items}

    any_explicit = any((args.zip, args.delta, args.xlsx, args.report, args.mtool))
    zip_out = (
        Path(args.zip)
        if args.zip
        else (work_dir / "patch-id.zip" if not any_explicit else None)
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
        print(f"Wrote patch ZIP: {zip_out}")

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
        )
        print(f"Wrote review XLSX: {xlsx_path}")

    if args.mtool:
        mtool_path = Path(args.mtool)
        export_mtool_json(parsed, raw_translations, mtool_path)
        print(f"Wrote MTool JSON: {mtool_path}")

    if report_out is not None:
        if sys_report is None:
            with tempfile.TemporaryDirectory() as tmp_dir_str:
                sys_report = translate_system_json(
                    project_profile,
                    output_path=Path(tmp_dir_str) / "System.json",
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


def build_parser() -> argparse.ArgumentParser:
    """Create the `mv-id` CLI parser with scan, translate, export, import, and delta."""
    parser = argparse.ArgumentParser(
        prog="mv-id",
        description="RPG Maker MV EN->ID translation pipeline CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_scan = sub.add_parser("scan", help="Inspect MV project and estimate translation cost")
    p_scan.add_argument("game_dir", help="Path to unpacked RPG Maker MV project root")
    p_scan.add_argument(
        "--provider",
        choices=("gemini", "deepseek", "groq", "openrouter", "openai_compat", "ollama"),
        default="gemini",
    )
    p_scan.add_argument("--model", default=None)
    p_scan.add_argument("--json", action="store_true", help="Print scan summary as JSON")

    p_tr = sub.add_parser("translate", help="Translate extracted units into SQLite cache")
    p_tr.add_argument("game_dir", help="Path to unpacked RPG Maker MV project root")
    p_tr.add_argument("--mode", choices=("free", "ai"), required=True)
    p_tr.add_argument("--register", choices=("santai", "netral", "formal"), default=None)
    p_tr.add_argument(
        "--provider",
        choices=("gemini", "deepseek", "groq", "openrouter", "openai_compat", "ollama"),
        default="gemini",
    )
    p_tr.add_argument("--model", default=None)
    p_tr.add_argument("--base-url", default=None)
    p_tr.add_argument("--db", default=None)
    p_tr.add_argument("--profile", default=None)

    p_exp = sub.add_parser("export", help="Run layout + QA and export patch ZIP/delta/XLSX/report")
    p_exp.add_argument("game_dir", help="Path to unpacked RPG Maker MV project root")
    p_exp.add_argument("--db", default=None)
    p_exp.add_argument("--profile", default=None)
    p_exp.add_argument("--zip", default=None)
    p_exp.add_argument("--delta", default=None)
    p_exp.add_argument("--xlsx", default=None)
    p_exp.add_argument("--report", default=None)
    p_exp.add_argument("--mtool", default=None)
    p_exp.add_argument("--font", default=None)
    p_exp.add_argument("--force-fallback-font", action="store_true")

    p_imp = sub.add_parser("import-xlsx", help="Import human-edited review XLSX into cache")
    p_imp.add_argument("game_dir", help="Path to unpacked RPG Maker MV project root")
    p_imp.add_argument("xlsx_path", help="Path to edited review .xlsx file")
    p_imp.add_argument("--db", default=None)

    p_mtool = sub.add_parser("import-mtool", help="Import edited MTool ManualTransFile.json")
    p_mtool.add_argument("game_dir", help="Path to unpacked RPG Maker MV project root")
    p_mtool.add_argument("mtool_path", help="Path to ManualTransFile.json")
    p_mtool.add_argument("--db", default=None)

    p_delta = sub.add_parser("apply-delta", help="Apply community delta JSON to build patch ZIP")
    p_delta.add_argument("game_dir", help="Path to unpacked RPG Maker MV project root")
    p_delta.add_argument("delta_path", help="Path to patch-delta.json")
    p_delta.add_argument("--out", required=True, help="Output patch-id.zip path")
    p_delta.add_argument("--font", default=None)
    p_delta.add_argument("--force-fallback-font", action="store_true")

    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> int:
    """CLI entrypoint for `mv-id`."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        if args.command == "scan":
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
        OSError,
    ) as exc:
        print(f"Error: {sanitize_error_text(str(exc))}", file=sys.stderr)
        return 1

    parser.print_help(sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
