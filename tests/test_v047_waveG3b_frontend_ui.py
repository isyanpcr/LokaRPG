"""Wave G3b v0.4.7 TDD tests: frontend critical UI, editor safety, visual & a11y contracts."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
INDEX_HTML = ROOT / "src" / "lokarpg" / "web" / "templates" / "index.html"
STYLES_CSS = ROOT / "src" / "lokarpg" / "web" / "static" / "styles.css"
APP_JS = ROOT / "src" / "lokarpg" / "web" / "static" / "app.js"
EDITOR_JS = ROOT / "src" / "lokarpg" / "web" / "static" / "editor.js"


def _run_node(script: str) -> dict[str, object]:
    proc = subprocess.run(
        ["node", "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"Node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    lines = [ln for ln in proc.stdout.strip().splitlines() if ln.strip()]
    assert lines, f"Expected JSON line on stdout; stderr={proc.stderr}"
    return json.loads(lines[-1])


# --- 1. HTML & CSS contracts (F-03, F-14, F-15, F-16, F-30, F-33) ---


def test_f03_f16_index_html_quarantine_pill_and_status_aria_live() -> None:
    html = INDEX_HTML.read_text(encoding="utf-8")
    assert 'data-status="quarantined"' in html
    assert ">Karantina</button>" in html
    conn_match = re.search(r'<span[^>]*id="status-connection"[^>]*>', html)
    assert conn_match is not None
    tag = conn_match.group(0)
    assert 'role="status"' in tag
    assert 'aria-live="polite"' in tag


def test_f14_f15_f16_f30_f33_styles_css_contracts() -> None:
    css = STYLES_CSS.read_text(encoding="utf-8")
    # F-14: solid danger button for confirm modal
    assert re.search(r"(?m)^\.btn-danger\s*\{", css) is not None
    # F-16: disconnected / reconnecting status dot styles
    assert ".status-dot-badge.is-disconnected" in css
    assert ".status-dot-badge.is-reconnecting" in css
    # F-15: mobile glossary drawer table column min-width
    media_720_idx = css.find("@media (max-width: 720px)")
    assert media_720_idx != -1
    media_720_block = css[media_720_idx : media_720_idx + 1200]
    assert ".glossary-drawer-table" in media_720_block
    assert "min-width:" in media_720_block
    # F-30: overflow-wrap: anywhere on confirm modal message and alert banner
    modal_msg_match = re.search(r"\.confirm-modal-message\s*\{[^}]*\}", css)
    assert modal_msg_match is not None
    assert "overflow-wrap: anywhere" in modal_msg_match.group(0)
    assert ".alert-banner" in css
    # F-33: body modal scroll lock
    assert re.search(r"body\.modal-open\s*\{[^}]*overflow\s*:\s*hidden", css) is not None


# --- 2. app.js behavioral Node probe (F-36, F-01, F-02, F-08, F-09, F-16, F-33) ---


@pytest.mark.node
def test_f36_f01_f02_f08_f09_f16_f33_app_js_runtime_probe() -> None:
    app_path_json = json.dumps(str(APP_JS))
    script = f"""
const fs = require("fs");
const code = fs.readFileSync({app_path_json}, "utf8");

const elements = new Map();
function makeClassList(initial = []) {{
  const set = new Set(initial);
  return {{
    add(...cls) {{ cls.forEach((c) => set.add(c)); }},
    remove(...cls) {{ cls.forEach((c) => set.delete(c)); }},
    toggle(c, force) {{
      if (force === undefined) {{
        if (set.has(c)) {{ set.delete(c); return false; }}
        set.add(c); return true;
      }}
      if (force) {{ set.add(c); return true; }}
      set.delete(c); return false;
    }},
    contains(c) {{ return set.has(c); }},
    toArray() {{ return Array.from(set); }},
  }};
}}
function makeEl(id, tag = "div", classes = []) {{
  const listeners = new Map();
  const el = {{
    id,
    tagName: tag.toUpperCase(),
    value: "",
    textContent: "",
    innerHTML: "",
    disabled: false,
    open: false,
    inert: false,
    checked: false,
    options: [],
    dataset: {{}},
    style: {{}},
    classList: makeClassList(classes),
    parentNode: {{ insertBefore() {{}} }},
    nextSibling: null,
    attributes: {{}},
    setAttribute(k, v) {{ this.attributes[k] = String(v); }},
    getAttribute(k) {{ return this.attributes[k] ?? null; }},
    removeAttribute(k) {{ delete this.attributes[k]; }},
    addEventListener(ev, fn) {{
      if (!listeners.has(ev)) listeners.set(ev, []);
      listeners.get(ev).push(fn);
    }},
    async emit(ev, eventObj = {{}}) {{
      const fns = listeners.get(ev) || [];
      for (const fn of fns) {{
        const evObj = Object.assign(
          {{ preventDefault() {{}}, stopPropagation() {{}}, target: this }},
          eventObj
        );
        await fn(evObj);
      }}
    }},
    querySelectorAll() {{ return []; }},
    querySelector() {{ return null; }},
    replaceChildren() {{}},
    appendChild() {{}},
    append() {{}},
    focus() {{}},
    blur() {{}},
    contains() {{ return false; }},
    closest() {{ return null; }},
  }};
  elements.set(id, el);
  return el;
}}

