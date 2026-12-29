"""Gelombang 6E-2 TDD remediation tests (v0.4.9 audit)."""

from __future__ import annotations

import re
import subprocess
import time
from pathlib import Path

import pytest
from conftest import require_node

# ── Tahap 1: Custom Rules YAML & tipe input (P2-4 Codex) ─────────────────────


def test_e2_custom_rules_malformed_yaml_int_tag_and_non_string_inputs() -> None:
    from lokarpg.core.custom_rules import (
        parse_custom_glossary_text,
        parse_custom_qa_rules_text,
    )

    # PyYAML !!int '' raises IndexError internally; must normalize to ValueError/TypeError.
    with pytest.raises((ValueError, TypeError)):
        parse_custom_qa_rules_text("replacements: [{pattern: x, replacement: !!int ''}]")

    # Same normalization applies to parse_custom_glossary_text (Review Focus #1).
    with pytest.raises((ValueError, TypeError)):
        parse_custom_glossary_text("Hero: !!int ''")

    # Direct non-string inputs must raise TypeError/ValueError, never AttributeError.
    for bad_input in (None, {}, [], 123):
        with pytest.raises((TypeError, ValueError)):
            parse_custom_qa_rules_text(bad_input)  # type: ignore[arg-type]
        with pytest.raises((TypeError, ValueError)):
            parse_custom_glossary_text(bad_input)  # type: ignore[arg-type]


# ── Tahap 2: QA NFKC speaker_patterns & paritas qa_script_leak (P2-4 AG) ────


def test_e2_qa_context_speaker_patterns_nfkc_matches_fullwidth_speaker_in_ja() -> None:
    from lokarpg.core.qa import _QAContext

    ctx = _QAContext((), None, source_lang="ja")
    fw_speaker = "\uff21\uff4c\uff44\uff52\uff49\uff43"  # Fullwidth "Aldric"
    masked = ctx.phrase_index.mask(
        "Aldric pergi",
        extra_phrase=fw_speaker,
        extra_patterns=ctx.speaker_patterns(fw_speaker),
    )
    assert "Aldric" not in masked, f"Fullwidth speaker failed to mask ASCII text: {masked!r}"
    assert masked == "pergi"


def test_e2_qa_script_leak_parity_context_vs_none_for_non_actor_speaker() -> None:
    from lokarpg.core.models import GameStyleProfile, GlossaryTerm, TextUnit
    from lokarpg.core.qa import _QAContext, check_unit_qa

    unit = TextUnit(
        unit_id="u_sp_ja",
        file_name="Map001.json",
        location="ev1:cmd0",
        bucket="DIALOGUE",
        speaker="\u30a2\u30ea\u30b9",  # アリス (non-Actor speaker)
        source_text="\u30a2\u30ea\u30b9\u306f\u7b11\u3063\u305f\u3002",
    )
    dst = "\u30a2\u30ea\u30b9 tertawa."

    ctx = _QAContext((), None, source_lang="ja")
    codes_ctx = [
        i.code
        for i in check_unit_qa(unit, dst, _qa_context=ctx, source_lang="ja", force_no_lingua=True)
    ]
    codes_none = [
        i.code
        for i in check_unit_qa(unit, dst, _qa_context=None, source_lang="ja", force_no_lingua=True)
    ]
    assert codes_ctx == codes_none
    assert "qa_script_leak" not in codes_none

    # Same parity when scoped to only_codes={"qa_script_leak"}.
    only_ctx = [
        i.code
        for i in check_unit_qa(
            unit,
            dst,
            _qa_context=ctx,
            source_lang="ja",
            only_codes={"qa_script_leak"},
            force_no_lingua=True,
        )
    ]
    only_none = [
        i.code
        for i in check_unit_qa(
            unit,
            dst,
            _qa_context=None,
            source_lang="ja",
            only_codes={"qa_script_leak"},
            force_no_lingua=True,
        )
    ]
    assert only_ctx == only_none == []

    # Review Focus #2: translated glossary entry for speaker MUST still flag qa_script_leak in both.
    profile_tr = GameStyleProfile(
        genre_and_tone="JRPG",
        glossary={"\u30a2\u30ea\u30b9": GlossaryTerm(target="Alice", mode="translate")},
    )
    ctx_tr = _QAContext((), profile_tr, source_lang="ja")
    tr_ctx = [
        i.code
        for i in check_unit_qa(
            unit,
            dst,
            style_profile=profile_tr,
            _qa_context=ctx_tr,
            source_lang="ja",
            only_codes={"qa_script_leak"},
            force_no_lingua=True,
        )
    ]
    tr_none = [
        i.code
        for i in check_unit_qa(
            unit,
            dst,
            style_profile=profile_tr,
            _qa_context=None,
            source_lang="ja",
            only_codes={"qa_script_leak"},
            force_no_lingua=True,
        )
    ]
    assert tr_ctx == tr_none == ["qa_script_leak"]


