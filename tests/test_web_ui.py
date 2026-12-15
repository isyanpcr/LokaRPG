from __future__ import annotations

import asyncio
import io
import re
import shutil
import struct
import subprocess
import tomllib
import zipfile
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

import lokarpg
from lokarpg.core.models import GameStyleProfile
from lokarpg.engines.rm_json.parser import DEFAULT_SYSTEM_DICT_PATH
from lokarpg.l10n.en_id.postedit import (
    DEFAULT_FORBIDDEN_WORDS_PATH,
    DEFAULT_POSTEDIT_RULES_PATH,
)
from lokarpg.translators.free_google import DEFAULT_SHORT_PHRASES_PATH
from lokarpg.web.job_manager import JobManager
from lokarpg.web.server import create_app

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURE_ROOT = REPO_ROOT / "tests" / "fixtures" / "sample_mv_game"


_ALLOWED_OLLAMA_ANCHOR_RE = re.compile(
    r"<a\b"
    r'(?=[^>]*\bid="link-ollama-download")'
    r'(?=[^>]*\bhref="https://ollama\.com/download")'
    r'(?=[^>]*\btarget="_blank")'
    r'(?=[^>]*\brel="noopener noreferrer")'
    r"[^>]*>",
    re.IGNORECASE,
)


def _assert_allowed_html_urls(html: str) -> None:
    matches = _ALLOWED_OLLAMA_ANCHOR_RE.findall(html)
    assert len(matches) == 1
    anchor_urls = re.findall(r"https?://[^\s\"'<>]+", matches[0], re.IGNORECASE)
    assert anchor_urls == ["https://ollama.com/download"]
    stripped = _ALLOWED_OLLAMA_ANCHOR_RE.sub("", html)
    assert not re.search(r"https?://(?!(?:127\.0\.0\.1|localhost)\b)", stripped, re.IGNORECASE)


def _copy_fixture_game(dst_root: Path) -> Path:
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
    return dst_root


@pytest.mark.anyio
async def test_web_ui_html_csp_static_assets_and_zero_external_cdns() -> None:
    app = create_app(port=18470, session_token="ui-tok-123")
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18470") as client:
        root = await client.get("/")
        assert root.status_code == 200
        assert "text/html" in root.headers.get("content-type", "")

        csp = root.headers.get("content-security-policy", "")
        assert "default-src 'self'" in csp
        assert "style-src 'self'" in csp
        assert "connect-src 'self'" in csp
        assert "object-src 'none'" in csp
        assert "base-uri 'none'" in csp
        assert "form-action 'self'" in csp
        assert "frame-ancestors 'none'" in csp
        assert "'unsafe-inline'" not in csp

        nonce_match = re.search(r"'nonce-([^']+)'", csp)
        assert nonce_match is not None
        nonce = nonce_match.group(1)

        html = root.text
        assert "<title>LokaRPG</title>" in html
        assert "<h1>LokaRPG</h1>" in html
        assert "Lokalisasi RPG Maker MV &amp; MZ (EN &rarr; ID)" in html
        assert f'<span class="version-label">v{lokarpg.__version__}</span>' in html
        assert f'<script nonce="{nonce}">window.__LOCAL_TOKEN__ = "ui-tok-123";</script>' in html
        assert '<link rel="icon"' in html
        assert '<link rel="apple-touch-icon"' in html
        assert 'src="/static/img/lokarpg_horizontal_light.png"' in html
        assert "/static/styles.css" in html
        assert "/static/app.js" in html
        assert 'data-artifact="mtool"' in html

        # 4-step wizard: Folder Game · Siapkan Mode · Proses · Hasil (no 5th step).
        step_pills = re.findall(r'class="step-pill"[^>]*data-step="(\d+)"', html)
        assert step_pills == ["1", "2", "3", "4"]
        assert ">Folder Game<" in html
        assert ">Siapkan Mode<" in html
        assert ">Proses<" in html
        assert ">Hasil<" in html
        assert 'id="step-5"' not in html
        assert 'id="btn-to-step-3"' not in html

        # Scan loading UX controls (spinner, inline banner, elapsed timer, Cancel button).
        assert 'id="btn-scan-path-label"' in html
        assert 'class="btn-spinner hidden"' in html
        assert 'id="scan-status-banner"' in html
        assert 'id="scan-status-text" role="status" aria-live="polite"' in html
        assert 'id="scan-elapsed"' in html
        assert 'id="btn-cancel-scan"' in html
        assert 'class="scan-progress-track"' in html

        # Merged Step 2 (Siapkan Mode): compact summary bar + collapsed <details> + mode switcher.
        step2_match = re.search(
            r'<section id="step-2"[^>]*>(.*?)</section>',
            html,
            re.DOTALL,
        )
        assert step2_match is not None
        step2_html = step2_match.group(1)
        assert 'id="btn-change-folder"' in step2_html
        assert 'id="scan-compact-total"' in step2_html
        assert 'id="scan-compact-breakdown"' in step2_html
        assert 'id="scan-details-disclosure"' in step2_html
        assert 'id="scan-details-summary"' in step2_html
        assert 'id="tab-mode-free"' in step2_html
        assert 'id="tab-mode-ai"' in step2_html
        assert 'id="btn-start-free"' in step2_html
        assert 'id="btn-start-free-label"' in step2_html
        assert 'id="btn-start-ai"' in step2_html
        assert 'id="btn-start-ai-label"' in step2_html
        assert 'id="ai-cost-rpd"' in step2_html

        # Step 3 (Proses) displays phase detail, duration strip, and telemetry panel.
        assert 'id="live-phase-detail"' in html
        assert 'id="live-duration-strip"' in html
        assert 'id="live-elapsed"' in html
        assert 'id="live-speed"' in html
        assert 'id="live-eta"' in html
        assert '<details id="live-telemetry-disclosure"' in html
        assert 'id="live-telemetry-summary"' in html
        assert 'id="live-timeline-list"' in html
        assert 'id="live-breakdown-list"' in html
        assert '<details id="live-events-disclosure"' in html
        assert 'id="live-events-list"' in html
        assert not re.search(r'<details\b[^>]*\bid="live-telemetry-disclosure"[^>]*\bopen\b', html)
        assert not re.search(r'<details\b[^>]*\bid="live-events-disclosure"[^>]*\bopen\b', html)

        # Step 4 (Hasil) displays collapsed final telemetry summary panel.
        assert '<details id="result-telemetry-disclosure"' in html
        assert 'id="result-telemetry-summary"' in html
        assert 'id="result-timeline-list"' in html
        assert 'id="result-breakdown-list"' in html
        assert '<details id="result-events-disclosure"' in html
        assert 'id="result-events-list"' in html
        assert not re.search(
            r'<details\b[^>]*\bid="result-telemetry-disclosure"[^>]*\bopen\b', html
        )
        assert not re.search(r'<details\b[^>]*\bid="result-events-disclosure"[^>]*\bopen\b', html)

        # Zero external CDNs, unauthorized external URLs, inline event handlers, or inline styles.
        _assert_allowed_html_urls(html)
        assert not re.search(r"\son[a-z]+\s*=", html, re.IGNORECASE)
        assert not re.search(r"<[a-z][^>]*\sstyle\s*=", html, re.IGNORECASE)

        # Unrendered HTML template must not be exposed under /static/.
        assert (await client.get("/static/index.html")).status_code == 404

        css = await client.get("/static/styles.css")
        assert css.status_code == 200
        assert "text/css" in css.headers.get("content-type", "")
        assert not re.search(r"https?://", css.text, re.IGNORECASE)
        assert "prefers-reduced-motion" in css.text
        assert ".btn-primary .btn-spinner" in css.text

        js = await client.get("/static/app.js")
        assert js.status_code == 200
        assert "javascript" in js.headers.get("content-type", "")
        assert not re.search(r"https?://", js.text, re.IGNORECASE)
        assert "innerHTML" not in js.text
        assert ".style." not in js.text
        assert "X-Local-Token" in js.text
        assert "/api/scan" in js.text
        assert "/api/estimate" in js.text
        assert "/api/profile" in js.text
        assert "/api/jobs" in js.text
        assert "AbortController" in js.text
        assert "aria-disabled" in js.text
        assert "Memindai…" in js.text
        assert "ai-cost-rpd" in js.text
        assert "estimated_requests" in js.text
        assert "rpd_limit" in js.text
        assert "billing_tier" in js.text
        assert "is-warn" in js.text
        assert "Menyiapkan terjemahan…" in js.text
        assert "isStartingJob" in js.text
        assert "Game berukuran besar" in js.text

        for img_url in (
            "/static/img/favicon-32x32.png",
            "/static/img/apple-touch-icon.png",
            "/static/img/lokarpg_horizontal_light.png",
        ):
            img_resp = await client.get(img_url)
            assert img_resp.status_code == 200, img_url
            assert img_resp.headers.get("content-type", "").startswith("image/png"), img_url
            assert img_resp.content[:8] == b"\x89PNG\r\n\x1a\n", img_url

        # Path traversal (slash and backslash) under /static must never leak repository files.
        trav = await client.get("/static/..%2F..%2Fpyproject.toml")
        assert trav.status_code in (400, 404)
        trav_win = await client.get("/static/..%5C..%5Cpyproject.toml")
        assert trav_win.status_code in (400, 404)

        # Provider dropdown, model preset dropdown, custom input, and /api/providers endpoint.
        assert 'id="ai-model-preset"' in html
        assert 'value="gemini-3.5-flash-lite"' in html
        assert 'value="mistral"' in html
        prov_resp = await client.get("/api/providers", headers={"X-Local-Token": "ui-tok-123"})
        assert prov_resp.status_code == 200
        prov_data = prov_resp.json()
        assert prov_data["default_provider"] == "gemini"
        assert "mistral" in prov_data["providers"]
        assert prov_data["providers"]["gemini"]["default_model"] == "gemini-3.5-flash-lite"
        assert prov_data["providers"]["mistral"]["paid_only"] is True