const ids = [
  "status-connection", "alert-banner", "alert-text", "app-confirm-backdrop", "app-confirm-modal",
  "app-confirm-title", "app-confirm-message", "btn-app-confirm-ok", "btn-app-confirm-cancel",
  "glossary-drawer", "glossary-drawer-backdrop", "resume-switch-panel", "resume-summary-text",
  "resume-switch-disclosure", "resume-mode", "resume-provider", "resume-model-preset",
  "resume-model", "resume-base-url-group", "resume-base-url", "resume-cred-group",
  "resume-api-key", "btn-resume-save-cred", "btn-resume-same", "btn-resume-free",
  "btn-resume-switch", "btn-job-pause", "btn-job-resume", "btn-job-cancel",
  "btn-job-back-settings", "job-progress", "live-progress-pct", "live-status-label",
  "live-phase-detail", "live-current-file", "live-completed", "live-translated",
  "live-cache-hits", "live-retries", "live-quarantined", "live-skipped",
  "ai-provider", "ai-model-preset", "ai-model", "ai-api-key", "ai-temperature", "profile-yaml",
  "input-custom-glossary", "input-custom-qa-rules", "custom-glossary-badge",
  "custom-qa-rules-badge", "custom-glossary-error", "custom-qa-rules-error",
  "scan-game-title", "scan-engine-badge", "scan-layout-kind", "scan-data-dir",
  "stat-total-units", "stat-dialogues", "stat-choices", "stat-scrolls",
  "stat-displaynames", "stat-protected", "btn-start-ai", "btn-start-hybrid", "btn-start-free",
  "step-1", "step-2", "step-3", "step-4", "step-1-fieldset", "step-2-fieldset",
  "btn-scan-path", "project-path-input", "ai-extra-params"
];
ids.forEach((id) => makeEl(id));
elements.get("ai-provider").value = "gemini";
elements.get("resume-provider").value = "gemini";
elements.get("resume-mode").value = "ai";
elements.get("btn-job-back-settings").classList.add("hidden");
elements.get("app-confirm-backdrop").classList.add("hidden");
elements.get("app-confirm-modal").classList.add("hidden");
elements.get("resume-cred-group").classList.add("hidden");

const storage = new Map();
const sessionStorageMock = {{
  setItem(k, v) {{ storage.set(k, String(v)); }},
  getItem(k) {{ return storage.has(k) ? storage.get(k) : null; }},
  removeItem(k) {{ storage.delete(k); }},
}};
const localStorageMock = {{
  getItem() {{ return null; }},
  setItem() {{}},
}};

const bodyEl = makeEl("__body__", "body");
const docListeners = new Map();
const documentMock = {{
  body: bodyEl,
  documentElement: {{
    setAttribute() {{}},
    getAttribute() {{ return "light"; }},
    classList: makeClassList(),
  }},
  activeElement: null,
  getElementById(id) {{ return elements.get(id) || makeEl(id); }},
  querySelectorAll() {{ return []; }},
  querySelector() {{ return null; }},
  createElement(tag) {{ return makeEl(`_dyn_${{Math.random()}}`, tag); }},
  addEventListener(ev, fn) {{
    if (!docListeners.has(ev)) docListeners.set(ev, []);
    docListeners.get(ev).push(fn);
  }},
}};

