"""Wave 8 v0.4.8 TDD tests: SSOT QA, Preset Cards, Hidden Gems, Mobile 390x844 & hygiene."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import get_args

import httpx
import pytest
from conftest import require_node

from lokarpg.cli_ui import _EXTRA_FLAG_LABELS, QA_FLAG_LABELS
from lokarpg.core.models import GameStyleProfile, QAFlagCode
from lokarpg.core.qa import _NON_CORE_FLAG_SEVERITY, QA_FLAG_SEVERITY
from lokarpg.web.job_manager import JobManager
from lokarpg.web.security import CredentialStore
from lokarpg.web.server import create_app

REPO_ROOT = Path(__file__).resolve().parents[1]
APP_JS = REPO_ROOT / "src" / "lokarpg" / "web" / "static" / "app.js"
EDITOR_JS = REPO_ROOT / "src" / "lokarpg" / "web" / "static" / "editor.js"
STYLES_CSS = REPO_ROOT / "src" / "lokarpg" / "web" / "static" / "styles.css"
INDEX_HTML = REPO_ROOT / "src" / "lokarpg" / "web" / "templates" / "index.html"
HEADERS = {"X-Local-Token": "w8-tok", "Origin": "http://127.0.0.1:18470"}


def _make_app() -> httpx.ASGITransport:
    store = CredentialStore(environ={})
    jm = JobManager(credential_store=store)
    app = create_app(port=18470, session_token="w8-tok", credential_store=store, job_manager=jm)
    return httpx.ASGITransport(app=app)


def _extract_js_str_map(src: str, const_name: str) -> dict[str, str]:
    match = re.search(rf"const {const_name} = \{{(.*?)\}};", src, re.DOTALL)
    assert match is not None, const_name
    pairs = re.findall(r'([a-z0-9_]+):\s*"((?:\\.|[^"\\])*)"', match.group(1))
    return {k: v.replace('\\"', '"') for k, v in pairs}


@pytest.mark.anyio
async def test_w8_api_meta_ssot_qa_metadata_and_parity() -> None:
    transport = _make_app()
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://127.0.0.1:18470",
    ) as client:
        resp = await client.get("/api/meta", headers=HEADERS)
        assert resp.status_code == 200
        data = resp.json()

    all_codes = set(get_args(QAFlagCode))
    assert len(all_codes) == 32
    assert data["qa_flags"] == QA_FLAG_SEVERITY
    assert data["qa_flags"]["qa_voice_archetype_drift_warning"] == "low"
    assert data["qa_flags"]["qa_hapax_typo_warning"] == "low"
    assert data["non_core_flags"] == _NON_CORE_FLAG_SEVERITY
    assert data["labels"] == QA_FLAG_LABELS
    assert data["extra_labels"] == _EXTRA_FLAG_LABELS

    # Parity across cli_ui.py, qa.py, and app.js fallback maps.
    assert set(QA_FLAG_LABELS.keys()) == all_codes
    assert QA_FLAG_LABELS["qa_voice_archetype_drift_warning"]
    assert QA_FLAG_LABELS["qa_hapax_typo_warning"]

    app_src = APP_JS.read_text(encoding="utf-8")
    js_labels = _extract_js_str_map(app_src, "QA_FLAG_LABELS")
    js_extra = _extract_js_str_map(app_src, "EXTRA_FLAG_LABELS")
    js_sev = _extract_js_str_map(app_src, "QA_FLAG_SEVERITY")
    assert js_labels == QA_FLAG_LABELS
    assert js_extra == _EXTRA_FLAG_LABELS
    assert js_sev["qa_voice_archetype_drift_warning"] == "low"
    assert js_sev["qa_hapax_typo_warning"] == "low"
    assert {**QA_FLAG_SEVERITY, **_NON_CORE_FLAG_SEVERITY} == {
        **js_sev,
        "editor_line_overflow": "medium",
        "editor_unbalanced_brackets": "medium",
        "editor_double_space": "low",
    }
    assert "/api/meta" in app_src


@pytest.mark.anyio
async def test_w8_serialize_glossary_preserves_and_updates_wave6_fields() -> None:
    base_profile = GameStyleProfile(
        version=1,
        game_title="Test RPG",
        genre_and_tone="Fantasi ringan",
        sfx_mode="keep",
        formal_speakers=("Raja",),
        slang_allowlist=("bro", "gas"),
    )
    base_yaml = base_profile.to_yaml()

    transport = _make_app()
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://127.0.0.1:18470",
    ) as client:
        # 1. Editing a glossary term preserves sfx_mode, formal_speakers, and slang_allowlist.
        r_keep = await client.post(
            "/api/glossary/serialize",
            headers=HEADERS,
            json={
                "target": "profile",
                "base_yaml": base_yaml,
                "glossary": [
                    {
                        "source": "Mana",
                        "target": "Mana",
                        "mode": "keep",
                        "origin": "profile",
                        "edited": True,
                    }
                ],
                "dirty": True,
            },
        )
        assert r_keep.status_code == 200
        parsed_keep = GameStyleProfile.from_yaml(r_keep.json()["yaml"])
        assert parsed_keep.sfx_mode == "keep"
        assert parsed_keep.formal_speakers == ("Raja",)
        assert parsed_keep.slang_allowlist == ("bro", "gas")

        # 2. Explicit meta.sfx_mode override updates sfx_mode while preserving other fields.
        r_upd = await client.post(
            "/api/glossary/serialize",
            headers=HEADERS,
            json={
                "target": "profile",
                "base_yaml": base_yaml,
                "glossary": [],
                "meta": {"sfx_mode": "hybrid"},
                "dirty": True,
            },
        )
        assert r_upd.status_code == 200
        parsed_upd = GameStyleProfile.from_yaml(r_upd.json()["yaml"])
        assert parsed_upd.sfx_mode == "hybrid"
        assert parsed_upd.formal_speakers == ("Raja",)
        assert parsed_upd.slang_allowlist == ("bro", "gas")


def test_w8_hidden_gems_markup_and_payload_wiring() -> None:
    html = INDEX_HTML.read_text(encoding="utf-8")
    app_src = APP_JS.read_text(encoding="utf-8")

    # Controls live inside #advanced-settings-disclosure.
    adv_match = re.search(
        r'<details id="advanced-settings-disclosure"[^>]*>(.*?)</fieldset>',
        html,
        re.DOTALL,
    )
    assert adv_match is not None
    adv_html = adv_match.group(1)
    assert 'id="compat-options-disclosure"' in adv_html
    assert 'id="select-layout-profile"' in adv_html
    assert 'value="joiplay-safe"' in adv_html
    assert 'id="chk-save-safe"' in adv_html
    assert 'id="select-sfx-mode"' in adv_html
    for opt in ("localize", "keep", "hybrid"):
        assert f'value="{opt}"' in adv_html

    # Retry quarantined controls in resume panel and Step 4.
    assert 'id="chk-retry-quarantined"' in html
    assert 'id="btn-retry-quarantined"' in html

    # app.js forwards layout_profile, save_safe, and retry_quarantined.
    assert "body.layout_profile" in app_src
    assert "body.save_safe" in app_src
    assert "retry_quarantined" in app_src
    assert "select-sfx-mode" in app_src


def test_w8_preset_cards_markup_order_and_chrome_user_gesture() -> None:
    html = INDEX_HTML.read_text(encoding="utf-8")
    app_src = APP_JS.read_text(encoding="utf-8")

    preset_idx = html.find('id="quickstart-preset-grid"')
    free_panel_idx = html.find('id="panel-mode-free"')
    assert preset_idx != -1
    assert free_panel_idx != -1
    assert preset_idx < free_panel_idx
    assert 'class="mode-switcher"' not in html
    assert 'id="hybrid-routing-note"' not in html

    preset_block = html[preset_idx:free_panel_idx]
    for preset_id in ("free", "local", "value", "quality"):
        assert f'data-preset="{preset_id}"' in preset_block
    assert "mode-badge" not in preset_block
    assert "status-tag" not in preset_block
    assert "deepseek-preset-status" not in preset_block

    # Preserve existing #panel-mode-free -> #panel-mode-ai -> #advanced-settings-disclosure order.
    assert re.search(
        r'<div id="panel-mode-free"[^>]*>.*?</div>\s*<div id="panel-mode-ai"',
        html,
        re.DOTALL,
    )

    # Chrome Built-in gesture MUST run before any async confirmation modal inside startJob.
    start_job_match = re.search(
        r"async function startJob\(mode\)\s*\{(.*?)\n  \}", app_src, re.DOTALL
    )
    assert start_job_match is not None
    start_body = start_job_match.group(1)
    chrome_call = start_body.find("prepareChromeTranslatorForGesture")
    confirm_call = start_body.find("openConfirmModal")
    assert chrome_call != -1
    assert confirm_call != -1
    assert chrome_call < confirm_call

    # Main provider DeepSeek off-peak badge remains intact; preset card badge stays removed.
    assert 'id="deepseek-offpeak-badge"' in html
    assert 'id="deepseek-preset-status"' not in html
    assert 'id="ai-scope-group"' in html


def test_w8_mobile_390_css_csp_and_app_js_hygiene() -> None:
    css = STYLES_CSS.read_text(encoding="utf-8")
    html = INDEX_HTML.read_text(encoding="utf-8")
    app_src = APP_JS.read_text(encoding="utf-8")
    ed_src = EDITOR_JS.read_text(encoding="utf-8")

    # Single consolidated @media (max-width: 640px) block + dedicated <= 420px block.
    assert len(re.findall(r"@media\s*\(\s*max-width:\s*640px\s*\)", css)) == 1
    assert re.search(r"@media\s*\(\s*max-width:\s*420px\s*\)", css) is not None

    # Touch target >= 44px for .btn and .btn-link on mobile.
    m640 = re.search(r"@media\s*\(\s*max-width:\s*640px\s*\)\s*\{(.*?)\n\}", css, re.DOTALL)
    assert m640 is not None
    m640_body = m640.group(1)
    assert ".btn" in m640_body
    assert ".btn-link" in m640_body
    assert "min-height: 44px" in m640_body

    # Skipped inspector wraps long unspaced strings safely.
    skip_css = re.search(r"\.skipped-inspector-panel\s*\{([^}]*)\}", css)
    assert skip_css is not None
    assert "overflow-wrap: anywhere" in skip_css.group(1)
    assert "editor-replace-sample" in ed_src[ed_src.find("skipped-inspector-list") :]

    # Preset grid is a 4-col segmented bar on desktop and collapses to 1 column on mobile.
    assert re.search(
        r"\.preset-grid\s*\{[^}]*grid-template-columns:\s*repeat\(4,\s*minmax\(0,\s*1fr\)\)",
        css,
        re.DOTALL,
    )
    assert re.search(
        r"\.preset-grid\s*\{[^}]*grid-template-columns:\s*1fr\s*;",
        m640_body,
        re.DOTALL,
    )

    # Error alert helper routes raw err.message through localizeErrorMessage.
    assert "function showErrorAlert(" in app_src
    assert "showAlert(err.message)" not in app_src

    # Strict CSP and zero DOM sinks.
    assert not re.search(r"<[a-z][^>]*\sstyle\s*=", html, re.IGNORECASE)
    assert not re.search(r"\son[a-z]+\s*=", html, re.IGNORECASE)
    for name, src in (("app.js", app_src), ("editor.js", ed_src)):
        for sink in (
            "innerHTML",
            "outerHTML",
            "insertAdjacentHTML",
            "document.write",
            "eval(",
            "new Function",
            ".style.",
            "cssText",
            "setAttribute('on",
            'setAttribute("on',
            "javascript:",
        ):
            assert sink not in src, f"{sink!r} found in {name}"


@pytest.mark.node
def test_w8_provider_filter_local_vs_cloud_and_credential_panel(tmp_path: Path) -> None:
    node_bin = require_node()

    probe = tmp_path / "provider_filter_probe.js"
    probe.write_text(
        f"""
