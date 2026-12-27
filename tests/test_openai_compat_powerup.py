from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from lokarpg.translators.ai_client import (
    PROVIDER_METADATA,
    AIClient,
    AIProviderConfig,
    fetch_openai_compat_models,
    get_provider_catalog_payload,
    merge_extra_params,
)
from lokarpg.translators.ai_client import test_provider_api_key as probe_provider_api_key
from lokarpg.translators.base import TranslationBackendError


def test_openai_compat_base_url_presets_in_metadata_and_catalog() -> None:
    presets = PROVIDER_METADATA["openai_compat"].get("base_url_presets")
    assert isinstance(presets, (list, tuple))
    by_label = {entry["label"]: entry["url"] for entry in presets}
    assert by_label == {
        "OpenAI": "https://api.openai.com/v1",
        "OpenRouter": "https://openrouter.ai/api/v1",
        "NanoGPT": "https://nano-gpt.com/api/v1",
        "LM Studio": "http://localhost:1234/v1",
        "llama-server": "http://localhost:8080/v1",
        "KoboldCpp": "http://localhost:5001/v1",
    }

    catalog = get_provider_catalog_payload()
    cat_presets = catalog["providers"]["openai_compat"].get("base_url_presets")
    assert isinstance(cat_presets, list)
    assert [(p["label"], p["url"]) for p in cat_presets] == [
        (p["label"], p["url"]) for p in presets
    ]


def test_test_provider_api_key_allows_empty_key_only_for_non_openai_compat_urls() -> None:
    seen_auth_headers: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth_headers.append(request.headers.get("authorization"))
        return httpx.Response(200, json={"data": [{"id": "local-llama"}]})

    transport = httpx.MockTransport(handler)

    async def exercise() -> None:
        # Localhost without API key succeeds and omits Authorization header.
        res_local = await probe_provider_api_key(
            "openai_compat",
            "",
            base_url="http://localhost:1234/v1",
            transport=transport,
        )
        assert res_local["valid"] is True
        assert res_local["status"] == "valid"
        assert seen_auth_headers[-1] is None

        # Default/empty base_url or api.openai.com without API key must remain invalid.
        calls_before = len(seen_auth_headers)
        res_empty_base = await probe_provider_api_key(
            "openai_compat",
            "",
            base_url=None,
            transport=transport,
        )
        assert res_empty_base["valid"] is False
        assert res_empty_base["status"] == "invalid"

        res_openai = await probe_provider_api_key(
            "openai_compat",
            "",
            base_url="https://api.openai.com/v1",
            transport=transport,
        )
        assert res_openai["valid"] is False
        assert res_openai["status"] == "invalid"
        assert len(seen_auth_headers) == calls_before

    asyncio.run(exercise())


def test_fetch_openai_compat_models_normalization_filtering_and_security() -> None:
    seen_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        url_str = str(request.url)
        if url_str == "http://localhost:1234/v1/models":
            return httpx.Response(404, json={"error": "not found"})
        if url_str == "http://localhost:1234/models":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "qwen2.5-7b-instruct"},
                        {"id": "text-embedding-nomic"},
                        {"id": "whisper-large-v3"},
                        {"id": "kokoro-tts"},
                        {"id": "orpheus-3b"},
                        {"id": "dall-e-3"},
                        {"id": "gpt-image-1"},
                        {"id": "imagen-3"},
                        {"id": "flux-schnell"},
                        {"id": "omni-moderation"},
                        {"id": "llama-prompt-guard-2"},
                        {"id": "safeguard-1"},
                        {"id": "unavailable-model", "available": False},
                        {"id": "gemma-3-12b", "available": True},
                    ]
                },
            )
        if url_str == "https://nano-gpt.com/api/v1/models":
            assert request.headers.get("authorization") == "Bearer sk-nano-123"
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "deepseek-v3", "available": True},
                        {"id": "offline-model", "available": False},
                        {"id": "BAAI/bge-large-embed"},
                    ]
                },
            )
        if url_str == "http://127.0.0.1:9999/v1/models":
            return httpx.Response(302, headers={"Location": "http://169.254.169.254/"})
        return httpx.Response(500, text="server error")

    transport = httpx.MockTransport(handler)

    async def exercise() -> None:
        # Empty path triggers /v1/models then 404 fallback to /models; no Authorization header.
        res_local = await fetch_openai_compat_models(
            "http://localhost:1234", None, transport=transport
        )
        assert res_local["ok"] is True
        assert res_local["models"] == ["gemma-3-12b", "qwen2.5-7b-instruct"]
        assert seen_requests[0].headers.get("authorization") is None

        # Strips /chat/completions and includes Bearer token + filters available=False.
        res_nano = await fetch_openai_compat_models(
            "https://nano-gpt.com/api/v1/chat/completions",
            "sk-nano-123",
            transport=transport,
        )
        assert res_nano["ok"] is True
        assert res_nano["models"] == ["deepseek-v3"]

        # Rejects SSRF and redirect without leaking secrets.
        res_ssrf = await fetch_openai_compat_models(
            "http://169.254.169.254/latest/meta-data",
            "sk-secret-abc",
            transport=transport,
        )
        assert res_ssrf["ok"] is False
        assert "sk-secret-abc" not in res_ssrf["detail"]

        res_redir = await fetch_openai_compat_models(
            "http://127.0.0.1:9999/v1",
            "sk-secret-abc",
            transport=transport,
        )
        assert res_redir["ok"] is False
        assert "sk-secret-abc" not in res_redir["detail"]

    asyncio.run(exercise())