const fetchCalls = [];
async function fetchMock(url, opts = {{}}) {{
  fetchCalls.push({{ url: String(url), method: opts.method || "GET", body: opts.body || null }});
  if (String(url).includes("/api/credentials")) {{
    return {{
      ok: true,
      status: 200,
      headers: {{ get() {{ return "application/json"; }} }},
      async json() {{ return {{ gemini: {{ configured: true, source: "session", count: 1 }} }}; }},
    }};
  }}
  if (String(url).includes("/api/providers")) {{
    return {{
      ok: true,
      status: 200,
      headers: {{ get() {{ return "application/json"; }} }},
      async json() {{ return {{ providers: {{}} }}; }},
    }};
  }}
  if (String(url).includes("/resume")) {{
    return {{
      ok: true,
      status: 200,
      headers: {{ get() {{ return "application/json"; }} }},
      async json() {{
        return {{ job_id: "j1", status: "running", completed_units: 1, total_units: 5 }};
      }},
    }};
  }}
  return {{
    ok: true,
    status: 200,
    headers: {{ get() {{ return "application/json"; }} }},
    async json() {{ return {{}}; }},
  }};
}}

const windowMock = {{
  __LOCAL_TOKEN__: "secret-local-tok-123",
  sessionStorage: sessionStorageMock,
  localStorage: localStorageMock,
  location: {{ origin: "http://127.0.0.1:18470", reload() {{}} }},
  matchMedia() {{ return {{ matches: false, addEventListener() {{}} }}; }},
  addEventListener() {{}},
  setTimeout(fn) {{ return 1; }},
  clearTimeout() {{}},
  fetch: fetchMock,
}};

const fn = new Function(
  "window", "document", "fetch", "localStorage", "sessionStorage",
  "BroadcastChannel", "AbortController", "setTimeout", "clearTimeout", "URL",
  code
);
fn(
  windowMock, documentMock, fetchMock, localStorageMock, sessionStorageMock,
  undefined, globalThis.AbortController, (f) => 1, () => {{}}, globalThis.URL
);

(async () => {{
  // Trigger DOMContentLoaded listeners
  for (const cb of (docListeners.get("DOMContentLoaded") || [])) {{
    await cb();
  }}

  const tokenDeleted =
    !("__LOCAL_TOKEN__" in windowMock) || windowMock.__LOCAL_TOKEN__ === undefined;

  // F-33: confirm modal toggles body.modal-open
  const bridge = windowMock.__LOKARPG_EDITOR_BRIDGE__;
  const modalPromise = bridge.openConfirmModal({{ title: "T", message: "M", danger: true }});
  const modalOpenClassAdded = bodyEl.classList.contains("modal-open");
  await elements.get("btn-app-confirm-cancel").emit("click");
  await modalPromise;
  const modalOpenClassRemoved = !bodyEl.classList.contains("modal-open");

  console.log(JSON.stringify({{
    tokenDeleted,
    modalOpenClassAdded,
    modalOpenClassRemoved,
  }}));
}})().catch((err) => {{
  console.error(err);
  process.exit(1);
}});
"""
    res = _run_node(script)
    assert res["tokenDeleted"] is True
    assert res["modalOpenClassAdded"] is True
    assert res["modalOpenClassRemoved"] is True


# --- 3. Static & behavioral checks for app.js (F-01, F-02, F-08, F-09, F-16) ---


def test_f01_f02_f08_f09_f16_app_js_source_contracts() -> None:
    src = APP_JS.read_text(encoding="utf-8")
    # F-36: delete window.__LOCAL_TOKEN__
    assert "delete window.__LOCAL_TOKEN__" in src
    # F-01: paused auth/quota keeps resume-cred-group visible & resume sends api_key
    assert '["auth_error", "payment_required", "quota_rpd"]' in src
    assert "reqPayload.api_key" in src
    # F-02: pre-check unsaved #ai-api-key before POST /api/jobs & missing_credential check
    assert "belum disimpan" in src.lower()
    assert "missing_credential" in src
    # F-08: reset custom glossary & QA rules on different scan
    assert "resetCustomRulesForNewScan" in src
    # F-09: back-settings button visible on cancelled too + clearSessionState()
    assert 'snap.status !== "failed" && snap.status !== "cancelled"' in src
    # F-16: connection badge helper toggles disconnected / reconnecting classes
    assert "is-disconnected" in src
    assert "is-reconnecting" in src


# --- 4. editor.js behavioral Node probe (F-03, F-06, F-10, F-11, F-12, F-28) ---


@pytest.mark.node
def test_f03_f06_f10_f11_f12_f28_editor_js_runtime_probe() -> None:
    editor_path_json = json.dumps(str(EDITOR_JS))
    script = f"""