const fs = require("fs");
const assert = require("assert");
const code = fs.readFileSync({json.dumps(str(APP_JS))}, "utf8");

function makeClassList(initial = []) {{
  const set = new Set(initial);
  return {{
    add: (...cs) => cs.forEach((c) => set.add(c)),
    remove: (...cs) => cs.forEach((c) => set.delete(c)),
    contains: (c) => set.has(c),
    toggle: (c, force) => {{
      const next = force === undefined ? !set.has(c) : Boolean(force);
      if (next) set.add(c); else set.delete(c);
      return next;
    }},
  }};
}}

function makeEl(id, extra = {{}}) {{
  const attrs = {{}};
  const listeners = {{}};
  const children = [];
  const el = {{
    id,
    tagName: extra.tagName || "DIV",
    value: extra.value || "",
    textContent: "",
    disabled: false,
    dataset: extra.dataset || {{}},
    classList: makeClassList(extra.hidden ? ["hidden"] : []),
    options: [],
    children,
    parentNode: null,
    style: undefined,
    setAttribute: (k, v) => {{ attrs[k] = String(v); }},
    getAttribute: (k) => (k in attrs ? attrs[k] : null),
    removeAttribute: (k) => {{ delete attrs[k]; }},
    addEventListener: (ev, fn) => {{ (listeners[ev] = listeners[ev] || []).push(fn); }},
    dispatchEvent: async (ev) => {{
      for (const fn of (listeners[ev.type] || [])) await fn(ev);
    }},
    click: async () => {{
      for (const fn of (listeners.click || [])) await fn({{ currentTarget: el, target: el }});
    }},
    insertBefore: (node, ref) => {{
      node.parentNode = el;
      const idx = children.indexOf(ref);
      if (idx >= 0) children.splice(idx, 0, node);
      else children.push(node);
      return node;
    }},
    appendChild: (child) => {{
      child.parentNode = el;
      children.push(child);
      if (el.tagName === "SELECT") el.options.push(child);
      return child;
    }},
    append: (...nodes) => {{
      nodes.forEach((n) => {{
        if (typeof n === "string") children.push({{ textContent: n, children: [] }});
        else {{
          n.parentNode = el;
          children.push(n);
          if (el.tagName === "SELECT") el.options.push(n);
        }}
      }});
    }},
    replaceChildren: (...nodes) => {{
      children.length = 0;
      if (el.tagName === "SELECT") el.options = [];
      nodes.forEach((n) => {{
        if (typeof n === "string") children.push({{ textContent: n, children: [] }});
        else {{
          n.parentNode = el;
          children.push(n);
          if (el.tagName === "SELECT") el.options.push(n);
        }}
      }});
    }},
    querySelector: () => null,
    querySelectorAll: () => [],
    closest: () => null,
    contains: (target) => children.includes(target),
    focus: () => {{}},
    getBoundingClientRect: () => ({{ top: 10 }}),
  }};
  return el;
}}