# ── Tahap 3: Idempotensi klitik 1-lintasan (P2-5 Codex + P2-13 AG) ───────────


def test_e2_clitic_idempotency_single_pass_postedit_and_ai_translator() -> None:
    from lokarpg.l10n.en_id.postedit import PostEditor
    from lokarpg.translators.ai_translator import _apply_ai_clitic_cleanups

    ed = PostEditor(default_register="santai")
    cases = [
        ("NPC nya-nya", "NPCnya"),
        ("HPnyanyanya", "HP nya"),
        ("HP-nyanya", "HP nya"),
        ("HP nya-nya", "HP nya"),
        ("NPC-nyanya", "NPCnya"),
        ("di-HPnyanyanya", "di HP nya"),
    ]
    for raw, expected in cases:
        p1 = ed.postedit(raw, bucket="DIALOGUE")
        assert p1 == expected, f"PostEditor pass 1 failed for {raw!r}: {p1!r} != {expected!r}"
        assert ed.postedit(p1, bucket="DIALOGUE") == expected

        p1_prot = ed.postedit(raw, bucket="DIALOGUE", protected_terms=("NPC", "HP"))
        assert p1_prot == expected, f"PostEditor(protected) failed for {raw!r}: {p1_prot!r}"

        a1 = _apply_ai_clitic_cleanups(raw, protected_values=(), has_deity_ctx=False)
        assert a1 == expected, f"AI clitic pass 1 failed for {raw!r}: {a1!r} != {expected!r}"
        assert _apply_ai_clitic_cleanups(a1, protected_values=(), has_deity_ctx=False) == expected

    # Locked v0.4.9 invariants + Review Focus #3 (safe words, deity, Roman numerals II..XX).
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
    assert (
        _apply_ai_clitic_cleanups(
            "tanyanya Sanyanya bukuku Tuhan-Nya Bab II Bab IV Bab XX",
            protected_values=(),
            has_deity_ctx=True,
        )
        == "tanyanya Sanyanya bukuku Tuhan-Nya Bab II Bab IV Bab XX"
    )


# ── Tahap 4: Redaksi path lokal & lokalisasi event (P2-2 Codex + P2-10 AG) ───


