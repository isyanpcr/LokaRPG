"""Wave 14 TDD regression tests for translators, cache, web backend, security, and CLI."""

from __future__ import annotations

import asyncio
import io
import json
import sqlite3
import zipfile
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from lokarpg.cli_ui import QA_FLAG_LABELS
from lokarpg.core.cache import CacheSecurityError, TranslationCache, assert_no_secrets
from lokarpg.core.models import (
    JobSnapshot,
    TranslationItem,
)
from lokarpg.translators.ai_client import (
    AIClient,
    AIProviderConfig,
    KeyPoolState,
    _is_payment_or_quota_exhausted,
    _validate_provider_base_url,
    sanitize_error_text,
)
from lokarpg.translators.ai_translator import _parse_batch_output
from lokarpg.translators.base import (
    CircuitBreaker,
    PauseableBackendError,
    TranslationBackendError,
)
from lokarpg.translators.chrome_bridge import ChromeBridgeTranslator
from lokarpg.translators.free_google import FreeGoogleTranslator
from lokarpg.translators.profiler import _normalize_mode
from lokarpg.web.security import LocalSecurityMiddleware, UnsafeArchiveError, safe_extract_zip
from lokarpg.web.server import create_app


def _make_minimal_mv_game(root: Path) -> Path:
    data = root / "data"
    data.mkdir(parents=True, exist_ok=True)
    (root / "Game.rpgproject").write_text("RPGMV 1.6.2", encoding="utf-8")
    (data / "System.json").write_text(
        json.dumps(
            {
                "gameTitle": "Wave14",
                "locale": "en_US",
                "currencyUnit": "G",
                "terms": {"basic": [], "commands": [], "params": [], "messages": {}},
            }
        ),
        encoding="utf-8",
    )
    (data / "MapInfos.json").write_text(
        json.dumps([None, {"id": 1, "name": "Map 1"}]),
        encoding="utf-8",
    )
    (data / "Map001.json").write_text(
        json.dumps(
            {
                "displayName": "",
                "events": [
                    None,
                    {
                        "id": 1,
                        "name": "EV001",
                        "pages": [
                            {
                                "list": [
                                    {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                                    {"code": 401, "indent": 0, "parameters": ["Hello world."]},
                                    {"code": 0, "indent": 0, "parameters": []},
                                ]
                            }
                        ],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    return root


def _make_items(count: int) -> list[TranslationItem]:
    return [
        TranslationItem(
            unit_id=f"u{i}",
            source_text=f"Unique dialogue line number {i}.",
            bucket="DIALOGUE",
            speaker="Hero",
        )
        for i in range(count)
    ]


def test_w14_parse_batch_output_rejects_out_of_range_and_1based_ids() -> None:
    raw_shifted = json.dumps(
        {
            "translations": [
                {"id": 1, "text": "Selamat pagi."},
                {"id": 2, "text": "Sampai jumpa."},
            ]
        }
    )
    parsed = _parse_batch_output(raw_shifted, fmt="json_schema", expected_count=2)
    assert 2 not in parsed
    assert parsed == {} or all(0 <= k < 2 for k in parsed)

    raw_neg = json.dumps({"translations": [{"id": -1, "text": "Salah"}]})
    assert _parse_batch_output(raw_neg, fmt="json_schema", expected_count=1) == {}

    raw_jsonl = '{"id": 0, "text": "A"}\n{"id": 2, "text": "B"}'
    parsed_jsonl = _parse_batch_output(raw_jsonl, fmt="jsonl", expected_count=2)
    assert 2 not in parsed_jsonl


def test_w14_free_google_html_captcha_fails_fast_no_storm() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text="<html>captcha</html>",
        )

    async def _run() -> int:
        items = _make_items(25)

        async def _noop_sleep(_s: float) -> None:
            return None

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            tr = FreeGoogleTranslator(
                client=client,
                max_batch_items=25,
                sleep_fn=_noop_sleep,
            )
            await tr.translate_batch(items)
        return calls

    total_calls = asyncio.run(_run())
    assert total_calls < 20, f"Expected fail-fast on HTML captcha, got {total_calls} requests"


def test_w14_ai_client_and_free_google_body_size_cap() -> None:
    big_chunk = b"x" * (1024 * 1024)
    chunks_sent = 0

    class BigStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            nonlocal chunks_sent
            for _ in range(16):
                chunks_sent += 1
                yield big_chunk

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/plain"},
            stream=BigStream(),
        )

    async def _run() -> None:
        cfg = AIProviderConfig(
            provider="openai_compat",
            model_id="test-model",
            base_url="http://127.0.0.1:1234/v1",
            api_key="dummy",
        )
        client = AIClient(cfg, transport=httpx.MockTransport(handler))
        with pytest.raises(TranslationBackendError):
            await client.complete(
                system_prompt="sys",
                user_prompt="hello",
                stage="translate",
            )
        await client.aclose()

    asyncio.run(_run())
    assert chunks_sent < 16, f"Expected streaming cap before 16 MB, read {chunks_sent} MB"


def test_w14_circuit_breaker_half_open_and_select_slot() -> None:
    cb = CircuitBreaker(failure_threshold=1, cooldown_seconds=0.01)
    cb.record_failure()
    cb._opened_until = 0.0  # force cooldown elapsed
    assert cb.try_acquire_half_open_probe() is True
    assert cb.try_acquire_half_open_probe() is False
    cb.release_half_open_probe()

    cfg_pool = AIProviderConfig(
        provider="openai_compat",
        model_id="test-model",
        base_url="http://127.0.0.1:1234/v1",
        api_key="k1",
        api_keys=("k1", "k2"),
    )
    pool = KeyPoolState(cfg_pool)
    for _ in range(pool.slots[0].circuit_breaker.failure_threshold):
        pool.slots[0].circuit_breaker.record_failure()
    pool.slots[0].circuit_breaker._opened_until = 0.0
    assert pool.slots[0].circuit_breaker.try_acquire_half_open_probe() is True
    chosen = pool.select_slot()
    assert chosen.index == 1


def test_w14_ssrf_validate_provider_base_url_offline_safe() -> None:
    blocked = (
        "http://foo.169.254.169.254.local/v1",
        "https://169-254-169-254.foo.nip.io/v1",
        "https://169.254.169.254.foo.xip.io/v1",
        "https://169-254-169-254.sub.sslip.io/v1",
        "https://169.254.169.254.traefik.me/v1",
        "https://0.0.0.0.traefik.me/v1",
        "https://metadata.goog/v1",
    )
    for url in blocked:
        with pytest.raises(ValueError, match="."):
            _validate_provider_base_url(url, "openai_compat")


def test_w14_payment_quota_does_not_trip_on_rpm_upsell() -> None:
    resp = httpx.Response(
        429,
        json={
            "error": {"message": "Rate limit exceeded (RPM). Upgrade billing plan or add credits."}
        },
    )
    assert _is_payment_or_quota_exhausted(resp) is False

    resp_402 = httpx.Response(402, json={"error": {"message": "Payment required"}})
    assert _is_payment_or_quota_exhausted(resp_402) is True


def test_w14_secret_redaction_and_safe_config_parity() -> None:
    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="m",
        base_url="http://127.0.0.1:1234/v1",
        extra_params={"proxy_authorization": "Basic abcdef123456"},
    )
    safe = cfg.to_safe_config()
    assert_no_secrets(safe)

    sanitized = sanitize_error_text(
        "Cookie: session=topsecret123; x-auth-token: tok999; https://x/?secret=abc123&k=nvapi-xyz999"
    )
    assert "topsecret123" not in sanitized
    assert "tok999" not in sanitized
    assert "abc123" not in sanitized
    assert "nvapi-xyz999" not in sanitized

    with pytest.raises(CacheSecurityError):
        assert_no_secrets({"url": "https://x/?secret=abc123"})
    with pytest.raises(CacheSecurityError):
        assert_no_secrets({"cookie": "sid=abc123"})
    with pytest.raises(CacheSecurityError):
        assert_no_secrets({"token": "nvapi-1234567890abcdef"})


def test_w14_cache_corrupt_recovery_and_profiler_normalize(tmp_path: Path) -> None:
    db_path = tmp_path / "corrupt.db"
    db_path.write_bytes(b"not a valid sqlite database file at all")
    cache = TranslationCache(db_path)
    try:
        corrupt_backups = list(tmp_path.glob("*.corrupt*"))
        assert len(corrupt_backups) >= 1
    finally:
        cache.close()

    assert _normalize_mode("terjemahkan") == "translate"


def test_w14_chrome_bridge_rejects_none_translation() -> None:
    backend = ChromeBridgeTranslator()

    async def _run() -> None:
        item = _make_items(1)[0]
        task = asyncio.create_task(backend.translate_batch([item]))
        await asyncio.sleep(0.02)
        pending = await backend.claim_next_batch()
        assert pending is not None
        with pytest.raises((ValueError, TypeError)):
            await backend.submit_batch_result(
                pending["batch_id"],
                translations=[None],  # type: ignore[list-item]
            )
        backend.cancel_pending()
        with pytest.raises(PauseableBackendError):
            await task

    asyncio.run(_run())


def test_w14_web_r2_r3_profile_size_and_cancelled_endpoints(tmp_path: Path) -> None:
    async def _run() -> None:
        game = _make_minimal_mv_game(tmp_path / "game")
        token = "w14-test-token"
        headers = {"X-Local-Token": token}
        app = create_app(port=18470, session_token=token)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://127.0.0.1:18470",
            ) as client,
        ):
            # R3: OSError in validate_local_mv_project_path -> sanitized 400 (not 500)
            with patch(
                "lokarpg.web.server.validate_local_mv_project_path",
                side_effect=OSError("C:/secret/path/boom"),
            ):
                r3 = await client.post(
                    "/api/scan", headers=headers, json={"project_path": str(game)}
                )
            assert r3.status_code == 400
            assert "C:/secret/path" not in r3.text

            # Real scan
            scan = await client.post("/api/scan", headers=headers, json={"project_path": str(game)})
            assert scan.status_code == 200
            scan_id = scan.json()["scan_id"]

            # R2: non-dict YAML profile_yaml -> 400 (not 500)
            r2 = await client.post(
                "/api/jobs",
                headers=headers,
                json={"scan_id": scan_id, "mode": "ai", "profile_yaml": "- item\n- item2\n"},
            )
            assert r2.status_code == 400

            # #35: profile_yaml > 512 KB UTF-8 bytes (under 512k chars) -> 400 or 413 or 422
            oversized_jp = "genre_and_tone: " + ("あ" * 200_000) + "\n"
            assert len(oversized_jp) < 524_288
            assert len(oversized_jp.encode("utf-8")) > 524_288
            r35 = await client.post(
                "/api/jobs",
                headers=headers,
                json={"scan_id": scan_id, "mode": "free", "profile_yaml": oversized_jp},
            )
            assert r35.status_code in (400, 413, 422)

            # Multipart Content-Type must not bypass JSON body size cap on non-upload routes.
            r_bypass = await client.post(
                "/api/custom-rules/validate",
                headers={**headers, "Content-Type": "multipart/form-data; boundary=x"},
                content=b"a" * (2 * 1024 * 1024 + 1024),
            )
            assert r_bypass.status_code == 413

            # custom_glossary_yaml & custom_qa_rules_yaml must also enforce 512 KB UTF-8 bytes.
            for field in ("custom_glossary_yaml", "custom_qa_rules_yaml"):
                r_yaml = await client.post(
                    "/api/jobs",
                    headers=headers,
                    json={"scan_id": scan_id, "mode": "free", field: oversized_jp},
                )
                assert r_yaml.status_code in (400, 413, 422)

    asyncio.run(_run())


def test_w14_security_multi_origin_and_safe_extract_cleanup(tmp_path: Path) -> None:
    async def dummy_app(scope, receive, send) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    mw = LocalSecurityMiddleware(
        dummy_app,
        allowed_origins=frozenset({"http://127.0.0.1:18470"}),
        session_token="tok",
    )
    statuses: list[int] = []

    async def send(msg) -> None:
        if msg["type"] == "http.response.start":
            statuses.append(msg["status"])

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/jobs",
        "query_string": b"",
        "headers": [
            (b"origin", b"http://127.0.0.1:18470"),
            (b"origin", b"http://evil.example"),
            (b"x-local-token", b"tok"),
        ],
    }
    asyncio.run(mw(scope, receive, send))
    assert statuses == [403]

    # Corrupt CRC ZIP must leave no partial extracted file behind.
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("good.txt", b"hello" * 20)
    raw = bytearray(buf.getvalue())
    # Corrupt last bytes of compressed data (before central directory) to trigger CRC error.
    raw[35] ^= 0xFF
    bad_zip = tmp_path / "bad.zip"
    bad_zip.write_bytes(bytes(raw))
    dest = tmp_path / "dest"
    dest.mkdir()
    with pytest.raises(UnsafeArchiveError):
        safe_extract_zip(bad_zip, dest)
    assert list(dest.iterdir()) == []


