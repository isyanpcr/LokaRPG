"""Wave 5 v0.4.8 TDD tests: AI transport, timeout bisection, Free MT, and auto-repair."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest
from pydantic import SecretStr

from lokarpg.core.cache import TranslationCache, build_cache_key, hash_source_text
from lokarpg.core.models import (
    CacheEntry,
    DatabaseTerms,
    FontInfo,
    LogicScanReport,
    ParsedProject,
    PluginFlags,
    ProjectProfile,
    TextUnit,
    TranslationItem,
    UnitProgressRecord,
)
from lokarpg.translators.ai_client import (
    AIClient,
    AIProviderConfig,
    _is_auth_key_error,
    _is_context_length_error,
    clear_thinking_param_unsupported_cache,
)
from lokarpg.translators.ai_translator import AITranslator
from lokarpg.translators.auto_repair import (
    AutoRepairConfig,
    _looks_like_refusal_or_meta_talk,
    run_auto_repair_pass,
)
from lokarpg.translators.base import (
    AsyncRateLimiter,
    CircuitBreaker,
    TranslationBackendError,
)
from lokarpg.translators.free_google import FreeGoogleTranslator


async def _instant_sleep(_delay: float) -> None:
    return None


def _instant_clock() -> float:
    return 100.0


def test_w5_http_422_strips_thinking_param_and_retries() -> None:
    clear_thinking_param_unsupported_cache()
    seen_bodies: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_bodies.append(body)
        if "reasoning_effort" in body:
            return httpx.Response(
                422,
                json={
                    "error": {
                        "message": "Unknown field: reasoning_effort",
                        "param": "reasoning_effort",
                    }
                },
            )
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": "Siap!"}}]},
        )

    async def run() -> str:
        cfg = AIProviderConfig(
            provider="groq",
            model_id="qwen/qwen3.8-27b",
            api_key=SecretStr("gsk-test-422-thinking"),
        )
        async with AIClient(
            cfg,
            transport=httpx.MockTransport(handler),
            sleep_fn=_instant_sleep,
            clock=_instant_clock,
            max_retries=0,
        ) as client:
            res = await client.complete(
                system_prompt="sys", user_prompt="hello", stage="translator"
            )
            return res.text

    assert asyncio.run(run()) == "Siap!"
    assert len(seen_bodies) == 2
    assert "reasoning_effort" in seen_bodies[0]
    assert "reasoning_effort" not in seen_bodies[1]


def test_w5_auth_key_error_forwards_err_payload_and_context_length_accepts_422() -> None:
    # Moderation signal present only in unwrapped err payload must NOT classify 403 as auth error.
    assert (
        _is_auth_key_error(
            403,
            "{}",
            {"message": "Request blocked by content moderation policy"},
        )
        is False
    )
    assert _is_auth_key_error(403, "{}", {"message": "Invalid credentials"}) is True

    # Context overflow accepts HTTP 422 in addition to 400 and 413.
    assert (
        _is_context_length_error(
            422,
            "",
            {"message": "maximum context length exceeded"},
        )
        is True
    )
    assert _is_context_length_error(422, "", {"message": "invalid json field"}) is False


def test_w5_is_timeout_flag_distinguishes_read_timeout_from_connect_error_and_429() -> None:
    async def run_case(exc_or_resp: BaseException | httpx.Response) -> TranslationBackendError:
        def handler(_request: httpx.Request) -> httpx.Response:
            if isinstance(exc_or_resp, BaseException):
                raise exc_or_resp
            return exc_or_resp

        cfg = AIProviderConfig(
            provider="openai_compat",
            model_id="gpt-6-luna",
            base_url="https://api.example.com/v1",
            api_key=SecretStr("sk-test-timeout-flag"),
        )
        async with AIClient(
            cfg,
            transport=httpx.MockTransport(handler),
            sleep_fn=_instant_sleep,
            clock=_instant_clock,
            max_retries=0,
        ) as client:
            with pytest.raises(TranslationBackendError) as exc_info:
                await client.complete(system_prompt="sys", user_prompt="hi", stage="translator")
            return exc_info.value

    read_err = asyncio.run(run_case(httpx.ReadTimeout("timed out reading body")))
    assert read_err.is_timeout is True

    conn_err = asyncio.run(run_case(httpx.ConnectError("connection refused")))
    assert conn_err.is_timeout is False

    conn_to_err = asyncio.run(run_case(httpx.ConnectTimeout("connect timed out")))
    assert conn_to_err.is_timeout is False

    rl_err = asyncio.run(run_case(httpx.Response(429, json={"error": {"message": "rate limit"}})))
    assert rl_err.is_timeout is False


def test_w5_cloud_timeout_bisection_splits_only_on_is_timeout() -> None:
    import json

    items = [
        TranslationItem(unit_id=f"u{i}", source_text=f"Line number {i} here.", bucket="DIALOGUE")
        for i in range(4)
    ]

    # Case 1: ReadTimeout on batch > 2 -> bisects and succeeds on halves of size 2.
    timeout_call_sizes: list[int] = []

    def _extract_target_indices(user_msg: str) -> list[int]:
        marker = "TARGET ITEMS TO TRANSLATE:"
        section = user_msg.split(marker, 1)[1] if marker in user_msg else user_msg
        return [i for i in range(4) if f"Line number {i} here." in section]

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_msg = body["messages"][1]["content"]
        matched = _extract_target_indices(user_msg)
        count = len(matched)
        timeout_call_sizes.append(count)
        if count > 2:
            raise httpx.ReadTimeout("cloud read timeout")
        rows = [
            json.dumps({"id": idx, "text": f"Baris nomor {orig}."})
            for idx, orig in enumerate(matched)
        ]
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": "\n".join(rows)}}]},
        )

    async def run_timeout_bisect():
        cfg = AIProviderConfig(
            provider="openai_compat",
            model_id="gpt-6-luna",
            base_url="https://api.example.com/v1",
            api_key=SecretStr("sk-test-bisect"),
        )
        async with AIClient(
            cfg,
            transport=httpx.MockTransport(timeout_handler),
            sleep_fn=_instant_sleep,
            clock=_instant_clock,
            max_retries=0,
        ) as client:
            tr = AITranslator(cfg, client=client, max_cooldown_cycles=0, max_singleton_retries=0)
            return await tr.translate_batch(items)

    res_timeout = asyncio.run(run_timeout_bisect())
    assert timeout_call_sizes == [4, 2, 2]
    assert all(not r.quarantined for r in res_timeout.results)

    # Case 2: ConnectError (is_timeout=False) must NOT bisect cloud batches.
    connect_call_sizes: list[int] = []

    def connect_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_msg = body["messages"][1]["content"]
        count = len(_extract_target_indices(user_msg))
        connect_call_sizes.append(count)
        raise httpx.ConnectError("network down")

    async def run_connect_no_bisect():
        cfg = AIProviderConfig(
            provider="openai_compat",
            model_id="gpt-6-luna",
            base_url="https://api.example.com/v1",
            api_key=SecretStr("sk-test-no-bisect"),
        )
        async with AIClient(
            cfg,
            transport=httpx.MockTransport(connect_handler),
            sleep_fn=_instant_sleep,
            clock=_instant_clock,
            max_retries=0,
        ) as client:
            tr = AITranslator(cfg, client=client, max_cooldown_cycles=0, max_singleton_retries=0)
            return await tr.translate_batch(items)

    res_connect = asyncio.run(run_connect_no_bisect())
    assert connect_call_sizes == [4]
    assert all(r.quarantined for r in res_connect.results)


@pytest.mark.parametrize("status_code", [408, 500, 502, 504])
def test_w5_free_google_retries_transient_statuses_and_timeouts(status_code: int) -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if urlsplit(str(request.url)).hostname == "clients5.google.com" and attempts == 1:
            return httpx.Response(status_code, text="transient error")
        return httpx.Response(200, json=["Halo dunia"])

    async def run() -> list[str | None]:
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(handler),
            sleep_fn=_instant_sleep,
            clock=_instant_clock,
            rng=lambda: 0.0,
            max_rate_limit_retries=1,
            rate_limiter=AsyncRateLimiter(
                sleep_fn=_instant_sleep,
                clock=_instant_clock,
                rng=lambda: 0.0,
                max_concurrency=1,
                min_delay=0.0,
                max_delay=0.0,
            ),
        ) as tr:
            stats: dict[str, int] = {}
            return await tr._translate_texts(["Hello world"], fmt="text", stats=stats)

    out = asyncio.run(run())
    assert out == ["Halo dunia"]
    assert attempts == 2


def test_w5_free_google_retries_timeout_and_non_json_falls_back_before_fail_fast() -> None:
    # 1. clients5 ReadTimeout -> retries once and succeeds.
    to_attempts = 0

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        nonlocal to_attempts
        to_attempts += 1
        if to_attempts == 1:
            raise httpx.ReadTimeout("slow upstream")
        return httpx.Response(200, json=["Berhasil"])

    async def run_timeout() -> list[str | None]:
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(timeout_handler),
            sleep_fn=_instant_sleep,
            clock=_instant_clock,
            rng=lambda: 0.0,
            max_rate_limit_retries=1,
            rate_limiter=AsyncRateLimiter(
                sleep_fn=_instant_sleep,
                clock=_instant_clock,
                rng=lambda: 0.0,
                max_concurrency=1,
                min_delay=0.0,
                max_delay=0.0,
            ),
        ) as tr:
            return await tr._translate_texts(["Success"], fmt="text", stats={})

    assert asyncio.run(run_timeout()) == ["Berhasil"]
    assert to_attempts == 2

    # 2. clients5 non-JSON HTTP 200 -> retries / falls back to gtx instead of fail_fast.
    seen_hosts: list[str] = []

    def non_json_handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        seen_hosts.append(host)
        if host == "clients5.google.com":
            return httpx.Response(
                200,
                content=b"{corrupted-json",
                headers={"content-type": "application/json"},
            )
        return httpx.Response(200, json=[[["Dari GTX", "From GTX"]]])

    async def run_non_json() -> list[str | None]:
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(non_json_handler),
            sleep_fn=_instant_sleep,
            clock=_instant_clock,
            rng=lambda: 0.0,
            max_rate_limit_retries=1,
            rate_limiter=AsyncRateLimiter(
                sleep_fn=_instant_sleep,
                clock=_instant_clock,
                rng=lambda: 0.0,
                max_concurrency=1,
                min_delay=0.0,
                max_delay=0.0,
            ),
        ) as tr:
            return await tr._translate_texts(["From GTX"], fmt="text", stats={})

    assert asyncio.run(run_non_json()) == ["Dari GTX"]
    assert any(host == "clients5.google.com" for host in seen_hosts)
    assert any(host == "translate.googleapis.com" for host in seen_hosts)

    # 3. _get_gtx_singleton decoded is None must call _gtx_circuit_breaker.record_failure().
    def malformed_gtx(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"unexpected": True})

    async def run_malformed_gtx() -> int:
        breaker = CircuitBreaker(failure_threshold=5, clock=_instant_clock, rng=lambda: 0.0)
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(malformed_gtx),
            circuit_breaker=breaker,
            sleep_fn=_instant_sleep,
            clock=_instant_clock,
            rng=lambda: 0.0,
            max_rate_limit_retries=0,
        ) as tr:
            with pytest.raises(TranslationBackendError, match="Malformed gtx"):
                await tr._get_gtx_singleton("Hello", fmt="text", stats={})
            return tr._gtx_circuit_breaker._failures

    assert asyncio.run(run_malformed_gtx()) == 1


def test_w5_auto_repair_refusal_regex_and_retry_and_non_fatal_422(tmp_path: Path) -> None:
    assert _looks_like_refusal_or_meta_talk("I'm sorry, I can't do that.") is True
    assert _looks_like_refusal_or_meta_talk("I am unable to translate this text.") is True
    assert _looks_like_refusal_or_meta_talk("That goes against my guidelines.") is True
    assert _looks_like_refusal_or_meta_talk("Maaf, saya tidak punya kunci itu.") is False
    assert _looks_like_refusal_or_meta_talk("Aku tidak bisa meninggalkan desa ini.") is False

    # Build minimal project with 2 RED MT units.
    db_path = tmp_path / "repair.db"
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    cache = TranslationCache(db_path)
    job_id = "job-w5-repair"
    u1 = TextUnit(
        unit_id="u1",
        file_name="Map001.json",
        location="events[1]",
        bucket="DIALOGUE",
        speaker="Hero",
        source_text="Hello brave knight!",
    )
    u2 = TextUnit(
        unit_id="u2",
        file_name="Map001.json",
        location="events[2]",
        bucket="DIALOGUE",
        speaker="Hero",
        source_text="Welcome to the village!",
    )
    parsed = ParsedProject(
        profile=ProjectProfile(
            project_root=tmp_path,
            app_root=tmp_path,
            data_dir=data_dir,
            engine="mz",
            game_title="Test",
            plugins=PluginFlags(),
            font=FontInfo(),
            database=DatabaseTerms(),
        ),
        logic_scan=LogicScanReport(),
        units=(u1, u2),
    )
    cache.create_job(
        job_id=job_id,
        project_root=tmp_path,
        mode="ai",
        provider="openai_compat",
        model_id="gpt-6-luna",
        config={},
        total_units=2,
    )
    entries: list[CacheEntry] = []
    progress: list[UnitProgressRecord] = []
    for unit in (u1, u2):
        ck = build_cache_key(
            mode="ai",
            provider="openai_compat",
            model_id="gpt-6-luna",
            prompt_ver="v1",
            glossary_hash="none",
            pronoun_matrix_hash="none",
            style_guide_hash="none",
            speaker_id=unit.speaker,
            context_bucket=unit.bucket,
            normalized_source=unit.source_text,
            source_lang="en",
        )
        entries.append(
            CacheEntry(
                cache_key=ck,
                source_hash=hash_source_text(unit.source_text),
                context_bucket=unit.bucket,
                speaker_id=unit.speaker,
                mode="ai",
                provider="openai_compat",
                model_id="gpt-6-luna",
                source_text=unit.source_text,
                translated_text=unit.source_text,  # exact untranslated -> RED qa flag
                origin="ai_cerdas",
                source_lang="en",
            )
        )
        progress.append(
            UnitProgressRecord(
                job_id=job_id,
                unit_id=unit.unit_id,
                file_name=unit.file_name,
                cache_key=ck,
                status="translated",
            )
        )
    cache.upsert_translations(entries)
    cache.register_job_units(job_id, progress)

    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_msg = body["messages"][1]["content"]
        if "Hello brave knight!" in user_msg:
            calls.append("u1")
            return httpx.Response(422, json={"error": {"message": "Unprocessable unit"}})
        calls.append("u2")
        if calls.count("u2") == 1:
            return httpx.Response(503, json={"error": {"message": "temporarily unavailable"}})
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"finish_reason": "stop", "message": {"content": "Selamat datang di desa!"}}
                ]
            },
        )

    async def run_repair():
        cfg = AIProviderConfig(
            provider="openai_compat",
            model_id="gpt-6-luna",
            base_url="https://api.example.com/v1",
            api_key=SecretStr("sk-test-repair-w5"),
        )
        async with AIClient(
            cfg,
            transport=httpx.MockTransport(handler),
            sleep_fn=_instant_sleep,
            clock=_instant_clock,
            max_retries=0,
        ) as client:
            return await run_auto_repair_pass(
                parsed,
                cache,
                ai_client=client,
                job_id=job_id,
                source_lang="en",
                config=AutoRepairConfig(concurrency=1, budget_ratio=1.0),
                force_no_lingua=True,
            )

    summary = asyncio.run(run_repair())
    # u1 HTTP 422 must NOT abort the whole pass; u2 must retry transient 503 once and succeed.
    assert summary.aborted_reason == ""
    assert summary.failed == 1
    assert summary.accepted == 1
    assert calls.count("u2") == 2
    cache.close()
