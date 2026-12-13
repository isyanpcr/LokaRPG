"""Background translation job orchestration, pause/resume/cancel control, and SSE streaming."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import uuid
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import httpx

from lokarpg.core.builder import (
    build_coverage_report,
    build_patch_zip,
    export_delta_patch,
    export_mtool_json,
    export_review_xlsx,
    import_review_xlsx,
    resolve_cached_translations,
)
from lokarpg.core.cache import TranslationCache, build_cache_key, hash_source_text
from lokarpg.core.layout import apply_layout
from lokarpg.core.models import (
    AIProviderKind,
    CostEstimate,
    GameStyleProfile,
    JobSnapshot,
    ParsedProject,
    ProjectProfile,
    SystemTranslationReport,
    TranslationItem,
    UnitProgressRecord,
    WebJobStatus,
    WebJobSummary,
    WebPreviewSample,
    WebQAFlaggedItem,
    WebScanSummary,
)
from lokarpg.core.qa import run_qa
from lokarpg.core.shield import normalize_for_translation
from lokarpg.engines.rm_json.inspector import inspect_project
from lokarpg.engines.rm_json.parser import extract_project
from lokarpg.l10n.en_id.postedit import PostEditor, RegisterKind
from lokarpg.translators.ai_client import (
    DEFAULT_MODEL_BY_PROVIDER,
    AIProviderConfig,
    estimate_translation_cost,
    sanitize_error_text,
)
from lokarpg.translators.ai_translator import AITranslator, translation_items_from_parsed
from lokarpg.translators.base import DailyQuotaExhaustedError
from lokarpg.translators.free_google import FreeGoogleTranslator
from lokarpg.translators.profiler import GameStyleProfiler
from lokarpg.web.security import CredentialStore, safe_extract_zip

ArtifactKind = Literal["zip", "delta", "xlsx", "report", "mtool"]

_TERMINAL_STATUSES: frozenset[WebJobStatus] = frozenset({"completed", "cancelled", "failed"})
_ACTIVE_STATUSES: frozenset[WebJobStatus] = frozenset({"queued", "running", "paused"})

_ARTIFACT_META: dict[ArtifactKind, tuple[str, str]] = {
    "zip": ("patch-id.zip", "application/zip"),
    "delta": ("patch-delta.json", "application/json"),
    "xlsx": (
        "review.xlsx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ),
    "report": ("coverage_report.json", "application/json"),
    "mtool": ("ManualTransFile.json", "application/json"),
}


class ScanNotFoundError(LookupError):
    """Raised when a referenced `scan_id` does not exist."""


class JobNotFoundError(LookupError):
    """Raised when a referenced `job_id` does not exist."""


class JobConflictError(RuntimeError):
    """Raised when an operation conflicts with the job's current lifecycle state."""


@dataclass
class _WorkspaceEntry:
    scan_id: str
    project_root: Path
    profile: ProjectProfile
    parsed: ParsedProject
    items: tuple[TranslationItem, ...]
    work_dir: Path
    db_path: Path
    style_profile_path: Path
    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    summary: WebScanSummary | None = None


@dataclass
class _ManagedJob:
    workspace: _WorkspaceEntry
    snapshot: JobSnapshot
    mode: Literal["free", "ai"]
    provider: AIProviderKind
    model_id: str
    register: RegisterKind | None
    base_url: str | None
    style_profile: GameStyleProfile | None
    artifact_dir: Path
    pause_event: asyncio.Event = field(default_factory=asyncio.Event)
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    subscribers: set[asyncio.Queue[tuple[str, str]]] = field(default_factory=set)
    artifact_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    artifact_paths: dict[str, Path] = field(default_factory=dict)
    summary: WebJobSummary | None = None
    task: asyncio.Task[None] | None = None


def _extract_retry_count(stats: dict[str, int]) -> int:
    return (
        stats.get("fallback_tier2", 0)
        + stats.get("fallback_tier3", 0)
        + stats.get("rate_limit_retries", 0)
        + stats.get("retries", 0)
    )