def test_e2_redact_local_paths_extended_win_dotted_space_json_file_unc_and_trailing_punct() -> None:
    from lokarpg.web.job_manager import _redact_local_paths, _sanitize_and_localize_event_text

    # 1. Extended-length Windows prefixes (\\?\, \\?\UNC\, JSON-escaped \\\\?\\).
    assert _redact_local_paths(r"\\?\C:\Users\Alice\a.json") == "[path-lokal]/a.json"
    assert (
        _sanitize_and_localize_event_text(r"Error opening \\?\C:\Users\Pongo\Secret\Map001.json")
        == "Error opening [path-lokal]/Map001.json"
    )
    assert _redact_local_paths(r"\\?\UNC\fileserver\share\Secret\a.json") == "[path-lokal]/a.json"

    # 2. Dotted + spaced directory names.
    assert (
        _redact_local_paths(r"C:\Users\Alice.Smith Games\Private\a.json") == "[path-lokal]/a.json"
    )
    assert _redact_local_paths("/home/Alice.Smith Games/Private/a.json") == "[path-lokal]/a.json"

    # 3. JSON-escaped paths (including Review Focus #4: \" and \n after \\-escaped path).
    assert _redact_local_paths('"C:\\Users\\Alice\\Secret\\a.json"') == '"[path-lokal]/a.json"'
    assert _redact_local_paths(r'"C:\\Users\\Alice\\Secret\\a.json"') == '"[path-lokal]/a.json"'
    assert (
        _redact_local_paths(r'"\\\\?\\C:\\Users\\Alice\\Secret\\a.json"') == '"[path-lokal]/a.json"'
    )
    json_escaped_msg = '{"err": "open \\"C:\\\\Users\\\\Alice\\\\Secret\\\\a.json\\"\\nretry 1/3"}'
    assert (
        _sanitize_and_localize_event_text(json_escaped_msg)
        == '{"err": "open \\"[path-lokal]/a.json\\"\\nretry 1/3"}'
    )

    # 4. UNC file://// URLs.
    assert (
        _redact_local_paths("file:////fileserver/share/secret/Map001.json")
        == "[path-lokal]/Map001.json"
    )

    # 5. Trailing sentence punctuation & ratios/options after path (incl. extensions >5 chars).
    for fname in ("Map001.json", "cache.sqlite3", "hero.rpgmvp"):
        sample = rf"Gagal membaca C:\Users\Pongo\data\{fname}. Mencoba ulang 1/3."
        expected = f"Gagal membaca [path-lokal]/{fname}. Mencoba ulang 1/3."
        assert _sanitize_and_localize_event_text(sample) == expected

    # 6. Linear O(n) scaling on adversarial extended-length and dotted-space patterns.
    t0 = time.perf_counter()
    _redact_local_paths(r"\\?\C:\a " * 3000 + "Map.json")
    _redact_local_paths(r"C:\Alice.Smith " * 3000 + "Map.json")
    assert time.perf_counter() - t0 < 0.3


# ── Tahap 5: Web UI & Editor state machine (P1-2, P2-11, P2-12 AG + P2-3 Codex)


@pytest.mark.node
def test_e2_web_app_js_resume_reopen_409_resync_bc_dirty_race_artifacts_and_sse_abort() -> None:
    node_bin = require_node()
    root = Path(__file__).resolve().parents[1]
    app_js = root / "src" / "lokarpg" / "web" / "static" / "app.js"
    editor_js = root / "src" / "lokarpg" / "web" / "static" / "editor.js"

    for js_path in (app_js, editor_js):
        src = js_path.read_text(encoding="utf-8")
        assert ".style." not in src, f"CSP violation (.style.) in {js_path.name}"
        assert re.search(r"\b(?:innerHTML|outerHTML|insertAdjacentHTML)\b", src) is None, (
            f"CSP violation (HTML sink) in {js_path.name}"
        )

    # Verify editor.js openEditor() resets artifactsDirty when switching jobId.
    ed_src = editor_js.read_text(encoding="utf-8")
    open_fn = ed_src.split("function openEditor()", 1)[1].split("function ", 1)[0]
    assert "artifactsDirty = false" in open_fn

    node_script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const appPath = process.argv[1];
const appSrc = fs.readFileSync(appPath, "utf8");

