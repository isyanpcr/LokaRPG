from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from conftest import async_wait_until

from lokarpg.core.cache import TranslationCache
from lokarpg.core.models import GameStyleProfile
from lokarpg.translators.ai_client import DEFAULT_RATE_LIMITS_BY_PROVIDER, AIProviderConfig
from lokarpg.translators.ai_translator import AITranslator
from lokarpg.translators.base import AsyncRateLimiter as RealLimiter
from lokarpg.translators.base import CircuitBreaker as RealBreaker
from lokarpg.translators.free_google import FreeGoogleTranslator
from lokarpg.translators.profiler import GameStyleProfiler
from lokarpg.web.job_manager import JobConflictError, JobManager
from lokarpg.web.security import CredentialStore

FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures" / "sample_mv_game"


class _FakeKeyring:
    def __init__(self) -> None:
        self.store: dict[tuple[str, str], str] = {}

    def set_password(self, service: str, username: str, password: str) -> None:
        self.store[(service, username)] = password

    def get_password(self, service: str, username: str) -> str | None:
        return self.store.get((service, username))

    def delete_password(self, service: str, username: str) -> None:
        self.store.pop((service, username), None)


def _build_synthetic_mv_game(
    dst_root: Path,
    *,
    num_events: int,
    choices_per_event: int = 1,
    dialogues_per_event: int = 2,
    include_skip_lines: bool = False,
) -> Path:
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

    events: list[dict[str, Any] | None] = [None]
    for ev_idx in range(1, num_events + 1):
        cmds: list[dict[str, Any]] = []
        if choices_per_event > 0:
            choices = [f"Marker{ev_idx}x{c}" for c in range(choices_per_event)]
            cmds.append({"code": 102, "indent": 0, "parameters": [choices, 1, 0, 2, 0]})
            for c_idx, c_label in enumerate(choices):
                cmds.append({"code": 402, "indent": 0, "parameters": [c_idx, c_label]})
                cmds.append({"code": 0, "indent": 1, "parameters": []})
            cmds.append({"code": 404, "indent": 0, "parameters": []})
        for d_idx in range(dialogues_per_event):
            cmds.append({"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]})
            cmds.append(
                {
                    "code": 401,
                    "indent": 0,
                    "parameters": [
                        f"Traveler checks stone signpost {ev_idx}-{d_idx} along the road."
                    ],
                }
            )
        cmds.append({"code": 0, "indent": 0, "parameters": []})
        events.append({"id": ev_idx, "name": f"EV{ev_idx:03d}", "pages": [{"list": cmds}]})

    if include_skip_lines:
        skip_ev_id = num_events + 1
        events.append(
            {
                "id": skip_ev_id,
                "name": f"EV{skip_ev_id:03d}",
                "pages": [
                    {
                        "list": [
                            {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                            {"code": 401, "indent": 0, "parameters": ["..."]},
                            {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                            {"code": 401, "indent": 0, "parameters": ["---"]},
                            {"code": 0, "indent": 0, "parameters": []},
                        ]
                    }
                ],
            }
        )

    map_payload = {
        "displayName": "Quiet Crossroads",
        "width": 17,
        "height": 13,
        "events": events,
    }
    (dst_www / "data" / "Map001.json").write_text(json.dumps(map_payload), encoding="utf-8")
    (dst_www / "data" / "CommonEvents.json").write_text("[null]", encoding="utf-8")
    (dst_www / "data" / "Troops.json").write_text("[null]", encoding="utf-8")
    return dst_root


def _make_gemini_cred_store() -> CredentialStore:
    store = CredentialStore(keyring_backend=_FakeKeyring(), environ={})
    store.set_key("gemini", "AIzaHybridParallelTest12345", persist="session")
    return store


@pytest.fixture
async def make_jm() -> AsyncIterator[Callable[..., JobManager]]:
    managers: list[JobManager] = []

    def _factory(**kwargs: Any) -> JobManager:
        jm = JobManager(**kwargs)
        managers.append(jm)
        return jm

    yield _factory
    for jm in managers:
        await jm.shutdown()


def _gemini_translation_response(body: dict[str, Any]) -> httpx.Response:
    user_text = body["contents"][0]["parts"][0]["text"]
    items_block = user_text.split("TARGET ITEMS TO TRANSLATE:\n", 1)[-1]
    rows = [json.loads(line) for line in items_block.splitlines() if line.strip().startswith("{")]
    trans = [{"id": r["id"], "text": f"ID: {r['text']}"} for r in rows]
    return httpx.Response(
        200,
        json={
            "candidates": [{"content": {"parts": [{"text": json.dumps({"translations": trans})}]}}]
        },
    )


@pytest.mark.anyio
async def test_hybrid_macro_batching_and_concurrent_execution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_jm: Callable[..., JobManager],
) -> None:
    monkeypatch.setitem(DEFAULT_RATE_LIMITS_BY_PROVIDER, "gemini", (60000, None))
    # 39 events * (1 choice + 3 dialogues) + 1 displayName + 2 skip = 40 free + 117 AI + 2 skip
    game_root = _build_synthetic_mv_game(
        tmp_path / "macro_concurrent_game",
        num_events=39,
        choices_per_event=1,
        dialogues_per_event=3,
        include_skip_lines=True,
    )
    store = _make_gemini_cred_store()

    clients5_batch_sizes: list[int] = []
    ai_context_lengths: list[int] = []
    free_entered = asyncio.Event()
    ai_entered = asyncio.Event()

    orig_ai_translate = AITranslator.translate_batch

    async def spy_ai_translate(
        self: AITranslator,
        items: Any,
        *,
        context_items: Any = None,
    ) -> Any:
        ai_context_lengths.append(len(context_items) if context_items is not None else 0)
        return await orig_ai_translate(self, items, context_items=context_items)

    monkeypatch.setattr(AITranslator, "translate_batch", spy_ai_translate)

    class _ConcurrentBarrierTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if request.url.host == "clients5.google.com":
                queries = parse_qs(request.content.decode("utf-8"))["q"]
                clients5_batch_sizes.append(len(queries))
                free_entered.set()
                # Would deadlock with TimeoutError if free_tr and ai_tr ran sequentially.
                await asyncio.wait_for(ai_entered.wait(), timeout=2.0)
                return httpx.Response(200, json=[f"Gratis: {q}" for q in queries])

            body = json.loads(request.content.decode("utf-8"))
            sys_text = body.get("systemInstruction", {}).get("parts", [{}])[0].get("text", "")
            if "localization director" in sys_text:
                payload = {
                    "genre_and_tone": "Fantasi Netral",
                    "pronoun_entries": [],
                    "glossary_entries": [],
                }
                return httpx.Response(
                    200,
                    json={"candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}}]},
                )
            ai_entered.set()
            await asyncio.wait_for(free_entered.wait(), timeout=2.0)
            return _gemini_translation_response(body)

    jm = make_jm(
        credential_store=store,
        transport=_ConcurrentBarrierTransport(),
        keepalive_interval=0.05,
    )
    scan = await jm.register_scan(project_path=game_root, provider="gemini")
    profile_yaml = GameStyleProfile(genre_and_tone="Fantasi Netral").to_yaml()

    snap = await jm.start_job(
        scan_id=scan.scan_id,
        mode="hybrid",
        provider="gemini",
        register="santai",
        profile_yaml=profile_yaml,
    )
    job = jm._get_job(snap.job_id)
    assert job.task is not None
    await asyncio.wait_for(job.task, timeout=10.0)

    done = jm.get_snapshot(snap.job_id)
    assert done.status == "completed"
    assert done.completed_units == done.total_units == 161
    assert done.free_units == 40
    assert done.ai_units == 119
    assert done.skipped_units == 2
    assert done.translated_units == 159
    assert len(clients5_batch_sizes) <= 2
    assert sum(clients5_batch_sizes) == 40
    assert ai_context_lengths == [161]


@pytest.mark.anyio
async def test_free_and_ai_modes_use_160_macro_chunks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_jm: Callable[..., JobManager],
) -> None:
    monkeypatch.setitem(DEFAULT_RATE_LIMITS_BY_PROVIDER, "gemini", (60000, None))
    # 50 events * (1 choice + 1 dialogue) + 1 displayName = 101 units (< 160)
    game_root = _build_synthetic_mv_game(
        tmp_path / "macro_160_game",
        num_events=50,
        choices_per_event=1,
        dialogues_per_event=1,
    )
    store = _make_gemini_cred_store()

    free_batch_calls: list[int] = []
    ai_batch_calls: list[int] = []
    orig_free_translate = FreeGoogleTranslator.translate_batch
    orig_ai_translate = AITranslator.translate_batch

    async def spy_free_translate(self: FreeGoogleTranslator, items: Any) -> Any:
        free_batch_calls.append(len(items))
        return await orig_free_translate(self, items)

    async def spy_ai_translate(
        self: AITranslator,
        items: Any,
        *,
        context_items: Any = None,
    ) -> Any:
        ai_batch_calls.append(len(items))
        return await orig_ai_translate(self, items, context_items=context_items)

    monkeypatch.setattr(FreeGoogleTranslator, "translate_batch", spy_free_translate)
    monkeypatch.setattr(AITranslator, "translate_batch", spy_ai_translate)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "clients5.google.com":
            queries = parse_qs(request.content.decode("utf-8"))["q"]
            return httpx.Response(200, json=[f"Gratis: {q}" for q in queries])
        body = json.loads(request.content.decode("utf-8"))
        return _gemini_translation_response(body)

    jm = make_jm(
        credential_store=store,
        transport=httpx.MockTransport(handler),
        keepalive_interval=0.05,
    )
    scan = await jm.register_scan(project_path=game_root, provider="gemini")
    profile_yaml = GameStyleProfile(genre_and_tone="Fantasi Netral").to_yaml()

    free_snap = await jm.start_job(scan_id=scan.scan_id, mode="free", register="santai")
    free_job = jm._get_job(free_snap.job_id)
    assert free_job.task is not None
    await asyncio.wait_for(free_job.task, timeout=10.0)
    assert jm.get_snapshot(free_snap.job_id).status == "completed"
    assert free_batch_calls == [103]

    ai_snap = await jm.start_job(
        scan_id=scan.scan_id,
        mode="ai",
        provider="gemini",
        profile_yaml=profile_yaml,
    )
    ai_job = jm._get_job(ai_snap.job_id)
    assert ai_job.task is not None
    await asyncio.wait_for(ai_job.task, timeout=10.0)
    assert jm.get_snapshot(ai_snap.job_id).status == "completed"
    assert ai_batch_calls == [103]


@pytest.mark.anyio
async def test_hybrid_parallel_cooperative_pause_and_resume(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_jm: Callable[..., JobManager],
) -> None:
    import lokarpg.translators.free_google as free_google_mod

    monkeypatch.setitem(DEFAULT_RATE_LIMITS_BY_PROVIDER, "gemini", (60000, None))
    monkeypatch.setattr(
        free_google_mod,
        "AsyncRateLimiter",
        lambda **kw: RealLimiter(max_concurrency=2, min_delay=0.0, max_delay=0.0),
    )
    # 50 events * (4 choices + 4 dialogues) + 1 displayName = 201 free + 200 AI -> >1 chunk each
    game_root = _build_synthetic_mv_game(
        tmp_path / "pause_resume_parallel_game",
        num_events=50,
        choices_per_event=4,
        dialogues_per_event=4,
    )
    store = _make_gemini_cred_store()

    first_free_started = asyncio.Event()
    first_ai_started = asyncio.Event()
    release_first_chunks = asyncio.Event()

    class _FirstChunkGatedTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if request.url.host == "clients5.google.com":
                first_free_started.set()
                await release_first_chunks.wait()
                queries = parse_qs(request.content.decode("utf-8"))["q"]
                return httpx.Response(200, json=[f"Gratis: {q}" for q in queries])
            body = json.loads(request.content.decode("utf-8"))
            first_ai_started.set()
            await release_first_chunks.wait()
            return _gemini_translation_response(body)

    jm = make_jm(
        credential_store=store,
        transport=_FirstChunkGatedTransport(),
        keepalive_interval=0.05,
    )
    scan = await jm.register_scan(project_path=game_root, provider="gemini")
    profile_yaml = GameStyleProfile(genre_and_tone="Fantasi Netral").to_yaml()

    snap = await jm.start_job(
        scan_id=scan.scan_id,
        mode="hybrid",
        provider="gemini",
        register="santai",
        profile_yaml=profile_yaml,
    )
    await asyncio.wait_for(first_free_started.wait(), timeout=5.0)
    await asyncio.wait_for(first_ai_started.wait(), timeout=5.0)

    jm.pause_job(snap.job_id)
    release_first_chunks.set()

    paused_snap = await async_wait_until(
        lambda: s if (s := jm.get_snapshot(snap.job_id)).status == "paused" else None,
        timeout=10.0,
        interval=0.02,
        message="Hybrid job did not pause after pause_job()",
    )

    assert paused_snap.status == "paused"
    assert paused_snap.pause_reason == "user"
    assert 0 < paused_snap.completed_units < paused_snap.total_units

    ws = jm._get_workspace(scan.scan_id)
    with TranslationCache(ws.db_path) as cache:
        resumable = cache.get_resumable_units(snap.job_id)
        assert 0 < len(resumable) < 403

    jm.resume_job(snap.job_id)
    job = jm._get_job(snap.job_id)
    assert job.task is not None
    await asyncio.wait_for(job.task, timeout=10.0)

    done_snap = jm.get_snapshot(snap.job_id)
    assert done_snap.status == "completed"
    assert done_snap.completed_units == done_snap.total_units == 403
    assert done_snap.translated_units == 403


@pytest.mark.anyio
async def test_hybrid_parallel_fast_mid_flight_cancel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_jm: Callable[..., JobManager],
) -> None:
    monkeypatch.setitem(DEFAULT_RATE_LIMITS_BY_PROVIDER, "gemini", (60000, None))
    game_root = _build_synthetic_mv_game(
        tmp_path / "fast_cancel_hybrid_game",
        num_events=10,
        choices_per_event=1,
        dialogues_per_event=1,
    )
    store = _make_gemini_cred_store()

    free_started = asyncio.Event()
    ai_started = asyncio.Event()
    never_released = asyncio.Event()

    class _HangingBothTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if request.url.host == "clients5.google.com":
                free_started.set()
            else:
                ai_started.set()
            await never_released.wait()
            return httpx.Response(200, json=[])

    jm = make_jm(
        credential_store=store,
        transport=_HangingBothTransport(),
        keepalive_interval=0.05,
    )
    scan = await jm.register_scan(project_path=game_root, provider="gemini")
    profile_yaml = GameStyleProfile(genre_and_tone="Fantasi Netral").to_yaml()

    snap = await jm.start_job(
        scan_id=scan.scan_id,
        mode="hybrid",
        provider="gemini",
        profile_yaml=profile_yaml,
    )
    await asyncio.wait_for(free_started.wait(), timeout=2.0)
    await asyncio.wait_for(ai_started.wait(), timeout=2.0)

    t0 = time.perf_counter()
    jm.cancel_job(snap.job_id)
    job = jm._get_job(snap.job_id)
    assert job.task is not None
    await asyncio.wait_for(job.task, timeout=2.0)
    elapsed = time.perf_counter() - t0
    assert elapsed < 2.0
    assert jm.get_snapshot(snap.job_id).status == "cancelled"

    ws = jm._get_workspace(scan.scan_id)
    with TranslationCache(ws.db_path) as cache:
        rec = cache.get_job(snap.job_id)
        assert rec is not None
        assert rec.status == "cancelled"


@pytest.mark.anyio
async def test_hybrid_parallel_402_partial_progress_preserves_cache_keys_on_resume(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_jm: Callable[..., JobManager],
) -> None:
    import lokarpg.translators.free_google as free_google_mod

    monkeypatch.setitem(DEFAULT_RATE_LIMITS_BY_PROVIDER, "gemini", (60000, None))
    monkeypatch.setattr(
        free_google_mod,
        "AsyncRateLimiter",
        lambda **kw: RealLimiter(max_concurrency=2, min_delay=0.0, max_delay=0.0),
    )
    # 50 events * (4 choices + 1 dialogue) + 1 displayName = 201 free (2 chunks) + 50 AI (1 chunk)
    game_root = _build_synthetic_mv_game(
        tmp_path / "parallel_402_game",
        num_events=50,
        choices_per_event=4,
        dialogues_per_event=1,
    )
    store = _make_gemini_cred_store()

    state = {"fail_402": True}
    allow_free_chunk2 = asyncio.Event()
    free_chunk2_in_flight = asyncio.Event()
    free_batches_seen = 0
    jm_ref: list[JobManager] = []

    class _Ordered402Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal free_batches_seen
            if request.url.host == "clients5.google.com":
                # Hold chunk 2 after its instant hits cache so AI 402 cancels it cleanly.
                if state["fail_402"] and free_batches_seen >= 7:
                    free_chunk2_in_flight.set()
                    await allow_free_chunk2.wait()
                free_batches_seen += 1
                queries = parse_qs(request.content.decode("utf-8"))["q"]
                return httpx.Response(200, json=[f"Gratis: {q}" for q in queries])
            body = json.loads(request.content.decode("utf-8"))
            if state["fail_402"]:
                await async_wait_until(
                    lambda: (
                        free_chunk2_in_flight.is_set()
                        and bool(jm_ref)
                        and any(j.snapshot.completed_units >= 157 for j in jm_ref[0]._jobs.values())
                    ),
                    timeout=5.0,
                    interval=0.005,
                    message="Free chunk 1 did not commit before AI 402",
                )
                return httpx.Response(402, json={"error": {"message": "Payment required"}})
            return _gemini_translation_response(body)

    jm = make_jm(
        credential_store=store,
        transport=_Ordered402Transport(),
        keepalive_interval=0.05,
    )
    jm_ref.append(jm)
    scan = await jm.register_scan(project_path=game_root, provider="gemini")
    profile_yaml = GameStyleProfile(genre_and_tone="Fantasi Netral").to_yaml()

    snap = await jm.start_job(
        scan_id=scan.scan_id,
        mode="hybrid",
        provider="gemini",
        register="santai",
        profile_yaml=profile_yaml,
    )

    paused = await async_wait_until(
        lambda: s if (s := jm.get_snapshot(snap.job_id)).status == "paused" else None,
        timeout=10.0,
        interval=0.02,
        message="Hybrid job did not pause after 402",
    )

    assert paused.status == "paused"
    assert paused.pause_reason == "payment_required"
    assert paused.completed_units == 159
    assert paused.translated_units == 159
    assert free_batches_seen == 7

    ws = jm._get_workspace(scan.scan_id)
    with TranslationCache(ws.db_path) as cache:
        pre_keys = {
            r.unit_id: r.cache_key
            for r in cache.list_job_progress(snap.job_id)
            if r.status == "translated"
        }
        assert len(pre_keys) == paused.translated_units

    # Cross-mode resume to free must complete remaining units without altering pre_keys.
    state["fail_402"] = False
    allow_free_chunk2.set()
    jm.resume_job(snap.job_id, mode="free", register="santai")
    job = jm._get_job(snap.job_id)
    assert job.task is not None
    await asyncio.wait_for(job.task, timeout=10.0)

    done = jm.get_snapshot(snap.job_id)
    assert done.status == "completed"
    assert done.completed_units == done.total_units == 253

    with TranslationCache(ws.db_path) as cache:
        post_map = cache.get_unit_progress_map(snap.job_id)
        for uid, cache_key in pre_keys.items():
            assert post_map[uid].cache_key == cache_key


@pytest.mark.anyio
async def test_hybrid_parallel_free_cooldown_retry_concurrent_with_ai(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_jm: Callable[..., JobManager],
) -> None:
    import lokarpg.translators.free_google as free_google_mod

    monkeypatch.setitem(DEFAULT_RATE_LIMITS_BY_PROVIDER, "gemini", (60000, None))
    monkeypatch.setattr(
        free_google_mod,
        "CircuitBreaker",
        lambda **kw: RealBreaker(
            failure_threshold=2,
            cooldown_seconds=0.05,
            jitter_ratio=0.0,
            clock=kw.get("clock", RealBreaker()._clock),
            rng=lambda: 0.0,
        ),
    )
    monkeypatch.setattr(
        free_google_mod,
        "AsyncRateLimiter",
        lambda **kw: RealLimiter(max_concurrency=2, min_delay=0.0, max_delay=0.0),
    )

    game_root = _build_synthetic_mv_game(
        tmp_path / "hybrid_cooldown_game",
        num_events=15,
        choices_per_event=1,
        dialogues_per_event=1,
    )
    store = _make_gemini_cred_store()
    clients5_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal clients5_calls
        if request.url.host == "clients5.google.com":
            clients5_calls += 1
            if clients5_calls <= 2:
                return httpx.Response(429, text="Transient rate limit")
            queries = parse_qs(request.content.decode("utf-8"))["q"]
            return httpx.Response(200, json=[f"Gratis: {q}" for q in queries])
        if request.url.host == "translate.googleapis.com":
            return httpx.Response(429, text="gtx blocked")
        body = json.loads(request.content.decode("utf-8"))
        return _gemini_translation_response(body)

    jm = make_jm(
        credential_store=store,
        transport=httpx.MockTransport(handler),
        keepalive_interval=0.05,
    )
    scan = await jm.register_scan(project_path=game_root, provider="gemini")
    profile_yaml = GameStyleProfile(genre_and_tone="Fantasi Netral").to_yaml()

    snap = await jm.start_job(
        scan_id=scan.scan_id,
        mode="hybrid",
        provider="gemini",
        profile_yaml=profile_yaml,
    )
    job = jm._get_job(snap.job_id)
    assert job.task is not None
    await asyncio.wait_for(job.task, timeout=10.0)

    done = jm.get_snapshot(snap.job_id)
    assert done.status == "completed"
    assert done.quarantined_units == 0
    assert done.translated_units == done.total_units
    assert done.retries >= 1


@pytest.mark.anyio
async def test_job_manager_billing_tier_wiring_and_resume_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_jm: Callable[..., JobManager],
) -> None:
    game_root = _build_synthetic_mv_game(
        tmp_path / "billing_wiring_game",
        num_events=3,
        choices_per_event=1,
        dialogues_per_event=1,
    )
    store = _make_gemini_cred_store()

    profiler_configs: list[AIProviderConfig] = []
    translator_configs: list[AIProviderConfig] = []
    orig_prof_init = GameStyleProfiler.__init__
    orig_tr_init = AITranslator.__init__

    def spy_prof_init(
        self: GameStyleProfiler, config: AIProviderConfig, *a: Any, **kw: Any
    ) -> None:
        profiler_configs.append(config)
        orig_prof_init(self, config, *a, **kw)

    def spy_tr_init(self: AITranslator, config: AIProviderConfig, *a: Any, **kw: Any) -> None:
        translator_configs.append(config)
        orig_tr_init(self, config, *a, **kw)

    monkeypatch.setattr(GameStyleProfiler, "__init__", spy_prof_init)
    monkeypatch.setattr(AITranslator, "__init__", spy_tr_init)

    state = {"fail_402": True}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "clients5.google.com":
            queries = parse_qs(request.content.decode("utf-8"))["q"]
            return httpx.Response(200, json=[f"Gratis: {q}" for q in queries])
        body = json.loads(request.content.decode("utf-8"))
        sys_text = body.get("systemInstruction", {}).get("parts", [{}])[0].get("text", "")
        if "localization director" in sys_text:
            payload = {
                "genre_and_tone": "Fantasi Netral",
                "pronoun_entries": [],
                "glossary_entries": [],
            }
            return httpx.Response(
                200,
                json={"candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}}]},
            )
        if state["fail_402"]:
            return httpx.Response(402, json={"error": {"message": "Payment required"}})
        return _gemini_translation_response(body)

    jm = make_jm(
        credential_store=store,
        transport=httpx.MockTransport(handler),
        keepalive_interval=0.05,
    )
    scan = await jm.register_scan(project_path=game_root, provider="gemini")

    # 1. Explicit run_profiler forwards billing_tier="paid".
    await jm.run_profiler(scan_id=scan.scan_id, provider="gemini", billing_tier="paid")
    assert profiler_configs[-1].billing_tier == "paid"

    # Remove style_profile.yaml so _run_job profiler fallback also runs and uses job.billing_tier.
    ws = jm._get_workspace(scan.scan_id)
    ws.style_profile_path.unlink(missing_ok=True)

    # 2. start_job(..., billing_tier="paid") wires snapshot + profiler fallback + AITranslator.
    snap = await jm.start_job(
        scan_id=scan.scan_id,
        mode="hybrid",
        provider="gemini",
        billing_tier="paid",
    )
    assert snap.billing_tier == "paid"

    with pytest.raises(JobConflictError):
        jm.resume_job(snap.job_id, billing_tier="free")

    await async_wait_until(
        lambda: jm.get_snapshot(snap.job_id).status == "paused",
        timeout=10.0,
        interval=0.02,
        message="Paid-tier hybrid job did not pause after 402",
    )

    assert jm.get_snapshot(snap.job_id).status == "paused"
    assert profiler_configs[-1].billing_tier == "paid"
    assert translator_configs[-1].billing_tier == "paid"

    # resume_job(..., billing_tier="free") marks backend_dirty and updates snapshot/config.
    state["fail_402"] = False
    resumed_snap = jm.resume_job(snap.job_id, billing_tier="free")
    assert resumed_snap.billing_tier == "free"
    managed = jm._get_job(snap.job_id)
    assert managed.pending_resume_config is not None
    assert managed.pending_resume_config["billing_tier"] == "free"

    assert managed.task is not None
    await asyncio.wait_for(managed.task, timeout=10.0)
    done_snap = jm.get_snapshot(snap.job_id)
    assert done_snap.status == "completed"
    assert done_snap.billing_tier == "free"
    assert translator_configs[-1].billing_tier == "free"

    with TranslationCache(ws.db_path) as cache:
        rec = cache.get_job(snap.job_id)
        assert rec is not None
        assert json.loads(rec.config_json)["billing_tier"] == "free"


@pytest.mark.anyio
async def test_job_manager_shares_token_bucket_pacer_between_stage1_and_stage2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_jm: Callable[..., JobManager],
) -> None:
    """Web JobManager must pass one shared TokenBucketPacer to Stage 1 and Stage 2."""
    from lokarpg.translators.ai_client import AIClient
    from lokarpg.translators.base import TokenBucketPacer

    game_root = _build_synthetic_mv_game(
        tmp_path / "shared_pacer_game",
        num_events=2,
        choices_per_event=1,
        dialogues_per_event=1,
    )
    store = _make_gemini_cred_store()
    seen_pacers: list[TokenBucketPacer] = []
    orig_client_init = AIClient.__init__

    def spy_client_init(self: AIClient, config: AIProviderConfig, *a: Any, **kw: Any) -> None:
        orig_client_init(self, config, *a, **kw)
        seen_pacers.append(self.pacer)

    monkeypatch.setattr(AIClient, "__init__", spy_client_init)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "clients5.google.com":
            queries = parse_qs(request.content.decode("utf-8"))["q"]
            return httpx.Response(200, json=[f"Gratis: {q}" for q in queries])
        body = json.loads(request.content.decode("utf-8"))
        sys_text = body.get("systemInstruction", {}).get("parts", [{}])[0].get("text", "")
        if "localization director" in sys_text:
            payload = {
                "genre_and_tone": "Fantasi Netral",
                "default_casualness_tier": "tier_2_santai_natural",
                "genre_guard": "Natural Indonesian",
                "pronoun_entries": [],
                "glossary_entries": [],
            }
            return httpx.Response(
                200,
                json={"candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}}]},
            )
        return _gemini_translation_response(body)

    jm = make_jm(
        credential_store=store,
        transport=httpx.MockTransport(handler),
        keepalive_interval=0.05,
    )
    scan = await jm.register_scan(project_path=game_root, provider="gemini")
    snap = await jm.start_job(
        scan_id=scan.scan_id,
        mode="hybrid",
        provider="gemini",
        auto_repair=False,
    )
    managed = jm._get_job(snap.job_id)
    assert managed.task is not None
    await asyncio.wait_for(managed.task, timeout=10.0)
    assert jm.get_snapshot(snap.job_id).status == "completed"
    assert len(seen_pacers) == 2
    assert seen_pacers[0] is seen_pacers[1]


@pytest.mark.anyio
async def test_hybrid_ai_chunks_use_175_while_free_chunks_stay_160(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_jm: Callable[..., JobManager],
) -> None:
    monkeypatch.setitem(DEFAULT_RATE_LIMITS_BY_PROVIDER, "gemini", (60000, None))
    # 170 events * (1 choice + 1 dialogue) + 1 displayName = 341 units:
    # 170 free choices + 1 free displayName = 171 free units -> [160, 11]
    # 170 ai dialogues -> [170] (single AI chunk <= 175 instead of [160, 10])
    game_root = _build_synthetic_mv_game(
        tmp_path / "hybrid_175_game",
        num_events=170,
        choices_per_event=1,
        dialogues_per_event=1,
    )
    store = _make_gemini_cred_store()
    free_chunk_sizes: list[int] = []
    ai_chunk_sizes: list[int] = []
    orig_free = FreeGoogleTranslator.translate_batch
    orig_ai = AITranslator.translate_batch

    async def spy_free(self: FreeGoogleTranslator, items: Any) -> Any:
        free_chunk_sizes.append(len(items))
        return await orig_free(self, items)

    async def spy_ai(self: AITranslator, items: Any, *, context_items: Any = None) -> Any:
        ai_chunk_sizes.append(len(items))
        return await orig_ai(self, items, context_items=context_items)

    monkeypatch.setattr(FreeGoogleTranslator, "translate_batch", spy_free)
    monkeypatch.setattr(AITranslator, "translate_batch", spy_ai)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "clients5.google.com":
            queries = parse_qs(request.content.decode("utf-8"))["q"]
            return httpx.Response(200, json=[f"Gratis: {q}" for q in queries])
        body = json.loads(request.content.decode("utf-8"))
        return _gemini_translation_response(body)

    jm = make_jm(
        credential_store=store,
        transport=httpx.MockTransport(handler),
        keepalive_interval=0.05,
    )
    scan = await jm.register_scan(project_path=game_root, provider="gemini")
    snap = await jm.start_job(
        scan_id=scan.scan_id,
        mode="hybrid",
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        profile_yaml=GameStyleProfile(genre_and_tone="Fantasi Netral").to_yaml(),
    )
    job = jm._get_job(snap.job_id)
    assert job.task is not None
    await asyncio.wait_for(job.task, timeout=15.0)
    assert jm.get_snapshot(snap.job_id).status == "completed"
    assert free_chunk_sizes == [160, 11]
    assert ai_chunk_sizes == [172]


@pytest.mark.anyio
async def test_ai_subbatch_sse_progress_streams_mid_chunk_without_double_count(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_jm: Callable[..., JobManager],
) -> None:
    monkeypatch.setitem(DEFAULT_RATE_LIMITS_BY_PROVIDER, "gemini", (60000, None))
    # 105 events * 1 dialogue + 1 displayName = 106 units -> single outer AI chunk (<=175)
    # containing multiple ~35-item sub-batches.
    game_root = _build_synthetic_mv_game(
        tmp_path / "ai_subbatch_sse_game",
        num_events=105,
        choices_per_event=0,
        dialogues_per_event=1,
    )
    store = _make_gemini_cred_store()

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        return _gemini_translation_response(body)

    jm = make_jm(
        credential_store=store,
        transport=httpx.MockTransport(handler),
        keepalive_interval=0.05,
    )
    progress_completed: list[int] = []
    orig_update = jm._update_snapshot

    def spy_update(job: Any, *, event_name: str | None = None, **changes: Any) -> Any:
        snap_out = orig_update(job, event_name=event_name, **changes)
        if event_name == "progress" and "completed_units" in changes:
            progress_completed.append(int(changes["completed_units"]))
        return snap_out

    monkeypatch.setattr(jm, "_update_snapshot", spy_update)

    scan = await jm.register_scan(project_path=game_root, provider="gemini")
    snap = await jm.start_job(
        scan_id=scan.scan_id,
        mode="ai",
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        profile_yaml=GameStyleProfile(genre_and_tone="Fantasi Netral").to_yaml(),
    )
    job = jm._get_job(snap.job_id)
    assert job.task is not None
    await asyncio.wait_for(job.task, timeout=15.0)

    final_snap = jm.get_snapshot(snap.job_id)
    assert final_snap.status == "completed"
    assert final_snap.completed_units == final_snap.total_units == 108

    # Must emit intermediate sub-batch progress BEFORE the single outer chunk completes.
    mid_chunk_points = [c for c in progress_completed if 0 < c < final_snap.total_units]
    assert len(mid_chunk_points) >= 2
    assert max(progress_completed) == final_snap.total_units

    # Guardrail anti double-count: remaining == 0 and work_units <= total_units.
    ai_lane = job.telemetry.lane_rates["ai"]
    assert ai_lane.remaining == 0
    assert ai_lane.work_units <= final_snap.total_units


@pytest.mark.anyio
async def test_hybrid_subbatch_sse_progress_and_anti_double_count(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_jm: Callable[..., JobManager],
) -> None:
    monkeypatch.setitem(DEFAULT_RATE_LIMITS_BY_PROVIDER, "gemini", (60000, None))
    # 105 events * (1 choice + 1 dialogue) + 1 displayName = 211 units:
    # 106 free units + 105 AI units (single outer AI chunk <= 175).
    game_root = _build_synthetic_mv_game(
        tmp_path / "hybrid_subbatch_sse_game",
        num_events=105,
        choices_per_event=1,
        dialogues_per_event=1,
    )
    store = _make_gemini_cred_store()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "clients5.google.com":
            queries = parse_qs(request.content.decode("utf-8"))["q"]
            return httpx.Response(200, json=[f"Gratis: {q}" for q in queries])
        body = json.loads(request.content.decode("utf-8"))
        return _gemini_translation_response(body)

    jm = make_jm(
        credential_store=store,
        transport=httpx.MockTransport(handler),
        keepalive_interval=0.05,
    )
    progress_completed: list[int] = []
    orig_update = jm._update_snapshot

    def spy_update(job: Any, *, event_name: str | None = None, **changes: Any) -> Any:
        snap_out = orig_update(job, event_name=event_name, **changes)
        if event_name == "progress" and "completed_units" in changes:
            progress_completed.append(int(changes["completed_units"]))
        return snap_out

    monkeypatch.setattr(jm, "_update_snapshot", spy_update)

    scan = await jm.register_scan(project_path=game_root, provider="gemini")
    snap = await jm.start_job(
        scan_id=scan.scan_id,
        mode="hybrid",
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        profile_yaml=GameStyleProfile(genre_and_tone="Fantasi Netral").to_yaml(),
    )
    job = jm._get_job(snap.job_id)
    assert job.task is not None
    await asyncio.wait_for(job.task, timeout=15.0)

    final_snap = jm.get_snapshot(snap.job_id)
    assert final_snap.status == "completed"
    assert final_snap.completed_units == final_snap.total_units == 213
    assert max(progress_completed) == final_snap.total_units
    # Monotonic non-decreasing progress across concurrent free + AI sub-batches.
    assert progress_completed == sorted(progress_completed)
    # At least 3 distinct progress updates (free chunk + AI sub-batches + final).
    assert len(set(progress_completed)) >= 3
    assert job.telemetry.lane_rates["ai"].remaining == 0
    assert job.telemetry.lane_rates["ai"].work_units <= 107
    assert job.telemetry.lane_rates["free"].remaining == 0


@pytest.mark.anyio
async def test_ai_subbatch_cancel_mid_chunk_no_error_or_state_corruption(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_jm: Callable[..., JobManager],
) -> None:
    monkeypatch.setitem(DEFAULT_RATE_LIMITS_BY_PROVIDER, "gemini", (60000, None))
    game_root = _build_synthetic_mv_game(
        tmp_path / "ai_subbatch_cancel_game",
        num_events=105,
        choices_per_event=0,
        dialogues_per_event=1,
    )
    store = _make_gemini_cred_store()
    gate = asyncio.Event()
    subbatch_calls = 0

    async def async_handler(request: httpx.Request) -> httpx.Response:
        nonlocal subbatch_calls
        subbatch_calls += 1
        if subbatch_calls >= 2:
            await gate.wait()
        body = json.loads(request.content.decode("utf-8"))
        return _gemini_translation_response(body)

    jm = make_jm(
        credential_store=store,
        transport=httpx.MockTransport(async_handler),
        keepalive_interval=0.05,
    )
    scan = await jm.register_scan(project_path=game_root, provider="gemini")
    snap = await jm.start_job(
        scan_id=scan.scan_id,
        mode="ai",
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        profile_yaml=GameStyleProfile(genre_and_tone="Fantasi Netral").to_yaml(),
    )
    job = jm._get_job(snap.job_id)
    assert job.task is not None

    # Wait until at least one sub-batch has emitted mid-chunk progress, then cancel.
    await async_wait_until(
        lambda: jm.get_snapshot(snap.job_id).completed_units > 0,
        timeout=10.0,
        interval=0.02,
        message="No mid-chunk progress emitted before cancel",
    )

    jm.cancel_job(snap.job_id)
    gate.set()
    await asyncio.wait_for(job.task, timeout=10.0)

    final_snap = jm.get_snapshot(snap.job_id)
    assert final_snap.status == "cancelled"
    assert 0 <= final_snap.completed_units <= final_snap.total_units


@pytest.mark.anyio
async def test_hybrid_multi_provider_fallback_preserves_free_progress(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_jm: Callable[..., JobManager],
) -> None:
    from lokarpg.core.models import FallbackProviderEntry

    monkeypatch.setitem(DEFAULT_RATE_LIMITS_BY_PROVIDER, "gemini", (60000, None))
    monkeypatch.setitem(DEFAULT_RATE_LIMITS_BY_PROVIDER, "groq", (60000, None))
    game_root = _build_synthetic_mv_game(
        tmp_path / "hybrid_fallback_game",
        num_events=12,
        choices_per_event=1,
        dialogues_per_event=2,
    )
    store = _make_gemini_cred_store()
    store.set_key("groq", "gsk_HybridFallback2222", persist="session")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host in {"clients5.google.com", "translate.googleapis.com"}:
            queries = parse_qs(request.content.decode("utf-8"))["q"]
            return httpx.Response(200, json=[f"Gratis: {q}" for q in queries])
        if request.url.host == "generativelanguage.googleapis.com":
            return httpx.Response(402, json={"error": {"message": "Payment required"}})
        body = json.loads(request.content.decode("utf-8"))
        user_txt = body["messages"][-1]["content"]
        items_block = user_txt.split("TARGET ITEMS TO TRANSLATE:\n", 1)[-1]
        rows = [
            json.loads(line) for line in items_block.splitlines() if line.strip().startswith("{")
        ]
        lines = "\n".join(json.dumps({"id": r["id"], "text": f"Groq: {r['text']}"}) for r in rows)
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": lines}}]},
        )

    jm = make_jm(
        credential_store=store,
        transport=httpx.MockTransport(handler),
        keepalive_interval=0.05,
    )
    scan = await jm.register_scan(project_path=game_root, provider="gemini")
    snap = await jm.start_job(
        scan_id=scan.scan_id,
        mode="hybrid",
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        profile_yaml=GameStyleProfile(genre_and_tone="Fantasi").to_yaml(),
        fallback_chain=[FallbackProviderEntry(provider="groq", model_id="openai/gpt-oss-20b")],
    )
    job = jm._get_job(snap.job_id)
    assert job.task is not None
    await asyncio.wait_for(job.task, timeout=10.0)

    final = jm.get_snapshot(snap.job_id)
    assert final.status == "completed"
    assert final.provider == "groq"
    assert final.completed_units == final.total_units
    assert final.quarantined_units == 0
    assert final.fallback_chain_remaining == 0


@pytest.mark.anyio
async def test_wave_c_scroll_credits_skipped_in_cost_profiler_and_hybrid_export(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_jm: Callable[..., JobManager],
) -> None:
    import openpyxl

    from lokarpg.core.builder import resolve_cached_translations
    from lokarpg.core.models import TextUnit, TranslationItem
    from lokarpg.engines.rm_json.inspector import inspect_project
    from lokarpg.engines.rm_json.parser import extract_project
    from lokarpg.translators.ai_client import estimate_translation_cost

    monkeypatch.setitem(DEFAULT_RATE_LIMITS_BY_PROVIDER, "gemini", (60000, None))
    game_root = _build_synthetic_mv_game(
        tmp_path / "scroll_credit_game",
        num_events=1,
        choices_per_event=0,
        dialogues_per_event=1,
    )
    map_path = game_root / "www" / "data" / "Map001.json"
    map_data = json.loads(map_path.read_text(encoding="utf-8"))
    map_data["events"].append(
        {
            "id": 2,
            "name": "EV002",
            "pages": [
                {
                    "list": [
                        {"code": 105, "indent": 0, "parameters": [2, False]},
                        {
                            "code": 405,
                            "indent": 0,
                            "parameters": ["Galv, Yanfly, Himeworks, Waynee95, Mjshi, Mr. Trivel,"],
                        },
                        {"code": 405, "indent": 0, "parameters": [""]},
                        {
                            "code": 405,
                            "indent": 0,
                            "parameters": [r"\C[0]Limezu, VectorPixelStar"],
                        },
                        {"code": 405, "indent": 0, "parameters": [""]},
                        {"code": 405, "indent": 0, "parameters": ["Limezu, VectorPixelStar"]},
                        {"code": 0, "indent": 0, "parameters": []},
                    ]
                }
            ],
        }
    )
    map_path.write_text(json.dumps(map_data), encoding="utf-8")

    # Cost estimator & profiler must pass bucket=item.bucket so SCROLL credits are skipped.
    scroll_items = [
        TranslationItem(
            unit_id="sc1",
            source_text="Galv, Yanfly, Himeworks,",
            bucket="SCROLL",
        ),
        TranslationItem(
            unit_id="sc2",
            source_text=r"\C[0]Limezu, VectorPixelStar",
            bucket="SCROLL",
        ),
        TranslationItem(
            unit_id="dlg1",
            source_text="Hello there, friend.",
            bucket="DIALOGUE",
        ),
    ]
    for est_mode in ("hybrid", "free", "ai"):
        est = estimate_translation_cost(
            scroll_items,
            provider="gemini",
            model_id="gemini-3.5-flash-lite",
            mode=est_mode,
        )
        assert est.skipped_units == 2, est_mode
        assert est.free_units + est.ai_units == 1, est_mode

    from lokarpg.translators.profiler import build_profiler_sample

    prof = inspect_project(game_root)
    prs = extract_project(prof)
    scroll_only_parsed = prs.model_copy(
        update={
            "units": tuple(
                TextUnit(
                    unit_id=u.unit_id,
                    file_name=u.file_name,
                    bucket="SCROLL",
                    source_text="Galv, Yanfly, Himeworks,",
                    speaker="NARRATOR",
                    location=u.location,
                )
                for u in prs.units
                if u.bucket == "DIALOGUE"
            )
        }
    )
    assert build_profiler_sample(scroll_only_parsed) == []

    store = _make_gemini_cred_store()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host in {"clients5.google.com", "translate.googleapis.com"}:
            queries = parse_qs(request.content.decode("utf-8"))["q"]
            return httpx.Response(200, json=[f"Gratis: {q}" for q in queries])
        body = json.loads(request.content.decode("utf-8"))
        return _gemini_translation_response(body)

    jm = make_jm(
        credential_store=store,
        transport=httpx.MockTransport(handler),
        keepalive_interval=0.05,
    )
    scan = await jm.register_scan(project_path=game_root, provider="gemini")
    snap = await jm.start_job(
        scan_id=scan.scan_id,
        mode="hybrid",
        provider="gemini",
        profile_yaml=GameStyleProfile(genre_and_tone="Fantasi").to_yaml(),
    )
    job = jm._get_job(snap.job_id)
    assert job.task is not None
    await asyncio.wait_for(job.task, timeout=10.0)

    done = jm.get_snapshot(snap.job_id)
    assert done.status == "completed"
    assert done.skipped_units == 3

    with TranslationCache(job.workspace.db_path) as cache:
        prog_map = cache.get_unit_progress_map(snap.job_id)
        scroll_prog = [rec for uid, rec in prog_map.items() if ":105:" in uid or ":405:" in uid]
        assert scroll_prog
        assert all(rec.status == "skipped" for rec in scroll_prog)
        resolved, quarantined = resolve_cached_translations(
            job.workspace.parsed, cache, job_id=snap.job_id
        )
        assert not quarantined
        for rec in scroll_prog:
            assert rec.unit_id in resolved

    xlsx_path = job.artifact_paths["xlsx"]
    wb = openpyxl.load_workbook(xlsx_path, read_only=True)
    try:
        ws = wb["Review"]
        headers = [cell.value for cell in next(ws.iter_rows(min_row=1, max_row=1))]
        status_idx = headers.index("status")
        dst_idx = headers.index("translation_id")
        bucket_idx = headers.index("bucket")
        scroll_rows = [
            row for row in ws.iter_rows(min_row=2, values_only=True) if row[bucket_idx] == "SCROLL"
        ]
        assert scroll_rows
        for row in scroll_rows:
            assert row[status_idx] in ("translated", "flagged")
            assert row[dst_idx]
    finally:
        wb.close()


def test_w5c_cost_estimator_passes_source_lang_to_batch_sizing() -> None:
    """JP Gemini cost estimation must use JP batch size (50), not default EN (35)."""
    from lokarpg.translators.ai_client import estimate_translation_cost

    # 100 JP items: 50/batch -> 1 + 2 = 3 requests; 35/batch -> 1 + 3 = 4 requests.
    est = estimate_translation_cost(
        ["勇者よ、行け。"] * 100,
        provider="gemini",
        model_id="gemini-2.5-flash",
        source_lang="ja",
    )
    assert est.estimated_requests == 3
