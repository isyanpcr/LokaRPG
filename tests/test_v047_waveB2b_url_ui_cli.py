"""Wave B2b tests for H10-H11: 3-way OpenAI-compat URL normalization, API key parity,
bad-request error boundary, and Web UI base-url isolation."""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from lokarpg.translators.ai_client import (
    AIClient,
    AIProviderConfig,
    fetch_openai_compat_models,
)
from lokarpg.translators.ai_client import test_provider_api_key as probe_provider_api_key


def test_h10_openai_compat_url_normalization_3way_consistency() -> None:
    from lokarpg.translators.ai_client import (
        resolve_openai_compat_chat_url,
        resolve_openai_compat_models_urls,
    )

    assert resolve_openai_compat_models_urls("http://127.0.0.1:1234") == [
        "http://127.0.0.1:1234/v1/models",
        "http://127.0.0.1:1234/models",
    ]
    assert resolve_openai_compat_chat_url("http://127.0.0.1:1234") == (
        "http://127.0.0.1:1234/v1/chat/completions"
    )
    assert resolve_openai_compat_chat_url("http://127.0.0.1:1234/") == (
        "http://127.0.0.1:1234/v1/chat/completions"
    )

    assert resolve_openai_compat_models_urls("http://localhost:1234/v1/") == [
        "http://localhost:1234/v1/models"
    ]
    assert resolve_openai_compat_chat_url("http://localhost:1234/v1/") == (
        "http://localhost:1234/v1/chat/completions"
    )

    assert resolve_openai_compat_models_urls("https://nano-gpt.com/api/v1") == [
        "https://nano-gpt.com/api/v1/models"
    ]
    assert resolve_openai_compat_chat_url("https://nano-gpt.com/api/v1") == (
        "https://nano-gpt.com/api/v1/chat/completions"
    )

    assert resolve_openai_compat_models_urls(
        "https://generativelanguage.googleapis.com/v1beta/openai"
    ) == ["https://generativelanguage.googleapis.com/v1beta/openai/models"]
    assert (
        resolve_openai_compat_chat_url("https://generativelanguage.googleapis.com/v1beta/openai")
        == "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    )

    assert resolve_openai_compat_chat_url("http://localhost:1234/v1/CHAT/COMPLETIONS") == (
        "http://localhost:1234/v1/CHAT/COMPLETIONS"
    )
    assert resolve_openai_compat_models_urls("http://localhost:1234/v1/CHAT/COMPLETIONS") == [
        "http://localhost:1234/v1/models"
    ]

    azure_url = (
        "https://my-res.openai.azure.com/openai/deployments/gpt4"
        "/chat/completions?api-version=2024-10-21"
    )
    assert resolve_openai_compat_chat_url(azure_url) == azure_url
    assert resolve_openai_compat_models_urls(azure_url) == [
        "https://my-res.openai.azure.com/openai/deployments/gpt4/models?api-version=2024-10-21"
    ]

    # Live check across _build_request, fetch_openai_compat_models, and test_provider_api_key.
    cfg_bare = AIProviderConfig(
        provider="openai_compat",
        model_id="qwen2.5-7b",
        base_url="http://127.0.0.1:1234",
    )
    url_bare, _, _ = AIClient(cfg_bare)._build_request(
        system_prompt="sys",
        user_prompt="hi",
        json_schema=None,
        stage="translate",
        schema_name="translation_batch",
    )
    assert url_bare == "http://127.0.0.1:1234/v1/chat/completions"

    cfg_azure = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o",
        api_key=SecretStr("sk-azure-test-123"),
        base_url=azure_url,
    )
    url_azure, _, _ = AIClient(cfg_azure)._build_request(
        system_prompt="sys",
        user_prompt="hi",
        json_schema=None,
        stage="translate",
        schema_name="translation_batch",
    )
    assert url_azure == azure_url

    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        seen_urls.append(url_str)
        if url_str == "http://127.0.0.1:1234/v1/models":
            return httpx.Response(404, json={"error": "not found"})
        if url_str == "http://127.0.0.1:1234/models":
            return httpx.Response(200, json={"data": [{"id": "local-qwen"}]})
        return httpx.Response(500)

    transport = httpx.MockTransport(handler)

    async def exercise() -> None:
        seen_urls.clear()
        probe = await probe_provider_api_key(
            "openai_compat",
            "",
            base_url="http://127.0.0.1:1234",
            transport=transport,
        )
        assert probe["valid"] is True
        assert seen_urls == [
            "http://127.0.0.1:1234/v1/models",
            "http://127.0.0.1:1234/models",
        ]

        seen_urls.clear()
        fetched = await fetch_openai_compat_models(
            "http://127.0.0.1:1234",
            "",
            transport=transport,
        )
        assert fetched["ok"] is True
        assert fetched["models"] == ["local-qwen"]
        assert seen_urls == [
            "http://127.0.0.1:1234/v1/models",
            "http://127.0.0.1:1234/models",
        ]

    asyncio.run(exercise())


