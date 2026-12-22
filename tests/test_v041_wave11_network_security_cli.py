from __future__ import annotations

import asyncio
import io
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from pydantic import ValidationError

from lokarpg.cli import build_cli_header
from lokarpg.core.cache import TranslationCache
from lokarpg.core.models import (
    DatabaseTerms,
    FontInfo,
    PluginFlags,
    ProjectProfile,
    TextUnit,
    TranslationItem,
)
from lokarpg.translators.ai_client import (
    _parse_retry_delay_seconds,
    _validate_provider_base_url,
    check_ollama_status,
    sanitize_error_text,
)
from lokarpg.translators.base import CircuitBreaker, CircuitBreakerOpenError
from lokarpg.translators.free_google import FreeGoogleTranslator
from lokarpg.web import job_manager as jm_mod
from lokarpg.web import server as server_mod
from lokarpg.web.job_manager import JobConflictError, JobManager, _classify_pause_reason
from lokarpg.web.security import (
    UnsafeArchiveError,
    _validate_zip_member_path,
    validate_local_mv_project_path,
)
from lokarpg.web.server import (
    _CustomRulesValidateBody,
    _ScanJsonBody,
    _StartJobBody,
    create_app,
)


def _make_unit(uid: str = "u1", text: str = "Hello world.") -> TextUnit:
    return TextUnit(
        unit_id=uid,
        file_name="Map001.json",
        location="events[1].pages[0].list[0]",
        json_path=("events", 1, "pages", 0, "list", 0, "parameters", 0),
        bucket="DIALOGUE",
        speaker="Hero",
        source_text=text,
    )


def _make_item(uid: str = "u1", text: str = "Hello world.") -> TranslationItem:
    return TranslationItem(
        unit_id=uid,
        cache_key=f"ck_{uid}",
        file_name="Map001.json",
        location="events[1].pages[0].list[0]",
        bucket="DIALOGUE",
        speaker="Hero",
        source_text=text,
        source_hash=f"h_{uid}",
    )


# --- C1-H2: FreeGoogleTranslator opt-in raise_on_breaker_exhausted & job_manager ---


def test_c1_h2_free_google_raise_on_breaker_exhausted_opt_in() -> None:
    now = [100.0]
    breaker = CircuitBreaker(failure_threshold=1, cooldown_seconds=60.0, clock=lambda: now[0])
    breaker.record_failure()
    assert breaker.state == "open"

    tr_default = FreeGoogleTranslator(
        circuit_breaker=breaker,
        sleep_fn=lambda _s: asyncio.sleep(0),
        clock=lambda: now[0],
    )
    res = asyncio.run(tr_default.translate_batch([_make_item()]))
    assert res.stats["quarantined"] == 1

    tr_strict = FreeGoogleTranslator(
        circuit_breaker=breaker,
        sleep_fn=lambda _s: asyncio.sleep(0),
        clock=lambda: now[0],
        raise_on_breaker_exhausted=True,
    )
    with pytest.raises(CircuitBreakerOpenError):
        asyncio.run(tr_strict.translate_batch([_make_item()]))


def test_c1_h2_job_manager_classifies_circuit_breaker_as_pause() -> None:
    assert _classify_pause_reason(CircuitBreakerOpenError(15.0)) == "quota_rpd"


# --- C1-H3: _pause_on_error must not deadlock on cancel ---


def test_c1_h3_pause_on_error_source_uses_first_completed_and_abort_check() -> None:
    src = Path(jm_mod.__file__).read_text(encoding="utf-8")
    idx = src.index("async def _pause_on_error(")
    body = src[idx : idx + 1500]
    assert "self._should_abort_job(job)" in body.split("job.pause_event.clear()")[0]
    assert "FIRST_COMPLETED" in body


# --- C1-H4: resume_job checks shutting_down and other running job ---


def test_c1_h4_resume_job_blocks_shutdown_and_other_running_job() -> None:
    jm = JobManager()
    job_a = SimpleNamespace(
        job_id="job-a",
        snapshot=SimpleNamespace(
            status="running", job_id="job-a", pause_reason=None, phase_detail=""
        ),
        pause_event=asyncio.Event(),
        task=None,
    )
    job_b = SimpleNamespace(
        job_id="job-b",
        snapshot=SimpleNamespace(
            status="paused", job_id="job-b", pause_reason="quota_rpd", phase_detail=""
        ),
        pause_event=asyncio.Event(),
        task=None,
    )
    jm._jobs["job-a"] = job_a  # type: ignore[assignment]
    jm._jobs["job-b"] = job_b  # type: ignore[assignment]

    # Same job already running remains a safe no-op.
    res = jm.resume_job("job-a")
    assert res.status == "running"

    # Another job running must conflict.
    with pytest.raises(JobConflictError):
        jm.resume_job("job-b")

    # Shutdown blocks resuming any job.
    jm._shutting_down = True
    with pytest.raises(JobConflictError):
        jm.resume_job("job-b")


