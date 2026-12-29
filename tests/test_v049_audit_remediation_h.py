"""Gelombang 6H TDD remediation tests (v0.4.9 cross-audit Codex + Antigravity)."""

from __future__ import annotations

import asyncio
import gc
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from conftest import require_node

# ── Task 1: AsyncCacheWriter Exception Retrieval & Pre-Start Drain Cleanup ───


def test_h_cache_close_retrieves_and_reraises_pre_close_writer_loop_exception(
    tmp_path: Path,
) -> None:
    from lokarpg.core.cache import AsyncCacheWriter, TranslationCache

    with TranslationCache(tmp_path / "pre_close_crash.db") as cache:
        cache.create_job(
            "j-crash", tmp_path, "ai", "openai", "gpt-4o-mini", {}, status="queued", total_units=1
        )
        unretrieved: list[dict[str, object]] = []

        async def _run() -> None:
            loop = asyncio.get_running_loop()
            prev_handler = loop.get_exception_handler()
            loop.set_exception_handler(lambda _lp, ctx: unretrieved.append(dict(ctx)))
            try:
                w = AsyncCacheWriter(cache, max_batch_size=1, close_timeout=1.0)

                async def _boom() -> None:
                    raise RuntimeError("writer-loop-boom")

                w._writer_loop = _boom  # type: ignore[method-assign]
                await w.__aenter__()
                for _ in range(5):
                    await asyncio.sleep(0)
                    if w._task is not None and w._task.done():
                        break
                assert w._task is not None
                assert w._task.done() and not w._task.cancelled()

                fut: asyncio.Future[object] = loop.create_future()
                w._queue.put_nowait(("update_job_status", ("j-crash", "completed"), False, fut))

                with pytest.raises(RuntimeError, match="writer-loop-boom"):
                    await w.close()

                assert w._close_state == "closed"
                assert w._task is None
                assert fut.done() and not fut.cancelled()
                gc.collect()
                await asyncio.sleep(0)
            finally:
                loop.set_exception_handler(prev_handler)

        asyncio.run(_run())
        assert not unretrieved, f"Leaked asyncio task exception: {unretrieved!r}"
        job = cache.get_job("j-crash")
        assert job is not None
        assert job.status == "completed"


def test_h_cache_close_pre_cancelled_writer_task_drains_without_raising(
    tmp_path: Path,
) -> None:
    from lokarpg.core.cache import AsyncCacheWriter, TranslationCache

    with TranslationCache(tmp_path / "pre_cancel.db") as cache:
        cache.create_job(
            "j-precancel",
            tmp_path,
            "ai",
            "openai",
            "gpt-4o-mini",
            {},
            status="queued",
            total_units=1,
        )

        async def _run() -> None:
            loop = asyncio.get_running_loop()
            w = AsyncCacheWriter(cache, max_batch_size=1, close_timeout=1.0)
            await w.__aenter__()
            assert w._task is not None
            fut: asyncio.Future[object] = loop.create_future()
            w._queue.put_nowait(("update_job_status", ("j-precancel", "completed"), False, fut))
            w._task.cancel()
            await asyncio.gather(w._task, return_exceptions=True)
            assert w._task.done() and w._task.cancelled()

            await w.close()
            assert w._close_state == "closed"
            assert w._task is None
            assert fut.done() and not fut.cancelled()

        asyncio.run(_run())
        job = cache.get_job("j-precancel")
        assert job is not None
        assert job.status == "completed"


def test_h_cache_drain_pending_async_pre_start_to_thread_failure_clears_in_flight_done(
    tmp_path: Path,
) -> None:
    from lokarpg.core.cache import AsyncCacheWriter, TranslationCache

    with TranslationCache(tmp_path / "drain_prestart_err.db") as cache:
        cache.create_job(
            "j-prestart",
            tmp_path,
            "ai",
            "openai",
            "gpt-4o-mini",
            {},
            status="queued",
            total_units=1,
        )

        async def _run() -> None:
            loop = asyncio.get_running_loop()
            dead = ThreadPoolExecutor(max_workers=1)
            dead.shutdown(wait=True)
            loop.set_default_executor(dead)

            w = AsyncCacheWriter(cache, max_batch_size=1, close_timeout=0.2)
            fut: asyncio.Future[object] = loop.create_future()
            w._queue.put_nowait(("update_job_status", ("j-prestart", "running"), False, fut))

            with pytest.raises(RuntimeError):
                await w.close()

            assert fut.done() and isinstance(fut.exception(), RuntimeError)
            assert w._in_flight_done is None
            t0 = time.perf_counter()
            assert w._wait_in_flight_executor() is True
            assert time.perf_counter() - t0 < 0.05

        asyncio.run(_run())
        job = cache.get_job("j-prestart")
        assert job is not None
        assert job.status == "queued"


