from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "src" / "lokarpg" / "web" / "static" / "app.js"
EDITOR_JS = ROOT / "src" / "lokarpg" / "web" / "static" / "editor.js"
STYLES_CSS = ROOT / "src" / "lokarpg" / "web" / "static" / "styles.css"
INDEX_HTML = ROOT / "src" / "lokarpg" / "web" / "templates" / "index.html"


def _run_node(script: str, *args: str) -> subprocess.CompletedProcess[str]:
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not available in PATH")
    return subprocess.run(
        [node_bin, "-e", script, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
        check=False,
    )


def _contrast_ratio(hex_a: str, hex_b: str) -> float:
    def _lum(hx: str) -> float:
        h = hx.lstrip("#")
        vals = [int(h[i : i + 2], 16) / 255.0 for i in (0, 2, 4)]
        lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in vals]
        return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]

    la, lb = _lum(hex_a), _lum(hex_b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


def test_editor_label_dedup_and_no_forbidden_dom_apis() -> None:
    app_src = APP_JS.read_text(encoding="utf-8")
    ed_src = EDITOR_JS.read_text(encoding="utf-8")

    for name, src in (("app.js", app_src), ("editor.js", ed_src)):
        for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", ".style."):
            assert forbidden not in src, f"{forbidden!r} found in {name}"

    qa_block = re.search(r"const QA_FLAG_LABELS = \{([^}]+)\};", app_src)
    assert qa_block is not None
    qa_keys = re.findall(r"^\s*(qa_[a-z0-9_]+)\s*:", qa_block.group(1), re.MULTILINE)
    assert len(qa_keys) >= 20
    for key in qa_keys:
        assert f"{key}:" not in ed_src, f"Duplicate label key {key!r} left in editor.js"

    for ed_key in ("editor_line_overflow", "editor_double_space", "editor_unbalanced_brackets"):
        assert f"{ed_key}:" in ed_src
    assert "getQaFlagLabels" in app_src


@pytest.mark.node
def test_editor_close_for_navigation_dirty_artifacts_and_triage_pills() -> None:
    script = r"""
const assert = require("assert");
const fs = require("fs");
const editorPath = process.argv[1];
const elements = {};
function makeEl(id, tag = "div") {
  const classes = new Set();
  const attrs = {};
  const listeners = {};
  const el = {
    id,
    tagName: tag.toUpperCase(),
    value: "",
    textContent: "",
    title: "",
    disabled: false,
    hidden: false,
    checked: false,
    rows: 0,
    dataset: {},
    children: [],
    className: "",
    classList: {
      add: (...c) => c.forEach((x) => classes.add(x)),
      remove: (...c) => c.forEach((x) => classes.delete(x)),
      toggle: (c, force) => {
        const next = force === undefined ? !classes.has(c) : Boolean(force);
        if (next) classes.add(c); else classes.delete(c);
        return next;
      },
      contains: (c) => classes.has(c),
    },
    setAttribute: (k, v) => { attrs[k] = String(v); },
    getAttribute: (k) => (k in attrs ? attrs[k] : null),
    addEventListener: (ev, fn) => { (listeners[ev] = listeners[ev] || []).push(fn); },
    append: (...n) => { el.children.push(...n); },
    appendChild: (n) => { el.children.push(n); },
    replaceChildren: (...n) => { el.children = n; },
    querySelector: (sel) => {
      if (sel === "textarea.editor-textarea") {
        const stack = [...el.children];
        while (stack.length) {
          const cur = stack.shift();
          if (cur && cur.tagName === "TEXTAREA") return cur;
          if (cur && Array.isArray(cur.children)) stack.push(...cur.children);
        }
      }
      return null;
    },
    querySelectorAll: () => [],
    focus: () => {},
    click: async () => { for (const fn of (listeners.click || [])) await fn({}); },
  };
  return el;
}
[
  "btn-open-editor", "btn-editor-back", "btn-editor-rebuild-download",
  "result-summary-view", "result-editor-view", "editor-file-list",
  "editor-unit-list", "editor-flag-filter", "editor-dirty-badge",
  "btn-editor-prev", "btn-editor-next", "editor-page-info",
  "btn-editor-undo", "btn-editor-reset-scope", "editor-reset-confirm",
  "editor-reset-confirm-yes", "editor-reset-confirm-no",
  "btn-editor-flag-high", "btn-editor-flag-medium", "btn-editor-flag-low", "editor-feedback",
].forEach((id) => { elements[id] = makeEl(id); });
elements["btn-editor-flag-high"].dataset.flag = "__high__";
elements["btn-editor-flag-medium"].dataset.flag = "__medium__";
elements["btn-editor-flag-low"].dataset.flag = "__low__";
elements["result-editor-view"].classList.add("hidden");
elements["editor-reset-confirm"].classList.add("hidden");

const docListeners = {};
global.document = {
  getElementById: (id) => elements[id] || null,
  querySelectorAll: () => [],
  createElement: (tag) => makeEl("", tag),
  addEventListener: (ev, fn) => { (docListeners[ev] = docListeners[ev] || []).push(fn); },
};

const calls = [];
let resolveDeferredRebuild = null;
let downloads = 0;
let currentJobId = "job-1";
const rebuiltSummary = {
  coverage: {
    translated_percent: 100,
    translated_units: 1,
    total_units: 1,
    qa_flagged_count: 3,
    qa_high_count: 1,
    qa_medium_count: 1,
    qa_low_count: 1,
    quarantined_count: 0,
    mapinfos_untouched: true,
    untouched_logic_total: 0,
    quarantined_items: [],
  },
  qa_flagged_items: [],
  preview_samples: [],
};

global.window = {
  setTimeout,
  clearTimeout,
  confirm: () => true,
  __LOKARPG_EDITOR_BRIDGE__: {
    getJobId: () => currentJobId,
    getSourceLang: () => "en",
    getQaFlagLabels: () => ({
      qa_tag_leak: "Kode shared dari app.js",
      qa_glossary_mismatch: "Istilah tidak sesuai kamus",
      qa_adj_sekali_warning: "Terlalu sering memakai kata \"sekali\"",
    }),
    getQaFlagSeverities: () => ({
      qa_tag_leak: "high",
      qa_glossary_mismatch: "medium",
      qa_adj_sekali_warning: "low",
    }),
    apiFetch: async (url, opts = {}) => {
      calls.push({ url, method: opts.method || "GET" });
      if (url.endsWith("/rebuild")) {
        if (resolveDeferredRebuild) {
          return new Promise((resolve) => {
            resolveDeferredRebuild = () =>
              resolve({
                ok: true,
                json: async () => ({ artifacts_dirty: false, summary: rebuiltSummary }),
              });
          });
        }
        return {
          ok: true,
          json: async () => ({ artifacts_dirty: false, summary: rebuiltSummary }),
        };
      }
      if (url.includes("/undo-batch")) {
        return {
          ok: true,
          json: async () => ({ affected_count: 1, artifacts_dirty: true, can_undo_batch: false }),
        };
      }
      return {
        ok: true,
        json: async () => ({
          units: [
            {
              unit_id: "u1",
              index: 0,
              file_name: "Map001.json",
              location: "ev1",
              speaker: "NARRATOR",
              source_text: "Hello",
              translated_text: "Halo",
              machine_text: "Halo",
              origin: "machine",
              status: "flagged",
              qa_flags: ["qa_tag_leak"],
              tags: [],
              line_count: 1,
              max_lines: 4,
              line_overflow: false,
            },
            {
              unit_id: "u2",
              index: 1,
              file_name: "Map001.json",
              location: "ev2",
              speaker: "NARRATOR",
              source_text: "Potion",
              translated_text: "Obat",
              machine_text: "Obat",
              origin: "machine",
              status: "flagged",
              qa_flags: ["qa_glossary_mismatch"],
              tags: [],
              line_count: 1,
              max_lines: 4,
              line_overflow: false,
            },
            {
              unit_id: "u3",
              index: 2,
              file_name: "Map001.json",
              location: "ev3",
              speaker: "NARRATOR",
              source_text: "Very cold",
              translated_text: "Dingin sekali",
              machine_text: "Dingin sekali",
              origin: "machine",
              status: "flagged",
              qa_flags: ["qa_adj_sekali_warning"],
              tags: [],
              line_count: 1,
              max_lines: 4,
              line_overflow: false,
            },
          ],
          files: [],
          total_filtered: 3,
          qa_high_count: 1,
          qa_medium_count: 2,
          qa_low_count: 3,
          qa_flag_counts: {
            qa_tag_leak: 1,
            qa_glossary_mismatch: 2,
            qa_adj_sekali_warning: 3,
          },
          summary: {
            total: 3,
            translated: 3,
            edited: 0,
            flagged: 6,
            qa_high_count: 1,
            qa_medium_count: 2,
            qa_low_count: 3,
            quarantined: 0,
            artifacts_dirty: true,
            can_undo_batch: true,
          },
        }),
      };
    },
    triggerPatchDownload: async () => { downloads += 1; },
    syncCustomSelect: () => {},
    onClose: () => {},
  },
};

eval(fs.readFileSync(editorPath, "utf8"));

(async () => {
  for (const fn of (docListeners.DOMContentLoaded || [])) await fn();
  await elements["btn-open-editor"].click();
  await new Promise((r) => setTimeout(r, 20));

  // Verify shared QA label from bridge is rendered on dropdown option.
  const opts = elements["editor-flag-filter"].children;
  const optValues = opts.map((o) => o.value);
  assert(optValues.includes(""), "missing all option");
  assert(optValues.includes("__any__"), "missing __any__ option");
  assert(optValues.includes("__high__"), "missing __high__ option");
  assert(optValues.includes("__medium__"), "missing __medium__ option");
  assert(optValues.includes("__low__"), "missing __low__ option");
  assert(optValues.includes("__none__"), "missing __none__ option");
  const tagOpt = opts.find((o) => o.value === "qa_tag_leak");
  assert(
    tagOpt && tagOpt.textContent.includes("Kode shared dari app.js"),
    `bad label: ${tagOpt && tagOpt.textContent}`
  );

  // Verify unit row border & mini-badge severity classes (high/medium/low).
  const findBadges = (node, acc = []) => {
    if (!node) return acc;
    if (String(node.className || "").includes("editor-mini-badge")) acc.push(node);
    for (const ch of (node.children || [])) findBadges(ch, acc);
    return acc;
  };
  const rows = elements["editor-unit-list"].children;
  assert.strictEqual(rows.length, 3, `expected 3 rows, got ${rows.length}`);
  assert(rows[0].classList.contains("is-flagged-high"), "u1 must have is-flagged-high");
  assert(
    findBadges(rows[0]).some((b) => String(b.className).includes("is-danger")),
    "u1 badge must have is-danger"
  );
  assert(rows[1].classList.contains("is-flagged-medium"), "u2 must have is-flagged-medium");
  assert(
    findBadges(rows[1]).some((b) => String(b.className).includes("is-warn")),
    "u2 badge must have is-warn"
  );
  assert(rows[2].classList.contains("is-flagged-low"), "u3 must have is-flagged-low");
  assert(
    findBadges(rows[2]).some((b) => String(b.className).includes("is-info")),
    "u3 badge must have is-info"
  );

  // Triage pill clicks filter and preserve selected value through renderFlagDropdown.
  assert.strictEqual(elements["btn-editor-flag-high"].textContent, "Tinggi (1)");
  assert.strictEqual(elements["btn-editor-flag-medium"].textContent, "Sedang (2)");
  assert.strictEqual(elements["btn-editor-flag-low"].textContent, "Rendah (3)");

  await elements["btn-editor-flag-high"].click();
  await new Promise((r) => setTimeout(r, 20));
  assert.strictEqual(elements["btn-editor-flag-high"].getAttribute("aria-pressed"), "true");
  assert.strictEqual(elements["editor-flag-filter"].value, "__high__");
  assert(
    calls.some((c) => c.url.includes("flag=__high__")),
    "expected flag=__high__ query"
  );

  await elements["btn-editor-flag-medium"].click();
  await new Promise((r) => setTimeout(r, 20));
  assert.strictEqual(elements["btn-editor-flag-medium"].getAttribute("aria-pressed"), "true");
  assert.strictEqual(elements["btn-editor-flag-high"].getAttribute("aria-pressed"), "false");
  assert.strictEqual(elements["editor-flag-filter"].value, "__medium__");
  assert(
    calls.some((c) => c.url.includes("flag=__medium__")),
    "expected flag=__medium__ query"
  );

  await elements["btn-editor-flag-low"].click();
  await new Promise((r) => setTimeout(r, 20));
  assert.strictEqual(elements["btn-editor-flag-low"].getAttribute("aria-pressed"), "true");
  assert.strictEqual(elements["btn-editor-flag-medium"].getAttribute("aria-pressed"), "false");
  assert.strictEqual(elements["editor-flag-filter"].value, "__low__");
  assert(
    calls.some((c) => c.url.includes("flag=__low__")),
    "expected flag=__low__ query"
  );

  await elements["btn-editor-flag-low"].click();
  await new Promise((r) => setTimeout(r, 20));
  assert.strictEqual(elements["btn-editor-flag-low"].getAttribute("aria-pressed"), "false");
  assert.strictEqual(elements["editor-flag-filter"].value, "");

  // hasDirtyArtifacts remains true even after closeForNavigation sets isOpen=false.
  assert.strictEqual(window.LokaEditor.hasDirtyArtifacts(), true);
  assert.strictEqual(window.LokaEditor.hasUnsavedChanges(), true);
  elements["editor-reset-confirm"].classList.remove("hidden");
  const ret1 = window.LokaEditor.closeForNavigation();
  assert.strictEqual(ret1, null);
  assert(
    elements["editor-reset-confirm"].classList.contains("hidden"),
    "reset confirm should hide"
  );
  assert.strictEqual(window.LokaEditor.hasUnsavedChanges(), false);
  assert.strictEqual(window.LokaEditor.hasDirtyArtifacts(), true);

  // Reopen, rebuild, then verify closeForNavigation returns summary once and clears it.
  await elements["btn-open-editor"].click();
  await new Promise((r) => setTimeout(r, 20));
  await elements["btn-editor-rebuild-download"].click();
  await new Promise((r) => setTimeout(r, 20));
  assert.strictEqual(downloads, 1);
  assert.strictEqual(window.LokaEditor.hasDirtyArtifacts(), false);
  const ret2 = window.LokaEditor.closeForNavigation();
  assert.deepStrictEqual(ret2, rebuiltSummary);
  assert.strictEqual(window.LokaEditor.closeForNavigation(), null);

  // In-flight rebuild superseded by closeForNavigation must not trigger download or mutate summary.
  await elements["btn-open-editor"].click();
  await new Promise((r) => setTimeout(r, 20));
  resolveDeferredRebuild = true;
  const rebuildPromise = elements["btn-editor-rebuild-download"].click();
  await new Promise((r) => setTimeout(r, 10));
  window.LokaEditor.closeForNavigation();
  assert.strictEqual(elements["btn-editor-rebuild-download"].disabled, false);
  if (typeof resolveDeferredRebuild === "function") resolveDeferredRebuild();
  await rebuildPromise;
  await new Promise((r) => setTimeout(r, 10));
  assert.strictEqual(downloads, 1, "stale rebuild must not trigger download");
  assert.strictEqual(window.LokaEditor.hasDirtyArtifacts(), true);

  // markArtifactsClean clears dirty flag externally.
  window.LokaEditor.markArtifactsClean();
  assert.strictEqual(window.LokaEditor.hasDirtyArtifacts(), false);
  process.exit(0);
})().catch((err) => { console.error(err); process.exit(1); });
"""
    proc = _run_node(script, str(EDITOR_JS))
    assert proc.returncode == 0, f"Node probe failed:\n{proc.stdout}\n{proc.stderr}"


@pytest.mark.node
def test_app_js_aria_label_breakdown_stale_zip_beforeunload_and_sse_404() -> None:
    script = r"""
const assert = require("assert");
const fs = require("fs");
const appPath = process.argv[1];
const ids = {};
const selects = [];
const downloadBtns = [];
const stepPills = [];
const winListeners = {};
const docListeners = {};

function makeEl(id = "", tag = "div") {
  const classes = new Set();
  const attrs = {};
  const listeners = {};
  const el = {
    id,
    tagName: tag.toUpperCase(),
    value: "",
    textContent: "",
    title: "",
    type: "",
    href: "",
    download: "",
    tabIndex: 0,
    disabled: false,
    hidden: false,
    checked: false,
    open: false,
    dataset: {},
    options: [],
    children: [],
    parentNode: null,
    nextSibling: null,
    className: "",
    classList: {
      add: (...c) => c.forEach((x) => classes.add(x)),
      remove: (...c) => c.forEach((x) => classes.delete(x)),
      toggle: (c, force) => {
        const next = force === undefined ? !classes.has(c) : Boolean(force);
        if (next) classes.add(c); else classes.delete(c);
        return next;
      },
      contains: (c) => classes.has(c),
    },
    setAttribute: (k, v) => { attrs[k] = String(v); },
    getAttribute: (k) => (k in attrs ? attrs[k] : null),
    addEventListener: (ev, fn) => { (listeners[ev] = listeners[ev] || []).push(fn); },
    append: (...n) => n.forEach((x) => el.appendChild(x)),
    appendChild: (n) => {
      if (n && typeof n === "object") n.parentNode = el;
      el.children.push(n);
      if (n && n.tagName === "OPTION") el.options.push(n);
    },
    insertBefore: (newNode, refNode) => {
      newNode.parentNode = el;
      const idx = el.children.indexOf(refNode);
      if (idx >= 0) el.children.splice(idx, 0, newNode);
      else el.children.push(newNode);
    },
    replaceChildren: (...n) => {
      el.children = [];
      el.options = [];
      n.forEach((x) => el.appendChild(x));
    },
    remove: () => {},
    focus: () => {},
    getBoundingClientRect: () => ({ top: 0, bottom: 0 }),
    click: async () => {
      for (const fn of (listeners.click || [])) await fn({ preventDefault: () => {} });
    },
    querySelector: () => null,
    querySelectorAll: () => [],
    closest: () => null,
  };
  return el;
}
const getOrCreate = (id) => {
  if (!ids[id]) ids[id] = makeEl(id);
  return ids[id];
};
[
  "step-1", "step-2", "step-3", "step-4", "alert-banner", "status-connection",
  "cov-percent", "cov-units", "cov-qa-flags", "cov-qa-breakdown", "cov-quarantined",
  "cov-mapinfos", "cov-logic", "cov-asset-note", "tbody-qa-flagged", "tbody-preview",
  "install-guide-box", "btn-import-xlsx", "input-import-xlsx", "editor-flag-filter",
  "editor-replace-scope", "result-editor-view", "result-summary-view",
  "live-stage-title", "live-stage-desc", "job-progress", "live-progress-pct",
  "live-status-label", "input-project-path", "btn-scan-path", "btn-start-free",
  "btn-start-hybrid", "btn-start-ai", "btn-job-cancel", "btn-job-pause", "btn-job-resume",
].forEach((id) => { ids[id] = makeEl(id); });

const flagParent = makeEl("flag-wrap");
ids["editor-flag-filter"].tagName = "SELECT";
ids["editor-flag-filter"].setAttribute("aria-label", "Filter catatan kualitas");
flagParent.appendChild(ids["editor-flag-filter"]);
selects.push(ids["editor-flag-filter"]);

const lblParent = makeEl("lbl-wrap");
ids["editor-replace-scope"].tagName = "SELECT";
ids["editor-replace-scope"].setAttribute("aria-labelledby", "ext-lbl");
lblParent.appendChild(ids["editor-replace-scope"]);
selects.push(ids["editor-replace-scope"]);

const dlZip = makeEl("btn-dl-zip", "button");
dlZip.dataset.artifact = "zip";
downloadBtns.push(dlZip);

const step2Pill = makeEl("pill-2", "button");
step2Pill.dataset.step = "2";
stepPills.push(step2Pill);

const fetchLog = [];
let dirtyFlag = true;
let markCleanCalls = 0;
let closeNavCalls = 0;
const navSummary = {
  coverage: {
    translated_percent: 100,
    translated_units: 4,
    total_units: 4,
    qa_flagged_count: 6,
    qa_high_count: 1,
    qa_medium_count: 2,
    qa_low_count: 3,
    quarantined_count: 0,
    mapinfos_untouched: true,
    untouched_logic_total: 0,
    quarantined_items: [],
  },
  qa_flagged_items: [],
  preview_samples: [],
};

global.document = {
  body: makeEl("body"),
  visibilityState: "visible",
  getElementById: (id) => getOrCreate(id),
  createElement: (tag) => makeEl("", tag),
  querySelector: () => null,
  querySelectorAll: (sel) => {
    if (sel === "select") return selects;
    if (sel === ".btn-download") return downloadBtns;
    if (sel === ".step-pill") return stepPills;
    return [];
  },
  addEventListener: (ev, fn) => { (docListeners[ev] = docListeners[ev] || []).push(fn); },
};

global.window = {
  setTimeout,
  clearTimeout,
  setInterval,
  clearInterval,
  sessionStorage: {
    _data: {},
    getItem: function (k) { return this._data[k] || null; },
    setItem: function (k, v) { this._data[k] = String(v); },
    removeItem: function (k) { delete this._data[k]; },
  },
  addEventListener: (ev, fn) => { (winListeners[ev] = winListeners[ev] || []).push(fn); },
  LokaEditor: {
    hasUnsavedChanges: () => false,
    hasDirtyArtifacts: () => dirtyFlag,
    markArtifactsClean: () => { markCleanCalls += 1; dirtyFlag = false; },
    closeForNavigation: () => { closeNavCalls += 1; return navSummary; },
  },
};
global.URL = {
  createObjectURL: () => "blob:test",
  revokeObjectURL: () => {},
};
global.AbortController = class {
  constructor() { this.signal = { aborted: false }; }
  abort() { this.signal.aborted = true; }
};
global.localStorage = window.sessionStorage;

global.fetch = async (url, opts = {}) => {
  fetchLog.push({ url, method: opts.method || "GET" });
  if (url === "/api/jobs") {
    return { ok: true, json: async () => [{ job_id: "job-99", status: "running" }] };
  }
  if (url === "/api/jobs/job-99") {
    return {
      ok: true,
      json: async () => ({
        job_id: "job-99",
        scan_id: "scan-99",
        status: "completed",
        mode: "free",
        free_engine: "google_free",
      }),
    };
  }
  if (url === "/api/scans/scan-99") {
    return { ok: false, status: 404, json: async () => ({ detail: "not found" }) };
  }
  if (url.endsWith("/summary")) {
    return {
      ok: true,
      json: async () => ({
        coverage: {
          translated_percent: 100,
          translated_units: 2,
          total_units: 2,
          qa_flagged_count: 4,
          quarantined_count: 1,
          mapinfos_untouched: true,
          untouched_logic_total: 0,
          quarantined_items: [
            {
              file_name: "Map002.json",
              location: "q1",
              reason: "layer1_token_mismatch; raw_newline_forbidden",
            },
          ],
        },
        qa_flagged_items: [
          { file_name: "Map001.json", location: "a", flags: ["qa_tag_leak"], translation_id: "x" },
          {
            file_name: "Map001.json",
            location: "b",
            flags: ["qa_glossary_mismatch"],
            translation_id: "y",
          },
          {
            file_name: "Map001.json",
            location: "c",
            flags: ["qa_adj_sekali_warning"],
            translation_id: "z",
          },
          {
            file_name: "Map001.json",
            location: "d",
            flags: ["fallback_per_segment"],
            translation_id: "w",
          },
        ],
        preview_samples: [],
      }),
    };
  }
  if (url.endsWith("/rebuild")) {
    return { ok: true, json: async () => ({ artifacts_dirty: false, summary: navSummary }) };
  }
  if (url.includes("/download/zip")) {
    return { ok: true, blob: async () => ({}) };
  }
  return { ok: true, json: async () => ({}) };
};

eval(fs.readFileSync(appPath, "utf8"));

(async () => {
  for (const fn of (docListeners.DOMContentLoaded || [])) await fn();
  await new Promise((r) => setTimeout(r, 40));

  // 1. Custom select copies aria-label / aria-labelledby when no <label for> exists.
  const findById = (root, targetId) => {
    if (!root) return null;
    if (root.id === targetId) return root;
    for (const ch of (root.children || [])) {
      const hit = findById(ch, targetId);
      if (hit) return hit;
    }
    return null;
  };
  const flagTrigger = findById(flagParent, "editor-flag-filter-trigger");
  assert(flagTrigger, "missing enhanced trigger for editor-flag-filter");
  assert.strictEqual(flagTrigger.getAttribute("aria-label"), "Filter catatan kualitas");
  const lblTrigger = findById(lblParent, "editor-replace-scope-trigger");
  assert(lblTrigger, "missing enhanced trigger for editor-replace-scope");
  assert.strictEqual(lblTrigger.getAttribute("aria-labelledby"), "ext-lbl");

  // 2. Bridge exposes getQaFlagLabels and getQaFlagSeverities without mutating source maps.
  const labels = window.__LOKARPG_EDITOR_BRIDGE__.getQaFlagLabels();
  assert(labels && labels.qa_tag_leak, "missing qa_tag_leak in bridge labels");
  assert.strictEqual(labels.qa_tag_leak, "Kode game bocor ke teks");
  assert.strictEqual(
    labels.qa_choice_condition_leak,
    "Kode syarat pilihan ikut tampil"
  );
  assert.strictEqual(
    labels.qa_forbidden_format,
    "Format penulisan tidak sesuai aturan"
  );
  assert.strictEqual(
    labels.qa_forbidden_word,
    "Mengandung kata yang dilarang"
  );
  assert.strictEqual(
    labels.qa_narrator_slang_warning,
    "Narasi terlalu santai / bahasa gaul"
  );
  assert.strictEqual(
    labels.qa_stiff_dialogue_formal_words_warning,
    "Dialog terasa agak formal/kaku"
  );
  assert.strictEqual(labels.qa_script_leak, "Aksara asing tersisa");
  assert.strictEqual(labels.qa_glued_escape_clitic, "Klitik menempel pada kode teks game");
  assert.strictEqual(labels.qa_cjk_punct_residual, "Tanda baca CJK/Jepang masih tersisa");
  assert.strictEqual(labels.qa_csv_formula_prefix, "Awalan formula spreadsheet di sel CSV");
  assert.strictEqual(Object.prototype.hasOwnProperty.call(labels, "layer1_token_mismatch"), false);
  const extraLabels = window.__LOKARPG_EDITOR_BRIDGE__.getExtraFlagLabels();
  assert.strictEqual(extraLabels.layer1_token_mismatch, "Kode kendali game tidak cocok");
  assert.strictEqual(extraLabels.command_skeleton_mismatch, "Struktur perintah event tidak cocok");
  const sevs = window.__LOKARPG_EDITOR_BRIDGE__.getQaFlagSeverities();
  assert.strictEqual(sevs.qa_tag_leak, "high");
  assert.strictEqual(sevs.qa_glued_escape_clitic, "high");
  assert.strictEqual(sevs.qa_forbidden_format, "medium");
  assert.strictEqual(sevs.qa_cjk_punct_residual, "medium");
  assert.strictEqual(sevs.qa_csv_formula_prefix, "medium");
  assert.strictEqual(sevs.qa_script_leak, "high");
  assert.strictEqual(sevs.qa_glossary_mismatch, "medium");
  assert.strictEqual(sevs.qa_adj_sekali_warning, "low");
  assert.strictEqual(sevs.qa_warning, "low");

  // 3. Fallback breakdown computes Tinggi/Sedang/Rendah while #cov-qa-flags stays pure integer.
  assert.strictEqual(ids["cov-qa-flags"].textContent, "4");
  assert.strictEqual(ids["cov-qa-breakdown"].textContent, "Tinggi: 1 · Sedang: 2 · Rendah: 1");

  // 3b. #tbody-qa-flagged renders severity badges with Indonesian labels and raw flag title.
  const qaRows = ids["tbody-qa-flagged"].children;
  assert.strictEqual(qaRows.length, 5, `expected 5 qa rows, got ${qaRows.length}`);
  const collectSpans = (node, acc = []) => {
    if (!node) return acc;
    if (node.tagName === "SPAN") acc.push(node);
    for (const ch of (node.children || [])) collectSpans(ch, acc);
    return acc;
  };
  const qReason = qaRows[0].children[2];
  assert(
    qReason.title.includes("layer1_token_mismatch") &&
      qReason.title.includes("raw_newline_forbidden"),
    `expected raw quarantine codes in title, got: ${qReason.title}`
  );
  const qBadges = collectSpans(qReason).filter((s) =>
    String(s.className).includes("qa-flag-badge")
  );
  assert(qBadges.length >= 2, `expected >=2 quarantine badges, got ${qBadges.length}`);
  qBadges.forEach((b) => {
    assert(String(b.className).includes("is-high"), `quarantine badge not high: ${b.className}`);
    assert(!/[a-z]+_[a-z]+/.test(b.textContent), `snake_case leaked: ${b.textContent}`);
  });
  const highBadges = collectSpans(qaRows[1].children[2]).filter((s) =>
    String(s.className).includes("qa-flag-badge is-high")
  );
  assert.strictEqual(highBadges.length, 1, "expected is-high badge for qa_tag_leak");
  const medBadges = collectSpans(qaRows[2].children[2]).filter((s) =>
    String(s.className).includes("qa-flag-badge is-medium")
  );
  assert.strictEqual(medBadges.length, 1, "expected is-medium badge for qa_glossary_mismatch");
  const lowBadges = collectSpans(qaRows[3].children[2]).filter((s) =>
    String(s.className).includes("qa-flag-badge is-low")
  );
  assert.strictEqual(lowBadges.length, 1, "expected is-low badge for qa_adj_sekali_warning");
  const fbBadges = collectSpans(qaRows[4].children[2]).filter((s) =>
    String(s.className).includes("qa-flag-badge")
  );
  assert.strictEqual(fbBadges.length, 1, "expected badge for fallback_per_segment");
  assert(
    !/[a-z]+_[a-z]+/.test(fbBadges[0].textContent),
    `snake_case leaked in fallback label: ${fbBadges[0].textContent}`
  );

  // 4. beforeunload fires when artifactsDirty=true even if hasUnsavedChanges()=false.
  let prevented = false;
  for (const fn of (winListeners.beforeunload || [])) {
    fn({ preventDefault: () => { prevented = true; }, returnValue: undefined });
  }
  assert.strictEqual(prevented, true, "beforeunload must warn when artifacts are dirty");

  // 5. Clicking download zip rebuilds first when artifactsDirty=true, then cleans dirty flag.
  fetchLog.length = 0;
  await dlZip.click();
  await new Promise((r) => setTimeout(r, 20));
  const rebuildIdx = fetchLog.findIndex((c) => c.url.endsWith("/rebuild"));
  const downloadIdx = fetchLog.findIndex((c) => c.url.includes("/download/zip"));
  assert(rebuildIdx >= 0 && downloadIdx > rebuildIdx, "expected rebuild before zip download");
  assert.strictEqual(markCleanCalls, 1);

  // After clean, beforeunload no longer blocks.
  prevented = false;
  for (const fn of (winListeners.beforeunload || [])) {
    fn({ preventDefault: () => { prevented = true; }, returnValue: undefined });
  }
  assert.strictEqual(prevented, false, "beforeunload should not warn once artifacts are clean");

  // 7. Navigating away from step 4 calls LokaEditor.closeForNavigation().
  const beforeNav = closeNavCalls;
  await step2Pill.click();
  await new Promise((r) => setTimeout(r, 10));
  assert(closeNavCalls > beforeNav, "expected closeForNavigation() on step change");
  // Also confirm navSummary explicit counts rendered cleanly.
  assert.strictEqual(ids["cov-qa-flags"].textContent, "6");
  assert.strictEqual(ids["cov-qa-breakdown"].textContent, "Tinggi: 1 · Sedang: 2 · Rendah: 3");
  process.exit(0);
})().catch((err) => { console.error(err); process.exit(1); });
"""
    proc = _run_node(script, str(APP_JS))
    assert proc.returncode == 0, f"Node probe failed:\n{proc.stdout}\n{proc.stderr}"


def test_app_js_sse_404_stops_ticker_and_guards_stale_errors() -> None:
    src = APP_JS.read_text(encoding="utf-8")
    idx = src.index("async function connectJobStream(")
    catch_idx = src.index("} catch (err) {", idx)
    catch_block = src[catch_idx : catch_idx + 900]
    assert "if (state.sseController !== ctrl || state.jobId !== jobId)" in catch_block
    assert "stopJobTicker();" in catch_block
    assert "state.jobId = null;" in catch_block
    assert "state.jobStatus = null;" in catch_block
    assert "applyUiLockState();" in catch_block


def test_html_and_css_progress_contrast_and_v042_qa_elements() -> None:
    html = INDEX_HTML.read_text(encoding="utf-8")
    css = STYLES_CSS.read_text(encoding="utf-8")

    assert 'id="cov-qa-breakdown"' in html
    assert 'id="btn-editor-flag-high"' in html
    assert 'id="btn-editor-flag-medium"' in html
    assert 'id="btn-editor-flag-low"' in html
    assert 'data-flag="__high__"' in html
    assert 'data-flag="__medium__"' in html
    assert 'data-flag="__low__"' in html
    assert "Tinggi" in html and "Sedang" in html and "Rendah" in html
    assert 'id="btn-editor-flag-critical"' not in html
    assert 'id="btn-editor-flag-style"' not in html

    light_block = re.search(r":root\s*\{([^}]+)\}", css)
    dark_block = re.search(r'\[data-theme="dark"\]\s*\{([^}]+)\}', css)
    media_dark_block = re.search(
        r"@media \(prefers-color-scheme: dark\)\s*\{\s*"
        r":root:not\(\[data-theme=\"light\"\]\)\s*\{([^}]+)\}",
        css,
    )
    assert light_block is not None and dark_block is not None and media_dark_block is not None

    def _tok(block: str, name: str) -> str:
        m = re.search(rf"{re.escape(name)}:\s*(#[0-9A-Fa-f]{{6}})", block)
        assert m is not None, f"Missing token {name}"
        return m.group(1)

    light_fill = _tok(light_block.group(1), "--accent-primary")
    light_track = _tok(light_block.group(1), "--progress-track")
    dark_fill = _tok(dark_block.group(1), "--accent-primary")
    dark_track = _tok(dark_block.group(1), "--progress-track")

    assert _contrast_ratio(light_fill, light_track) >= 3.0
    assert _contrast_ratio(dark_fill, dark_track) >= 4.97

    for label, blk in (
        ("light", light_block.group(1)),
        ("dark", dark_block.group(1)),
        ("media-dark", media_dark_block.group(1)),
    ):
        info_fg = _tok(blk, "--info-fg")
        info_bg = _tok(blk, "--info-bg")
        info_border = _tok(blk, "--info-border")
        card_bg = _tok(blk, "--surface-card")
        assert _contrast_ratio(info_fg, info_bg) >= 4.5, f"{label} --info-fg/--info-bg < 4.5"
        assert _contrast_ratio(info_border, card_bg) >= 3.0, f"{label} --info-border/card < 3.0"

    for cls in (
        ".qa-flag-list",
        ".qa-flag-badge",
        ".editor-mini-badge.is-info",
        ".editor-unit-row.is-flagged-high",
        ".editor-unit-row.is-flagged-medium",
        ".editor-unit-row.is-flagged-low",
        ".choice-pill.is-sev-high",
        ".choice-pill.is-sev-medium",
        ".choice-pill.is-sev-low",
    ):
        assert cls in css, f"Missing CSS selector {cls}"

    for sel in (
        r"\.scan-progress-bar\s*\{[^}]*background-color:\s*var\(--accent-primary\)",
        r"progress#job-progress::-webkit-progress-value\s*\{[^}]*var\(--accent-primary\)",
        r"progress#job-progress::-moz-progress-bar\s*\{[^}]*var\(--accent-primary\)",
        r"progress\.breakdown-bar::-webkit-progress-value\s*\{[^}]*var\(--accent-primary\)",
        r"progress\.breakdown-bar::-moz-progress-bar\s*\{[^}]*var\(--accent-primary\)",
    ):
        assert re.search(sel, css, re.DOTALL), f"Expected progress fill rule matching {sel}"

    assert "#A67525" in css
    assert css.count("#558867") >= 2
    assert css.count("#B85850") >= 2
    assert "#ffffff" not in css.lower()
