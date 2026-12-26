"""Wave 3D TDD tests: Frontend UX, A11y confirm modal, Glossary Drawer, F&R 409, and ID errors."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest

from lokarpg.web.job_manager import JobManager
from lokarpg.web.security import CredentialStore
from lokarpg.web.server import create_app

REPO_ROOT = Path(__file__).resolve().parents[1]
APP_JS = REPO_ROOT / "src" / "lokarpg" / "web" / "static" / "app.js"
EDITOR_JS = REPO_ROOT / "src" / "lokarpg" / "web" / "static" / "editor.js"
STYLES_CSS = REPO_ROOT / "src" / "lokarpg" / "web" / "static" / "styles.css"
INDEX_HTML = REPO_ROOT / "src" / "lokarpg" / "web" / "templates" / "index.html"
HEADERS = {"X-Local-Token": "w3d-tok", "Origin": "http://127.0.0.1:18470"}


@pytest.mark.anyio
async def test_pydantic_and_yaml_validation_errors_are_indonesian_and_safe() -> None:
    store = CredentialStore(environ={})
    jm = JobManager(credential_store=store)
    app = create_app(port=18470, session_token="w3d-tok", credential_store=store, job_manager=jm)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:18470",
    ) as client:
        # 1. Missing required field & invalid literal.
        r_missing = await client.post("/api/jobs", headers=HEADERS, json={"mode": "bogus"})
        assert r_missing.status_code == 422
        d_missing = r_missing.json()["detail"]
        assert "Field required" not in d_missing
        assert "Input should be" not in d_missing
        assert "wajib" in d_missing.lower() or "tidak valid" in d_missing.lower()

        # 2. String too short on F&R find.
        r_short = await client.post(
            "/api/jobs/job-x/units/replace-preview",
            headers=HEADERS,
            json={"find": ""},
        )
        assert r_short.status_code == 422
        d_short = r_short.json()["detail"]
        assert "String should have at least" not in d_short
        assert "minimal" in d_short.lower()

        # 3. Oversized YAML payload validator message must be Indonesian.
        big_yaml = "a: " + ("x" * 524_289)
        r_yaml = await client.post(
            "/api/jobs",
            headers=HEADERS,
            json={"scan_id": "s1", "mode": "free", "profile_yaml": big_yaml},
        )
        assert r_yaml.status_code == 422
        d_yaml = r_yaml.json()["detail"]
        assert "YAML payload exceeds" not in d_yaml
        assert "512" in d_yaml or "maksimal" in d_yaml.lower() or "melebihi" in d_yaml.lower()

        # 4. Secret in invalid body must NEVER echo back.
        r_sec = await client.post(
            "/api/credentials",
            headers=HEADERS,
            json={"provider": "invalid_prov", "api_key": "sk-supersecret1234567890abcdef"},
        )
        assert r_sec.status_code == 422
        assert "sk-supersecret1234567890abcdef" not in r_sec.text


def test_frontend_static_contracts_zero_window_confirm_and_csp_hygiene() -> None:
    app_src = APP_JS.read_text(encoding="utf-8")
    ed_src = EDITOR_JS.read_text(encoding="utf-8")
    css_src = STYLES_CSS.read_text(encoding="utf-8")
    html_src = INDEX_HTML.read_text(encoding="utf-8")

    # Zero window.confirm() calls anywhere in app.js or editor.js.
    assert "window.confirm" not in app_src
    assert "window.confirm" not in ed_src

    # Accessible confirm modal markup in index.html.
    for token in (
        'id="app-confirm-backdrop"',
        'id="app-confirm-modal"',
        'role="alertdialog"',
        'aria-modal="true"',
        'id="app-confirm-title"',
        'id="app-confirm-message"',
        'id="btn-app-confirm-cancel"',
        'id="btn-app-confirm-ok"',
    ):
        assert token in html_src, token

    # CSP & CSS hygiene preserved.
    assert not re.search(r"<[a-z][^>]*\sstyle\s*=", html_src, re.IGNORECASE)
    assert "#ffffff" not in css_src.lower()
    for src in (app_src, ed_src):
        for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", ".style.", "cssText", "eval("):
            assert sink not in src, sink

    # Dead `if (!resp.ok)` blocks removed from Glossary Drawer functions.
    drawer_slice = app_src[
        app_src.index("async function openGlossaryDrawer(") : app_src.index(
            "window.__LOKARPG_EDITOR_BRIDGE__"
        )
    ]
    assert "if (!resp.ok)" not in drawer_slice
    assert "profileTermsDirty" in app_src

    # loadJobSummary has AbortController & seq guard.
    sum_slice = app_src[app_src.index("async function loadJobSummary(") :][:1200]
    assert "AbortController" in sum_slice
    assert "summaryLoadSeq" in sum_slice


@pytest.mark.node
def test_node_probe_app_js_409_code_and_glossary_drawer_fixes() -> None:
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not available")

    probe = r"""