# ── Task 2: JS Spread, Backward Comment Skipper & Template 4096 Dead Frames ──


def test_h_js_spread_operator_before_regex_prefix_keyword() -> None:
    from lokarpg.core.shield import (
        _is_regex_slash_start,
        extract_executable_syntax_tokens,
        tokenize_mv_escapes,
    )
    from lokarpg.engines.rm_json.inspector import _can_start_js_regex, _find_plugins_array_start
    from lokarpg.engines.rm_json.logic_scanner import extract_js_string_literals
    from lokarpg.engines.rm_json.parser import parse_mpp_choice_affixes

    spread_sample = "[...typeof /a/g]"
    slash_idx = spread_sample.index("/a/g")
    assert _is_regex_slash_start(spread_sample, 0, slash_idx) is True
    assert _can_start_js_regex(spread_sample, slash_idx) is True

    spread_comment = "[.../*c*/typeof /a/g]"
    sc_idx = spread_comment.index("/a/g")
    assert _is_regex_slash_start(spread_comment, 0, sc_idx) is True
    assert _can_start_js_regex(spread_comment, sc_idx) is True

    tpl = "${[...typeof /a}/g]}"
    assert [(t.kind, t.raw) for t in tokenize_mv_escapes(tpl)] == [("ESCAPE_CORE", tpl)]

    prefix, core, suffix, has_affix = parse_mpp_choice_affixes("if([...typeof /)/g].length)Choice")
    assert prefix == "if([...typeof /)/g].length)"
    assert core == "Choice"
    assert suffix == ""
    assert has_affix is True

    assert extract_js_string_literals('const x = [...typeof /a"/g]; const y = "Secret";') == [
        "Secret"
    ]

    plg = r"const x = [...typeof /$plugins = \[1\]/g]; var $plugins = [1];"
    assert _find_plugins_array_start(plg) == plg.rindex("[1]")

    assert extract_executable_syntax_tokens(r"\eval[[...typeof /]/g]] text / 3") == [
        r"\eval[[...typeof /]/g]]"
    ]

    for member_sample in ("obj.typeof / 2", "obj?.in / 2"):
        m_idx = member_sample.rindex("/")
        assert _is_regex_slash_start(member_sample, 0, m_idx) is False, member_sample
        assert _can_start_js_regex(member_sample, m_idx) is False, member_sample


def test_h_js_skip_back_line_comments_across_newline_and_outer_block_comment() -> None:
    from lokarpg.core.shield import _is_regex_slash_start, extract_executable_syntax_tokens
    from lokarpg.engines.rm_json.inspector import _can_start_js_regex
    from lokarpg.engines.rm_json.logic_scanner import extract_js_string_literals

    division_samples = (
        ("obj. // c\nin / 2", None),
        ("obj. // c1\r\n // c2\r\nin / 2", None),
        ("obj./* a /* b */ in / 2", None),
        ("/* 1 */ obj. /* a /* b */ in / 2", None),
        ("const s = '/*'; obj. /* a /* b */ in / 2", None),
        ("// /*\nobj. /* a /* b */ in / 2", None),
        ("obj. /*/ a /* b */ in / 2", None),
        ("/*/*/ obj. /* a /* b */ in / 2", None),
        ("obj. /* multi\n// fake */ // real\nin / 2", None),
        ("const u = 'http://x'\n/a/g", 21),
    )
    for sample, custom_idx in division_samples:
        slash_idx = sample.rindex("/") if custom_idx is None else custom_idx
        assert _is_regex_slash_start(sample, 0, slash_idx) is False, sample
        assert _can_start_js_regex(sample, slash_idx) is False, sample

    regex_samples = (
        "return /* a /* b */ /a/g",
        "return // c\n/a/g",
    )
    for sample in regex_samples:
        slash_idx = sample.index("/a/g")
        assert _is_regex_slash_start(sample, 0, slash_idx) is True, sample
        assert _can_start_js_regex(sample, slash_idx) is True, sample

    assert extract_js_string_literals(
        'const a = obj. // c\nin / 2; const b = "Secret"; const c = y / 3;'
    ) == ["Secret"]
    assert extract_js_string_literals(
        'const a = obj./* a /* b */ in / 2; const b = "Secret"; const c = y / 3;'
    ) == ["Secret"]
    assert extract_executable_syntax_tokens(r"\eval[obj./* a /* b */ in / 2] text / 3") == [
        r"\eval[obj./* a /* b */ in / 2]"
    ]
    assert extract_executable_syntax_tokens("\\eval[obj. // c\nin / 2] text / 3") == [
        r"\eval[obj. // c in / 2]"
    ]