@pytest.mark.anyio
async def test_web_ui_hybrid_mode_presets_cancel_and_cross_mode_resume() -> None:
    app = create_app(port=18470, session_token="ui-tok-klaster5")
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18470") as client:
        html = (await client.get("/")).text
        css = (await client.get("/static/styles.css")).text
        js = (await client.get("/static/app.js")).text

        # Step 2: 3-card mode switcher + shared panel with hybrid routing note.
        step2_match = re.search(r'<section id="step-2"[^>]*>(.*?)</section>', html, re.DOTALL)
        assert step2_match is not None
        step2_html = step2_match.group(1)
        assert 'id="tab-mode-free"' in step2_html
        assert 'id="tab-mode-hybrid"' in step2_html
        assert 'id="tab-mode-ai"' in step2_html
        assert '<span class="mode-badge">Hemat Token</span>' in step2_html
        assert 'id="hybrid-routing-note"' in step2_html
        assert "DIALOGUE" in step2_html
        assert "UI_MENU" in step2_html

        # Step 3: PAUSED Cross-Mode Resume panel and preserved controls.
        step3_match = re.search(r'<section id="step-3"[^>]*>(.*?)</section>', html, re.DOTALL)
        assert step3_match is not None
        step3_html = step3_match.group(1)
        for required_id in (
            "btn-job-pause",
            "btn-job-resume",
            "btn-job-cancel",
            "resume-switch-panel",
            "resume-summary-text",
            "btn-resume-same",
            "btn-resume-free",
            "resume-switch-form",
            "resume-mode",
            "resume-provider",
            "resume-model-preset",
            "resume-model",
            "resume-base-url-group",
            "resume-base-url",
            "resume-cred-group",
            "resume-api-key",
            "btn-resume-save-cred",
            "btn-resume-switch",
        ):
            assert f'id="{required_id}"' in step3_html, required_id

        # CSS: 3-column mode switcher on desktop, 1-column on <= 640px, and zero URLs.
        assert not re.search(r"https?://", css, re.IGNORECASE)
        assert re.search(
            r"\.mode-switcher\s*\{[^}]*grid-template-columns:\s*repeat\(3,\s*minmax\(0,\s*1fr\)\)",
            css,
            re.DOTALL,
        )
        assert ".mode-badge" in css
        assert ".hybrid-routing-note" in css
        assert "@media (max-width: 640px)" in css

        # JS: zero innerHTML, zero URLs, Hybrid mode, updated presets, cancel/pause & resume UX.
        assert "innerHTML" not in js
        assert not re.search(r"https?://", js, re.IGNORECASE)
        for required_js_token in (
            "tab-mode-hybrid",
            "hybrid-routing-note",
            "Mulai Mode Hybrid",
            "Mulai Terjemahkan dengan AI",
            "unit AI",
            "unit gratis $0",
            "qwen/qwen3-32b",
            "qwen/qwen3-235b-a22b:free",
            "mistralai/mistral-small-3.2-24b-instruct",
            "deepseek-chat",
            "deepseek-reasoner",
            "deepseek-flash",
            "deepseek-v4-pro",
            "Membatalkan...",
            "Menjeda...",
            "resume-switch-panel",
            "btn-resume-same",
            "btn-resume-free",
            "btn-resume-switch",
            "btn-resume-save-cred",
            "resume-provider",
            "resume-model-preset",
        ):
            assert required_js_token in js, required_js_token


@pytest.mark.anyio
async def test_web_ui_gemini_billing_tier_controls_and_wiring() -> None:
    app = create_app(port=18470, session_token="ui-tok-billing")
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18470") as client:
        html = (await client.get("/")).text
        css = (await client.get("/static/styles.css")).text
        js = (await client.get("/static/app.js")).text

        step2_match = re.search(r'<section id="step-2"[^>]*>(.*?)</section>', html, re.DOTALL)
        assert step2_match is not None
        step2_html = step2_match.group(1)
        assert 'id="gemini-billing-tier-group"' in step2_html
        assert "billing-tier-pill" in step2_html
        assert 'data-billing-tier="free"' in step2_html
        assert 'data-billing-tier="paid"' in step2_html
        assert "Free Tier (12 RPM)" in step2_html
        assert "Paid Tier (Cepat)" in step2_html

        step3_match = re.search(r'<section id="step-3"[^>]*>(.*?)</section>', html, re.DOTALL)
        assert step3_match is not None
        step3_html = step3_match.group(1)
        assert 'id="resume-gemini-billing-tier-group"' in step3_html
        assert "resume-billing-tier-pill" in step3_html
        assert 'data-billing-tier="free"' in step3_html
        assert 'data-billing-tier="paid"' in step3_html

        # Strictly 4 steps and zero forbidden patterns.
        assert re.findall(r'class="step-pill"[^>]*data-step="(\d+)"', html) == ["1", "2", "3", "4"]
        assert not re.search(r"\son[a-z]+\s*=", html, re.IGNORECASE)
        assert not re.search(r"<[a-z][^>]*\sstyle\s*=", html, re.IGNORECASE)
        _assert_allowed_html_urls(html)
        assert not re.search(r"https?://", css, re.IGNORECASE)
        assert not re.search(r"https?://", js, re.IGNORECASE)
        assert "innerHTML" not in js

        assert ".billing-tier-pill" in css
        assert ".resume-billing-tier-pill" in css
        assert "min-height: 44px" in css

        for token in (
            "geminiBillingTier",
            "gemini-billing-tier-group",
            "resume-gemini-billing-tier-group",
            "billing-tier-pill",
            "resume-billing-tier-pill",
            "billing_tier",
        ):
            assert token in js, token


@pytest.mark.anyio
async def test_web_ui_custom_rules_disclosure_and_start_job_payload() -> None:
    app = create_app(port=18470, session_token="ui-tok-custom-rules")
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18470") as client:
        html = (await client.get("/")).text

        step2_match = re.search(r'<section id="step-2"[^>]*>(.*?)</section>', html, re.DOTALL)
        assert step2_match is not None
        step2_html = step2_match.group(1)
        assert 'id="custom-rules-disclosure"' in step2_html

        # Ensure #custom-rules-disclosure sits OUTSIDE both #panel-mode-free and #panel-mode-ai.
        free_panel_match = re.search(
            r'<div id="panel-mode-free"[^>]*>(.*?)</div>\s*<div id="panel-mode-ai"',
            step2_html,
            re.DOTALL,
        )
        assert free_panel_match is not None
        assert 'id="custom-rules-disclosure"' not in free_panel_match.group(1)

        ai_panel_match = re.search(
            r'<div id="panel-mode-ai"[^>]*>(.*)',
            step2_html,
            re.DOTALL,
        )
        assert ai_panel_match is not None
        assert 'id="custom-rules-disclosure"' not in ai_panel_match.group(1)

        for req_id in (
            "input-custom-glossary",
            "custom-glossary-badge",
            "btn-dl-glossary-template",
            "btn-clear-custom-glossary",
            "custom-glossary-error",
            "input-custom-qa-rules",
            "custom-qa-rules-badge",
            "btn-dl-qa-rules-template",
            "btn-clear-custom-qa-rules",
            "custom-qa-rules-error",
        ):
            assert f'id="{req_id}"' in step2_html, req_id


