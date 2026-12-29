from __future__ import annotations

import asyncio
import json
import shutil
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from conftest import async_wait_until

from lokarpg.core.models import (
    GameStyleProfile,
    JobEventEntry,
    JobSnapshot,
    PhaseStep,
    TimingBreakdown,
    TranslationItem,
)
from lokarpg.translators.ai_client import (
    DEFAULT_RATE_LIMITS_BY_PROVIDER,
    AIClient,
    AIProviderConfig,
)
from lokarpg.translators.base import AsyncRateLimiter, BackendTelemetry, TokenBucketPacer
from lokarpg.translators.free_google import FreeGoogleTranslator
from lokarpg.web.job_manager import JobManager
from lokarpg.web.server import create_app

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURE_ROOT = REPO_ROOT / "tests" / "fixtures" / "sample_mv_game"


def _copy_fixture_game(dst_root: Path) -> Path:
    src_data = FIXTURE_ROOT / "www" / "data"
    dst_www = dst_root / "www"
    (dst_www / "data").mkdir(parents=True, exist_ok=True)
    (dst_www / "js" / "plugins").mkdir(parents=True, exist_ok=True)
    (dst_www / "fonts").mkdir(parents=True, exist_ok=True)
    for src_file in src_data.glob("*.json"):
        shutil.copy2(src_file, dst_www / "data" / src_file.name)
    for rel in (Path("js") / "plugins.js", Path("fonts") / "gamefont.css"):
        src_p = FIXTURE_ROOT / "www" / rel
        if src_p.is_file():
            shutil.copy2(src_p, dst_www / rel)
    return dst_root


def test_telemetry_models_contract_and_defaults() -> None:
    step = PhaseStep(id="prepare", label="Memindai & menyiapkan unit")
    assert step.status == "pending"
    assert step.elapsed_seconds == 0.0
    assert step.detail == ""

    tb = TimingBreakdown()
    assert tb.pacer_wait_seconds == 0.0
    assert tb.api_network_seconds == 0.0
    assert tb.retry_backoff_seconds == 0.0
    assert tb.local_cpu_db_seconds == 0.0
    assert tb.requests_ai == 0
    assert tb.requests_free == 0
    assert tb.rate_limit_429_count == 0
    assert tb.retry_count == 0
    assert tb.effective_rpm is None

    ev = JobEventEntry(offset_seconds=1.25, level="warn", message="HTTP 429 — backoff 1.0s")
    assert ev.offset_seconds == 1.25
    assert ev.level == "warn"

    snap = JobSnapshot(
        job_id="job-1",
        scan_id="scan-1",
        mode="hybrid",
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        status="queued",
    )
    assert snap.elapsed_seconds == 0.0
    assert snap.paused_seconds == 0.0
    assert snap.units_per_minute is None
    assert snap.eta_seconds is None
    assert snap.phase_steps == []
    assert snap.timing_breakdown == TimingBreakdown()
    assert snap.recent_events == []


@pytest.mark.anyio
async def test_pacer_and_rate_limiter_report_wait_time() -> None:
    waits: list[float] = []
    now = 100.0

    def fake_clock() -> float:
        return now

    async def fake_sleep(seconds: float) -> None:
        nonlocal now
        now += seconds

    pacer = TokenBucketPacer(
        rpm=60.0,
        sleep_fn=fake_sleep,
        clock=fake_clock,
        on_wait=waits.append,
    )
    slept1 = await pacer.acquire()
    slept2 = await pacer.acquire()
    assert slept1 == 0.0
    assert slept2 == pytest.approx(1.0, abs=1e-6)
    assert pacer.total_wait_seconds == pytest.approx(1.0, abs=1e-6)
    assert sum(waits) == pytest.approx(1.0, abs=1e-6)

    limiter_waits: list[float] = []
    limiter = AsyncRateLimiter(
        max_concurrency=1,
        min_delay=0.5,
        max_delay=0.5,
        sleep_fn=fake_sleep,
        clock=fake_clock,
        rng=lambda: 0.0,
        on_wait=limiter_waits.append,
    )
    async with limiter:
        pass
    async with limiter:
        pass
    assert limiter.total_wait_seconds == pytest.approx(0.5, abs=1e-6)
    assert limiter_waits == pytest.approx([0.5], abs=1e-6)