const fs = require("fs");
const assert = require("assert");
const code = fs.readFileSync(process.argv[1], "utf8");

function makeClassList(initial = []) {
  const set = new Set(initial);
  return {
    add: (...c) => c.forEach((x) => set.add(x)),
    remove: (...c) => c.forEach((x) => set.delete(x)),
    toggle: (c, f) => {
      const next = f === undefined ? !set.has(c) : Boolean(f);
      if (next) set.add(c); else set.delete(c);
      return next;
    },
    contains: (c) => set.has(c),
  };
}

function makeEl(id, extra = {}) {
  const attrs = Object.assign({}, extra.attrs || {});
  const listeners = {};
  const children = [];
  const el = {
    id,
    tagName: extra.tagName || "DIV",
    value: extra.value || "",
    textContent: "",
    className: "",
    disabled: false,
    inert: false,
    open: false,
    parentNode: null,
    children,
    options: [],
    dataset: extra.dataset || {},
    files: [],
    classList: makeClassList(extra.hidden ? ["hidden"] : []),
    get firstChild() { return children[0] || null; },
    setAttribute: (k, v) => { attrs[k] = String(v); },
    getAttribute: (k) => (k in attrs ? attrs[k] : null),
    removeAttribute: (k) => { delete attrs[k]; },
    addEventListener: (ev, fn) => { (listeners[ev] = listeners[ev] || []).push(fn); },
    click: async () => {
      const ev = { target: el, currentTarget: el, preventDefault() {}, stopPropagation() {} };
      for (const fn of (listeners.click || [])) await fn(ev);
    },
    focus: () => { global.document.activeElement = el; },
    select: () => {},
    remove: () => {},
    appendChild: (ch) => {
      ch.parentNode = el;
      children.push(ch);
      if (el.tagName === "SELECT") el.options.push(ch);
      return ch;
    },
    removeChild: (ch) => {
      const idx = children.indexOf(ch);
      if (idx >= 0) children.splice(idx, 1);
      ch.parentNode = null;
      return ch;
    },
    append: (...nodes) =>
      nodes.forEach((n) => el.appendChild(typeof n === "string" ? makeEl("") : n)),
    replaceChildren: (...nodes) => { children.length = 0; el.append(...nodes); },
    contains: (target) => {
      let cur = target;
      while (cur) {
        if (cur === el) return true;
        cur = cur.parentNode;
      }
      return false;
    },
    closest: (sel) => {
      if (sel === ".hidden") {
        let cur = el;
        while (cur) {
          if (cur.classList && cur.classList.contains("hidden")) return cur;
          cur = cur.parentNode;
        }
      }
      return null;
    },
    querySelectorAll: (sel) => {
      const out = [];
      function walk(node) {
        for (const ch of (node.children || [])) {
          const tag = (ch.tagName || "").toLowerCase();
          const hasTab = sel.includes("[tabindex]") && ch.getAttribute("tabindex") !== null;
          if (sel.includes(tag) || hasTab) {
            out.push(ch);
          }
          walk(ch);
        }
      }
      walk(el);
      return out;
    },
    querySelector: () => null,
    getBoundingClientRect: () => ({ top: 10 }),
  };
  return el;
}

const ids = {};
const hiddenInit = new Set([
  "glossary-drawer", "glossary-drawer-backdrop", "glossary-drawer-error",
  "glossary-drawer-dirty", "panel-glossary-chars",
  "app-confirm-modal", "app-confirm-backdrop", "global-alert",
]);
function getOrCreateEl(id) {
  if (!ids[id]) {
    ids[id] = makeEl(id, {
      tagName: id.startsWith("btn-") ? "BUTTON" : "DIV",
      hidden: hiddenInit.has(id),
    });
  }
  return ids[id];
}