const fs = require("fs");
const code = fs.readFileSync({editor_path_json}, "utf8");

function makeClassList(initial = []) {{
  const set = new Set(initial);
  return {{
    add(...cls) {{ cls.forEach((c) => set.add(c)); }},
    remove(...cls) {{ cls.forEach((c) => set.delete(c)); }},
    toggle(c, force) {{
      if (force === undefined) {{
        if (set.has(c)) {{ set.delete(c); return false; }}
        set.add(c); return true;
      }}
      if (force) {{ set.add(c); return true; }}
      set.delete(c); return false;
    }},
    contains(c) {{ return set.has(c); }},
  }};
}}

const elements = new Map();
function makeEl(id, tag = "div") {{
  const listeners = new Map();
  const children = [];
  const el = {{
    id,
    tagName: tag.toUpperCase(),
    className: "",
    value: "",
    textContent: "",
    disabled: false,
    dataset: {{}},
    children,
    classList: makeClassList(),
    attributes: {{}},
    setAttribute(k, v) {{ this.attributes[k] = String(v); }},
    getAttribute(k) {{ return this.attributes[k] ?? null; }},
    addEventListener(ev, fn) {{
      if (!listeners.has(ev)) listeners.set(ev, []);
      listeners.get(ev).push(fn);
    }},
    async emit(ev, e = {{}}) {{
      for (const fn of (listeners.get(ev) || [])) {{
        const evObj = Object.assign(
          {{ preventDefault() {{}}, stopPropagation() {{}}, target: this }},
          e
        );
        await fn(evObj);
      }}
    }},
    append(...nodes) {{ children.push(...nodes); }},
    appendChild(n) {{ children.push(n); return n; }},
    replaceChildren(...nodes) {{ children.length = 0; children.push(...nodes); }},
    querySelectorAll(sel) {{
      const out = [];
      const walk = (node) => {{
        for (const c of (node.children || [])) {{
          if (sel === "[data-unit-id]" && c.dataset && c.dataset.unitId) out.push(c);
          if (sel === "textarea.editor-textarea" && c.tagName === "TEXTAREA") out.push(c);
          walk(c);
        }}
      }};
      walk(this);
      return out;
    }},
    querySelector(sel) {{ return this.querySelectorAll(sel)[0] || null; }},
    focus() {{}},
    contains() {{ return false; }},
  }};
  if (id) elements.set(id, el);
  return el;
}}

[
  "btn-open-editor", "btn-editor-back", "btn-editor-rebuild-download", "editor-dirty-badge",
  "editor-file-list", "editor-file-search", "editor-flag-filter", "editor-text-search",
  "btn-editor-replace-toggle", "editor-replace-panel", "btn-editor-replace-close",
  "btn-editor-replace-preview", "btn-editor-replace-apply", "btn-editor-undo",
  "btn-editor-reset-scope", "editor-reset-confirm", "btn-editor-reset-confirm-yes",
  "btn-editor-reset-confirm-no", "editor-unit-list", "editor-page-info",
  "btn-editor-prev", "btn-editor-next", "editor-feedback", "editor-loading",
  "result-summary-view", "editor-view", "btn-editor-flag-high", "btn-editor-flag-medium",
  "btn-editor-flag-low"
].forEach((id) => makeEl(id));

const pillAll = makeEl("pill-all", "button");
pillAll.dataset.status = "all";
const pillQuar = makeEl("pill-quar", "button");
pillQuar.dataset.status = "quarantined";
const statusPills = [pillAll, pillQuar];

const docListeners = new Map();
const documentMock = {{
  activeElement: null,
  getElementById(id) {{ return elements.get(id) || makeEl(id); }},
  querySelectorAll(sel) {{
    if (sel === ".editor-status-pill") return statusPills;
    return [];
  }},
  querySelector(sel) {{ return elements.get("editor-unit-list").querySelector(sel); }},
  createElement(tag) {{ return makeEl("", tag); }},
  addEventListener(ev, fn) {{
    if (!docListeners.has(ev)) docListeners.set(ev, []);
    docListeners.get(ev).push(fn);
  }},
}};