@pytest.mark.anyio
async def test_ai_client_tracks_telemetry_and_429_backoff() -> None:
    now = 0.0
    calls = 0
    rate_events: list[tuple[int, float, float | None]] = []

    def fake_clock() -> float:
        return now

    async def fake_sleep(seconds: float) -> None:
        nonlocal now
        now += seconds

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls, now
        calls += 1
        now += 0.2
        if calls == 1:
            return httpx.Response(
                429,
                json={"error": {"message": "Rate limit exceeded"}},
                headers={"Retry-After": "1.5"},
            )
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": "Halo!"}]}}],
                "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5},
            },
        )

    telemetry = BackendTelemetry(on_rate_limit=lambda s, b, r: rate_events.append((s, b, r)))
    cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        api_key="AIzaSyDummyTestKey12345",
        billing_tier="free",
    )
    transport = httpx.MockTransport(handler)
    async with AIClient(
        cfg,
        transport=transport,
        sleep_fn=fake_sleep,
        clock=fake_clock,
        rng=lambda: 0.0,
        max_retries=2,
        telemetry=telemetry,
    ) as client:
        res = await client.complete(
            system_prompt="sys",
            user_prompt="hi",
            stage="translator",
        )

    assert res.text == "Halo!"
    assert telemetry.requests_count == 2
    assert telemetry.rate_limit_429_count == 1
    assert telemetry.retry_count >= 1
    assert telemetry.retry_backoff_seconds == pytest.approx(1.5, abs=1e-6)
    assert telemetry.api_network_seconds == pytest.approx(0.4, abs=1e-6)
    assert telemetry.pacer_wait_seconds >= 0.0
    assert telemetry.current_rpm is not None and telemetry.current_rpm < 12.0
    assert len(rate_events) == 1
    assert rate_events[0][0] == 429
    assert rate_events[0][1] == pytest.approx(1.5, abs=1e-6)


@pytest.mark.anyio
async def test_free_google_translator_tracks_telemetry() -> None:
    now = 0.0
    calls = 0

    def fake_clock() -> float:
        return now

    async def fake_sleep(seconds: float) -> None:
        nonlocal now
        now += seconds

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls, now
        calls += 1
        now += 0.1
        if calls == 1:
            return httpx.Response(429, text="rate limited")
        body = parse_qs(request.content.decode("utf-8"))
        qs = body.get("q", [])
        return httpx.Response(200, json=[f"ID:{q}" for q in qs])

    telemetry = BackendTelemetry()
    transport = httpx.MockTransport(handler)
    async with FreeGoogleTranslator(
        transport=transport,
        sleep_fn=fake_sleep,
        clock=fake_clock,
        rng=lambda: 0.0,
        rate_limiter=AsyncRateLimiter(
            max_concurrency=1,
            min_delay=2.0,
            max_delay=2.0,
            sleep_fn=fake_sleep,
            clock=fake_clock,
            rng=lambda: 0.0,
            on_wait=lambda w: setattr(
                telemetry, "pacer_wait_seconds", telemetry.pacer_wait_seconds + w
            ),
        ),
        telemetry=telemetry,
    ) as tr:
        items = [
            TranslationItem(
                unit_id="u1",
                file_name="Map001.json",
                bucket="UI_MENU",
                source_text="A mysterious glowing crystal.",
                speaker="NARRATOR",
                location="sys",
            )
        ]
        res = await tr.translate_batch(items)

    assert len(res.results) == 1
    assert telemetry.requests_count == 2
    assert telemetry.rate_limit_429_count == 1
    assert telemetry.retry_count == 1
    assert telemetry.retry_backoff_seconds == pytest.approx(1.0, abs=1e-6)
    assert telemetry.api_network_seconds == pytest.approx(0.2, abs=1e-6)
    assert telemetry.pacer_wait_seconds >= 0.25