// Build minimal DOM hierarchy for drawer focus trap & inert test.
const headerEl = makeEl("hdr", { tagName: "HEADER" });
const mainEl = makeEl("mn", { tagName: "MAIN" });
const drawerEl = getOrCreateEl("glossary-drawer");
drawerEl.setAttribute("tabindex", "-1");
const panelTerms = getOrCreateEl("panel-glossary-terms");
const termsTbody = getOrCreateEl("glossary-terms-tbody");
panelTerms.appendChild(termsTbody);
const panelChars = getOrCreateEl("panel-glossary-chars");
const charsTbody = getOrCreateEl("glossary-chars-tbody");
panelChars.appendChild(charsTbody);
const btnClose = getOrCreateEl("btn-glossary-drawer-close");
const btnApply = getOrCreateEl("btn-glossary-drawer-apply");
drawerEl.append(btnClose, panelTerms, panelChars, btnApply);

const openTrigger = makeEl("btn-open-glossary-drawer-rules", { tagName: "BUTTON" });
const docListeners = {};
global.window = {
  __LOCAL_TOKEN__: "tok",
  localStorage: { getItem: () => null, setItem: () => {} },
  sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  setTimeout,
  clearTimeout,
  setInterval: () => 1,
  clearInterval: () => {},
  matchMedia: () => ({ matches: false }),
};
global.document = {
  activeElement: null,
  documentElement: { dataset: {} },
  getElementById: (id) => getOrCreateEl(id),
  querySelector: (sel) => (sel === "header" ? headerEl : sel === "main" ? mainEl : null),
  querySelectorAll: (sel) => {
    if (sel === ".btn-open-glossary-drawer") return [openTrigger];
    if (sel.includes("header") && sel.includes("main")) return [headerEl, mainEl];
    return [];
  },
  createElement: (tag) => makeEl("", { tagName: tag.toUpperCase() }),
  addEventListener: (ev, fn) => { (docListeners[ev] = docListeners[ev] || []).push(fn); },
  body: {
    classList: makeClassList(),
    appendChild: () => {},
    children: [headerEl, mainEl, drawerEl],
  },
  visibilityState: "visible",
};
global.BroadcastChannel = undefined;

let resyncCalls = 0;
let serializeCalls = [];
let failProfileSerialize = false;
global.fetch = async (url, init) => {
  if (url === "/api/jobs/stale-test") {
    return {
      ok: false,
      status: 409,
      json: async () => ({ detail: "Stale preview", code: "replace_preview_stale" }),
    };
  }
  if (url === "/api/jobs/conflict-test") {
    return { ok: false, status: 409, json: async () => ({ detail: "Job busy" }) };
  }
  if (url === "/api/glossary/parse") {
    return {
      ok: true, status: 200,
      json: async () => ({
        glossary: [
          {
            source: "Hero",
            target: "Pahlawan",
            mode: "translate",
            origin: "profile",
            category: "Role",
          },
        ],
        characters: [],
        meta: { game_title: "Test" },
      }),
    };
  }
  if (url === "/api/glossary/serialize") {
    const body = JSON.parse(init.body);
    serializeCalls.push(body.target);
    if (body.target === "profile" && failProfileSerialize) {
      return { ok: false, status: 400, json: async () => ({ detail: "Profil YAML rusak" }) };
    }
    return { ok: true, status: 200, json: async () => ({ changed: true, yaml: "ok: true\n" }) };
  }
  if (url === "/api/jobs") {
    resyncCalls += 1;
    return { ok: true, status: 200, json: async () => [] };
  }
  return { ok: true, status: 200, json: async () => ({}) };
};

eval(code);

