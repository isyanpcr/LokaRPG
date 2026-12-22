from __future__ import annotations

import asyncio
import gc
import threading
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest

from lokarpg.core.models import (
    BatchTranslationResult,
    FallbackProviderEntry,
    GameStyleProfile,
    JobSnapshot,
    PauseReason,
    TranslationItem,
    UnitProgressRecord,
)
from lokarpg.core.qa import classify_qa_flags_severity
from lokarpg.translators.ai_client import AIProviderConfig
from lokarpg.translators.base import (
    DailyQuotaExhaustedError,
    PaymentRequiredError,
)
from lokarpg.translators.free_google import FreeGoogleTranslator
from lokarpg.web.job_manager import (
    _MAX_JOB_SUBSCRIBERS,
    JobConflictError,
    JobManager,
    _DaemonJobWorker,
    _JobCancelledError,
    _JobProgressState,
    _ManagedJob,
    _WorkspaceEntry,
)
from lokarpg.web.security import CredentialStore
from lokarpg.web.server import MAX_JSON_BODY_BYTES, create_app

FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures" / "sample_mv_game"
HEADERS = {"X-Local-Token": "w23-tok", "Origin": "http://127.0.0.1:18470"}


def _copy_fixture_game(dst_root: Path) -> Path:
    src_data = FIXTURE_ROOT / "www" / "data"
    dst_www = dst_root / "www"
    (dst_www / "data").mkdir(parents=True)
    (dst_www / "js" / "plugins").mkdir(parents=True)
    (dst_www / "fonts").mkdir(parents=True)
    for src_file in src_data.glob("*.json"):
        (dst_www / "data" / src_file.name).write_bytes(src_file.read_bytes())
    for rel in (Path("js") / "plugins.js", Path("fonts") / "gamefont.css"):
        src_p = FIXTURE_ROOT / "www" / rel
        if src_p.is_file():
            (dst_www / rel).write_bytes(src_p.read_bytes())
    return dst_root


def _make_fake_free_translator(
    error: Exception,
) -> FreeGoogleTranslator:
    inst = object.__new__(FreeGoogleTranslator)
    inst.circuit_breaker = None  # type: ignore[assignment]

    async def _fail_batch(_items: Sequence[TranslationItem]) -> BatchTranslationResult:
        raise error

    inst.translate_batch = _fail_batch  # type: ignore[method-assign]
    return inst


def _make_dummy_item(uid: str, text: str, file_name: str = "Map001.json") -> TranslationItem:
    return TranslationItem(
        unit_id=uid,
        file_name=file_name,
        location="ev1",
        bucket="DIALOGUE",
        speaker="Hero",
        source_text=text,
    )


def _make_minimal_managed_job(tmp_path: Path, *, items: list[TranslationItem]) -> _ManagedJob:
    work_dir = tmp_path / "work"
    work_dir.mkdir(parents=True, exist_ok=True)
    db_path = work_dir / "cache.sqlite"
    profile = SimpleNamespace(
        plugins=SimpleNamespace(custom_text_macros=()),
        database=SimpleNamespace(protected_terms=(), terms_by_table={}),
    )
    parsed = SimpleNamespace(units=(), profile=profile)
    summary = SimpleNamespace(
        scan_id="scan-w23",
        project_root=str(tmp_path),
        engine="mv",
        detected_source_lang="en",
        source_lang_counts={"en": len(items)},
    )
    ws = _WorkspaceEntry(
        scan_id="scan-w23",
        project_root=tmp_path,
        profile=profile,  # type: ignore[arg-type]
        parsed=parsed,  # type: ignore[arg-type]
        items=tuple(items),
        work_dir=work_dir,
        db_path=db_path,
        style_profile_path=work_dir / "style_profile.yaml",
        summary=summary,  # type: ignore[arg-type]
    )
    snap = JobSnapshot(
        job_id="job-w23",
        scan_id="scan-w23",
        mode="hybrid",
        free_engine="google_free",
        provider="gemini",
        model_id="gemini-2.5-flash",
        billing_tier="free",
        fallback_chain_remaining=1,
        status="running",
        total_units=len(items),
        ai_units=1,
        free_units=1,
        phase="translating",
        resolved_source_lang="en",
        source_lang="en",
    )
    job = _ManagedJob(
        workspace=ws,
        snapshot=snap,
        mode="hybrid",
        provider="gemini",
        model_id="gemini-2.5-flash",
        register=None,
        base_url=None,
        style_profile=GameStyleProfile(game_title="Test", genre_and_tone="Fantasy"),
        artifact_dir=work_dir / "exports",
        fallback_chain=[FallbackProviderEntry(provider="groq", model_id="openai/gpt-oss-20b")],
        source_lang="en",
        resolved_source_lang="en",
    )
    job.pause_event.set()
    return job


