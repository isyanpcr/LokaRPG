from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from pydantic import SecretStr

from lokarpg.core.models import GameStyleProfile, TranslationItem
from lokarpg.translators.ai_client import (
    PROVIDER_MODEL_PRESETS,
    AIClient,
    AIProviderConfig,
    get_provider_catalog_payload,
)
from lokarpg.translators.ai_translator import AITranslator
from lokarpg.translators.base import TranslationBackendError
from lokarpg.web.job_manager import JobManager
from lokarpg.web.security import CredentialStore
from lokarpg.web.server import create_app

FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures" / "sample_mv_game"


def _instant_clock_and_sleep() -> tuple[list[float], Any, Any]:
    now = [100.0]
    sleeps: list[float] = []

    def clock() -> float:
        return now[0]

    async def sleep_fn(delay: float) -> None:
        sleeps.append(delay)
        now[0] += delay

    return sleeps, clock, sleep_fn


def _auth_headers(token: str) -> dict[str, str]:
    return {"X-Local-Token": token, "Origin": "http://127.0.0.1:18470"}


def _build_synthetic_mv_game(
    dst_root: Path,
    *,
    num_events: int = 3,
    choices_per_event: int = 1,
    dialogues_per_event: int = 2,
) -> Path:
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

    events: list[dict[str, Any] | None] = [None]
    for ev_idx in range(1, num_events + 1):
        cmds: list[dict[str, Any]] = []
        if choices_per_event > 0:
            choices = [f"Inspect marker {ev_idx}-{c}" for c in range(choices_per_event)]
            cmds.append({"code": 102, "indent": 0, "parameters": [choices, 1, 0, 2, 0]})
            for c_idx, c_label in enumerate(choices):
                cmds.append({"code": 402, "indent": 0, "parameters": [c_idx, c_label]})
                cmds.append({"code": 0, "indent": 1, "parameters": []})
            cmds.append({"code": 404, "indent": 0, "parameters": []})
        for d_idx in range(dialogues_per_event):
            cmds.append({"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]})
            cmds.append(
                {
                    "code": 401,
                    "indent": 0,
                    "parameters": [
                        f"Traveler reads wooden signpost {ev_idx}-{d_idx} by the village gate."
                    ],
                }
            )
        cmds.append({"code": 0, "indent": 0, "parameters": []})
        events.append({"id": ev_idx, "name": f"EV{ev_idx:03d}", "pages": [{"list": cmds}]})

    map_payload = {
        "displayName": "Quiet Crossroads",
        "width": 17,
        "height": 13,
        "events": events,
    }
    (dst_www / "data" / "Map001.json").write_text(json.dumps(map_payload), encoding="utf-8")
    (dst_www / "data" / "CommonEvents.json").write_text("[null]", encoding="utf-8")
    (dst_www / "data" / "Troops.json").write_text("[null]", encoding="utf-8")
    return dst_root


def test_ollama_preset_notes_and_exact_ids() -> None:
    expected_notes = [
        ("qwen3:8b", "Lokal 8B default (VRAM ~5 GB, RAM >=8 GB, Apache-2.0)"),
        ("sailor2:8b", "Model Asia Tenggara 8B (VRAM ~5 GB, RAM >=8 GB, Apache-2.0)"),
        ("translategemma:4b", "Khusus Stage 2 ringan 4B (VRAM ~3 GB, bukan Stage 1)"),
        ("gemma4:e4b", "Lokal ringan 4B (VRAM ~5 GB, RAM >=8 GB)"),
        ("gemma4:12b", "Opsional 12B (VRAM >=10-12 GB, bisa spill di 8 GB)"),
        ("qwen3:14b", "Opsional 14B (VRAM >=12 GB, RAM >=16 GB)"),
        ("gemma4:26b", "Lokal MoE 26B (~17 GB, RAM >=24 GB)"),
        ("gemma4:31b", "Lokal 31B (~20 GB, RAM >=24 GB)"),
        ("translategemma:12b", "Khusus Stage 2 opsional 12B (~8 GB, bukan Stage 1)"),
    ]
    presets = PROVIDER_MODEL_PRESETS["ollama"]
    assert [(p["id"], p["note"]) for p in presets] == expected_notes

    catalog = get_provider_catalog_payload()
    assert [(p["id"], p["note"]) for p in catalog["providers"]["ollama"]["models"]] == (
        expected_notes
    )


def test_translation_backend_error_fail_fast_default_and_keyword() -> None:
    default_err = TranslationBackendError("generic failure")
    assert default_err.fail_fast is False
    assert default_err.status_code is None
    assert default_err.retryable is False

    fast_err = TranslationBackendError(
        "model missing",
        status_code=404,
        retryable=False,
        fail_fast=True,
    )
    assert fast_err.fail_fast is True
    assert fast_err.status_code == 404
    assert fast_err.retryable is False


@pytest.mark.anyio
async def test_ollama_client_complete_errors_indonesian_and_fail_fast() -> None:
    cfg = AIProviderConfig(
        provider="ollama",
        model_id="gemma4:12b",
        base_url="http://localhost:11434/v1/",
    )

    def connect_err_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused", request=request)

    _, clock, sleep_fn = _instant_clock_and_sleep()
    async with AIClient(
        cfg,
        transport=httpx.MockTransport(connect_err_handler),
        sleep_fn=sleep_fn,
        clock=clock,
    ) as client:
        with pytest.raises(TranslationBackendError) as exc_conn:
            await client.complete(system_prompt="sys", user_prompt="usr", stage="translator")
    assert exc_conn.value.fail_fast is True
    assert exc_conn.value.status_code is None
    assert exc_conn.value.retryable is False
    assert "Ollama belum terpasang atau belum berjalan di http://localhost:11434" in str(
        exc_conn.value
    )
    assert "https://ollama.com/download" in str(exc_conn.value)

    def connect_timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("Timed out connecting to Ollama", request=request)

    async with AIClient(
        cfg,
        transport=httpx.MockTransport(connect_timeout_handler),
        sleep_fn=sleep_fn,
        clock=clock,
    ) as client:
        with pytest.raises(TranslationBackendError) as exc_ct:
            await client.complete(system_prompt="sys", user_prompt="usr", stage="translator")
    assert exc_ct.value.fail_fast is True
    assert exc_ct.value.status_code is None
    assert exc_ct.value.retryable is False
    assert "Ollama tidak merespons (timeout) di http://localhost:11434" in str(exc_ct.value)
    assert "https://ollama.com/download" in str(exc_ct.value)

    def read_timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("Timed out reading Ollama stream", request=request)

    async with AIClient(
        cfg,
        transport=httpx.MockTransport(read_timeout_handler),
        sleep_fn=sleep_fn,
        clock=clock,
        max_retries=1,
    ) as client:
        with pytest.raises(TranslationBackendError) as exc_to:
            await client.complete(system_prompt="sys", user_prompt="usr", stage="translator")
    assert exc_to.value.fail_fast is False
    assert exc_to.value.status_code is None
    assert exc_to.value.retryable is True
    assert "Ollama tidak merespons (timeout) di http://localhost:11434" in str(exc_to.value)
    assert "https://ollama.com/download" in str(exc_to.value)

    def not_found_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            404,
            json={"error": "model 'gemma4:12b' not found, try pulling it first"},
        )

    async with AIClient(
        cfg,
        transport=httpx.MockTransport(not_found_handler),
        sleep_fn=sleep_fn,
        clock=clock,
    ) as client:
        with pytest.raises(TranslationBackendError) as exc_404:
            await client.complete(system_prompt="sys", user_prompt="usr", stage="translator")
    assert exc_404.value.fail_fast is True
    assert exc_404.value.status_code == 404
    assert exc_404.value.retryable is False
    assert (
        "Model 'gemma4:12b' belum diunduh di Ollama lokal. "
        "Jalankan perintah: ollama pull gemma4:12b"
    ) in str(exc_404.value)

    def other_404_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": "route missing"})

    async with AIClient(
        cfg,
        transport=httpx.MockTransport(other_404_handler),
        sleep_fn=sleep_fn,
        clock=clock,
    ) as client:
        with pytest.raises(TranslationBackendError) as exc_other_404:
            await client.complete(system_prompt="sys", user_prompt="usr", stage="translator")
    assert exc_other_404.value.fail_fast is True
    assert exc_other_404.value.status_code == 404
    assert exc_other_404.value.retryable is False

    # Non-Ollama providers keep generic transport error and fail_fast=False.
    secret = "sk-non-ollama-secret-123456"
    cloud_cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-6-luna",
        api_key=SecretStr(secret),
        base_url="https://api.example.invalid/v1",
    )

    def cloud_connect_err(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"Connect error with {secret}", request=request)

    async with AIClient(
        cloud_cfg,
        transport=httpx.MockTransport(cloud_connect_err),
        sleep_fn=sleep_fn,
        clock=clock,
    ) as cloud_client:
        with pytest.raises(TranslationBackendError) as exc_cloud:
            await cloud_client.complete(system_prompt="sys", user_prompt="usr", stage="translator")
    assert exc_cloud.value.fail_fast is False
    assert "AI transport error:" in str(exc_cloud.value)
    assert secret not in str(exc_cloud.value)