(async () => {
  for (const fn of (docListeners.DOMContentLoaded || [])) await fn();
  await new Promise((r) => setTimeout(r, 20));
  const bridge = global.window.__LOKARPG_EDITOR_BRIDGE__;
  assert(bridge && typeof bridge.apiFetch === "function");

  // 1. 409 replace_preview_stale attaches err.code and skips resync!
  resyncCalls = 0;
  let staleErr = null;
  try {
    await bridge.apiFetch("/api/jobs/stale-test");
  } catch (e) {
    staleErr = e;
  }
  assert(staleErr && staleErr.status === 409 && staleErr.code === "replace_preview_stale");
  assert.strictEqual(resyncCalls, 0, "replace_preview_stale must NOT trigger activeResyncHandler");

  // Generic 409 DOES trigger resync.
  let genericErr = null;
  try {
    await bridge.apiFetch("/api/jobs/conflict-test");
  } catch (e) {
    genericErr = e;
  }
  assert(genericErr && genericErr.status === 409);
  assert(resyncCalls >= 1, "generic 409 should trigger activeResyncHandler");

  // 2. Open Glossary Drawer -> header/main inert, Shift+Tab focuses last visible button.
  await openTrigger.click();
  await new Promise((r) => setTimeout(r, 20));
  assert.strictEqual(headerEl.inert, true);
  assert.strictEqual(mainEl.inert, true);
  assert.strictEqual(global.document.activeElement, drawerEl);

  for (const fn of (docListeners.keydown || [])) {
    fn({ key: "Tab", shiftKey: true, isComposing: false, preventDefault() {} });
  }
  assert.strictEqual(
    global.document.activeElement,
    btnApply,
    "Shift+Tab from drawer must focus last focusable"
  );

  // 3. Delete profile term -> profileTermsDirty -> Apply serializes custom_glossary + profile.
  const rowTr = termsTbody.children[0];
  assert(rowTr, "expected parsed term row");
  const delBtn = rowTr.children[4].children[0];
  await delBtn.click();

  // First test partial-save failure: custom_glossary succeeds, profile fails -> shows real detail!
  failProfileSerialize = true;
  serializeCalls = [];
  await btnApply.click();
  await new Promise((r) => setTimeout(r, 20));
  assert.deepStrictEqual(serializeCalls, ["custom_glossary", "profile"]);
  assert.strictEqual(ids["glossary-drawer-error"].textContent, "Profil YAML rusak");
  assert(!ids["glossary-drawer-error"].classList.contains("hidden"));
  assert(ids["global-alert-text"].textContent.includes("aturan tokoh gagal"));

  // Retry Apply with profile succeeding -> closes drawer and clears inert!
  failProfileSerialize = false;
  serializeCalls = [];
  await btnApply.click();
  await new Promise((r) => setTimeout(r, 20));
  assert.deepStrictEqual(serializeCalls, ["profile"]);
  assert.strictEqual(headerEl.inert, false);
  assert.strictEqual(mainEl.inert, false);
  process.exit(0);
})().catch((err) => { console.error(err); process.exit(1); });
"""
    proc = subprocess.run(
        [node_bin, "-e", probe, str(APP_JS)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"app.js probe failed:\n{proc.stdout}\n{proc.stderr}"


@pytest.mark.node
def test_node_probe_editor_js_reset_gate_fr409_pagination_clamp_and_confirm() -> None:
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not available")

    probe = r"""
const fs = require("fs");
const assert = require("assert");
const code = fs.readFileSync(process.argv[1], "utf8");

function makeClassList(initial = []) {
  const set = new Set(initial);
  return {
    add: (...c) => c.forEach((x) => set.add(x)),
    remove: (...c) => c.forEach((x) => set.delete(x)),
    toggle: (c, f) => {
      const next = f === undefined ? !set.has(c) : Boolean(f);
      if (next) set.add(c); else set.delete(c);
      return next;
    },
    contains: (c) => set.has(c),
  };
}

function makeEl(id, extra = {}) {
  const attrs = Object.assign({}, extra.attrs || {});
  const listeners = {};
  const children = [];
  const el = {
    id,
    tagName: extra.tagName || "DIV",
    value: extra.value || "",
    textContent: "",
    className: "",
    disabled: false,
    checked: false,
    children,
    options: [],
    dataset: extra.dataset || {},
    classList: makeClassList(extra.hidden ? ["hidden"] : []),
    setAttribute: (k, v) => { attrs[k] = String(v); },
    getAttribute: (k) => (k in attrs ? attrs[k] : null),
    removeAttribute: (k) => { delete attrs[k]; },
    addEventListener: (ev, fn) => { (listeners[ev] = listeners[ev] || []).push(fn); },
    click: async () => {
      const ev = { target: el, currentTarget: el, preventDefault() {}, stopPropagation() {} };
      for (const fn of (listeners.click || [])) await fn(ev);
    },
    focus: () => {},
    select: () => {},
    appendChild: (ch) => { children.push(ch); return ch; },
    append: (...nodes) => nodes.forEach((n) => children.push(n)),
    replaceChildren: (...nodes) => { children.length = 0; children.push(...nodes); },
    querySelector: (sel) => {
      function walk(node) {
        for (const ch of (node.children || [])) {
          if (sel === "textarea.editor-textarea" && ch.tagName === "TEXTAREA") return ch;
          const found = walk(ch);
          if (found) return found;
        }
        return null;
      }
      return walk(el);
    },
    querySelectorAll: (sel) => {
      const out = [];
      function walk(node) {
        for (const ch of (node.children || [])) {
          if (sel === "button" && ch.tagName === "BUTTON") out.push(ch);
          walk(ch);
        }
      }
      walk(el);
      return out;
    },
  };
  return el;
}

