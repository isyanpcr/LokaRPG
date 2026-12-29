"""Targeted TDD tests for Batch 4.9-D (SSE delta events, redaction, UX-02, editor guard)."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest
from conftest import require_node

from lokarpg.core.models import JobEventEntry, JobSnapshot
from lokarpg.web.job_manager import (
    JobManager,
    _JobTelemetry,
    _ManagedJob,
)

ROOT = Path(__file__).resolve().parent.parent
INDEX_HTML = ROOT / "src" / "lokarpg" / "web" / "templates" / "index.html"
APP_JS = ROOT / "src" / "lokarpg" / "web" / "static" / "app.js"
EDITOR_JS = ROOT / "src" / "lokarpg" / "web" / "static" / "editor.js"


def _make_stub_job(job_id: str = "job-d14") -> _ManagedJob:
    snap = JobSnapshot(
        job_id=job_id,
        scan_id="scan-d14",
        mode="hybrid",
        provider="gemini",
        model_id="gemini-2.5-flash",
        status="running",
        total_units=10,
        completed_units=2,
    )
    return _ManagedJob(
        workspace=None,  # type: ignore[arg-type]
        snapshot=snap,
        mode="hybrid",
        provider="gemini",
        model_id="gemini-2.5-flash",
        register="santai",
        base_url=None,
        style_profile=None,
        artifact_dir=ROOT / ".tmp_d14_unused",
        telemetry=_JobTelemetry(),
    )


def test_models_job_event_entry_seq_and_backwards_compat() -> None:
    ev = JobEventEntry(offset_seconds=1.5, message="Mulai")
    assert ev.seq == 0
    assert ev.category == ""

    snap = JobSnapshot(
        job_id="j1",
        scan_id="s1",
        mode="free",
        provider="google_free",
        model_id="clients5",
        status="running",
    )
    assert snap.event_seq == 0


def test_job_manager_event_ring_buffer_150_redacts_secrets_paths_and_localizes_en() -> None:
    from lokarpg.web.job_manager import _sanitize_and_localize_event_text

    jm = JobManager()
    job = _make_stub_job()
    for i in range(1, 171):
        jm._append_job_event(job, f"Chunk #{i} selesai", level="info")

    assert len(job.telemetry.events) == 150
    assert job.telemetry.event_seq == 170
    assert job.telemetry.events[0].seq == 21
    assert job.telemetry.events[-1].seq == 170
    assert job.snapshot.event_seq == 170
    assert len(job.snapshot.recent_events) == 150

    cleaned_win = _sanitize_and_localize_event_text(
        r"HTTP 429 rate limit exceeded reading C:\Users\Pongo\Game\www\data\Map012.json "
        "with key sk-secret-abc123456",
        extra_secrets=("sk-secret-abc123456",),
    )
    assert "sk-secret-abc123456" not in cleaned_win
    assert r"C:\Users\Pongo" not in cleaned_win
    assert "[path-lokal]/Map012.json" in cleaned_win
    assert "429" in cleaned_win
    assert "batas" in cleaned_win.lower() or "rate" not in cleaned_win.lower()

    cleaned_posix = _sanitize_and_localize_event_text(
        "Request timed out at /home/alice/rpg/data/CommonEvents.json",
    )
    assert "/home/alice" not in cleaned_posix
    assert "[path-lokal]/CommonEvents.json" in cleaned_posix
    assert "habis" in cleaned_posix.lower() or "waktu" in cleaned_posix.lower()


def test_job_manager_sse_delta_after_seq_and_empty_events_when_unchanged() -> None:
    jm = JobManager(keepalive_interval=0.05)
    job = _make_stub_job("job-sse")
    jm._jobs[job.snapshot.job_id] = job
    jm._append_job_event(job, "Event 1")
    jm._append_job_event(job, "Event 2")
    jm._append_job_event(job, "Event 3", level="warn")

    async def _run() -> None:
        # 1. Subscribe with after_seq=2 returns only Event 3.
        it_partial = jm.subscribe(job.snapshot.job_id, after_seq=2).__aiter__()
        name1, payload1 = await it_partial.__anext__()
        assert name1 == "snapshot"
        data1 = json.loads(payload1)
        assert data1["event_seq"] == 3
        assert [e["seq"] for e in data1["recent_events"]] == [3]

        # 2. Progress update without new event sends recent_events: [].
        jm._update_snapshot(job, completed_units=5, current_file="Map002.json")
        name2, payload2 = await it_partial.__anext__()
        assert name2 == "snapshot"
        data2 = json.loads(payload2)
        assert data2["event_seq"] == 3
        assert data2["recent_events"] == []

        # 3. Adding Event 4 sends only Event 4.
        jm._append_job_event(job, "Event 4", level="error")
        jm._update_snapshot(job, completed_units=6)
        name3, payload3 = await it_partial.__anext__()
        assert name3 == "snapshot"
        data3 = json.loads(payload3)
        assert data3["event_seq"] == 4
        assert [e["seq"] for e in data3["recent_events"]] == [4]

        # 4. Subscribe with after_seq=latest returns empty recent_events.
        it_caught_up = jm.subscribe(job.snapshot.job_id, after_seq=4).__aiter__()
        _, payload4 = await it_caught_up.__anext__()
        data4 = json.loads(payload4)
        assert data4["event_seq"] == 4
        assert data4["recent_events"] == []

        await it_partial.aclose()
        await it_caught_up.aclose()

    asyncio.run(_run())


def test_job_manager_forwards_job_id_and_work_dir_to_ai_translator() -> None:
    src = (ROOT / "src" / "lokarpg" / "web" / "job_manager.py").read_text(encoding="utf-8")
    idx = src.find("AITranslator(")
    assert idx != -1
    snippet = src[idx : idx + 1500]
    assert "work_dir=ws.work_dir" in snippet
    assert "job_id=job_id" in snippet


def test_web_ui_ux02_campuran_pintar_and_events_toolbar_markup() -> None:
    html = INDEX_HTML.read_text(encoding="utf-8")
    assert '<strong class="preset-card-title">Campuran Pintar</strong>' in html
    assert 'aria-label="Pilih Gaya Sapaan Campuran Pintar"' in html
    assert '<option value="hybrid">Campuran (Pertahankan onomatope ikonik)</option>' in html
    assert 'data-event-filter="all"' in html
    assert 'data-event-filter="warn_error"' in html
    assert 'id="btn-live-copy-events"' in html
    assert 'id="btn-result-copy-events"' in html
    assert 'id="live-events-disclosure"' in html
    assert 'id="result-events-disclosure"' in html


@pytest.mark.node
def test_web_ui_broadcast_409_editor_guard_and_incremental_events_js() -> None:
    node_bin = require_node()
    node_probe = r"""