const ids = {{}};
const selectIds = new Set([
  "ai-provider", "ai-model-preset", "resume-provider", "resume-model-preset",
  "fallback-provider-select", "fallback-model-preset",
]);
[
  "step-1", "step-2", "step-3", "step-4", "step-1-fieldset", "step-2-fieldset",
  "panel-mode-free", "panel-mode-ai", "ai-provider", "ai-model-preset", "ai-model",
  "ai-model-hint", "ai-provider-notice", "deepseek-offpeak-badge",
  "gemini-billing-tier-group", "base-url-group", "ai-base-url", "base-url-presets",
  "btn-refresh-models", "credential-panel", "cred-status-badge", "cred-test-badge",
  "ai-api-key", "btn-save-cred", "btn-test-cred", "btn-delete-cred",
  "ollama-status-card", "ollama-status-badge", "btn-ollama-recheck",
  "ollama-status-message", "ollama-setup-guide", "ollama-download-row",
  "ollama-pull-row", "ollama-pull-cmd", "btn-copy-ollama-pull", "ollama-copy-feedback",
  "resume-provider", "resume-model-preset", "resume-model",
  "fallback-provider-select", "fallback-model-preset", "fallback-model-input",
  "btn-close-alert", "btn-scan-path", "btn-scan-zip", "input-project-path",
  "global-alert", "global-alert-text", "status-connection",
].forEach((id) => {{
  ids[id] = makeEl(id, {{ tagName: selectIds.has(id) ? "SELECT" : "DIV" }});
}});
const provWrap = makeEl("prov-wrap");
provWrap.appendChild(ids["ai-provider"]);
ids["ai-provider"].value = "gemini";