@pytest.mark.anyio
async def test_request_validation_422_redacts_api_key_and_returns_str_detail() -> None:
    app = create_app(port=18470, session_token="w23-tok")
    secret = "sk-plaintext-leak-guard-987654321"
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        ) as client,
    ):
        resp = await client.post(
            "/api/credentials",
            headers=HEADERS,
            json={"provider": "gemini", "api_key": secret, "persist": "invalid_scope"},
        )
        assert resp.status_code == 422
        body = resp.json()
        assert isinstance(body["detail"], str)
        assert secret not in resp.text
        assert "input" not in body


@pytest.mark.anyio
@pytest.mark.parametrize(
    "path",
    ["/api/scan", "/api/jobs/job-x/import-xlsx"],
)
async def test_json_body_size_middleware_rejects_mime_substring_bypass(path: str) -> None:
    app = create_app(port=18470, session_token="w23-tok")
    oversized = b"x" * (MAX_JSON_BODY_BYTES + 128)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        ) as client,
    ):
        resp = await client.post(
            path,
            headers={
                **HEADERS,
                "Content-Type": "application/json; note=multipart/form-data",
            },
            content=oversized,
        )
        assert resp.status_code == 413


@pytest.mark.anyio
async def test_sse_subscriber_limit_returns_409_before_streaming(tmp_path: Path) -> None:
    jm = JobManager(keepalive_interval=0.05)
    job = _make_minimal_managed_job(tmp_path, items=[_make_dummy_item("u1", "Hello")])
    jm._jobs[job.snapshot.job_id] = job
    app = create_app(port=18470, session_token="w23-tok", job_manager=jm)

    reserved = [jm.reserve_subscriber(job.snapshot.job_id) for _ in range(_MAX_JOB_SUBSCRIBERS)]
    assert len(job.subscribers) == _MAX_JOB_SUBSCRIBERS

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        ) as client,
    ):
        resp = await client.get(f"/api/jobs/{job.snapshot.job_id}/events", headers=HEADERS)
        assert resp.status_code == 409
        assert "text/event-stream" not in resp.headers.get("content-type", "")

        first_q = reserved.pop()
        assert first_q is not None
        jm.release_subscriber(job.snapshot.job_id, first_q)
        assert len(job.subscribers) == _MAX_JOB_SUBSCRIBERS - 1

        # Dropping an un-iterated StreamingResponse generator must still release its slot.
        route_fn = next(
            r.endpoint for r in app.routes if getattr(r, "path", "") == "/api/jobs/{job_id}/events"
        )
        stream_resp = await route_fn(job.snapshot.job_id)
        assert len(job.subscribers) == _MAX_JOB_SUBSCRIBERS
        del stream_resp
        gc.collect()
        assert len(job.subscribers) == _MAX_JOB_SUBSCRIBERS - 1

    for q in reserved:
        if q is not None:
            jm.release_subscriber(job.snapshot.job_id, q)
    assert len(job.subscribers) == 0