def test_h_js_skip_back_comments_stays_linear_on_pathological_inputs() -> None:
    from lokarpg.core.shield import _is_regex_slash_start
    from lokarpg.engines.rm_json.inspector import _can_start_js_regex

    for label, sample in (
        ("nested_open_block", ("/* " * 5000) + "*/ in / 2"),
        ("many_line_comments", ("// c\n" * 4000) + "in / 2"),
    ):
        slash_idx = sample.rindex("/")
        t0 = time.perf_counter()
        _is_regex_slash_start(sample, 0, slash_idx)
        _can_start_js_regex(sample, slash_idx)
        elapsed = time.perf_counter() - t0
        assert elapsed < 0.15, f"{label} took {elapsed:.3f}s"


def test_h_shield_template_4096_early_return_quote_tpl_regex_stays_linear() -> None:
    from lokarpg.core.shield import tokenize_mv_escapes

    for label, sample in (
        ("quote_bs_9k", ("${" * 2000) + "{}" + '"' + ("\\" * 5000) + '"}'),
        ("tpl_bs_9k", ("${" * 2000) + "{}" + "`" + ("\\" * 5000) + "`}"),
        ("regex_9k", ("${" * 2000) + "{}" + "/" + ("a" * 5000) + "/}"),
    ):
        t0 = time.perf_counter()
        tokenize_mv_escapes(sample)
        elapsed = time.perf_counter() - t0
        assert elapsed < 0.15, f"{label} took {elapsed:.3f}s"

    # Must not false-poison valid inner ${foo} near the 4096 boundary.
    valid_inner = "${{x}" + ("a" * 4088) + "${foo}"
    toks = tokenize_mv_escapes(valid_inner)
    assert any(t.kind == "ESCAPE_CORE" and t.raw == "${foo}" for t in toks)


# ── Task 3: Linear O(n) Clitic Chain Convergence ─────────────────────────────


def test_h_clitic_long_chain_480_pairs_linear_one_pass_postedit_and_ai() -> None:
    from lokarpg.l10n.en_id.postedit import PostEditor
    from lokarpg.translators.ai_translator import _apply_ai_clitic_cleanups

    ed = PostEditor(default_register="santai")
    cases = (
        ("alternating_480", "rumah" + ("-ku-mu" * 480), "rumah" + ("kumu" * 480)),
        ("dup_chain_160", "rumah" + ("-ku-ku-mu-mu-nya-nya" * 160), "rumah" + ("kumunya" * 160)),
    )
    for label, raw, expected in cases:
        t0 = time.perf_counter()
        p1 = ed.postedit(raw, bucket="DIALOGUE")
        elapsed_p = time.perf_counter() - t0
        assert elapsed_p < 0.08, f"PostEditor {label} took {elapsed_p:.3f}s (quadratic)"
        assert p1 == expected
        assert "-" not in p1
        assert ed.postedit(p1, bucket="DIALOGUE") == p1

        t1 = time.perf_counter()
        a1 = _apply_ai_clitic_cleanups(raw, protected_values=(), has_deity_ctx=False)
        elapsed_a = time.perf_counter() - t1
        assert elapsed_a < 0.08, f"AI clitic {label} took {elapsed_a:.3f}s (quadratic)"
        assert a1 == expected
        assert a1 == p1
        assert _apply_ai_clitic_cleanups(a1, protected_values=(), has_deity_ctx=False) == a1