const presetCards = ["free", "local", "value", "quality"].map((p) =>
  makeEl("preset-" + p, {{ tagName: "BUTTON", dataset: {{ preset: p }} }})
);
const cardByPreset = Object.fromEntries(presetCards.map((c) => [c.dataset.preset, c]));

const docListeners = {{}};
const sessionData = {{}};
let savedJob = null;

global.window = {{
  __LOCAL_TOKEN__: "tok",
  sessionStorage: {{
    getItem: (k) => (k in sessionData ? sessionData[k] : null),
    setItem: (k, v) => {{ sessionData[k] = String(v); }},
    removeItem: (k) => {{ delete sessionData[k]; }},
  }},
  setTimeout: () => 1,
  clearTimeout: () => {{}},
  setInterval: () => 1,
  clearInterval: () => {{}},
  matchMedia: () => ({{ matches: false }}),
}};
const getOrCreateEl = (id) => {{
  if (!ids[id]) {{
    ids[id] = makeEl(id, {{ tagName: selectIds.has(id) ? "SELECT" : "DIV" }});
  }}
  return ids[id];
}};

global.document = {{
  getElementById: (id) => getOrCreateEl(id),
  querySelectorAll: (sel) => {{
    if (sel === ".preset-card[data-preset]") return presetCards;
    return [];
  }},
  querySelector: () => null,
  createElement: (tag) => makeEl("", {{ tagName: tag.toUpperCase() }}),
  addEventListener: (ev, fn) => {{ (docListeners[ev] = docListeners[ev] || []).push(fn); }},
  body: {{ appendChild: () => {{}} }},
  visibilityState: "visible",
}};
global.BroadcastChannel = undefined;