function makeEl(id, tag = "div") {
  const classes = new Set();
  const attrs = {};
  const listeners = {};
  const el = {
    id,
    tagName: tag.toUpperCase(),
    value: "",
    checked: false,
    disabled: false,
    textContent: "",
    dataset: {},
    children: [],
    options: [],
    parentNode: null,
    get firstChild() { return this.children[0] || null; },
    get nextSibling() { return null; },
    classList: {
      add(...c) { c.forEach((x) => classes.add(x)); },
      remove(...c) { c.forEach((x) => classes.delete(x)); },
      toggle(c, f) {
        if (f === undefined) {
          if (classes.has(c)) classes.delete(c);
          else classes.add(c);
        } else if (f) classes.add(c);
        else classes.delete(c);
      },
      contains(c) { return classes.has(c); },
    },
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return attrs[k] || null; },
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    dispatch(ev, payload) {
      for (const fn of listeners[ev] || []) {
        fn(payload || { target: el, preventDefault() {}, stopPropagation() {} });
      }
    },
    append(...nodes) {
      for (const n of nodes) {
        if (n) { n.parentNode = el; this.children.push(n); }
      }
    },
    appendChild(n) { if (n) { n.parentNode = el; this.children.push(n); } return n; },
    removeChild(n) {
      const idx = this.children.indexOf(n);
      if (idx >= 0) this.children.splice(idx, 1);
    },
    replaceChildren(...nodes) { this.children = []; this.append(...nodes); },
    insertBefore(n) { return this.appendChild(n); },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    closest() { return null; },
    focus() {},
    select() {},
    remove() {},
    scrollIntoView() {},
    getBoundingClientRect() { return { top: 0, left: 0, width: 0, height: 0 }; },
  };
  return el;
}

function makeSseStream() {
  const encoder = new TextEncoder();
  const chunks = [];
  let waiter = null;
  let closed = false;
  return {
    push(eventName, obj) {
      const data = encoder.encode(`event: ${eventName}\ndata: ${JSON.stringify(obj)}\n\n`);
      if (waiter) {
        const w = waiter;
        waiter = null;
        w({ value: data, done: false });
      } else {
        chunks.push(data);
      }
    },
    close() {
      closed = true;
      if (waiter) {
        const w = waiter;
        waiter = null;
        w({ value: undefined, done: true });
      }
    },
    body: {
      getReader() {
        return {
          read() {
            if (chunks.length) return Promise.resolve({ value: chunks.shift(), done: false });
            if (closed) return Promise.resolve({ value: undefined, done: true });
            return new Promise((res) => { waiter = res; });
          },
          cancel() { closed = true; return Promise.resolve(); },
        };
      },
    },
  };
}

function bootApp({ fetchImpl }) {
  const elements = new Map();
  const docListeners = {};
  const winListeners = {};
  const bcListeners = [];
  const createdBody = makeEl("body", "body");

  function getEl(id) {
    if (!elements.has(id)) {
      const el = makeEl(id);
      if (id === "global-alert") el.parentNode = createdBody;
      elements.set(id, el);
    }
    return elements.get(id);
  }

  const document = {
    visibilityState: "visible",
    body: createdBody,
    getElementById(id) {
      if (id === "bc-sync-banner" && !elements.has(id)) return null;
      return getEl(id);
    },
    createElement(tag) {
      const el = makeEl("", tag);
      return new Proxy(el, {
        set(target, prop, val) {
          target[prop] = val;
          if (prop === "id" && val) elements.set(val, el);
          return true;
        },
      });
    },
    querySelector(sel) {
      if (sel === 'meta[name="lokarpg-token"]') return { getAttribute: () => "tok-test" };
      if (sel.startsWith("#")) return getEl(sel.slice(1));
      return null;
    },
    querySelectorAll() { return []; },
    addEventListener(ev, fn) { (docListeners[ev] = docListeners[ev] || []).push(fn); },
    dispatch(ev) { for (const fn of docListeners[ev] || []) fn({}); },
    execCommand() { return true; },
  };

  const storage = new Map();
  class FakeBC {
    constructor() {}
    addEventListener(ev, fn) { if (ev === "message") bcListeners.push(fn); }
    postMessage() {}
  }

  const sandbox = {
    console,
    setTimeout,
    clearTimeout,
    setInterval: () => 1,
    clearInterval: () => {},
    URL,
    URLSearchParams,
    TextDecoder,
    TextEncoder,
    AbortController,
    Date,
    Math,
    Promise,
    Set,
    Map,
    Array,
    Object,
    Number,
    String,
    Boolean,
    RegExp,
    JSON,
    Error,
    document,
    BroadcastChannel: FakeBC,
    localStorage: {
      getItem: (k) => (storage.has(k) ? storage.get(k) : null),
      setItem: (k, v) => storage.set(k, String(v)),
      removeItem: (k) => storage.delete(k),
    },
    sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
    navigator: { clipboard: { writeText: async () => {} } },
    fetch: fetchImpl,
    window: null,
  };
  sandbox.window = sandbox;
  sandbox.window.addEventListener = (ev, fn) => {
    (winListeners[ev] = winListeners[ev] || []).push(fn);
  };
  sandbox.window.location = { href: "http://127.0.0.1:18470/", reload() {} };

  vm.runInNewContext(appSrc, sandbox, { filename: appPath });
  document.dispatch("DOMContentLoaded");
  return {
    sandbox,
    getEl,
    document,
    fireBc(data) { bcListeners.forEach((fn) => fn({ data })); },
  };
}