def test_h_clitic_linear_folder_preserves_all_locked_v049_invariants() -> None:
    from lokarpg.l10n.en_id.postedit import PostEditor
    from lokarpg.translators.ai_translator import _apply_ai_clitic_cleanups

    ed = PostEditor(default_register="santai")
    mixed = (
        ("rumah-ku-mu-ku", "rumahkumuku"),
        ("rumah-mu-ku-ku", "rumahmuku"),
        ("rumah-ku-nya-nya", "rumahkunya"),
        ("buku-ku-mu", "bukukumu"),
        ("HP-ku-mu-ku", "HP ku-mu-ku"),
        ("HP-ku-ku", "HP ku"),
        ("NPC-ku-mu-nya", "NPCku-mu-nya"),
        ("NPC-mu-ku-ku", "NPCmu-ku"),
        ("NPC-KU-MU-NYA", "NPCKUMUNYA"),
        ("Tuhan-Nya-Nya", "Tuhan-Nya"),
        ("rumah-ku-Nya-Nya", "rumahkunya"),
        ("tanyanyanya", "tanyanya"),
        ("di-HPnyanyanya", "di HP nya"),
        ("HPku-ku", "HP ku"),
        ("di-ku-ku", "di-ku"),
    )
    for raw, expected in mixed:
        p1 = ed.postedit(raw, bucket="DIALOGUE")
        a1 = _apply_ai_clitic_cleanups(raw, protected_values=(), has_deity_ctx=False)
        assert p1 == expected, f"PostEditor {raw!r}: {p1!r} != {expected!r}"
        assert a1 == expected, f"AI {raw!r}: {a1!r} != {expected!r}"
        assert ed.postedit(p1, bucket="DIALOGUE") == p1
        assert _apply_ai_clitic_cleanups(a1, protected_values=(), has_deity_ctx=False) == a1

    assert (
        ed.postedit("HP nya, HP ku, HP mu, HP-mu, di-HP", bucket="DIALOGUE")
        == "HP nya, HP ku, HP mu, HP mu, di HP"
    )
    assert (
        ed.postedit(
            "MP ku, TP mu, TP-mu, EP mu, SP nya, EXP nya, NPC nya, NPC-nya, KTP mu",
            bucket="DIALOGUE",
        )
        == "MPku, TPmu, TPmu, EPmu, SPnya, EXPnya, NPCnya, NPCnya, KTPmu"
    )
    assert (
        ed.postedit(
            "tanyanya Sanyanya bukuku Tuhan-Nya Bab II Bab IV Bab XX",
            bucket="DIALOGUE",
        )
        == "tanyanya Sanyanya bukuku Tuhan-Nya Bab II Bab IV Bab XX"
    )
    assert ed.postedit("Raja-ku", bucket="DIALOGUE", protected_terms=("Raja",)) == "Raja-ku"


# ── Task 4: Mixed-Separator Path Redactor Guard (fwd_rooted n/r/t) ──────────


def test_h_redact_local_paths_mixed_sep_nrt_segments_fully_redacted() -> None:
    from lokarpg.web.job_manager import _redact_local_paths

    cases = (
        (r"Failed C:/Games\Alice\reports\Map.json", "Failed [path-lokal]/Map.json"),
        (r"Failed C:/Users/Alice\temp\Secret\Map001.json", "Failed [path-lokal]/Map001.json"),
        (r"Failed C:/Games\nina\Secret\Map.json", "Failed [path-lokal]/Map.json"),
        (
            r"Failed file:///C:/Users/Alice\new_folder\secret.json",
            "Failed [path-lokal]/secret.json",
        ),
        (
            r"Failed //fileserver/share\temp\Alice\secret.json",
            "Failed [path-lokal]/secret.json",
        ),
        (r"Failed C:/Games\temp\notes\Map.json", "Failed [path-lokal]/Map.json"),
        (r"Failed C:/Games\Alice\notes.json", "Failed [path-lokal]/notes.json"),
        (r"Failed C:/Games\nina/Secret/Map.json", "Failed [path-lokal]/Map.json"),
        (r"Failed C:/My Games\temp\Secret\Map.json", "Failed [path-lokal]/Map.json"),
    )
    for raw, expected in cases:
        assert _redact_local_paths(raw) == expected, raw