@pytest.mark.anyio
async def test_hybrid_pause_cancels_sibling_and_free_error_preserves_ai_fallback(
    tmp_path: Path,
) -> None:
    store = CredentialStore()
    store.set_key("gemini", "AIzaSyFakeKey1111", persist="session")
    store.set_key("groq", "gsk_FakeKey2222", persist="session")
    jm = JobManager(credential_store=store)

    ai_item = _make_dummy_item("u_ai", "Wait here, brave hero. Our destiny lies beyond the castle.")
    free_item = _make_dummy_item("u_free", "Potion")
    free_item = free_item.model_copy(update={"bucket": "UI_MENU"})
    job = _make_minimal_managed_job(tmp_path, items=[ai_item, free_item])
    state = _JobProgressState(pending_units=[ai_item, free_item])

    ai_cancelled = asyncio.Event()
    free_tr = _make_fake_free_translator(PaymentRequiredError("free 402"))

    class _HangingAI:
        config = AIProviderConfig(provider="gemini", model_id="gemini-2.5-flash")

        async def translate_batch(
            self,
            _chunk: Sequence[TranslationItem],
            **_kwargs: Any,
        ) -> BatchTranslationResult:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                ai_cancelled.set()
                raise
            raise AssertionError("unreachable")

    class _DummyCache:
        def mark_unit_progress(self, _updates: Sequence[UnitProgressRecord]) -> None:
            pass

        def update_job_status(self, _job_id: str, _status: str) -> None:
            pass

        def get_unit_progress_map(self, _job_id: str) -> dict[str, UnitProgressRecord]:
            return {}

        def get_translations_batch(self, _keys: Sequence[str]) -> dict[str, Any]:
            return {}

        def list_job_progress(self, _job_id: str) -> list[UnitProgressRecord]:
            return []

    paused_reasons: list[PauseReason] = []

    async def _pause_on_error(_exc: BaseException, reason: PauseReason) -> bool:
        paused_reasons.append(reason)
        jm._mark_job_paused(job, reason)
        return False

    res = await asyncio.wait_for(
        jm._run_hybrid_loop(
            job,
            _DummyCache(),  # type: ignore[arg-type]
            [ai_item, free_item],
            state,
            {"u_ai": "k_ai", "u_free": "k_free"},
            free_tr,
            _HangingAI(),  # type: ignore[arg-type]
            _pause_on_error,
        ),
        timeout=3.0,
    )
    assert res == "rebuild"
    assert ai_cancelled.is_set()
    assert paused_reasons == ["payment_required"]
    assert job.snapshot.status == "paused"
    assert len(job.fallback_chain) == 1

    # Free-lane sequential error must also never burn AI fallback_chain.
    seq_job = _make_minimal_managed_job(tmp_path / "seq", items=[free_item])
    seq_job.mode = "free"
    seq_state = _JobProgressState(pending_units=[free_item])
    seq_paused: list[PauseReason] = []

    async def _seq_pause(_exc: BaseException, reason: PauseReason) -> bool:
        seq_paused.append(reason)
        jm._mark_job_paused(seq_job, reason)
        return False

    seq_res = await jm._run_sequential_loop(
        seq_job,
        _DummyCache(),  # type: ignore[arg-type]
        [free_item],
        seq_state,
        {"u_free": "k_free"},
        _make_fake_free_translator(DailyQuotaExhaustedError("free rpd")),
        None,
        _seq_pause,
    )
    assert seq_res == "rebuild"
    assert seq_paused == ["quota_rpd"]
    assert seq_job.snapshot.status == "paused"
    assert len(seq_job.fallback_chain) == 1