@pytest.mark.anyio
async def test_ollama_stage2_translator_fails_fast_without_jsonl_or_quarantine() -> None:
    cfg = AIProviderConfig(provider="ollama", model_id="gemma4:12b", output_format="auto")
    items = [
        TranslationItem(unit_id="u1", source_text="Welcome to the village inn.", bucket="DIALOGUE"),
        TranslationItem(unit_id="u2", source_text="Rest until morning comes.", bucket="DIALOGUE"),
        TranslationItem(unit_id="u3", source_text="Take this lantern with you.", bucket="DIALOGUE"),
    ]
    profile = GameStyleProfile(genre_and_tone="Classic adventure RPG")
    _, clock, sleep_fn = _instant_clock_and_sleep()

    for scenario in ("connect", "connect_timeout", "404"):
        calls = 0

        def handler(request: httpx.Request, _mode: str = scenario) -> httpx.Response:
            nonlocal calls
            calls += 1
            if _mode == "connect":
                raise httpx.ConnectError("Connection refused", request=request)
            if _mode == "connect_timeout":
                raise httpx.ConnectTimeout("Connect timed out", request=request)
            return httpx.Response(404, json={"error": "model 'gemma4:12b' not found"})

        async with AITranslator(
            cfg,
            style_profile=profile,
            transport=httpx.MockTransport(handler),
            sleep_fn=sleep_fn,
            clock=clock,
        ) as translator:
            with pytest.raises(TranslationBackendError) as exc_info:
                await translator.translate_batch(items)

        assert exc_info.value.fail_fast is True
        assert calls == 1, f"Expected single fail-fast call for {scenario}, got {calls}"


