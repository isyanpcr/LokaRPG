"""Wave 3B TDD tests: event-loop resume_job_async, 5-level Lock DAG, and shutdown cleanup."""

from __future__ import annotations

import asyncio
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest

from lokarpg.core.cache import TranslationCache
from lokarpg.core.models import (
    DatabaseTerms,
    FontInfo,
    JobSnapshot,
    LogicScanReport,
    ParsedProject,
    PluginFlags,
    ProjectProfile,
    TextUnit,
    TranslationItem,
)
from lokarpg.web.job_manager import (
    JobManager,
    _DaemonJobWorker,
    _ManagedJob,
    _WorkspaceEntry,
)

FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures" / "sample_mv_game"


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


def _make_managed_job(
    tmp_path: Path, *, job_id: str = "job-3b", status: str = "paused"
) -> _ManagedJob:
    u1 = TextUnit(
        unit_id="u1",
        file_name="Map001.json",
        bucket="DIALOGUE",
        speaker="Hero",
        source_text="Hello hero",
        location="Map001:ev1:p1",
    )
    profile = ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path,
        data_dir=tmp_path / "data",
        engine="mv",
        game_title="Wave3B",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(),
    )
    parsed = ParsedProject(profile=profile, units=(u1,), logic_scan=LogicScanReport())
    item = TranslationItem(
        unit_id="u1",
        file_name="Map001.json",
        bucket="DIALOGUE",
        speaker="Hero",
        source_text="Hello hero",
        location="Map001:ev1:p1",
    )
    summary = SimpleNamespace(
        detected_source_lang="en",
        source_lang_counts={"en": 1},
    )
    ws = _WorkspaceEntry(
        scan_id="scan-3b",
        project_root=tmp_path,
        work_dir=tmp_path / ".rpgmv_id",
        db_path=tmp_path / ".rpgmv_id" / "cache.sqlite",
        style_profile_path=tmp_path / ".rpgmv_id" / "style_profile.yaml",
        profile=profile,
        parsed=parsed,
        items=(item,),
        summary=summary,  # type: ignore[arg-type]
    )
    snap = JobSnapshot(
        job_id=job_id,
        scan_id="scan-3b",
        mode="free",
        provider="google_free",
        model_id="clients5",
        status=status,  # type: ignore[arg-type]
        total_units=1,
    )
    return _ManagedJob(
        workspace=ws,
        snapshot=snap,
        mode="free",
        provider="gemini",
        model_id="clients5",
        register=None,
        base_url=None,
        style_profile=None,
        artifact_dir=tmp_path / "exports" / job_id,
    )