@pytest.mark.anyio
async def test_resume_job_en_ja_switch_rebuilds_items_and_resets_counters(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    jm = JobManager()
    old_items = [
        _make_dummy_item("en-1", "Hello world"),
        _make_dummy_item("en-2", "Goodbye world"),
    ]
    new_ja_items = [
        _make_dummy_item("ja-1", "こんにちは"),
    ]
    job = _make_minimal_managed_job(tmp_path, items=old_items)
    job.mode = "free"
    job.snapshot = job.snapshot.model_copy(
        update={
            "mode": "free",
            "status": "paused",
            "total_units": 2,
            "completed_units": 2,
            "translated_units": 1,
            "quarantined_units": 1,
            "skipped_units": 0,
            "cache_hits": 1,
            "progress_percent": 95,
        }
    )
    jm._jobs[job.snapshot.job_id] = job

    seen_langs: list[str] = []

    def _fake_extract(_parsed: Any, *, source_lang: str = "en") -> list[TranslationItem]:
        seen_langs.append(source_lang)
        return new_ja_items if source_lang == "ja" else old_items

    monkeypatch.setattr("lokarpg.web.job_manager.translation_items_from_parsed", _fake_extract)

    updated = jm.resume_job(job.snapshot.job_id, source_lang="ja")
    assert seen_langs == ["ja"]
    assert job.source_lang_reset_pending is True
    assert updated.total_units == 1
    assert updated.completed_units == 0
    assert updated.translated_units == 0
    assert updated.quarantined_units == 0
    assert updated.skipped_units == 0
    assert updated.cache_hits == 0
    assert updated.progress_percent == 0
    assert updated.free_units == 1
    assert updated.resolved_source_lang == "ja"


@pytest.mark.anyio
async def test_daemon_worker_stop_race_never_runs_enqueued_work_after_stop() -> None:
    worker = _DaemonJobWorker("test-w23-worker")
    first_started = threading.Event()
    release_first = threading.Event()
    post_stop_ran = threading.Event()
    post_stop_bf_ran = threading.Event()
    pre_stop_done: list[int] = []

    def _job0() -> int:
        first_started.set()
        assert release_first.wait(5.0)
        pre_stop_done.append(0)
        return 0

    def _job1() -> int:
        pre_stop_done.append(1)
        return 1

    worker.start()
    try:
        t0 = asyncio.create_task(worker.run(_job0))
        assert await asyncio.to_thread(first_started.wait, 5.0)

        t1 = asyncio.create_task(worker.run(_job1))
        await asyncio.sleep(0)
        assert not worker.is_queue_empty
        assert worker.submit_best_effort(lambda: pre_stop_done.append(10)) is True

        worker.stop()
        with pytest.raises(_JobCancelledError, match="stopped"):
            await worker.run(lambda: post_stop_ran.set())
        assert worker.submit_best_effort(lambda: post_stop_bf_ran.set()) is False
        assert not post_stop_ran.is_set()
        assert not post_stop_bf_ran.is_set()

        release_first.set()
        assert await asyncio.gather(t0, t1) == [0, 1]
    finally:
        release_first.set()
        worker.stop()
        if worker.thread.is_alive():
            worker.thread.join(timeout=2.0)

    assert not worker.thread.is_alive()
    assert worker.is_stopped is True
    assert pre_stop_done == [0, 1, 10]
    assert not post_stop_ran.is_set()
    assert not post_stop_bf_ran.is_set()


@pytest.mark.anyio
async def test_import_xlsx_rechecks_failed_status_under_artifact_lock(tmp_path: Path) -> None:
    jm = JobManager()
    job = _make_minimal_managed_job(tmp_path, items=[_make_dummy_item("u1", "Hello")])
    job.snapshot = job.snapshot.model_copy(update={"status": "completed"})
    jm._jobs[job.snapshot.job_id] = job

    await job.artifact_lock.acquire()
    import_task = asyncio.create_task(jm.import_xlsx_for_job(job.snapshot.job_id, b"fake-xlsx"))
    await asyncio.sleep(0.02)
    job.snapshot = job.snapshot.model_copy(update={"status": "failed"})
    job.artifact_lock.release()

    with pytest.raises(JobConflictError):
        await import_task


@pytest.mark.anyio
async def test_editor_units_qa_severity_fields_and_filters(tmp_path: Path) -> None:
    game_root = _copy_fixture_game(tmp_path / "game")

    def free_handler(request: httpx.Request) -> httpx.Response:
        queries = parse_qs(request.content.decode("utf-8"))["q"]
        return httpx.Response(200, json=[f"ID: {q}" for q in queries])

    jm = JobManager(transport=httpx.MockTransport(free_handler), keepalive_interval=0.05)
    app = create_app(port=18470, session_token="w23-tok", job_manager=jm)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        ) as client,
    ):
        scan = await client.post(
            "/api/scan",
            headers=HEADERS,
            json={"project_path": str(game_root), "provider": "gemini"},
        )
        assert scan.status_code == 200
        job_resp = await client.post(
            "/api/jobs",
            headers=HEADERS,
            json={"scan_id": scan.json()["scan_id"], "mode": "free"},
        )
        assert job_resp.status_code == 200
        job_id = job_resp.json()["job_id"]

        for _ in range(200):
            snap = (await client.get(f"/api/jobs/{job_id}", headers=HEADERS)).json()
            if snap["status"] == "completed":
                break
            await asyncio.sleep(0.02)
        assert snap["status"] == "completed"

        managed = jm._jobs[job_id]
        # Prime cache and inject deterministic low, medium, high, mixed, and clean rows.
        initial = await client.get(f"/api/jobs/{job_id}/units", headers=HEADERS)
        assert initial.status_code == 200
        assert managed.editor_state_cache is not None
        rows, counts, measurer, max_width = managed.editor_state_cache
        assert len(rows) >= 6

        rows[0]["qa_flags"] = ("qa_adj_sekali_warning",)
        rows[1]["qa_flags"] = ("qa_glossary_mismatch",)
        rows[2]["qa_flags"] = ("qa_empty_translation",)
        rows[3]["qa_flags"] = (
            "qa_adj_sekali_warning",
            "qa_glossary_mismatch",
            "qa_empty_translation",
        )
        rows[4]["qa_flags"] = ("qa_adj_sekali_warning", "qa_length_ratio")
        for r in rows[5:]:
            r["qa_flags"] = ()
        managed.editor_state_cache = (rows, counts, measurer, max_width)
        managed.editor_summary_cache = None

        all_resp = await client.get(f"/api/jobs/{job_id}/units", headers=HEADERS)
        assert all_resp.status_code == 200
        all_data = all_resp.json()
        assert all_data["qa_high_count"] == 2
        assert all_data["qa_medium_count"] == 2
        assert all_data["qa_low_count"] == 1
        assert all_data["summary"]["qa_high_count"] == 2
        assert all_data["summary"]["qa_medium_count"] == 2
        assert all_data["summary"]["qa_low_count"] == 1
        assert sum(f["qa_high_count"] for f in all_data["files"]) == all_data["qa_high_count"]
        assert sum(f["qa_medium_count"] for f in all_data["files"]) == all_data["qa_medium_count"]
        assert sum(f["qa_low_count"] for f in all_data["files"]) == all_data["qa_low_count"]

        by_id = {u["unit_id"]: u for u in all_data["units"]}
        assert by_id[rows[0]["unit"].unit_id]["severity"] == "low"
        assert by_id[rows[1]["unit"].unit_id]["severity"] == "medium"
        assert by_id[rows[2]["unit"].unit_id]["severity"] == "high"
        assert by_id[rows[3]["unit"].unit_id]["severity"] == "high"
        assert by_id[rows[4]["unit"].unit_id]["severity"] == "medium"
        assert by_id[rows[5]["unit"].unit_id]["severity"] is None

        high_resp = await client.get(
            f"/api/jobs/{job_id}/units?flag=__high__",
            headers=HEADERS,
        )
        assert high_resp.status_code == 200
        high_ids = {u["unit_id"] for u in high_resp.json()["units"]}
        assert high_ids == {rows[2]["unit"].unit_id, rows[3]["unit"].unit_id}

        med_resp = await client.get(
            f"/api/jobs/{job_id}/units?flag=__medium__",
            headers=HEADERS,
        )
        assert med_resp.status_code == 200
        med_ids = {u["unit_id"] for u in med_resp.json()["units"]}
        assert med_ids == {rows[1]["unit"].unit_id, rows[4]["unit"].unit_id}

        low_resp = await client.get(
            f"/api/jobs/{job_id}/units?flag=__low__",
            headers=HEADERS,
        )
        assert low_resp.status_code == 200
        low_ids = {u["unit_id"] for u in low_resp.json()["units"]}
        assert low_ids == {rows[0]["unit"].unit_id}

        # Verify summary QA flagged items also carry severity classification.
        summary_resp = await client.get(f"/api/jobs/{job_id}/summary", headers=HEADERS)
        assert summary_resp.status_code == 200
        for item in summary_resp.json()["qa_flagged_items"]:
            assert item["severity"] == classify_qa_flags_severity(item["flags"])