def test_h_redact_local_paths_preserves_json_escapes_after_fwd_paths() -> None:
    import json

    from lokarpg.web.job_manager import _redact_local_paths

    for suffix in ("\nretry 1/3", "\tretry 1/3", "\r\nretry 1/3", "\nretry\t1/3"):
        s_uri = json.dumps({"err": f"Cannot read file:///C:/Users/Alice/game/Map001.json{suffix}"})
        exp_uri = json.dumps({"err": f"Cannot read [path-lokal]/Map001.json{suffix}"})
        assert _redact_local_paths(s_uri) == exp_uri, suffix

        s_win = json.dumps({"err": f"Cannot read C:/Users/Alice/game/Map001.json{suffix}"})
        exp_win = json.dumps({"err": f"Cannot read [path-lokal]/Map001.json{suffix}"})
        assert _redact_local_paths(s_win) == exp_win, suffix

    for dir_suffix in ("\r\nretry 1/3", "\nretry\nnext"):
        s_dir = json.dumps({"err": f"Cannot read C:/Users/Alice/game/dir{dir_suffix}"})
        exp_dir = json.dumps({"err": f"Cannot read [path-lokal]/dir{dir_suffix}"})
        assert _redact_local_paths(s_dir) == exp_dir, dir_suffix

    assert (
        _redact_local_paths(r'{"err": "open C:/Users/Alice/game/Map001.json\"}"')
        == r'{"err": "open [path-lokal]/Map001.json\"}"'
    )

    t0 = time.perf_counter()
    _redact_local_paths("C:/a" + ("\\na" * 5000))
    assert time.perf_counter() - t0 < 0.15


# ── Task 5: Web UI 409 Stale Guard, resumeOpSeq & btn-job-cancel Epoch ──────