@pytest.mark.anyio
async def test_ollama_job_manager_stage1_and_stage2_ai_and_hybrid_fail_fast(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import lokarpg.translators.free_google as free_google_mod
    from lokarpg.translators.base import AsyncRateLimiter as RealLimiter

    monkeypatch.setattr(
        free_google_mod,
        "AsyncRateLimiter",
        lambda **kw: RealLimiter(max_concurrency=2, min_delay=0.0, max_delay=0.0),
    )
    game_root = _build_synthetic_mv_game(
        tmp_path / "ollama_fail_fast_game",
        num_events=2,
        choices_per_event=1,
        dialogues_per_event=2,
    )
    store = CredentialStore(environ={})

    managers: list[JobManager] = []
    try:
        # 1. Stage 1 Auto-Profiler fails fast when Ollama is not running.
        def stage1_connect_err(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("Connection refused", request=request)

        jm1 = JobManager(
            credential_store=store,
            transport=httpx.MockTransport(stage1_connect_err),
            keepalive_interval=0.05,
        )
        managers.append(jm1)
        scan1 = await jm1.register_scan(
            project_path=game_root,
            provider="ollama",
            model_id="gemma4:12b",
        )
        snap1 = await jm1.start_job(
            scan_id=scan1.scan_id,
            mode="ai",
            provider="ollama",
            model_id="gemma4:12b",
        )
        job1 = jm1._get_job(snap1.job_id)
        assert job1.task is not None
        await asyncio.wait_for(job1.task, timeout=5.0)
        done1 = jm1.get_snapshot(snap1.job_id)
        assert done1.status == "failed"
        assert done1.phase == "failed"
        assert done1.pause_reason is None
        assert done1.artifacts_ready is False
        assert done1.error is not None
        assert "Ollama belum terpasang atau belum berjalan" in done1.error

        # 2. Stage 2 AI with existing style_profile.yaml fails fast on 404 (no mass quarantine).
        profile_yaml = GameStyleProfile(genre_and_tone="Fantasi Netral").to_yaml()

        def stage2_404_handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(404, json={"error": "model 'gemma4:12b' not found"})

        jm2 = JobManager(
            credential_store=store,
            transport=httpx.MockTransport(stage2_404_handler),
            keepalive_interval=0.05,
        )
        managers.append(jm2)
        scan2 = await jm2.register_scan(
            project_path=game_root,
            provider="ollama",
            model_id="gemma4:12b",
        )
        ws2 = jm2._get_workspace(scan2.scan_id)
        ws2.style_profile_path.parent.mkdir(parents=True, exist_ok=True)
        ws2.style_profile_path.write_text(profile_yaml, encoding="utf-8")

        snap2 = await jm2.start_job(
            scan_id=scan2.scan_id,
            mode="ai",
            provider="ollama",
            model_id="gemma4:12b",
        )
        job2 = jm2._get_job(snap2.job_id)
        assert job2.task is not None
        await asyncio.wait_for(job2.task, timeout=5.0)
        done2 = jm2.get_snapshot(snap2.job_id)
        assert done2.status == "failed"
        assert done2.phase == "failed"
        assert done2.pause_reason is None
        assert done2.error is not None
        assert "ollama pull gemma4:12b" in done2.error
        assert "quarantined" not in done2.error.lower()

        # 3. Stage 2 Hybrid mode where free_tr succeeds on choices but Ollama times out must FAIL.
        def hybrid_timeout_handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "clients5.google.com":
                queries = parse_qs(request.content.decode("utf-8"))["q"]
                return httpx.Response(200, json=[f"Gratis: {q}" for q in queries])
            raise httpx.ConnectTimeout("Ollama timed out", request=request)

        jm3 = JobManager(
            credential_store=store,
            transport=httpx.MockTransport(hybrid_timeout_handler),
            keepalive_interval=0.05,
        )
        managers.append(jm3)
        scan3 = await jm3.register_scan(
            project_path=game_root,
            provider="ollama",
            model_id="gemma4:12b",
        )
        snap3 = await jm3.start_job(
            scan_id=scan3.scan_id,
            mode="hybrid",
            provider="ollama",
            model_id="gemma4:12b",
            register="santai",
            profile_yaml=profile_yaml,
        )
        job3 = jm3._get_job(snap3.job_id)
        assert job3.task is not None
        await asyncio.wait_for(job3.task, timeout=5.0)
        done3 = jm3.get_snapshot(snap3.job_id)
        assert done3.status == "failed"
        assert done3.phase == "failed"
        assert done3.pause_reason is None
        assert done3.artifacts_ready is False
        assert done3.error is not None
        assert "Ollama tidak merespons (timeout)" in done3.error

        # 4. Hybrid mode must cancel in-flight free_task cleanly when AI worker fails fast.
        never_released = asyncio.Event()
        free_entered = asyncio.Event()
        free_cancelled = False

        class _SlowFreeAndFailingOllamaTransport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                nonlocal free_cancelled
                if request.url.host == "clients5.google.com":
                    free_entered.set()
                    try:
                        await never_released.wait()
                    except asyncio.CancelledError:
                        free_cancelled = True
                        raise
                    return httpx.Response(200, json=[])
                await asyncio.wait_for(free_entered.wait(), timeout=2.0)
                raise httpx.ConnectError("Connection refused", request=request)

        game_root4 = _build_synthetic_mv_game(
            tmp_path / "ollama_fail_fast_hybrid_cancel_game",
            num_events=2,
            choices_per_event=1,
            dialogues_per_event=2,
        )
        jm4 = JobManager(
            credential_store=store,
            transport=_SlowFreeAndFailingOllamaTransport(),
            keepalive_interval=0.05,
        )
        managers.append(jm4)
        scan4 = await jm4.register_scan(
            project_path=game_root4,
            provider="ollama",
            model_id="gemma4:12b",
        )
        t0 = time.perf_counter()
        snap4 = await jm4.start_job(
            scan_id=scan4.scan_id,
            mode="hybrid",
            provider="ollama",
            model_id="gemma4:12b",
            register="santai",
            profile_yaml=profile_yaml,
        )
        job4 = jm4._get_job(snap4.job_id)
        assert job4.task is not None
        await asyncio.wait_for(job4.task, timeout=8.0)
        elapsed = time.perf_counter() - t0
        assert elapsed < 8.0
        assert free_cancelled is True
        done4 = jm4.get_snapshot(snap4.job_id)
        assert done4.status == "failed"
        assert done4.phase == "failed"
        assert done4.error is not None
        assert "Ollama belum terpasang atau belum berjalan" in done4.error
    finally:
        for jm in managers:
            await jm.shutdown()


@pytest.mark.anyio
async def test_ollama_status_endpoint_and_ssrf_guards() -> None:
    requested_urls: list[str] = []
    mode_state = {"kind": "ok"}

    def status_handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        kind = mode_state["kind"]
        if kind == "ok":
            return httpx.Response(
                200,
                json={
                    "models": [
                        {"name": "gemma4:12b", "size": 8153197917},
                        {"model": "qwen3:8b"},
                    ]
                },
            )
        if kind == "connect_error":
            raise httpx.ConnectError("Connection refused", request=request)
        if kind == "timeout":
            raise httpx.ReadTimeout("Timed out", request=request)
        if kind == "http_500":
            return httpx.Response(500, text="Internal server error")
        return httpx.Response(200, text="not-valid-json")

    # Verify manager.transport fallback works even when create_app(transport=None).
    jm = JobManager(transport=httpx.MockTransport(status_handler), keepalive_interval=0.05)
    app = create_app(port=18470, session_token="ollama-tok", job_manager=jm)
    headers = _auth_headers("ollama-tok")

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        ) as client,
    ):
        # Auth middleware still protects /api/ollama/status.
        unauth = await client.get("/api/ollama/status")
        assert unauth.status_code == 403

        # 1. Default base_url -> http://localhost:11434/api/tags.
        ok_default = await client.get("/api/ollama/status", headers=headers)
        assert ok_default.status_code == 200
        assert ok_default.json() == {
            "reachable": True,
            "base_url": "http://localhost:11434",
            "models": ["gemma4:12b", "qwen3:8b"],
            "error_code": None,
            "message": ok_default.json()["message"],
        }
        assert "2 model" in ok_default.json()["message"]
        assert requested_urls[-1] == "http://localhost:11434/api/tags"

        # 2. Custom base_url variants normalize trailing /, /v1, /api/chat, /api/tags.
        for raw_url, expected_base in (
            ("http://127.0.0.1:11434/v1/", "http://127.0.0.1:11434"),
            ("http://127.0.0.1:11434/api/chat", "http://127.0.0.1:11434"),
            ("http://127.0.0.1:11434/api/tags/", "http://127.0.0.1:11434"),
            ("http://[::1]:11434/v1", "http://[::1]:11434"),
        ):
            r = await client.get(
                "/api/ollama/status",
                params={"base_url": raw_url},
                headers=headers,
            )
            assert r.status_code == 200
            data = r.json()
            assert data["reachable"] is True
            assert data["base_url"] == expected_base
            assert requested_urls[-1] == f"{expected_base}/api/tags"

        # 1b. Empty models list still reports reachable=True cleanly.
        def empty_models_handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"models": []})

        app_empty = create_app(
            port=18470,
            session_token="ollama-tok-2",
            transport=httpx.MockTransport(empty_models_handler),
        )
        async with (
            app_empty.router.lifespan_context(app_empty),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app_empty),
                base_url="http://127.0.0.1:18470",
            ) as client_empty,
        ):
            empty_resp = await client_empty.get(
                "/api/ollama/status",
                headers=_auth_headers("ollama-tok-2"),
            )
            assert empty_resp.status_code == 200
            empty_data = empty_resp.json()
            assert empty_data["reachable"] is True
            assert empty_data["models"] == []
            assert empty_data["error_code"] is None
            assert "belum ada model" in empty_data["message"]

        # 3. Unreachable / timeout / 302 redirect / 500 / malformed JSON return HTTP 200 JSON.
        def redirect_or_fail_handler(request: httpx.Request) -> httpx.Response:
            if mode_state["kind"] == "redirect_302":
                return httpx.Response(302, headers={"Location": "http://169.254.169.254/"})
            return status_handler(request)

        jm.transport = httpx.MockTransport(redirect_or_fail_handler)
        for fail_kind in ("connect_error", "timeout", "redirect_302", "http_500", "bad_json"):
            mode_state["kind"] = fail_kind
            r = await client.get("/api/ollama/status", headers=headers)
            assert r.status_code == 200
            data = r.json()
            assert data["reachable"] is False
            assert data["base_url"] == "http://localhost:11434"
            assert data["models"] == []
            assert data["error_code"] == "unreachable"
            assert "https://ollama.com/download" in data["message"]
            assert "ConnectError" not in data["message"]
            assert "Traceback" not in data["message"]

        # 4. SSRF / invalid URLs are rejected before any outbound HTTP call.
        count_before_ssrf = len(requested_urls)
        bad_urls = [
            "file:///etc/passwd",
            "ftp://localhost:11434",
            "http://169.254.169.254/latest/meta-data",
            "http://metadata.google.internal/computeMetadata/v1/",
            "http://public.example.com/v1",
            "http://0.0.0.0:11434",
            "http://localhost:abc",
            "http://localhost:99999",
            "http://localhost:11434\n/foo",
            "http://public.example.com?token=sk-secret-token-998877",
        ]
        for bad_url in bad_urls:
            r = await client.get(
                "/api/ollama/status",
                params={"base_url": bad_url},
                headers=headers,
            )
            assert r.status_code == 200
            data = r.json()
            assert data["reachable"] is False
            assert data["models"] == []
            assert data["error_code"] == "invalid_url"
            assert data["message"].startswith("URL Ollama tidak valid:")
            assert "sk-secret-token-998877" not in r.text
        assert len(requested_urls) == count_before_ssrf


def test_cli_is_pauseable_error_respects_fail_fast() -> None:
    from lokarpg.cli import _is_pauseable_cli_error

    assert _is_pauseable_cli_error(TranslationBackendError("auth", status_code=401)) is True
    assert (
        _is_pauseable_cli_error(TranslationBackendError("fatal", status_code=401, fail_fast=True))
        is False
    )