const ids = {};
function getOrCreateEl(id) {
  if (!ids[id]) ids[id] = makeEl(id, { tagName: id.startsWith("btn-") ? "BUTTON" : "DIV" });
  return ids[id];
}

const docListeners = {};
global.document = {
  getElementById: (id) => getOrCreateEl(id),
  querySelectorAll: () => [],
  createElement: (tag) => makeEl("", { tagName: tag.toUpperCase() }),
  addEventListener: (ev, fn) => { (docListeners[ev] = docListeners[ev] || []).push(fn); },
};

const unitsData = [
  {
    unit_id: "u-xlsx",
    index: 0,
    file_name: "Map001.json",
    location: "loc1",
    bucket: "DIALOGUE",
    speaker: "Hero",
    source_text: "Hello",
    translated_text: "Halo Excel",
    machine_text: "Halo MT",
    origin: "human_edit",
    status: "edited",
    has_unit_override: false,
    source_tier: "manual_xlsx",
    base_text: "Halo Excel",
    base_tier: "manual_xlsx",
    qa_flags: [],
    tags: [],
    line_count: 1,
    max_lines: 4,
    line_overflow: false,
  },
  {
    unit_id: "u-repair",
    index: 1,
    file_name: "Map001.json",
    location: "loc2",
    bucket: "DIALOGUE",
    speaker: "Hero",
    source_text: "World",
    translated_text: "Edit Manual",
    machine_text: "Dunia MT",
    origin: "human_edit",
    status: "edited",
    has_unit_override: true,
    source_tier: "unit_manual",
    base_text: "Dunia AI Repair",
    base_tier: "ai_repair",
    qa_flags: [],
    tags: [],
    line_count: 1,
    max_lines: 4,
    line_overflow: false,
  },
];

let applyBodies = [];
let unitsRequests = [];
let simulateShrinkAfterPage2 = false;
let confirmModalCalls = 0;

global.window = {
  setTimeout,
  clearTimeout,
  __LOKARPG_EDITOR_BRIDGE__: {
    getJobId: () => "job-ed-1",
    getSourceLang: () => "en",
    openConfirmModal: async () => {
      confirmModalCalls += 1;
      return true;
    },
    apiFetch: async (url, opts) => {
      if (url.includes("/units/replace-preview")) {
        return {
          ok: true,
          json: async () => ({
            match_count: 1,
            unit_count: 1,
            preview_hash: "deadbeef1234",
            samples: [
              {
                unit_id: "u-repair",
                file_name: "Map001.json",
                before: "Edit Manual",
                after: "Edit Baru",
              },
            ],
          }),
        };
      }
      if (url.includes("/units/replace-apply")) {
        applyBodies.push(JSON.parse(opts.body));
        const err = new Error("Pratinjau ganti massal sudah kedaluwarsa.");
        err.status = 409;
        err.code = "replace_preview_stale";
        throw err;
      }
      if (url.includes("/units?")) {
        unitsRequests.push(url);
        const isOffset100 = url.includes("offset=100");
        if (simulateShrinkAfterPage2 && isOffset100) {
          return {
            ok: true,
            json: async () => ({
              units: [],
              total_filtered: 2,
              limit: 100,
              offset: 100,
              files: [],
              summary: {
              total: 2,
              translated: 2,
              edited: 2,
              flagged: 0,
              quarantined: 0,
              artifacts_dirty: false,
              can_undo_batch: false,
            },
              qa_flag_counts: {},
            }),
          };
        }
        return {
          ok: true,
          json: async () => ({
            units: unitsData,
            total_filtered: simulateShrinkAfterPage2 ? 2 : 120,
            limit: 100,
            offset: isOffset100 ? 100 : 0,
            files: [],
            summary: {
              total: 2,
              translated: 2,
              edited: 2,
              flagged: 0,
              quarantined: 0,
              artifacts_dirty: false,
              can_undo_batch: false,
            },
            qa_flag_counts: {},
          }),
        };
      }
      return { ok: true, json: async () => ({}) };
    },
    onClose: () => {},
    triggerPatchDownload: async () => {},
  },
};

eval(code);

