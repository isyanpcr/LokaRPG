"""Wave G1b TDD tests: 1a micro-fixes, MEM-1/2/6, and STK-1..6/8/9."""

from __future__ import annotations

import asyncio
import shutil
import signal
import socket
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from pydantic import SecretStr

from lokarpg import _paths
from lokarpg.cli import _run_translate_async
from lokarpg.core.cache import AsyncCacheWriter, TranslationCache
from lokarpg.core.models import (
    GameStyleProfile,
    TranslationItem,
    UnitProgressRecord,
)
from lokarpg.engines.rm_json.inspector import inspect_project
from lokarpg.engines.rm_json.parser import extract_project
from lokarpg.translators._http import PinnedDNSTransport, read_capped_response
from lokarpg.translators.ai_client import AIClient, AIProviderConfig
from lokarpg.translators.ai_translator import AITranslator, _PreparedItem
from lokarpg.translators.base import (
    AsyncRateLimiter,
    TokenBucketPacer,
)
from lokarpg.translators.free_google import FreeGoogleTranslator
from lokarpg.translators.profiler import GameStyleProfiler
from lokarpg.web.job_manager import (
    JobManager,
    _HybridBatchSync,
    _JobProgressState,
    _ManagedJob,
    _WorkspaceEntry,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_ROOT = REPO_ROOT / "tests" / "fixtures" / "sample_mv_game"


def _make_mv_project(dst_root: Path) -> Path:
    src_data = FIXTURE_ROOT / "www" / "data"
    dst_www = dst_root / "www"
    (dst_www / "data").mkdir(parents=True, exist_ok=True)
    (dst_www / "js" / "plugins").mkdir(parents=True, exist_ok=True)
    (dst_www / "fonts").mkdir(parents=True, exist_ok=True)
    for src_file in src_data.glob("*.json"):
        (dst_www / "data" / src_file.name).write_bytes(src_file.read_bytes())
    for rel in (Path("js") / "plugins.js", Path("fonts") / "gamefont.css"):
        src_p = FIXTURE_ROOT / "www" / rel
        if src_p.is_file():
            (dst_www / rel).write_bytes(src_p.read_bytes())
    return dst_root


def test_g1a_microfix_windows_reserved_names_includes_conin_conout() -> None:
    assert "CONIN$" in _paths.WINDOWS_RESERVED_NAMES
    assert "CONOUT$" in _paths.WINDOWS_RESERVED_NAMES
    assert _paths.build_patch_zip_filename("CONIN$", None) == "lokarpg_patch_id.zip"
    assert _paths.build_patch_zip_filename("CONOUT$", None) == "lokarpg_patch_id.zip"


@pytest.mark.node
def test_g1a_microfix_app_js_cd_fallthrough_and_dot_segments() -> None:
    node_bin = shutil.which("node")
    assert node_bin is not None
    app_js = REPO_ROOT / "src" / "lokarpg" / "web" / "static" / "app.js"
    probe = r"""
const fs = require("fs");
const assert = require("assert");
const code = fs.readFileSync(process.argv[1], "utf8");
function makeEl(tag = "div", id = "") {
  const classes = new Set();
  const el = {
    tagName: String(tag).toUpperCase(),
    id, value: "", textContent: "", innerHTML: "", title: "",
    href: "", download: "", disabled: false, checked: false,
    dataset: {}, children: [], options: [], style: {},
    classList: {
      add: (...c) => c.forEach((x) => classes.add(x)),
      remove: (...c) => c.forEach((x) => classes.delete(x)),
      contains: (c) => classes.has(c),
      toggle: (c, f) => {
        if (f === undefined) {
          if (classes.has(c)) classes.delete(c); else classes.add(c);
        } else if (f) classes.add(c); else classes.delete(c);
      },
    },
    addEventListener: () => {}, removeEventListener: () => {},
    setAttribute: () => {}, getAttribute: () => null, removeAttribute: () => {},
    appendChild: (c) => { el.children.push(c); return c; },
    remove: () => {}, click: () => {}, focus: () => {},
    querySelector: () => null, querySelectorAll: () => [],
    closest: () => null, replaceChildren: () => { el.children = []; },
    contains: () => false,
  };
  return el;
}
const byIdMap = new Map();
const doc = {
  body: makeEl("body"), documentElement: makeEl("html"),
  hidden: false, activeElement: null,
  getElementById: (id) => {
    if (!byIdMap.has(id)) byIdMap.set(id, makeEl("div", id));
    return byIdMap.get(id);
  },
  querySelector: () => null, querySelectorAll: () => [],
  createElement: (tag) => makeEl(tag),
  createTextNode: (t) => ({ textContent: t }),
  addEventListener: (ev, fn) => { if (ev === "DOMContentLoaded") doc._onReady = fn; },
};
const win = {
  location: { origin: "http://127.0.0.1:18470", pathname: "/", search: "", hash: "" },
  sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  matchMedia: () => ({ matches: false, addEventListener: () => {}, removeEventListener: () => {} }),
  addEventListener: () => {}, removeEventListener: () => {},
  fetch: async () => ({ ok: true, json: async () => ({}), headers: { get: () => null } }),
  URL: { createObjectURL: () => "blob:test", revokeObjectURL: () => {} },
  setTimeout: () => 1, clearTimeout: () => {},
  setInterval: () => 1, clearInterval: () => {},
  requestAnimationFrame: (fn) => fn(), navigator: {},
};
const fn = new Function(
  "window", "document", "location", "navigator", "fetch", "URL",
  "sessionStorage", "localStorage", "AbortController", "FormData", "Blob",
  "BroadcastChannel",
  "setTimeout", "clearTimeout", "setInterval", "clearInterval", "requestAnimationFrame",
  "console", "globalThis",
  code
);
globalThis.window = win;
fn(
  win, doc, win.location, win.navigator, win.fetch, win.URL,
  win.sessionStorage, win.localStorage,
  class AbortController { constructor() { this.signal = {}; } abort() {} },
  class FormData { append() {} }, class Blob {}, undefined,
  win.setTimeout, win.clearTimeout, win.setInterval, win.clearInterval, win.requestAnimationFrame,
  console, globalThis
);
if (doc._onReady) doc._onReady();
const parse = win.__LOKARPG_EDITOR_BRIDGE__.parseContentDispositionFilename;
assert.strictEqual(
  parse("attachment; filename=\"safe_patch_id.zip\"; filename*=UTF-8''%E0%A4%A", "fallback.zip"),
  "safe_patch_id.zip"
);
assert.strictEqual(parse('attachment; filename=".."', "fallback.zip"), "fallback.zip");
assert.strictEqual(parse('attachment; filename="."', "fallback.zip"), "fallback.zip");
assert.strictEqual(parse('attachment; filename="../.."', "fallback.zip"), "fallback.zip");
"""
    proc = subprocess.run(
        [node_bin, "-e", probe, str(app_js)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


@pytest.mark.anyio
async def test_mem1_pinned_dns_holds_refcount_until_stream_aclose() -> None:
    closed = False

    class _SlowBody(httpx.AsyncByteStream):
        def __init__(self) -> None:
            self.closed = False

        async def __aiter__(self):
            yield b"hello"
            await asyncio.sleep(0.05)
            yield b"world"

        async def aclose(self) -> None:
            self.closed = True

    class _Inner(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=_SlowBody(), request=request)

        async def aclose(self) -> None:
            nonlocal closed
            closed = True

    async def _resolver(_host: str, port: int) -> list[tuple[Any, ...]]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    tr = PinnedDNSTransport(
        max_pool_entries=1,
        transport_factory=_Inner,
        resolver=_resolver,
    )
    req = httpx.Request("GET", "https://stream.example.test/data")
    resp = await tr.handle_async_request(req)
    assert len(tr._pool) == 1
    entry = next(iter(tr._pool.values()))
    # Refcount must stay >= 1 while response body stream is still open.
    assert entry.refcount == 1
    await tr.close_shared()
    assert not closed
    await resp.aclose()
    assert entry.refcount == 0
    assert closed
    # Double close must be idempotent (never underflow refcount).
    await resp.aclose()
    assert entry.refcount == 0


@pytest.mark.anyio
async def test_stk4_dns_timeout_and_read_capped_response_deadline() -> None:
    async def _hanging_resolver(_host: str, _port: int) -> list[tuple[Any, ...]]:
        await asyncio.sleep(5.0)
        return []

    tr = PinnedDNSTransport(resolver=_hanging_resolver, dns_timeout=0.05)
    with pytest.raises(httpx.ConnectTimeout):
        await tr.handle_async_request(httpx.Request("GET", "https://hang.example.test/"))

    class _DripStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(20):
                yield b"a"
                await asyncio.sleep(0.05)

    class _DripTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=_DripStream(), request=request)

    async with httpx.AsyncClient(
        transport=_DripTransport(),
        timeout=httpx.Timeout(0.08),
    ) as client:
        with pytest.raises((httpx.ReadTimeout, httpx.TimeoutException)):
            await read_capped_response(
                client,
                "GET",
                "https://drip.example.test/",
                max_bytes=1024,
            )


@pytest.mark.anyio
async def test_mem2_prepare_sync_cancel_closes_opened_cache(tmp_path: Path) -> None:
    game_dir = _make_mv_project(tmp_path / "mem2_game")
    jm = JobManager()
    summary = await jm.register_scan(project_path=game_dir)
    opened: list[TranslationCache] = []
    cancelled_jobs: list[_ManagedJob] = []
    orig_open = jm._open_workspace_cache

    def _spy_open(ws: _WorkspaceEntry) -> TranslationCache:
        c = orig_open(ws)
        opened.append(c)
        with jm._lifecycle_lock:
            target_job = next(
                (j for j in jm._jobs.values() if j.workspace is ws),
                None,
            )
        assert target_job is not None
        target_job.cancel_flag.set()
        target_job.cancel_event.set()
        cancelled_jobs.append(target_job)
        return c

    with patch.object(jm, "_open_workspace_cache", side_effect=_spy_open):
        job_snap = await jm.start_job(scan_id=summary.scan_id, mode="free")
        job = jm._get_job(job_snap.job_id)
        if job.task is not None:
            await job.task

    assert len(opened) == 1
    assert cancelled_jobs == [job]
    assert opened[0]._closed is True
    await jm.shutdown()


def test_mem6_build_artifacts_cleans_unregistered_revision_files_on_error(tmp_path: Path) -> None:
    game_dir = _make_mv_project(tmp_path / "mem6_game")
    profile = inspect_project(game_dir)
    parsed = extract_project(profile)
    work_dir = game_dir / ".lokarpg"
    work_dir.mkdir(parents=True, exist_ok=True)
    ws = _WorkspaceEntry(
        scan_id="scan-m6",
        project_root=game_dir,
        profile=profile,
        parsed=parsed,
        items=(),
        work_dir=work_dir,
        db_path=work_dir / "cache.db",
        style_profile_path=work_dir / "style_profile.yaml",
    )
    from lokarpg.core.models import JobSnapshot

    job = _ManagedJob(
        workspace=ws,
        snapshot=JobSnapshot(
            job_id="job-m6",
            scan_id="scan-m6",
            mode="free",
            provider="google_free",
            model_id="clients5+gtx",
            status="running",
            total_units=0,
        ),
        mode="free",
        provider="gemini",
        model_id="clients5+gtx",
        register=None,
        base_url=None,
        style_profile=None,
        artifact_dir=work_dir / "exports",
    )
    jm = JobManager()

    def _boom_xlsx(*_a: Any, **_kw: Any) -> None:
        raise RuntimeError("disk full")

    with (
        patch("lokarpg.web.job_manager.export_review_xlsx", side_effect=_boom_xlsx),
        pytest.raises(RuntimeError, match="disk full"),
    ):
        jm._build_artifacts_sync(job, ignore_cancel=True)

    assert not list(job.artifact_dir.glob("*.r1.*"))

    with (
        patch("lokarpg.web.job_manager.export_review_xlsx", side_effect=_boom_xlsx),
        pytest.raises(RuntimeError, match="disk full"),
    ):
        jm._build_collapsed_xlsx_sync(job, ignore_cancel=True)

    assert not list(job.artifact_dir.glob("*.r1.*"))


@pytest.mark.anyio
@pytest.mark.real_pacing
async def test_stk1_cancel_event_in_rate_limiter_free_google_and_profiler() -> None:
    # 1. AsyncRateLimiter interrupts sleep immediately on cancel_event.
    cancel = asyncio.Event()
    limiter = AsyncRateLimiter(
        max_concurrency=1,
        min_delay=5.0,
        max_delay=5.0,
        cancel_event=cancel,
    )
    async with limiter:
        pass

    async def _set_soon() -> None:
        await asyncio.sleep(0.03)
        cancel.set()

    setter = asyncio.create_task(_set_soon())
    start = time.monotonic()
    with pytest.raises(asyncio.CancelledError):
        async with limiter:
            pass
    await setter
    assert (time.monotonic() - start) < 2.5

    # 2. FreeGoogleTranslator aborts backoff sleep cooperatively on cancel_event.
    fg_cancel = asyncio.Event()

    def _rl_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "10"})

    async def _fg_sleep(_d: float) -> None:
        await asyncio.sleep(5.0)

    fg_tr = FreeGoogleTranslator(
        transport=httpx.MockTransport(_rl_handler),
        max_rate_limit_retries=2,
        sleep_fn=_fg_sleep,
        cancel_event=fg_cancel,
    )
    item = TranslationItem(
        unit_id="u1", file_name="Map001.json", bucket="DIALOGUE", source_text="Hello"
    )

    async def _cancel_fg() -> None:
        await asyncio.sleep(0.03)
        fg_cancel.set()

    fg_setter = asyncio.create_task(_cancel_fg())
    fg_start = time.monotonic()
    try:
        with pytest.raises(asyncio.CancelledError):
            await fg_tr.translate_batch([item])
    finally:
        await fg_setter
        await fg_tr.aclose()
    assert (time.monotonic() - fg_start) < 2.5

    # 3. GameStyleProfiler respects cancel_event before making upstream call.
    prof_cancel = asyncio.Event()
    prof_cancel.set()
    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        base_url="https://api.example.com/v1",
        api_key=SecretStr("sk-g1b-prof"),
    )
    calls = 0

    def _should_not_call(_req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={})

    prof = GameStyleProfiler(
        cfg,
        transport=httpx.MockTransport(_should_not_call),
        cancel_event=prof_cancel,
    )
    dummy_parsed = extract_project(inspect_project(FIXTURE_ROOT))
    with pytest.raises(asyncio.CancelledError):
        await prof.profile_project(dummy_parsed)
    assert calls == 0