def test_w14_job_snapshot_has_source_lang_and_cli_ui_label() -> None:
    snap = JobSnapshot(
        job_id="j1",
        scan_id="s1",
        mode="free",
        provider="google_free",
        model_id="google_free",
        status="paused",
        total_units=1,
        completed_units=0,
        source_lang="ja",
    )
    assert snap.source_lang == "ja"
    assert QA_FLAG_LABELS["qa_script_leak"] == "Aksara asing tersisa"


def test_w14_cache_does_not_rename_locked_db(tmp_path: Path) -> None:
    db_path = tmp_path / "locked.db"
    c = TranslationCache(db_path)
    c.close()
    with (
        patch("sqlite3.connect", side_effect=sqlite3.OperationalError("database is locked")),
        pytest.raises(sqlite3.OperationalError, match="database is locked"),
    ):
        TranslationCache(db_path)
    assert list(tmp_path.glob("*.corrupt*")) == []


def test_w14_ai_client_cancel_event_interrupts_retry_after() -> None:
    ev = asyncio.Event()
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        ev.set()
        return httpx.Response(429, headers={"Retry-After": "120"}, json={"error": "rate"})

    async def _run() -> None:
        cfg = AIProviderConfig(
            provider="openai_compat",
            model_id="test-model",
            base_url="http://127.0.0.1:1234/v1",
            api_key="dummy",
        )
        client = AIClient(
            cfg,
            transport=httpx.MockTransport(handler),
            cancel_event=ev,
        )
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(
                client.complete(
                    system_prompt="sys",
                    user_prompt="hello",
                    stage="translate",
                ),
                timeout=2.0,
            )
        await client.aclose()

    asyncio.run(_run())
    assert calls == 1


