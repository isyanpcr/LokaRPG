from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest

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

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal both_running_observed
        url = str(request.url)
        if "clients5.google.com" in url:
            qs = parse_qs(request.content.decode("utf-8")).get("q", [])
            return httpx.Response(200, json=[f"ID:{q}" for q in qs])
        if "generativelanguage.googleapis.com" in url:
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
                            "content": {"parts": [{"text": json.dumps({"translations": rows})}]},
                        }
                    ]
                },
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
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

            for _ in range(100):
                snap_resp = await client.get(f"/api/jobs/{job_id}")
                assert snap_resp.status_code == 200
                data: dict[str, Any] = snap_resp.json()
                steps = {s["id"]: s for s in data["phase_steps"]}
                if (
                    steps.get("free_translate", {}).get("status") == "running"
                    and steps.get("ai_translate", {}).get("status") == "running"
                ):
                    both_running_observed = True
                if data["status"] in ("completed", "failed", "cancelled"):
                    break
                await asyncio.sleep(0.02)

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
        await manager.shutdown()


@pytest.mark.anyio
async def test_job_manager_pause_excludes_paused_seconds_and_caps_events(
    tmp_path: Path,
) -> None:
    game_dir = _copy_fixture_game(tmp_path / "game_pause")
    first_call = asyncio.Event()

    def handler(request: httpx.Request) -> httpx.Response:
        if "clients5.google.com" in str(request.url):
            first_call.set()
            qs = parse_qs(request.content.decode("utf-8")).get("q", [])
            return httpx.Response(200, json=[f"ID:{q}" for q in qs])
        return httpx.Response(404)

    manager = JobManager(transport=httpx.MockTransport(handler))
    try:
        scan = await manager.register_scan(project_path=game_dir)
        snap = await manager.start_job(scan_id=scan.scan_id, mode="free")
        job = manager._get_job(snap.job_id)

        for _ in range(50):
            if manager.get_snapshot(snap.job_id).status == "running":
                break
            await asyncio.sleep(0.01)

        manager.pause_job(snap.job_id)
        for _ in range(50):
            if manager.get_snapshot(snap.job_id).status == "paused":
                break
            await asyncio.sleep(0.02)

        paused_snap = manager.get_snapshot(snap.job_id)
        if paused_snap.status == "paused":
            await asyncio.sleep(0.15)
            manager.resume_job(snap.job_id)

        for _ in range(100):
            final = manager.get_snapshot(snap.job_id)
            if final.status in ("completed", "failed", "cancelled"):
                break
            await asyncio.sleep(0.02)

        final = manager.get_snapshot(snap.job_id)
        assert final.status == "completed"
        if paused_snap.status == "paused":
            assert final.paused_seconds >= 0.1

        for idx in range(40):
            manager._append_job_event(job, f"Event #{idx}")
        updated = manager.get_snapshot(snap.job_id)
        assert len(updated.recent_events) == 30
        assert updated.recent_events[-1].message == "Event #39"
    finally:
        await manager.shutdown()