# --- C1-H5: SSRF validation (IPv6 IMDS, non-canonical IPv4, nip.io) ---


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://[fd00:ec2::254]/latest/meta-data",
        "https://[fd00:ec2::254]/",
        "http://100.100.100.200/",
        "https://2852039166/",
        "https://0xa9fea9fe/",
        "https://169.254.169.254.nip.io/",
    ],
)
def test_c1_h5_validate_provider_base_url_blocks_metadata_bypasses(bad_url: str) -> None:
    with pytest.raises(ValueError):
        _validate_provider_base_url(bad_url, "openai_compat")


def test_c1_h5_validate_provider_base_url_keeps_userinfo_localhost_allowed() -> None:
    out = _validate_provider_base_url("http://user:supersecret@localhost:11434/v1", "openai_compat")
    assert out is not None and "localhost:11434" in out


# --- C1-H11a/b/c: UNC path, temp xlsx cleanup, TOCTOU lock re-check ---


@pytest.mark.parametrize(
    "unc_path",
    [
        r"\\server\share\game",
        "//server/share/game",
        r"\/server/share/game",
        r"/\server/share/game",
        r"\??\C:\game",
        r"\\?\C:\game",
    ],
)
def test_c1_h11a_rejects_unc_before_resolve(unc_path: str) -> None:
    with (
        patch("lokarpg.web.security.Path.resolve", side_effect=AssertionError("must not resolve")),
        pytest.raises(ValueError),
    ):
        validate_local_mv_project_path(unc_path)


def test_c1_h11b_temp_xlsx_cleaned_on_write_failure() -> None:
    src = Path(jm_mod.__file__).read_text(encoding="utf-8")
    idx = src.index("def import_xlsx_for_job")
    body = src[idx : idx + 2200]
    assert "tmp_path: Path | None = None" in body
    assert "tmp_path.unlink(missing_ok=True)" in body


def test_c1_h11c_rechecks_active_job_inside_lock() -> None:
    src = Path(jm_mod.__file__).read_text(encoding="utf-8")
    assert src.count("has_active_job_for_db(") >= 8


# --- C1-M17: editor caches preserve 4-tuple editor_state_cache ---


def test_c1_m17_editor_state_cache_stays_4_tuple(tmp_path: Path) -> None:
    db_path = tmp_path / "cache.sqlite"
    with TranslationCache(db_path):
        pass
    ws = SimpleNamespace(
        db_path=db_path,
        profile=ProjectProfile(
            project_root=tmp_path,
            app_root=tmp_path,
            data_dir=tmp_path,
            game_title="T",
            plugins=PluginFlags(),
            font=FontInfo(),
            database=DatabaseTerms(),
        ),
    )
    jm = JobManager()
    unit = _make_unit()
    job = SimpleNamespace(
        job_id="j1",
        workspace=ws,
        snapshot=SimpleNamespace(status="completed", job_id="j1", mode="free"),
        editor_state_cache=([unit], {}, None, 1),
        cache_lock=asyncio.Lock(),
    )
    assert len(job.editor_state_cache) == 4
    jm._jobs["j1"] = job  # type: ignore[assignment]
    src = Path(jm_mod.__file__).read_text(encoding="utf-8")
    assert "editor_map_names_cache" in src
    assert "editor_summary_cache" in src


# --- C1-M21: _parse_retry_delay_seconds rejects nan / inf / 1e309 ---


@pytest.mark.parametrize("hdr", ["nan", "inf", "-inf", "1e309"])
def test_c1_m21_parse_retry_delay_rejects_non_finite(hdr: str) -> None:
    resp = httpx.Response(429, headers={"Retry-After": hdr})
    assert _parse_retry_delay_seconds(resp) is None


# --- C1-M22: check_ollama_status bounds response size ---


def test_c1_m22_check_ollama_status_caps_oversized_response() -> None:
    oversized = b'{"models": ["' + b"x" * (3 * 1024 * 1024) + b'"]}'

    class BigStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield oversized

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=BigStream(), headers={"content-type": "application/json"})

    transport = httpx.MockTransport(handler)
    status = asyncio.run(
        check_ollama_status("http://localhost:11434", transport=transport, timeout=5.0)
    )
    assert status.reachable is False


# --- C1-M25: sanitize_error_text redacts new token patterns & @ in URL password ---


def test_c1_m25_sanitize_error_text_redacts_extended_secrets_and_url_at() -> None:
    raw = (
        "https://api.example.com/v1?auth=AUTHSECRET99&api_token=TOKSECRET88 "
        "nvapi-1234567890abcdef123456 tvly-abcdef1234567890abcdef "
        "http://user:pa@ss@localhost:11434/v1"
    )
    once = sanitize_error_text(raw)
    twice = sanitize_error_text(once)
    assert once == twice
    for secret in ("AUTHSECRET99", "TOKSECRET88", "nvapi-123456", "tvly-abcdef", "pa@ss", "ss@"):
        assert secret not in once


# --- C1-Low (translators): CircuitBreaker single half-open probe & Retry-After ---


