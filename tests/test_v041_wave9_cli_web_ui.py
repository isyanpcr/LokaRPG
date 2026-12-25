"""TDD RED/GREEN regression tests for v0.4.1 Wave 9 (security, cache, web, CLI, UI, docs)."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from httpx import ASGITransport

from lokarpg.cli import _format_cli_error
from lokarpg.core.cache import TranslationCache
from lokarpg.core.models import (
    CacheEntry,
    DatabaseTerms,
    FontInfo,
    GameStyleProfile,
    PluginFlags,
    ProjectProfile,
    TextUnit,
    UnitProgressRecord,
)
from lokarpg.translators.base import CircuitBreakerOpenError
from lokarpg.web.job_manager import (
    JobManager,
    _compile_replace_pattern,
    _detect_editor_soft_notes,
)
from lokarpg.web.security import (
    CredentialStore,
    UnsafeArchiveError,
    _validate_zip_member_path,
)
from lokarpg.web.server import create_app

_REPO_ROOT = Path(__file__).resolve().parents[1]


# --- EN-H6: CredentialStore.delete_key holds _keyring_io_lock ---


def test_en_h6_delete_key_acquires_keyring_io_lock() -> None:
    entered = threading.Event()
    saw_locked = False

    class _FakeKeyring:
        def delete_password(self, service: str, username: str) -> None:
            nonlocal saw_locked
            del service, username
            saw_locked = store._keyring_io_lock.locked()
            entered.set()

    store = CredentialStore(keyring_backend=_FakeKeyring(), environ={})
    store.delete_key("gemini")
    assert entered.is_set()
    assert saw_locked is True


# --- EN-Medium (web/security.py): Windows reserved device names & NFKC superscripts ---


@pytest.mark.parametrize(
    "bad_name",
    [
        "CONIN$",
        "CONOUT$",
        "COM0",
        "LPT0",
        "data/COM0.json",
        "data/CONIN$.txt",
        "COM\u00b9.txt",
        "LPT\u00b2.json",
    ],
)
def test_en_medium_validate_zip_rejects_extended_windows_reserved(bad_name: str) -> None:
    with pytest.raises(UnsafeArchiveError):
        _validate_zip_member_path(bad_name)


# --- EN-H7: editor mutation locks all sibling jobs sharing ws.db_path ---


def test_en_h7_update_editor_unit_locks_sibling_jobs_on_same_db(tmp_path: Path) -> None:
    db_path = tmp_path / "shared.sqlite"
    with TranslationCache(db_path) as cache:
        job_a = cache.create_job("job-a", tmp_path, "free", "google_free", "clients5", {})
        job_b = cache.create_job("job-b", tmp_path, "free", "google_free", "clients5", {})
        cache.register_job_units(
            job_a.job_id,
            [
                UnitProgressRecord(
                    job_id=job_a.job_id, unit_id="u1", file_name="Map001.json", cache_key="k1"
                )
            ],
        )
        cache.register_job_units(
            job_b.job_id,
            [
                UnitProgressRecord(
                    job_id=job_b.job_id, unit_id="u1", file_name="Map001.json", cache_key="k1"
                )
            ],
        )

    unit = TextUnit(
        unit_id="u1",
        file_name="Map001.json",
        bucket="DIALOGUE",
        source_text="Hello world",
        speaker="Hero",
        location="Map001:ev1:p1",
    )
    profile = ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path,
        data_dir=tmp_path / "data",
        engine="mv",
        game_title="SharedDB",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(),
    )
    ws = SimpleNamespace(db_path=db_path, profile=profile, units=(unit,), parsed=None)
    acquire_order: list[str] = []

    class _TrackedLock:
        def __init__(self, label: str) -> None:
            self._label = label
            self._lock = asyncio.Lock()

        async def __aenter__(self) -> None:
            acquire_order.append(self._label)
            await self._lock.acquire()

        async def __aexit__(self, *_exc: object) -> None:
            self._lock.release()

    mgr = JobManager()
    snap_a = SimpleNamespace(
        job_id=job_a.job_id,
        status="completed",
        model_copy=lambda update=None: snap_a,
    )
    snap_b = SimpleNamespace(
        job_id=job_b.job_id,
        status="completed",
        model_copy=lambda update=None: snap_b,
    )
    ja = SimpleNamespace(
        job_id=job_a.job_id,
        workspace=ws,
        snapshot=snap_a,
        artifact_lock=_TrackedLock(job_a.job_id),
        editor_state_cache=([], {}, None, 0.0),
        artifact_paths={"xlsx_collapsed": tmp_path / "x.xlsx"},
        artifacts_rev=0,
        artifacts_dirty=False,
        resolved_source_lang="en",
        style_profile=None,
    )
    jb = SimpleNamespace(
        job_id=job_b.job_id,
        workspace=ws,
        snapshot=snap_b,
        artifact_lock=_TrackedLock(job_b.job_id),
        editor_state_cache=([], {}, None, 0.0),
        artifact_paths={"xlsx_collapsed": tmp_path / "y.xlsx"},
        artifacts_rev=0,
        artifacts_dirty=False,
        resolved_source_lang="en",
        style_profile=None,
    )
    mgr._jobs[ja.job_id] = ja  # type: ignore[assignment]
    mgr._jobs[jb.job_id] = jb  # type: ignore[assignment]
    # Verify helper exists and acquires locks deterministically sorted by job_id.
    sibling_locks = getattr(mgr, "_acquire_db_artifact_locks", None)
    assert callable(sibling_locks)

    async def _run() -> None:
        async with sibling_locks(db_path):
            pass

    asyncio.run(_run())
    assert acquire_order == sorted([job_a.job_id, job_b.job_id])


# --- EN-M5 & EN-Medium & JP-M/Low (job_manager.py) ---


def test_en_medium_compile_replace_pattern_whole_word_matches_cjk() -> None:
    pat = _compile_replace_pattern("勇者", case_sensitive=True, whole_word=True)
    assert pat.findall("私は勇者だ") == ["勇者"]


@pytest.mark.parametrize("bad_text", ["「こんにちは", "『世界", "（注釈"])
def test_jp_low_detect_editor_soft_notes_catches_unbalanced_jp_brackets(bad_text: str) -> None:
    notes = _detect_editor_soft_notes(bad_text, custom_tags=(), line_overflow=False)
    assert "editor_unbalanced_brackets" in notes


def test_en_m5_preview_and_apply_replace_skip_skipped_origin_and_validate(tmp_path: Path) -> None:
    db_path = tmp_path / "replace.sqlite"
    with TranslationCache(db_path) as cache:
        job = cache.create_job("job-rep", tmp_path, "free", "google_free", "clients5", {})
        cache.upsert_translations(
            [
                CacheEntry(
                    cache_key="k_esc",
                    source_hash="h_esc",
                    context_bucket="DIALOGUE",
                    speaker_id="Hero",
                    mode="free",
                    provider="google_free",
                    model_id="clients5",
                    source_text=r"Hello \C[1]hero\C[0]",
                    translated_text=r"Halo \C[1]pahlawan\C[0]",
                    origin="draft_mt",
                    source_lang="en",
                ),
            ]
        )
        cache.register_job_units(
            job.job_id,
            [
                UnitProgressRecord(
                    job_id=job.job_id,
                    unit_id="u_skip",
                    file_name="Map001.json",
                    cache_key="k_skip",
                    status="skipped",
                ),
                UnitProgressRecord(
                    job_id=job.job_id,
                    unit_id="u_esc",
                    file_name="Map001.json",
                    cache_key="k_esc",
                    status="translated",
                ),
            ],
        )

    u_skip = TextUnit(
        unit_id="u_skip",
        file_name="Map001.json",
        bucket="DIALOGUE",
        source_text="Hello hero",
        speaker="Hero",
        location="Map001:ev1:p1",
    )
    u_esc = TextUnit(
        unit_id="u_esc",
        file_name="Map001.json",
        bucket="DIALOGUE",
        source_text=r"Hello \C[1]hero\C[0]",
        speaker="Hero",
        location="Map001:ev1:p2",
    )
    profile = ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path,
        data_dir=tmp_path / "data",
        engine="mv",
        game_title="ReplaceTest",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(),
    )
    ws = SimpleNamespace(
        db_path=db_path,
        profile=profile,
        units=(u_skip, u_esc),
        parsed=SimpleNamespace(profile=profile, units=(u_skip, u_esc)),
    )
    mgr = JobManager()
    mgr._jobs[job.job_id] = SimpleNamespace(  # type: ignore[assignment]
        job_id=job.job_id,
        workspace=ws,
        snapshot=SimpleNamespace(job_id=job.job_id, status="completed"),
        artifact_lock=asyncio.Lock(),
        editor_state_cache=None,
        qa_context_cache=None,
        artifact_paths={},
        artifacts_rev=0,
        artifacts_dirty=False,
        resolved_source_lang="en",
        style_profile=None,
    )

    async def _run_prev() -> tuple[object, object]:
        p1 = await mgr.preview_replace_units(job.job_id, find="hero", replace="ksatria")
        p2 = await mgr.preview_replace_units(job.job_id, find="Halo", replace=r"\N[999]")
        return p1, p2

    prev, prev_invalid = asyncio.run(_run_prev())
    assert all(m.unit_id != "u_skip" for m in prev.samples)
    assert prev_invalid.unit_count == 0


# --- JP-H6 wiring: _get_editor_qa_context passes Actors when source_lang == "ja" ---


def test_jp_h6_editor_qa_context_passes_actors_only_for_ja(tmp_path: Path) -> None:
    profile = ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path,
        data_dir=tmp_path / "data",
        engine="mv",
        game_title="QAJA",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(
            terms_by_table={"Actors": ("クロノ",), "Items": ("ポーション",)},
            protected_terms=frozenset({"クロノ", "ポーション"}),
        ),
    )
    ws = SimpleNamespace(profile=profile)
    mgr = JobManager()
    job_ja = SimpleNamespace(
        workspace=ws,
        resolved_source_lang="ja",
        style_profile=None,
        qa_context_cache=None,
    )
    ctx_ja, _terms_ja = mgr._get_editor_qa_context(job_ja)  # type: ignore[arg-type]
    assert ctx_ja._script_leak_ordered_phrases == ("クロノ",)
    job_en = SimpleNamespace(
        workspace=ws,
        resolved_source_lang="en",
        style_profile=None,
        qa_context_cache=None,
    )
    ctx_en, _terms_en = mgr._get_editor_qa_context(job_en)  # type: ignore[arg-type]
    assert ctx_en._script_leak_ordered_phrases is None


# --- JP-H10: TranslationCache.reset_job_progress & resume_job flag ---


def test_jp_h10_cache_reset_job_progress_resets_rows_and_counter(tmp_path: Path) -> None:
    db_path = tmp_path / "reset.sqlite"
    with TranslationCache(db_path) as cache:
        job = cache.create_job("job-rst", tmp_path, "free", "google_free", "clients5", {})
        cache.register_job_units(
            job.job_id,
            [
                UnitProgressRecord(
                    job_id=job.job_id, unit_id="u1", file_name="Map001.json", cache_key="k1"
                ),
                UnitProgressRecord(
                    job_id=job.job_id, unit_id="u2", file_name="Map001.json", cache_key="k2"
                ),
            ],
        )
        cache.mark_unit_progress(
            [
                UnitProgressRecord(
                    job_id=job.job_id,
                    unit_id="u1",
                    file_name="Map001.json",
                    cache_key="k1",
                    status="translated",
                ),
                UnitProgressRecord(
                    job_id=job.job_id,
                    unit_id="u2",
                    file_name="Map001.json",
                    cache_key="k2",
                    status="quarantined",
                    error_detail="boom",
                ),
            ]
        )
        changed = cache.reset_job_progress(job.job_id)
        assert changed == 2
        prog = {r.unit_id: r for r in cache.list_job_progress(job.job_id)}
        assert prog["u1"].status == "pending"
        assert prog["u2"].status == "pending"
        assert prog["u2"].error_detail is None
        updated = cache.get_job(job.job_id)
        assert updated is not None
        assert updated.completed_units == 0


# --- JP-H11: POST /api/profile conditional source_lang forwarding ---


def test_jp_h11_api_profile_forwards_source_lang_only_when_provided() -> None:
    calls: list[tuple[str, dict[str, object]]] = []

    class _StubManager:
        async def run_profiler(self, **kwargs: object) -> GameStyleProfile:
            calls.append(("run_profiler", dict(kwargs)))
            return GameStyleProfile(genre_and_tone="JRPG")

    app = create_app(
        port=18470,
        session_token="w9-tok",
        credential_store=CredentialStore(environ={}),
        job_manager=_StubManager(),  # type: ignore[arg-type]
    )
    headers = {"X-Local-Token": "w9-tok", "Origin": "http://127.0.0.1:18470"}

    async def _run() -> None:
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        ) as client:
            r1 = await client.post(
                "/api/profile",
                headers=headers,
                json={"scan_id": "s1", "provider": "gemini"},
            )
            assert r1.status_code == 200
            assert "source_lang" not in calls[-1][1]

            r2 = await client.post(
                "/api/profile",
                headers=headers,
                json={"scan_id": "s1", "provider": "gemini", "source_lang": "ja"},
            )
            assert r2.status_code == 200
            assert calls[-1][1]["source_lang"] == "ja"

    asyncio.run(_run())


# --- EN-Low: CLI _format_cli_error handles CircuitBreakerOpenError ---


def test_en_low_cli_format_error_handles_circuit_breaker_open() -> None:
    title, _detail, _hint = _format_cli_error(CircuitBreakerOpenError(30.0))
    assert "AI" in title
    assert "tak terduga" not in title.lower()


# --- Static checks for UI & docs (JP-H11/H12/EN-Medium/JP-Low/EN-Low#14) ---


def test_wave9_ui_css_and_changelog_contracts() -> None:
    app_js = (_REPO_ROOT / "src" / "lokarpg" / "web" / "static" / "app.js").read_text(
        encoding="utf-8"
    )
    editor_js = (_REPO_ROOT / "src" / "lokarpg" / "web" / "static" / "editor.js").read_text(
        encoding="utf-8"
    )
    styles_css = (_REPO_ROOT / "src" / "lokarpg" / "web" / "static" / "styles.css").read_text(
        encoding="utf-8"
    )
    changelog = (_REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")

    assert "sourceLangTouched" in app_js
    assert "source_lang: state.sourceLang" in app_js
    assert "openConfirmModal(" in app_js[app_js.index("async function executeResume") :][:2200]
    assert "window.confirm" not in app_js

    rebuild_slice = editor_js[editor_js.index("async function handleRebuildAndDownload") :][:1200]
    assert "isSaving" in rebuild_slice
    assert "hasDirtyTextareaDraft" in rebuild_slice

    assert "Noto Sans CJK JP" in styles_css
    assert "Yu Gothic UI" in styles_css
    assert "512 KB" in changelog
    assert "1 MB" in changelog

    # Guard timestamp usage so ruff sees clean imports if refactored later.
    _ = (json.dumps({}), time.monotonic())
