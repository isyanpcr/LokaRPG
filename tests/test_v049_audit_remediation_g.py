"""Gelombang 6G TDD remediation tests (v0.4.9 cross-audit Codex + Antigravity)."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from conftest import require_node

# ── Task 1: AsyncCacheWriter & TranslationCache Concurrency ──────────────────


def test_g_cache_stale_dispatch_aborts_after_begin_immediate_wait(tmp_path: Path) -> None:
    from lokarpg.core.cache import AsyncCacheWriter, TranslationCache

    db = tmp_path / "stale_begin_immediate.db"
    with TranslationCache(db) as cache:
        cache.create_job(
            "j1", tmp_path, "ai", "openai", "gpt-4o-mini", {}, status="queued", total_units=1
        )
        c2 = sqlite3.connect(str(db), isolation_level=None)
        c2.execute("BEGIN IMMEDIATE;")

        async def _run() -> None:
            w = AsyncCacheWriter(cache, max_batch_size=1, close_timeout=0.05)
            await w.__aenter__()
            t0 = asyncio.create_task(w.update_job_status("j1", "running"))
            await asyncio.sleep(0.05)
            await w.close(timeout=0.05)
            c2.execute("UPDATE jobs SET status='cancelled' WHERE job_id='j1';")
            c2.execute("COMMIT;")
            c2.close()
            await asyncio.sleep(0.15)
            await asyncio.gather(t0, return_exceptions=True)

        asyncio.run(_run())
        job = cache.get_job("j1")
        assert job is not None
        assert job.status == "cancelled"


def test_g_cache_close_timeout_honored_under_saturated_single_worker_executor(
    tmp_path: Path,
) -> None:
    from lokarpg.core.cache import AsyncCacheWriter, TranslationCache

    db = tmp_path / "saturated_exec.db"
    with TranslationCache(db) as cache:
        cache.create_job(
            "j1", tmp_path, "ai", "openai", "gpt-4o-mini", {}, status="queued", total_units=1
        )
        blocker = threading.Event()

        async def _run() -> None:
            pool = ThreadPoolExecutor(max_workers=1)
            asyncio.get_running_loop().set_default_executor(pool)
            pool.submit(blocker.wait, 0.8)
            w = AsyncCacheWriter(cache, max_batch_size=1, close_timeout=0.05)
            await w.__aenter__()
            t0 = asyncio.create_task(w.update_job_status("j1", "completed"))
            await asyncio.sleep(0.02)
            t_start = time.perf_counter()
            await w.close(timeout=0.05)
            elapsed = time.perf_counter() - t_start
            blocker.set()
            pool.shutdown(wait=True)
            await asyncio.gather(t0, return_exceptions=True)
            assert elapsed < 0.35, f"close(timeout=0.05) hung for {elapsed:.3f}s"
            assert t0.done() and isinstance(t0.exception(), TimeoutError)

        asyncio.run(_run())


def test_g_cache_close_reraises_live_cancel_when_writer_task_also_cancelled(
    tmp_path: Path,
) -> None:
    from lokarpg.core.cache import AsyncCacheWriter, TranslationCache

    with TranslationCache(tmp_path / "live_cancel_both.db") as cache:

        async def _run() -> None:
            w = AsyncCacheWriter(cache, close_timeout=1.0)
            await w.__aenter__()
            assert w._task is not None

            async def _caller() -> str:
                assert w._task is not None
                w._task.cancel()
                cur = asyncio.current_task()
                assert cur is not None
                cur.cancel()
                await w.close()
                return "SWALLOWED_CANCEL"

            with pytest.raises(asyncio.CancelledError):
                await asyncio.create_task(_caller())

        asyncio.run(_run())


def test_g_cache_dispatch_batch_pre_start_runtime_error_clears_active_dispatch(
    tmp_path: Path,
) -> None:
    from lokarpg.core.cache import AsyncCacheWriter, TranslationCache

    with TranslationCache(tmp_path / "ghost_commit.db") as cache:
        cache.create_job(
            "j-g", tmp_path, "ai", "openai", "gpt-4o-mini", {}, status="queued", total_units=1
        )

        async def _run() -> None:
            dead = ThreadPoolExecutor(max_workers=1)
            dead.shutdown(wait=True)
            asyncio.get_running_loop().set_default_executor(dead)
            w = AsyncCacheWriter(cache, max_batch_size=1, close_timeout=0.1)
            await w.__aenter__()
            with pytest.raises(RuntimeError):
                await w.update_job_status("j-g", "completed")
            assert w._task is not None
            w._task.cancel()
            await asyncio.gather(w._task, return_exceptions=True)

        asyncio.run(_run())
        job = cache.get_job("j-g")
        assert job is not None
        assert job.status == "queued"


def test_g_cache_drain_pending_async_timeout_marks_expired_and_prevents_late_commit(
    tmp_path: Path,
) -> None:
    from lokarpg.core.cache import AsyncCacheWriter, TranslationCache

    db = tmp_path / "drain_timeout.db"
    with TranslationCache(db) as cache:
        cache.create_job(
            "j-d", tmp_path, "ai", "openai", "gpt-4o-mini", {}, status="queued", total_units=1
        )
        c2 = sqlite3.connect(str(db), isolation_level=None)
        c2.execute("BEGIN IMMEDIATE;")

        async def _run() -> None:
            loop = asyncio.get_running_loop()
            w = AsyncCacheWriter(cache, max_batch_size=1, close_timeout=0.05)
            fut: asyncio.Future[object] = loop.create_future()
            w._queue.put_nowait(("update_job_status", ("j-d", "running"), False, fut))
            t_start = time.perf_counter()
            await w.close(timeout=0.05)
            elapsed = time.perf_counter() - t_start
            assert elapsed < 0.35, f"_drain_pending_async hung for {elapsed:.3f}s"
            assert fut.done() and isinstance(fut.exception(), TimeoutError)
            c2.execute("UPDATE jobs SET status='cancelled' WHERE job_id='j-d';")
            c2.execute("COMMIT;")
            c2.close()
            await asyncio.sleep(0.15)

        asyncio.run(_run())
        job = cache.get_job("j-d")
        assert job is not None
        assert job.status == "cancelled"


# ── Task 2: JS Regex/Division Boundary & Template 4096 Truncation Linearity ──


def test_g_js_division_after_case_sensitive_ident_of_and_commented_dot() -> None:
    from lokarpg.core.shield import _is_regex_slash_start, tokenize_mv_escapes
    from lokarpg.engines.rm_json.inspector import _can_start_js_regex
    from lokarpg.engines.rm_json.logic_scanner import extract_js_string_literals
    from lokarpg.engines.rm_json.parser import parse_mpp_choice_affixes

    for expr in ("${Return / 2}", "${Case / 2}", "${In / 2}", "${of / 2}"):
        assert [(t.kind, t.raw) for t in tokenize_mv_escapes(expr)] == [("ESCAPE_CORE", expr)]

    prefix, core, suffix, has_affix = parse_mpp_choice_affixes("if(s[1] && Return / 2 > 0)Pick / 3")
    assert prefix == "if(s[1] && Return / 2 > 0)"
    assert core == "Pick / 3"
    assert suffix == ""
    assert has_affix is True

    for sample in (
        "const x = of / 2",
        "obj./*x*/in / 2",
        "obj?. /*a*/ /*b*/ in / 2",
    ):
        slash_idx = sample.rindex("/")
        assert _can_start_js_regex(sample, slash_idx) is False, sample
        assert _is_regex_slash_start(sample, 0, slash_idx) is False, sample

    assert extract_js_string_literals('const x = of / 2; const b = "Secret"; const c = y / 3;') == [
        "Secret",
    ]


def test_g_js_division_after_dotted_cond_keyword_method_call() -> None:
    from lokarpg.core.shield import extract_executable_syntax_tokens
    from lokarpg.engines.rm_json.inspector import (
        _can_start_js_regex,
        _find_plugins_array_start,
        _skip_js_string,
    )
    from lokarpg.engines.rm_json.logic_scanner import extract_js_string_literals

    for sample in (
        "obj.if(x) / 2",
        "obj?.while(x) / 2",
        "obj./*c*/for(x) / 2",
        "If(x) / 2",
    ):
        slash_idx = sample.rindex("/")
        assert _can_start_js_regex(sample, slash_idx) is False, sample

    assert extract_js_string_literals(
        'const a = obj.if(x) / 2; const b = "Secret Item"; const c = y / 3;'
    ) == ["Secret Item"]

    s_tpl = 'const s = `prefix ${obj.if(x) / 2} suffix`; const b = "Secret Item";'
    assert _skip_js_string(s_tpl, s_tpl.index("`")) == s_tpl.index("`;") + 1

    s_plg = "const a = obj.if(x) / 2; var $plugins = [1]; const c = y / 3;"
    assert _find_plugins_array_start(s_plg) == s_plg.index("[1]")

    assert extract_executable_syntax_tokens(r"\eval[obj.if(x) / 2] text / 3") == [
        r"\eval[obj.if(x) / 2]"
    ]
    assert extract_executable_syntax_tokens(r"\eval[obj./*c*/while(x) / 2] text / 3") == [
        r"\eval[obj./*c*/while(x) / 2]"
    ]
    assert extract_executable_syntax_tokens(r"\eval[If(x) / 2] text / 3") == [r"\eval[If(x) / 2]"]


def test_g_shield_truncated_dead_frames_ignores_template_frame_for_rbrace_need() -> None:
    from lokarpg.core.shield import tokenize_mv_escapes

    valid_inner = "${`" + ("x" * 4080) + "`}"
    payload = "${{}" + ("a" * 16) + valid_inner
    assert [(t.kind, len(t.raw)) for t in tokenize_mv_escapes(payload)] == [
        ("TEXT", 20),
        ("ESCAPE_CORE", 4085),
    ]


def test_g_shield_truncated_dead_frames_counts_fullwidth_rbrace_at_4096_boundary() -> None:
    from lokarpg.core.shield import tokenize_mv_escapes

    payload = "${{x}" + ("a" * 4088) + "${foo\uff5d"
    toks = tokenize_mv_escapes(payload)
    assert any(t.kind == "ESCAPE_CORE" and t.raw == "${foo\uff5d" for t in toks)


def test_g_shield_truncated_inside_quote_or_block_comment_stays_linear() -> None:
    from lokarpg.core.shield import tokenize_mv_escapes

    for label, sample in (
        ("quote_9k", ("${" * 2000) + "{}" + '"' + ("a" * 5000) + '"}'),
        ("comment_9k", ("${" * 2000) + "{}" + "/*" + ("a" * 5000) + "*/}"),
    ):
        t0 = time.perf_counter()
        tokenize_mv_escapes(sample)
        elapsed = time.perf_counter() - t0
        assert elapsed < 0.25, f"{label} took {elapsed:.3f}s"


# ── Task 3: Layout WordWrap Continuation on Page 2 ───────────────────────────


def test_g_layout_wordwrap_multiline_page2_offset_zero_keeps_wordwrap() -> None:
    from lokarpg.core.layout import TextWidthMeasurer, paginate_dialogue_lines
    from lokarpg.core.models import (
        DatabaseTerms,
        FontInfo,
        LayoutConfig,
        PluginFlags,
        ProjectProfile,
    )

    profile = ProjectProfile(
        project_root=Path("."),
        app_root=Path("."),
        data_dir=Path("data"),
        game_title="Demo",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(),
    )
    measurer = TextWidthMeasurer(profile, config=LayoutConfig(), force_fallback=True)
    lines = ["<WordWrap>\\n<Alice>\nL1\nL2\nL3\n" + ("word " * 15).strip()]
    pages = paginate_dialogue_lines(
        lines,
        max_rows=4,
        measurer=measurer,
        max_width=400.0,
        word_wrap_mode=True,
    )
    assert len(pages) == 2
    assert pages[0][0].startswith("<WordWrap>\\n<Alice>")
    assert not pages[0][0].startswith("<WordWrap><WordWrap>")
    assert pages[1][0].startswith("<WordWrap>\\n<Alice>")

    plain_lines = ["<WordWrap>L1", "L2", "L3", "L4", ("word " * 15).strip()]
    plain_pages = paginate_dialogue_lines(
        plain_lines,
        max_rows=4,
        measurer=measurer,
        max_width=400.0,
        word_wrap_mode=True,
    )
    assert len(plain_pages) >= 2
    assert not plain_pages[1][0].startswith("<WordWrap>")


# ── Task 4: GameStyleProfile.from_yaml Malformed YAML Tags -> HTTP 400 ───────


def test_g_profile_yaml_malformed_tags_return_http_400_and_preserve_contracts(
    tmp_path: Path,
) -> None:
    import json

    import yaml
    from fastapi.testclient import TestClient

    from lokarpg.core.models import GameStyleProfile
    from lokarpg.web.server import create_app

    malformed = ("!!bool ''", "!!timestamp 'bad'", "!!int ''", "!!float ''")
    for raw in malformed:
        with pytest.raises(ValueError):
            GameStyleProfile.from_yaml(raw)

    # Preserve existing v0.4.8/v0.4.9 contracts
    with pytest.raises(TypeError):
        GameStyleProfile.from_yaml("- item\n")
    alias_bomb = (
        "genre_and_tone: &t 'Fantasy'\npronoun_rules:\n  default_player: *t\nglossary: {}\n"
    )
    with pytest.raises(yaml.YAMLError):
        GameStyleProfile.from_yaml(alias_bomb)

    client = TestClient(
        create_app(port=18470, session_token="tok-g4"),
        base_url="http://127.0.0.1:18470",
        raise_server_exceptions=False,
    )
    hdrs = {"X-Local-Token": "tok-g4", "Origin": "http://127.0.0.1:18470"}
    for raw in (*malformed, alias_bomb):
        r_parse = client.post("/api/glossary/parse", json={"profile_yaml": raw}, headers=hdrs)
        assert r_parse.status_code == 400, (raw, r_parse.status_code, r_parse.text)
        r_ser = client.post(
            "/api/glossary/serialize",
            json={"target": "profile", "base_yaml": raw, "dirty": False},
            headers=hdrs,
        )
        assert r_ser.status_code == 400, (raw, r_ser.status_code, r_ser.text)

    # Verify /api/jobs also converts malformed profile_yaml & alias bomb to HTTP 400
    game_dir = tmp_path / "mv_game"
    (game_dir / "data").mkdir(parents=True)
    (game_dir / "js").mkdir(parents=True)
    (game_dir / "Game.rpgproject").write_text("RPGMV 1.6.2", encoding="utf-8")
    (game_dir / "data" / "System.json").write_text(
        json.dumps({"gameTitle": "Demo", "locale": "en_US", "terms": {}}),
        encoding="utf-8",
    )
    (game_dir / "data" / "MapInfos.json").write_text(
        json.dumps([None, {"id": 1, "name": "Town"}]),
        encoding="utf-8",
    )
    (game_dir / "data" / "Map001.json").write_text(
        json.dumps(
            {
                "events": [
                    None,
                    {
                        "id": 1,
                        "name": "EV1",
                        "pages": [{"list": [{"code": 401, "indent": 0, "parameters": ["Hello!"]}]}],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    r_scan = client.post("/api/scan", json={"project_path": str(game_dir)}, headers=hdrs)
    assert r_scan.status_code == 200, r_scan.text
    scan_id = r_scan.json()["scan_id"]
    for raw in ("!!bool ''", "!!timestamp 'bad'", alias_bomb):
        r_job = client.post(
            "/api/jobs",
            json={"scan_id": scan_id, "mode": "free", "profile_yaml": raw},
            headers=hdrs,
        )
        assert r_job.status_code == 400, (raw, r_job.status_code, r_job.text)


# ── Task 5: Extreme Clitic Chain One-Pass Convergence ────────────────────────


def test_g_clitic_extreme_alternating_chain_one_pass_idempotent_postedit_and_ai() -> None:
    from lokarpg.l10n.en_id.postedit import PostEditor
    from lokarpg.translators.ai_translator import _apply_ai_clitic_cleanups

    ed = PostEditor(default_register="santai")
    for raw in (
        "rumah" + ("-ku-mu" * 32) + "-ku",
        "rumah" + ("-ku-mu" * 60) + "-nya",
    ):
        p1 = ed.postedit(raw, bucket="DIALOGUE")
        p2 = ed.postedit(p1, bucket="DIALOGUE")
        assert p2 == p1, f"PostEditor not 1-pass idempotent: {p1!r} -> {p2!r}"
        assert "-" not in p1

        a1 = _apply_ai_clitic_cleanups(raw, protected_values=(), has_deity_ctx=False)
        a2 = _apply_ai_clitic_cleanups(a1, protected_values=(), has_deity_ctx=False)
        assert a2 == a1, f"AI clitic not 1-pass idempotent: {a1!r} -> {a2!r}"
        assert p1 == a1

    # Preserve locked v0.4.9 localization invariants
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


# ── Task 6: _redact_local_paths ReDoS, Space Lookahead, localhost\, JSON ─────


def test_g_redact_local_paths_leaf_ext_regex_linear_no_redos() -> None:
    from lokarpg.web.job_manager import _redact_local_paths

    for sample in (
        "C:\\Users\\" + ("a" * 20000),
        "/home/" + ("a" * 20000),
        "C:\\Users\\" + ("(" * 15000) + (")" * 15000),
    ):
        t0 = time.perf_counter()
        _redact_local_paths(sample)
        elapsed = time.perf_counter() - t0
        assert elapsed < 0.15, f"ReDoS regression: took {elapsed:.3f}s"


def test_g_redact_local_paths_space_lookahead_and_bob_vs_io_http_prose() -> None:
    from lokarpg.web.job_manager import _redact_local_paths

    assert _redact_local_paths("/home/Alice.zip and Bob/Private/a.json") == "[path-lokal]/a.json"
    assert _redact_local_paths("/home/me/a.json I/O failure") == "[path-lokal]/a.json I/O failure"
    assert _redact_local_paths("/home/me/a.json HTTP/1.1 500") == "[path-lokal]/a.json HTTP/1.1 500"
    assert _redact_local_paths("/home/me/a.json I/O") == "[path-lokal]/a.json I/O"
    assert (
        _redact_local_paths("Error reading /home/me/a.json failed in src/a.json")
        == "Error reading [path-lokal]/a.json failed in src/a.json"
    )


def test_g_redact_local_paths_file_localhost_backslash_drive_and_mixed_seps() -> None:
    from lokarpg.web.job_manager import _redact_local_paths

    assert (
        _redact_local_paths(r"Open file://localhost\D:\Users\Alice\secret\Map001.json")
        == "Open [path-lokal]/Map001.json"
    )
    assert (
        _redact_local_paths(
            r'{"p": "file://localhost\\D:\\Users\\Alice\\secret\\Map001.json\nretry 1/3"}'
        )
        == r'{"p": "[path-lokal]/Map001.json\nretry 1/3"}'
    )
    assert (
        _redact_local_paths(r"Failed C:\Games/Alice/Secret/Map.json")
        == "Failed [path-lokal]/Map.json"
    )
    assert (
        _redact_local_paths(r"Failed C:/Games\Alice/Secret/Map.json")
        == "Failed [path-lokal]/Map.json"
    )


def test_g_redact_local_paths_forward_slash_win_preserves_json_escapes() -> None:
    import json

    from lokarpg.web.job_manager import _redact_local_paths

    for suffix in ("\nretry 1/3", "\tretry 1/3", "\r\nretry 1/3"):
        s_uri = json.dumps({"err": f"Cannot read file:///C:/Users/Alice/game/Map001.json{suffix}"})
        exp_uri = json.dumps({"err": f"Cannot read [path-lokal]/Map001.json{suffix}"})
        assert _redact_local_paths(s_uri) == exp_uri

        s_win = json.dumps({"err": f"Cannot read C:/Users/Alice/game/Map001.json{suffix}"})
        exp_win = json.dumps({"err": f"Cannot read [path-lokal]/Map001.json{suffix}"})
        assert _redact_local_paths(s_win) == exp_win


# ── Task 7: Web UI jobEpoch Guards on executeResume & renderScanSummary ──────


def _run_web_node_probe_g(body_js: str) -> str:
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
def test_g_web_execute_resume_stale_response_does_not_hijack_newer_job_sse() -> None:
    out = _run_web_node_probe_g(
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
  completed_units: 1,
  total_units: 5,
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
  if (String(url).includes("/events")) streamUrls.push(String(url));
  return { ok: true, status: 200, headers: new Map(), json: async () => ({}) };
});

const resumePromise = executeResume({ mode: "free" });
await flush();
assert.ok(resolveResumeA, "POST /resume for job-A must be in-flight");

let jobBSseAborted = 0;
state.jobEpoch += 1;
state.jobId = "job-B";
state.jobStatus = "running";
state.sseController = { abort: () => { jobBSseAborted += 1; } };

resolveResumeA();
await resumePromise;

assert.strictEqual(state.jobId, "job-B", "stale executeResume must not overwrite job-B");
assert.strictEqual(state.jobEpoch, 2, "stale executeResume must not bump jobEpoch");
assert.strictEqual(jobBSseAborted, 0, "stale executeResume must not abort job-B SSE");
assert.strictEqual(streamUrls.length, 0, "stale executeResume must not connect job-A SSE");
console.log("OK_RESUME_EPOCH");
"""
    )
    assert "OK_RESUME_EPOCH" in out