@pytest.mark.anyio
async def test_job_manager_hybrid_telemetry_parallel_phases_and_api_endpoints(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSyHybridTelemetryKey99")
    monkeypatch.setitem(DEFAULT_RATE_LIMITS_BY_PROVIDER, "gemini", (6000, None))
    game_dir = _copy_fixture_game(tmp_path / "game")
    both_running_observed = False
    free_in_flight = asyncio.Event()
    ai_in_flight = asyncio.Event()
    release_gate = asyncio.Event()

    class _DualGatedTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if request.url.host == "clients5.google.com":
                free_in_flight.set()
                await release_gate.wait()
                qs = parse_qs(request.content.decode("utf-8")).get("q", [])
                return httpx.Response(200, json=[f"ID:{q}" for q in qs])
            if request.url.host == "generativelanguage.googleapis.com":
                ai_in_flight.set()
                await release_gate.wait()
                payload = json.loads(request.content.decode("utf-8"))
                user_txt = payload["contents"][0]["parts"][0]["text"]
                rows = []
                for line in user_txt.splitlines():
                    if line.startswith('{"id":'):
                        obj = json.loads(line)
                        rows.append({"id": obj["id"], "text": f"Terjemahan {obj['id']}."})
                return httpx.Response(
                    200,
                    json={
                        "candidates": [
                            {
                                "finishReason": "STOP",
                                "content": {
                                    "parts": [{"text": json.dumps({"translations": rows})}]
                                },
                            }
                        ]
                    },
                )
            return httpx.Response(404)

    transport = _DualGatedTransport()
    manager = JobManager(transport=transport)
    app = create_app(job_manager=manager, session_token="test-token")

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
            headers={"X-Local-Token": "test-token"},
        ) as client:
            scan_resp = await client.post("/api/scan", json={"project_path": str(game_dir)})
            assert scan_resp.status_code == 200
            scan_id = scan_resp.json()["scan_id"]

            profile = GameStyleProfile(
                game_title="Sample",
                genre_and_tone="adventure",
                default_register="santai",
            )
            start_resp = await client.post(
                "/api/jobs",
                json={
                    "scan_id": scan_id,
                    "mode": "hybrid",
                    "provider": "gemini",
                    "model_id": "gemini-3.5-flash-lite",
                    "profile_yaml": profile.to_yaml(),
                },
            )
            assert start_resp.status_code == 200
            job_id = start_resp.json()["job_id"]

            await asyncio.wait_for(
                asyncio.gather(free_in_flight.wait(), ai_in_flight.wait()),
                timeout=10.0,
            )

            async def _both_phases_running() -> bool:
                snap_resp = await client.get(f"/api/jobs/{job_id}")
                assert snap_resp.status_code == 200
                steps_now = {s["id"]: s for s in snap_resp.json()["phase_steps"]}
                return (
                    steps_now.get("free_translate", {}).get("status") == "running"
                    and steps_now.get("ai_translate", {}).get("status") == "running"
                )

            # Assert concurrent running state while both transports are gated in flight.
            both_running_observed = await async_wait_until(
                _both_phases_running,
                timeout=10.0,
                interval=0.02,
                message="Both free_translate and ai_translate did not run concurrently",
            )
            assert both_running_observed is True
            release_gate.set()

            async def _job_terminal() -> dict[str, Any] | None:
                snap_resp = await client.get(f"/api/jobs/{job_id}")
                assert snap_resp.status_code == 200
                payload: dict[str, Any] = snap_resp.json()
                if payload["status"] in ("completed", "failed", "cancelled"):
                    return payload
                return None

            data = await async_wait_until(
                _job_terminal,
                timeout=10.0,
                interval=0.02,
                message="Hybrid telemetry job did not reach terminal status",
            )

            assert data["status"] == "completed", data.get("error")
            assert data["elapsed_seconds"] > 0.0
            assert data["paused_seconds"] == 0.0
            assert data["units_per_minute"] is not None and data["units_per_minute"] > 0.0
            assert data["eta_seconds"] == 0.0

            steps = {s["id"]: s for s in data["phase_steps"]}
            assert list(steps.keys()) == [
                "prepare",
                "profiling",
                "free_translate",
                "ai_translate",
                "export",
            ]
            assert steps["prepare"]["status"] == "done"
            assert steps["profiling"]["status"] == "skipped"
            assert steps["free_translate"]["status"] == "done"
            assert steps["ai_translate"]["status"] == "done"
            assert steps["export"]["status"] == "done"
            assert steps["prepare"]["elapsed_seconds"] >= 0.0
            assert steps["export"]["elapsed_seconds"] >= 0.0

            tb = data["timing_breakdown"]
            assert tb["requests_free"] > 0
            assert tb["requests_ai"] > 0
            assert tb["local_cpu_db_seconds"] >= 0.0
            assert tb["effective_rpm"] == 6000.0

            events = data["recent_events"]
            assert len(events) >= 3
            assert len(events) <= 30

            sse_resp = await client.get(f"/api/jobs/{job_id}/events")
            assert sse_resp.status_code == 200
            assert "timing_breakdown" in sse_resp.text
            assert "phase_steps" in sse_resp.text
            assert "recent_events" in sse_resp.text
    finally:
        release_gate.set()
        await manager.shutdown()