(async () => {
  for (const fn of (docListeners.DOMContentLoaded || [])) fn();
  await ids["btn-open-editor"].click();
  await new Promise((r) => setTimeout(r, 25));

  const listEl = ids["editor-unit-list"];
  assert.strictEqual(listEl.children.length, 2);

  // 1. Open u-xlsx (has_unit_override=false) -> NO Reset button!
  const uXlsxBtns = listEl.children[0].querySelectorAll("button");
  const uXlsxPreview = uXlsxBtns[uXlsxBtns.length - 1];
  await uXlsxPreview.click();
  const activeBtns1 = listEl.children[0].querySelectorAll("button").map((b) => b.textContent);
  assert(
    !activeBtns1.some((t) => t.startsWith("Reset")),
    `Unexpected Reset button on non-override unit: ${activeBtns1}`
  );

  // 2. Open u-repair (has_unit_override=true, base_tier="ai_repair") -> dynamic Reset label.
  const uRepairBtns = listEl.children[1].querySelectorAll("button");
  const uRepairPreview = uRepairBtns[uRepairBtns.length - 1];
  await uRepairPreview.click();
  const activeBtns2 = listEl.children[1].querySelectorAll("button").map((b) => b.textContent);
  assert(
    activeBtns2.includes("Reset ke Perbaikan AI"),
    `Expected dynamic reset label, got: ${activeBtns2}`
  );

  // 3. Modify textarea to create dirty draft -> confirmDiscardDraftIfNeeded calls modal.
  const ta = listEl.querySelector("textarea.editor-textarea");
  assert(ta);
  ta.value = "Draft belum disimpan";
  const okDiscard = await global.window.LokaEditor.confirmDiscardDraftIfNeeded();
  assert.strictEqual(okDiscard, true);
  assert.strictEqual(confirmModalCalls, 1);

  // 4. F&R preview stores hash, apply sends expected_preview_hash, 409 clears preview.
  ta.value = "Edit Manual";
  ids["editor-replace-find"].value = "Manual";
  ids["editor-replace-with"].value = "Baru";
  await ids["btn-editor-replace-preview"].click();
  await new Promise((r) => setTimeout(r, 25));
  await ids["btn-editor-replace-apply"].click();
  await new Promise((r) => setTimeout(r, 25));
  assert.strictEqual(applyBodies.length, 1);
  assert.strictEqual(applyBodies[0].expected_preview_hash, "deadbeef1234");
  assert(
    ids["editor-replace-preview-box"].classList.contains("hidden"),
    "409 stale must clear preview"
  );

  // 5. Pagination clamp: go to page 2 while total_filtered shrinks to 2 -> clamps to page 1.
  simulateShrinkAfterPage2 = true;
  unitsRequests = [];
  await ids["btn-editor-next"].click();
  await new Promise((r) => setTimeout(r, 30));
  assert(unitsRequests.some((u) => u.includes("offset=100")));
  assert(
    unitsRequests.some((u) => u.includes("offset=0")),
    `Expected clamped re-fetch at offset=0, got: ${unitsRequests}`
  );
  assert(
    ids["editor-page-info"].textContent.startsWith("Halaman 1 / 1"),
    `Got: ${ids["editor-page-info"].textContent}`
  );
  process.exit(0);
})().catch((err) => { console.error(err); process.exit(1); });
"""
    proc = subprocess.run(
        [node_bin, "-e", probe, str(EDITOR_JS)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"editor.js probe failed:\n{proc.stdout}\n{proc.stderr}"


def test_w5d_frontend_modal_inert_untranslated_offset_and_glossary_debounce() -> None:
    app_src = APP_JS.read_text(encoding="utf-8")
    ed_src = EDITOR_JS.read_text(encoding="utf-8")
    css_src = STYLES_CSS.read_text(encoding="utf-8")

    # 1. Confirm modal click outside card closes modal (not blocked by z-index 221 wrapper).
    modal_css = css_src[css_src.index(".confirm-modal {") :][:250]
    assert "pointer-events: none" in modal_css and "ev.target === confirmModalEl" in app_src

    # 2. syncBackgroundInert covers stepper nav and active config bar.
    assert 'querySelectorAll("header, nav.stepper, #active-config-bar, main")' in app_src

    # 3. editor.js resets offset=0 when total_filtered === 0.
    assert "nextTotal === 0" in ed_src and "editorState.offset = 0" in ed_src

    # 4. editor.js handles base_tier === 'untranslated' distinctly.
    assert 'case "untranslated":' in ed_src

    # 5. Glossary search debounces input, clears timer on close, and renders only active tab.
    assert "clearTimeout(" in app_src and "glossarySearchTimer" in app_src
    drawer_tables_slice = app_src[app_src.index("function renderGlossaryDrawerTables(") :][:300]
    assert "activeTab" in drawer_tables_slice