def _run_web_node_probe_h(body_js: str) -> str:
    import subprocess

    repo_root = Path(__file__).resolve().parents[1]
    editor_path = repo_root / "src" / "lokarpg" / "web" / "static" / "editor.js"
    app_path = repo_root / "src" / "lokarpg" / "web" / "static" / "app.js"

    harness = (
        r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const editorSrc = fs.readFileSync(process.argv[1], "utf8");
const appSrc = fs.readFileSync(process.argv[2], "utf8");

function bootRealWebUi() {
  const elements = new Map();
  const docListeners = {};

  function makeClassList(initial = []) {
    const set = new Set(initial);
    return {
      add: (...xs) => xs.forEach((x) => set.add(x)),
      remove: (...xs) => xs.forEach((x) => set.delete(x)),
      toggle: (x, force) => {
        if (force === undefined) {
          if (set.has(x)) set.delete(x);
          else set.add(x);
        } else if (force) set.add(x);
        else set.delete(x);
      },
      contains: (x) => set.has(x),
    };
  }
  function makeEl(id, tag = "DIV") {
    const attrs = {};
    const listeners = {};
    const el = {
      id,
      tagName: tag,
      type: "",
      value: "",
      checked: false,
      disabled: false,
      textContent: "",
      dataset: {},
      children: [],
      options: [],
      classList: makeClassList(),
      addEventListener: (ev, fn) => { (listeners[ev] ||= []).push(fn); },
      removeEventListener: () => {},
      dispatchEvent: () => true,
      click: async () => {
        for (const fn of (listeners.click || [])) {
          await fn({ preventDefault() {}, stopPropagation() {}, currentTarget: el, target: el });
        }
      },
      setAttribute: (k, v) => { attrs[k] = String(v); },
      getAttribute: (k) => (k in attrs ? attrs[k] : null),
      removeAttribute: (k) => { delete attrs[k]; },
      hasAttribute: (k) => k in attrs,
      appendChild: (c) => { el.children.push(c); return c; },
      append: (...cs) => { el.children.push(...cs); },
      replaceChildren: (...cs) => { el.children = cs; },
      remove: () => {},
      focus: () => {},
      blur: () => {},
      scrollIntoView: () => {},
      getBoundingClientRect: () => ({
        top: 0, left: 0, width: 100, height: 24, bottom: 24, right: 100,
      }),
      querySelector: () => null,
      querySelectorAll: () => [],
      closest: () => null,
    };
    return el;
  }
  function getEl(id) {
    if (!elements.has(id)) elements.set(id, makeEl(id));
    return elements.get(id);
  }
  const document = {
    body: makeEl("body", "BODY"),
    documentElement: makeEl("html", "HTML"),
    visibilityState: "visible",
    hidden: false,
    getElementById: (id) => getEl(id),
    querySelector: () => null,
    querySelectorAll: () => [],
    createElement: (tag) => makeEl("", String(tag || "DIV").toUpperCase()),
    createTextNode: (t) => ({ nodeType: 3, textContent: String(t) }),
    createDocumentFragment: () => makeEl("", "FRAGMENT"),
    addEventListener: (ev, fn) => { (docListeners[ev] ||= []).push(fn); },
    removeEventListener: () => {},
  };
  let fetchImpl = async () => ({
    ok: true,
    status: 200,
    headers: new Map(),
    json: async () => ({}),
    text: async () => "{}",
  });
  class FakeAbortController {
    constructor() { this.signal = { aborted: false }; }
    abort() { this.signal.aborted = true; }
  }
  class FakeBroadcastChannel {
    constructor() {}
    addEventListener() {}
    postMessage() {}
    close() {}
  }
  const storageMap = new Map();
  const storage = {
    getItem: (k) => (storageMap.has(k) ? storageMap.get(k) : null),
    setItem: (k, v) => { storageMap.set(k, String(v)); },
    removeItem: (k) => { storageMap.delete(k); },
  };
  const sandbox = {
    console,
    document,
    setTimeout,
    clearTimeout,
    setInterval: () => 1,
    clearInterval: () => {},
    requestAnimationFrame: (fn) => { fn(0); return 1; },
    cancelAnimationFrame: () => {},
    AbortController: FakeAbortController,
    BroadcastChannel: FakeBroadcastChannel,
    localStorage: storage,
    sessionStorage: storage,
    URLSearchParams,
    encodeURIComponent,
    decodeURIComponent,
    Headers: Map,
    FormData: class {},
    Blob: class {},
    File: class {},
    navigator: {},
    innerHeight: 900,
    URL: { createObjectURL: () => "blob:1", revokeObjectURL: () => {} },
    fetch: (url, opts) => fetchImpl(url, opts),
  };
  sandbox.window = sandbox;
  sandbox.self = sandbox;
  sandbox.location = { origin: "http://127.0.0.1:18470", reload: () => {} };
  sandbox.history = { replaceState: () => {} };
  sandbox.confirm = () => true;
  sandbox.alert = () => {};

  const instApp = appSrc.replace(
    "window.__LOKARPG_EDITOR_BRIDGE__ = {",
    "window.__testHook = { state, applyJobSnapshot, attachJob, " +
      "resyncActiveJobFromServer, startJob, renderScanSummary, executeResume };\n" +
      "      window.__LOKARPG_EDITOR_BRIDGE__ = {"
  );
  vm.runInNewContext(editorSrc, sandbox);
  vm.runInNewContext(instApp, sandbox);
  for (const fn of docListeners.DOMContentLoaded || []) fn();
  return {
    sandbox,
    elements,
    getEl,
    setFetch: (fn) => { fetchImpl = fn; },
  };
}
async function flush() {
  for (let i = 0; i < 20; i++) await Promise.resolve();
}
(async () => {
"""
        + body_js
        + r"""
})().catch((err) => { console.error(err); process.exit(1); });
"""
    )
    node_bin = require_node()
    proc = subprocess.run(
        [node_bin, "-e", harness, str(editor_path), str(app_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return proc.stdout


@pytest.mark.node
def test_h_web_api_fetch_409_stale_resume_does_not_resync_after_new_scan_or_job_switch() -> None:
    out = _run_web_node_probe_h(
        r"""
// Scenario A: stale 409 after renderScanSummary({ preserveJob: false }) must NOT trigger resync.
{
  const h = bootRealWebUi();
  await flush();
  const { state, executeResume, renderScanSummary } = h.sandbox.__testHook;
  state.jobId = "job-A";
  state.jobStatus = "paused";
  state.jobEpoch = 1;
  state.lastJobSnap = {
    job_id: "job-A",
    mode: "free",
    free_engine: "google_free",
    status: "paused",
    completed_units: 1,
    total_units: 5,
  };
  let resolveResume409 = null;
  let resyncCalls = 0;
  h.setFetch(async (url) => {
    if (url === "/api/jobs/job-A/resume") {
      return new Promise((res) => {
        resolveResume409 = () => res({
          ok: false,
          status: 409,
          headers: new Map(),
          json: async () => ({ detail: "Job conflict" }),
        });
      });
    }
    if (url === "/api/jobs") {
      resyncCalls += 1;
      return {
        ok: true,
        status: 200,
        headers: new Map(),
        json: async () => ([{
          job_id: "job-A",
          scan_id: "scan-A",
          status: "paused",
          total_units: 5,
          completed_units: 1,
        }]),
      };
    }
    return { ok: true, status: 200, headers: new Map(), json: async () => ({}) };
  });

  const p = executeResume({ mode: "free" });
  await flush();
  assert.ok(resolveResume409, "POST /resume must be in-flight");
  renderScanSummary({ scan_id: "scan-NEW", engine: "mz", total_units: 20 });
  resolveResume409();
  await p;
  await flush();

  assert.strictEqual(resyncCalls, 0, "Stale 409 after new scan must NOT call /api/jobs resync");
  assert.strictEqual(state.scanId, "scan-NEW");
  assert.strictEqual(state.jobId, null);
}

// Scenario B: stale 409 after switching to job-B must NOT trigger resync.
{
  const h = bootRealWebUi();
  await flush();
  const { state, executeResume } = h.sandbox.__testHook;
  state.jobId = "job-A";
  state.jobStatus = "paused";
  state.jobEpoch = 1;
  state.lastJobSnap = { job_id: "job-A", mode: "free", status: "paused" };
  let resolveResume409 = null;
  let resyncCalls = 0;
  h.setFetch(async (url) => {
    if (url === "/api/jobs/job-A/resume") {
      return new Promise((res) => {
        resolveResume409 = () => res({
          ok: false,
          status: 409,
          headers: new Map(),
          json: async () => ({ detail: "Job conflict" }),
        });
      });
    }
    if (url === "/api/jobs") {
      resyncCalls += 1;
      return { ok: true, status: 200, headers: new Map(), json: async () => [] };
    }
    return { ok: true, status: 200, headers: new Map(), json: async () => ({}) };
  });

  const p = executeResume({ mode: "free" });
  await flush();
  state.jobEpoch += 1;
  state.jobId = "job-B";
  state.jobStatus = "running";
  resolveResume409();
  await p;
  await flush();

  assert.strictEqual(resyncCalls, 0, "Stale 409 after job switch must NOT trigger resync");
  assert.strictEqual(state.jobId, "job-B");
}

// Scenario C: non-stale 409 on active job MUST still trigger resync.
{
  const h = bootRealWebUi();
  await flush();
  const { state, executeResume } = h.sandbox.__testHook;
  state.jobId = "job-B";
  state.jobStatus = "paused";
  state.jobEpoch = 3;
  state.lastJobSnap = { job_id: "job-B", mode: "free", status: "paused" };
  let resyncCalls = 0;
  h.setFetch(async (url) => {
    if (url === "/api/jobs/job-B/resume") {
      return {
        ok: false,
        status: 409,
        headers: new Map(),
        json: async () => ({ detail: "Already running" }),
      };
    }
    if (url === "/api/jobs") {
      resyncCalls += 1;
      return { ok: true, status: 200, headers: new Map(), json: async () => [] };
    }
    return { ok: true, status: 200, headers: new Map(), json: async () => ({}) };
  });

  await executeResume({ mode: "free" });
  await flush();
  assert.strictEqual(resyncCalls, 1, "Non-stale 409 must still trigger resync");
}
console.log("OK_409_STALE_GUARD");
"""
    )
    assert "OK_409_STALE_GUARD" in out


@pytest.mark.node
def test_h_web_resume_op_seq_mutex_and_attach_job_switch_reset() -> None:
    out = _run_web_node_probe_h(
        r"""
const h = bootRealWebUi();
await flush();
const { state, executeResume, attachJob } = h.sandbox.__testHook;
state.jobId = "job-A";
state.jobStatus = "paused";
state.jobEpoch = 1;
state.lastJobSnap = { job_id: "job-A", mode: "free", status: "paused" };

let resolveResumeA = null;
let resolveResumeB = null;
h.setFetch(async (url) => {
  if (url === "/api/jobs/job-A/resume") {
    return new Promise((res) => {
      resolveResumeA = () => res({
        ok: true,
        status: 200,
        headers: new Map(),
        json: async () => ({
          job_id: "job-A",
          status: "running",
          total_units: 5,
          completed_units: 1,
        }),
      });
    });
  }
  if (url === "/api/jobs/job-B") {
    return {
      ok: true,
      status: 200,
      headers: new Map(),
      json: async () => ({
        job_id: "job-B",
        scan_id: "scan-B",
        mode: "free",
        free_engine: "google_free",
        status: "paused",
        total_units: 8,
        completed_units: 2,
      }),
    };
  }
  if (url === "/api/scans/scan-B") {
    return {
      ok: true,
      status: 200,
      headers: new Map(),
      json: async () => ({ scan_id: "scan-B", engine: "mv", total_units: 8 }),
    };
  }
  if (url === "/api/jobs/job-B/resume") {
    return new Promise((res) => {
      resolveResumeB = () => res({
        ok: true,
        status: 200,
        headers: new Map(),
        json: async () => ({
          job_id: "job-B",
          scan_id: "scan-B",
          mode: "free",
          free_engine: "google_free",
          status: "running",
          total_units: 8,
          completed_units: 3,
        }),
      });
    });
  }
  if (String(url).includes("/events")) return new Promise(() => {});
  return { ok: true, status: 200, headers: new Map(), json: async () => ({}) };
});

const pA = executeResume({ mode: "free" });
await flush();
assert.ok(resolveResumeA, "resume A must be in-flight");
assert.strictEqual(state.isResumingJob, true);

await attachJob("job-B");
assert.strictEqual(state.jobId, "job-B");
assert.strictEqual(state.isResumingJob, false, "attachJob switching job must clear isResumingJob");
assert.strictEqual(h.getEl("btn-job-resume").disabled, false);

const pB = executeResume({ mode: "free" });
await flush();
assert.ok(resolveResumeB, "resume B must be in-flight");
assert.strictEqual(state.isResumingJob, true);

// Now finish stale resume A while resume B is still in-flight!
resolveResumeA();
await pA;
await flush();
assert.strictEqual(
  state.isResumingJob,
  true,
  "Stale resume A finally must NOT clear mutex owned by active resume B"
);
assert.strictEqual(h.getEl("btn-job-resume").disabled, true);

resolveResumeB();
await pB;
await flush();
assert.strictEqual(state.isResumingJob, false, "Active resume B finally must clear mutex");
console.log("OK_RESUME_OP_SEQ");
"""
    )
    assert "OK_RESUME_OP_SEQ" in out


@pytest.mark.node
def test_h_web_cancel_bumps_job_epoch_and_blocks_out_of_order_resume_response() -> None:
    out = _run_web_node_probe_h(
        r"""
const h = bootRealWebUi();
await flush();
const { state, executeResume } = h.sandbox.__testHook;
state.jobId = "job-A";
state.jobStatus = "paused";
state.jobEpoch = 1;
state.lastJobSnap = {
  job_id: "job-A",
  mode: "free",
  free_engine: "google_free",
  status: "paused",
  total_units: 5,
  completed_units: 1,
};

let resolveResumeA = null;
const streamUrls = [];
h.setFetch(async (url) => {
  if (url === "/api/jobs/job-A/resume") {
    return new Promise((res) => {
      resolveResumeA = () => res({
        ok: true,
        status: 200,
        headers: new Map(),
        json: async () => ({
          job_id: "job-A",
          scan_id: "scan-A",
          mode: "free",
          free_engine: "google_free",
          status: "running",
          total_units: 5,
          completed_units: 2,
        }),
      });
    });
  }
  if (url === "/api/jobs/job-A/cancel") {
    return {
      ok: true,
      status: 200,
      headers: new Map(),
      json: async () => ({
        job_id: "job-A",
        scan_id: "scan-A",
        mode: "free",
        free_engine: "google_free",
        status: "cancelled",
        total_units: 5,
        completed_units: 1,
      }),
    };
  }
  if (String(url).includes("/events")) {
    streamUrls.push(String(url));
    return new Promise(() => {});
  }
  return { ok: true, status: 200, headers: new Map(), json: async () => ({}) };
});

const resumeP = executeResume({ mode: "free" });
await flush();
assert.ok(resolveResumeA, "POST /resume must be in-flight");

await h.getEl("btn-job-cancel").click();
await flush();
assert.strictEqual(state.jobStatus, "cancelled");
assert.ok(state.jobEpoch >= 2, "btn-job-cancel must increment state.jobEpoch");

// Now stale out-of-order POST /resume resolves with status: "running"!
resolveResumeA();
await resumeP;
await flush();

assert.strictEqual(
  state.jobStatus,
  "cancelled",
  "Out-of-order executeResume must NOT overwrite cancelled status back to running"
);
assert.strictEqual(state.sseController, null, "Must NOT open zombie SSE after cancel");
assert.strictEqual(streamUrls.length, 0, "Must NOT call /events SSE after cancel");
console.log("OK_CANCEL_EPOCH");
"""
    )
    assert "OK_CANCEL_EPOCH" in out