@pytest.mark.anyio
async def test_job_manager_pause_excludes_paused_seconds_and_caps_events(
    tmp_path: Path,
) -> None:
    game_dir = _copy_fixture_game(tmp_path / "game_pause")
    first_call = asyncio.Event()
    release_gate = asyncio.Event()

    class _PauseGatedTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if request.url.host == "clients5.google.com":
                first_call.set()
                await release_gate.wait()
                qs = parse_qs(request.content.decode("utf-8")).get("q", [])
                return httpx.Response(200, json=[f"ID:{q}" for q in qs])
            return httpx.Response(404)

    manager = JobManager(transport=_PauseGatedTransport())
    try:
        scan = await manager.register_scan(project_path=game_dir)
        snap = await manager.start_job(scan_id=scan.scan_id, mode="free")
        job = manager._get_job(snap.job_id)

        # Hold the single 13-unit chunk in flight so pause_job() always lands before export.
        await asyncio.wait_for(first_call.wait(), timeout=5.0)
        manager.pause_job(snap.job_id)
        release_gate.set()

        paused_snap = await async_wait_until(
            lambda: s if (s := manager.get_snapshot(snap.job_id)).status == "paused" else None,
            timeout=10.0,
            interval=0.02,
            message="Job did not pause after pause_job()",
        )
        assert paused_snap.status == "paused"
        pause_t0 = time.monotonic()
        await async_wait_until(
            lambda: time.monotonic() - pause_t0 >= 0.12,
            timeout=5.0,
            interval=0.02,
            message="Pause duration window did not elapse",
        )
        manager.resume_job(snap.job_id)

        final = await async_wait_until(
            lambda: (
                s
                if (s := manager.get_snapshot(snap.job_id)).status
                in ("completed", "failed", "cancelled")
                else None
            ),
            timeout=10.0,
            interval=0.02,
            message="Job did not finish after resume_job()",
        )
        assert final.status == "completed"
        assert final.paused_seconds >= 0.05

        for idx in range(170):
            manager._append_job_event(job, f"Event #{idx}")
        updated = manager.get_snapshot(snap.job_id)
        assert len(updated.recent_events) == 150
        assert updated.recent_events[-1].message == "Event #169"
    finally:
        release_gate.set()
        await manager.shutdown()