@pytest.mark.anyio
async def test_resume_job_async_runs_snapshot_and_pause_event_on_event_loop_thread(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    jm = JobManager()
    job = _make_managed_job(tmp_path, job_id="job-resume-tid", status="paused")
    jm._jobs[job.snapshot.job_id] = job

    loop_tid = threading.get_ident()
    extract_tids: list[int] = []
    snapshot_tids: list[int] = []
    pause_set_tids: list[int] = []

    def _fake_extract(_parsed: Any, *, source_lang: str = "en") -> list[TranslationItem]:
        extract_tids.append(threading.get_ident())
        return list(job.workspace.items)

    orig_update_snapshot = jm._update_snapshot

    def _spy_update_snapshot(*args: Any, **kwargs: Any) -> Any:
        snapshot_tids.append(threading.get_ident())
        return orig_update_snapshot(*args, **kwargs)

    orig_pause_set = job.pause_event.set

    def _spy_pause_set() -> None:
        pause_set_tids.append(threading.get_ident())
        orig_pause_set()

    monkeypatch.setattr("lokarpg.web.job_manager.translation_items_from_parsed", _fake_extract)
    monkeypatch.setattr(jm, "_update_snapshot", _spy_update_snapshot)
    monkeypatch.setattr(job.pause_event, "set", _spy_pause_set)

    updated = await jm.resume_job_async(job.snapshot.job_id, source_lang="ja")
    assert updated.resolved_source_lang == "ja"
    assert extract_tids and extract_tids[0] != loop_tid
    assert snapshot_tids and all(tid == loop_tid for tid in snapshot_tids)
    assert pause_set_tids and all(tid == loop_tid for tid in pause_set_tids)


@pytest.mark.anyio
async def test_per_db_lock_serializes_start_job_against_import_xlsx_and_rebuild(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    game_root = _copy_fixture_game(tmp_path / "game")

    def free_handler(request: httpx.Request) -> httpx.Response:
        queries = parse_qs(request.content.decode("utf-8"))["q"]
        return httpx.Response(200, json=[f"ID: {q}" for q in queries])

    jm = JobManager(transport=httpx.MockTransport(free_handler), keepalive_interval=0.05)
    scan = await jm.register_scan(project_path=game_root)
    ws = jm._get_workspace(scan.scan_id)

    # Verify per-DB lock exists and serializes start_job while a mutator holds db_lock.
    db_lock = jm._get_db_lock(ws.db_path)
    events: list[str] = []

    async with db_lock:
        events.append("mutator_acquired")
        start_task = asyncio.create_task(jm.start_job(scan_id=scan.scan_id, mode="free"))
        for _ in range(5):
            await asyncio.sleep(0)
        assert not start_task.done(), "start_job must wait while per-db lock is held"
        events.append("mutator_releasing")

    snap = await asyncio.wait_for(start_task, timeout=5.0)
    events.append("start_registered")
    assert events == ["mutator_acquired", "mutator_releasing", "start_registered"]

    # Wait for job completion, then verify rebuild_job_artifacts acquires db_lock -> artifact_lock.
    for _ in range(200):
        if jm.get_snapshot(snap.job_id).status == "completed":
            break
        await asyncio.sleep(0.05)
    assert jm.get_snapshot(snap.job_id).status == "completed"

    order: list[str] = []
    job = jm._get_job(snap.job_id)

    class _TrackedAsyncLock:
        def __init__(self, label: str) -> None:
            self._label = label
            self._lock = asyncio.Lock()

        async def __aenter__(self) -> None:
            await self._lock.acquire()
            order.append(self._label)

        async def __aexit__(self, *_exc: object) -> None:
            self._lock.release()

    tracked_db = _TrackedAsyncLock("db_lock")
    tracked_art = _TrackedAsyncLock("artifact_lock")
    monkeypatch.setattr(jm, "_get_db_lock", lambda _p: tracked_db)
    job.artifact_lock = tracked_art  # type: ignore[assignment]

    await jm.rebuild_job_artifacts(snap.job_id)
    assert order == ["db_lock", "artifact_lock"]

    order.clear()
    async with jm._acquire_db_artifact_locks(ws.db_path):
        pass
    assert order == ["db_lock", "artifact_lock"]

    order.clear()
    with pytest.raises(ValueError):
        await jm.import_xlsx_for_job(snap.job_id, b"not-a-valid-xlsx")
    assert order == ["db_lock", "artifact_lock"]

    await jm.shutdown()


@pytest.mark.anyio
async def test_request_shutdown_preserves_worker_and_shutdown_cleans_temp_dir(
    tmp_path: Path,
) -> None:
    temp_dir = tempfile.TemporaryDirectory(prefix="mv-id-scan-3b-")
    temp_root = Path(temp_dir.name)
    game_root = _copy_fixture_game(temp_root / "game")

    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_handler(request: httpx.Request) -> httpx.Response:
        started.set()
        await release.wait()
        queries = parse_qs(request.content.decode("utf-8"))["q"]
        return httpx.Response(200, json=[f"ID: {q}" for q in queries])

    jm = JobManager(transport=httpx.MockTransport(slow_handler), keepalive_interval=0.05)
    scan = await jm.register_scan(project_path=game_root)
    ws = jm._get_workspace(scan.scan_id)
    ws.temp_dir = temp_dir

    snap = await jm.start_job(scan_id=scan.scan_id, mode="free")
    await asyncio.wait_for(started.wait(), timeout=5.0)
    managed = jm._get_job(snap.job_id)
    assert managed.worker is not None

    # request_shutdown must NOT prematurely stop worker before shutdown awaits tasks.
    jm.request_shutdown()
    assert managed.cancel_flag.is_set() is True
    assert managed.worker.is_stopped is False

    release.set()
    await jm.shutdown()
    assert managed.worker.is_stopped is True
    # Temp dir containing SQLite DB must be removed cleanly with zero WinError 32 handle leak!
    assert not temp_root.exists()


@pytest.mark.anyio
async def test_run_job_finally_closes_cache_directly_when_worker_already_stopped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = _DaemonJobWorker("w3b-prestopped")
    job = _make_managed_job(tmp_path, job_id="job-prestopped", status="queued")
    job.worker = worker
    jm = JobManager()
    jm._jobs[job.snapshot.job_id] = job

    opened_caches: list[TranslationCache] = []
    orig_cache_cls = TranslationCache

    def _tracking_cache(path: Path) -> TranslationCache:
        inst = orig_cache_cls(path)
        opened_caches.append(inst)
        return inst

    monkeypatch.setattr("lokarpg.web.job_manager.TranslationCache", _tracking_cache)
    orig_run_job_sync = jm._run_job_sync

    async def _stop_worker_after_open(cur_job: Any, fn: Any, *args: Any, **kwargs: Any) -> Any:
        res = await orig_run_job_sync(cur_job, fn, *args, **kwargs)
        if opened_caches:
            worker.stop()
            job.cancel_flag.set()
        return res

    monkeypatch.setattr(jm, "_run_job_sync", _stop_worker_after_open)

    await jm._run_job(job)
    assert opened_caches
    assert opened_caches[0]._closed is True
    # Ensure DB file can be deleted cleanly on Windows (proves OS handle is closed).
    job.workspace.db_path.unlink()
    assert not job.workspace.db_path.exists()


@pytest.mark.anyio
async def test_w5b_artifact_rebuild_checks_db_conflict_and_lock_order(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    game_root = _copy_fixture_game(tmp_path / "game")
    jm = JobManager(keepalive_interval=0.05)
    scan = await jm.register_scan(project_path=game_root)
    ws = jm._get_workspace(scan.scan_id)

    j_done = _make_managed_job(game_root, job_id="j-done", status="completed")
    j_done.workspace = ws
    j_done.snapshot = j_done.snapshot.model_copy(
        update={"artifacts_ready": False, "artifacts_dirty": True}
    )
    j_active = _make_managed_job(game_root, job_id="j-active", status="running")
    j_active.workspace = ws
    jm._jobs["j-done"] = j_done
    jm._jobs["j-active"] = j_active

    order: list[str] = []

    class _TrackedAsyncLock:
        def __init__(self, label: str) -> None:
            self._label = label
            self._lock = asyncio.Lock()

        async def __aenter__(self) -> None:
            await self._lock.acquire()
            order.append(self._label)

        async def __aexit__(self, *_exc: object) -> None:
            self._lock.release()

    monkeypatch.setattr(jm, "_get_db_lock", lambda _p: _TrackedAsyncLock("db_lock"))
    j_done.artifact_lock = _TrackedAsyncLock("artifact_lock")  # type: ignore[assignment]

    from lokarpg.web.job_manager import JobConflictError

    with pytest.raises(JobConflictError):
        await jm.acquire_pinned_artifact("j-done", "zip")
    assert order == ["db_lock", "artifact_lock"]

    order.clear()
    with pytest.raises(JobConflictError):
        await jm.get_job_summary("j-done")
    assert order == ["db_lock", "artifact_lock"]
    await jm.shutdown()


@pytest.mark.anyio
async def test_w5b_shutdown_second_gather_times_out_for_stubborn_task(tmp_path: Path) -> None:
    import time

    jm = JobManager(keepalive_interval=0.05)
    job = _make_managed_job(tmp_path, job_id="j-stubborn", status="running")

    stop_stubborn = False
    stubborn_started = asyncio.Event()

    async def _stubborn() -> None:
        stubborn_started.set()
        while not stop_stubborn:
            try:
                await asyncio.sleep(5.0)
            except asyncio.CancelledError:
                if stop_stubborn:
                    raise
                await asyncio.sleep(5.0)

    job.task = asyncio.create_task(_stubborn())
    jm._jobs["j-stubborn"] = job
    await asyncio.wait_for(stubborn_started.wait(), timeout=3.0)

    t0 = time.monotonic()
    await jm.shutdown()
    elapsed = time.monotonic() - t0
    assert elapsed < 5.0
    stop_stubborn = True
    if not job.task.done():
        job.task.cancel()
        await asyncio.gather(job.task, return_exceptions=True)


@pytest.mark.anyio
async def test_w5b_prune_skips_pinned_job_and_cleans_revision_registry(tmp_path: Path) -> None:
    jm = JobManager(keepalive_interval=0.05)
    jm.max_retained_terminal_jobs = 0
    jm.terminal_job_ttl_seconds = 0
    j_pin = _make_managed_job(tmp_path, job_id="j-pin", status="completed")
    j_old = _make_managed_job(tmp_path, job_id="j-old", status="completed")
    jm._jobs["j-pin"] = j_pin
    jm._jobs["j-old"] = j_old
    rel_pin = jm.pin_artifact_revision("j-pin", 1)
    jm._get_revision_state_locked("j-old")

    jm._prune_terminal_jobs()
    assert "j-pin" in jm._jobs
    assert "j-old" not in jm._jobs
    assert "j-old" not in jm._revision_registry

    rel_pin()
    jm._prune_terminal_jobs()
    assert "j-pin" not in jm._jobs
    assert "j-pin" not in jm._revision_registry
    await jm.shutdown()


def test_w5b_broadcast_does_not_overwrite_newer_snapshot(tmp_path: Path) -> None:
    jm = JobManager(keepalive_interval=0.05)
    job = _make_managed_job(tmp_path, job_id="j-bcast", status="running")
    newer = job.snapshot.model_copy(update={"phase_detail": "NEW"})
    older = job.snapshot.model_copy(update={"phase_detail": "OLD"})
    job.snapshot = newer
    jm._broadcast(job, "progress", older)
    assert job.snapshot.phase_detail == "NEW"


@pytest.mark.anyio
async def test_w5b_run_job_finally_closes_cache_when_worker_run_cancelled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = _DaemonJobWorker("w5b-cancel-close")
    job = _make_managed_job(tmp_path, job_id="j-cancel-close", status="queued")
    job.worker = worker
    jm = JobManager()
    jm._jobs[job.snapshot.job_id] = job

    opened_caches: list[TranslationCache] = []
    orig_cache_cls = TranslationCache

    def _tracking_cache(path: Path) -> TranslationCache:
        inst = orig_cache_cls(path)
        opened_caches.append(inst)
        return inst

    monkeypatch.setattr("lokarpg.web.job_manager.TranslationCache", _tracking_cache)
    orig_run = worker.run

    async def _cancel_on_close(fn: Any, *args: Any, **kwargs: Any) -> Any:
        if getattr(fn, "__name__", "") == "close":
            raise asyncio.CancelledError("cancel during close")
        return await orig_run(fn, *args, **kwargs)

    orig_run_job_sync = jm._run_job_sync

    async def _cancel_after_open(cur_job: Any, fn: Any, *args: Any, **kwargs: Any) -> Any:
        res = await orig_run_job_sync(cur_job, fn, *args, **kwargs)
        if opened_caches:
            job.cancel_flag.set()
        return res

    monkeypatch.setattr(jm, "_run_job_sync", _cancel_after_open)
    monkeypatch.setattr(worker, "run", _cancel_on_close)

    await jm._run_job(job)
    if worker.thread.is_alive():
        worker.thread.join(timeout=2.0)
    assert opened_caches
    assert opened_caches[0]._closed is True
    job.workspace.db_path.unlink()
    assert not job.workspace.db_path.exists()
