from __future__ import annotations

import asyncio
import io
import re
import shutil
import struct
import subprocess
import tempfile
import tomllib
import zipfile
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
from conftest import require_node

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
        assert "Lokalisasi RPG Maker MV &amp; MZ (EN/JP &rarr; ID)" in html
        assert f'<span class="version-label">v{lokarpg.__version__}</span>' in html
        assert f'<script nonce="{nonce}">window.__LOCAL_TOKEN__ = "ui-tok-123";</script>' in html
        assert '<link rel="icon"' in html
        assert '<link rel="apple-touch-icon"' in html
        assert 'src="/static/img/lokarpg_horizontal_light.png"' in html
        assert "/static/styles.css" in html
        assert "/static/app.js" in html
        assert 'data-artifact="mtool"' in html
        assert 'id="chk-collapsed-review"' in html
        assert 'type="checkbox"' in html
        assert 'id="btn-test-cred"' in html
        assert 'id="cred-test-badge"' in html
        assert 'id="btn-add-pool-key"' in html
        assert 'id="cred-keys-list"' in html
        assert 'id="fallback-chain-disclosure"' in html
        assert 'id="fallback-provider-select"' in html
        assert 'id="fallback-model-preset"' in html
        assert 'id="btn-add-fallback"' in html
        assert 'id="fallback-chain-list"' in html

        # 4-step wizard: Pilih Game · Atur Terjemahan · Proses · Hasil (no 5th step).
        step_pills = re.findall(r'class="step-pill"[^>]*data-step="(\d+)"', html)
        assert step_pills == ["1", "2", "3", "4"]
        assert ">Pilih Game<" in html
        assert ">Atur Terjemahan<" in html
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
        assert '<span class="mode-badge">Hemat Kuota</span>' in step2_html
        assert 'id="hybrid-routing-note"' in step2_html
        assert "Dialog cerita" in step2_html
        assert "menu" in step2_html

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
            "Mulai Campuran Pintar",
            "Mulai dengan AI Penuh",
            "teks AI",
            "teks gratis $0",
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
        assert "Gratis (Batas Normal)" in step2_html
        assert "Berbayar (Lebih Cepat)" in step2_html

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

        # Ensure #advanced-settings-disclosure & #custom-rules-disclosure sit OUTSIDE
        # both #panel-mode-free and #panel-mode-ai.
        free_panel_match = re.search(
            r'<div id="panel-mode-free"[^>]*>(.*?)</div>\s*<div id="panel-mode-ai"',
            step2_html,
            re.DOTALL,
        )
        assert free_panel_match is not None
        assert 'id="custom-rules-disclosure"' not in free_panel_match.group(1)
        assert 'id="advanced-settings-disclosure"' not in free_panel_match.group(1)

        ai_panel_match = re.search(
            r'<div id="panel-mode-ai"[^>]*>(.*?)<details id="advanced-settings-disclosure"',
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
        status: "completed",
        artifacts_ready: true,
        phase: "completed",
        phase_steps: [],
      }),
    };
  }
  if (url.endsWith("/summary")) {
    return {
      ok: true,
      status: 200,
      json: async () => ({
        coverage: {
          translated_percent: 100,
          translated_units: 1,
          total_units: 1,
          qa_flagged_count: 0,
          quarantined_count: 0,
          mapinfos_untouched: true,
          untouched_logic_total: 0,
          engine: "mv",
          quarantined_items: [],
          system_report: {},
        },
        qa_flagged_items: [],
        preview_samples: [],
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
  await new Promise((r) => setTimeout(r, 15));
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
        encoding="utf-8",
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

        node_bin = require_node()
        _run_app_js_behavior_probe(node_bin, REPO_ROOT / "src/lokarpg/web/static/app.js")


def _run_app_js_behavior_probe(node_bin: str, app_js_path: Path) -> None:
    """Execute app.js against a lightweight DOM stub to verify runtime Ollama UI behavior."""
    script = """
const fs = require("fs");
const assert = require("assert");
const code = fs.readFileSync(process.argv[2], "utf8");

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
    checked: false,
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
  "scan-engine-notes", "scan-plugins-list", "chk-collapsed-review",
  "btn-test-cred", "cred-test-badge", "btn-add-pool-key", "cred-keys-list",
  "fallback-chain-disclosure", "fallback-provider-select", "fallback-model-preset",
  "fallback-model-input", "btn-add-fallback", "fallback-chain-list"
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

const downloadXlsxBtn = makeEl("btn-dl-xlsx", {
  tagName: "BUTTON",
  className: "btn-download",
  dataset: { artifact: "xlsx" },
});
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
global.URL = {
  createObjectURL: () => "blob:mock-1",
  revokeObjectURL: () => {},
};
global.document = {
  getElementById: (id) => ids[id] || null,
  querySelectorAll: (sel) => {
    if (sel === ".step-pill") return stepPills;
    if (sel === ".btn-download") return [downloadXlsxBtn];
    return [];
  },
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
let sseConnectCount = 0;
let ssePendingReaderResolve = null;
let nextPollJobSnap = null;
let lastStartJobPayload = null;
const fetchedUrls = [];

global.fetch = async (url, opts) => {
  fetchedUrls.push(url);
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
    sseConnectCount += 1;
    if (ssePendingReaderResolve === "keep_open") {
      let sentInitial = false;
      const enc = new TextEncoder();
      return {
        ok: true,
        status: 200,
        body: {
          getReader: () => ({
            read: async () => {
              if (!sentInitial) {
                sentInitial = true;
                const payload = JSON.stringify(nextJobSnap);
                const chunk = `event: snapshot\\ndata: ${payload}\\n\\n`;
                return { done: false, value: enc.encode(chunk) };
              }
              return await new Promise((resolve) => {
                ssePendingReaderResolve = resolve;
              });
            },
            cancel: async () => {},
          }),
        },
      };
    }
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
  if (url === "/api/credentials/test") {
    return {
      ok: true,
      status: 200,
      json: async () => ({
        valid: true,
        status: "valid",
        status_code: 200,
        detail: "Key valid",
        latency_ms: 12,
      }),
    };
  }
  if (url === "/api/credentials/gemini/keys") {
    return {
      ok: true,
      status: 200,
      json: async () => ({
        provider: "gemini",
        configured: true,
        source: "keyring",
        keyring_available: true,
        key_count: 2,
        masked_keys: [
          { id: "k1", masked_preview: "AIza...1111", source: "keyring", label: "Key 1" },
          { id: "k2", masked_preview: "AIza...2222", source: "keyring", label: "Key 2" },
        ],
      }),
    };
  }
  if (url.startsWith("/api/credentials/gemini/keys/")) {
    return {
      ok: true,
      status: 200,
      json: async () => ({
        provider: "gemini",
        configured: true,
        source: "keyring",
        keyring_available: true,
        key_count: 1,
        masked_keys: [
          { id: "k2", masked_preview: "AIza...2222", source: "keyring", label: "Key 2" },
        ],
      }),
    };
  }
  if (url === "/api/credentials") {
    return {
      ok: true,
      status: 200,
      json: async () => ({
        gemini: {
          provider: "gemini",
          configured: true,
          source: "keyring",
          keyring_available: true,
          key_count: 2,
          masked_keys: [
            { id: "k1", masked_preview: "AIza...1111", source: "keyring", label: "Key 1" },
            { id: "k2", masked_preview: "AIza...2222", source: "keyring", label: "Key 2" },
          ],
        },
      }),
    };
  }
  if (url.includes("/download/")) {
    return { ok: true, status: 200, blob: async () => ({ size: 10 }) };
  }
  if (url.startsWith("/api/jobs/") && !url.endsWith("/summary")) {
    return { ok: true, status: 200, json: async () => (nextPollJobSnap || nextJobSnap) };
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
    if (opts && opts.method === "POST" && opts.body) {
      lastStartJobPayload = JSON.parse(opts.body);
    }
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

  async function pushSse(snap) {
    nextJobSnap = snap;
    if (typeof ssePendingReaderResolve === "function") {
      const resolve = ssePendingReaderResolve;
      ssePendingReaderResolve = () => {};
      const frame = `event: snapshot\\ndata: ${JSON.stringify(snap)}\\n\\n`;
      resolve({ done: false, value: new TextEncoder().encode(frame) });
      await new Promise((r) => setTimeout(r, 15));
    }
  }

  // Warmup & non-running ETA placeholder states before numeric ETA arrives.
  ssePendingReaderResolve = "keep_open";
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
      await pushSse({
        ...runningSnap,
        phase: buildPhase,
        units_per_minute: 350,
        eta_seconds: etaVal,
      });
      assert.strictEqual(ids["live-eta"].textContent, "—", `Expected dash for ${buildPhase}`);
      assert.notStrictEqual(ids["live-eta"].textContent, "00m 00d");
    }
  }

  for (const etaVal of [null, 0]) {
    await pushSse({
      ...runningSnap,
      phase: "translating",
      units_per_minute: null,
      eta_seconds: etaVal,
    });
    assert.strictEqual(ids["live-eta"].textContent, "Menghitung…");
    assert.notStrictEqual(ids["live-eta"].textContent, "00m 00d");
  }

  await pushSse(runningSnap);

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
  assert(flattenText(ids["live-breakdown-list"]).includes("Respons Server AI"));

  await pushSse({ ...runningSnap, mode: "free", free_engine: "google_free" });
  assert(flattenText(ids["live-breakdown-list"]).includes("Respons Terjemahan Gratis"));

  await pushSse({ ...runningSnap, mode: "free", free_engine: "chrome_builtin" });
  assert(flattenText(ids["live-breakdown-list"]).includes("Respons Chrome Translator"));

  await pushSse({ ...runningSnap, mode: "ai" });
  assert(flattenText(ids["live-breakdown-list"]).includes("Respons Server AI"));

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
  await pushSse({ ...runningSnap, eta_seconds: 15 });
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
  await pushSse(pausedSnap);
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
  await pushSse(completedSnap);
  ssePendingReaderResolve = null;
  await new Promise((r) => setTimeout(r, 10));
  assert.strictEqual(activeIntervals.size, 0, "Expected ticker interval to stop on completed");
  assert(!ids["step-4"].classList.contains("hidden"));
  assert.strictEqual(ids["result-telemetry-disclosure"].open, false);
  assert(ids["result-telemetry-summary"].textContent.includes("32m 10d"));
  assert.strictEqual(ids["result-timeline-list"].children.length, 5);
  assert.strictEqual(ids["result-breakdown-list"].children.length, 4);
  assert.strictEqual(ids["result-events-list"].children.length, 2);

  // Wave 1: visibilitychange keeps healthy SSE open & does not reset timer backwards.
  sseConnectCount = 0;
  ssePendingReaderResolve = "keep_open";
  const runningAnchored = {
    ...runningSnap,
    job_id: "job-vis-1",
    status: "running",
    elapsed_seconds: 65,
    active_started_at_ms: fakeNow - 65000,
  };
  nextJobSnap = runningAnchored;
  await ids["btn-start-ai"].click();
  await new Promise((r) => setTimeout(r, 20));
  assert.strictEqual(sseConnectCount, 1);
  assert.strictEqual(ids["live-elapsed"].textContent, "01m 05d");

  // Simulate user switching away for 12s then returning to Chrome tab.
  fakeNow += 12000;
  nextPollJobSnap = {
    ...runningAnchored,
    elapsed_seconds: 77,
    active_started_at_ms: fakeNow - 77000,
  };
  global.document.visibilityState = "visible";
  for (const fn of (docListeners.visibilitychange || [])) await fn();
  await new Promise((r) => setTimeout(r, 20));
  assert.strictEqual(
    sseConnectCount, 1, "Healthy SSE stream must not reconnect on visibilitychange"
  );
  assert.strictEqual(ids["live-elapsed"].textContent, "01m 17d");

  // Stale SSE snapshot with lower elapsed_seconds while running must not jump backward.
  if (typeof ssePendingReaderResolve === "function") {
    const stalePush = ssePendingReaderResolve;
    ssePendingReaderResolve = () => {};
    const staleSnap = { ...runningAnchored, elapsed_seconds: 5, active_started_at_ms: null };
    const staleFrame = `event: snapshot\\ndata: ${JSON.stringify(staleSnap)}\\n\\n`;
    stalePush({ done: false, value: new TextEncoder().encode(staleFrame) });
    await new Promise((r) => setTimeout(r, 20));
  }
  assert.strictEqual(ids["live-elapsed"].textContent, "01m 17d");

  // Wave 1: Collapsed review checkbox appends ?collapsed=true only when checked.
  fetchedUrls.length = 0;
  ids["chk-collapsed-review"].checked = false;
  await downloadXlsxBtn.click();
  assert(fetchedUrls.includes("/api/jobs/job-vis-1/download/xlsx"));
  assert(!fetchedUrls.includes("/api/jobs/job-vis-1/download/xlsx?collapsed=true"));

  fetchedUrls.length = 0;
  ids["chk-collapsed-review"].checked = true;
  await downloadXlsxBtn.click();
  assert(fetchedUrls.includes("/api/jobs/job-vis-1/download/xlsx?collapsed=true"));

  await pushSse({ ...runningAnchored, status: "completed", eta_seconds: 0 });
  ssePendingReaderResolve = null;

  // Wave 2: Test Key button & multi-key pool UI rendering.
  ids["ai-provider"].value = "gemini";
  await ids["ai-provider"].dispatchEvent({ type: "change" });
  await new Promise((r) => setTimeout(r, 20));
  assert.strictEqual(ids["cred-keys-list"].children.length, 2);
  const poolText = flattenText(ids["cred-keys-list"]);
  assert(poolText.includes("AIza...1111"));
  assert(poolText.includes("AIza...2222"));

  fetchedUrls.length = 0;
  ids["ai-api-key"].value = "AIzaProbeTest1234";
  await ids["btn-test-cred"].click();
  await new Promise((r) => setTimeout(r, 20));
  assert(fetchedUrls.includes("/api/credentials/test"));
  assert(ids["cred-test-badge"].textContent.includes("Valid"));

  fetchedUrls.length = 0;
  ids["ai-api-key"].value = "AIzaPoolExtra5678";
  await ids["btn-add-pool-key"].click();
  await new Promise((r) => setTimeout(r, 20));
  assert(fetchedUrls.includes("/api/credentials/gemini/keys"));

  // Wave 3: Fallback chain add/remove UI and POST /api/jobs fallback_chain payload.
  ids["fallback-provider-select"].value = "groq";
  await ids["fallback-provider-select"].dispatchEvent({ type: "change" });
  await ids["btn-add-fallback"].click();
  ids["fallback-provider-select"].value = "deepseek";
  await ids["fallback-provider-select"].dispatchEvent({ type: "change" });
  await ids["btn-add-fallback"].click();
  assert.strictEqual(ids["fallback-chain-list"].children.length, 2);
  const delFirstBtn = findByTag(ids["fallback-chain-list"].children[0], "BUTTON")[0];
  await delFirstBtn.click();
  assert.strictEqual(ids["fallback-chain-list"].children.length, 1);

  lastStartJobPayload = null;
  await ids["btn-start-ai"].click();
  await new Promise((r) => setTimeout(r, 20));
  assert(Array.isArray(lastStartJobPayload.fallback_chain));
  assert.strictEqual(lastStartJobPayload.fallback_chain.length, 1);
  assert.strictEqual(lastStartJobPayload.fallback_chain[0].provider, "deepseek");

  Date.now = origDateNow;
  process.exit(0);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    with tempfile.TemporaryDirectory() as probe_dir:
        probe_path = Path(probe_dir) / "probe.js"
        probe_path.write_text(script, encoding="utf-8")
        proc = subprocess.run(
            [node_bin, str(probe_path), str(app_js_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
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
    assert 'set "PYTHONUTF8=1"' in run_bat
    assert 'pushd "%~dp0"' in run_bat
    assert "popd" in run_bat
    assert "sys.version_info >= (3, 11)" in run_bat
    assert "py -3" in run_bat
    assert ".venv\\Scripts\\python.exe" in run_bat
    assert "import lokarpg, fastapi, uvicorn, python_multipart, keyring" in run_bat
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


@pytest.mark.anyio
async def test_web_ui_theme_brand_tokens_and_active_config_bar() -> None:
    app = create_app(port=18470, session_token="ui-tok-wave-a")
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18470") as client:
        root = await client.get("/")
        assert root.status_code == 200
        html = root.text

        css_resp = await client.get("/static/styles.css")
        assert css_resp.status_code == 200
        css = css_resp.text

        js_resp = await client.get("/static/app.js")
        assert js_resp.status_code == 200
        js = js_resp.text

        # 1. Light Mode warm parchment & Dark Mode espresso-walnut tokens + reduced motion.
        assert "--bg-canvas: #F4EDE0" in css
        assert '[data-theme="dark"]' in css
        assert "@media (prefers-color-scheme: dark)" in css
        assert ':root:not([data-theme="light"])' in css
        assert "--bg-canvas: #18120E" in css
        assert "@media (prefers-reduced-motion: reduce)" in css

        # 2. Zero AI-slop emerald palette & zero body linear-gradient.
        for slop_hex in ("#16a34a", "#15803d", "#f2fbf5", "#e6f7ec"):
            assert slop_hex not in css.lower(), slop_hex
        body_match = re.search(r"body\s*\{([^}]*)\}", css, re.DOTALL)
        assert body_match is not None
        assert "linear-gradient" not in body_match.group(1).lower()
        assert "#ffffff" not in css.lower()

        # 3. Theme toggle, dual brand logos (CSS-toggled, zero inline style), active-config-bar.
        assert 'id="btn-theme-toggle"' in html
        assert 'src="/static/img/lokarpg_horizontal_light.png"' in html
        assert 'src="/static/img/lokarpg_horizontal_dark.png"' in html
        assert '<div class="sr-only"><h1>LokaRPG</h1></div>' in html
        assert 'id="active-config-bar"' in html
        assert 'id="active-config-game"' in html
        assert 'id="active-config-target"' in html
        assert 'id="active-config-mode"' in html
        assert not re.search(r"\son[a-z]+\s*=", html, re.IGNORECASE)
        assert not re.search(r"<[a-z][^>]*\sstyle\s*=", html, re.IGNORECASE)
        _assert_allowed_html_urls(html)

        # 4. Dark logo static endpoint serves valid PNG.
        dark_logo = await client.get("/static/img/lokarpg_horizontal_dark.png")
        assert dark_logo.status_code == 200
        assert dark_logo.headers.get("content-type", "").startswith("image/png")
        assert dark_logo.content[:8] == b"\x89PNG\r\n\x1a\n"

        # 5. JS CSP hygiene + theme toggle + active-config-bar visibility rules.
        assert "innerHTML" not in js
        assert ".style." not in js
        assert not re.search(r"https?://", js, re.IGNORECASE)
        assert "initTheme" in js
        assert "lokarpg_theme" in js

    node_bin = shutil.which("node")
    assert node_bin is not None
    _run_wave_a_theme_and_config_bar_probe(
        node_bin,
        REPO_ROOT / "src" / "lokarpg" / "web" / "static" / "app.js",
    )


def _run_wave_a_theme_and_config_bar_probe(node_bin: str, app_js_path: Path) -> None:
    """Verify synchronous initTheme, toggle persistence, and Step 3-4 active-config-bar."""
    probe_script = r"""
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
  return {
    id,
    tagName: extra.tagName || "DIV",
    value: "",
    textContent: "",
    disabled: false,
    open: false,
    options: [],
    children: [],
    dataset: {},
    files: [],
    classList: makeClassList(extra.hidden ? ["hidden"] : []),
    setAttribute: (k, v) => { attrs[k] = String(v); },
    getAttribute: (k) => attrs[k] ?? null,
    removeAttribute: (k) => { delete attrs[k]; },
    addEventListener: (ev, fn) => { (listeners[ev] = listeners[ev] || []).push(fn); },
    click: async () => {
      for (const fn of (listeners.click || [])) await fn({ target: this });
    },
    focus: () => {},
    select: () => {},
    remove: () => {},
    appendChild: (ch) => ch,
    append: () => {},
    replaceChildren: () => {},
    querySelector: () => null,
    getBoundingClientRect: () => ({ top: 10 }),
  };
}

const ids = {};
const hiddenInit = new Set([
  "step-2", "step-3", "step-4", "global-alert", "active-config-bar", "btn-job-back-settings"
]);
function getOrCreateEl(id) {
  if (!ids[id]) {
    const isSel = id.endsWith("-provider") || id.endsWith("-preset") || id === "resume-mode";
    ids[id] = makeEl(id, { tagName: isSel ? "SELECT" : "DIV", hidden: hiddenInit.has(id) });
  }
  return ids[id];
}
[
  "step-1", "step-2", "step-3", "step-4", "active-config-bar", "btn-theme-toggle",
  "input-project-path", "btn-scan-path", "btn-start-free", "btn-job-back-settings",
].forEach(getOrCreateEl);
ids["ai-provider"] = getOrCreateEl("ai-provider");
ids["ai-provider"].value = "gemini";

const docListeners = {};
const storageMap = new Map([["lokarpg_theme", "dark"]]);
const docEl = { dataset: {} };
global.window = {
  __LOCAL_TOKEN__: "tok",
  localStorage: {
    getItem: (k) => (storageMap.has(k) ? storageMap.get(k) : null),
    setItem: (k, v) => storageMap.set(k, String(v)),
  },
  sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  setTimeout: () => 1,
  clearTimeout: () => {},
  setInterval: () => 1,
  clearInterval: () => {},
  matchMedia: () => ({ matches: false }),
};
global.document = {
  documentElement: docEl,
  getElementById: (id) => getOrCreateEl(id),
  querySelectorAll: () => [],
  createElement: (tag) => makeEl("", { tagName: tag.toUpperCase() }),
  addEventListener: (ev, fn) => { (docListeners[ev] = docListeners[ev] || []).push(fn); },
  body: { appendChild: () => {} },
  visibilityState: "visible",
};
global.BroadcastChannel = undefined;

let scanDetectedLang = "en";
let jobStatusMode = "running";
let ssePushResolver = null;
global.fetch = async (url) => {
  if (url === "/api/scan") {
    return {
      ok: true, status: 200,
      json: async () => ({
        scan_id: "scan-a", game_title: "Silverbrook", engine: "mv",
        engine_display_name: "RPG Maker MV", detected_source_lang: scanDetectedLang,
        translatable_units: 12,
        dialogue_blocks: 8, choice_groups: 2, scroll_blocks: 1,
        display_names_count: 1, protected_logic_count: 2, active_plugins: [],
      }),
    };
  }
  if (url === "/api/jobs") {
    return {
      ok: true, status: 200,
      json: async () => ({
        job_id: "job-a", scan_id: "scan-a", status: jobStatusMode,
        mode: "free", provider: "google_free", model_id: "clients5+gtx",
        total_units: 12, completed_units: jobStatusMode === "completed" ? 12 : 1,
        phase: jobStatusMode === "completed" ? "completed" : "translating", phase_steps: [],
      }),
    };
  }
  if (url.endsWith("/summary")) {
    return {
      ok: true, status: 200,
      json: async () => ({
        coverage: {
          translated_percent: 100, translated_units: 12, total_units: 12,
          qa_flagged_count: 0, quarantined_count: 0, mapinfos_untouched: true,
          untouched_logic_total: 2, engine: "mv", quarantined_items: [], system_report: {},
        },
        qa_flagged_items: [], preview_samples: [],
      }),
    };
  }
  if (url.endsWith("/events")) {
    const enc = new TextEncoder();
    return {
      ok: true, status: 200,
      body: {
        getReader: () => ({
          read: async () => {
            if (ssePushResolver === "keep_open") {
              return await new Promise((r) => { ssePushResolver = r; });
            }
            return { done: true };
          },
          cancel: async () => {},
        }),
      },
    };
  }
  return { ok: true, status: 200, json: async () => ({}) };
};

eval(code);
// Theme must apply synchronously on script load before DOMContentLoaded.
assert.strictEqual(docEl.dataset.theme, "dark");

(async () => {
  for (const fn of (docListeners.DOMContentLoaded || [])) await fn();
  await new Promise((r) => setTimeout(r, 15));

  // Toggle theme switches dark -> light and persists in localStorage.
  await ids["btn-theme-toggle"].click();
  assert.strictEqual(docEl.dataset.theme, "light");
  assert.strictEqual(storageMap.get("lokarpg_theme"), "light");

  // Step 1 and Step 2 keep #active-config-bar hidden.
  assert(ids["active-config-bar"].classList.contains("hidden"));
  ids["input-project-path"].value = "D:/Game";
  await ids["btn-scan-path"].click();
  await new Promise((r) => setTimeout(r, 15));
  assert(!ids["step-2"].classList.contains("hidden"));
  assert(ids["active-config-bar"].classList.contains("hidden"));

  // Step 3 shows #active-config-bar with game, target, and mode.
  jobStatusMode = "running";
  ssePushResolver = "keep_open";
  await ids["btn-start-free"].click();
  await new Promise((r) => setTimeout(r, 15));
  assert(!ids["step-3"].classList.contains("hidden"));
  assert(!ids["active-config-bar"].classList.contains("hidden"));
  assert(ids["active-config-game"].textContent.includes("Silverbrook"));
  assert(ids["active-config-target"].textContent.includes("EN"));
  assert(ids["active-config-target"].textContent.includes("ID"));
  assert(ids["active-config-mode"].textContent.includes("Gratis Otomatis"));

  // Step 4 keeps #active-config-bar visible via SSE completion snapshot.
  if (typeof ssePushResolver === "function") {
    const pushDone = ssePushResolver;
    ssePushResolver = null;
    const doneFrame = `event: snapshot\ndata: ${JSON.stringify({
      job_id: "job-a", scan_id: "scan-a", status: "completed",
      mode: "free", provider: "google_free", model_id: "clients5+gtx",
      total_units: 12, completed_units: 12, phase: "completed", phase_steps: [],
    })}\n\n`;
    pushDone({ done: false, value: new TextEncoder().encode(doneFrame) });
    await new Promise((r) => setTimeout(r, 20));
  }
  assert(!ids["step-4"].classList.contains("hidden"));
  assert(!ids["active-config-bar"].classList.contains("hidden"));

  // Returning to Step 2 hides #active-config-bar again.
  await ids["btn-job-back-settings"].click();
  assert(!ids["step-2"].classList.contains("hidden"));
  assert(ids["active-config-bar"].classList.contains("hidden"));

  // Rescanning a JP game updates #active-config-target to JP -> ID.
  scanDetectedLang = "ja";
  await ids["btn-scan-path"].click();
  await new Promise((r) => setTimeout(r, 15));
  jobStatusMode = "running";
  ssePushResolver = "keep_open";
  await ids["btn-start-free"].click();
  await new Promise((r) => setTimeout(r, 15));
  assert.strictEqual(ids["active-config-target"].textContent, "JP → ID");
  process.exit(0);
})().catch((err) => { console.error(err); process.exit(1); });
"""
    proc = subprocess.run(
        [node_bin, "-e", probe_script, str(app_js_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"Node probe failed:\n{proc.stdout}\n{proc.stderr}"


@pytest.mark.anyio
async def test_web_ui_v1_placeholders_plain_language_and_advanced_drawer() -> None:
    app = create_app(port=18470, session_token="ui-tok-wave-b")
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18470") as client:
        html = (await client.get("/")).text
        css = (await client.get("/static/styles.css")).text
        js = (await client.get("/static/app.js")).text

        # 1. Native color-scheme tokens for Light and Dark modes.
        assert "color-scheme: light;" in css
        assert re.search(
            r'\[data-theme="dark"\]\s*\{[^}]*color-scheme:\s*dark;',
            css,
            re.DOTALL,
        )
        assert re.search(
            r"@media\s*\(prefers-color-scheme:\s*dark\)\s*\{[^}]*color-scheme:\s*dark;",
            css,
            re.DOTALL,
        )
        for css_cls in (".target-slots-grid", ".slot-option", ".badge-soon"):
            assert css_cls in css, css_cls

        # 2. Step 1 v1.0 target engine & language placeholders (aria-disabled, no native disabled).
        step1_match = re.search(r'<section id="step-1"[^>]*>(.*?)</section>', html, re.DOTALL)
        assert step1_match is not None
        step1_html = step1_match.group(1)
        assert 'id="target-engine-group"' in step1_html
        assert 'id="target-lang-group"' in step1_html
        for label in ("RPG Maker MV / MZ", "RPG Maker VX Ace", "Godot", "Unity"):
            assert label in step1_html, label
        for lang_label in ("Inggris (EN)", "Indonesia (ID)", "Jepang (JP)", "Mandarin (CN)"):
            assert lang_label in step1_html, lang_label
        slot_buttons = re.findall(r'<button\b[^>]*class="slot-option"[^>]*>', step1_html)
        assert len(slot_buttons) >= 7
        soon_buttons = [b for b in slot_buttons if 'aria-disabled="true"' in b]
        assert len(soon_buttons) == 4
        for btn_tag in soon_buttons:
            assert not re.search(r"(?<!-)\bdisabled\b", btn_tag)
        assert step1_html.count(">Segera<") == 4
        assert "🔒" not in step1_html

        # 3. Advanced Settings Drawer sits outside #panel-mode-free and #panel-mode-ai.
        step2_match = re.search(r'<section id="step-2"[^>]*>(.*?)</section>', html, re.DOTALL)
        assert step2_match is not None
        step2_html = step2_match.group(1)
        assert '<details id="advanced-settings-disclosure"' in step2_html
        assert not re.search(
            r'<details\b[^>]*\bid="advanced-settings-disclosure"[^>]*\bopen\b',
            step2_html,
        )
        adv_split = step2_html.split('<details id="advanced-settings-disclosure"', 1)
        assert len(adv_split) == 2
        before_adv, adv_html = adv_split
        assert 'id="panel-mode-free"' in before_adv
        assert 'id="panel-mode-ai"' in before_adv
        for inner_id in (
            "custom-rules-disclosure",
            "fallback-chain-disclosure",
            "profiler-disclosure",
        ):
            assert f'id="{inner_id}"' in adv_html, inner_id
            assert f'id="{inner_id}"' not in before_adv, inner_id

        # 4. 3-Layer API key UX controls.
        assert 'id="btn-toggle-pool-keys"' in step2_html
        assert 'id="cred-pool-drawer"' in step2_html
        assert 'id="btn-add-pool-key"' in step2_html

        # 5. Gamer-friendly Indonesian labels and zero raw CLI flags.
        assert "--glossary" not in html
        assert "--qa-rules" not in html
        for plain_label in (
            ">Pilih Game<",
            ">Atur Terjemahan<",
            "Gratis Otomatis",
            "Campuran Pintar",
            "AI Penuh",
            "Kamus Istilah Game",
            "Dari Memori",
            "Perlu Dicek",
            "Catatan Kualitas",
        ):
            assert plain_label in html, plain_label

        # 6. CSP hygiene preserved.
        _assert_allowed_html_urls(html)
        assert not re.search(r"\son[a-z]+\s*=", html, re.IGNORECASE)
        assert not re.search(r"<[a-z][^>]*\sstyle\s*=", html, re.IGNORECASE)
        assert "innerHTML" not in js
        assert ".style." not in js
        assert not re.search(r"https?://", js, re.IGNORECASE)

    node_bin = shutil.which("node")
    assert node_bin is not None
    _run_wave_b_behavior_probe(
        node_bin,
        REPO_ROOT / "src" / "lokarpg" / "web" / "static" / "app.js",
    )


def _run_wave_b_behavior_probe(node_bin: str, app_js_path: Path) -> None:
    """Verify v1.0 slot click guard, 3-layer pool drawer, and auto-open advanced drawer."""
    probe_script = r"""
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
  const attrs = Object.assign({}, extra.attrs || {});
  const listeners = {};
  const children = [];
  const el = {
    id,
    tagName: extra.tagName || "DIV",
    value: "",
    textContent: "",
    className: "",
    disabled: false,
    open: false,
    options: [],
    children,
    dataset: extra.dataset || {},
    files: [],
    classList: makeClassList(extra.hidden ? ["hidden"] : []),
    setAttribute: (k, v) => { attrs[k] = String(v); },
    getAttribute: (k) => (k in attrs ? attrs[k] : null),
    removeAttribute: (k) => { delete attrs[k]; },
    addEventListener: (ev, fn) => { (listeners[ev] = listeners[ev] || []).push(fn); },
    dispatchEvent: async (ev) => {
      for (const fn of (listeners[ev.type] || [])) await fn(ev);
    },
    click: async () => {
      for (const fn of (listeners.click || [])) await fn({ target: el, currentTarget: el });
    },
    focus: () => {},
    select: () => {},
    remove: () => {},
    appendChild: (ch) => {
      children.push(ch);
      if (el.tagName === "SELECT") el.options.push(ch);
      return ch;
    },
    append: (...nodes) => {
      nodes.forEach((n) => {
        children.push(typeof n === "string" ? { textContent: n, children: [] } : n);
      });
    },
    replaceChildren: (...nodes) => {
      children.length = 0;
      if (el.tagName === "SELECT") el.options = [];
      nodes.forEach((n) => {
        children.push(typeof n === "string" ? { textContent: n, children: [] } : n);
      });
    },
    querySelector: () => null,
    getBoundingClientRect: () => ({ top: 10 }),
  };
  return el;
}

const ids = {};
const hiddenInit = new Set([
  "step-2", "step-3", "step-4", "global-alert", "active-config-bar",
  "cred-pool-drawer", "btn-delete-cred", "cred-keys-list", "fallback-chain-list"
]);
function getOrCreateEl(id) {
  if (!ids[id]) {
    const isSel = id.endsWith("-provider") || id.endsWith("-preset") || id === "resume-mode";
    ids[id] = makeEl(id, { tagName: isSel ? "SELECT" : "DIV", hidden: hiddenInit.has(id) });
  }
  return ids[id];
}
[
  "step-1", "step-2", "step-3", "step-4", "btn-toggle-pool-keys", "cred-pool-drawer",
  "btn-delete-cred", "cred-keys-list", "advanced-settings-disclosure",
  "custom-rules-disclosure", "input-custom-glossary", "fallback-provider-select",
  "btn-add-fallback", "fallback-chain-list"
].forEach(getOrCreateEl);
ids["ai-provider"] = getOrCreateEl("ai-provider");
ids["ai-provider"].value = "gemini";

const slotEngineActive = makeEl("slot-mv", {
  tagName: "BUTTON",
  attrs: { "aria-pressed": "true" },
  dataset: { engineSlot: "rm_mv_mz" },
});
const slotEngineSoon = makeEl("slot-godot", {
  tagName: "BUTTON",
  attrs: { "aria-disabled": "true", "aria-pressed": "false" },
  dataset: { engineSlot: "godot" },
});
const slotLangActive = makeEl("slot-en-id", {
  tagName: "BUTTON",
  attrs: { "aria-pressed": "true" },
  dataset: { langSlot: "en-id" },
});
const slotLangSoon = makeEl("slot-cn-id", {
  tagName: "BUTTON",
  attrs: { "aria-disabled": "true", "aria-pressed": "false" },
  dataset: { langSlot: "cn-id" },
});
const persistSessionPill = makeEl("p-sess", {
  tagName: "BUTTON",
  attrs: { "aria-pressed": "true" },
  dataset: { persist: "session" },
});
const persistKeyringPill = makeEl("p-kr", {
  tagName: "BUTTON",
  attrs: { "aria-pressed": "false" },
  dataset: { persist: "keyring" },
});

const docListeners = {};
global.window = {
  __LOCAL_TOKEN__: "tok",
  sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  setTimeout: () => 1,
  clearTimeout: () => {},
  setInterval: () => 1,
  clearInterval: () => {},
  matchMedia: () => ({ matches: false }),
};
global.document = {
  documentElement: { dataset: {} },
  getElementById: (id) => getOrCreateEl(id),
  querySelectorAll: (sel) => {
    if (sel === ".slot-option") {
      return [slotEngineActive, slotEngineSoon, slotLangActive, slotLangSoon];
    }
    if (sel === ".persist-pill") {
      return [persistSessionPill, persistKeyringPill];
    }
    return [];
  },
  createElement: (tag) => makeEl("", { tagName: tag.toUpperCase() }),
  addEventListener: (ev, fn) => { (docListeners[ev] = docListeners[ev] || []).push(fn); },
  body: { appendChild: () => {} },
  visibilityState: "visible",
};
global.BroadcastChannel = undefined;

let credKeyCount = 1;
global.fetch = async (url) => {
  if (url === "/api/credentials") {
    const keys = [{ id: "k1", masked_preview: "AIza...1111", source: "keyring", label: "" }];
    if (credKeyCount > 1) {
      keys.push({ id: "k2", masked_preview: "AIza...2222", source: "keyring", label: "" });
    }
    return {
      ok: true, status: 200,
      json: async () => ({
        gemini: {
          provider: "gemini", configured: true, source: "keyring",
          keyring_available: true, key_count: credKeyCount, masked_keys: keys,
        },
        groq: {
          provider: "groq", configured: false, source: "none",
          keyring_available: true, key_count: 0, masked_keys: [],
        },
      }),
    };
  }
  if (url === "/api/custom-rules/validate") {
    return { ok: false, status: 400, json: async () => ({ detail: "YAML rusak" }) };
  }
  return { ok: true, status: 200, json: async () => ({}) };
};

function flattenText(node) {
  if (!node) return "";
  let out = node.textContent || "";
  if (Array.isArray(node.children)) {
    for (const ch of node.children) out += " " + flattenText(ch);
  }
  return out.trim();
}

eval(code);

(async () => {
  for (const fn of (docListeners.DOMContentLoaded || [])) await fn();
  await new Promise((r) => setTimeout(r, 20));

  // 1. Disabled v1.0 placeholder slots ignore click and keep active slot pressed.
  await slotEngineSoon.click();
  await slotLangSoon.click();
  assert.strictEqual(slotEngineActive.getAttribute("aria-pressed"), "true");
  assert.strictEqual(slotEngineSoon.getAttribute("aria-pressed"), "false");
  assert.strictEqual(slotLangActive.getAttribute("aria-pressed"), "true");
  assert.strictEqual(slotLangSoon.getAttribute("aria-pressed"), "false");

  // 2. Default persist picks keyring when keyring_available is true.
  assert.strictEqual(persistKeyringPill.getAttribute("aria-pressed"), "true");
  assert.strictEqual(persistSessionPill.getAttribute("aria-pressed"), "false");

  // 3. Pool drawer hidden by default at key_count === 1, opens via toggle button.
  assert(ids["cred-pool-drawer"].classList.contains("hidden"));
  await ids["btn-toggle-pool-keys"].click();
  assert(!ids["cred-pool-drawer"].classList.contains("hidden"));

  // Auto-opens when key_count > 1 on refresh.
  ids["cred-pool-drawer"].classList.add("hidden");
  credKeyCount = 2;
  await ids["ai-provider"].dispatchEvent({ type: "change" });
  await new Promise((r) => setTimeout(r, 20));
  assert(!ids["cred-pool-drawer"].classList.contains("hidden"));

  // 4. Custom rules error auto-opens #advanced-settings-disclosure & #custom-rules-disclosure.
  ids["advanced-settings-disclosure"].open = false;
  ids["custom-rules-disclosure"].open = false;
  ids["input-custom-glossary"].files = [{ name: "bad.yaml", size: 15, text: async () => "bad: [" }];
  await ids["input-custom-glossary"].dispatchEvent({ type: "change" });
  await new Promise((r) => setTimeout(r, 20));
  assert.strictEqual(ids["advanced-settings-disclosure"].open, true);
  assert.strictEqual(ids["custom-rules-disclosure"].open, true);

  // 5. Fallback entry without configured key shows lightweight warning hint.
  ids["fallback-provider-select"].value = "groq";
  await ids["btn-add-fallback"].click();
  assert(flattenText(ids["fallback-chain-list"]).includes("Belum ada kunci"));
  process.exit(0);
})().catch((err) => { console.error(err); process.exit(1); });
"""
    proc = subprocess.run(
        [node_bin, "-e", probe_script, str(app_js_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"Node probe failed:\n{proc.stdout}\n{proc.stderr}"


@pytest.mark.anyio
async def test_web_ui_state_locking_fsm_and_409_resync() -> None:
    app = create_app(port=18470, session_token="ui-tok-wave-c")
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18470") as client:
        html = (await client.get("/")).text
        css = (await client.get("/static/styles.css")).text
        js = (await client.get("/static/app.js")).text

        # 1. HTML structure: fieldsets & #lock-notice-banner, #btn-cancel-scan outside fieldset.
        step1_match = re.search(r'<section id="step-1"[^>]*>(.*?)</section>', html, re.DOTALL)
        assert step1_match is not None
        step1_html = step1_match.group(1)
        assert '<fieldset id="step-1-fieldset"' in step1_html
        fs1_split = step1_html.split("</fieldset>", 1)
        assert len(fs1_split) == 2
        assert 'id="btn-cancel-scan"' in fs1_split[1]

        step2_match = re.search(r'<section id="step-2"[^>]*>(.*?)</section>', html, re.DOTALL)
        assert step2_match is not None
        step2_html = step2_match.group(1)
        assert '<div id="lock-notice-banner"' in step2_html
        assert '<fieldset id="step-2-fieldset"' in step2_html

        assert ".lock-notice-banner" in css
        assert "applyUiLockState" in js
        assert "isMutationLocked" in js
        assert "beforeunload" in js
        assert "resyncActiveJobFromServer" in js

        _assert_allowed_html_urls(html)
        assert not re.search(r"\son[a-z]+\s*=", html, re.IGNORECASE)
        assert not re.search(r"<[a-z][^>]*\sstyle\s*=", html, re.IGNORECASE)
        assert "innerHTML" not in js
        assert ".style." not in js

    node_bin = shutil.which("node")
    assert node_bin is not None
    _run_wave_c_locking_probe(
        node_bin,
        REPO_ROOT / "src" / "lokarpg" / "web" / "static" / "app.js",
    )


def _run_wave_c_locking_probe(node_bin: str, app_js_path: Path) -> None:
    """Verify 6-state locking FSM, beforeunload, fail-closed hydration, and 409 resync."""
    probe_script = r"""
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
  const attrs = Object.assign({}, extra.attrs || {});
  const listeners = {};
  const children = [];
  const el = {
    id,
    tagName: extra.tagName || "DIV",
    value: "",
    textContent: "",
    className: "",
    disabled: false,
    open: false,
    readOnly: false,
    options: [],
    children,
    dataset: extra.dataset || {},
    files: [],
    classList: makeClassList(extra.hidden ? ["hidden"] : []),
    setAttribute: (k, v) => { attrs[k] = String(v); },
    getAttribute: (k) => (k in attrs ? attrs[k] : null),
    removeAttribute: (k) => { delete attrs[k]; },
    addEventListener: (ev, fn) => { (listeners[ev] = listeners[ev] || []).push(fn); },
    dispatchEvent: async (ev) => {
      for (const fn of (listeners[ev.type] || [])) await fn(ev);
    },
    click: async () => {
      for (const fn of (listeners.click || [])) await fn({ target: el, currentTarget: el });
    },
    focus: () => {},
    select: () => {},
    remove: () => {},
    appendChild: (ch) => { children.push(ch); return ch; },
    append: (...nodes) => {
      nodes.forEach((n) => children.push(typeof n === "string" ? { textContent: n } : n));
    },
    replaceChildren: (...nodes) => {
      children.length = 0;
      nodes.forEach((n) => children.push(typeof n === "string" ? { textContent: n } : n));
    },
    querySelector: () => null,
    getBoundingClientRect: () => ({ top: 10 }),
  };
  return el;
}

const ids = {};
const hiddenInit = new Set([
  "step-2", "step-3", "step-4", "global-alert", "active-config-bar", "lock-notice-banner"
]);
function getOrCreateEl(id) {
  if (!ids[id]) {
    const isSel = id.endsWith("-provider") || id.endsWith("-preset") || id === "resume-mode";
    ids[id] = makeEl(id, { tagName: isSel ? "SELECT" : "DIV", hidden: hiddenInit.has(id) });
  }
  return ids[id];
}
[
  "step-1", "step-2", "step-3", "step-4", "step-1-fieldset", "step-2-fieldset",
  "lock-notice-banner", "btn-scan-path", "btn-cancel-scan", "input-project-path",
  "btn-start-ai", "btn-save-cred", "ai-api-key", "btn-resume-save-cred",
  "resume-api-key", "btn-job-cancel"
].forEach(getOrCreateEl);
ids["ai-provider"] = getOrCreateEl("ai-provider");
ids["ai-provider"].value = "gemini";

const stepPills = [1, 2, 3, 4].map((n) => makeEl("pill-" + n, { dataset: { step: String(n) } }));
const docListeners = {};
const winListeners = {};
global.window = {
  __LOCAL_TOKEN__: "tok",
  sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  addEventListener: (ev, fn) => { (winListeners[ev] = winListeners[ev] || []).push(fn); },
  setTimeout: () => 1,
  clearTimeout: () => {},
  setInterval: () => 1,
  clearInterval: () => {},
  matchMedia: () => ({ matches: false }),
};
global.document = {
  documentElement: { dataset: {} },
  getElementById: (id) => getOrCreateEl(id),
  querySelectorAll: (sel) => (sel === ".step-pill" ? stepPills : []),
  createElement: (tag) => makeEl("", { tagName: tag.toUpperCase() }),
  addEventListener: (ev, fn) => { (docListeners[ev] = docListeners[ev] || []).push(fn); },
  body: { appendChild: () => {} },
  visibilityState: "visible",
};
global.BroadcastChannel = undefined;

let resolveHydrateJobs = null;
let serverJobs = [];
let scanPendingResolve = null;
let startJobCalls = 0;
let saveCredCalls = 0;
let force409OnStart = false;
let ssePush = null;

global.fetch = async (url, opts) => {
  if (url === "/api/jobs" && (!opts || !opts.method || opts.method === "GET")) {
    if (resolveHydrateJobs) {
      return await new Promise((r) => { resolveHydrateJobs = r; });
    }
    return { ok: true, status: 200, json: async () => serverJobs };
  }
  if (url === "/api/scan") {
    if (scanPendingResolve === "wait") {
      return await new Promise((r) => { scanPendingResolve = r; });
    }
    return {
      ok: true, status: 200,
      json: async () => ({
        scan_id: "scan-c", game_title: "Oakvale", engine: "mv",
        engine_display_name: "RPG Maker MV", translatable_units: 10,
        dialogue_blocks: 6, choice_groups: 2, scroll_blocks: 0,
        display_names_count: 1, protected_logic_count: 1, active_plugins: [],
      }),
    };
  }
  if (url === "/api/jobs" && opts && opts.method === "POST") {
    startJobCalls += 1;
    if (force409OnStart) {
      return { ok: false, status: 409, json: async () => ({ detail: "Job aktif berjalan" }) };
    }
    return {
      ok: true, status: 200,
      json: async () => ({
        job_id: "job-c1", scan_id: "scan-c", status: "running",
        mode: "ai", provider: "gemini", model_id: "gemini-3.5-flash-lite",
        total_units: 10, completed_units: 1, phase: "translating", phase_steps: [],
      }),
    };
  }
  if (url === "/api/credentials" && opts && opts.method === "POST") {
    saveCredCalls += 1;
    return { ok: true, status: 200, json: async () => ({ provider: "gemini", configured: true }) };
  }
  if (url === "/api/jobs/job-c1") {
    return { ok: true, status: 200, json: async () => serverJobs[0] };
  }
  if (url.endsWith("/events")) {
    return {
      ok: true, status: 200,
      body: {
        getReader: () => ({
          read: async () => {
            if (ssePush) {
              return await new Promise((r) => { ssePush = r; });
            }
            return { done: true };
          },
          cancel: async () => {},
        }),
      },
    };
  }
  return { ok: true, status: 200, json: async () => ({}) };
};

eval(code);

(async () => {
  // 1. Fail-closed rehydration: locked while /api/jobs is in-flight.
  resolveHydrateJobs = true;
  for (const fn of (docListeners.DOMContentLoaded || [])) await fn();
  assert.strictEqual(ids["step-1-fieldset"].disabled, true);
  assert.strictEqual(ids["step-2-fieldset"].disabled, true);
  const finishHydrate = resolveHydrateJobs;
  resolveHydrateJobs = null;
  finishHydrate({ ok: true, status: 200, json: async () => [] });
  await new Promise((r) => setTimeout(r, 20));
  assert.strictEqual(ids["step-1-fieldset"].disabled, false);

  // 2. SCANNING locks fieldsets & all step pills while #btn-cancel-scan works.
  scanPendingResolve = "wait";
  ids["input-project-path"].value = "D:/Game";
  const scanPromise = ids["btn-scan-path"].click();
  await new Promise((r) => setTimeout(r, 10));
  assert.strictEqual(ids["step-1-fieldset"].disabled, true);
  assert.strictEqual(ids["step-2-fieldset"].disabled, true);
  assert(stepPills.every((p) => p.disabled === true));
  await ids["btn-cancel-scan"].click();
  if (typeof scanPendingResolve === "function") {
    scanPendingResolve({
      ok: true, status: 200,
      json: async () => ({
        scan_id: "scan-c", game_title: "Oakvale", engine: "mv",
        translatable_units: 10, dialogue_blocks: 6, choice_groups: 2,
        scroll_blocks: 0, display_names_count: 1, protected_logic_count: 1, active_plugins: [],
      }),
    });
  }
  await scanPromise;
  scanPendingResolve = null;

  // Complete a clean scan to enter Step 2.
  await ids["btn-scan-path"].click();
  await new Promise((r) => setTimeout(r, 20));
  assert.strictEqual(ids["step-1-fieldset"].disabled, false);
  assert.strictEqual(ids["step-2-fieldset"].disabled, false);

  // beforeunload does NOT block when idle.
  let prevented = false;
  for (const fn of (winListeners.beforeunload || [])) {
    fn({ preventDefault: () => { prevented = true; }, returnValue: undefined });
  }
  assert.strictEqual(prevented, false);

  // 3. RUNNING locks Step 1/2, blocks double-start & save-cred, activates beforeunload.
  ssePush = true;
  await ids["btn-start-ai"].click();
  await new Promise((r) => setTimeout(r, 20));
  assert.strictEqual(ids["step-1-fieldset"].disabled, true);
  assert.strictEqual(ids["step-2-fieldset"].disabled, true);
  assert.strictEqual(stepPills[0].disabled, true);
  assert.strictEqual(stepPills[1].disabled, true);
  assert.strictEqual(stepPills[2].disabled, false);
  assert.strictEqual(stepPills[3].disabled, true);

  const prevStartCalls = startJobCalls;
  await ids["btn-start-ai"].click();
  ids["ai-api-key"].value = "AIzaBlockedUi";
  await ids["btn-save-cred"].click();
  assert.strictEqual(startJobCalls, prevStartCalls);
  assert.strictEqual(saveCredCalls, 0);

  let preventedWhileRunning = false;
  for (const fn of (winListeners.beforeunload || [])) {
    fn({ preventDefault: () => { preventedWhileRunning = true; }, returnValue: undefined });
  }
  assert.strictEqual(preventedWhileRunning, true);

  // 4. PAUSED keeps Step 1/2 locked, unlocks resume-save-cred, disables beforeunload.
  if (typeof ssePush === "function") {
    const pushPaused = ssePush;
    ssePush = true;
    const pausedFrame = `event: snapshot\ndata: ${JSON.stringify({
      job_id: "job-c1", scan_id: "scan-c", status: "paused",
      mode: "ai", provider: "gemini", model_id: "gemini-3.5-flash-lite",
      total_units: 10, completed_units: 4, phase: "translating", phase_steps: [],
    })}\n\n`;
    pushPaused({ done: false, value: new TextEncoder().encode(pausedFrame) });
    await new Promise((r) => setTimeout(r, 20));
  }
  assert.strictEqual(ids["step-2-fieldset"].disabled, true);
  let preventedWhilePaused = false;
  for (const fn of (winListeners.beforeunload || [])) {
    fn({ preventDefault: () => { preventedWhilePaused = true; }, returnValue: undefined });
  }
  assert.strictEqual(preventedWhilePaused, false);

  ids["resume-api-key"].value = "AIzaPausedFixKey";
  await ids["btn-resume-save-cred"].click();
  await new Promise((r) => setTimeout(r, 15));
  assert.strictEqual(saveCredCalls, 1);

  // Cancel job to return to idle/terminal, then verify 409 interceptor resyncs active job.
  if (typeof ssePush === "function") {
    const pushCancel = ssePush;
    ssePush = null;
    const cancelFrame = `event: snapshot\ndata: ${JSON.stringify({
      job_id: "job-c1", scan_id: "scan-c", status: "cancelled",
      mode: "ai", provider: "gemini", model_id: "gemini-3.5-flash-lite",
      total_units: 10, completed_units: 4, phase: "cancelled", phase_steps: [],
    })}\n\n`;
    pushCancel({ done: false, value: new TextEncoder().encode(cancelFrame) });
    await new Promise((r) => setTimeout(r, 20));
  }
  assert.strictEqual(ids["step-2-fieldset"].disabled, false);

  force409OnStart = true;
  serverJobs = [{
    job_id: "job-c1", scan_id: "scan-c", status: "running",
    mode: "ai", provider: "gemini", model_id: "gemini-3.5-flash-lite",
    total_units: 10, completed_units: 5, phase: "translating", phase_steps: [],
  }];
  await ids["btn-start-ai"].click();
  await new Promise((r) => setTimeout(r, 25));
  assert(!ids["step-3"].classList.contains("hidden"));
  assert.strictEqual(ids["step-2-fieldset"].disabled, true);
  assert(!ids["global-alert"].classList.contains("hidden"));
  process.exit(0);
})().catch((err) => { console.error(err); process.exit(1); });
"""
    proc = subprocess.run(
        [node_bin, "-e", probe_script, str(app_js_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"Node probe failed:\n{proc.stdout}\n{proc.stderr}"


def test_web_ui_qa_flagged_table_dedup_and_friendly_labels() -> None:
    """Verify #tbody-qa-flagged deduplicates rows, compresses locations, and localizes flags."""
    node_bin = shutil.which("node")
    assert node_bin is not None
    app_js_path = REPO_ROOT / "src" / "lokarpg" / "web" / "static" / "app.js"
    probe_script = r"""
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
      if (force) { set.add(c); return true; }
      set.delete(c); return false;
    },
    contains: (c) => set.has(c),
  };
}

function makeEl(id, extra = {}) {
  const listeners = {};
  const attrs = {};
  const children = [];
  const el = {
    id,
    tagName: extra.tagName || "DIV",
    value: extra.value || "",
    checked: false,
    disabled: false,
    textContent: "",
    title: "",
    open: false,
    colSpan: 1,
    children,
    options: [],
    dataset: {},
    classList: makeClassList(extra.hidden ? ["hidden"] : []),
    setAttribute: (k, v) => { attrs[k] = String(v); },
    getAttribute: (k) => (k in attrs ? attrs[k] : null),
    removeAttribute: (k) => { delete attrs[k]; },
    addEventListener: (ev, fn) => { (listeners[ev] = listeners[ev] || []).push(fn); },
    click: async () => { for (const fn of (listeners.click || [])) await fn({}); },
    dispatchEvent: async (ev) => {
      for (const fn of (listeners[ev.type] || [])) await fn(ev);
    },
    replaceChildren: (...nodes) => { children.length = 0; children.push(...nodes); },
    appendChild: (ch) => { children.push(ch); return ch; },
    append: (...nodes) => { nodes.forEach((n) => children.push(n)); },
    querySelector: () => null,
    getBoundingClientRect: () => ({ top: 10 }),
    ...extra,
  };
  return el;
}

function flattenText(node) {
  if (!node) return "";
  if (typeof node === "string") return node;
  if (node.children && node.children.length > 0) {
    return (node.textContent || "") + node.children.map(flattenText).join(" ");
  }
  return node.textContent || "";
}

const ids = {};
const hiddenInit = new Set(["step-2", "step-3", "step-4", "global-alert"]);
function getOrCreateEl(id) {
  if (!ids[id]) {
    const isSel = id.endsWith("-provider") || id.endsWith("-preset") || id === "resume-mode";
    ids[id] = makeEl(id, { tagName: isSel ? "SELECT" : "DIV", hidden: hiddenInit.has(id) });
  }
  return ids[id];
}
["step-1", "step-2", "step-3", "step-4", "input-project-path", "btn-scan-path",
 "btn-start-free", "tbody-qa-flagged", "tbody-preview"].forEach(getOrCreateEl);
ids["ai-provider"] = getOrCreateEl("ai-provider");
ids["ai-provider"].value = "gemini";

const docListeners = {};
global.window = {
  __LOCAL_TOKEN__: "tok-qa",
  localStorage: { getItem: () => null, setItem: () => {} },
  sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  setTimeout: () => 1,
  clearTimeout: () => {},
  setInterval: () => 1,
  clearInterval: () => {},
  matchMedia: () => ({ matches: false }),
};
global.document = {
  documentElement: { dataset: {} },
  getElementById: (id) => getOrCreateEl(id),
  querySelectorAll: () => [],
  createElement: (tag) => makeEl("", { tagName: tag.toUpperCase() }),
  addEventListener: (ev, fn) => { (docListeners[ev] = docListeners[ev] || []).push(fn); },
  body: { appendChild: () => {} },
  visibilityState: "visible",
};
global.BroadcastChannel = undefined;

global.fetch = async (url) => {
  if (url === "/api/scan") {
    return {
      ok: true, status: 200,
      json: async () => ({
        scan_id: "scan-qa", game_title: "QAQuest", engine: "mv",
        translatable_units: 10, dialogue_blocks: 8, choice_groups: 2,
        scroll_blocks: 0, display_names_count: 1, protected_logic_count: 0, active_plugins: [],
      }),
    };
  }
  if (url === "/api/jobs") {
    return {
      ok: true, status: 200,
      json: async () => ({
        job_id: "job-qa-1", scan_id: "scan-qa", status: "completed",
        artifacts_ready: true, mode: "free", provider: "google_free",
        total_units: 10, completed_units: 10, phase: "completed", phase_steps: [],
      }),
    };
  }
  if (url.endsWith("/summary")) {
    return {
      ok: true, status: 200,
      json: async () => ({
        coverage: {
          translated_percent: 100, translated_units: 10, total_units: 10,
          qa_flagged_count: 7, quarantined_count: 0, mapinfos_untouched: true,
          untouched_logic_total: 0, engine: "mv", quarantined_items: [], system_report: {},
        },
        qa_flagged_items: [
          {
            file_name: "Map001.json",
            location: "Map001:ev7:p0.list[6]",
            flags: ["qa_stiff_dialogue_formal_words_warning"],
            translation_id: "\n<Rei>Maaf\\! Ini terasa sangat kaku\\fi\\.",
          },
          {
            file_name: "Map001.json",
            location: "Map001:ev7:p0.list[20]",
            flags: ["qa_stiff_dialogue_formal_words_warning"],
            translation_id: "\n<Rei>Maaf\\! Ini terasa sangat kaku\\fi\\.",
          },
          {
            file_name: "Map001.json",
            location: "Map001:ev7:p0.list[34]",
            flags: ["qa_stiff_dialogue_formal_words_warning"],
            translation_id: "\n<Rei>Maaf\\! Ini terasa sangat kaku\\fi\\.",
          },
          {
            file_name: "Map001.json",
            location: "Map001:ev7:p0.list[48]",
            flags: ["qa_stiff_dialogue_formal_words_warning"],
            translation_id: "\n<Rei>Maaf\\! Ini terasa sangat kaku\\fi\\.",
          },
          {
            file_name: "Map002.json",
            location: "Map002:ev1:p0.list[2]",
            flags: ["qa_adj_sekali_warning", "qa_hapax_consonant_anomaly"],
            translation_id: "Benda aneh xzqt sekali sekali\\!",
          },
          {
            file_name: "Map009.json",
            location: "Map009:ev4:p0.list[8]",
            flags: ["qa_adj_sekali_warning", "qa_hapax_consonant_anomaly"],
            translation_id: "Benda aneh xzqt sekali sekali\\!",
          },
          {
            file_name: "Map005.json",
            location: "Map005:ev2:p0.list[1]",
            flags: ["qa_tag_leak"],
            translation_id: "\\fiTeks rusak \\V[1",
          },
        ],
        preview_samples: [
          {
            speaker: "Velo",
            bucket: "DIALOGUE",
            source_en: "\\n<Velo>(I should look around a bit more before I go outside.)",
            translation_id: "\\n<Velo>(Aku harus melihat-lihat lebih jauh sebelum pergi keluar.)",
          },
          {
            speaker: "Velo",
            bucket: "DIALOGUE",
            source_en: "\\n<Velo>(I should look around a bit more before I go outside.)",
            translation_id: "\\n<Velo>(Aku harus melihat-lihat lebih jauh sebelum pergi keluar.)",
          },
          {
            speaker: "Velo",
            bucket: "DIALOGUE",
            source_en: "\\n<Velo>Let's see...",
            translation_id: "\\n<Velo>Mari kita lihat...",
          },
        ],
      }),
    };
  }
  return { ok: true, status: 200, json: async () => ({}) };
};

eval(code);

(async () => {
  for (const fn of (docListeners.DOMContentLoaded || [])) await fn();
  await new Promise((r) => setTimeout(r, 20));
  ids["input-project-path"].value = "D:/Game";
  await ids["btn-scan-path"].click();
  await new Promise((r) => setTimeout(r, 20));
  await ids["btn-start-free"].click();
  await new Promise((r) => setTimeout(r, 25));

  const rows = ids["tbody-qa-flagged"].children;
  assert.strictEqual(rows.length, 3, `Expected 3 grouped rows, got ${rows.length}`);

  // Row 1: 4 identical items -> compressed location + x4 + friendly label + clean preview.
  const r0 = rows[0].children;
  assert.strictEqual(flattenText(r0[0]).trim(), "Map001.json");
  const r0Loc = flattenText(r0[1]);
  assert(r0Loc.includes("Map001:ev7:p0.list[6, 20, 34, 48]"), `Got loc: ${r0Loc}`);
  assert(r0Loc.includes("x4"), `Expected x4 badge in: ${r0Loc}`);
  assert(r0[1].title.includes("Map001:ev7:p0.list[48]"));
  const r0Reason = flattenText(r0[2]);
  assert(r0Reason.includes("Dialog terasa agak formal/kaku"), `Got reason: ${r0Reason}`);
  assert(!r0Reason.includes("qa_"), `Raw qa_ leaked in reason: ${r0Reason}`);
  assert(r0[2].title.includes("qa_stiff_dialogue_formal_words_warning"));
  const r0Text = flattenText(r0[3]);
  assert(r0Text.includes("[Rei]"), `Expected [Rei] in preview: ${r0Text}`);
  assert(!r0Text.includes("\\!") && !r0Text.includes("\\fi") && !r0Text.includes("\\."));
  assert(r0[3].title.includes("\\fi"));

  // Row 2: 2 cross-file items + multiple friendly flags without raw snake_case.
  const r1 = rows[1].children;
  assert.strictEqual(flattenText(r1[0]).trim(), "Map002.json (+1 file)");
  assert(flattenText(r1[1]).includes("x2"));
  const r1Reason = flattenText(r1[2]);
  assert(r1Reason.includes("sekali"), `Got reason: ${r1Reason}`);
  assert(r1Reason.includes("dugaan typo"), `Got reason: ${r1Reason}`);
  assert(!r1Reason.includes("qa_"), `Raw qa_ leaked: ${r1Reason}`);

  // Row 3: structural tag error keeps raw tag text for inspection while localizing label.
  const r2 = rows[2].children;
  assert(!flattenText(r2[2]).includes("qa_"));
  assert(flattenText(r2[3]).includes("\\fi") && flattenText(r2[3]).includes("\\V[1"));

  // Preview table deduplicates identical EN->ID sample rows.
  assert.strictEqual(ids["tbody-preview"].children.length, 2);
  process.exit(0);
})().catch((err) => { console.error(err); process.exit(1); });
"""
    proc = subprocess.run(
        [node_bin, "-e", probe_script, str(app_js_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"Node probe failed:\n{proc.stdout}\n{proc.stderr}"


def test_web_ui_custom_themed_dropdowns() -> None:
    """Verify themed custom select dropdowns replace sharp white native popups cleanly."""
    css = (REPO_ROOT / "src" / "lokarpg" / "web" / "static" / "styles.css").read_text(
        encoding="utf-8"
    )
    assert ".loka-select-wrap" in css
    assert ".loka-select-trigger" in css
    assert ".loka-select-menu" in css
    assert ".loka-select-option" in css

    node_bin = shutil.which("node")
    assert node_bin is not None
    app_js_path = REPO_ROOT / "src" / "lokarpg" / "web" / "static" / "app.js"
    probe_script = r"""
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
      if (force) { set.add(c); return true; }
      set.delete(c); return false;
    },
    contains: (c) => set.has(c),
  };
}

function makeEl(id, extra = {}) {
  const listeners = {};
  const attrs = {};
  const children = [];
  const el = {
    id,
    tagName: extra.tagName || "DIV",
    type: "",
    role: "",
    tabIndex: 0,
    value: extra.value || "",
    checked: false,
    disabled: false,
    focused: false,
    textContent: "",
    title: "",
    parentNode: null,
    children,
    options: [],
    dataset: {},
    classList: makeClassList(extra.hidden ? ["hidden"] : []),
    setAttribute: (k, v) => { attrs[k] = String(v); },
    getAttribute: (k) => (k in attrs ? attrs[k] : null),
    removeAttribute: (k) => { delete attrs[k]; },
    addEventListener: (ev, fn) => { (listeners[ev] = listeners[ev] || []).push(fn); },
    click: async () => { for (const fn of (listeners.click || [])) await fn({ target: el }); },
    dispatchEvent: async (ev) => {
      for (const fn of (listeners[ev.type] || [])) await fn(ev);
    },
    focus: () => { el.focused = true; },
    contains: (target) => target === el || children.some((c) => c.contains && c.contains(target)),
    insertBefore: (newNode, refNode) => {
      newNode.parentNode = el;
      const idx = children.indexOf(refNode);
      if (idx >= 0) children.splice(idx, 0, newNode);
      else children.push(newNode);
      return newNode;
    },
    replaceChildren: (...nodes) => {
      children.length = 0;
      if (el.tagName === "SELECT") el.options.length = 0;
      nodes.forEach((n) => el.appendChild(n));
    },
    appendChild: (ch) => {
      ch.parentNode = el;
      children.push(ch);
      if (el.tagName === "SELECT" && ch.tagName === "OPTION") {
        el.options.push(ch);
      }
      return ch;
    },
    append: (...nodes) => { nodes.forEach((n) => el.appendChild(n)); },
    querySelector: () => null,
    getBoundingClientRect: () => ({ top: 120, bottom: 162, left: 10, right: 320 }),
    ...extra,
  };
  return el;
}

const formRoot = makeEl("step-2-fieldset", { tagName: "FIELDSET" });
const ids = { "step-2-fieldset": formRoot };
const hiddenInit = new Set(["step-2", "step-3", "step-4", "global-alert"]);
function getOrCreateEl(id) {
  if (!ids[id]) {
    const isSel =
      id.includes("-provider") || id.endsWith("-preset") || id === "resume-mode";
    const el = makeEl(id, { tagName: isSel ? "SELECT" : "DIV", hidden: hiddenInit.has(id) });
    if (isSel) formRoot.appendChild(el);
    ids[id] = el;
  }
  return ids[id];
}
["step-1", "step-2", "step-3", "step-4", "ai-provider", "ai-model-preset",
 "fallback-provider-select", "fallback-model-preset", "resume-mode",
 "resume-provider", "resume-model-preset", "ai-model"].forEach(getOrCreateEl);
ids["ai-provider"].value = "gemini";

const docListeners = {};
global.window = {
  __LOCAL_TOKEN__: "tok-sel",
  innerHeight: 800,
  localStorage: { getItem: () => null, setItem: () => {} },
  sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  setTimeout: () => 1,
  clearTimeout: () => {},
  setInterval: () => 1,
  clearInterval: () => {},
  matchMedia: () => ({ matches: false }),
};
global.document = {
  documentElement: { dataset: {} },
  getElementById: (id) => getOrCreateEl(id),
  querySelector: () => null,
  querySelectorAll: () => [],
  createElement: (tag) => makeEl("", { tagName: tag.toUpperCase() }),
  addEventListener: (ev, fn) => { (docListeners[ev] = docListeners[ev] || []).push(fn); },
  body: { appendChild: () => {} },
  visibilityState: "visible",
};
global.BroadcastChannel = undefined;
global.fetch = async () => ({ ok: true, status: 200, json: async () => ({}) });

eval(code);

(async () => {
  for (const fn of (docListeners.DOMContentLoaded || [])) await fn();
  await new Promise((r) => setTimeout(r, 20));

  const provWrap = ids["ai-provider"].parentNode;
  assert(provWrap.classList.contains("loka-select-wrap"), "Expected custom select wrapper");
  const trigger = provWrap.children.find(
    (c) => c.classList && c.classList.contains("loka-select-trigger")
  );
  const menu = provWrap.children.find(
    (c) => c.classList && c.classList.contains("loka-select-menu")
  );
  assert(trigger && menu, "Expected custom trigger & menu inside wrapper");
  assert(trigger.children[0].textContent.includes("Google Gemini"));
  assert(menu.classList.contains("hidden"));

  // Clicking trigger opens themed menu, clicking deepseek switches provider & updates model select.
  await trigger.click();
  assert.strictEqual(trigger.getAttribute("aria-expanded"), "true");
  assert(!menu.classList.contains("hidden"));
  const deepseekBtn = menu.children.find((b) => b.dataset.value === "deepseek");
  assert(deepseekBtn, "Expected DeepSeek option button in custom menu");
  await deepseekBtn.click();
  assert.strictEqual(ids["ai-provider"].value, "deepseek");
  assert.strictEqual(trigger.getAttribute("aria-expanded"), "false");
  assert(menu.classList.contains("hidden"));
  assert(trigger.children[0].textContent.includes("DeepSeek"));

  const modelWrap = ids["ai-model-preset"].parentNode;
  const modelTrigger = modelWrap.children.find(
    (c) => c.classList && c.classList.contains("loka-select-trigger")
  );
  assert(modelTrigger.children[0].textContent.includes("deepseek"), "Model trigger did not sync");

  // Escape key closes open menu and returns focus to trigger.
  await trigger.click();
  assert(!menu.classList.contains("hidden"));
  for (const fn of (docListeners.keydown || [])) {
    await fn({ key: "Escape", preventDefault: () => {} });
  }
  assert(menu.classList.contains("hidden"));
  assert.strictEqual(trigger.focused, true);
  process.exit(0);
})().catch((err) => { console.error(err); process.exit(1); });
"""
    proc = subprocess.run(
        [node_bin, "-e", probe_script, str(app_js_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"Node probe failed:\n{proc.stdout}\n{proc.stderr}"


def test_web_ui_file_input_custom_rules_layout_and_offline_error() -> None:
    """Verify aligned custom-rules rows, themed file selector CSS, and server-offline msg."""
    html = (REPO_ROOT / "src" / "lokarpg" / "web" / "templates" / "index.html").read_text(
        encoding="utf-8"
    )
    css = (REPO_ROOT / "src" / "lokarpg" / "web" / "static" / "styles.css").read_text(
        encoding="utf-8"
    )
    assert 'class="custom-rule-controls"' in html
    assert 'class="custom-rule-actions"' in html
    assert 'input[type="file"]::file-selector-button' in css
    assert ".custom-rule-controls" in css
    assert ".custom-rule-actions" in css
    assert ".disclosure[open] > summary::before" in css

    node_bin = shutil.which("node")
    assert node_bin is not None
    app_js_path = REPO_ROOT / "src" / "lokarpg" / "web" / "static" / "app.js"
    probe_script = r"""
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
      if (force) { set.add(c); return true; }
      set.delete(c); return false;
    },
    contains: (c) => set.has(c),
  };
}

function makeEl(id, extra = {}) {
  const listeners = {};
  const attrs = {};
  const children = [];
  return {
    id,
    tagName: extra.tagName || "DIV",
    value: extra.value || "",
    checked: false,
    disabled: false,
    textContent: "",
    children,
    options: [],
    dataset: {},
    classList: makeClassList(extra.hidden ? ["hidden"] : []),
    setAttribute: (k, v) => { attrs[k] = String(v); },
    getAttribute: (k) => (k in attrs ? attrs[k] : null),
    removeAttribute: (k) => { delete attrs[k]; },
    addEventListener: (ev, fn) => { (listeners[ev] = listeners[ev] || []).push(fn); },
    click: async () => { for (const fn of (listeners.click || [])) await fn({}); },
    replaceChildren: (...nodes) => { children.length = 0; children.push(...nodes); },
    appendChild: (ch) => { children.push(ch); return ch; },
    append: (...nodes) => { children.push(...nodes); },
    querySelector: () => null,
    getBoundingClientRect: () => ({ top: 10 }),
    ...extra,
  };
}

const ids = {};
function getOrCreateEl(id) {
  if (!ids[id]) {
    const isSel = id.includes("-provider") || id.endsWith("-preset") || id === "resume-mode";
    ids[id] = makeEl(id, { tagName: isSel ? "SELECT" : "DIV", hidden: id === "global-alert" });
  }
  return ids[id];
}
["step-1", "step-2", "step-3", "step-4", "global-alert", "global-alert-text",
 "status-connection", "input-project-path", "btn-scan-path"].forEach(getOrCreateEl);
ids["ai-provider"] = getOrCreateEl("ai-provider");
ids["ai-provider"].value = "gemini";

const docListeners = {};
global.window = {
  __LOCAL_TOKEN__: "tok-off",
  localStorage: { getItem: () => null, setItem: () => {} },
  sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  setTimeout: () => 1,
  clearTimeout: () => {},
  setInterval: () => 1,
  clearInterval: () => {},
  matchMedia: () => ({ matches: false }),
};
global.document = {
  documentElement: { dataset: {} },
  getElementById: (id) => getOrCreateEl(id),
  querySelectorAll: () => [],
  createElement: (tag) => makeEl("", { tagName: tag.toUpperCase() }),
  addEventListener: (ev, fn) => { (docListeners[ev] = docListeners[ev] || []).push(fn); },
  body: { appendChild: () => {} },
  visibilityState: "visible",
};
global.BroadcastChannel = undefined;

let simulateOffline = false;
global.fetch = async () => {
  if (simulateOffline) {
    throw new TypeError("Failed to fetch");
  }
  return { ok: true, status: 200, json: async () => [] };
};

eval(code);

(async () => {
  for (const fn of (docListeners.DOMContentLoaded || [])) await fn();
  await new Promise((r) => setTimeout(r, 20));

  simulateOffline = true;
  ids["input-project-path"].value = "D:/Game";
  await ids["btn-scan-path"].click();
  await new Promise((r) => setTimeout(r, 20));

  const alertMsg = ids["global-alert-text"].textContent;
  assert(!ids["global-alert"].classList.contains("hidden"), "Alert should be visible");
  assert(!alertMsg.includes("Failed to fetch"), `Raw Failed to fetch leaked: ${alertMsg}`);
  assert(alertMsg.toLowerCase().includes("server lokal"), `Expected offline message: ${alertMsg}`);
  assert.strictEqual(ids["status-connection"].textContent, "Server terputus");
  process.exit(0);
})().catch((err) => { console.error(err); process.exit(1); });
"""
    proc = subprocess.run(
        [node_bin, "-e", probe_script, str(app_js_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"Node probe failed:\n{proc.stdout}\n{proc.stderr}"


@pytest.mark.anyio
async def test_web_ui_self_hosted_fonts_csp_preload_and_ofl_license() -> None:
    import mimetypes

    fonts_dir = REPO_ROOT / "src" / "lokarpg" / "web" / "static" / "fonts"
    assert fonts_dir.is_dir()

    fraunces_candidates = (
        "fraunces-latin-opsz-normal.woff2",
        "fraunces-latin-wght-normal.woff2",
    )
    present_fraunces = [name for name in fraunces_candidates if (fonts_dir / name).is_file()]
    assert len(present_fraunces) == 1, f"Expected one Fraunces woff2, got {present_fraunces}"
    fraunces_file = present_fraunces[0]

    expected_fonts = (
        fraunces_file,
        "plus-jakarta-sans-latin-wght-normal.woff2",
        "ibm-plex-mono-latin-400-normal.woff2",
        "ibm-plex-mono-latin-500-normal.woff2",
    )
    for filename in expected_fonts:
        font_path = fonts_dir / filename
        assert font_path.is_file(), f"Missing font file: {font_path}"
        raw = font_path.read_bytes()
        assert raw[:4] == b"wOF2", f"Invalid wOFF2 magic bytes in {filename}: {raw[:4]!r}"
        assert 10 * 1024 <= len(raw) <= 150 * 1024, f"Unexpected size for {filename}: {len(raw)}"

    ofl_path = fonts_dir / "OFL.txt"
    assert ofl_path.is_file()
    ofl_text = ofl_path.read_text(encoding="utf-8")
    assert "SIL OPEN FONT LICENSE" in ofl_text
    assert "Version 1.1" in ofl_text
    assert "Fraunces" in ofl_text and "Undercase Type" in ofl_text
    assert "Plus Jakarta Sans" in ofl_text and "Tokotype" in ofl_text
    assert "Gumpita Rahayu" in ofl_text
    assert "IBM Plex" in ofl_text and "IBM Corp" in ofl_text

    app = create_app(port=18470, session_token="ui-tok-fonts")
    assert mimetypes.guess_type("sample.woff2")[0] == "font/woff2"
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18470") as client:
        root = await client.get("/")
        assert root.status_code == 200
        csp = root.headers.get("content-security-policy", "")
        assert "default-src 'self'" in csp
        assert "style-src 'self'" in csp
        assert "font-src 'self'" in csp
        assert "img-src 'self' data:" in csp

        html = root.text
        _assert_allowed_html_urls(html)
        assert not re.search(r"\son[a-z]+\s*=", html, re.IGNORECASE)
        assert not re.search(r"<[a-z][^>]*\sstyle\s*=", html, re.IGNORECASE)

        preload_jakarta = (
            '<link rel="preload" as="font" type="font/woff2" '
            'href="/static/fonts/plus-jakarta-sans-latin-wght-normal.woff2" '
            'crossorigin="anonymous"'
        )
        preload_fraunces = (
            '<link rel="preload" as="font" type="font/woff2" '
            f'href="/static/fonts/{fraunces_file}" '
            'crossorigin="anonymous"'
        )
        assert preload_jakarta in html
        assert preload_fraunces in html
        css_link_pos = html.index('href="/static/styles.css"')
        assert html.index(preload_jakarta) < css_link_pos
        assert html.index(preload_fraunces) < css_link_pos

        for filename in expected_fonts:
            resp = await client.get(f"/static/fonts/{filename}")
            assert resp.status_code == 200, filename
            assert "font/woff2" in resp.headers.get("content-type", ""), filename
            assert resp.content[:4] == b"wOF2", filename

        css_resp = await client.get("/static/styles.css")
        assert css_resp.status_code == 200
        css = css_resp.text
        assert not re.search(r"https?://", css, re.IGNORECASE)
        assert "@font-face" in css
        assert "font-display: swap" in css
        assert "unicode-range:" in css
        for filename in expected_fonts:
            assert f"/static/fonts/{filename}" in css
        assert 'font-family: "Fraunces"' in css
        assert 'font-family: "Plus Jakarta Sans"' in css
        assert 'font-family: "IBM Plex Mono"' in css
        assert '--font-display: "Fraunces"' in css
        assert '--font-sans: "Plus Jakarta Sans"' in css
        assert '--font-mono: "IBM Plex Mono"' in css
        assert "font-optical-sizing: auto" in css
        assert '"SOFT" 25' in css and '"WONK" 0' in css
        assert "font-variant-numeric: tabular-nums" in css

    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    pkg_patterns = pyproject["tool"]["setuptools"]["package-data"]["lokarpg"]
    pkg_root = REPO_ROOT / "src" / "lokarpg"
    matched_files = {p.resolve() for pat in pkg_patterns for p in pkg_root.glob(pat) if p.is_file()}
    for required_asset in (*expected_fonts, "OFL.txt"):
        assert (fonts_dir / required_asset).resolve() in matched_files, required_asset


@pytest.mark.anyio
async def test_web_ui_zero_layout_shift_rules() -> None:
    app = create_app(port=18470, session_token="ui-tok-cls")
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18470") as client:
        root = await client.get("/")
        assert root.status_code == 200
        html = root.text
        _assert_allowed_html_urls(html)
        assert not re.search(r"\son[a-z]+\s*=", html, re.IGNORECASE)
        assert not re.search(r"<[a-z][^>]*\sstyle\s*=", html, re.IGNORECASE)

        for tag_open in (
            '<header class="shell topbar">',
            '<nav class="shell stepper"',
            '<aside id="active-config-bar" class="shell active-config-bar hidden"',
            '<main class="shell">',
        ):
            assert tag_open in html

        for label in ("Pilih Game", "Atur Terjemahan", "Proses", "Hasil"):
            assert f'class="step-pill-label" data-label="{label}">{label}</span>' in html

        css = (await client.get("/static/styles.css")).text
        assert not re.search(r"https?://", css, re.IGNORECASE)

        html_block = re.search(r"(?m)^html\s*\{([^}]*)\}", css)
        assert html_block is not None
        assert "scrollbar-gutter: stable" in html_block.group(1)

        shell_block = re.search(r"(?m)^\.shell\s*\{([^}]*)\}", css)
        assert shell_block is not None
        shell_css = shell_block.group(1)
        assert "max-width: 1160px" in shell_css
        assert "margin-inline: auto" in shell_css
        assert "box-sizing: border-box" in shell_css

        logo_block = re.search(r"(?m)^\.brand-logo\s*\{([^}]*)\}", css)
        assert logo_block is not None
        logo_css = logo_block.group(1)
        assert "width: 192px" in logo_css
        assert "height: 64px" in logo_css
        assert "flex-shrink: 0" in logo_css

        assert ".step-pill-label::after" in css
        assert "content: attr(data-label)" in css
        assert "min-width: 0;" in css
        assert "overflow-x: auto;" in css


@pytest.mark.anyio
async def test_web_custom_rules_validate_hides_internal_exception_details(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    import yaml

    import lokarpg.web.server as server_mod

    def _boom_glossary(_content: str) -> dict[str, object]:
        raise ValueError("secret-internal-trace-marker AIzaSecretKey123456")

    def _boom_qa(_content: str) -> object:
        raise yaml.YAMLError("secret-internal-yaml-marker")

    monkeypatch.setattr(server_mod, "parse_custom_glossary_text", _boom_glossary)
    monkeypatch.setattr(server_mod, "parse_custom_qa_rules_text", _boom_qa)

    app = create_app(port=18470, session_token="ui-tok-err-1")
    headers = {"X-Local-Token": "ui-tok-err-1"}
    transport = httpx.ASGITransport(app=app)

    with caplog.at_level(logging.WARNING, logger="lokarpg.web.server"):
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://127.0.0.1:18470",
        ) as client:
            r_glossary = await client.post(
                "/api/custom-rules/validate",
                headers=headers,
                json={"kind": "glossary", "content": "Hero: Pahlawan"},
            )
            assert r_glossary.status_code == 400
            assert "secret-internal-trace-marker" not in r_glossary.text
            assert "AIzaSecretKey123456" not in r_glossary.text
            glossary_detail = r_glossary.json()["detail"]
            assert isinstance(glossary_detail, str) and "tidak valid" in glossary_detail.lower()

            r_qa = await client.post(
                "/api/custom-rules/validate",
                headers=headers,
                json={"kind": "qa_rules", "content": "prompt_avoid_words: []"},
            )
            assert r_qa.status_code == 400
            assert "secret-internal-yaml-marker" not in r_qa.text
            qa_detail = r_qa.json()["detail"]
            assert isinstance(qa_detail, str) and "tidak valid" in qa_detail.lower()

    assert "secret-internal-trace-marker" in caplog.text
    assert "AIzaSecretKey123456" not in caplog.text
    assert "[REDACTED]" in caplog.text


@pytest.mark.anyio
async def test_web_exception_handlers_hide_internal_exception_details(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    import lokarpg.web.server as server_mod
    from lokarpg.translators.profiler import AIProfilerError
    from lokarpg.web.job_manager import JobConflictError, ScanNotFoundError

    jm = JobManager(keepalive_interval=0.05)
    try:

        async def _raise_scan_not_found(_scan_id: str) -> object:
            raise ScanNotFoundError("secret-internal-trace-marker missing-scan")

        def _raise_conflict(_job_id: str) -> object:
            raise JobConflictError("secret-internal-trace-marker job-conflict")

        async def _raise_profiler_error(**_kwargs: object) -> object:
            raise AIProfilerError("secret-internal-trace-marker AIzaProfilerSecret999")

        monkeypatch.setattr(jm, "get_scan_summary", _raise_scan_not_found)
        monkeypatch.setattr(jm, "pause_job", _raise_conflict)
        monkeypatch.setattr(jm, "run_profiler", _raise_profiler_error)
        monkeypatch.setattr(
            server_mod,
            "validate_local_mv_project_path",
            lambda _p: (_ for _ in ()).throw(
                OSError("secret-internal-trace-marker C:/secret/path")
            ),
        )

        app = create_app(port=18470, session_token="ui-tok-err-2", job_manager=jm)
        headers = {"X-Local-Token": "ui-tok-err-2"}
        transport = httpx.ASGITransport(app=app)

        with caplog.at_level(logging.WARNING, logger="lokarpg.web.server"):
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://127.0.0.1:18470",
            ) as client:
                r_404 = await client.get("/api/scans/scan-x", headers=headers)
                assert r_404.status_code == 404
                assert "secret-internal-trace-marker" not in r_404.text
                assert r_404.json()["detail"]

                r_409 = await client.post("/api/jobs/job-x/pause", headers=headers)
                assert r_409.status_code == 409
                assert "secret-internal-trace-marker" not in r_409.text
                assert r_409.json()["detail"]

                r_400 = await client.post(
                    "/api/scan",
                    headers=headers,
                    json={"project_path": "D:/FakeGame"},
                )
                assert r_400.status_code == 400
                assert "secret-internal-trace-marker" not in r_400.text
                assert "C:/secret/path" not in r_400.text
                assert r_400.json()["detail"]

                r_502 = await client.post(
                    "/api/profile",
                    headers=headers,
                    json={"scan_id": "scan-x", "provider": "gemini"},
                )
                assert r_502.status_code == 502
                assert "secret-internal-trace-marker" not in r_502.text
                assert "AIzaProfilerSecret999" not in r_502.text
                assert r_502.json()["detail"]

                r_cred = await client.post(
                    "/api/credentials/test",
                    headers=headers,
                    json={"provider": "gemini", "key_id": "missing-id"},
                )
                assert r_cred.status_code == 400
                assert r_cred.json()["detail"] == "API key tidak ditemukan di penyimpanan."

        assert "secret-internal-trace-marker" in caplog.text
        assert "AIzaProfilerSecret999" not in caplog.text
    finally:
        await jm.shutdown()


@pytest.mark.anyio
async def test_web_ui_step4_has_editor_entry_and_4_step_pills() -> None:
    app = create_app(port=18470, session_token="ui-tok-ed1")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18470") as client:
        html = (await client.get("/")).text
    step_pills = re.findall(r'class="step-pill"[^>]*data-step="(\d+)"', html)
    assert step_pills == ["1", "2", "3", "4"]
    assert 'id="step-5"' not in html
    assert 'id="result-summary-view"' in html
    assert 'id="result-editor-view"' in html
    assert 'id="btn-open-editor"' in html
    assert "Edit Terjemahan" in html
    assert '<script defer src="/static/editor.js"></script>' in html


@pytest.mark.anyio
async def test_web_ui_editor_js_static_security_and_csp() -> None:
    app = create_app(port=18470, session_token="ui-tok-ed2")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18470") as client:
        js = await client.get("/static/editor.js")
    assert js.status_code == 200
    assert "javascript" in js.headers.get("content-type", "")
    assert "innerHTML" not in js.text
    assert "outerHTML" not in js.text
    assert "insertAdjacentHTML" not in js.text
    assert ".style." not in js.text
    assert not re.search(r"https?://", js.text, re.IGNORECASE)


def test_web_ui_editor_js_syntax_and_init_probe() -> None:
    node_bin = shutil.which("node")
    assert node_bin is not None
    editor_js_path = REPO_ROOT / "src" / "lokarpg" / "web" / "static" / "editor.js"
    syntax = subprocess.run(
        [node_bin, "--check", str(editor_js_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert syntax.returncode == 0, syntax.stderr

    probe = r"""
const fs = require("fs");
const assert = require("assert");
const code = fs.readFileSync(process.argv[1], "utf8");
const elements = {};
function makeEl(id) {
  const classes = new Set();
  const listeners = {};
  const attrs = {};
  return {
    id,
    value: "",
    textContent: "",
    disabled: false,
    checked: false,
    children: [],
    dataset: {},
    classList: {
      add: (...c) => c.forEach((x) => classes.add(x)),
      remove: (...c) => c.forEach((x) => classes.delete(x)),
      toggle: (c, f) => {
        if (f === undefined) {
          if (classes.has(c)) classes.delete(c);
          else classes.add(c);
        } else if (f) {
          classes.add(c);
        } else {
          classes.delete(c);
        }
      },
      contains: (c) => classes.has(c),
    },
    setAttribute: (k, v) => { attrs[k] = String(v); },
    getAttribute: (k) => attrs[k] || null,
    addEventListener: (ev, fn) => { (listeners[ev] = listeners[ev] || []).push(fn); },
    append: (...n) => { elements[id].children.push(...n); },
    appendChild: (n) => { elements[id].children.push(n); },
    replaceChildren: (...n) => { elements[id].children = n; },
    querySelector: () => null,
    focus: () => {},
    click: async () => { for (const fn of (listeners.click || [])) await fn({}); },
  };
}
[
  "btn-open-editor", "btn-editor-back", "btn-editor-rebuild-download",
  "result-summary-view", "result-editor-view", "editor-file-list",
  "editor-unit-list", "editor-flag-filter", "editor-dirty-badge",
  "btn-editor-prev", "btn-editor-next", "editor-page-info",
  "btn-editor-undo", "btn-editor-reset-scope",
].forEach((id) => { elements[id] = makeEl(id); });
elements["result-editor-view"].classList.add("hidden");
const docListeners = {};
global.document = {
  getElementById: (id) => elements[id] || null,
  querySelectorAll: () => [],
  createElement: (tag) => makeEl(tag),
  addEventListener: (ev, fn) => { (docListeners[ev] = docListeners[ev] || []).push(fn); },
};
let fetched = null;
global.window = {
  setTimeout,
  clearTimeout,
  __LOKARPG_EDITOR_BRIDGE__: {
    getJobId: () => "job-probe-1",
    apiFetch: async (url) => {
      fetched = url;
      return {
        ok: true,
        json: async () => ({
          units: [],
          files: [],
          total_filtered: 0,
          summary: {
            total: 0,
            translated: 0,
            edited: 0,
            flagged: 0,
            quarantined: 0,
            artifacts_dirty: false,
            can_undo_batch: false,
          },
          qa_flag_counts: {},
        }),
      };
    },
    onClose: () => {
      elements["result-editor-view"].classList.add("hidden");
      elements["result-summary-view"].classList.remove("hidden");
    },
    triggerPatchDownload: async () => {},
  },
};
eval(code);
(async () => {
  for (const fn of (docListeners.DOMContentLoaded || [])) fn();
  await elements["btn-open-editor"].click();
  await new Promise((r) => setTimeout(r, 20));
  assert(fetched && fetched.includes("/api/jobs/job-probe-1/units"));
  assert(!elements["result-editor-view"].classList.contains("hidden"));
  await elements["btn-editor-back"].click();
  assert(elements["result-editor-view"].classList.contains("hidden"));
  process.exit(0);
})().catch((err) => { console.error(err); process.exit(1); });
"""
    proc = subprocess.run(
        [node_bin, "-e", probe, str(editor_js_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"Probe failed:\n{proc.stderr}"


def test_web_ui_source_lang_resets_on_new_scan_and_refreshes_estimate() -> None:
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not available")
    app_js_path = (
        Path(__file__).resolve().parents[1] / "src" / "lokarpg" / "web" / "static" / "app.js"
    )
    probe_script = r"""
const fs = require("fs");
const assert = require("assert");
const code = fs.readFileSync(process.argv[1], "utf8");

function makeEl(id, opts = {}) {
  const listeners = {};
  const classes = new Set();
  const attrs = Object.assign({}, opts.attrs || {});
  return {
    id,
    tagName: opts.tagName || "DIV",
    value: opts.value || "",
    textContent: "",
    innerHTML: "",
    checked: false,
    disabled: false,
    dataset: Object.assign({}, opts.dataset || {}),
    style: {},
    options: [],
    classList: {
      add: (...c) => c.forEach((x) => classes.add(x)),
      remove: (...c) => c.forEach((x) => classes.delete(x)),
      toggle: (c, f) => {
        const shouldAdd = f === undefined ? !classes.has(c) : f;
        if (shouldAdd) classes.add(c);
        else classes.delete(c);
      },
      contains: (c) => classes.has(c),
    },
    setAttribute: (k, v) => { attrs[k] = String(v); },
    removeAttribute: (k) => { delete attrs[k]; },
    getAttribute: (k) => (k in attrs ? attrs[k] : null),
    addEventListener: (ev, fn) => { (listeners[ev] = listeners[ev] || []).push(fn); },
    click: async () => {
      for (const fn of (listeners.click || [])) {
        await fn({ currentTarget: this, target: this });
      }
    },
    querySelectorAll: () => [],
    querySelector: () => null,
    appendChild: (ch) => ch,
    append: () => {},
    replaceChildren: () => {},
    focus: () => {},
    select: () => {},
    remove: () => {},
    getBoundingClientRect: () => ({ top: 10 }),
    closest: () => null,
  };
}

const ids = {};
const getOrCreateEl = (id) => {
  if (!ids[id]) {
    ids[id] = makeEl(id, { tagName: id === "ai-provider" ? "SELECT" : "DIV" });
  }
  return ids[id];
};
[
  "input-project-path",
  "btn-scan-path",
  "ai-provider",
  "ai-model",
  "tab-mode-ai",
  "tab-mode-hybrid",
  "tab-mode-free",
].forEach(getOrCreateEl);
ids["ai-provider"].value = "gemini";

const enBtn = makeEl("slot-en", {
  dataset: { langSlot: "en-id" },
  attrs: { "aria-pressed": "true" },
});
const jpBtn = makeEl("slot-jp", {
  dataset: { langSlot: "jp-id" },
  attrs: { "aria-pressed": "false" },
});
const slotButtons = [enBtn, jpBtn];

const docListeners = {};
global.window = {
  __LOCAL_TOKEN__: "tok",
  localStorage: { getItem: () => null, setItem: () => {} },
  sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  setTimeout: () => 1,
  clearTimeout: () => {},
  setInterval: () => 1,
  clearInterval: () => {},
  matchMedia: () => ({ matches: false }),
};
global.document = {
  documentElement: { dataset: {} },
  getElementById: (id) => getOrCreateEl(id),
  querySelectorAll: (sel) => (
    sel === "[data-lang-slot]" || sel === ".slot-option" ? slotButtons : []
  ),
  createElement: (tag) => makeEl("", { tagName: tag.toUpperCase() }),
  addEventListener: (ev, fn) => { (docListeners[ev] = docListeners[ev] || []).push(fn); },
  body: { appendChild: () => {} },
  visibilityState: "visible",
};
global.BroadcastChannel = undefined;

let scanLang = "en";
let scanCounter = 0;
const estimateBodies = [];
global.fetch = async (url, init) => {
  if (url === "/api/scan") {
    scanCounter += 1;
    return {
      ok: true, status: 200,
      json: async () => ({
        scan_id: `scan-${scanCounter}`, game_title: `Game ${scanCounter}`, engine: "mv",
        engine_display_name: "RPG Maker MV", detected_source_lang: scanLang,
        translatable_units: 10, dialogue_blocks: 8, choice_groups: 2, scroll_blocks: 0,
        display_names_count: 0, protected_logic_count: 0, active_plugins: [],
      }),
    };
  }
  if (url === "/api/estimate") {
    estimateBodies.push(JSON.parse(init.body));
    return {
      ok: true,
      status: 200,
      json: async () => ({
        min_usd: 0,
        max_usd: 0,
        input_tokens: 100,
        output_tokens: 50,
        skipped_units: 0,
      }),
    };
  }
  return { ok: true, status: 200, json: async () => ({}) };
};

// Override click dispatch so listeners receive currentTarget properly.
function bindClick(el) {
  const realListeners = {};
  el.addEventListener = (ev, fn) => { (realListeners[ev] = realListeners[ev] || []).push(fn); };
  el.click = async () => {
    for (const fn of (realListeners.click || [])) {
      await fn({ currentTarget: el, target: el });
    }
  };
}
bindClick(enBtn);
bindClick(jpBtn);

eval(code);
(async () => {
  for (const fn of (docListeners.DOMContentLoaded || [])) await fn();
  await new Promise((r) => setTimeout(r, 15));

  // Scan EN game, switch to AI mode, then click JP slot -> triggers
  // /api/estimate with source_lang="ja".
  ids["input-project-path"].value = "D:/GameEN";
  await ids["btn-scan-path"].click();
  await new Promise((r) => setTimeout(r, 15));
  await ids["tab-mode-ai"].click();
  estimateBodies.length = 0;
  await jpBtn.click();
  await new Promise((r) => setTimeout(r, 15));
  assert.strictEqual(jpBtn.getAttribute("aria-pressed"), "true");
  assert(estimateBodies.length >= 1, "expected /api/estimate call on slot switch");
  assert.strictEqual(estimateBodies[estimateBodies.length - 1].source_lang, "ja");

  // Scan a fresh EN game -> resets sticky JP slot back to auto/EN.
  scanLang = "en";
  ids["input-project-path"].value = "D:/GameEN2";
  await ids["btn-scan-path"].click();
  await new Promise((r) => setTimeout(r, 15));
  assert.strictEqual(enBtn.getAttribute("aria-pressed"), "true");
  assert.strictEqual(jpBtn.getAttribute("aria-pressed"), "false");
  process.exit(0);
})().catch((err) => { console.error(err); process.exit(1); });
"""
    proc = subprocess.run(
        [node_bin, "-e", probe_script, str(app_js_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"Node probe failed:\n{proc.stdout}\n{proc.stderr}"


def test_w5b_glossary_drawer_markup_and_csp_hygiene() -> None:
    """Wave 5B: static markup, a11y attributes, 0 inline styles, and 0 dangerous DOM sinks."""
    html = (REPO_ROOT / "src" / "lokarpg" / "web" / "templates" / "index.html").read_text(
        encoding="utf-8"
    )
    app_js = (REPO_ROOT / "src" / "lokarpg" / "web" / "static" / "app.js").read_text(
        encoding="utf-8"
    )
    editor_js = (REPO_ROOT / "src" / "lokarpg" / "web" / "static" / "editor.js").read_text(
        encoding="utf-8"
    )

    for token in (
        'id="glossary-drawer-backdrop"',
        'id="glossary-drawer"',
        'role="dialog"',
        'aria-modal="true"',
        'id="glossary-drawer-dirty"',
        'id="tab-glossary-terms"',
        'id="tab-glossary-chars"',
        'id="glossary-drawer-search"',
        'id="btn-glossary-drawer-add"',
        'id="glossary-drawer-context-note"',
        'id="glossary-drawer-error"',
        'id="btn-glossary-drawer-cancel"',
        'id="btn-glossary-drawer-apply"',
        'id="btn-open-glossary-drawer-rules"',
        'id="btn-open-glossary-drawer-profile"',
        'id="btn-open-glossary-drawer-step4"',
        'id="btn-open-glossary-drawer-editor"',
    ):
        assert token in html, token

    assert not re.search(r"<[a-z][^>]*\sstyle\s*=", html, re.IGNORECASE)
    for src_js in (app_js, editor_js):
        for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", ".style.", "cssText", "eval("):
            assert sink not in src_js, sink

    node_bin = shutil.which("node")
    assert node_bin is not None
    _run_wave_b_behavior_probe(
        node_bin,
        REPO_ROOT / "src" / "lokarpg" / "web" / "static" / "app.js",
    )


def test_active_config_bar_editorial_two_row_markup_and_css() -> None:
    """Verify 2-row #active-config-bar markup, non-truncating CSS, and CSP hygiene."""
    html = (REPO_ROOT / "src" / "lokarpg" / "web" / "templates" / "index.html").read_text(
        encoding="utf-8"
    )
    css = (REPO_ROOT / "src" / "lokarpg" / "web" / "static" / "styles.css").read_text(
        encoding="utf-8"
    )
    app_js = (REPO_ROOT / "src" / "lokarpg" / "web" / "static" / "app.js").read_text(
        encoding="utf-8"
    )

    for token in (
        'id="active-config-bar"',
        'class="active-config-head"',
        'id="active-config-game"',
        'id="active-config-engine"',
        'class="active-config-meta"',
        'id="active-config-target"',
        'id="active-config-mode"',
        'id="active-config-model"',
    ):
        assert token in html, token

    assert not re.search(r"<[a-z][^>]*\sstyle\s*=", html, re.IGNORECASE)
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", ".style.", "cssText", "eval("):
        assert sink not in app_js, sink

    bar_block = re.search(r"(?m)^\.active-config-bar\s*\{([^}]*)\}", css)
    assert bar_block is not None
    assert "grid-template-columns" not in bar_block.group(1)

    meta_block = re.search(r"(?m)^\.active-config-meta\s*\{([^}]*)\}", css)
    assert meta_block is not None
    assert "border-top: 1px solid var(--border-hairline)" in meta_block.group(1)

    for selector in (r"\.active-config-title", r"\.active-config-model-chip"):
        m = re.search(rf"(?m)^{selector}\s*\{{([^}}]*)\}}", css)
        assert m is not None, selector
        block = m.group(1)
        assert "text-overflow: ellipsis" not in block, selector
        assert "white-space: nowrap" not in block, selector
        assert "overflow-wrap: anywhere" in block, selector