const catalogProviders = {{
  gemini: {{
    label: "Google Gemini",
    default_model: "gemini-3.5-flash-lite",
    models: [{{ id: "gemini-3.5-flash-lite", label: "gemini-3.5-flash-lite" }}],
  }},
  deepseek: {{
    label: "DeepSeek",
    default_model: "deepseek-flash",
    models: [{{ id: "deepseek-flash", label: "deepseek-flash" }}],
  }},
  groq: {{
    label: "Groq Cloud",
    default_model: "openai/gpt-oss-20b",
    models: [{{ id: "openai/gpt-oss-20b", label: "openai/gpt-oss-20b" }}],
  }},
  openrouter: {{
    label: "OpenRouter",
    default_model: "openrouter/free",
    models: [{{ id: "openrouter/free", label: "openrouter/free" }}],
  }},
  openai_compat: {{
    label: "OpenAI / OpenAI-Compatible",
    default_model: "gpt-6-luna",
    models: [{{ id: "gpt-6-luna", label: "gpt-6-luna" }}],
  }},
  mistral: {{
    label: "Mistral (Berbayar)",
    default_model: "mistral-small-latest",
    models: [{{ id: "mistral-small-latest", label: "mistral-small-latest" }}],
  }},
  ollama: {{
    label: "Ollama (Lokal Offline)",
    default_model: "qwen3:8b",
    models: [{{ id: "qwen3:8b", label: "qwen3:8b" }}],
  }},
}};

global.fetch = async (url) => {{
  if (url === "/api/providers") {{
    return {{
      ok: true,
      status: 200,
      json: async () => ({{ providers: catalogProviders, default_provider: "gemini" }}),
    }};
  }}
  if (url === "/api/credentials") {{
    return {{ ok: true, status: 200, json: async () => ({{}}) }};
  }}
  if (url.startsWith("/api/ollama/status")) {{
    return {{
      ok: true,
      status: 200,
      json: async () => ({{ reachable: true, models: ["qwen3:8b"], message: "OK" }}),
    }};
  }}
  if (url === "/api/jobs") {{
    return {{ ok: true, status: 200, json: async () => (savedJob ? [savedJob] : []) }};
  }}
  if (url.startsWith("/api/jobs/")) {{
    return {{ ok: true, status: 200, json: async () => savedJob }};
  }}
  if (url.startsWith("/api/scans/")) {{
    return {{
      ok: true,
      status: 200,
      json: async () => ({{ scan_id: "s1", engine: "mv", translatable_units: 1 }}),
    }};
  }}
  return {{ ok: true, status: 200, json: async () => ({{}}) }};
}};

const getOptValues = () => ids["ai-provider"].options.map((o) => o.value);
const getCustomOptValues = () => {{
  const menu = provWrap.children
    .flatMap((ch) => ch.children || [])
    .find((ch) => ch.classList && ch.classList.contains("loka-select-menu"));
  return menu ? menu.children.map((btn) => btn.dataset.value) : [];
}};