def test_extra_params_validation_and_safe_merge() -> None:
    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="qwen2.5-7b",
        extra_params={"top_p": 0.9, "chat_template_kwargs": {"enable_thinking": False}},
    )
    assert cfg.extra_params["top_p"] == 0.9

    # Non-dict rejected.
    with pytest.raises(ValidationError):
        AIProviderConfig(provider="openai_compat", model_id="m", extra_params=["bad"])  # type: ignore[arg-type]

    # > 32 keys rejected.
    with pytest.raises(ValidationError):
        AIProviderConfig(
            provider="openai_compat",
            model_id="m",
            extra_params={f"k{i}": i for i in range(33)},
        )

    # > 4 nesting depth rejected.
    with pytest.raises(ValidationError):
        AIProviderConfig(
            provider="openai_compat",
            model_id="m",
            extra_params={"a": {"b": {"c": {"d": {"e": 1}}}}},
        )

    # > 8192 bytes rejected.
    with pytest.raises(ValidationError):
        AIProviderConfig(
            provider="openai_compat",
            model_id="m",
            extra_params={"big": "x" * 8200},
        )

    core = {
        "model": "qwen2.5-7b",
        "messages": [{"role": "user", "content": "hi"}],
        "temperature": 0.2,
    }
    dirty_extra = {
        "model": "evil-model",
        "messages": [],
        "stream": True,
        "contents": [],
        "options": {},
        "response_format": {"type": "text"},
        "top_p": 0.85,
        "temperature": 0.9,
    }
    merged_schema = merge_extra_params(core, dirty_extra, has_json_schema=True)
    assert merged_schema["model"] == "qwen2.5-7b"
    assert merged_schema["messages"] == core["messages"]
    assert merged_schema["temperature"] == 0.9
    assert "stream" not in merged_schema
    assert "contents" not in merged_schema
    assert "options" not in merged_schema
    assert "response_format" not in merged_schema
    assert merged_schema["top_p"] == 0.85

    merged_no_schema = merge_extra_params(core, dirty_extra, has_json_schema=False)
    assert merged_no_schema["response_format"] == {"type": "text"}