const fs = require("fs");
const assert = require("assert");
const [editorPath, appPath] = process.argv.slice(1);
const editorSrc = fs.readFileSync(editorPath, "utf8");
const appSrc = fs.readFileSync(appPath, "utf8");

assert(editorSrc.includes("isOpen,"), "editor.js must export isOpen on window.LokaEditor");
assert(appSrc.includes("hasActiveEditorGuardState"), "app.js must guard editor open or dirty");
assert(appSrc.includes("Panel editor sedang terbuka."), "banner must mention open editor panel");
assert(appSrc.includes("after_seq="), "app.js must pass after_seq= on SSE reconnect");
assert(appSrc.includes("eventsLog"), "app.js must maintain deduplicated eventsLog buffer");
assert(appSrc.includes("warn_error"), "app.js must support warn_error filter");
"""
    proc = subprocess.run(
        [node_bin, "-e", node_probe, str(EDITOR_JS), str(APP_JS)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"


def test_server_events_endpoint_accepts_after_seq() -> None:
    server_src = (ROOT / "src" / "lokarpg" / "web" / "server.py").read_text(encoding="utf-8")
    idx = server_src.find("async def stream_job_events(")
    assert idx != -1
    snippet = server_src[idx : idx + 2000]
    assert "after_seq" in snippet
    assert "manager.subscribe(job_id, after_seq=after_seq)" in snippet


@pytest.mark.anyio
async def test_server_sse_after_seq_live_response() -> None:
    import httpx

    from lokarpg.web.server import create_app

    jm = JobManager(keepalive_interval=0.05)
    job = _make_stub_job("job-http-sse")
    job.snapshot = job.snapshot.model_copy(update={"status": "completed"})
    jm._jobs[job.snapshot.job_id] = job
    jm._append_job_event(job, "Satu")
    jm._append_job_event(job, "Dua", level="warn")

    app = create_app(port=18470, session_token="tok-d14", job_manager=jm)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18470") as client:
        resp = await client.get(
            "/api/jobs/job-http-sse/events?after_seq=1",
            headers={"X-Local-Token": "tok-d14"},
        )
    assert resp.status_code == 200
    data_line = next(ln for ln in resp.text.splitlines() if ln.startswith("data: "))
    payload = json.loads(data_line[6:])
    assert payload["event_seq"] == 2
    assert [e["seq"] for e in payload["recent_events"]] == [2]