@pytest.mark.anyio
async def test_stk2_ai_client_passes_cancel_event_to_token_bucket_subclass() -> None:
    seen_cancel: list[asyncio.Event | None] = []

    class _SubPacer(TokenBucketPacer):
        async def acquire(
            self,
            estimated_tokens: int = 0,
            *,
            cancel_event: asyncio.Event | None = None,
        ) -> float:
            seen_cancel.append(cancel_event)
            return await super().acquire(estimated_tokens, cancel_event=cancel_event)

    cancel = asyncio.Event()
    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        base_url="https://api.example.com/v1",
        api_key=SecretStr("sk-g1b-stk2"),
    )
    handler = httpx.MockTransport(
        lambda _req: httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": "OK"}}]},
        )
    )
    async with AIClient(
        cfg, transport=handler, pacer=_SubPacer(rpm=60.0), cancel_event=cancel
    ) as c:
        await c.complete(system_prompt="s", user_prompt="u", stage="translator")

    assert seen_cancel == [cancel]


@pytest.mark.anyio
async def test_stk3_split_depth_and_budget_bound_free_google_and_ai_translator() -> None:
    # FreeGoogleTranslator stops bisecting when depth limit is hit.
    fg_calls = 0

    async def _always_bisect(_chunk: Any, **_kw: Any) -> list[str]:
        nonlocal fg_calls
        fg_calls += 1
        from lokarpg.translators.free_google import _NeedsBisectionError

        raise _NeedsBisectionError()

    async def _noop_fallback(chunk: Any, **_kw: Any) -> list[str | None]:
        return [None] * len(chunk)

    fg_tr = FreeGoogleTranslator()
    try:
        with (
            patch.object(fg_tr, "_post_clients5", side_effect=_always_bisect),
            patch.object(fg_tr, "_fallback_chunk_to_gtx", side_effect=_noop_fallback),
        ):
            out = await fg_tr._translate_chunk(
                [f"line {i}" for i in range(64)],
                fmt="html",
                stats={},
                _split_depth=8,
            )
        assert out == [None] * 64
        assert fg_calls == 1
    finally:
        await fg_tr.aclose()

    # AITranslator stops bisecting on truncated once _split_depth reaches cap.
    ai_calls = 0
    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        base_url="https://api.example.com/v1",
        api_key=SecretStr("sk-g1b-stk3"),
    )

    def _trunc_handler(_req: httpx.Request) -> httpx.Response:
        nonlocal ai_calls
        ai_calls += 1
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "length", "message": {"content": "partial"}}]},
        )

    from lokarpg.core.shield import normalize_for_translation

    items = [
        _PreparedItem(
            index=i,
            item=TranslationItem(
                unit_id=f"u{i}", file_name="Map001.json", bucket="DIALOGUE", source_text=f"Hi {i}"
            ),
            state=normalize_for_translation(f"Hi {i}", bucket="DIALOGUE"),
        )
        for i in range(4)
    ]
    results: dict[str, Any] = {}
    refused: dict[str, Any] = {}
    async with AITranslator(
        cfg,
        transport=httpx.MockTransport(_trunc_handler),
        style_profile=GameStyleProfile(genre_and_tone="Netral"),
        use_short_phrases=False,
    ) as ai_tr:
        await ai_tr._execute_subbatch(
            items,
            fmt="jsonl",
            prev_context=(),
            next_context=(),
            writer=None,
            results_by_unit=results,
            refused_by_unit=refused,
            stats={},
            _split_depth=8,
        )
    assert ai_calls == 1
    assert len(results) == 4
    assert all(r.quarantined for r in results.values())