def _make_direct_telemetry_job(
    tmp_path: Path,
    *,
    mode: str = "hybrid",
    total_units: int = 8300,
    ai_units: int = 3000,
    free_units: int = 4000,
) -> tuple[JobManager, Any]:
    from lokarpg.engines.rm_json.inspector import inspect_project
    from lokarpg.engines.rm_json.parser import extract_project
    from lokarpg.web.job_manager import _ManagedJob, _WorkspaceEntry

    game_dir = _copy_fixture_game(tmp_path / "game_direct")
    profile = inspect_project(game_dir)
    parsed = extract_project(profile)
    ws = _WorkspaceEntry(
        scan_id="scan-tel",
        project_root=game_dir,
        profile=profile,
        parsed=parsed,
        items=(),
        work_dir=game_dir / ".rpgmv_id",
        db_path=game_dir / ".rpgmv_id" / "cache.db",
        style_profile_path=game_dir / ".rpgmv_id" / "style_profile.yaml",
    )
    snap = JobSnapshot(
        job_id="job-direct",
        scan_id="scan-tel",
        mode=mode,  # type: ignore[arg-type]
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        status="running",
        total_units=total_units,
        ai_units=ai_units,
        free_units=free_units,
        phase="translating",
    )
    job = _ManagedJob(
        workspace=ws,
        snapshot=snap,
        mode=mode,  # type: ignore[arg-type]
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        register=None,
        base_url=None,
        style_profile=None,
        artifact_dir=tmp_path / "exports",
    )
    return JobManager(), job


def test_eta_ignores_skip_and_cache_burst_during_warmup(tmp_path: Path) -> None:
    manager, job = _make_direct_telemetry_job(
        tmp_path,
        mode="hybrid",
        total_units=8300,
        ai_units=3000,
        free_units=4000,
    )
    t0 = 100.0
    job.telemetry.started_at = t0
    job.telemetry.phases["prepare"].start(t0)
    job.telemetry.phases["prepare"].finish(t0 + 1.0, "done")
    job.telemetry.phases["profiling"].finish(t0 + 1.0, "skipped")
    job.telemetry.phases["free_translate"].start(t0 + 1.0)
    job.telemetry.phases["ai_translate"].start(t0 + 1.0)
    job.telemetry.lane_rates["free"].remaining = 4000
    job.telemetry.lane_rates["ai"].remaining = 3000

    # 1,300 skipped units committed immediately must not produce an inflated speed/ETA.
    job.snapshot = job.snapshot.model_copy(
        update={"completed_units": 1300, "skipped_units": 1300, "phase": "translating"}
    )
    fields = manager._build_telemetry_fields(job, now=t0 + 1.5)
    assert fields["units_per_minute"] is None
    assert fields["eta_seconds"] is None

    # A 100% cache-hit chunk on free lane must reduce remaining without faking translation rate.
    manager._record_lane_chunk_progress(
        job,
        "free",
        d_non_skip=160,
        d_cache_hits=160,
        now=t0 + 2.5,
    )
    assert job.telemetry.lane_rates["free"].remaining == 3840
    assert job.telemetry.lane_rates["free"].ewma_rate is None
    job.snapshot = job.snapshot.model_copy(
        update={"completed_units": 1460, "translated_units": 160, "cache_hits": 160}
    )
    fields = manager._build_telemetry_fields(job, now=t0 + 2.5)
    assert fields["units_per_minute"] is None
    assert fields["eta_seconds"] is None

    # A tiny sub-warmup work chunk (10 units in 1.0s: work_units < 20 and work_seconds < 5.0)
    # also stays in warmup.
    manager._record_lane_chunk_progress(
        job,
        "free",
        d_non_skip=10,
        d_cache_hits=0,
        now=t0 + 3.5,
    )
    fields = manager._build_telemetry_fields(job, now=t0 + 3.5)
    assert fields["eta_seconds"] is None

    # During preparing/profiling phases, speed and ETA must always be None.
    job.snapshot = job.snapshot.model_copy(update={"phase": "profiling"})
    prof_fields = manager._build_telemetry_fields(job, now=t0 + 4.0)
    assert prof_fields["units_per_minute"] is None
    assert prof_fields["eta_seconds"] is None