@pytest.mark.node
def test_g_web_render_scan_summary_bumps_job_epoch_and_blocks_inflight_attach_job() -> None:
    out = _run_web_node_probe_g(
        r"""
const h = bootRealWebUi();
await flush();
const { state, attachJob, renderScanSummary } = h.sandbox.__testHook;
state.scanId = "scan-1";
state.jobId = "job-1";
let resolveAttach = null;
h.setFetch(async (url) => {
  if (url === "/api/jobs/job-old") {
    return new Promise((res) => {
      resolveAttach = () => res({
        ok: true,
        status: 200,
        headers: new Map(),
        json: async () => ({
          job_id: "job-old",
          scan_id: "scan-old",
          status: "completed",
          total_units: 5,
          completed_units: 5,
        }),
      });
    });
  }
  if (url === "/api/scans/scan-old") {
    return {
      ok: true,
      status: 200,
      headers: new Map(),
      json: async () => ({ scan_id: "scan-old", engine: "mv" }),
    };
  }
  return { ok: true, status: 200, headers: new Map(), json: async () => ({}) };
});

const p = attachJob("job-old");
await flush();
assert.ok(resolveAttach, "attachJob fetch must be in-flight");
renderScanSummary({ scan_id: "scan-NEW", engine: "mz", total_units: 42 });
resolveAttach();
await p;

assert.strictEqual(state.scanId, "scan-NEW", "stale attachJob must not overwrite new scanId");
assert.strictEqual(state.jobId, null, "stale attachJob must not hijack jobId");
assert.ok(state.jobEpoch >= 1, "renderScanSummary must bump state.jobEpoch when !preserveJob");
console.log("OK_SCAN_EPOCH");
"""
    )
    assert "OK_SCAN_EPOCH" in out


@pytest.mark.node
def test_g_web_render_scan_summary_preserve_job_keeps_epoch_unchanged() -> None:
    out = _run_web_node_probe_g(
        r"""
const h = bootRealWebUi();
await flush();
const { state, renderScanSummary } = h.sandbox.__testHook;
state.jobId = "job-keep";
state.jobEpoch = 7;
renderScanSummary(
  { scan_id: "scan-keep", engine: "mv", total_units: 10 },
  { preserveJob: true, skipStepChange: true, silent: true }
);
assert.strictEqual(state.jobEpoch, 7, "preserveJob must not bump jobEpoch");
assert.strictEqual(state.jobId, "job-keep", "preserveJob must keep jobId");
console.log("OK_PRESERVE_EPOCH");
"""
    )
    assert "OK_PRESERVE_EPOCH" in out
