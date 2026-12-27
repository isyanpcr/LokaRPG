"""Wave G3a v0.4.7 TDD tests: backend security, credentials, editor quarantine, and API wiring."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from lokarpg.core.cache import (
    CacheEntry,
    TranslationCache,
    UnitProgressRecord,
    hash_source_text,
)
from lokarpg.core.models import (
    DatabaseTerms,
    EditorUnitItem,
    FontInfo,
    LogicScanReport,
    ParsedProject,
    PluginFlags,
    ProjectProfile,
    TextUnit,
)
from lokarpg.core.qa import check_unit_qa
from lokarpg.translators.ai_client import (
    AIProviderConfig,
    fetch_openai_compat_models,
    is_local_base_url,
)
from lokarpg.translators.ai_client import (
    test_provider_api_key as run_test_provider_api_key,
)
from lokarpg.web.job_manager import JobManager, _JobTelemetry
from lokarpg.web.security import _SECURITY_HEADERS, CredentialStore
from lokarpg.web.server import create_app


def _make_minimal_game(tmp_path: Path, *, engine: str = "mz") -> Path:
    data_dir = tmp_path / ("www/data" if engine == "mv" else "data")
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "System.json").write_text(
        json.dumps({"gameTitle": "Wave3aTest", "currencyUnit": "G"}),
        encoding="utf-8",
    )
    (data_dir / "MapInfos.json").write_text(
        json.dumps([None, {"id": 1, "name": "Town"}]),
        encoding="utf-8",
    )
    (data_dir / "Map001.json").write_text(
        json.dumps(
            {
                "events": [
                    None,
                    {
                        "id": 1,
                        "name": "EV001",
                        "pages": [
                            {
                                "list": [
                                    {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, "Hero"]},
                                    {"code": 401, "indent": 0, "parameters": ["Hello world!"]},
                                    {"code": 0, "indent": 0, "parameters": []},
                                ]
                            }
                        ],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    return tmp_path


# --- 0. Minor 2b micro-fix: forbidden_words_id.yaml QA pattern for laman ---


def test_microfix_forbidden_qa_allows_laman_istana_and_flags_laman_web() -> None:
    u_istana = TextUnit(
        unit_id="u1",
        file_name="Map001.json",
        location="Map001:ev1:0",
        bucket="DIALOGUE",
        speaker="Hero",
        source_text="Meet me at the palace courtyard.",
    )
    u_web = TextUnit(
        unit_id="u2",
        file_name="Map001.json",
        location="Map001:ev1:1",
        bucket="DIALOGUE",
        speaker="Hero",
        source_text="Open the official website.",
    )
    flags_istana = [iss.code for iss in check_unit_qa(u_istana, "Temui aku di laman istana.")]
    flags_web = [iss.code for iss in check_unit_qa(u_web, "Buka laman resmi kami.")]
    assert "qa_forbidden_word" not in flags_istana
    assert "qa_forbidden_word" in flags_web


# --- 1 & 2. F-01 & F-02: MissingCredentialError & resume after auth pause ---


@pytest.mark.anyio
async def test_f02_missing_credential_returns_400_with_error_code(tmp_path: Path) -> None:
    from lokarpg.web.job_manager import MissingCredentialError

    game_dir = _make_minimal_game(tmp_path)
    store = CredentialStore(keyring_backend=None, environ={})
    jm = JobManager(credential_store=store)
    app = create_app(job_manager=jm, credential_store=store, session_token="tok-3a")
    headers = {"X-Local-Token": "tok-3a"}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        scan_resp = await client.post(
            "/api/scan",
            headers=headers,
            json={"project_path": str(game_dir)},
        )
        assert scan_resp.status_code == 200
        scan_id = scan_resp.json()["scan_id"]

        with pytest.raises(MissingCredentialError):
            jm._build_ai_config("gemini", None, None)

        start_resp = await client.post(
            "/api/jobs",
            headers=headers,
            json={"scan_id": scan_id, "mode": "ai", "provider": "gemini"},
        )
        assert start_resp.status_code == 400
        data = start_resp.json()
        assert data.get("error_code") == "missing_credential"
        assert "kunci api" in data.get("detail", "").lower()


@pytest.mark.anyio
async def test_f01_resume_paused_auth_error_accepts_new_api_key(tmp_path: Path) -> None:
    game_dir = _make_minimal_game(tmp_path)
    store = CredentialStore(keyring_backend=None, environ={})
    store.set_key("gemini", "sk-old-bad-key", persist="session")
    jm = JobManager(credential_store=store)
    app = create_app(job_manager=jm, credential_store=store, session_token="tok-3a")
    headers = {"X-Local-Token": "tok-3a"}

    ws_summary = await jm.register_scan(project_path=game_dir)
    ws = jm._get_workspace(ws_summary.scan_id)
    pause_ev = asyncio.Event()
    cancel_ev = asyncio.Event()
    snap = SimpleNamespace(
        job_id="job-auth-paused",
        status="paused",
        pause_reason="auth_error",
        error="HTTP 401 Unauthorized",
        mode="ai",
        provider="gemini",
        model_id="gemini-2.5-flash",
        billing_tier="free",
        style_register=None,
        source_lang="auto",
        resolved_source_lang="en",
        phase="ai_translate",
        phase_detail="",
        completed_units=0,
        total_units=1,
        translated_units=0,
        quarantined_units=0,
        skipped_units=0,
        cache_hits=0,
        retries=0,
        progress_percent=0,
        ai_units=1,
        free_units=0,
        free_engine="google_free",
        artifacts_dirty=False,
    )
    from lokarpg.core.models import JobSnapshot

    real_snap = JobSnapshot(
        job_id="job-auth-paused",
        scan_id=ws.scan_id,
        mode="ai",
        provider="gemini",
        model_id="gemini-2.5-flash",
        status="paused",
        pause_reason="auth_error",
        error="HTTP 401 Unauthorized",
        total_units=1,
    )
    del snap
    fake_job = SimpleNamespace(
        snapshot=real_snap,
        workspace=ws,
        mode="ai",
        free_engine="google_free",
        provider="gemini",
        model_id="gemini-2.5-flash",
        base_url=None,
        billing_tier="free",
        register=None,
        temperature=0.2,
        extra_params={},
        source_lang="auto",
        resolved_source_lang="en",
        source_lang_reset_pending=False,
        style_profile=None,
        profile_is_synthetic_custom=False,
        backend_dirty=False,
        pending_resume_config=None,
        pause_event=pause_ev,
        cancel_event=cancel_ev,
        cancel_flag=SimpleNamespace(is_set=lambda: False),
        _error_pause_pending=True,
        subscribers=set(),
        events=[],
        telemetry=_JobTelemetry(),
        started_monotonic=0.0,
        last_running_elapsed=0.0,
    )
    jm._jobs["job-auth-paused"] = fake_job  # type: ignore[assignment]

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        resp = await client.post(
            "/api/jobs/job-auth-paused/resume",
            headers=headers,
            json={"api_key": "sk-fresh-valid-key"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "running"
        assert store.get_key("gemini") is not None
        assert store.get_key("gemini").get_secret_value() == "sk-fresh-valid-key"
        assert fake_job.backend_dirty is True
        assert pause_ev.is_set() is True


# --- 3. F-03: EditorUnitItem.quarantine_reason & status="quarantined" ---


@pytest.mark.anyio
async def test_f03_editor_unit_exposes_quarantine_reason_and_filters_quarantined(
    tmp_path: Path,
) -> None:
    game_dir = _make_minimal_game(tmp_path)
    store = CredentialStore(keyring_backend=None, environ={})
    jm = JobManager(credential_store=store)
    ws_summary = await jm.register_scan(project_path=game_dir)
    ws = jm._get_workspace(ws_summary.scan_id)
    unit = ws.parsed.units[0]

    with TranslationCache(ws.db_path) as cache:
        cache.create_job(
            "job-q1",
            project_root=ws.project_root,
            mode="ai",
            provider="gemini",
            model_id="gemini-2.5-flash",
            total_units=1,
        )
        cache.register_job_units(
            "job-q1",
            [
                UnitProgressRecord(
                    job_id="job-q1",
                    unit_id=unit.unit_id,
                    file_name=unit.file_name,
                    cache_key="",
                    status="quarantined",
                    error_detail="placeholder_mismatch: missing \\N[1]",
                )
            ],
        )

    from lokarpg.core.models import JobSnapshot

    fake_job = SimpleNamespace(
        snapshot=JobSnapshot(
            job_id="job-q1",
            scan_id=ws.scan_id,
            mode="ai",
            provider="gemini",
            model_id="gemini-2.5-flash",
            status="completed",
            total_units=1,
            quarantined_units=1,
        ),
        workspace=ws,
        resolved_source_lang="en",
        style_profile=None,
        custom_qa_rules=None,
        editor_state_cache=None,
        editor_map_names_cache=None,
        editor_summary_cache=None,
        editor_undo_stack=[],
        artifact_lock=asyncio.Lock(),
    )
    jm._jobs["job-q1"] = fake_job  # type: ignore[assignment]

    res = await jm.list_editor_units("job-q1", status="quarantined")
    assert res.total_filtered == 1
    assert len(res.units) == 1
    item = res.units[0]
    assert isinstance(item, EditorUnitItem)
    assert item.status == "quarantined"
    assert item.quarantine_reason == "placeholder_mismatch: missing \\N[1]"


# --- 4. F-04: saved openai_compat key isolation & non-loopback HTTPS enforcement ---


@pytest.mark.anyio
async def test_f04_saved_openai_compat_key_not_leaked_to_custom_base_url() -> None:
    seen_auth: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get("authorization"))
        return httpx.Response(200, json={"data": [{"id": "custom-m1"}]})

    store = CredentialStore(keyring_backend=None, environ={})
    store.set_key("openai_compat", "sk-saved-openai-secret", persist="session")
    mock_transport = httpx.MockTransport(handler)
    jm = JobManager(credential_store=store, transport=mock_transport)
    app = create_app(
        job_manager=jm,
        credential_store=store,
        session_token="tok-f04",
        transport=mock_transport,
    )
    headers = {"X-Local-Token": "tok-f04"}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        r_models = await client.post(
            "/api/providers/models",
            headers=headers,
            json={"provider": "openai_compat", "base_url": "https://untrusted.example.com/v1"},
        )
        assert r_models.status_code == 200
        assert seen_auth[-1] is None

        r_test = await client.post(
            "/api/credentials/test",
            headers=headers,
            json={"provider": "openai_compat", "base_url": "https://untrusted.example.com/v1"},
        )
        assert r_test.status_code == 200
        assert r_test.json()["valid"] is False
        assert "sk-saved-openai-secret" not in str(seen_auth)


@pytest.mark.anyio
async def test_f04_non_loopback_http_rejected_when_authorization_present() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"id": "m1"}]})

    mock_transport = httpx.MockTransport(handler)

    # Non-loopback LAN http:// WITH API key must be rejected.
    res_models = await fetch_openai_compat_models(
        "http://192.168.1.50:1234/v1",
        "sk-lan-secret",
        transport=mock_transport,
    )
    assert res_models["ok"] is False
    assert "https" in res_models["detail"].lower()

    res_test = await run_test_provider_api_key(
        "openai_compat",
        "sk-lan-secret",
        base_url="http://192.168.1.50:1234/v1",
        transport=mock_transport,
    )
    assert res_test["valid"] is False
    assert "https" in res_test["detail"].lower()

    with pytest.raises(ValidationError, match="https"):
        AIProviderConfig(
            provider="openai_compat",
            model_id="local-m",
            api_key=SecretStr("sk-lan-secret"),
            base_url="http://192.168.1.50:1234/v1",
        )

    # Loopback http://127.0.0.1 WITH API key remains allowed.
    ok_loopback = await fetch_openai_compat_models(
        "http://127.0.0.1:1234/v1",
        "sk-local-ok",
        transport=mock_transport,
    )
    assert ok_loopback["ok"] is True


# --- 5. F-17: Default CSP header & Sec-Fetch-Site: cross-site rejection ---


@pytest.mark.anyio
async def test_f17_default_csp_and_sec_fetch_site_cross_site_rejected() -> None:
    assert "Content-Security-Policy" in _SECURITY_HEADERS
    assert "frame-ancestors 'none'" in _SECURITY_HEADERS["Content-Security-Policy"]

    store = CredentialStore(keyring_backend=None, environ={})
    jm = JobManager(credential_store=store)
    app = create_app(job_manager=jm, credential_store=store, session_token="tok-f17")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        ok_resp = await client.get("/api/providers", headers={"X-Local-Token": "tok-f17"})
        assert ok_resp.status_code == 200
        assert "frame-ancestors 'none'" in ok_resp.headers.get("content-security-policy", "")

        cross = await client.get(
            "/api/providers",
            headers={"X-Local-Token": "tok-f17", "Sec-Fetch-Site": "cross-site"},
        )
        assert cross.status_code == 403


# --- 6. F-18: _evict_old_scans protects _workspaces under _lifecycle_lock ---


def test_f18_evict_old_scans_pops_under_lock_and_cleans_up_outside_lock() -> None:
    store = CredentialStore(keyring_backend=None, environ={})
    jm = JobManager(credential_store=store)
    jm.max_cached_scans = 1

    pop_lock_states: list[bool] = []
    cleanup_lock_states: list[bool] = []

    class _TrackingDict(dict):
        def pop(self, *args, **kwargs):
            import threading

            held: list[bool] = []

            def _probe() -> None:
                got = jm._lifecycle_lock.acquire(blocking=False)
                if got:
                    jm._lifecycle_lock.release()
                held.append(not got)

            t = threading.Thread(target=_probe)
            t.start()
            t.join(timeout=5.0)
            assert not t.is_alive()
            pop_lock_states.append(held[0])
            return super().pop(*args, **kwargs)

    class _TrackingTempDir:
        def cleanup(self) -> None:
            import threading

            held: list[bool] = []

            def _probe() -> None:
                got = jm._lifecycle_lock.acquire(blocking=False)
                if got:
                    jm._lifecycle_lock.release()
                held.append(not got)

            t = threading.Thread(target=_probe)
            t.start()
            t.join(timeout=5.0)
            assert not t.is_alive()
            cleanup_lock_states.append(held[0])

    jm._workspaces = _TrackingDict()
    jm._workspaces["scan-old"] = SimpleNamespace(  # type: ignore[assignment]
        scan_id="scan-old", temp_dir=_TrackingTempDir(), db_path=Path("scan-old.db")
    )
    jm._workspaces["scan-new"] = SimpleNamespace(  # type: ignore[assignment]
        scan_id="scan-new", temp_dir=None, db_path=Path("scan-new.db")
    )

    jm._evict_old_scans(keep_scan_id="scan-new")
    assert "scan-old" not in jm._workspaces
    assert "scan-new" in jm._workspaces
    assert pop_lock_states == [True]
    assert cleanup_lock_states == [False]


# --- 7. F-20: is_local_base_url trailing dot & _parse_ip_literal consistency ---


def test_f20_is_local_base_url_handles_trailing_dot_and_alt_ipv4() -> None:
    assert is_local_base_url("http://localhost.:11434/v1") is True
    assert is_local_base_url("http://localhost.localdomain:1234/v1") is True
    assert is_local_base_url("http://2130706433:1234/v1") is True  # 127.0.0.1 decimal
    assert is_local_base_url("http://0x7f000001:1234/v1") is True  # 127.0.0.1 hex
    assert is_local_base_url("http://2852039166/latest/meta-data") is False  # 169.254.169.254


# --- 8. F-07: pause_job cancels pending chrome_bridge batch ---


def test_f07_pause_job_cancels_pending_chrome_bridge() -> None:
    from lokarpg.core.models import JobSnapshot

    store = CredentialStore(keyring_backend=None, environ={})
    jm = JobManager(credential_store=store)
    bridge = MagicMock()
    pause_ev = asyncio.Event()
    pause_ev.set()
    fake_job = SimpleNamespace(
        snapshot=JobSnapshot(
            job_id="job-chrome-1",
            scan_id="scan-1",
            mode="free",
            provider="chrome_builtin",
            model_id="chrome-translator-api",
            status="running",
            total_units=5,
        ),
        pause_event=pause_ev,
        chrome_bridge=bridge,
        subscribers=set(),
        events=[],
        telemetry=_JobTelemetry(),
        started_monotonic=0.0,
        last_running_elapsed=0.0,
    )
    jm._jobs["job-chrome-1"] = fake_job  # type: ignore[assignment]

    jm.pause_job("job-chrome-1")
    assert not pause_ev.is_set()
    bridge.cancel_pending.assert_called_once()


# --- 9. F-19: /api/estimate forwards base_url & fallback_chain max 5 copy ---


@pytest.mark.anyio
async def test_f19_estimate_forwards_base_url_and_fallback_chain_max5_copy(
    tmp_path: Path,
) -> None:
    game_dir = _make_minimal_game(tmp_path)
    store = CredentialStore(keyring_backend=None, environ={})
    jm = JobManager(credential_store=store)
    app = create_app(job_manager=jm, credential_store=store, session_token="tok-f19")
    headers = {"X-Local-Token": "tok-f19"}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        scan_resp = await client.post(
            "/api/scan",
            headers=headers,
            json={"project_path": str(game_dir)},
        )
        scan_id = scan_resp.json()["scan_id"]

        est_resp = await client.post(
            "/api/estimate",
            headers=headers,
            json={
                "scan_id": scan_id,
                "mode": "ai",
                "provider": "openai_compat",
                "model": "local-llm",
                "base_url": "http://127.0.0.1:1234/v1",
            },
        )
        assert est_resp.status_code == 200
        assert est_resp.json()["min_usd"] == 0.0
        assert est_resp.json()["max_usd"] == 0.0

        # Submitting 6 fallback_chain entries must return 422 mentioning maks/maksimal 5.
        too_many = [{"provider": "gemini", "model": "gemini-2.5-flash"} for _ in range(6)]
        bad_resp = await client.post(
            "/api/jobs",
            headers=headers,
            json={
                "scan_id": scan_id,
                "mode": "ai",
                "provider": "gemini",
                "fallback_chain": too_many,
            },
        )
        assert bad_resp.status_code == 422
        detail = bad_resp.json()["detail"].lower()
        assert "5" in detail and "cadangan" in detail


# --- 10. F-26: reset_editor_unit & apply_replace_units forward custom_tags & enable_mz_slug ---


@pytest.mark.anyio
async def test_f26_reset_and_replace_forward_custom_tags_and_enable_mz_slug(
    tmp_path: Path,
) -> None:
    game_dir = _make_minimal_game(tmp_path, engine="mv")
    unit = TextUnit(
        unit_id="u-mv-1",
        file_name="Map001.json",
        location="Map001:ev1:0",
        bucket="DIALOGUE",
        speaker="Hero",
        source_text="<MYTAG>Hello [slug_like]",
    )
    profile = ProjectProfile(
        project_root=game_dir,
        app_root=game_dir / "www",
        data_dir=game_dir / "www/data",
        engine="mv",
        game_title="MVCustom",
        plugins=PluginFlags(custom_text_macros=("MYTAG",)),
        font=FontInfo(),
        database=DatabaseTerms(),
    )
    parsed = ParsedProject(profile=profile, logic_scan=LogicScanReport(), units=(unit,))
    db_path = game_dir / ".lokarpg" / "cache.sqlite"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    ws = SimpleNamespace(
        scan_id="scan-mv",
        project_root=game_dir,
        profile=profile,
        parsed=parsed,
        db_path=db_path,
        work_dir=db_path.parent,
    )

    store = CredentialStore(keyring_backend=None, environ={})
    jm = JobManager(credential_store=store)
    from lokarpg.core.models import JobSnapshot

    job = SimpleNamespace(
        snapshot=JobSnapshot(
            job_id="job-mv",
            scan_id="scan-mv",
            mode="ai",
            provider="gemini",
            model_id="gemini-2.5-flash",
            status="completed",
            total_units=1,
            translated_units=1,
        ),
        workspace=ws,
        resolved_source_lang="en",
        style_profile=None,
        custom_qa_rules=None,
        editor_state_cache=None,
        editor_map_names_cache={},
        editor_summary_cache=None,
        editor_undo_stack=[],
        artifact_lock=asyncio.Lock(),
        artifact_paths={},
        subscribers=set(),
        telemetry=_JobTelemetry(),
        qa_context_cache=None,
    )
    jm._jobs["job-mv"] = job  # type: ignore[assignment]

    with TranslationCache(db_path) as cache:
        cache.create_job(
            "job-mv",
            project_root=game_dir,
            mode="ai",
            provider="gemini",
            model_id="gemini-2.5-flash",
            total_units=1,
        )
        cache.upsert_translations(
            [
                CacheEntry(
                    cache_key="k-mv-1",
                    source_hash=hash_source_text(unit.source_text),
                    source_text=unit.source_text,
                    translated_text="<MYTAG>Halo [slug_like]",
                    mode="ai",
                    provider="gemini",
                    model_id="gemini-2.5-flash",
                    context_bucket=unit.bucket,
                    speaker_id=unit.speaker,
                    origin="ai_cerdas",
                    source_lang="en",
                )
            ]
        )
        cache.register_job_units(
            "job-mv",
            [
                UnitProgressRecord(
                    job_id="job-mv",
                    unit_id=unit.unit_id,
                    file_name=unit.file_name,
                    cache_key="k-mv-1",
                    status="translated",
                )
            ],
        )

    # 1) Replace in MV engine: [slug_like] is plain text in MV (enable_mz_slug=False),
    # while <MYTAG> is a custom tag and must be preserved and validated with custom_tags.
    res_rep = await jm.apply_replace_units(
        "job-mv",
        find="slug_like",
        replace="ganti_mv",
    )
    assert res_rep.updated_count == 1
    assert res_rep.skipped_invalid == 0

    # 2) Reset single unit forwards custom_tags and enable_mz_slug_macros=False to QA.
    await jm.list_editor_units("job-mv")
    seen_qa_kwargs: list[dict[str, object]] = []
    import lokarpg.web.job_manager as jm_mod

    orig_check_qa = jm_mod.check_unit_qa

    def _spy_check_qa(*args, **kwargs):
        seen_qa_kwargs.append(dict(kwargs))
        return orig_check_qa(*args, **kwargs)

    with patch.object(jm_mod, "check_unit_qa", side_effect=_spy_check_qa):
        await jm.reset_editor_unit("job-mv", unit.unit_id)

    assert seen_qa_kwargs
    assert seen_qa_kwargs[-1].get("custom_tags") == ("MYTAG",)
    assert seen_qa_kwargs[-1].get("enable_mz_slug_macros") is False