def _chunk_translation_items(
    items: list[TranslationItem],
    *,
    max_chunk_items: int = 20,
) -> list[list[TranslationItem]]:
    """Group items along `(file_name, event_id)` scene boundaries for clean chunked control."""
    if not items:
        return []

    scene_groups: list[list[TranslationItem]] = []
    cur_group: list[TranslationItem] = []
    cur_scene: tuple[str, str | None] | None = None

    for item in items:
        scene = (item.file_name, item.event_id)
        if cur_scene is not None and scene != cur_scene:
            scene_groups.append(cur_group)
            cur_group = [item]
        else:
            cur_group.append(item)
        cur_scene = scene
    if cur_group:
        scene_groups.append(cur_group)

    chunks: list[list[TranslationItem]] = []
    cur_chunk: list[TranslationItem] = []
    for grp in scene_groups:
        if cur_chunk and len(cur_chunk) + len(grp) > max_chunk_items:
            chunks.append(cur_chunk)
            cur_chunk = list(grp)
        else:
            cur_chunk.extend(grp)
    if cur_chunk:
        chunks.append(cur_chunk)
    return chunks


class JobManager:
    """Decoupled async job orchestrator keeping translations alive across SSE reconnects."""

    def __init__(
        self,
        *,
        credential_store: CredentialStore | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        keepalive_interval: float = 15.0,
    ) -> None:
        self.credential_store = credential_store or CredentialStore()
        self.transport = transport
        self.keepalive_interval = max(0.01, keepalive_interval)
        self._workspaces: dict[str, _WorkspaceEntry] = {}
        self._jobs: dict[str, _ManagedJob] = {}
        self._shutting_down = False

    def _get_workspace(self, scan_id: str) -> _WorkspaceEntry:
        ws = self._workspaces.get(scan_id)
        if ws is None:
            raise ScanNotFoundError(f"Unknown scan_id: {scan_id}")
        return ws

    def _get_job(self, job_id: str) -> _ManagedJob:
        job = self._jobs.get(job_id)
        if job is None:
            raise JobNotFoundError(f"Unknown job_id: {job_id}")
        return job

    def _broadcast(self, job: _ManagedJob, event_name: str, snapshot: JobSnapshot) -> None:
        job.snapshot = snapshot
        payload = snapshot.model_dump_json()
        for queue in tuple(job.subscribers):
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait((event_name, payload))
            except asyncio.QueueFull:
                pass

    def _update_snapshot(
        self,
        job: _ManagedJob,
        event_name: str = "snapshot",
        **changes: Any,
    ) -> None:
        updated = job.snapshot.model_copy(update=changes)
        self._broadcast(job, event_name, updated)

    async def register_scan(
        self,
        *,
        project_path: Path | None = None,
        zip_bytes: bytes | None = None,
        provider: AIProviderKind = "gemini",
        model_id: str | None = None,
    ) -> WebScanSummary:
        """Inspect an unpacked MV directory or uploaded `data.zip` and register its scan."""
        if (project_path is None) == (zip_bytes is None):
            raise ValueError("Provide exactly one of `project_path` or uploaded `zip_bytes`")

        temp_dir: tempfile.TemporaryDirectory[str] | None = None
        if zip_bytes is not None:
            temp_dir = tempfile.TemporaryDirectory(
                prefix="mv-id-scan-",
                ignore_cleanup_errors=True,
            )
            root = Path(temp_dir.name)
            try:
                await asyncio.to_thread(safe_extract_zip, zip_bytes, root)
            except BaseException:
                temp_dir.cleanup()
                raise
        else:
            assert project_path is not None
            if not str(project_path).strip():
                raise ValueError("Project path must not be empty")
            root = project_path.resolve()

        resolved_model = model_id or DEFAULT_MODEL_BY_PROVIDER[provider]

        def _inspect_sync() -> tuple[
            ProjectProfile, ParsedProject, list[TranslationItem], CostEstimate
        ]:
            prof = inspect_project(root)
            prs = extract_project(prof)
            itms = translation_items_from_parsed(prs)
            cst = estimate_translation_cost(itms, provider=provider, model_id=resolved_model)
            return prof, prs, itms, cst

        try:
            profile, parsed, items, cost = await asyncio.to_thread(_inspect_sync)
        except BaseException:
            if temp_dir is not None:
                temp_dir.cleanup()
            raise

        work_dir = profile.project_root / ".rpgmv_id"
        style_path = work_dir / "style_profile.yaml"
        existing_yaml: str | None = None
        if style_path.is_file():
            existing_yaml = await asyncio.to_thread(style_path.read_text, encoding="utf-8")

        scan_id = f"scan-{uuid.uuid4().hex[:12]}"
        layout_kind = profile.data_dir.relative_to(profile.project_root).as_posix()
        protected_count = sum(1 for u in parsed.units if u.protected_logic) + len(
            parsed.logic_scan.occurrences
        )
        speaker_name_units = sum(
            1 for b in parsed.dialogue_blocks if b.speaker_name_unit_id is not None
        )
        self._workspaces[scan_id] = _WorkspaceEntry(
            scan_id=scan_id,
            project_root=profile.project_root,
            profile=profile,
            parsed=parsed,
            items=tuple(items),
            work_dir=work_dir,
            db_path=work_dir / "cache.db",
            style_profile_path=style_path,
            temp_dir=temp_dir,
        )
        summary = WebScanSummary(
            scan_id=scan_id,
            game_title=profile.game_title,
            engine=profile.engine,
            engine_display_name=profile.engine_display_name,
            project_root=str(profile.project_root),
            data_dir=str(profile.data_dir),
            layout_kind=layout_kind,
            translatable_units=len(items),
            dialogue_blocks=len(parsed.dialogue_blocks),
            choice_groups=len(parsed.choice_groups),
            scroll_blocks=len(parsed.scroll_blocks),
            display_names_count=len(parsed.display_names),
            protected_logic_count=protected_count,
            untouched_logic_total=parsed.logic_scan.untouched_english_like_total,
            speaker_name_units=speaker_name_units,
            mz_plugin_commands_skipped=parsed.logic_scan.mz_plugin_command_count,
            encrypted_asset_count=profile.encrypted_asset_count,
            active_plugins=profile.plugins.active_plugins,
            provider=provider,
            model_id=resolved_model,
            estimated_cost=cost,
            style_profile_yaml=existing_yaml,
        )
        self._workspaces[scan_id].summary = summary
        return summary

    async def get_scan_summary(self, scan_id: str) -> WebScanSummary:
        """Return a registered WebScanSummary, refreshing any saved style profile YAML."""
        ws = self._get_workspace(scan_id)
        assert ws.summary is not None
        latest_yaml = ws.summary.style_profile_yaml
        if ws.style_profile_path.is_file():
            latest_yaml = await asyncio.to_thread(
                ws.style_profile_path.read_text,
                encoding="utf-8",
            )
        return ws.summary.model_copy(update={"style_profile_yaml": latest_yaml})

    def list_jobs(self) -> list[JobSnapshot]:
        """Return snapshots ordered from most recently created to oldest."""
        return [job.snapshot for job in reversed(list(self._jobs.values()))]

    async def estimate_cost(
        self,
        *,
        scan_id: str,
        provider: AIProviderKind = "gemini",
        model_id: str | None = None,
    ) -> CostEstimate:
        """Re-compute AI cost estimate cleanly for any selected provider/model preset."""
        ws = self._get_workspace(scan_id)
        resolved_model = model_id or DEFAULT_MODEL_BY_PROVIDER[provider]
        return await asyncio.to_thread(
            estimate_translation_cost,
            ws.items,
            provider=provider,
            model_id=resolved_model,
        )

    def _build_ai_config(
        self,
        provider: AIProviderKind,
        model_id: str | None,
        base_url: str | None,
    ) -> AIProviderConfig:
        resolved_model = model_id or DEFAULT_MODEL_BY_PROVIDER[provider]
        clean_base_url = (
            (base_url.strip() or None)
            if base_url is not None and provider in ("ollama", "openai_compat")
            else None
        )
        api_key = self.credential_store.get_key(provider)
        if provider not in ("ollama", "openai_compat") and api_key is None:
            raise ValueError(f"Missing API key credentials for provider '{provider}'")
        return AIProviderConfig(
            provider=provider,
            model_id=resolved_model,
            api_key=api_key,
            base_url=clean_base_url,
        )

    async def run_profiler(
        self,
        *,
        scan_id: str,
        provider: AIProviderKind = "gemini",
        model_id: str | None = None,
        base_url: str | None = None,
    ) -> GameStyleProfile:
        """Run Stage 1 Auto-Profiler for a scanned workspace and persist `style_profile.yaml`."""
        ws = self._get_workspace(scan_id)
        ai_cfg = self._build_ai_config(provider, model_id, base_url)
        profiler = GameStyleProfiler(ai_cfg, transport=self.transport)
        profile = await profiler.profile_project(ws.parsed)

        def _save_sync() -> None:
            ws.style_profile_path.parent.mkdir(parents=True, exist_ok=True)
            profile.save_yaml(ws.style_profile_path)

        await asyncio.to_thread(_save_sync)
        return profile

    async def start_job(
        self,
        *,
        scan_id: str,
        mode: Literal["free", "ai"],
        register: RegisterKind | None = None,
        provider: AIProviderKind = "gemini",
        model_id: str | None = None,
        base_url: str | None = None,
        profile_yaml: str | None = None,
    ) -> JobSnapshot:
        """Launch a decoupled background translation job and return its initial snapshot."""
        if self._shutting_down:
            raise JobConflictError("Server is shutting down")
        ws = self._get_workspace(scan_id)
        items = await asyncio.to_thread(translation_items_from_parsed, ws.parsed)

        if mode == "free":
            resolved_model = "clients5+gtx"
            eff_provider: AIProviderKind = "gemini"
            eff_provider_label = "google_free"
        else:
            ai_cfg = self._build_ai_config(provider, model_id, base_url)
            resolved_model = ai_cfg.model_id
            eff_provider = provider
            eff_provider_label = provider

        parsed_profile: GameStyleProfile | None = None
        if profile_yaml is not None and profile_yaml.strip():
            parsed_profile = GameStyleProfile.from_yaml(profile_yaml)

            def _save_edited() -> None:
                ws.style_profile_path.parent.mkdir(parents=True, exist_ok=True)
                parsed_profile.save_yaml(ws.style_profile_path)

            await asyncio.to_thread(_save_edited)
        elif ws.style_profile_path.is_file():
            parsed_profile = await asyncio.to_thread(
                GameStyleProfile.load_yaml,
                ws.style_profile_path,
            )

        job_id = f"job-{uuid.uuid4().hex[:12]}"
        snapshot = JobSnapshot(
            job_id=job_id,
            scan_id=scan_id,
            mode=mode,
            provider=eff_provider_label,
            model_id=resolved_model,
            style_register=register,
            status="queued",
            total_units=len(items),
        )
        job = _ManagedJob(
            workspace=ws,
            snapshot=snapshot,
            mode=mode,
            provider=eff_provider,
            model_id=resolved_model,
            register=register,
            base_url=base_url,
            style_profile=parsed_profile,
            artifact_dir=ws.work_dir / "web_exports" / job_id,
        )
        job.pause_event.set()
        self._jobs[job_id] = job
        job.task = asyncio.create_task(self._run_job(job, items), name=f"mv-id-{job_id}")
        return snapshot

    async def _await_pause_gate(self, job: _ManagedJob, cache: TranslationCache) -> bool:
        """Pause cleanly between chunks; return True if cancelled before next chunk."""
        if job.cancel_event.is_set():
            return True
        if not job.pause_event.is_set():
            await asyncio.to_thread(cache.update_job_status, job.snapshot.job_id, "paused")
            self._update_snapshot(job, status="paused")
            await job.pause_event.wait()
            if job.cancel_event.is_set():
                return True
            await asyncio.to_thread(cache.update_job_status, job.snapshot.job_id, "running")
            self._update_snapshot(job, status="running")
        return job.cancel_event.is_set()

    async def _wait_for_breaker_cooldown(
        self,
        job: _ManagedJob,
        backend: Any,
        cache: TranslationCache,
    ) -> bool:
        """Wait out an open circuit-breaker cooldown cooperatively; return True if cancelled."""
        breaker = getattr(backend, "circuit_breaker", None)
        if breaker is None:
            return job.cancel_event.is_set()
        while breaker.state == "open":
            if await self._await_pause_gate(job, cache):
                return True
            remaining = breaker.remaining_cooldown_seconds()
            if remaining <= 0:
                break
            await asyncio.sleep(min(0.25, remaining))
        return await self._await_pause_gate(job, cache)

    def _build_artifacts_sync(self, job: _ManagedJob) -> None:
        ws = job.workspace
        with TranslationCache(ws.db_path) as cache:
            raw_translations, quarantined_items = resolve_cached_translations(
                ws.parsed,
                cache,
                job_id=job.snapshot.job_id,
            )

        plan = apply_layout(ws.parsed, raw_translations)
        qa_report = run_qa(ws.parsed, plan.translations, style_profile=job.style_profile)
        quarantined_ids = {q.unit_id for q in quarantined_items}

        job.artifact_dir.mkdir(parents=True, exist_ok=True)
        zip_path = job.artifact_dir / "patch-id.zip"
        delta_path = job.artifact_dir / "patch-delta.json"
        xlsx_path = job.artifact_dir / "review.xlsx"
        mtool_path = job.artifact_dir / "ManualTransFile.json"
        report_path = job.artifact_dir / "coverage_report.json"

        _, manifest = build_patch_zip(ws.parsed, raw_translations, zip_path, layout_plan=plan)
        sys_data = manifest.get("system_report")
        sys_report = (
            SystemTranslationReport.model_validate(sys_data) if isinstance(sys_data, dict) else None
        )
        export_delta_patch(ws.parsed, raw_translations, delta_path)
        export_review_xlsx(
            ws.parsed,
            raw_translations,
            xlsx_path,
            qa_report=qa_report,
            quarantined_unit_ids=quarantined_ids,
        )
        export_mtool_json(ws.parsed, raw_translations, mtool_path)
        cov = build_coverage_report(
            ws.parsed,
            plan.translations,
            qa_report=qa_report,
            quarantined_items=quarantined_items,
            system_report=sys_report,
            layout_report=plan.report,
        )
        cov_json = json.dumps(cov.model_dump(mode="json"), ensure_ascii=False, indent=2)
        fd, tmp_rep = tempfile.mkstemp(prefix=".coverage.", suffix=".tmp", dir=job.artifact_dir)
        tmp_rep_path = Path(tmp_rep)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
                handle.write(cov_json)
            os.replace(tmp_rep_path, report_path)
        finally:
            tmp_rep_path.unlink(missing_ok=True)

        job.artifact_paths = {
            "zip": zip_path,
            "delta": delta_path,
            "xlsx": xlsx_path,
            "mtool": mtool_path,
            "report": report_path,
        }
        units_by_id = {u.unit_id: u for u in ws.parsed.units}
        qa_items: list[WebQAFlaggedItem] = []
        for uid, flags in qa_report.unit_flags.items():
            unit = units_by_id.get(uid)
            if unit is None:
                continue
            qa_items.append(
                WebQAFlaggedItem(
                    unit_id=uid,
                    file_name=unit.file_name,
                    location=unit.location,
                    flags=flags,
                    source_en=unit.source_text,
                    translation_id=raw_translations.get(uid, ""),
                )
            )
            if len(qa_items) >= 100:
                break

        previews: list[WebPreviewSample] = []
        for unit in ws.parsed.units:
            if unit.protected_logic or unit.unsupported or unit.unit_id not in raw_translations:
                continue
            previews.append(
                WebPreviewSample(
                    unit_id=unit.unit_id,
                    file_name=unit.file_name,
                    speaker=unit.speaker,
                    bucket=unit.bucket,
                    source_en=unit.source_text,
                    translation_id=raw_translations[unit.unit_id],
                    flags=qa_report.unit_flags.get(unit.unit_id, ()),
                )
            )
            if len(previews) >= 25:
                break

        job.summary = WebJobSummary(
            job_id=job.snapshot.job_id,
            coverage=cov,
            qa_flagged_items=tuple(qa_items),
            preview_samples=tuple(previews),
        )
        job.snapshot = job.snapshot.model_copy(
            update={
                "qa_flagged_units": qa_report.total_flagged,
                "artifacts_ready": True,
                "artifacts_dirty": False,
            }
        )

    async def _run_job(self, job: _ManagedJob, items: list[TranslationItem]) -> None:
        ws = job.workspace
        job_id = job.snapshot.job_id
        cache: TranslationCache | None = None
        created_in_db = False

        try:
            cache = await asyncio.to_thread(TranslationCache, ws.db_path)
            self._update_snapshot(job, status="running")

            if job.mode == "free":
                free_reg: RegisterKind = job.register or "santai"
                translator_ctx = FreeGoogleTranslator(
                    cache=cache,
                    transport=self.transport,
                    post_editor=PostEditor(default_register=free_reg),
                    style_guide_hash=hash_source_text(f"register={free_reg}"),
                )
                cfg_meta: dict[str, Any] = {"mode": "free", "register": free_reg}
                db_mode = "free_html"

                def key_builder(it: TranslationItem) -> str:
                    return build_cache_key(
                        mode="free_html",
                        provider=translator_ctx.provider_name,
                        model_id=translator_ctx.model_id,
                        prompt_ver=translator_ctx.prompt_ver,
                        glossary_hash=translator_ctx.glossary_hash,
                        pronoun_matrix_hash=translator_ctx.pronoun_matrix_hash,
                        style_guide_hash=translator_ctx.style_guide_hash,
                        speaker_id=it.speaker,
                        context_bucket=it.bucket,
                        normalized_source=it.source_text,
                    )
            else:
                ai_cfg = self._build_ai_config(job.provider, job.model_id, job.base_url)
                if job.style_profile is None:
                    profiler = GameStyleProfiler(ai_cfg, transport=self.transport)
                    job.style_profile = await profiler.profile_project(ws.parsed)
                    if job.cancel_event.is_set():
                        self._update_snapshot(job, status="cancelled")
                        return

                    def _save_prof() -> None:
                        assert job.style_profile is not None
                        ws.style_profile_path.parent.mkdir(parents=True, exist_ok=True)
                        job.style_profile.save_yaml(ws.style_profile_path)

                    await asyncio.to_thread(_save_prof)

                ai_translator = AITranslator(
                    ai_cfg,
                    style_profile=job.style_profile,
                    cache=cache,
                    transport=self.transport,
                    register=job.register,
                )
                translator_ctx = ai_translator
                cfg_meta = ai_cfg.to_safe_config()
                cfg_meta["register"] = job.register or "profile"
                db_mode = "ai_cerdas"
                style_prof = job.style_profile

                def key_builder(it: TranslationItem) -> str:
                    return build_cache_key(
                        mode="ai_cerdas",
                        provider=ai_cfg.provider,
                        model_id=ai_cfg.model_id,
                        prompt_ver=ai_translator.effective_prompt_ver,
                        glossary_hash=style_prof.glossary_hash(),
                        pronoun_matrix_hash=style_prof.pronoun_matrix_hash(),
                        style_guide_hash=style_prof.style_guide_hash(),
                        speaker_id=f"{it.speaker}->{it.addressee}" if it.addressee else it.speaker,
                        context_bucket=it.bucket,
                        normalized_source=it.source_text,
                    )

            key_for_item = {it.unit_id: key_builder(it) for it in items}

            def _init_db_job() -> None:
                assert cache is not None
                cache.create_job(
                    job_id,
                    ws.project_root,
                    mode=db_mode,
                    provider=job.snapshot.provider,
                    model_id=job.snapshot.model_id,
                    config=cfg_meta,
                    total_units=len(items),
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

            await asyncio.to_thread(_init_db_job)
            created_in_db = True

            chunks = _chunk_translation_items(items)
            completed = 0
            translated = 0
            quarantined = 0
            skipped = 0
            cache_hits = 0
            retries = 0
            cooldown_waits_used = 0
            max_cooldown_waits = 6

            async with translator_ctx as backend:
                breaker = getattr(backend, "circuit_breaker", None)
                for chunk in chunks:
                    if await self._await_pause_gate(job, cache):
                        await asyncio.to_thread(cache.update_job_status, job_id, "cancelled")
                        self._update_snapshot(job, status="cancelled")
                        return

                    if (
                        breaker is not None
                        and breaker.state == "open"
                        and cooldown_waits_used < max_cooldown_waits
                    ):
                        cooldown_waits_used += 1
                        if await self._wait_for_breaker_cooldown(job, backend, cache):
                            await asyncio.to_thread(cache.update_job_status, job_id, "cancelled")
                            self._update_snapshot(job, status="cancelled")
                            return

                    while True:
                        try:
                            chunk_res = await backend.translate_batch(chunk)
                            break
                        except DailyQuotaExhaustedError as exc:
                            job.pause_event.clear()
                            await asyncio.to_thread(cache.update_job_status, job_id, "paused")
                            self._update_snapshot(
                                job,
                                status="paused",
                                error=sanitize_error_text(str(exc)),
                            )
                            await job.pause_event.wait()
                            if job.cancel_event.is_set():
                                await asyncio.to_thread(
                                    cache.update_job_status, job_id, "cancelled"
                                )
                                self._update_snapshot(job, status="cancelled")
                                return
                            await asyncio.to_thread(cache.update_job_status, job_id, "running")
                            self._update_snapshot(job, status="running", error=None)
                    cache_hits += chunk_res.stats.get("cache_hits", 0)
                    retries += _extract_retry_count(chunk_res.stats)
                    merged_results = {res.unit_id: res for res in chunk_res.results}

                    if (
                        breaker is not None
                        and breaker.state == "open"
                        and cooldown_waits_used < max_cooldown_waits
                    ):
                        item_map = {it.unit_id: it for it in chunk}
                        retry_items = [
                            item_map[res.unit_id]
                            for res in chunk_res.results
                            if res.quarantined
                            and not normalize_for_translation(
                                item_map[res.unit_id].source_text
                            ).skip_translation
                        ]
                        if retry_items:
                            cooldown_waits_used += 1
                            if await self._wait_for_breaker_cooldown(job, backend, cache):
                                await asyncio.to_thread(
                                    cache.update_job_status, job_id, "cancelled"
                                )
                                self._update_snapshot(job, status="cancelled")
                                return
                            retry_res = await backend.translate_batch(retry_items)
                            cache_hits += retry_res.stats.get("cache_hits", 0)
                            retries += 1 + _extract_retry_count(retry_res.stats)
                            for retry_item_res in retry_res.results:
                                merged_results[retry_item_res.unit_id] = retry_item_res

                    updates: list[UnitProgressRecord] = []

                    for it in chunk:
                        res = merged_results[it.unit_id]
                        is_noise = normalize_for_translation(it.source_text).skip_translation
                        if res.quarantined:
                            u_status: Literal["translated", "quarantined", "skipped"] = (
                                "quarantined"
                            )
                            quarantined += 1
                            detail = ",".join(res.qa_flags) if res.qa_flags else "quarantined"
                        elif is_noise:
                            u_status = "skipped"
                            skipped += 1
                            detail = "skip_translation"
                        else:
                            u_status = "translated"
                            translated += 1
                            detail = None
                        completed += 1
                        updates.append(
                            UnitProgressRecord(
                                job_id=job_id,
                                unit_id=it.unit_id,
                                file_name=it.file_name,
                                cache_key=key_for_item[it.unit_id],
                                status=u_status,
                                error_detail=detail,
                            )
                        )

                    await asyncio.to_thread(cache.mark_unit_progress, updates)
                    self._update_snapshot(
                        job,
                        event_name="progress",
                        completed_units=completed,
                        translated_units=translated,
                        quarantined_units=quarantined,
                        skipped_units=skipped,
                        cache_hits=cache_hits,
                        retries=retries,
                        current_file=chunk[-1].file_name,
                    )

                    if await self._await_pause_gate(job, cache):
                        await asyncio.to_thread(cache.update_job_status, job_id, "cancelled")
                        self._update_snapshot(job, status="cancelled")
                        return

            non_skipped = translated + quarantined
            if non_skipped > 0 and translated == 0:
                await asyncio.to_thread(cache.update_job_status, job_id, "failed")
                self._update_snapshot(
                    job,
                    status="failed",
                    error=f"All {non_skipped} translatable units quarantined",
                )
                return

            if job.cancel_event.is_set():
                await asyncio.to_thread(cache.update_job_status, job_id, "cancelled")
                self._update_snapshot(job, status="cancelled")
                return

            async with job.artifact_lock:
                await asyncio.to_thread(self._build_artifacts_sync, job)
            final_status: WebJobStatus = "cancelled" if job.cancel_event.is_set() else "completed"
            await asyncio.to_thread(cache.update_job_status, job_id, final_status)
            self._update_snapshot(job, status=final_status)
        except asyncio.CancelledError:
            if cache is not None and created_in_db:
                await asyncio.to_thread(cache.update_job_status, job_id, "cancelled")
            self._update_snapshot(job, status="cancelled")
        except Exception as exc:  # noqa: BLE001
            if cache is not None and created_in_db:
                await asyncio.to_thread(cache.update_job_status, job_id, "failed")
            self._update_snapshot(job, status="failed", error=sanitize_error_text(str(exc)))
        finally:
            if cache is not None:
                await asyncio.to_thread(cache.close)

    def pause_job(self, job_id: str) -> JobSnapshot:
        """Request cooperative pause after the active batch chunk finishes."""
        job = self._get_job(job_id)
        if job.snapshot.status in _TERMINAL_STATUSES:
            raise JobConflictError(f"Cannot pause job in status {job.snapshot.status!r}")
        job.pause_event.clear()
        return job.snapshot

    def resume_job(self, job_id: str) -> JobSnapshot:
        """Resume a paused job."""
        job = self._get_job(job_id)
        if job.snapshot.status in _TERMINAL_STATUSES:
            raise JobConflictError(f"Cannot resume job in status {job.snapshot.status!r}")
        job.pause_event.set()
        return job.snapshot

    def cancel_job(self, job_id: str) -> JobSnapshot:
        """Cooperatively cancel an active or paused job without deadlocking."""
        job = self._get_job(job_id)
        if job.snapshot.status in _TERMINAL_STATUSES:
            return job.snapshot
        job.cancel_event.set()
        job.pause_event.set()
        return job.snapshot

    def get_snapshot(self, job_id: str) -> JobSnapshot:
        """Return the latest immutable JobSnapshot for a job."""
        return self._get_job(job_id).snapshot

    async def subscribe(self, job_id: str) -> AsyncIterator[tuple[str, str]]:
        """Yield initial snapshot, incremental updates, and keepalive pings for SSE."""
        job = self._get_job(job_id)
        queue: asyncio.Queue[tuple[str, str]] = asyncio.Queue(maxsize=64)
        job.subscribers.add(queue)
        try:
            initial_snap = job.snapshot
            yield ("snapshot", initial_snap.model_dump_json())
            if initial_snap.status in _TERMINAL_STATUSES:
                return

            while True:
                try:
                    event_name, payload = await asyncio.wait_for(
                        queue.get(),
                        timeout=self.keepalive_interval,
                    )
                    yield (event_name, payload)
                    if job.snapshot.status in _TERMINAL_STATUSES and queue.empty():
                        return
                except TimeoutError:
                    yield ("keepalive", "")
                    if job.snapshot.status in _TERMINAL_STATUSES:
                        yield ("snapshot", job.snapshot.model_dump_json())
                        return
        finally:
            job.subscribers.discard(queue)

    async def import_xlsx_for_job(self, job_id: str, xlsx_bytes: bytes) -> int:
        """Import edited `.xlsx` rows as `human_edit` and invalidate cached export artifacts."""
        job = self._get_job(job_id)
        if job.snapshot.status in _ACTIVE_STATUSES:
            raise JobConflictError("Cannot import XLSX while translation job is active")

        ws = job.workspace

        def _import_sync() -> int:
            with tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False) as tmp_f:
                tmp_path = Path(tmp_f.name)
                tmp_path.write_bytes(xlsx_bytes)
            try:
                with TranslationCache(ws.db_path) as cache:
                    return import_review_xlsx(
                        tmp_path,
                        cache,
                        parsed=ws.parsed,
                        allow_overwrite_human=True,
                    )
            finally:
                tmp_path.unlink(missing_ok=True)

        affected_jobs = [
            target
            for target in self._jobs.values()
            if target is job
            or (target.workspace.db_path == ws.db_path and target.snapshot.artifacts_ready)
        ]
        affected_jobs.sort(key=lambda item: item.snapshot.job_id)

        async with AsyncExitStack() as stack:
            for target_job in affected_jobs:
                await stack.enter_async_context(target_job.artifact_lock)
            imported = await asyncio.to_thread(_import_sync)
            for target_job in affected_jobs:
                self._update_snapshot(target_job, artifacts_dirty=True)
            return imported

    async def get_artifact_path(
        self,
        job_id: str,
        artifact: ArtifactKind,
    ) -> tuple[Path, str, str]:
        """Return `(path, filename, media_type)` rebuilding dirty artifacts cleanly if needed."""
        job = self._get_job(job_id)
        if job.snapshot.status in _ACTIVE_STATUSES or job.snapshot.status == "failed":
            raise JobConflictError(
                f"Artifacts unavailable while job is in status {job.snapshot.status!r}"
            )

        async with job.artifact_lock:
            if (
                not job.snapshot.artifacts_ready
                or job.snapshot.artifacts_dirty
                or artifact not in job.artifact_paths
                or not job.artifact_paths[artifact].is_file()
            ):
                await asyncio.to_thread(self._build_artifacts_sync, job)
                self._broadcast(job, "snapshot", job.snapshot)

        filename, media_type = _ARTIFACT_META[artifact]
        artifact_root = os.path.normpath(str(job.artifact_dir.resolve()))
        resolved_artifact = job.artifact_paths[artifact].resolve()
        resolved_str = os.path.normpath(str(resolved_artifact))
        if os.path.commonpath([artifact_root, resolved_str]) != artifact_root:
            raise JobConflictError("Resolved artifact path escaped job artifact directory")
        return resolved_artifact, filename, media_type

    async def get_job_summary(self, job_id: str) -> WebJobSummary:
        """Return structured coverage report, QA flags, and EN->ID sample preview rows."""
        job = self._get_job(job_id)
        if job.snapshot.status in _ACTIVE_STATUSES or job.snapshot.status == "failed":
            raise JobConflictError(
                f"Summary unavailable while job is in status {job.snapshot.status!r}"
            )
        async with job.artifact_lock:
            if (
                job.summary is None
                or not job.snapshot.artifacts_ready
                or job.snapshot.artifacts_dirty
            ):
                await asyncio.to_thread(self._build_artifacts_sync, job)
                self._broadcast(job, "snapshot", job.snapshot)
            assert job.summary is not None
            return job.summary

    async def shutdown(self) -> None:
        """Cooperatively cancel background tasks and remove temporary zip workspaces."""
        self._shutting_down = True
        tasks: list[asyncio.Task[None]] = []
        for job in self._jobs.values():
            job.cancel_event.set()
            job.pause_event.set()
            if job.task is not None and not job.task.done():
                tasks.append(job.task)

        if tasks:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*tasks, return_exceptions=True),
                    timeout=1.5,
                )
            except TimeoutError:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

        for ws in self._workspaces.values():
            if ws.temp_dir is not None:
                ws.temp_dir.cleanup()
                ws.temp_dir = None