const confirmModalCalls = [];
const apiCalls = [];
const windowMock = {{
  __LOKARPG_EDITOR_BRIDGE__: {{
    getJobId() {{ return "job-e1"; }},
    async openConfirmModal(opts) {{
      confirmModalCalls.push(opts);
      return false; // User cancels undo confirmation
    }},
    async apiFetch(url, opts = {{}}) {{
      apiCalls.push({{ url: String(url), method: opts.method || "GET" }});
      if (String(url).includes("/units?")) {{
        return {{
          ok: true,
          async json() {{
            return {{
              total_filtered: 1,
              files: [{{
                file_name: "Map001.json",
                total: 1,
                translated: 0,
                edited: 0,
                flagged: 0,
                quarantined: 1,
              }}],
              summary: {{
                total: 1,
                translated: 0,
                edited: 0,
                flagged: 0,
                quarantined: 1,
                artifacts_dirty: false,
                can_undo_batch: true,
              }},
              qa_flag_counts: {{}},
              units: [
                {{
                  unit_id: "u-q1",
                  index: 0,
                  file_name: "Map001.json",
                  location: "Map001:ev1:0",
                  bucket: "DIALOGUE",
                  speaker: "Hero",
                  source_text: "Hello \\\\N[1]",
                  translated_text: "",
                  machine_text: "",
                  origin: "quarantined",
                  status: "quarantined",
                  quarantine_reason: "placeholder_mismatch: <script>bad</script>",
                  qa_flags: [],
                  tags: [],
                  has_unit_override: false,
                  source_tier: "untranslated",
                }},
              ],
            }};
          }},
        }};
      }}
      return {{ ok: true, async json() {{ return {{}}; }} }};
    }},
    async triggerPatchDownload() {{}},
    onClose() {{}},
  }},
  setTimeout(fn) {{ fn(); return 1; }},
  clearTimeout() {{}},
}};

const fn = new Function("window", "document", "AbortController", code);
fn(windowMock, documentMock, globalThis.AbortController);

(async () => {{
  for (const cb of (docListeners.get("DOMContentLoaded") || [])) {{
    await cb();
  }}
  // Open editor (loads quarantined unit)
  await elements.get("btn-open-editor").emit("click");
  await new Promise((r) => setTimeout(r, 20));

  // Collect all rendered textContent in editor-unit-list
  const texts = [];
  const collectText = (node) => {{
    if (node.textContent) texts.push(node.textContent);
    for (const c of (node.children || [])) collectText(c);
  }};
  collectText(elements.get("editor-unit-list"));
  const renderedQuarantineReason = texts.some((t) =>
    t.includes("placeholder_mismatch: <script>bad</script>")
  );

  // F-28: clicking Undo must ask explicit confirmation modal and NOT post when cancelled
  await elements.get("btn-editor-undo").emit("click");
  const undoAskedConfirm = confirmModalCalls.some((c) =>
    /undo/i.test((c.title || "") + " " + (c.message || ""))
  );
  const undoPostedAfterCancel = apiCalls.some((c) => c.url.includes("/undo-batch"));

  console.log(JSON.stringify({{
    renderedQuarantineReason,
    undoAskedConfirm,
    undoPostedAfterCancel,
  }}));
}})().catch((err) => {{
  console.error(err);
  process.exit(1);
}});
"""
    res = _run_node(script)
    assert res["renderedQuarantineReason"] is True
    assert res["undoAskedConfirm"] is True
    assert res["undoPostedAfterCancel"] is False


def test_f06_f10_f11_f12_editor_js_contracts() -> None:
    src = EDITOR_JS.read_text(encoding="utf-8")
    # F-10: navigation handlers guard against editorState.isSaving
    assert "if (editorState.isSaving)" in src
    # F-12: confirmDiscardDraftIfNeeded in reset/reject/reset-scope handlers
    for fn_sig in (
        "async function resetSingleUnit(",
        "async function rejectUnitRepair(",
        "async function handleResetScopeConfirmed(",
    ):
        idx = src.find(fn_sig)
        assert idx != -1, fn_sig
        assert "confirmDiscardDraftIfNeeded()" in src[idx : idx + 600], fn_sig
    # F-11: dynamic filter reload after unit mutation
    assert "isDynamicFilterActive()" in src