@pytest.mark.anyio
async def test_build_artifacts_qa_items_prioritizes_high_before_100_cap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lokarpg.core.models import (
        CoverageReport,
        DatabaseTerms,
        FontInfo,
        LogicScanReport,
        ParsedProject,
        PluginFlags,
        ProjectProfile,
        QAReport,
        TextUnit,
    )
    from lokarpg.web import job_manager as jm_mod

    low_ids = [f"low-{i:03d}" for i in range(105)]
    med_ids = ["med-001", "med-002"]
    high_ids = ["high-001", "high-002", "high-003"]
    all_ids = [*low_ids, *med_ids, *high_ids]
    units = tuple(
        TextUnit(
            unit_id=uid,
            file_name="Map001.json",
            location=f"loc:{uid}",
            bucket="DIALOGUE",
            source_text=f"Line {uid}",
        )
        for uid in all_ids
    )
    unit_flags: dict[str, tuple[str, ...]] = {
        **{uid: ("qa_adj_sekali_warning",) for uid in low_ids},
        **{uid: ("qa_glossary_mismatch",) for uid in med_ids},
        **{uid: ("qa_empty_translation",) for uid in high_ids},
    }
    fake_qa = QAReport(
        unit_flags=unit_flags,
        total_checked=len(all_ids),
        total_flagged=len(all_ids),
        flag_counts={
            "qa_adj_sekali_warning": len(low_ids),
            "qa_glossary_mismatch": len(med_ids),
            "qa_empty_translation": len(high_ids),
        },
    )
    parsed = ParsedProject(
        profile=ProjectProfile(
            project_root=tmp_path,
            app_root=tmp_path,
            data_dir=tmp_path / "data",
            game_title="PriorityTest",
            plugins=PluginFlags(),
            font=FontInfo(),
            database=DatabaseTerms(),
        ),
        units=units,
        logic_scan=LogicScanReport(),
    )
    jm = JobManager()
    job = _make_minimal_managed_job(tmp_path, items=[])
    job.workspace.parsed = parsed
    jm._jobs[job.snapshot.job_id] = job

    monkeypatch.setattr(jm_mod, "resolve_cached_translations", lambda *_a, **_kw: ({}, []))
    monkeypatch.setattr(
        jm_mod,
        "apply_layout",
        lambda *_a, **_kw: SimpleNamespace(translations={}, report=None),
    )
    monkeypatch.setattr(jm_mod, "run_qa", lambda *_a, **_kw: fake_qa)
    monkeypatch.setattr(jm_mod, "build_patch_zip", lambda *_a, **_kw: (None, {}))
    monkeypatch.setattr(jm_mod, "export_delta_patch", lambda *_a, **_kw: None)
    monkeypatch.setattr(jm_mod, "export_review_xlsx", lambda *_a, **_kw: None)
    monkeypatch.setattr(jm_mod, "export_mtool_json", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        jm_mod,
        "build_coverage_report",
        lambda *_a, **_kw: CoverageReport(),
    )

    jm._build_artifacts_sync(job, cache=SimpleNamespace())
    assert job.summary is not None
    qa_items = job.summary.qa_flagged_items
    assert len(qa_items) == 100
    assert [it.unit_id for it in qa_items[:3]] == high_ids
    assert [it.severity for it in qa_items[:3]] == ["high", "high", "high"]
    assert [it.unit_id for it in qa_items[3:5]] == med_ids
    assert [it.severity for it in qa_items[3:5]] == ["medium", "medium"]
    assert [it.unit_id for it in qa_items[5:8]] == low_ids[:3]