def test_ai_client_sends_extra_params_redacts_safe_config_and_formats_400() -> None:
    captured_bodies: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_bodies.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            400,
            json={
                "error": {
                    "message": "Unsupported value for top_k with sk-leak-check-999",
                    "param": "top_k",
                    "type": "invalid_request_error",
                }
            },
        )

    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="custom-model",
        api_key=SecretStr("sk-leak-check-999"),
        base_url="http://localhost:1234/v1",
        temperature=0.5,
        extra_params={
            "top_p": 0.9,
            "top_k": 40,
            "stream": True,
            "custom_secret": "should-not-persist",
        },
    )
    safe = cfg.to_safe_config()
    assert safe["extra_params"]["top_p"] == 0.9
    assert "custom_secret" not in safe["extra_params"]
    assert "sk-leak-check-999" not in json.dumps(safe)

    async def exercise() -> None:
        async with AIClient(cfg, transport=httpx.MockTransport(handler), max_retries=0) as client:
            with pytest.raises(TranslationBackendError) as exc_info:
                await client.complete(system_prompt="sys", user_prompt="hello", stage="translator")
            msg = str(exc_info.value)
            assert "HTTP 400" in msg
            assert "sk-leak-check-999" not in msg
            assert "Unsupported value" not in msg

    asyncio.run(exercise())
    assert captured_bodies[0]["model"] == "custom-model"
    assert captured_bodies[0]["temperature"] == 0.5
    assert captured_bodies[0]["top_p"] == 0.9
    assert "stream" not in captured_bodies[0]


def _copy_sample_mv(dst_root: object) -> object:
    from pathlib import Path

    fixture_root = Path(__file__).resolve().parent / "fixtures" / "sample_mv_game"
    dst = Path(str(dst_root))
    src_data = fixture_root / "www" / "data"
    dst_www = dst / "www"
    (dst_www / "data").mkdir(parents=True)
    (dst_www / "js" / "plugins").mkdir(parents=True)
    (dst_www / "fonts").mkdir(parents=True)
    for src_file in src_data.glob("*.json"):
        (dst_www / "data" / src_file.name).write_bytes(src_file.read_bytes())
    return dst


@pytest.mark.anyio
async def test_web_api_providers_models_and_local_credentials_test() -> None:
    from lokarpg.web.job_manager import JobManager
    from lokarpg.web.security import CredentialStore
    from lokarpg.web.server import create_app

    seen_auth: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get("authorization"))
        if request.url.host == "127.0.0.1":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "llama-3.2-3b"},
                        {"id": "text-embedding-ada-002"},
                    ]
                },
            )
        if request.url.host == "api.openai.com":
            return httpx.Response(401, json={"error": {"message": "Unauthorized"}})
        return httpx.Response(404)

    store = CredentialStore(environ={})
    jm = JobManager(credential_store=store, transport=httpx.MockTransport(handler))
    app = create_app(
        port=18470,
        session_token="test-tok-1a",
        credential_store=store,
        job_manager=jm,
        transport=httpx.MockTransport(handler),
    )
    headers = {"X-Local-Token": "test-tok-1a", "Origin": "http://127.0.0.1:18470"}

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        ) as client,
    ):
        # Missing X-Local-Token on /api/providers/models must be rejected.
        unauth = await client.post(
            "/api/providers/models",
            json={"provider": "openai_compat", "base_url": "http://127.0.0.1:1234/v1"},
        )
        assert unauth.status_code == 403

        # Local openai_compat models discovery succeeds without API key.
        resp_models = await client.post(
            "/api/providers/models",
            headers=headers,
            json={"provider": "openai_compat", "base_url": "http://127.0.0.1:1234/v1"},
        )
        assert resp_models.status_code == 200
        mdata = resp_models.json()
        assert mdata["ok"] is True
        assert mdata["models"] == ["llama-3.2-3b"]
        assert seen_auth[-1] is None

        # Credentials test on local openai_compat succeeds without API key.
        cred_local = await client.post(
            "/api/credentials/test",
            headers=headers,
            json={"provider": "openai_compat", "base_url": "http://127.0.0.1:1234/v1"},
        )
        assert cred_local.status_code == 200
        assert cred_local.json()["valid"] is True

        # Credentials test on api.openai.com without API key is rejected as invalid.
        cred_openai = await client.post(
            "/api/credentials/test",
            headers=headers,
            json={"provider": "openai_compat", "base_url": "https://api.openai.com/v1"},
        )
        assert cred_openai.status_code == 200
        assert cred_openai.json()["valid"] is False
        assert cred_openai.json()["status"] == "invalid"