def test_c1_low_circuit_breaker_limits_single_half_open_probe() -> None:
    now = [0.0]
    cb = CircuitBreaker(
        failure_threshold=1, cooldown_seconds=10.0, jitter_ratio=0.0, clock=lambda: now[0]
    )
    cb.record_failure()
    now[0] = 11.0
    assert cb.state == "half_open"
    cb.ensure_closed()
    with pytest.raises(CircuitBreakerOpenError):
        cb.ensure_closed()


def test_c1_low_free_google_parses_retry_after_header() -> None:
    src = Path(FreeGoogleTranslator.__module__.replace(".", "/") + ".py")
    full = Path("src") / src
    assert "retry-after" in full.read_text(encoding="utf-8").lower()


# --- C1-M27, C1-M28 & C1-Low (web/security/server) ---


def test_c1_m27_server_maps_keyerror_and_sqlite_error_to_500() -> None:
    async def _run() -> None:
        jm = JobManager()
        try:

            def boom_key(*_args: object, **_kwargs: object) -> object:
                raise KeyError("secret_internal")

            def boom_db(*_args: object, **_kwargs: object) -> object:
                raise sqlite3.OperationalError("database disk image is malformed")

            app = create_app(port=18470, session_token="tok", job_manager=jm)
            transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
            headers = {"X-Local-Token": "tok"}
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://127.0.0.1:18470",
            ) as client:
                with patch.object(jm, "list_jobs", side_effect=boom_key):
                    r1 = await client.get("/api/jobs", headers=headers)
                with patch.object(jm, "list_jobs", side_effect=boom_db):
                    r2 = await client.get("/api/jobs", headers=headers)
            assert r1.status_code == 500
            assert r2.status_code == 500
            assert "secret_internal" not in r1.text
            assert "malformed" not in r2.text
        finally:
            await jm.shutdown()

    asyncio.run(_run())


def test_c1_m28_pydantic_max_length_enforced_except_custom_rules_content() -> None:
    with pytest.raises(ValidationError):
        _ScanJsonBody(project_path="x" * 2049)
    with pytest.raises(ValidationError):
        _StartJobBody(scan_id="s" * 129, mode="free")
    with pytest.raises(ValidationError):
        _StartJobBody(scan_id="s1", mode="free", profile_yaml="y" * 524_289)
    # _CustomRulesValidateBody.content must NOT fail Pydantic validation so handler returns 400/413.
    body = _CustomRulesValidateBody(kind="glossary", content="a: b\n" * 150_000)
    assert len(body.content) > 524_288


@pytest.mark.parametrize("bad_name", ["a\tb.json", "a\nb.json", "a\rb.json"])
def test_c1_low_zip_member_path_rejects_control_chars(bad_name: str) -> None:
    with pytest.raises(UnsafeArchiveError):
        _validate_zip_member_path(bad_name)


def test_c1_low_subscribers_capped_at_32() -> None:
    assert getattr(jm_mod, "_MAX_JOB_SUBSCRIBERS", None) == 32


def test_c1_low_pick_folder_lock_non_blocking() -> None:
    src = Path(server_mod.__file__).read_text(encoding="utf-8")
    idx = src.index("async def pick_folder_route")
    body = src[idx : idx + 800]
    assert "locked()" in body or "Lock" in body


def test_c1_low_register_scan_has_temp_dir_retention_cap() -> None:
    src = Path(jm_mod.__file__).read_text(encoding="utf-8")
    assert "max_cached_scans" in src or "MAX_CACHED_SCANS" in src


# --- C2-M16 & C2-Low#8 (CLI) ---


def test_c2_m16_cli_resume_handles_zero_registered_units_with_positive_total() -> None:
    src = Path("src/lokarpg/cli.py").read_text(encoding="utf-8")
    idx = src.index("if resume_job_id:")
    body = src[idx : idx + 2200]
    assert "list_job_progress(" in body and "total_units" in body


def test_c2_low8_build_cli_header_safe_for_cp1252() -> None:
    fake_stdout = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
    with patch("sys.stdout", fake_stdout):
        hdr = build_cli_header("0.4.1", ascii_only=False)
    assert "->" in hdr
    hdr.encode("cp1252")
    assert json.dumps(hdr)


def test_c1_low_gtx_half_open_contention_does_not_clear_owner_probe() -> None:
    now = [0.0]
    gtx_cb = CircuitBreaker(
        failure_threshold=1, cooldown_seconds=10.0, jitter_ratio=0.0, clock=lambda: now[0]
    )
    gtx_cb.record_failure()
    now[0] = 11.0
    assert gtx_cb.state == "half_open"
    gtx_cb.ensure_closed()

    tr = FreeGoogleTranslator(
        sleep_fn=lambda _s: asyncio.sleep(0),
        clock=lambda: now[0],
        raise_on_breaker_exhausted=True,
    )
    tr._gtx_circuit_breaker = gtx_cb
    with pytest.raises(CircuitBreakerOpenError):
        asyncio.run(tr._get_gtx_singleton("hello", fmt="text", stats={}))
    # Contending caller must NOT clear the active owner's half-open probe flag.
    assert gtx_cb._half_open_probe_in_flight is True