eval(code);
(async () => {{
  // Part A: fresh startup defaults to cloud list without ollama, credential panel visible.
  for (const fn of (docListeners.DOMContentLoaded || [])) await fn();
  await new Promise((r) => setTimeout(r, 20));
  assert.deepStrictEqual(
    getOptValues(),
    ["gemini", "deepseek", "groq", "openrouter", "openai_compat", "mistral"]
  );
  assert.deepStrictEqual(getCustomOptValues(), getOptValues());
  assert(!ids["credential-panel"].classList.contains("hidden"));

  // Part B: click Lokal Offline -> only ollama in select + custom menu, credential panel hidden.
  await cardByPreset.local.click();
  await new Promise((r) => setTimeout(r, 20));
  assert.deepStrictEqual(getOptValues(), ["ollama"]);
  assert.deepStrictEqual(getCustomOptValues(), ["ollama"]);
  assert.strictEqual(ids["ai-provider"].value, "ollama");
  assert(ids["credential-panel"].classList.contains("hidden"));

  // Part C: click Campuran (Hybrid) from ollama -> defaults to deepseek, cloud only, cred visible.
  await cardByPreset.value.click();
  await new Promise((r) => setTimeout(r, 20));
  assert(!getOptValues().includes("ollama"));
  assert(!getCustomOptValues().includes("ollama"));
  assert.strictEqual(ids["ai-provider"].value, "deepseek");
  assert.strictEqual(cardByPreset.value.getAttribute("aria-pressed"), "true");
  assert.strictEqual(cardByPreset.quality.getAttribute("aria-pressed"), "false");
  assert(!ids["credential-panel"].classList.contains("hidden"));

  // Switching dropdown to Gemini while in hybrid keeps Campuran (Hybrid) highlighted.
  ids["ai-provider"].value = "gemini";
  await ids["ai-provider"].dispatchEvent({{ type: "change" }});
  await new Promise((r) => setTimeout(r, 20));
  assert.strictEqual(ids["ai-provider"].value, "gemini");
  assert.strictEqual(cardByPreset.value.getAttribute("aria-pressed"), "true");
  assert.strictEqual(cardByPreset.quality.getAttribute("aria-pressed"), "false");

  // Part D: click AI Penuh from cloud provider (gemini) -> preserves gemini & highlights quality.
  await cardByPreset.quality.click();
  await new Promise((r) => setTimeout(r, 20));
  assert(!getOptValues().includes("ollama"));
  assert.strictEqual(ids["ai-provider"].value, "gemini");
  assert.strictEqual(cardByPreset.quality.getAttribute("aria-pressed"), "true");
  assert.strictEqual(cardByPreset.value.getAttribute("aria-pressed"), "false");
  assert(!ids["credential-panel"].classList.contains("hidden"));

  // Switching dropdown to DeepSeek while in AI Penuh keeps AI Penuh highlighted.
  ids["ai-provider"].value = "deepseek";
  await ids["ai-provider"].dispatchEvent({{ type: "change" }});
  await new Promise((r) => setTimeout(r, 20));
  assert.strictEqual(ids["ai-provider"].value, "deepseek");
  assert.strictEqual(cardByPreset.quality.getAttribute("aria-pressed"), "true");
  assert.strictEqual(cardByPreset.value.getAttribute("aria-pressed"), "false");

  // Clicking Campuran (Hybrid) from cloud provider (deepseek) preserves deepseek.
  await cardByPreset.value.click();
  await new Promise((r) => setTimeout(r, 20));
  assert.strictEqual(ids["ai-provider"].value, "deepseek");
  assert.strictEqual(cardByPreset.value.getAttribute("aria-pressed"), "true");

  // Clicking AI Penuh from cloud provider (deepseek) preserves deepseek.
  await cardByPreset.quality.click();
  await new Promise((r) => setTimeout(r, 20));
  assert.strictEqual(ids["ai-provider"].value, "deepseek");
  assert.strictEqual(cardByPreset.quality.getAttribute("aria-pressed"), "true");

  // Clicking AI Penuh from ollama defaults to gemini.
  await cardByPreset.local.click();
  await new Promise((r) => setTimeout(r, 20));
  assert.strictEqual(ids["ai-provider"].value, "ollama");
  assert(ids["credential-panel"].classList.contains("hidden"));
  await cardByPreset.quality.click();
  await new Promise((r) => setTimeout(r, 20));
  assert.strictEqual(ids["ai-provider"].value, "gemini");
  assert.strictEqual(cardByPreset.quality.getAttribute("aria-pressed"), "true");
  assert(!ids["credential-panel"].classList.contains("hidden"));

  // Part E: restoreSession / attachJob with ollama switches filter back to local.
  savedJob = {{
    job_id: "job-ollama",
    scan_id: "s1",
    status: "completed",
    mode: "ai",
    provider: "ollama",
    model_id: "qwen3:8b",
    total_units: 1,
    completed_units: 1,
  }};
  sessionData.rpgmv_id_session = JSON.stringify({{ jobId: "job-ollama" }});
  for (const fn of (docListeners.DOMContentLoaded || [])) await fn();
  await new Promise((r) => setTimeout(r, 30));
  assert.deepStrictEqual(getOptValues(), ["ollama"]);
  assert.strictEqual(ids["ai-provider"].value, "ollama");
  assert(ids["credential-panel"].classList.contains("hidden"));
}})().catch((err) => {{
  console.error(err);
  process.exit(1);
}});
""",
        encoding="utf-8",
    )
    proc = subprocess.run([node_bin, str(probe)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