@pytest.mark.anyio
async def test_web_job_manager_persists_temperature_and_extra_params_across_resume(
    tmp_path: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pathlib import Path

    from lokarpg.translators.ai_client import DEFAULT_RATE_LIMITS_BY_PROVIDER
    from lokarpg.web.job_manager import JobManager
    from lokarpg.web.security import CredentialStore
    from lokarpg.web.server import create_app

    monkeypatch.setitem(DEFAULT_RATE_LIMITS_BY_PROVIDER, "openai_compat", (60000, None))
    game_root = _copy_sample_mv(Path(str(tmp_path)) / "game")
    seen_bodies: list[dict[str, object]] = []
    call_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        body = json.loads(request.content.decode("utf-8"))
        seen_bodies.append(body)
        if call_count == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "content": json.dumps(
                                    {
                                        "genre_and_tone": "Fantasi",
                                        "pronoun_entries": [],
                                        "glossary_entries": [],
                                    }
                                )
                            },
                        }
                    ]
                },
            )
        if call_count == 2:
            return httpx.Response(401, json={"error": {"message": "Paused for auth"}})
        user_msg = body["messages"][-1]["content"]
        items_block = user_msg.split("TARGET ITEMS TO TRANSLATE:\n", 1)[-1]
        rows = [
            json.loads(line) for line in items_block.splitlines() if line.strip().startswith("{")
        ]
        lines = "\n".join(json.dumps({"id": r["id"], "text": f"Teks {r['id']}"}) for r in rows)
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": lines}}]},
        )

    store = CredentialStore(environ={})
    jm = JobManager(credential_store=store, transport=httpx.MockTransport(handler))
    app = create_app(
        port=18470,
        session_token="job-tok-1a",
        credential_store=store,
        job_manager=jm,
        transport=httpx.MockTransport(handler),
    )
    headers = {"X-Local-Token": "job-tok-1a", "Origin": "http://127.0.0.1:18470"}

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        ) as client,
    ):
        scan_resp = await client.post(
            "/api/scan",
            headers=headers,
            json={"project_path": str(game_root), "provider": "openai_compat"},
        )
        scan_id = scan_resp.json()["scan_id"]

        start_resp = await client.post(
            "/api/jobs",
            headers=headers,
            json={
                "scan_id": scan_id,
                "mode": "ai",
                "provider": "openai_compat",
                "model": "qwen2.5-7b",
                "base_url": "http://127.0.0.1:1234/v1",
                "temperature": 0.65,
                "extra_params": {"top_p": 0.88, "stream": True},
                "auto_repair": False,
            },
        )
        assert start_resp.status_code == 200
        job_id = start_resp.json()["job_id"]
        job = jm._get_job(job_id)

        # Wait until job pauses on 401.
        for _ in range(100):
            if job.snapshot.status == "paused":
                break
            await asyncio.sleep(0.02)
        assert job.snapshot.status == "paused"
        assert job.temperature == pytest.approx(0.65)
        assert job.extra_params == {"top_p": 0.88, "stream": True}

        # Resume without overriding temperature/extra_params: must preserve both!
        res_resp = await client.post(
            f"/api/jobs/{job_id}/resume",
            headers=headers,
            json={"mode": "ai"},
        )
        assert res_resp.status_code == 200
        assert job.pending_resume_config is not None
        assert job.pending_resume_config["temperature"] == pytest.approx(0.65)
        assert job.pending_resume_config["extra_params"] == {"top_p": 0.88, "stream": True}

        assert job.task is not None
        await asyncio.wait_for(job.task, timeout=10.0)
        assert job.snapshot.status == "completed"

    # Last translation request must carry temperature 0.65 and top_p 0.88, with stream stripped.
    assert seen_bodies[-1]["temperature"] == pytest.approx(0.65)
    assert seen_bodies[-1]["top_p"] == pytest.approx(0.88)
    assert "stream" not in seen_bodies[-1]