@pytest.mark.anyio
async def test_run_job_finally_queues_cache_close_when_worker_busy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = _DaemonJobWorker("w23-busy-close")
    gate = threading.Event()
    started = threading.Event()
    order: list[tuple[str, int]] = []

    class _FakeCache:
        def close(self) -> None:
            order.append(("cache_close", threading.get_ident()))

        def __getattr__(self, _name: str) -> Any:
            def _noop(*_args: Any, **_kwargs: Any) -> Any:
                return None

            return _noop

    def _blocking_work() -> None:
        order.append(("work_start", threading.get_ident()))
        started.set()
        gate.wait(timeout=5.0)
        order.append(("work_end", threading.get_ident()))

    jm = JobManager()
    job = _make_minimal_managed_job(tmp_path, items=[_make_dummy_item("u1", "Hello")])
    job.mode = "free"
    job.snapshot = job.snapshot.model_copy(update={"mode": "free"})
    job.worker = worker
    jm._jobs[job.snapshot.job_id] = job

    fake_cache = _FakeCache()
    monkeypatch.setattr(
        "lokarpg.web.job_manager.TranslationCache",
        lambda *_a, **_kw: fake_cache,
    )
    orig_run_job_sync = jm._run_job_sync
    cache_opened = False
    block_triggered = False

    async def _intercept_sync(cur_job: Any, fn: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal cache_opened, block_triggered
        if cache_opened and not block_triggered:
            block_triggered = True
            return await worker.run(_blocking_work)
        result = await orig_run_job_sync(cur_job, fn, *args, **kwargs)
        if isinstance(result, tuple) and fake_cache in result:
            cache_opened = True
        return result

    monkeypatch.setattr(jm, "_run_job_sync", _intercept_sync)
    run_task = asyncio.create_task(jm._run_job(job))
    try:
        assert await asyncio.to_thread(started.wait, 5.0)
        job.cancel_flag.set()
        run_task.cancel()
        await run_task
        assert worker.is_stopped is True
    finally:
        gate.set()
    worker.thread.join(timeout=5.0)
    assert not worker.thread.is_alive()
    assert [name for name, _ in order] == ["work_start", "work_end", "cache_close"]
    assert len({tid for _, tid in order}) == 1


@pytest.mark.anyio
async def test_resume_job_async_offloads_en_ja_reextraction_to_thread(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    jm = JobManager()
    old_items = [_make_dummy_item("en-1", "Hello world")]
    new_ja_items = [_make_dummy_item("ja-1", "こんにちは")]
    job = _make_minimal_managed_job(tmp_path, items=old_items)
    job.mode = "free"
    job.snapshot = job.snapshot.model_copy(
        update={
            "mode": "free",
            "status": "paused",
            "total_units": 1,
            "completed_units": 1,
            "translated_units": 1,
            "progress_percent": 95,
        }
    )
    jm._jobs[job.snapshot.job_id] = job

    loop_tid = threading.get_ident()
    extract_tids: list[int] = []

    def _fake_extract(_parsed: Any, *, source_lang: str = "en") -> list[TranslationItem]:
        extract_tids.append(threading.get_ident())
        return new_ja_items if source_lang == "ja" else old_items

    monkeypatch.setattr("lokarpg.web.job_manager.translation_items_from_parsed", _fake_extract)

    updated = await jm.resume_job_async(job.snapshot.job_id, source_lang="ja")
    assert extract_tids and extract_tids[0] != loop_tid
    assert updated.resolved_source_lang == "ja"
    assert updated.total_units == 1
    assert updated.completed_units == 0
    assert updated.progress_percent == 0
    assert updated.free_units == 1