@pytest.mark.anyio
async def test_stk5_async_cache_writer_close_times_out_stuck_task(tmp_path: Path) -> None:
    db = tmp_path / "stk5.db"
    with TranslationCache(db) as cache:
        writer = AsyncCacheWriter(cache)
        stuck = asyncio.create_task(asyncio.sleep(10.0))
        writer._task = stuck
        start = time.monotonic()
        await writer.close(timeout=0.05)
        assert (time.monotonic() - start) < 3.0
        assert writer._task is None
        assert stuck.cancelled() or stuck.done()


@pytest.mark.anyio
async def test_stk6_cli_translate_installs_and_restores_sigint_handler(tmp_path: Path) -> None:
    game_dir = _make_mv_project(tmp_path / "stk6_game")
    orig_handler = signal.getsignal(signal.SIGINT)
    seen_handlers: list[Any] = []

    async def _fake_impl(
        args: Any,
        *,
        transport: Any = None,
        cancel_event: asyncio.Event | None = None,
    ) -> int:
        seen_handlers.append((signal.getsignal(signal.SIGINT), cancel_event))
        return 0

    args = SimpleNamespace(game_dir=str(game_dir), mode="free")
    with patch("lokarpg.cli._run_translate_async_impl", side_effect=_fake_impl):
        rc = await _run_translate_async(args)  # type: ignore[arg-type]

    assert rc == 0
    assert len(seen_handlers) == 1
    installed, ev = seen_handlers[0]
    assert isinstance(ev, asyncio.Event)
    if threading.current_thread() is threading.main_thread():
        assert installed is not orig_handler
    assert signal.getsignal(signal.SIGINT) is orig_handler