def test_cli_temperature_extra_params_and_resume_inheritance(
    tmp_path: object,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from pathlib import Path

    from lokarpg.cli import build_parser
    from lokarpg.cli import main as cli_main
    from lokarpg.core.cache import TranslationCache
    from lokarpg.translators.ai_client import DEFAULT_RATE_LIMITS_BY_PROVIDER

    monkeypatch.setitem(DEFAULT_RATE_LIMITS_BY_PROVIDER, "openai_compat", (60000, None))

    parser = build_parser()
    ns = parser.parse_args(
        [
            "translate",
            "dummy_dir",
            "--mode",
            "ai",
            "--provider",
            "openai_compat",
            "--base-url",
            "http://127.0.0.1:1234/v1",
            "--temperature",
            "0.45",
            "--extra-params",
            '{"top_p": 0.9, "repetition_penalty": 1.05}',
        ]
    )
    assert ns.temperature == pytest.approx(0.45)
    assert ns.extra_params == '{"top_p": 0.9, "repetition_penalty": 1.05}'

    game_root = _copy_sample_mv(Path(str(tmp_path)) / "cli_game")
    db_path = Path(str(tmp_path)) / "cli.db"

    # Malformed --extra-params JSON returns exit code 1 cleanly.
    rc_bad = cli_main(
        [
            "translate",
            str(game_root),
            "--mode",
            "ai",
            "--provider",
            "openai_compat",
            "--base-url",
            "http://127.0.0.1:1234/v1",
            "--extra-params",
            "[1, 2, 3]",
            "--db",
            str(db_path),
        ]
    )
    assert rc_bad == 1
    _ = capsys.readouterr()

    seen_bodies: list[dict[str, object]] = []
    phase = {"pause": True}

    def cli_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_bodies.append(body)
        if len(seen_bodies) == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "content": json.dumps(
                                    {
                                        "genre_and_tone": "Fantasi",
                                        "pronoun_entries": [],
                                        "glossary_entries": [],
                                    }
                                )
                            },
                        }
                    ]
                },
            )
        if phase["pause"]:
            return httpx.Response(401, json={"error": {"message": "Auth pause"}})
        user_msg = body["messages"][-1]["content"]
        items_block = user_msg.split("TARGET ITEMS TO TRANSLATE:\n", 1)[-1]
        rows = [
            json.loads(line) for line in items_block.splitlines() if line.strip().startswith("{")
        ]
        lines = "\n".join(json.dumps({"id": r["id"], "text": f"ID {r['id']}"}) for r in rows)
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": lines}}]},
        )

    rc_pause = cli_main(
        [
            "translate",
            str(game_root),
            "--mode",
            "ai",
            "--provider",
            "openai_compat",
            "--base-url",
            "http://127.0.0.1:1234/v1",
            "--temperature",
            "0.75",
            "--extra-params",
            '{"top_p": 0.92}',
            "--db",
            str(db_path),
        ],
        transport=httpx.MockTransport(cli_handler),
    )
    assert rc_pause == 1

    with TranslationCache(db_path) as cache:
        paused_job = cache.get_latest_job_for_project(game_root)
        assert paused_job is not None
        job_id = paused_job.job_id

    phase["pause"] = False
    rc_resume = cli_main(
        [
            "translate",
            str(game_root),
            "--resume",
            job_id,
            "--db",
            str(db_path),
            "--no-auto-repair",
        ],
        transport=httpx.MockTransport(cli_handler),
    )
    assert rc_resume == 0
    assert seen_bodies[-1]["temperature"] == pytest.approx(0.75)
    assert seen_bodies[-1]["top_p"] == pytest.approx(0.92)