def test_web_ui_custom_rules_js_validation_and_payload() -> None:
    node_bin = shutil.which("node")
    assert node_bin is not None
    app_js_path = REPO_ROOT / "src" / "lokarpg" / "web" / "static" / "app.js"
    script = r"""
const fs = require("fs");
const assert = require("assert");
const code = fs.readFileSync(process.argv[1], "utf8");

function makeEl(id, extra = {}) {
  const classes = new Set(extra.hidden ? ["hidden"] : []);
  const attrs = {};
  const listeners = {};
  return {
    id,
    tagName: extra.tagName || "DIV",
    value: extra.value || "",
    textContent: "",
    files: [],
    dataset: extra.dataset || {},
    options: extra.options || [],
    children: [],
    open: false,
    style: {},
    classList: {
      add: (...c) => c.forEach((x) => classes.add(x)),
      remove: (...c) => c.forEach((x) => classes.delete(x)),
      toggle: (c, force) => {
        if (force === undefined) {
          if (classes.has(c)) classes.delete(c); else classes.add(c);
        } else if (force) classes.add(c); else classes.delete(c);
      },
      contains: (c) => classes.has(c),
    },
    setAttribute: (k, v) => { attrs[k] = String(v); },
    getAttribute: (k) => attrs[k] || null,
    removeAttribute: (k) => { delete attrs[k]; },
    addEventListener: (ev, fn) => { (listeners[ev] = listeners[ev] || []).push(fn); },
    dispatchEvent: async (ev) => {
      for (const fn of (listeners[ev.type] || [])) await fn(ev);
    },
    click: async () => {
      for (const fn of (listeners.click || [])) await fn({ preventDefault: () => {} });
    },
    querySelector: () => null,
    querySelectorAll: () => [],
    appendChild: (ch) => ch,
    append: () => {},
    replaceChildren: () => {},
    remove: () => {},
    select: () => {},
    focus: () => {},
    scrollIntoView: () => {},
    getBoundingClientRect: () => ({ top: 0, bottom: 0, left: 0, right: 0, width: 0, height: 0 }),
  };
}

const ids = {};
const allIds = [
  "global-alert", "global-alert-text", "btn-dismiss-alert",
  "input-project-path", "btn-browse-folder", "btn-scan-path", "btn-scan-path-label",
  "scan-status-banner", "scan-status-text", "scan-elapsed", "btn-cancel-scan",
  "input-zip-file", "btn-scan-zip", "step-1", "step-2", "step-3", "step-4",
  "btn-change-folder", "tab-mode-free", "tab-mode-hybrid", "tab-mode-ai",
  "panel-mode-free", "panel-mode-ai", "hybrid-routing-note",
  "ai-provider", "ai-model-preset", "ai-model", "ai-model-hint", "ai-provider-notice",
  "gemini-billing-tier-group", "base-url-group", "ai-base-url", "credential-panel",
  "cred-status-badge", "ai-api-key", "btn-save-cred", "btn-delete-cred",
  "ollama-status-card", "ollama-status-badge", "btn-ollama-recheck",
  "ollama-status-message", "ollama-setup-guide", "ollama-download-row",
  "link-ollama-download", "ollama-pull-row", "ollama-pull-cmd",
  "btn-copy-ollama-pull", "ollama-copy-feedback",
  "ai-cost-range", "ai-cost-tokens", "ai-cost-note",
  "profiler-disclosure", "btn-run-profiler", "profile-yaml",
  "custom-rules-disclosure",
  "input-custom-glossary", "custom-glossary-badge", "btn-dl-glossary-template",
  "btn-clear-custom-glossary", "custom-glossary-error",
  "input-custom-qa-rules", "custom-qa-rules-badge", "btn-dl-qa-rules-template",
  "btn-clear-custom-qa-rules", "custom-qa-rules-error",
  "btn-start-free", "btn-start-free-label", "btn-start-ai", "btn-start-ai-label",
  "live-stage-title", "live-stage-desc", "job-progress", "live-progress-pct",
  "live-status-label", "live-phase-detail", "live-current-file", "live-completed",
  "live-translated", "live-cache-hits", "live-retries", "live-quarantined",
  "live-skipped", "live-duration-strip", "live-elapsed", "live-speed", "live-eta",
  "live-telemetry-disclosure", "live-telemetry-summary", "live-timeline-list",
  "live-breakdown-list", "live-metric-req-ai", "live-metric-req-free",
  "live-metric-429", "live-metric-rpm", "live-events-disclosure",
  "live-events-summary", "live-events-list", "status-connection", "btn-job-pause",
  "btn-job-resume", "btn-job-cancel", "btn-job-back-settings",
  "scan-game-title", "scan-engine-badge", "scan-layout-kind", "scan-data-dir",
  "stat-total-units", "stat-dialogues", "stat-choices", "stat-scrolls",
  "stat-displaynames", "stat-protected", "scan-compact-total",
  "scan-compact-breakdown", "scan-details-summary", "scan-details-disclosure",
  "scan-engine-notes", "scan-plugins-list"
];
for (const id of allIds) {
  const isSel = id.endsWith("-provider") || id.endsWith("-preset");
  ids[id] = makeEl(id, { tagName: isSel ? "SELECT" : "DIV" });
}
ids["ai-provider"].value = "gemini";

const docListeners = {};
const postedJobs = [];
global.window = {
  __LOCAL_TOKEN__: "tok",
  sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  setTimeout: () => 1,
  clearTimeout: () => {},
  setInterval: () => 1,
  clearInterval: () => {},
  matchMedia: () => ({ matches: false }),
  scrollTo: () => {},
  URL: { createObjectURL: () => "blob:1", revokeObjectURL: () => {} },
};
global.URL = global.window.URL;
global.document = {
  getElementById: (id) => {
    if (!ids[id]) {
      const isSel = id.endsWith("-provider") || id.endsWith("-preset") || id === "resume-mode";
      ids[id] = makeEl(id, { tagName: isSel ? "SELECT" : "DIV" });
    }
    return ids[id];
  },
  querySelectorAll: () => [],
  createElement: (tag) => makeEl("", { tagName: tag.toUpperCase() }),
  addEventListener: (ev, fn) => { (docListeners[ev] = docListeners[ev] || []).push(fn); },
  body: { appendChild: () => {} },
  visibilityState: "visible",
};
global.BroadcastChannel = undefined;

let validateOk = true;
global.fetch = async (url, opts) => {
  if (url === "/api/scan") {
    return {
      ok: true, status: 200,
      json: async () => ({
        scan_id: "scan-cr", game_title: "Sample", engine: "mv",
        translatable_units: 10, dialogue_blocks: 5, choice_groups: 2,
        scroll_blocks: 0, display_names_count: 1, protected_logic_count: 1,
        active_plugins: [],
      }),
    };
  }
  if (url === "/api/custom-rules/validate") {
    if (!validateOk) {
      return { ok: false, status: 400, json: async () => ({ detail: "Invalid YAML" }) };
    }
    return {
      ok: true,
      status: 200,
      json: async () => ({
        valid: true,
        summary: { terms: 1, avoid: 1, replacements: 0, forbidden: 0 },
      }),
    };
  }
  if (url === "/api/jobs") {
    const parsed = JSON.parse(opts.body);
    postedJobs.push(parsed);
    return {
      ok: true,
      status: 200,
      json: async () => ({
        job_id: "job-cr-" + postedJobs.length,
        status: "queued",
        phase: "preparing",
        phase_steps: [],
      }),
    };
  }
  if (url.endsWith("/events")) {
    return {
      ok: true,
      status: 200,
      body: {
        getReader: () => ({ read: async () => ({ done: true }), cancel: async () => {} }),
      },
    };
  }
  return { ok: true, status: 200, json: async () => ({}) };
};

eval(code);

(async () => {
  for (const fn of (docListeners.DOMContentLoaded || [])) await fn();
  ids["input-project-path"].value = "D:/Game";
  await ids["btn-scan-path"].click();
  await new Promise((r) => setTimeout(r, 15));

  // Invalid custom glossary blocks startJob.
  validateOk = false;
  ids["input-custom-glossary"].files = [{ name: "bad.yaml", size: 20, text: async () => "bad: [" }];
  await ids["input-custom-glossary"].dispatchEvent({ type: "change" });
  await new Promise((r) => setTimeout(r, 15));
  assert(!ids["custom-glossary-error"].classList.contains("hidden"));
  await ids["btn-start-free"].click();
  assert.strictEqual(postedJobs.length, 0);

  // Valid custom glossary & qa rules pass in both free and ai modes.
  validateOk = true;
  ids["input-custom-glossary"].files = [
    { name: "g.yaml", size: 20, text: async () => "Potion: Ramuan\n" },
  ];
  await ids["input-custom-glossary"].dispatchEvent({ type: "change" });
  ids["input-custom-qa-rules"].files = [
    { name: "q.yaml", size: 25, text: async () => "prompt_avoid_words:\n  - yakni\n" },
  ];
  await ids["input-custom-qa-rules"].dispatchEvent({ type: "change" });
  await new Promise((r) => setTimeout(r, 15));

  await ids["btn-start-free"].click();
  await new Promise((r) => setTimeout(r, 15));
  assert.strictEqual(postedJobs[0].mode, "free");
  assert.strictEqual(postedJobs[0].custom_glossary_yaml, "Potion: Ramuan\n");
  assert.strictEqual(postedJobs[0].custom_qa_rules_yaml, "prompt_avoid_words:\n  - yakni\n");

  await ids["btn-start-ai"].click();
  await new Promise((r) => setTimeout(r, 15));
  assert.strictEqual(postedJobs[1].custom_glossary_yaml, "Potion: Ramuan\n");
  assert.strictEqual(postedJobs[1].custom_qa_rules_yaml, "prompt_avoid_words:\n  - yakni\n");
  process.exit(0);
})().catch((err) => { console.error(err); process.exit(1); });
"""
    proc = subprocess.run(
        [node_bin, "-e", script, str(app_js_path)],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"Node probe failed:\n{proc.stdout}\n{proc.stderr}"


@pytest.mark.anyio
async def test_web_ui_ollama_status_card_presets_and_error_recovery() -> None:
    app = create_app(port=18470, session_token="ui-tok-ollama")
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18470") as client:
        html = (await client.get("/")).text
        css = (await client.get("/static/styles.css")).text
        js = (await client.get("/static/app.js")).text

        _assert_allowed_html_urls(html)
        assert not re.search(r"https?://", css, re.IGNORECASE)
        assert not re.search(r"https?://", js, re.IGNORECASE)
        assert "innerHTML" not in js
        assert not re.search(r"\son[a-z]+\s*=", html, re.IGNORECASE)
        assert not re.search(r"<[a-z][^>]*\sstyle\s*=", html, re.IGNORECASE)

        step2_match = re.search(r'<section id="step-2"[^>]*>(.*?)</section>', html, re.DOTALL)
        assert step2_match is not None
        step2_html = step2_match.group(1)

        card_match = re.search(
            r'<div id="ollama-status-card"[^>]*class="section-band ollama-status-card hidden"'
            r"[^>]*>(.*?)<div class=\"cost-strip\">",
            step2_html,
            re.DOTALL,
        )
        assert card_match is not None
        card_html = card_match.group(1)
        assert "Status Ollama Lokal" in card_html
        assert 'id="ollama-status-badge"' in card_html
        assert 'id="btn-ollama-recheck"' in card_html
        assert "Cek Ulang" in card_html
        assert 'id="ollama-status-message"' in card_html
        assert 'role="status"' in card_html
        assert 'aria-live="polite"' in card_html
        assert 'id="ollama-setup-guide"' in card_html
        assert "ollama-setup-guide hidden" in card_html
        assert 'id="ollama-download-row"' in card_html
        assert 'id="link-ollama-download"' in card_html
        assert 'href="https://ollama.com/download"' in card_html
        assert 'target="_blank"' in card_html
        assert 'rel="noopener noreferrer"' in card_html
        assert 'id="ollama-pull-row"' in card_html
        assert 'id="ollama-pull-cmd"' in card_html
        assert "ollama pull gemma4:12b" in card_html
        assert 'id="btn-copy-ollama-pull"' in card_html
        assert "Salin Perintah" in card_html
        assert 'id="ollama-copy-feedback"' in card_html

        step3_match = re.search(r'<section id="step-3"[^>]*>(.*?)</section>', html, re.DOTALL)
        assert step3_match is not None
        step3_html = step3_match.group(1)
        sec_ctrl = re.search(
            r'<div class="secondary-controls">(.*?)</div>',
            step3_html,
            re.DOTALL,
        )
        assert sec_ctrl is not None
        assert 'id="btn-job-back-settings"' in sec_ctrl.group(1)
        assert "Kembali ke Pengaturan" in sec_ctrl.group(1)
        assert "hidden" in sec_ctrl.group(1)

        for css_token in (
            ".ollama-status-card",
            ".ollama-setup-guide",
            ".status-tag-warn",
            ".btn-compact",
            "overflow-wrap: anywhere",
        ):
            assert css_token in css, css_token

        for js_token in (
            "/api/ollama/status",
            "checkOllamaStatus",
            "requestSeq",
            "ollama-status-card",
            "ollama-status-badge",
            "ollama-status-message",
            "ollama-setup-guide",
            "ollama-download-row",
            "ollama-pull-row",
            "ollama-pull-cmd",
            "btn-ollama-recheck",
            "btn-copy-ollama-pull",
            "ollama-copy-feedback",
            "Belum Terdeteksi",
            "URL Tidak Valid",
            "[Terpasang]",
            ":latest",
            "btn-job-back-settings",
            "ollama.com/download",
            "ollama pull ",
            "Lokal 12B (~8 GB, RAM >=12 GB)",
            "Lokal ringan 4B (~5 GB, RAM >=8 GB)",
            "Lokal MoE 26B (~17 GB, RAM >=24 GB)",
            "Lokal 31B (~20 GB, RAM >=24 GB)",
            "Lokal 8B (~5 GB, RAM >=8 GB)",
            "Lokal 14B (~9 GB, RAM >=16 GB)",
            "Model Asia Tenggara (~5 GB, RAM >=8 GB)",
            "Khusus Stage 2 (~8 GB, bukan Stage 1)",
        ):
            assert js_token in js, js_token

        for err_pattern in (
            "ai transport error",
            "connecterror",
            "connection refused",
            "all connection attempts failed",
            "timed out",
            "not found",
        ):
            assert err_pattern in js.lower(), err_pattern

        # Failed job alert must localize snap.error before prefixing.
        assert re.search(
            r"localizeErrorMessage\(snap\.error\b",
            js,
        )

        node_bin = shutil.which("node")
        if node_bin:
            _run_app_js_behavior_probe(node_bin, REPO_ROOT / "src/lokarpg/web/static/app.js")


def _run_app_js_behavior_probe(node_bin: str, app_js_path: Path) -> None:
    """Execute app.js against a lightweight DOM stub to verify runtime Ollama UI behavior."""
    script = """
const fs = require("fs");
const assert = require("assert");
const code = fs.readFileSync(process.argv[1], "utf8");

function makeClassList(initial = []) {
  const set = new Set(initial);
  return {
    add: (...c) => c.forEach((x) => set.add(x)),
    remove: (...c) => c.forEach((x) => set.delete(x)),
    toggle: (c, force) => {
      if (force === undefined) {
        if (set.has(c)) { set.delete(c); return false; }
        set.add(c); return true;
      }
      if (force) set.add(c); else set.delete(c);
      return Boolean(force);
    },
    contains: (c) => set.has(c),
  };
}

function makeEl(id, extra = {}) {
  const attrs = {};
  const listeners = {};
  const children = [];
  const el = {
    id,
    value: "",
    max: 100,
    textContent: "",
    className: "",
    disabled: false,
    open: false,
    readOnly: false,
    options: [],
    children,
    dataset: {},
    files: [],
    style: {},
    classList: makeClassList(extra.hidden ? ["hidden"] : []),
    setAttribute: (k, v) => { attrs[k] = String(v); },
    getAttribute: (k) => attrs[k] ?? null,
    removeAttribute: (k) => { delete attrs[k]; },
    addEventListener: (ev, fn) => { (listeners[ev] = listeners[ev] || []).push(fn); },
    dispatchEvent: async (ev) => {
      for (const fn of (listeners[ev.type] || [])) await fn(ev);
    },
    click: async () => {
      for (const fn of (listeners.click || [])) await fn({ target: el });
    },
    focus: () => {},
    select: () => {},
    remove: () => {},
    appendChild: (child) => {
      children.push(child);
      if (el.tagName === "SELECT") el.options.push(child);
      return child;
    },
    append: (...nodes) => {
      nodes.forEach((n) => {
        if (typeof n === "string") {
          children.push({ textContent: n, children: [] });
        } else {
          children.push(n);
          if (el.tagName === "SELECT") el.options.push(n);
        }
      });
    },
    replaceChildren: (...nodes) => {
      children.length = 0;
      if (el.tagName === "SELECT") el.options = [];
      nodes.forEach((n) => {
        if (typeof n === "string") {
          children.push({ textContent: n, children: [] });
        } else {
          children.push(n);
          if (el.tagName === "SELECT") el.options.push(n);
        }
      });
    },
    querySelector: () => null,
    getBoundingClientRect: () => ({ top: 10 }),
    ...extra,
  };
  return el;
}

const ids = {};
const allIds = [
  "step-1", "step-2", "step-3", "step-4", "global-alert", "global-alert-text",
  "btn-close-alert", "btn-pick-folder", "btn-scan-path", "btn-scan-path-label",
  "input-project-path", "btn-scan-zip", "input-zip-file", "btn-cancel-scan",
  "scan-status-banner", "scan-status-text", "scan-elapsed", "btn-change-folder",
  "tab-mode-free", "tab-mode-hybrid", "tab-mode-ai", "panel-mode-free",
  "panel-mode-ai", "hybrid-routing-note", "ai-provider", "ai-model-preset",
  "ai-model", "ai-model-hint", "ai-provider-notice", "gemini-billing-tier-group",
  "base-url-group", "ai-base-url", "credential-panel", "cred-status-badge",
  "ai-api-key", "btn-save-cred", "btn-delete-cred", "ollama-status-card",
  "ollama-status-badge", "btn-ollama-recheck", "ollama-status-message",
  "ollama-setup-guide", "ollama-download-row", "link-ollama-download",
  "ollama-pull-row", "ollama-pull-cmd", "btn-copy-ollama-pull",
  "ollama-copy-feedback", "ai-cost-range", "ai-cost-tokens", "ai-cost-note",
  "profiler-disclosure", "btn-run-profiler", "profile-yaml", "btn-start-free",
  "btn-start-free-label", "btn-start-ai", "btn-start-ai-label",
  "live-stage-title", "live-stage-desc", "job-progress", "live-progress-pct",
  "live-status-label", "live-phase-detail", "live-current-file", "live-completed",
  "live-translated", "live-cache-hits", "live-retries", "live-quarantined",
  "live-skipped", "live-duration-strip", "live-elapsed", "live-speed", "live-eta",
  "live-telemetry-disclosure", "live-telemetry-summary", "live-timeline-list",
  "live-breakdown-list", "live-metric-req-ai", "live-metric-req-free",
  "live-metric-429", "live-metric-rpm", "live-events-disclosure",
  "live-events-summary", "live-events-list", "status-connection", "btn-job-pause", "btn-job-resume",
  "btn-job-cancel", "btn-job-back-settings", "resume-switch-panel",
  "resume-summary-text", "btn-resume-same", "btn-resume-free",
  "resume-switch-disclosure", "resume-mode", "resume-provider",
  "resume-model-preset", "resume-model", "resume-model-hint",
  "resume-provider-notice", "resume-gemini-billing-tier-group",
  "resume-base-url-group", "resume-base-url", "resume-cred-group",
  "resume-api-key", "btn-resume-save-cred", "btn-resume-switch",
  "btn-import-xlsx", "input-import-xlsx", "cov-percent", "cov-units",
  "cov-qa-flags", "cov-quarantined", "cov-mapinfos", "cov-logic",
  "cov-asset-note", "install-guide-box", "result-telemetry-disclosure",
  "result-telemetry-summary", "result-timeline-list", "result-breakdown-list",
  "result-metric-req-ai", "result-metric-req-free", "result-metric-429",
  "result-metric-rpm", "result-events-disclosure", "result-events-summary",
  "result-events-list", "tbody-qa-flagged", "tbody-preview",
  "scan-game-title", "scan-engine-badge", "scan-layout-kind", "scan-data-dir",
  "stat-total-units", "stat-dialogues", "stat-choices", "stat-scrolls",
  "stat-displaynames", "stat-protected", "scan-compact-total",
  "scan-compact-breakdown", "scan-details-summary", "scan-details-disclosure",
  "scan-engine-notes", "scan-plugins-list"
];
const hiddenInit = new Set([
  "step-2", "step-3", "step-4", "global-alert",
  "ollama-status-card", "btn-job-back-settings"
]);
for (const id of allIds) {
  const isSel = id.endsWith("-provider") || id.endsWith("-preset") || id === "resume-mode";
  ids[id] = makeEl(id, { tagName: isSel ? "SELECT" : "DIV", hidden: hiddenInit.has(id) });
}
ids["ai-provider"].value = "gemini";

const docListeners = {};
const stepPills = [1, 2, 3, 4].map((n) => makeEl("pill-" + n, { dataset: { step: String(n) } }));

let intervalIdSeq = 1;
const activeIntervals = new Map();
const clearedIntervals = [];
let fakeNow = 1000000;
const origDateNow = Date.now;
Date.now = () => fakeNow;

global.window = {
  __LOCAL_TOKEN__: "tok",
  sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  setTimeout: () => 1,
  clearTimeout: () => {},
  setInterval: (fn, ms) => {
    const id = intervalIdSeq++;
    activeIntervals.set(id, { fn, ms });
    return id;
  },
  clearInterval: (id) => {
    clearedIntervals.push(id);
    activeIntervals.delete(id);
  },
  matchMedia: () => ({ matches: false }),
};
global.document = {
  getElementById: (id) => ids[id] || null,
  querySelectorAll: (sel) => (sel === ".step-pill" ? stepPills : []),
  createElement: (tag) => makeEl("", { tagName: tag.toUpperCase() }),
  addEventListener: (ev, fn) => { (docListeners[ev] = docListeners[ev] || []).push(fn); },
  body: { appendChild: () => {} },
  execCommand: () => true,
  visibilityState: "visible",
};
global.navigator = { clipboard: { writeText: async () => {} } };
global.BroadcastChannel = undefined;

let nextStatusImpl = async () => ({
  reachable: true,
  base_url: "http://localhost:11434",
  models: ["gemma4:12b", "sailor2:latest"],
  error_code: null,
  message: "Ollama lokal aktif (2 model terpasang).",
});
let nextProfileErr = null;
let nextJobSnap = null;
let statusCalls = 0;

global.fetch = async (url) => {
  if (url.startsWith("/api/ollama/status")) {
    statusCalls += 1;
    const payload = await nextStatusImpl(url, statusCalls);
    return { ok: true, status: 200, json: async () => payload };
  }
  if (url === "/api/scan") {
    return {
      ok: true,
      status: 200,
      json: async () => ({
        scan_id: "scan-1",
        game_title: "Sample",
        engine: "mv",
        translatable_units: 10,
        dialogue_blocks: 5,
        choice_groups: 2,
        scroll_blocks: 0,
        display_names_count: 1,
        protected_logic_count: 1,
        active_plugins: [],
      }),
    };
  }
  if (url === "/api/profile") {
    if (nextProfileErr) {
      return { ok: false, status: 502, json: async () => ({ detail: nextProfileErr }) };
    }
    return { ok: true, status: 200, json: async () => ({ profile_yaml: "tone: santai" }) };
  }
  if (url.endsWith("/events")) {
    return {
      ok: true,
      status: 200,
      body: {
        getReader: () => ({
          read: async () => ({ done: true, value: undefined }),
          cancel: async () => {},
        }),
      },
    };
  }
  if (url.endsWith("/summary")) {
    return {
      ok: true,
      status: 200,
      json: async () => ({
        coverage: {
          translated_percent: 100,
          translated_units: 10,
          total_units: 10,
          qa_flagged_count: 0,
          quarantined_count: 0,
          mapinfos_untouched: true,
          untouched_logic_total: 1,
          engine: "mv",
          quarantined_items: [],
          system_report: {},
        },
        qa_flagged_items: [],
        preview_samples: [],
      }),
    };
  }
  if (url === "/api/jobs") {
    if (nextJobSnap) return { ok: true, status: 200, json: async () => nextJobSnap };
    return { ok: true, status: 200, json: async () => [] };
  }
  if (url === "/api/providers") {
    return { ok: false, status: 500, json: async () => ({}) };
  }
  return { ok: true, status: 200, json: async () => ({}) };
};

eval(code);

(async () => {
  for (const fn of (docListeners.DOMContentLoaded || [])) await fn();
  await new Promise((r) => setTimeout(r, 20));

  // Scan folder to unlock Step 2 and set scanId.
  ids["input-project-path"].value = "D:/Game";
  await ids["btn-scan-path"].click();
  await new Promise((r) => setTimeout(r, 20));
  assert(!ids["step-2"].classList.contains("hidden"));

  // Switch to AI + Ollama: checks /api/ollama/status & marks [Terpasang] cleanly.
  await ids["tab-mode-ai"].click();
  ids["ai-provider"].value = "ollama";
  await ids["ai-provider"].dispatchEvent({ type: "change" });
  await new Promise((r) => setTimeout(r, 20));

  assert(!ids["ollama-status-card"].classList.contains("hidden"));
  assert.strictEqual(ids["ollama-status-badge"].textContent, "Aktif · 2 model");
  assert(ids["ollama-setup-guide"].classList.contains("hidden"));
  assert(ids["ollama-download-row"].classList.contains("hidden"));

  const getOpt = (val) => ids["ai-model-preset"].options.find((o) => o.value === val);
  assert(getOpt("gemma4:12b").textContent.endsWith("[Terpasang]"));
  assert(getOpt("sailor2").textContent.endsWith("[Terpasang]"));
  assert(!getOpt("qwen3:8b").textContent.includes("[Terpasang]"));

  // Repeated check must never duplicate [Terpasang].
  await ids["btn-ollama-recheck"].click();
  await new Promise((r) => setTimeout(r, 20));
  assert.strictEqual(getOpt("gemma4:12b").textContent.split("[Terpasang]").length - 1, 1);

  // Race guard: stale slow response must not overwrite newer response.
  let resolveStale;
  const stalePromise = new Promise((r) => { resolveStale = r; });
  nextStatusImpl = async (_url, callNum) => {
    if (callNum === 3) return stalePromise;
    return {
      reachable: true,
      base_url: "http://localhost:11434",
      models: ["gemma4:12b"],
      error_code: null,
      message: "Ollama lokal aktif (1 model terpasang).",
    };
  };
  const firstRecheck = ids["btn-ollama-recheck"].click();
  await new Promise((r) => setTimeout(r, 5));
  await ids["btn-ollama-recheck"].click();
  await new Promise((r) => setTimeout(r, 15));
  resolveStale({
    reachable: false,
    base_url: "http://localhost:11434",
    models: [],
    error_code: "unreachable",
    message: "Stale failure",
  });
  await firstRecheck;
  await new Promise((r) => setTimeout(r, 15));
  assert.strictEqual(ids["ollama-status-badge"].textContent, "Aktif · 1 model");

  // Selecting uninstalled model shows pull command row while download stays hidden.
  ids["ai-model-preset"].value = "qwen3:8b";
  await ids["ai-model-preset"].dispatchEvent({ type: "change" });
  assert(!ids["ollama-setup-guide"].classList.contains("hidden"));
  assert(ids["ollama-download-row"].classList.contains("hidden"));
  assert(!ids["ollama-pull-row"].classList.contains("hidden"));
  assert.strictEqual(ids["ollama-pull-cmd"].textContent, "ollama pull qwen3:8b");

  // Custom model input updates pull command live, and empty custom model hides pull row.
  ids["ai-model-preset"].value = "__custom__";
  await ids["ai-model-preset"].dispatchEvent({ type: "change" });
  ids["ai-model"].value = "llama3.2";
  await ids["ai-model"].dispatchEvent({ type: "input" });
  assert.strictEqual(ids["ollama-pull-cmd"].textContent, "ollama pull llama3.2");

  ids["ai-model"].value = "";
  await ids["ai-model"].dispatchEvent({ type: "input" });
  assert(ids["ollama-pull-row"].classList.contains("hidden"));
  assert(ids["ollama-setup-guide"].classList.contains("hidden"));
  assert(!ids["ollama-status-message"].textContent.includes("belum terpasang"));

  // Invalid URL shows "URL Tidak Valid" warning badge and setup guide.
  nextStatusImpl = async () => ({
    reachable: false,
    base_url: "ftp://bad",
    models: [],
    error_code: "invalid_url",
    message: "URL Ollama tidak valid.",
  });
  await ids["btn-ollama-recheck"].click();
  await new Promise((r) => setTimeout(r, 15));
  assert.strictEqual(ids["ollama-status-badge"].textContent, "URL Tidak Valid");
  assert(ids["ollama-status-badge"].className.includes("status-tag-warn"));
  assert(!ids["ollama-setup-guide"].classList.contains("hidden"));
  assert(!ids["ollama-download-row"].classList.contains("hidden"));

  // Auto-profiler raw error localizes to Indonesian mentioning ollama.com/download.
  nextProfileErr = "AI transport error: ConnectError: connection refused";
  await ids["btn-run-profiler"].click();
  await new Promise((r) => setTimeout(r, 15));
  assert(ids["global-alert-text"].textContent.includes("ollama.com/download"));

  // Failed job localizes 404 before prefixing and shows Step 3 back button.
  nextJobSnap = {
    job_id: "job-1",
    scan_id: "scan-1",
    status: "failed",
    mode: "hybrid",
    provider: "ollama",
    model_id: "qwen3:8b",
    error: "Provider 'ollama' returned HTTP 404: model 'qwen3:8b' not found",
    completed_units: 0,
    total_units: 10,
  };
  await ids["btn-start-ai"].click();
  await new Promise((r) => setTimeout(r, 15));
  assert(!ids["step-3"].classList.contains("hidden"));
  assert(!ids["btn-job-back-settings"].classList.contains("hidden"));
  assert.strictEqual(
    ids["global-alert-text"].textContent,
    "Penerjemahan gagal: Model 'qwen3:8b' belum diunduh di Ollama lokal. " +
      "Jalankan perintah: ollama pull qwen3:8b"
  );

  // Clicking Kembali ke Pengaturan clears alert, goes to Step 2, and rechecks Ollama.
  const callsBeforeBack = statusCalls;
  await ids["btn-job-back-settings"].click();
  await new Promise((r) => setTimeout(r, 15));
  assert(ids["global-alert"].classList.contains("hidden"));
  assert(!ids["step-2"].classList.contains("hidden"));
  assert(statusCalls > callsBeforeBack);

  // Mode Gratis or non-Ollama provider must NOT mislocalize generic transport errors as Ollama.
  assert.strictEqual(ids["ai-provider"].value, "ollama");
  await ids["tab-mode-free"].click();
  nextJobSnap = {
    job_id: "job-free-1",
    scan_id: "scan-1",
    status: "failed",
    mode: "free",
    provider: "google_free",
    model_id: "clients5+gtx",
    error: "AI transport error: ConnectError: connection refused",
    completed_units: 0,
    total_units: 10,
  };
  await ids["btn-start-free"].click();
  await new Promise((r) => setTimeout(r, 15));
  assert(!ids["global-alert-text"].textContent.includes("ollama.com/download"));
  assert(ids["global-alert-text"].textContent.includes("AI transport error"));
  await ids["btn-job-back-settings"].click();
  await new Promise((r) => setTimeout(r, 15));
  await ids["tab-mode-ai"].click();
  await new Promise((r) => setTimeout(r, 15));

  // Switching away from Ollama hides card and clears [Terpasang] annotations.
  ids["ai-provider"].value = "gemini";
  await ids["ai-provider"].dispatchEvent({ type: "change" });
  assert(ids["ollama-status-card"].classList.contains("hidden"));
  assert(ids["ai-model-preset"].options.every((o) => !o.textContent.includes("[Terpasang]")));

  // Telemetry UI: duration strip, 1s ticker, timeline, breakdown, events, and Step 4.
  function flattenText(node) {
    if (!node) return "";
    let out = node.textContent || "";
    if (Array.isArray(node.children)) {
      for (const ch of node.children) out += " " + flattenText(ch);
    }
    return out.trim();
  }
  function findByTag(node, tag) {
    const out = [];
    if (node.tagName === tag) out.push(node);
    if (Array.isArray(node.children)) {
      for (const ch of node.children) out.push(...findByTag(ch, tag));
    }
    return out;
  }

  const runningSnap = {
    job_id: "job-tel-1",
    scan_id: "scan-1",
    status: "running",
    mode: "hybrid",
    provider: "gemini",
    model_id: "gemini-3.5-flash-lite",
    completed_units: 5,
    total_units: 10,
    translated_units: 5,
    elapsed_seconds: 65,
    paused_seconds: 0,
    units_per_minute: 24.5,
    eta_seconds: 120,
    phase_steps: [
      {
        id: "prepare",
        label: "Persiapan & Cache",
        status: "done",
        elapsed_seconds: 3.4,
        detail: "10 unit dimuat",
      },
      {
        id: "profiling",
        label: "Auto-Profiler",
        status: "skipped",
        elapsed_seconds: 0,
        detail: "Dilewati",
      },
      {
        id: "free_translate",
        label: "Terjemahan Gratis",
        status: "done",
        elapsed_seconds: 14.2,
        detail: "3 unit",
      },
      {
        id: "ai_translate",
        label: "Terjemahan AI",
        status: "running",
        elapsed_seconds: 47.4,
        detail: "Map001.json",
      },
      {
        id: "export",
        label: "Susun Layout & QA",
        status: "pending",
        elapsed_seconds: 0,
        detail: "",
      },
    ],
    timing_breakdown: {
      pacer_wait_seconds: 40,
      api_network_seconds: 15,
      retry_backoff_seconds: 5,
      local_cpu_db_seconds: 5,
      requests_ai: 12,
      requests_free: 3,
      rate_limit_429_count: 1,
      retry_count: 2,
      effective_rpm: 11.2,
    },
    recent_events: [
      { offset_seconds: 12, level: "info", message: "Memulai terjemahan AI" },
      { offset_seconds: 45, level: "warn", message: "Rate limit 429, jeda 5 dtk" },
    ],
  };

  // Warmup & non-running ETA placeholder states before numeric ETA arrives.
  nextJobSnap = {
    ...runningSnap,
    phase: "preparing",
    units_per_minute: null,
    eta_seconds: null,
  };
  await ids["btn-start-ai"].click();
  await new Promise((r) => setTimeout(r, 15));
  assert.strictEqual(ids["live-speed"].textContent, "— unit/mnt");
  assert.strictEqual(ids["live-eta"].textContent, "—");

  for (const buildPhase of ["finalizing", "layout", "qa", "packaging", "exporting"]) {
    for (const etaVal of [null, 0]) {
      nextJobSnap = {
        ...runningSnap,
        phase: buildPhase,
        units_per_minute: 350,
        eta_seconds: etaVal,
      };
      await ids["btn-start-ai"].click();
      await new Promise((r) => setTimeout(r, 10));
      assert.strictEqual(ids["live-eta"].textContent, "—", `Expected dash for ${buildPhase}`);
      assert.notStrictEqual(ids["live-eta"].textContent, "00m 00d");
    }
  }

  for (const etaVal of [null, 0]) {
    nextJobSnap = {
      ...runningSnap,
      phase: "translating",
      units_per_minute: null,
      eta_seconds: etaVal,
    };
    await ids["btn-start-ai"].click();
    await new Promise((r) => setTimeout(r, 10));
    assert.strictEqual(ids["live-eta"].textContent, "Menghitung…");
    assert.notStrictEqual(ids["live-eta"].textContent, "00m 00d");
  }

  nextJobSnap = runningSnap;
  await ids["btn-start-ai"].click();
  await new Promise((r) => setTimeout(r, 15));

  assert.strictEqual(ids["live-elapsed"].textContent, "01m 05d");
  assert.strictEqual(ids["live-speed"].textContent, "24,5 unit/mnt");
  assert.strictEqual(ids["live-eta"].textContent, "02m 00d");
  assert(ids["live-telemetry-summary"].textContent.includes("01m 05d"));
  const summaryText = ids["live-telemetry-summary"].textContent;
  assert(summaryText.includes("4/5 tahap") || summaryText.includes("3/5 tahap"));

  assert.strictEqual(ids["live-timeline-list"].children.length, 5);
  const tlText = flattenText(ids["live-timeline-list"]);
  assert(
    tlText.includes("✓")
    && tlText.includes("●")
    && tlText.includes("–")
    && tlText.includes("○"),
  );
  assert(tlText.includes("14,2 dtk"));
  assert(tlText.includes("Map001.json"));

  assert.strictEqual(ids["live-breakdown-list"].children.length, 4);
  const progressBars = findByTag(ids["live-breakdown-list"], "PROGRESS");
  assert.strictEqual(progressBars.length, 4);
  assert.strictEqual(progressBars[0].value, 62);
  assert.strictEqual(ids["live-metric-req-ai"].textContent, "12");
  assert.strictEqual(ids["live-metric-req-free"].textContent, "3");
  assert.strictEqual(ids["live-metric-429"].textContent, "1");
  assert.strictEqual(ids["live-metric-rpm"].textContent, "11,2");

  assert.strictEqual(ids["live-events-list"].children.length, 2);
  const evText = flattenText(ids["live-events-list"]);
  assert(evText.includes("+00:12"));
  assert(evText.includes("+00:45"));
  assert(evText.includes("Rate limit 429"));

  // 1s ticker increments elapsed_seconds and counts down ETA smoothly while running.
  assert(activeIntervals.size >= 1, "Expected live ticker interval to be active");
  fakeNow += 3000;
  for (const entry of activeIntervals.values()) entry.fn();
  assert.strictEqual(ids["live-elapsed"].textContent, "01m 08d");
  assert.strictEqual(ids["live-eta"].textContent, "01m 57d");
  assert(ids["live-telemetry-summary"].textContent.includes("01m 08d"));

  // Countdown shows concise finishing label when local timer reaches 0 before next SSE chunk.
  fakeNow += 200000;
  for (const entry of activeIntervals.values()) entry.fn();
  assert.strictEqual(ids["live-eta"].textContent, "Hampir selesai…");

  // New SSE snapshot with eta_seconds > 0 resumes normal countdown.
  nextJobSnap = { ...runningSnap, eta_seconds: 15 };
  await ids["btn-start-ai"].click();
  await new Promise((r) => setTimeout(r, 15));
  assert.strictEqual(ids["live-eta"].textContent, "00m 15d");
  fakeNow += 3000;
  for (const entry of activeIntervals.values()) entry.fn();
  assert.strictEqual(ids["live-eta"].textContent, "00m 12d");
  fakeNow -= 3000;

  // Re-anchor elapsed back to +3s before paused check.
  fakeNow -= 200000;
  for (const entry of activeIntervals.values()) entry.fn();

  // Paused status stops the ticker cleanly.
  const pausedSnap = { ...runningSnap, status: "paused", elapsed_seconds: 68 };
  nextJobSnap = pausedSnap;
  await ids["btn-start-ai"].click();
  await new Promise((r) => setTimeout(r, 15));
  assert.strictEqual(activeIntervals.size, 0, "Expected ticker interval to stop on paused");
  assert(ids["live-telemetry-summary"].textContent.includes("Dijeda 01m 08d"));

  // Completed status stops ticker and populates Step 4 summary panel.
  const completedSnap = {
    ...runningSnap,
    status: "completed",
    completed_units: 10,
    elapsed_seconds: 1930,
    eta_seconds: 0,
    phase_steps: runningSnap.phase_steps.map((s) =>
      s.id === "ai_translate" || s.id === "export"
        ? { ...s, status: "done", elapsed_seconds: 100 }
        : s
    ),
  };
  nextJobSnap = completedSnap;
  await ids["btn-start-ai"].click();
  await new Promise((r) => setTimeout(r, 20));
  assert.strictEqual(activeIntervals.size, 0, "Expected ticker interval to stop on completed");
  assert(!ids["step-4"].classList.contains("hidden"));
  assert.strictEqual(ids["result-telemetry-disclosure"].open, false);
  assert(ids["result-telemetry-summary"].textContent.includes("32m 10d"));
  assert.strictEqual(ids["result-timeline-list"].children.length, 5);
  assert.strictEqual(ids["result-breakdown-list"].children.length, 4);
  assert.strictEqual(ids["result-events-list"].children.length, 2);

  Date.now = origDateNow;
  process.exit(0);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    proc = subprocess.run(
        [node_bin, "-e", script, str(app_js_path)],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, (
        f"Node probe failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )


@pytest.mark.anyio
async def test_web_api_estimate_scan_breakdown_telemetry_and_summary(tmp_path: Path) -> None:
    game_root = _copy_fixture_game(tmp_path / "game")

    def free_handler(request: httpx.Request) -> httpx.Response:
        queries = parse_qs(request.content.decode("utf-8"))["q"]
        out: list[str] = []
        for idx, q in enumerate(queries):
            if idx == 0 and len(q.split()) >= 4:
                out.append(q)
            else:
                out.append(f"Terjemahan: {q}")
        return httpx.Response(200, json=out)

    jm = JobManager(transport=httpx.MockTransport(free_handler), keepalive_interval=0.05)
    app = create_app(port=18470, session_token="sum-tok", job_manager=jm)
    headers = {"X-Local-Token": "sum-tok", "Origin": "http://127.0.0.1:18470"}

    async with app.router.lifespan_context(app):
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        )
        async with client:
            scan_resp = await client.post(
                "/api/scan",
                headers=headers,
                json={"project_path": str(game_root), "provider": "gemini"},
            )
            assert scan_resp.status_code == 200
            scan_data = scan_resp.json()
            assert scan_data["display_names_count"] >= 1
            assert scan_data["map_files_count"] >= 1
            assert scan_data["protected_logic_count"] >= 1
            scan_id = scan_data["scan_id"]

            scan_get = await client.get(f"/api/scans/{scan_id}", headers=headers)
            assert scan_get.status_code == 200
            assert scan_get.json()["scan_id"] == scan_id
            assert (await client.get("/api/scans/missing", headers=headers)).status_code == 404

            est_ollama = await client.post(
                "/api/estimate",
                headers=headers,
                json={"scan_id": scan_id, "provider": "ollama", "model": "qwen3:8b"},
            )
            assert est_ollama.status_code == 200
            est_data = est_ollama.json()
            assert est_data["min_usd"] == 0.0
            assert est_data["max_usd"] == 0.0
            assert est_data["input_tokens"] > 0

            # Malformed non-dict YAML must return HTTP 400 (not 500).
            bad_yaml = await client.post(
                "/api/jobs",
                headers=headers,
                json={"scan_id": scan_id, "mode": "ai", "profile_yaml": "- item\n- item2\n"},
            )
            assert bad_yaml.status_code == 400

            job_resp = await client.post(
                "/api/jobs",
                headers=headers,
                json={"scan_id": scan_id, "mode": "free", "register": "santai"},
            )
            assert job_resp.status_code == 200
            job_id = job_resp.json()["job_id"]

            jobs_list = await client.get("/api/jobs", headers=headers)
            assert jobs_list.status_code == 200
            assert any(j["job_id"] == job_id for j in jobs_list.json())

            for _ in range(100):
                snap = (await client.get(f"/api/jobs/{job_id}", headers=headers)).json()
                if snap["status"] == "completed":
                    break
                await asyncio.sleep(0.02)
            assert snap["status"] == "completed"
            assert "cache_hits" in snap
            assert "retries" in snap

            # Corrupt .xlsx ZIP missing [Content_Types].xml must return HTTP 400 (not 500).
            bad_xlsx_buf = io.BytesIO()
            with zipfile.ZipFile(bad_xlsx_buf, "w") as zf:
                zf.writestr("xl/workbook.xml", "<broken/>")
            bad_xlsx_resp = await client.post(
                f"/api/jobs/{job_id}/import-xlsx",
                headers=headers,
                files={
                    "file": (
                        "bad.xlsx",
                        bad_xlsx_buf.getvalue(),
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
                },
            )
            assert bad_xlsx_resp.status_code == 400

            summary_resp = await client.get(f"/api/jobs/{job_id}/summary", headers=headers)
            assert summary_resp.status_code == 200
            summary = summary_resp.json()
            assert summary["coverage"]["total_units"] == snap["total_units"]
            assert isinstance(summary["qa_flagged_items"], list)
            assert len(summary["qa_flagged_items"]) >= 1
            assert len(summary["preview_samples"]) >= 1
            first_sample = summary["preview_samples"][0]
            assert first_sample["source_en"]
            assert first_sample["translation_id"]

            assert (await client.get("/api/jobs/missing/summary", headers=headers)).status_code == (
                404
            )


def test_run_bat_packaging_version_and_indonesian_readme() -> None:
    assert re.fullmatch(r"\d+\.\d+\.\d+", lokarpg.__version__)
    with pytest.raises(TypeError):
        GameStyleProfile.from_yaml("- item\n")

    for res_path in (
        DEFAULT_SYSTEM_DICT_PATH,
        DEFAULT_SHORT_PHRASES_PATH,
        DEFAULT_POSTEDIT_RULES_PATH,
        DEFAULT_FORBIDDEN_WORDS_PATH,
    ):
        assert res_path.is_file()
        assert "lokarpg" in res_path.parts

    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["version"] == lokarpg.__version__
    scripts = pyproject["project"]["scripts"]
    assert scripts["lokarpg"] == "lokarpg.cli:main"
    assert scripts["mv-id"] == "lokarpg.cli:main"
    urls = pyproject["project"]["urls"]
    assert urls["Homepage"] == "https://github.com/isyanpcr/LokaRPG"
    assert urls["Repository"] == "https://github.com/isyanpcr/LokaRPG"
    assert urls["Issues"] == "https://github.com/isyanpcr/LokaRPG/issues"
    pkg_data = pyproject["tool"]["setuptools"]["package-data"]
    assert "lokarpg" in pkg_data
    assert "data/*" in pkg_data["lokarpg"]
    assert "data/**/*" in pkg_data["lokarpg"]
    assert any("web/static" in pat for pat in pkg_data["lokarpg"])
    assert "web/templates/*" in pkg_data["lokarpg"]

    license_txt = (REPO_ROOT / "LICENSE").read_text(encoding="utf-8")
    assert "MIT License" in license_txt
    assert "Copyright (c) 2026 isyanpcr" in license_txt

    run_bat = (REPO_ROOT / "run.bat").read_text(encoding="utf-8")
    assert 'cd /d "%~dp0"' in run_bat
    assert "sys.version_info >= (3, 11)" in run_bat
    assert "py -3" in run_bat
    assert ".venv\\Scripts\\python.exe" in run_bat
    assert "import lokarpg, fastapi, uvicorn, multipart, keyring" in run_bat
    assert "-m pip install -e ." in run_bat
    assert "-m lokarpg.cli web" in run_bat

    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    for required_topic in (
        "[Fitur](#kenapa-lokarpg) · [Cara Pakai](#cara-pakai)",
        "LokaRPG",
        "https://github.com/isyanpcr/LokaRPG",
        "benchmarks/REPORT.md",
        "run.bat",
        "mv-id",
        "lokarpg",
        "Ollama",
        "patch-id.zip",
        "patch-delta.json",
    ):
        assert required_topic in readme


def test_readme_logo_assets_exist_with_valid_dimensions() -> None:
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    for rel_path in (
        "docs/assets/lokarpg_horizontal_dark.png",
        "docs/assets/lokarpg_horizontal_light.png",
    ):
        asset_path = REPO_ROOT / rel_path
        assert asset_path.is_file(), rel_path
        raw = asset_path.read_bytes()
        assert raw[:8] == b"\x89PNG\r\n\x1a\n", rel_path
        width, height = struct.unpack(">II", raw[16:24])
        assert (width, height) == (1500, 500), rel_path
        assert rel_path in readme