def test_w14_web_cancelled_job_endpoints_no_500(tmp_path: Path) -> None:
    async def _run() -> None:
        game = _make_minimal_mv_game(tmp_path / "game_cancel")
        token = "w14-cancel-token"
        headers = {"X-Local-Token": token}
        app = create_app(port=18470, session_token=token)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://127.0.0.1:18470",
            ) as client,
        ):
            scan = await client.post("/api/scan", headers=headers, json={"project_path": str(game)})
            assert scan.status_code == 200
            scan_id = scan.json()["scan_id"]
            job = await client.post(
                "/api/jobs",
                headers=headers,
                json={"scan_id": scan_id, "mode": "free"},
            )
            assert job.status_code == 200
            job_id = job.json()["job_id"]
            await client.post(f"/api/jobs/{job_id}/cancel", headers=headers)
            for _ in range(50):
                snap = (await client.get(f"/api/jobs/{job_id}", headers=headers)).json()
                if snap["status"] in ("cancelled", "completed"):
                    break
                await asyncio.sleep(0.01)
            if snap["status"] == "cancelled":
                for path in (
                    f"/api/jobs/{job_id}/summary",
                    f"/api/jobs/{job_id}/download/zip",
                    f"/api/jobs/{job_id}/download/xlsx?collapsed=true",
                ):
                    assert (await client.get(path, headers=headers)).status_code != 500
                assert (
                    await client.post(f"/api/jobs/{job_id}/rebuild", headers=headers)
                ).status_code != 500

    asyncio.run(_run())