def test_hybrid_eta_waits_for_ai_warmup_then_uses_max_lane_eta(tmp_path: Path) -> None:
    manager, job = _make_direct_telemetry_job(
        tmp_path,
        mode="hybrid",
        total_units=3000,
        ai_units=2000,
        free_units=1000,
    )
    t0 = 200.0
    job.telemetry.started_at = t0
    job.telemetry.phases["free_translate"].start(t0)
    job.telemetry.phases["ai_translate"].start(t0)
    job.telemetry.lane_rates["free"].remaining = 1000
    job.telemetry.lane_rates["free"].active_chunk_len = 160
    job.telemetry.lane_rates["ai"].remaining = 2000
    job.telemetry.lane_rates["ai"].active_chunk_len = 175

    # Free lane finishes chunk 1 (160 non-cache units in 4.0s -> 40.0 u/s), AI still on chunk 1.
    manager._record_lane_chunk_progress(
        job,
        "free",
        d_non_skip=160,
        d_cache_hits=0,
        now=t0 + 4.0,
    )
    job.snapshot = job.snapshot.model_copy(update={"completed_units": 160, "translated_units": 160})
    fields_free_only = manager._build_telemetry_fields(job, now=t0 + 4.0)
    assert fields_free_only["eta_seconds"] is None

    # AI lane finishes chunk 1 (175 non-cache units in 35.0s -> 5.0 u/s).
    # Remaining: free=840 (eta_free ~= 21s - inflight), ai=1825 (eta_ai = 1825/5 = 365.0s).
    manager._record_lane_chunk_progress(
        job,
        "ai",
        d_non_skip=175,
        d_cache_hits=0,
        now=t0 + 35.0,
    )
    job.snapshot = job.snapshot.model_copy(update={"completed_units": 335, "translated_units": 335})
    fields_both = manager._build_telemetry_fields(job, now=t0 + 35.0)
    assert fields_both["eta_seconds"] == pytest.approx(365.0, abs=0.5)
    assert fields_both["units_per_minute"] == pytest.approx(5.0 * 60.0, abs=0.1)


def test_lane_ewma_excludes_pause_duration(tmp_path: Path) -> None:
    manager, job = _make_direct_telemetry_job(
        tmp_path,
        mode="ai",
        total_units=1000,
        ai_units=1000,
        free_units=0,
    )
    t0 = 500.0
    job.telemetry.started_at = t0
    job.telemetry.phases["ai_translate"].start(t0)
    job.telemetry.lane_rates["ai"].remaining = 1000
    job.telemetry.lane_rates["ai"].active_chunk_len = 160

    # Chunk 1: 100 units in 10.0s -> 10.0 u/s.
    manager._record_lane_chunk_progress(
        job,
        "ai",
        d_non_skip=100,
        d_cache_hits=0,
        now=t0 + 10.0,
    )
    assert job.telemetry.lane_rates["ai"].ewma_rate == pytest.approx(10.0, abs=1e-6)

    # Pause for 600s after 2s of active work, then resume and run 8s more before chunk 2 commits.
    job.telemetry.phases["ai_translate"].pause(t0 + 12.0)
    job.telemetry.phases["ai_translate"].resume(t0 + 612.0)
    manager._record_lane_chunk_progress(
        job,
        "ai",
        d_non_skip=100,
        d_cache_hits=0,
        now=t0 + 620.0,
    )
    # Active dt for chunk 2 is 2s + 8s = 10.0s -> r_k = 10.0 u/s (no 600s pause leakage).
    assert job.telemetry.lane_rates["ai"].ewma_rate == pytest.approx(10.0, abs=1e-6)
    assert job.telemetry.lane_rates["ai"].work_seconds == pytest.approx(20.0, abs=1e-6)
    fields = manager._build_telemetry_fields(job, now=t0 + 620.0)
    assert fields["units_per_minute"] == pytest.approx(600.0, abs=0.1)
    assert fields["eta_seconds"] == pytest.approx(80.0, abs=0.5)