def test_h10_provider_requires_api_key_parity_client_web_cli(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lokarpg.translators.ai_client import provider_requires_api_key
    from lokarpg.web.job_manager import JobManager
    from lokarpg.web.security import CredentialStore

    assert provider_requires_api_key("ollama", None) is False
    assert provider_requires_api_key("ollama", "http://127.0.0.1:11434") is False
    assert provider_requires_api_key("openai_compat", "http://127.0.0.1:1234") is False
    assert provider_requires_api_key("openai_compat", "http://localhost:8080/v1") is False
    assert provider_requires_api_key("openai_compat", "http://192.168.1.25:1234/v1") is False

    assert provider_requires_api_key("openai_compat", None) is True
    assert provider_requires_api_key("openai_compat", "") is True
    assert provider_requires_api_key("openai_compat", "https://api.openai.com/v1") is True
    assert provider_requires_api_key("openai_compat", "https://nano-gpt.com/api/v1") is True
    for cloud_prov in ("gemini", "deepseek", "groq", "openrouter", "mistral"):
        assert provider_requires_api_key(cloud_prov, None) is True
        assert provider_requires_api_key(cloud_prov, "http://127.0.0.1:1234/v1") is True

    # test_provider_api_key rejects remote openai_compat without key without hitting network.
    called = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal called
        called += 1
        return httpx.Response(200, json={"data": []})

    res_remote = asyncio.run(
        probe_provider_api_key(
            "openai_compat",
            "",
            base_url="https://nano-gpt.com/api/v1",
            transport=httpx.MockTransport(handler),
        )
    )
    assert res_remote["valid"] is False
    assert res_remote["status"] == "invalid"
    assert called == 0

    # JobManager._build_ai_config enforces the same rule.
    store = CredentialStore(environ={}, keyring_backend=None)
    jm = JobManager(credential_store=store, keepalive_interval=0.05)
    try:
        local_cfg = jm._build_ai_config("openai_compat", "qwen2.5", "http://127.0.0.1:1234/v1")
        assert local_cfg.provider == "openai_compat"
        assert local_cfg.api_key is None

        ollama_cfg = jm._build_ai_config("ollama", "qwen3:8b", None)
        assert ollama_cfg.provider == "ollama"

        with pytest.raises(ValueError, match="Missing API key"):
            jm._build_ai_config("openai_compat", "gpt-6-luna", None)

        with pytest.raises(ValueError, match="Missing API key"):
            jm._build_ai_config("openai_compat", "gpt-6-luna", "https://api.openai.com/v1")

        with pytest.raises(ValueError, match="Missing API key"):
            jm._build_ai_config("openai_compat", "deepseek-v3", "https://nano-gpt.com/api/v1")
    finally:
        asyncio.run(jm.shutdown())

    # CLI must also enforce provider_requires_api_key for remote openai_compat & cloud base URLs.
    import lokarpg.cli as cli_mod

    cli_source = Path(cli_mod.__file__).read_text(encoding="utf-8")
    assert "provider_requires_api_key" in cli_source


def test_h10_cli_rejects_missing_key_for_remote_openai_compat_and_cloud_with_base_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import lokarpg.cli as cli_mod
    from lokarpg.web.security import CredentialStore

    game_dir = tmp_path / "game"
    data_dir = game_dir / "www" / "data"
    data_dir.mkdir(parents=True)
    (data_dir / "System.json").write_text(
        json.dumps({"gameTitle": "TestGame", "locale": "ja_JP"}),
        encoding="utf-8",
    )
    (data_dir / "Actors.json").write_text(
        json.dumps([None, {"id": 1, "name": "勇者", "nickname": "", "profile": ""}]),
        encoding="utf-8",
    )

    for env_key in (
        "OPENAI_API_KEY",
        "DEEPSEEK_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "GROQ_API_KEY",
        "OPENROUTER_API_KEY",
        "MISTRAL_API_KEY",
    ):
        monkeypatch.delenv(env_key, raising=False)
    monkeypatch.setattr(cli_mod, "_resolve_api_keys", lambda _p, **_kw: ())
    monkeypatch.setattr(CredentialStore, "get_keys", lambda self, _p: ())

    import lokarpg.translators.ai_translator as ai_tr_mod

    def _boom_translator(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("Translator should not be constructed when API key is missing")

    monkeypatch.setattr(ai_tr_mod, "AITranslator", _boom_translator)

    # Remote openai_compat without key -> fails fast with missing API key error.
    rc_remote = cli_mod.main(
        [
            "translate",
            str(game_dir),
            "--mode",
            "ai",
            "--provider",
            "openai_compat",
            "--base-url",
            "https://api.openai.com/v1",
            "--db",
            str(tmp_path / "remote.db"),
            "--yes",
        ]
    )
    out_remote = capsys.readouterr()
    assert rc_remote != 0
    assert "Kunci API belum terpasang" in (out_remote.out + out_remote.err)

    # Cloud provider with --base-url without key -> fails fast with missing API key error.
    rc_cloud = cli_mod.main(
        [
            "translate",
            str(game_dir),
            "--mode",
            "ai",
            "--provider",
            "deepseek",
            "--base-url",
            "https://api.deepseek.com/v1",
            "--db",
            str(tmp_path / "cloud.db"),
            "--yes",
        ]
    )
    out_cloud = capsys.readouterr()
    assert rc_cloud != 0
    assert "Kunci API belum terpasang" in (out_cloud.out + out_cloud.err)


@pytest.mark.anyio
async def test_h11_handle_bad_request_separates_validation_from_internal_value_error(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from lokarpg.web.job_manager import JobManager
    from lokarpg.web.security import CredentialStore
    from lokarpg.web.server import create_app

    store = CredentialStore(environ={}, keyring_backend=None)
    jm = JobManager(credential_store=store, keepalive_interval=0.05)
    try:

        async def _raise_internal_bug(_scan_id: str) -> Any:
            raise ValueError("unexpected internal bug sk-secret-leak-999999")

        monkeypatch.setattr(jm, "get_scan_summary", _raise_internal_bug)

        app = create_app(
            port=18470,
            session_token="b2b-tok",
            job_manager=jm,
            credential_store=store,
        )
        headers = {"X-Local-Token": "b2b-tok"}

        with caplog.at_level(logging.WARNING, logger="lokarpg.web.server"):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://127.0.0.1:18470",
            ) as client:
                # 1. Unexpected internal bare ValueError -> HTTP 500, no secret/trace leak.
                r_internal = await client.get("/api/scans/scan-bug", headers=headers)
                assert r_internal.status_code == 500
                assert "sk-secret-leak-999999" not in r_internal.text
                assert "Traceback" not in r_internal.text
                assert "internal" in r_internal.json()["detail"].lower()

                # 2. Intentional input validation (e.g. traversal path) -> HTTP 400.
                r_bad = await client.post(
                    "/api/scan",
                    headers=headers,
                    json={"project_path": "D:/game/../secret"},
                )
                assert r_bad.status_code == 400
                assert "Traceback" not in r_bad.text
                assert r_bad.json()["detail"]

        assert "sk-secret-leak-999999" not in caplog.text
    finally:
        await jm.shutdown()


def _run_node_probe_b2b(
    node_bin: str,
    app_js_path: Path,
    catalog_payload: dict[str, Any],
) -> None:
    catalog_json = json.dumps(catalog_payload)
    probe_js = f"""
const fs = require("fs");
const assert = require("assert");
const code = fs.readFileSync(process.argv[2], "utf8");

function makeClassList() {{
  const set = new Set();
  return {{
    add: (...c) => c.forEach((x) => set.add(x)),
    remove: (...c) => c.forEach((x) => set.delete(x)),
    toggle: (c, f) => {{
      if (f === undefined) {{
        return set.has(c) ? set.delete(c) : set.add(c);
      }}
      return f ? set.add(c) : set.delete(c);
    }},
    contains: (c) => set.has(c),
  }};
}}
function makeEl(id = "", extra = {{}}) {{
  const listeners = {{}};
  const el = {{
    id, tagName: extra.tagName || "DIV", value: "", textContent: "",
    disabled: false, open: false, checked: false,
    className: "", classList: makeClassList(), dataset: {{}},
    children: [], options: [], files: [], parentElement: null,
    appendChild(c) {{
      c.parentElement = this;
      this.children.push(c);
      if (this.tagName === "SELECT" && c.tagName === "OPTION") this.options.push(c);
      return c;
    }},
    append(...cs) {{ cs.forEach((c) => this.appendChild(c)); }},
    replaceChildren(...cs) {{
      this.children = [];
      if (this.tagName === "SELECT") this.options = [];
      cs.forEach((c) => this.appendChild(c));
    }},
    insertBefore(n) {{ return this.appendChild(n); }},
    addEventListener(ev, fn) {{ (listeners[ev] = listeners[ev] || []).push(fn); }},
    async dispatchEvent(ev) {{
      const list = listeners[ev.type] || [];
      for (const fn of list) await fn(ev);
    }},
    async click() {{ return this.dispatchEvent({{ type: "click", target: this }}); }},
    focus() {{}}, setAttribute() {{}}, removeAttribute() {{}},
    querySelector: () => null, querySelectorAll: () => [],
    closest: () => null, getBoundingClientRect: () => ({{ top: 10 }}),
    ...extra,
  }};
  return el;
}}

const ids = {{}};
const allIds = [
  "step-1", "step-2", "step-3", "step-4", "step-1-fieldset", "step-2-fieldset",
  "global-alert", "global-alert-text", "btn-close-alert", "btn-pick-folder", "btn-scan-path",
  "btn-scan-path-label", "input-project-path", "btn-scan-zip", "input-zip-file",
  "btn-cancel-scan", "scan-status-banner", "scan-status-text", "scan-elapsed",
  "btn-change-folder", "scan-game-title", "scan-engine-badge", "scan-layout-kind",
  "scan-data-dir", "stat-total-units", "stat-dialogues", "stat-choices", "stat-scrolls",
  "stat-displaynames", "stat-protected", "scan-compact-total", "scan-compact-breakdown",
  "scan-details-summary", "scan-details-disclosure", "scan-engine-notes", "scan-plugins-list",
  "tab-mode-free", "tab-mode-hybrid", "tab-mode-ai",
  "panel-mode-free", "panel-mode-ai", "hybrid-routing-note",
  "ai-provider", "ai-model-preset", "ai-model", "ai-model-hint", "ai-provider-notice",
  "gemini-billing-tier-group", "base-url-group", "ai-base-url", "base-url-presets",
  "btn-refresh-models", "credential-panel", "cred-status-badge", "ai-api-key",
  "btn-save-cred", "btn-test-cred", "cred-test-badge", "btn-delete-cred",
  "btn-add-pool-key", "cred-keys-list", "cred-pool-drawer", "btn-toggle-pool-keys",
  "ollama-status-card", "ollama-status-badge", "btn-ollama-recheck",
  "ollama-status-message", "ollama-setup-guide", "ollama-download-row",
  "link-ollama-download", "ollama-pull-row", "ollama-pull-cmd",
  "btn-copy-ollama-pull", "ollama-copy-feedback",
  "ai-cost-range", "ai-cost-tokens", "ai-cost-rpd", "ai-cost-note",
  "advanced-settings-disclosure", "ai-params-disclosure",
  "ai-temperature", "ai-extra-params", "ai-extra-params-error",
  "fallback-chain-disclosure", "fallback-provider-select", "fallback-model-preset",
  "fallback-model-input", "btn-add-fallback", "fallback-chain-list",
  "profiler-disclosure", "btn-run-profiler", "profile-yaml",
  "btn-start-free", "btn-start-free-label", "btn-start-ai", "btn-start-ai-label",
  "live-stage-title", "live-stage-desc", "job-progress", "live-progress-pct",
  "live-status-label", "live-phase-detail", "live-current-file", "live-completed",
  "live-translated", "live-cache-hits", "live-retries", "live-quarantined",
  "live-skipped", "live-duration-strip", "live-elapsed", "live-speed", "live-eta",
  "live-telemetry-disclosure", "live-telemetry-summary", "live-timeline-list",
  "live-breakdown-list", "live-events-disclosure", "live-events-summary", "live-events-list",
  "btn-job-pause", "btn-job-resume", "btn-job-cancel", "btn-job-back-settings",
  "resume-switch-panel", "resume-summary-text", "btn-resume-same", "btn-resume-free",
  "resume-switch-disclosure", "resume-mode", "resume-provider", "resume-model-preset",
  "resume-model", "resume-model-hint", "resume-provider-notice",
  "resume-gemini-billing-tier-group", "resume-base-url-group", "resume-base-url",
  "resume-cred-group", "resume-api-key", "btn-resume-save-cred", "btn-resume-switch",
  "btn-import-xlsx", "input-import-xlsx", "status-connection"
];
for (const id of allIds) {{
  const isSel = id.endsWith("-provider") || id.endsWith("-preset") || id === "resume-mode";
  ids[id] = makeEl(id, {{ tagName: isSel ? "SELECT" : "DIV" }});
}}
const parentContainer = makeEl("parent-wrap");
parentContainer.appendChild(ids["ai-model-preset"]);
ids["step-2-fieldset"].appendChild(ids["base-url-presets"]);
ids["step-2-fieldset"].appendChild(ids["btn-refresh-models"]);
ids["step-2-fieldset"].appendChild(ids["ai-temperature"]);
ids["step-2-fieldset"].appendChild(ids["ai-extra-params"]);
ids["ai-temperature"].value = "0.2";
ids["ai-provider"].value = "gemini";

const docListeners = {{}};
const catalogData = {catalog_json};
const ollamaUrls = [];
const modelReqBodies = [];
let resolveDelayedModels = null;

global.window = {{
  __LOCAL_TOKEN__: "tok",
  sessionStorage: {{ getItem: () => null, setItem: () => {{}}, removeItem: () => {{}} }},
  setTimeout: () => 1,
  clearTimeout: () => {{}},
  setInterval: () => 1,
  clearInterval: () => {{}},
  matchMedia: () => ({{ matches: false }}),
}};
global.document = {{
  getElementById: (id) => ids[id] || null,
  querySelectorAll: () => [],
  querySelector: () => null,
  createElement: (tag) => makeEl("", {{ tagName: tag.toUpperCase() }}),
  addEventListener: (ev, fn) => {{ (docListeners[ev] = docListeners[ev] || []).push(fn); }},
  body: {{ appendChild: () => {{}} }},
  visibilityState: "visible",
}};
global.navigator = {{ clipboard: {{ writeText: async () => {{}} }} }};
global.BroadcastChannel = undefined;

global.fetch = async (url, opts) => {{
  if (url === "/api/providers") {{
    return {{ ok: true, status: 200, json: async () => catalogData }};
  }}
  if (url.startsWith("/api/ollama/status")) {{
    ollamaUrls.push(url);
    return {{
      ok: true,
      status: 200,
      json: async () => ({{
        reachable: true,
        base_url: "http://127.0.0.1:11434",
        models: ["qwen3:8b"],
        message: "ok",
      }}),
    }};
  }}
  if (url === "/api/providers/models") {{
    modelReqBodies.push(JSON.parse(opts.body));
    if (modelReqBodies.length === 2) {{
      return await new Promise((resolve) => {{
        resolveDelayedModels = () => resolve({{
          ok: true,
          status: 200,
          json: async () => ({{ ok: true, models: ["stale-model"], detail: "ok" }}),
        }});
      }});
    }}
    return {{
      ok: true,
      status: 200,
      json: async () => ({{
        ok: true,
        models: ["llama-3.2-3b", "qwen2.5-14b"],
        detail: "Ditemukan 2 model chat.",
      }}),
    }};
  }}
  return {{ ok: true, status: 200, json: async () => ({{}}) }};
}};

eval(code);

(async () => {{
  for (const fn of (docListeners.DOMContentLoaded || [])) await fn();
  await new Promise((r) => setTimeout(r, 20));

  // 1. Switch to openai_compat and click LM Studio chip.
  ids["ai-provider"].value = "openai_compat";
  await ids["ai-provider"].dispatchEvent({{ type: "change" }});
  const lmChip = ids["base-url-presets"].children.find((c) => c.textContent === "LM Studio");
  assert(lmChip);
  await lmChip.click();
  assert.strictEqual(ids["ai-base-url"].value, "http://localhost:1234/v1");

  // 2. Refresh models -> auto-selects first fetched model instead of getting stuck on gpt-6-luna.
  await ids["btn-refresh-models"].click();
  await new Promise((r) => setTimeout(r, 20));
  assert.strictEqual(modelReqBodies[0].base_url, "http://localhost:1234/v1");
  assert.strictEqual(ids["ai-model-preset"].value, "llama-3.2-3b");
  assert.strictEqual(ids["ai-model"].value, "llama-3.2-3b");

  // 3. Switch to ollama -> #ai-base-url MUST NOT leak LM Studio URL to /api/ollama/status!
  ids["ai-provider"].value = "ollama";
  await ids["ai-provider"].dispatchEvent({{ type: "change" }});
  await new Promise((r) => setTimeout(r, 20));
  assert.strictEqual(ids["ai-base-url"].value, "");
  assert.strictEqual(ollamaUrls[ollamaUrls.length - 1], "/api/ollama/status");

  // 4. Set custom Ollama URL, switch to gemini, then back to openai_compat and ollama -> isolated!
  ids["ai-base-url"].value = "http://127.0.0.1:11435";
  await ids["ai-base-url"].dispatchEvent({{ type: "change" }});
  await new Promise((r) => setTimeout(r, 20));
  assert(ollamaUrls[ollamaUrls.length - 1].includes("11435"));

  ids["ai-provider"].value = "gemini";
  await ids["ai-provider"].dispatchEvent({{ type: "change" }});
  assert.strictEqual(ids["ai-base-url"].value, "");

  ids["ai-provider"].value = "openai_compat";
  await ids["ai-provider"].dispatchEvent({{ type: "change" }});
  assert.strictEqual(ids["ai-base-url"].value, "http://localhost:1234/v1");

  ids["ai-provider"].value = "ollama";
  await ids["ai-provider"].dispatchEvent({{ type: "change" }});
  assert.strictEqual(ids["ai-base-url"].value, "http://127.0.0.1:11435");

  // 5. In-flight Refresh Model after switching away must NOT overwrite active dropdown.
  ids["ai-provider"].value = "openai_compat";
  await ids["ai-provider"].dispatchEvent({{ type: "change" }});
  const pendingClick = ids["btn-refresh-models"].click();
  await new Promise((r) => setTimeout(r, 10));
  ids["ai-provider"].value = "gemini";
  await ids["ai-provider"].dispatchEvent({{ type: "change" }});
  if (resolveDelayedModels) resolveDelayedModels();
  await pendingClick;
  await new Promise((r) => setTimeout(r, 20));
  const gemOpts = ids["ai-model-preset"].options.map((o) => o.value);
  assert(!gemOpts.includes("stale-model"));

  process.exit(0);
}})().catch((err) => {{
  console.error(err);
  process.exit(1);
}});
"""
    with tempfile.TemporaryDirectory() as probe_dir:
        probe_path = Path(probe_dir) / "probe_b2b.js"
        probe_path.write_text(probe_js, encoding="utf-8")
        proc = subprocess.run(
            [node_bin, str(probe_path), str(app_js_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=False,
        )
    assert proc.returncode == 0, (
        f"Node probe B2b failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )


@pytest.mark.node
@pytest.mark.anyio
async def test_h11_web_ui_base_url_isolation_and_refresh_models() -> None:
    from lokarpg.web.server import create_app

    repo_root = Path(__file__).resolve().parent.parent
    app = create_app(port=18470, session_token="ui-b2b-tok")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:18470",
    ) as client:
        catalog_payload = (
            await client.get("/api/providers", headers={"X-Local-Token": "ui-b2b-tok"})
        ).json()

    node_bin = shutil.which("node")
    assert node_bin is not None
    _run_node_probe_b2b(
        node_bin,
        repo_root / "src/lokarpg/web/static/app.js",
        catalog_payload,
    )