def _run_node_probe_1a(
    node_bin: str, app_js_path: object, catalog_payload: dict[str, object]
) -> None:
    import subprocess
    import tempfile
    from pathlib import Path

    catalog_json = json.dumps(catalog_payload)
    probe_js = f"""
const fs = require("fs");
const assert = require("assert");
const code = fs.readFileSync(process.argv[2], "utf8");

function makeClassList(initial = []) {{
  const set = new Set(initial);
  return {{
    add: (...c) => c.forEach((x) => set.add(x)),
    remove: (...c) => c.forEach((x) => set.delete(x)),
    toggle: (c, force) => {{
      if (force === undefined) {{
        if (set.has(c)) {{ set.delete(c); return false; }}
        set.add(c); return true;
      }}
      if (force) set.add(c); else set.delete(c);
      return Boolean(force);
    }},
    contains: (c) => set.has(c),
  }};
}}

function makeEl(id, extra = {{}}) {{
  const attrs = {{}};
  const listeners = {{}};
  const children = [];
  const el = {{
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
    dataset: {{}},
    files: [],
    style: {{}},
    parentNode: null,
    classList: makeClassList(extra.hidden ? ["hidden"] : []),
    setAttribute: (k, v) => {{ attrs[k] = String(v); }},
    getAttribute: (k) => attrs[k] ?? null,
    removeAttribute: (k) => {{ delete attrs[k]; }},
    addEventListener: (ev, fn) => {{ (listeners[ev] = listeners[ev] || []).push(fn); }},
    dispatchEvent: async (ev) => {{
      for (const fn of (listeners[ev.type] || [])) await fn(ev);
    }},
    click: async () => {{
      for (const fn of (listeners.click || [])) await fn({{ target: el }});
    }},
    focus: () => {{}},
    select: () => {{}},
    remove: () => {{}},
    insertBefore: (newNode, refNode) => {{
      newNode.parentNode = el;
      const idx = children.indexOf(refNode);
      if (idx >= 0) children.splice(idx, 0, newNode);
      else children.push(newNode);
      return newNode;
    }},
    appendChild: (child) => {{
      child.parentNode = el;
      children.push(child);
      if (el.tagName === "SELECT") el.options.push(child);
      return child;
    }},
    append: (...nodes) => {{
      nodes.forEach((n) => {{
        if (typeof n === "string") {{
          children.push({{ textContent: n, children: [] }});
        }} else {{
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
        if (typeof n === "string") {{
          children.push({{ textContent: n, children: [] }});
        }} else {{
          n.parentNode = el;
          children.push(n);
          if (el.tagName === "SELECT") el.options.push(n);
        }}
      }});
    }},
    querySelector: () => null,
    getBoundingClientRect: () => ({{ top: 10 }}),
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
  "panel-mode-free", "panel-mode-ai",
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

const aiScopeAiBtn = makeEl("scope-ai", {{ tagName: "BUTTON", dataset: {{ aiScope: "ai" }} }});
const aiScopeHybridBtn = makeEl("scope-hybrid", {{
  tagName: "BUTTON",
  dataset: {{ aiScope: "hybrid" }},
}});
const aiScopeButtons = [aiScopeHybridBtn, aiScopeAiBtn];

const docListeners = {{}};
const catalogData = {catalog_json};
let lastStartJobPayload = null;
let refreshModelCalls = 0;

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
  querySelectorAll: (sel) => (sel === "[data-ai-scope]" ? aiScopeButtons : []),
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
  if (url === "/api/scan") {{
    return {{
      ok: true,
      status: 200,
      json: async () => ({{
        scan_id: "scan-1",
        game_title: "Test",
        engine: "mv",
        translatable_units: 10,
      }}),
    }};
  }}
  if (url === "/api/providers/models") {{
    refreshModelCalls += 1;
    const reqBody = JSON.parse(opts.body);
    assert.strictEqual(reqBody.provider, "openai_compat");
    assert.strictEqual(reqBody.base_url, "http://localhost:1234/v1");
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
  if (url === "/api/jobs") {{
    lastStartJobPayload = JSON.parse(opts.body);
    return {{
      ok: true,
      status: 200,
      json: async () => ({{
        job_id: "job-1",
        scan_id: "scan-1",
        mode: "ai",
        provider: "openai_compat",
        model_id: "qwen2.5-14b",
        status: "running",
        total_units: 10,
      }}),
    }};
  }}
  return {{ ok: true, status: 200, json: async () => ({{}}) }};
}};

eval(code);

(async () => {{
  for (const fn of (docListeners.DOMContentLoaded || [])) await fn();
  await new Promise((r) => setTimeout(r, 20));

  ids["input-project-path"].value = "D:/Game";
  await ids["btn-scan-path"].click();
  await new Promise((r) => setTimeout(r, 20));

  await aiScopeAiBtn.click();
  ids["ai-provider"].value = "openai_compat";
  await ids["ai-provider"].dispatchEvent({{ type: "change" }});
  await new Promise((r) => setTimeout(r, 20));

  assert(!ids["base-url-presets"].classList.contains("hidden"));
  assert(!ids["btn-refresh-models"].classList.contains("hidden"));
  assert.strictEqual(ids["base-url-presets"].children.length, 6);
  const lmChip = ids["base-url-presets"].children.find((c) => c.textContent === "LM Studio");
  assert(lmChip);
  await lmChip.click();
  assert.strictEqual(ids["ai-base-url"].value, "http://localhost:1234/v1");

  await ids["btn-refresh-models"].click();
  await new Promise((r) => setTimeout(r, 20));
  assert.strictEqual(refreshModelCalls, 1);
  const optValues = ids["ai-model-preset"].options.map((o) => o.value);
  assert(optValues.includes("qwen2.5-14b"));
  assert(optValues.includes("__custom__"));
  ids["ai-model-preset"].value = "qwen2.5-14b";
  await ids["ai-model-preset"].dispatchEvent({{ type: "change" }});

  ids["ai-extra-params"].value = "[1, 2]";
  await ids["ai-extra-params"].dispatchEvent({{ type: "input" }});
  assert(!ids["ai-extra-params-error"].classList.contains("hidden"));
  await ids["btn-start-ai"].click();
  assert.strictEqual(lastStartJobPayload, null);

  ids["ai-temperature"].value = "0.65";
  ids["ai-extra-params"].value = '{{"top_p": 0.9}}';
  await ids["ai-extra-params"].dispatchEvent({{ type: "input" }});
  assert(ids["ai-extra-params-error"].classList.contains("hidden"));
  await ids["btn-start-ai"].click();
  await new Promise((r) => setTimeout(r, 20));
  assert(lastStartJobPayload);
  assert.strictEqual(lastStartJobPayload.temperature, 0.65);
  assert.deepStrictEqual(lastStartJobPayload.extra_params, {{ top_p: 0.9 }});

  assert.strictEqual(ids["step-2-fieldset"].disabled, true);
  const callsBefore = refreshModelCalls;
  await ids["btn-refresh-models"].click();
  assert.strictEqual(refreshModelCalls, callsBefore);

  process.exit(0);
}})().catch((err) => {{
  console.error(err);
  process.exit(1);
}});
"""
    with tempfile.TemporaryDirectory() as probe_dir:
        probe_path = Path(probe_dir) / "probe_1a.js"
        probe_path.write_text(probe_js, encoding="utf-8")
        proc = subprocess.run(
            [node_bin, str(probe_path), str(Path(str(app_js_path)))],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=False,
        )
    assert proc.returncode == 0, (
        f"Node probe failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )


@pytest.mark.node
@pytest.mark.anyio
async def test_web_ui_openai_compat_controls_and_behavior() -> None:
    import re
    import shutil
    from pathlib import Path

    from lokarpg.web.server import create_app

    repo_root = Path(__file__).resolve().parent.parent
    app = create_app(port=18470, session_token="ui-1a-tok")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:18470",
    ) as client:
        html = (await client.get("/")).text
        js_text = (await client.get("/static/app.js")).text
        css_text = (await client.get("/static/styles.css")).text
        catalog_payload = (
            await client.get("/api/providers", headers={"X-Local-Token": "ui-1a-tok"})
        ).json()

    assert not re.search(r"https?://", js_text, re.IGNORECASE)
    assert not re.search(r"https?://", css_text, re.IGNORECASE)
    assert "innerHTML" not in js_text
    assert ".style." not in js_text
    assert "model-preset-row" in html
    assert ".loka-select-wrap" in css_text
    assert "flex: 1 1 0;" in css_text
    assert "text-overflow: ellipsis;" in css_text
    assert "#btn-refresh-models" in css_text

    fs2_match = re.search(
        r'<fieldset id="step-2-fieldset"[^>]*>(.*?)</fieldset>',
        html,
        re.DOTALL,
    )
    assert fs2_match is not None
    fs2_html = fs2_match.group(1)
    for required_id in (
        "base-url-presets",
        "btn-refresh-models",
        "ai-params-disclosure",
        "ai-temperature",
        "ai-extra-params",
        "ai-extra-params-error",
    ):
        assert f'id="{required_id}"' in fs2_html

    node_bin = shutil.which("node")
    assert node_bin is not None
    _run_node_probe_1a(
        node_bin,
        repo_root / "src/lokarpg/web/static/app.js",
        catalog_payload,
    )