def test_post_translate_running_phases_return_none_eta_while_completed_returns_zero(
    tmp_path: Path,
) -> None:
    manager, job = _make_direct_telemetry_job(
        tmp_path,
        mode="ai",
        total_units=500,
        ai_units=500,
        free_units=0,
    )
    t0 = 300.0
    job.telemetry.started_at = t0
    job.telemetry.phases["ai_translate"].start(t0)
    job.telemetry.lane_rates["ai"].remaining = 500
    manager._record_lane_chunk_progress(
        job,
        "ai",
        d_non_skip=500,
        d_cache_hits=0,
        now=t0 + 50.0,
    )
    assert job.telemetry.lane_rates["ai"].remaining == 0

    for build_phase in ("translating", "finalizing", "layout", "qa", "packaging", "exporting"):
        job.snapshot = job.snapshot.model_copy(
            update={"status": "running", "phase": build_phase, "completed_units": 500}
        )
        fields = manager._build_telemetry_fields(job, now=t0 + 55.0)
        assert fields["eta_seconds"] is None, build_phase
        assert fields["units_per_minute"] == pytest.approx(600.0, abs=0.1)

    job.snapshot = job.snapshot.model_copy(
        update={"status": "completed", "phase": "completed", "completed_units": 500}
    )
    done_fields = manager._build_telemetry_fields(job, now=t0 + 86.0)
    assert done_fields["eta_seconds"] == 0.0
    assert done_fields["units_per_minute"] == pytest.approx(600.0, abs=0.1)


def test_instant_hits_excluded_from_work_rate_and_first_two_chunks_use_cumulative_avg(
    tmp_path: Path,
) -> None:
    manager, job = _make_direct_telemetry_job(
        tmp_path,
        mode="ai",
        total_units=1000,
        ai_units=1000,
        free_units=0,
    )
    t0 = 400.0
    job.telemetry.started_at = t0
    job.telemetry.phases["ai_translate"].start(t0)
    job.telemetry.lane_rates["ai"].remaining = 1000

    # Chunk 1: 160 units where 60 are instant hits (cache + short_phrase + dedup) in 5.0s
    # -> work=100 in 5.0s -> 20.0 u/s.
    manager._record_lane_chunk_progress(
        job,
        "ai",
        d_non_skip=160,
        d_cache_hits=20,
        d_instant_hits=60,
        now=t0 + 5.0,
    )
    ls = job.telemetry.lane_rates["ai"]
    assert ls.remaining == 840
    assert ls.work_units == 100
    assert ls.ewma_rate == pytest.approx(20.0, abs=1e-6)

    # Chunk 2: 100% instant hits (0 API work) -> reduces remaining without changing rate.
    manager._record_lane_chunk_progress(
        job,
        "ai",
        d_non_skip=140,
        d_cache_hits=40,
        d_instant_hits=140,
        now=t0 + 6.0,
    )
    assert ls.remaining == 700
    assert ls.work_chunks == 1
    assert ls.ewma_rate == pytest.approx(20.0, abs=1e-6)

    # Chunk 2 (real work #2): 100 real units in 15.0s -> cumulative avg = 200 / 20.0 = 10.0 u/s.
    manager._record_lane_chunk_progress(
        job,
        "ai",
        d_non_skip=100,
        d_cache_hits=0,
        d_instant_hits=0,
        now=t0 + 21.0,
    )
    assert ls.work_chunks == 2
    assert ls.ewma_rate == pytest.approx(10.0, abs=1e-6)

    # Chunk 3 (real work #3): 160 real units in 32.0s (5.0 u/s) -> EWMA alpha=0.25 -> 8.75 u/s.
    manager._record_lane_chunk_progress(
        job,
        "ai",
        d_non_skip=160,
        d_cache_hits=0,
        d_instant_hits=0,
        now=t0 + 53.0,
    )
    assert ls.work_chunks == 3
    assert ls.ewma_rate == pytest.approx(0.25 * 5.0 + 0.75 * 10.0, abs=1e-6)