const flush = () => new Promise((r) => setTimeout(r, 30));

(async () => {
  // ── Probe 1 (P1-2A): Retry quarantined from Step 4 on completed job + live SSE ──
  let sseStream1 = null;
  let sseCount1 = 0;
  const env1 = bootApp({
    fetchImpl: async (url, opts) => {
      const u = String(url);
      if (u === "/api/jobs/job-c") {
        return {
          ok: true, status: 200,
          json: async () => ({
            job_id: "job-c", scan_id: "s1", status: "completed", progress_percent: 100,
            total_units: 10, completed_units: 10, quarantined_units: 2, event_seq: 5,
            recent_events: [],
          }),
        };
      }
      if (u === "/api/jobs/job-c/resume" && opts && opts.method === "POST") {
        return {
          ok: true, status: 200,
          json: async () => ({
            job_id: "job-c", scan_id: "s1", status: "running", progress_percent: 80,
            total_units: 10, completed_units: 8, quarantined_units: 0, event_seq: 5,
            recent_events: [],
          }),
        };
      }
      if (u.includes("/api/jobs/job-c/events")) {
        sseCount1 += 1;
        sseStream1 = makeSseStream();
        return { ok: true, status: 200, body: sseStream1.body };
      }
      if (u.includes("/summary")) {
        return {
          ok: true, status: 200,
          json: async () => ({ total_units: 10, translated_units: 10 }),
        };
      }
      return { ok: true, status: 200, json: async () => ({ providers: {}, items: [] }) };
    },
  });
  await flush();
  env1.fireBc({ type: "job", jobId: "job-c" });
  await flush();
  assert.strictEqual(env1.getEl("live-status-label").textContent, "Status: COMPLETED");

  env1.getEl("btn-retry-quarantined").dispatch("click");
  await flush();
  assert.strictEqual(
    env1.getEl("live-status-label").textContent,
    "Status: RUNNING",
    "P1-2A: POST /resume retry_quarantined from completed must reopen status to RUNNING"
  );
  assert.strictEqual(env1.getEl("live-completed").textContent, "8 / 10");
  assert.strictEqual(sseCount1, 1, "P1-2A: SSE must reconnect after reopening completed job");

  sseStream1.push("snapshot", {
    job_id: "job-c", scan_id: "s1", status: "running", progress_percent: 90,
    total_units: 10, completed_units: 9, quarantined_units: 0, event_seq: 6,
    recent_events: [],
  });
  await flush();
  assert.strictEqual(env1.getEl("live-completed").textContent, "9 / 10");

  sseStream1.push("snapshot", {
    job_id: "job-c", scan_id: "s1", status: "completed", progress_percent: 100,
    total_units: 10, completed_units: 10, quarantined_units: 0, event_seq: 7,
    recent_events: [],
  });
  sseStream1.close();
  await flush();
  assert.strictEqual(env1.getEl("live-status-label").textContent, "Status: COMPLETED");
  assert.strictEqual(env1.getEl("live-completed").textContent, "10 / 10");

  // ── Probe 2 (P1-2B + Review Focus #5): Paused resume with progress reset & stale GET ──
  let sseStream2 = null;
  let heldPausedGet = null;
  let pausedGetCalls = 0;
  const env2 = bootApp({
    fetchImpl: async (url, opts) => {
      const u = String(url);
      if (u === "/api/jobs/job-p") {
        pausedGetCalls += 1;
        if (pausedGetCalls === 1) {
          return {
            ok: true, status: 200,
            json: async () => ({
              job_id: "job-p", scan_id: "s1", status: "paused", progress_percent: 85,
              total_units: 10, completed_units: 10, quarantined_units: 2, event_seq: 5,
              recent_events: [],
            }),
          };
        }
        return new Promise((res) => {
          heldPausedGet = () => res({
            ok: true, status: 200,
            json: async () => ({
              job_id: "job-p", scan_id: "s1", status: "paused", progress_percent: 85,
              total_units: 10, completed_units: 10, quarantined_units: 2, event_seq: 5,
              recent_events: [],
            }),
          });
        });
      }
      if (u === "/api/jobs/job-p/resume" && opts && opts.method === "POST") {
        return {
          ok: true, status: 200,
          json: async () => ({
            job_id: "job-p", scan_id: "s1", status: "running", progress_percent: 70,
            total_units: 10, completed_units: 8, quarantined_units: 0, event_seq: 5,
            recent_events: [],
          }),
        };
      }
      if (u.includes("/api/jobs/job-p/events")) {
        sseStream2 = makeSseStream();
        return { ok: true, status: 200, body: sseStream2.body };
      }
      return { ok: true, status: 200, json: async () => ({ providers: {}, items: [] }) };
    },
  });
  await flush();
  env2.fireBc({ type: "job", jobId: "job-p" });
  await flush();
  assert.strictEqual(env2.getEl("live-completed").textContent, "10 / 10");

  // Trigger stale visibilitychange GET before clicking resume.
  env2.document.dispatch("visibilitychange");
  await flush();
  assert.ok(heldPausedGet, "visibilitychange should hold pre-resume GET");

  env2.getEl("chk-retry-quarantined").checked = true;
  env2.getEl("btn-resume-same").dispatch("click");
  await flush();
  assert.strictEqual(
    env2.getEl("live-status-label").textContent,
    "Status: RUNNING",
    "P1-2B: paused resume with retry_quarantined must apply reset completed_units"
  );
  assert.strictEqual(env2.getEl("live-completed").textContent, "8 / 10");

  // Resolve pre-resume stale GET -> must NOT overwrite reopened running state!
  heldPausedGet();
  await flush();
  assert.strictEqual(env2.getEl("live-status-label").textContent, "Status: RUNNING");
  assert.strictEqual(env2.getEl("live-completed").textContent, "8 / 10");

  sseStream2.push("snapshot", {
    job_id: "job-p", scan_id: "s1", status: "running", progress_percent: 90,
    total_units: 10, completed_units: 9, quarantined_units: 0, event_seq: 6,
    recent_events: [],
  });
  await flush();
  assert.strictEqual(env2.getEl("live-completed").textContent, "9 / 10");
  sseStream2.close();

  // ── Probe 3 (P2-11): HTTP 409 resyncActiveJobFromServer calls applyJobSnapshot ──
  let summaryFetched3 = false;
  let sseSignal3 = null;
  const env3 = bootApp({
    fetchImpl: async (url, opts) => {
      const u = String(url);
      if (u === "/api/jobs/job-r") {
        return {
          ok: true, status: 200,
          json: async () => ({
            job_id: "job-r", scan_id: "s1", status: "running", progress_percent: 40,
            total_units: 5, completed_units: 2, event_seq: 2, recent_events: [],
          }),
        };
      }
      if (u.includes("/api/jobs/job-r/events")) {
        sseSignal3 = opts && opts.signal ? opts.signal : null;
        return { ok: true, status: 200, body: makeSseStream().body };
      }
      if (u === "/api/jobs/job-r/pause" && opts && opts.method === "POST") {
        return {
          ok: false, status: 409,
          json: async () => ({ detail: "already completed", code: "job_conflict" }),
        };
      }
      if (u === "/api/jobs") {
        return {
          ok: true, status: 200,
          json: async () => [{
            job_id: "job-r", scan_id: "s1", status: "completed", progress_percent: 100,
            total_units: 5, completed_units: 5, event_seq: 4, recent_events: [],
          }],
        };
      }
      if (u === "/api/jobs/job-r/summary") {
        summaryFetched3 = true;
        return {
          ok: true, status: 200,
          json: async () => ({ total_units: 5, translated_units: 5 }),
        };
      }
      return { ok: true, status: 200, json: async () => ({ providers: {}, items: [] }) };
    },
  });
  await flush();
  env3.fireBc({ type: "job", jobId: "job-r" });
  await flush();
  assert.strictEqual(env3.getEl("live-status-label").textContent, "Status: RUNNING");

  let got409 = false;
  try {
    await env3.sandbox.window.__LOKARPG_EDITOR_BRIDGE__.apiFetch(
      "/api/jobs/job-r/pause", { method: "POST" }
    );
  } catch (err) {
    got409 = Boolean(err && err.status === 409);
  }
  await flush();
  assert.strictEqual(got409, true);
  assert.strictEqual(
    env3.getEl("live-status-label").textContent,
    "Status: COMPLETED",
    "P2-11: 409 resync must update DOM via applyJobSnapshot(matching)"
  );
  assert.strictEqual(env3.getEl("live-progress-pct").textContent, "100%");
  assert.strictEqual(
    summaryFetched3, true, "P2-11: 409 resync to completed must load Step 4 summary"
  );
  assert.strictEqual(sseSignal3 && sseSignal3.aborted, true, "P2-11: SSE aborted on terminal 409");

  // ── Probe 4 (P2-3 Codex + P2-12): #btn-bc-load-job dirty race, artifactsDirty, SSE abort ──
  let editorOpen4 = false;
  let editorDirty4 = false;
  let dirtyArtifacts4 = false;
  let editorClosedCalls4 = 0;
  let confirmCalls4 = 0;
  let confirmResult4 = false;
  let markArtifactsCleanCalls4 = 0;
  let liveSseSignal4 = null;
  let holdNextJobGet = null;
  let nextJobGets = 0;

  const env4 = bootApp({
    fetchImpl: async (url, opts) => {
      const u = String(url);
      if (u === "/api/jobs/job-live") {
        return {
          ok: true, status: 200,
          json: async () => ({
            job_id: "job-live", scan_id: "s1", status: "running", progress_percent: 30,
            total_units: 5, completed_units: 1, event_seq: 1, recent_events: [],
          }),
        };
      }
      if (u.includes("/api/jobs/job-live/events")) {
        liveSseSignal4 = opts && opts.signal ? opts.signal : null;
        return { ok: true, status: 200, body: makeSseStream().body };
      }
      if (u === "/api/jobs/job-term") {
        nextJobGets += 1;
        if (nextJobGets === 1) {
          return new Promise((res) => {
            holdNextJobGet = () => res({
              ok: true, status: 200,
              json: async () => ({
                job_id: "job-term", scan_id: "s1", status: "completed", progress_percent: 100,
                total_units: 5, completed_units: 5, event_seq: 2, recent_events: [],
              }),
            });
          });
        }
        return {
          ok: true, status: 200,
          json: async () => ({
            job_id: "job-term", scan_id: "s1", status: "completed", progress_percent: 100,
            total_units: 5, completed_units: 5, event_seq: 2, recent_events: [],
          }),
        };
      }
      if (u.includes("/summary")) {
        return {
          ok: true, status: 200,
          json: async () => ({ total_units: 5, translated_units: 5 }),
        };
      }
      return { ok: true, status: 200, json: async () => ({ providers: {}, items: [] }) };
    },
  });
  await flush();
  env4.sandbox.window.LokaEditor = {
    isOpen: () => editorOpen4,
    hasDirtyTextareaDraft: () => editorDirty4,
    hasDirtyArtifacts: () => dirtyArtifacts4,
    hasUnsavedChanges: () => editorOpen4 && editorDirty4,
    markArtifactsClean: () => { dirtyArtifacts4 = false; markArtifactsCleanCalls4 += 1; },
    confirmDiscardDraftIfNeeded: async () => { confirmCalls4 += 1; return confirmResult4; },
    closeForNavigation: () => { editorOpen4 = false; editorClosedCalls4 += 1; return null; },
  };

  env4.fireBc({ type: "job", jobId: "job-live" });
  await flush();
  assert.ok(liveSseSignal4 && !liveSseSignal4.aborted, "job-live SSE should be active");

  // Open clean editor (with dirtyArtifacts from prior save), trigger broadcast for job-term.
  editorOpen4 = true;
  editorDirty4 = false;
  dirtyArtifacts4 = true;
  editorClosedCalls4 = 0;
  env4.getEl("editor-textarea").value = "saved";
  env4.fireBc({ type: "job", jobId: "job-term" });
  await flush();
  env4.getEl("btn-bc-load-job").dispatch("click");
  await flush();
  assert.ok(holdNextJobGet, "GET /api/jobs/job-term should be in-flight");
  assert.strictEqual(confirmCalls4, 0, "clean editor should not prompt before GET");

  // User starts typing while GET is in-flight!
  editorDirty4 = true;
  env4.getEl("editor-textarea").value = "unsaved typing during GET";
  confirmResult4 = false;
  holdNextJobGet();
  await flush();

  assert.strictEqual(
    confirmCalls4,
    1,
    "P2-3: must re-check dirty state after GET resolves and prompt user"
  );
  assert.strictEqual(editorClosedCalls4, 0, "P2-3: cancelling must NOT close editor");
  assert.strictEqual(
    env4.sandbox.window.__LOKARPG_EDITOR_BRIDGE__.getJobId(),
    "job-live",
    "P2-3: cancelling must NOT switch jobId"
  );
  assert.strictEqual(
    env4.getEl("bc-sync-banner").classList.contains("hidden"),
    false,
    "P2-3: banner must remain available after cancelling"
  );

  // Now user confirms discard and switches to completed job-term -> no double prompt,
  // artifactsDirty reset, and old live SSE controller MUST be aborted!
  confirmResult4 = true;
  env4.getEl("btn-bc-load-job").dispatch("click");
  await flush();
  assert.strictEqual(confirmCalls4, 2, "must not double-prompt when draft unchanged during GET");
  assert.strictEqual(editorClosedCalls4, 1);
  assert.strictEqual(env4.sandbox.window.__LOKARPG_EDITOR_BRIDGE__.getJobId(), "job-term");
  assert.ok(
    markArtifactsCleanCalls4 >= 1,
    "P2-12: markArtifactsClean must be called when switching job_id"
  );
  assert.strictEqual(
    liveSseSignal4.aborted,
    true,
    "P2-12: old sseController MUST be aborted even when switching to terminal completed job"
  );

  console.log("ALL_E2_APP_JS_PROBES_OK");
  process.exit(0);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    proc = subprocess.run(
        [node_bin, "-e", node_script, str(app_js)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "ALL_E2_APP_JS_PROBES_OK" in proc.stdout