def test_stk8_request_shutdown_handles_closed_loop() -> None:
    closed_loop = asyncio.new_event_loop()
    closed_loop.close()
    jm = JobManager()
    jm._loop = closed_loop
    dummy_ev = asyncio.Event()
    job = SimpleNamespace(
        cancel_flag=threading.Event(),
        cancel_event=dummy_ev,
        pause_event=asyncio.Event(),
        loop=closed_loop,
        chrome_bridge=None,
        subscribers=set(),
    )
    jm._jobs["j1"] = job  # type: ignore[assignment]
    jm.request_shutdown()
    assert job.cancel_flag.is_set()
    assert job.cancel_event.is_set()
    assert job.pause_event.is_set()


@pytest.mark.anyio
async def test_stk9_commit_hybrid_chunk_releases_progress_lock_during_db_await(
    tmp_path: Path,
) -> None:
    game_dir = _make_mv_project(tmp_path / "stk9_game")
    profile = inspect_project(game_dir)
    parsed = extract_project(profile)
    work_dir = game_dir / ".lokarpg"
    work_dir.mkdir(parents=True, exist_ok=True)
    ws = _WorkspaceEntry(
        scan_id="s9",
        project_root=game_dir,
        profile=profile,
        parsed=parsed,
        items=(),
        work_dir=work_dir,
        db_path=work_dir / "cache.db",
        style_profile_path=work_dir / "style_profile.yaml",
    )
    from lokarpg.core.models import JobSnapshot, TranslatedItemResult

    job = _ManagedJob(
        workspace=ws,
        snapshot=JobSnapshot(
            job_id="j9",
            scan_id="s9",
            mode="hybrid",
            provider="gemini",
            model_id="m",
            status="running",
            total_units=1,
        ),
        mode="hybrid",
        provider="gemini",
        model_id="m",
        register=None,
        base_url=None,
        style_profile=None,
        artifact_dir=work_dir / "exports",
    )
    jm = JobManager()
    sync = _HybridBatchSync(progress_lock=asyncio.Lock(), stop_event=asyncio.Event())
    item = TranslationItem(
        unit_id="u1", file_name="Map001.json", bucket="DIALOGUE", source_text="Hello"
    )
    state = _JobProgressState(pending_units=[item])
    lock_was_held: list[bool] = []

    with TranslationCache(work_dir / "cache.db") as cache:
        cache.create_job("j9", game_dir, "hybrid", "gemini", "m", total_units=1)
        cache.register_job_units(
            "j9",
            [
                UnitProgressRecord(
                    job_id="j9",
                    unit_id="u1",
                    file_name="Map001.json",
                    cache_key="k1",
                    status="pending",
                )
            ],
        )

        orig_mark = cache.mark_unit_progress

        def _spy_mark(updates: Any) -> None:
            lock_was_held.append(sync.progress_lock.locked())
            orig_mark(updates)

        with patch.object(cache, "mark_unit_progress", side_effect=_spy_mark):
            await jm._commit_hybrid_chunk(
                job,
                cache,
                state,
                sync,
                [item],
                {
                    "u1": TranslatedItemResult(
                        unit_id="u1",
                        source_text="Hello",
                        translated_text="Halo",
                        origin="draft_mt",
                    )
                },
                {"u1": "k1"},
                d_cache_hits=0,
                d_retries=0,
                is_free=True,
            )

    assert lock_was_held == [False]
    assert state.completed == 1
    assert state.translated == 1
    assert state.pending_units == []

    # Verify failed DB commit does not drift counters.
    state2 = _JobProgressState(pending_units=[item])
    with (
        TranslationCache(work_dir / "cache.db") as cache2,
        patch.object(cache2, "mark_unit_progress", side_effect=RuntimeError("db fail")),
        pytest.raises(RuntimeError, match="db fail"),
    ):
        await jm._commit_hybrid_chunk(
            job,
            cache2,
            state2,
            sync,
            [item],
            {
                "u1": TranslatedItemResult(
                    unit_id="u1",
                    source_text="Hello",
                    translated_text="Halo",
                    origin="draft_mt",
                )
            },
            {"u1": "k1"},
            d_cache_hits=1,
            d_retries=2,
            is_free=True,
        )
    assert state2.completed == 0
    assert state2.translated == 0
    assert state2.cache_hits == 0
    assert state2.retries == 0
    assert len(state2.pending_units) == 1