@pytest.mark.anyio
async def test_subscribe_list_jobs_fresh_elapsed_and_active_started_at_ms(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import lokarpg.web.job_manager as jm_mod

    orig_chunk = jm_mod._chunk_translation_items
    monkeypatch.setattr(
        jm_mod,
        "_chunk_translation_items",
        lambda items, *, max_chunk_items=20: orig_chunk(
            items,
            max_chunk_items=min(max_chunk_items, 4),
        ),
    )

    game_dir = _copy_fixture_game(tmp_path / "game_live_clock")
    first_call = asyncio.Event()
    release_gate = asyncio.Event()
    resume_started = asyncio.Event()
    resume_release_gate = asyncio.Event()
    phase = "initial"

    class _GatedTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if phase == "initial":
                first_call.set()
                await release_gate.wait()
            elif phase == "resumed":
                resume_started.set()
                await resume_release_gate.wait()
            qs = parse_qs(request.content.decode("utf-8")).get("q", [])
            return httpx.Response(200, json=[f"ID:{q}" for q in qs])

    manager = JobManager(transport=_GatedTransport(), keepalive_interval=0.05)
    try:
        scan = await manager.register_scan(project_path=game_dir)
        snap = await manager.start_job(scan_id=scan.scan_id, mode="free")
        job_id = snap.job_id

        await asyncio.wait_for(first_call.wait(), timeout=5.0)
        stale_snapshot_elapsed = manager._get_job(job_id).snapshot.elapsed_seconds
        await asyncio.sleep(0.20)

        # subscribe() must send live elapsed_seconds (not stale job.snapshot=0.0).
        initial_payload: dict[str, Any] = {}
        async for evt_name, raw in manager.subscribe(job_id):
            if evt_name == "snapshot":
                initial_payload = json.loads(raw)
                break

        assert initial_payload["status"] == "running"
        assert initial_payload["elapsed_seconds"] >= stale_snapshot_elapsed + 0.12
        start_anchor_1 = initial_payload.get("active_started_at_ms")
        assert isinstance(start_anchor_1, int) and start_anchor_1 > 0

        listed = [j for j in manager.list_jobs() if j.job_id == job_id]
        assert len(listed) == 1
        assert listed[0].elapsed_seconds >= stale_snapshot_elapsed + 0.12
        assert isinstance(listed[0].active_started_at_ms, int)

        # Pause freezes active_started_at_ms to None and stops elapsed growth.
        manager.pause_job(job_id)
        release_gate.set()
        paused_snap = await async_wait_until(
            lambda: s if (s := manager.get_snapshot(job_id)).status == "paused" else None,
            timeout=10.0,
            interval=0.02,
            message="Live clock job did not enter paused state",
        )
        assert paused_snap.status == "paused"
        assert paused_snap.active_started_at_ms is None
        paused_elapsed = paused_snap.elapsed_seconds

        await asyncio.sleep(0.15)
        still_paused = manager.get_snapshot(job_id)
        assert still_paused.elapsed_seconds == pytest.approx(paused_elapsed, abs=0.005)
        assert still_paused.active_started_at_ms is None

        # Resume shifts active_started_at_ms forward by the paused duration.
        phase = "resumed"
        manager.resume_job(job_id)
        await asyncio.wait_for(resume_started.wait(), timeout=5.0)
        resumed_snap = manager.get_snapshot(job_id)
        assert resumed_snap.status == "running"
        assert isinstance(resumed_snap.active_started_at_ms, int)
        assert resumed_snap.active_started_at_ms >= start_anchor_1 + 100

        resume_release_gate.set()
        final_snap = await async_wait_until(
            lambda: (
                s
                if (s := manager.get_snapshot(job_id)).status
                in ("completed", "failed", "cancelled")
                else None
            ),
            timeout=10.0,
            interval=0.02,
            message="Live clock job did not reach terminal status",
        )
        assert final_snap.status == "completed"
        assert final_snap.active_started_at_ms is None
    finally:
        release_gate.set()
        resume_release_gate.set()
        await manager.shutdown()
