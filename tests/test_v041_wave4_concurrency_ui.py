from __future__ import annotations

import asyncio
import re
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from lokarpg.core import builder as builder_mod
from lokarpg.core.builder import build_patch_zip
from lokarpg.core.cache import TranslationCache
from lokarpg.core.custom_rules import CustomQARules
from lokarpg.core.models import (
    GameStyleProfile,
    GlossaryTerm,
)
from lokarpg.core.validator import validate_translation
from lokarpg.engines.rm_json import inspector, parser
from lokarpg.engines.rm_json.inspector import EncryptedOrCorruptDataError
from lokarpg.web.job_manager import JobManager
from lokarpg.web.security import CredentialStore

REPO_ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = REPO_ROOT / "src" / "lokarpg" / "web"
STYLES_CSS = WEB_DIR / "static" / "styles.css"
INDEX_HTML = WEB_DIR / "templates" / "index.html"
APP_JS = WEB_DIR / "static" / "app.js"
EDITOR_JS = WEB_DIR / "static" / "editor.js"
FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures" / "sample_mv_game"


def _copy_fixture_game(dst_root: Path) -> Path:
    src_data = FIXTURE_ROOT / "www" / "data"
    dst_www = dst_root / "www"
    (dst_www / "data").mkdir(parents=True, exist_ok=True)
    (dst_www / "js" / "plugins").mkdir(parents=True, exist_ok=True)
    (dst_www / "fonts").mkdir(parents=True, exist_ok=True)
    for src_file in src_data.glob("*.json"):
        (dst_www / "data" / src_file.name).write_bytes(src_file.read_bytes())
    for rel in (Path("js") / "plugins.js", Path("fonts") / "gamefont.css"):
        src_p = FIXTURE_ROOT / "www" / rel
        if src_p.is_file():
            (dst_www / rel).write_bytes(src_p.read_bytes())
    return dst_root


def _make_alias_db_path(path: Path) -> Path:
    # Build a distinct Path spelling that resolves to the same SQLite file via abspath/normcase
    # so Path == Path evaluates False even on case-insensitive WindowsPath.
    return path.parent / "sub" / ".." / path.name


def _make_fake_sibling_pair(tmp_path: Path) -> tuple[JobManager, Path, object, object]:
    game_root = _copy_fixture_game(tmp_path / "SampleGame")
    db_a = game_root / ".lokarpg" / "cache.sqlite"
    db_a.parent.mkdir(parents=True, exist_ok=True)
    db_b = _make_alias_db_path(db_a)
    profile = inspector.inspect_project(game_root)
    parsed = parser.extract_project(profile)

    jm = JobManager(transport=httpx.MockTransport(lambda req: httpx.Response(200, json=["halo"])))
    from lokarpg.web.job_manager import _JobTelemetry

    ws_a = SimpleNamespace(
        project_root=game_root,
        db_path=db_a,
        parsed=parsed,
        profile=parsed.profile,
        items=[],
        summary=None,
    )
    ws_b = SimpleNamespace(
        project_root=game_root,
        db_path=db_b,
        parsed=parsed,
        profile=parsed.profile,
        items=[],
        summary=None,
    )

    from lokarpg.core.models import JobSnapshot

    snap_a = JobSnapshot(
        job_id="job-a",
        scan_id="scan-a",
        status="completed",
        mode="free",
        provider="google_free",
        model_id="clients5+gtx",
        artifacts_ready=True,
        artifacts_dirty=False,
    )
    snap_b = JobSnapshot(
        job_id="job-b",
        scan_id="scan-b",
        status="completed",
        mode="free",
        provider="google_free",
        model_id="clients5+gtx",
        artifacts_ready=True,
        artifacts_dirty=False,
    )
    job_a = SimpleNamespace(
        snapshot=snap_a,
        workspace=ws_a,
        artifact_dir=tmp_path / "art-a",
        artifact_paths={},
        artifact_lock=asyncio.Lock(),
        editor_state_cache=([], {}, None, 100),
        editor_undo_stack=[],
        summary=None,
        resolved_source_lang="en",
        source_lang="en",
        style_profile=None,
        profile_is_synthetic_custom=False,
        custom_qa_rules=None,
        qa_context_cache=None,
        telemetry=_JobTelemetry(),
        cancel_flag=threading.Event(),
        cancel_event=asyncio.Event(),
        subscribers=set(),
        backend_dirty=False,
        pending_resume_config=None,
        pause_event=threading.Event(),
    )
    job_b = SimpleNamespace(
        snapshot=snap_b,
        workspace=ws_b,
        artifact_dir=tmp_path / "art-b",
        artifact_paths={},
        artifact_lock=asyncio.Lock(),
        editor_state_cache=([], {}, None, 100),
        editor_undo_stack=[],
        summary=None,
        resolved_source_lang="en",
        source_lang="en",
        style_profile=None,
        profile_is_synthetic_custom=False,
        custom_qa_rules=None,
        qa_context_cache=None,
        telemetry=_JobTelemetry(),
        cancel_flag=threading.Event(),
        cancel_event=asyncio.Event(),
        subscribers=set(),
        backend_dirty=False,
        pending_resume_config=None,
        pause_event=threading.Event(),
    )
    jm._jobs["job-a"] = job_a  # type: ignore[assignment]
    jm._jobs["job-b"] = job_b  # type: ignore[assignment]
    return jm, game_root, job_a, job_b


# --- 1. Backend Concurrency (H5 & M2) ---


def test_h5_mark_artifacts_dirty_normalizes_windows_path_case(tmp_path: Path) -> None:
    jm, _, job_a, job_b = _make_fake_sibling_pair(tmp_path)
    assert job_a.workspace.db_path != job_b.workspace.db_path  # type: ignore[attr-defined]
    jm._mark_artifacts_dirty(job_a)  # type: ignore[arg-type]
    assert job_a.snapshot.artifacts_dirty is True  # type: ignore[attr-defined]
    assert job_b.snapshot.artifacts_dirty is True  # type: ignore[attr-defined]


@pytest.mark.anyio
async def test_h5_import_xlsx_normalizes_path_and_invalidates_sibling_editor_cache(
    tmp_path: Path,
) -> None:
    jm, _, job_a, job_b = _make_fake_sibling_pair(tmp_path)
    assert job_a.workspace.db_path != job_b.workspace.db_path  # type: ignore[attr-defined]

    with patch("lokarpg.web.job_manager.import_review_xlsx", return_value=2):
        imported = await jm.import_xlsx_for_job("job-a", b"dummy")
    assert imported == 2
    assert job_a.editor_state_cache is None  # type: ignore[attr-defined]
    assert job_b.editor_state_cache is None  # type: ignore[attr-defined]
    assert job_a.snapshot.artifacts_dirty is True  # type: ignore[attr-defined]
    assert job_b.snapshot.artifacts_dirty is True  # type: ignore[attr-defined]


def test_h5_build_artifacts_sync_does_not_clear_concurrent_dirty_flag(tmp_path: Path) -> None:
    jm, _, job_a, job_b = _make_fake_sibling_pair(tmp_path)
    original_build_patch = builder_mod.build_patch_zip

    def _mutate_mid_build(*args: object, **kwargs: object) -> object:
        # Simulate sibling job mutating DB and marking job_b dirty while job_b is packaging.
        jm._mark_artifacts_dirty(job_a)  # type: ignore[arg-type]
        return original_build_patch(*args, **kwargs)  # type: ignore[arg-type]

    with (
        patch("lokarpg.web.job_manager.build_patch_zip", side_effect=_mutate_mid_build),
        TranslationCache(job_b.workspace.db_path) as cache,  # type: ignore[attr-defined]
    ):
        jm._build_artifacts_sync(job_b, cache=cache)  # type: ignore[arg-type]

    assert job_b.snapshot.artifacts_ready is True  # type: ignore[attr-defined]
    assert job_b.snapshot.artifacts_dirty is True  # type: ignore[attr-defined]


@pytest.mark.anyio
async def test_h5_editor_mutations_invalidate_sibling_editor_cache(tmp_path: Path) -> None:
    jm, _, job_a, job_b = _make_fake_sibling_pair(tmp_path)
    eligible = [
        u
        for u in job_a.workspace.parsed.units  # type: ignore[attr-defined]
        if not u.protected_logic and not u.unsupported
    ]
    assert eligible
    unit = eligible[0]

    # Seed editor_state_cache via list_editor_units on both sibling jobs.
    job_a.editor_state_cache = None  # type: ignore[attr-defined]
    job_b.editor_state_cache = None  # type: ignore[attr-defined]
    await jm.list_editor_units("job-a")
    await jm.list_editor_units("job-b")
    assert job_a.editor_state_cache is not None  # type: ignore[attr-defined]
    assert job_b.editor_state_cache is not None  # type: ignore[attr-defined]

    # update_editor_unit on job-a must invalidate job-b's cache.
    await jm.update_editor_unit("job-a", unit.unit_id, "Halo pahlawan!")
    assert job_b.editor_state_cache is None  # type: ignore[attr-defined]

    # Re-seed job-b and run reset_editor_unit on job-a.
    await jm.list_editor_units("job-b")
    assert job_b.editor_state_cache is not None  # type: ignore[attr-defined]
    await jm.reset_editor_unit("job-a", unit.unit_id)
    assert job_b.editor_state_cache is None  # type: ignore[attr-defined]

    # Re-seed job-b and run apply_replace_units on job-a.
    await jm.update_editor_unit("job-a", unit.unit_id, "Halo dunia")
    await jm.list_editor_units("job-b")
    assert job_b.editor_state_cache is not None  # type: ignore[attr-defined]
    res = await jm.apply_replace_units("job-a", find="dunia", replace="desa", scope="all")
    assert res.updated_count >= 1
    assert job_b.editor_state_cache is None  # type: ignore[attr-defined]

    # Re-seed job-b and run undo_editor_batch on job-a.
    await jm.list_editor_units("job-b")
    assert job_b.editor_state_cache is not None  # type: ignore[attr-defined]
    undo_res = await jm.undo_editor_batch("job-a")
    assert undo_res.affected_count >= 1
    assert job_b.editor_state_cache is None  # type: ignore[attr-defined]

    # Re-seed job-b and run reset_editor_units on job-a.
    await jm.list_editor_units("job-b")
    assert job_b.editor_state_cache is not None  # type: ignore[attr-defined]
    bulk_reset = await jm.reset_editor_units("job-a", scope="all")
    assert bulk_reset.affected_count >= 1
    assert job_b.editor_state_cache is None  # type: ignore[attr-defined]


def test_m2_resume_job_running_without_override_is_safe_noop(tmp_path: Path) -> None:
    jm, _, job_a, _ = _make_fake_sibling_pair(tmp_path)
    job_a.mode = "ai"  # type: ignore[attr-defined]
    job_a.free_engine = "google_free"  # type: ignore[attr-defined]
    job_a.provider = "gemini"  # type: ignore[attr-defined]
    job_a.model_id = "gemini-2.5-flash"  # type: ignore[attr-defined]
    job_a.base_url = None  # type: ignore[attr-defined]
    job_a.billing_tier = "free"  # type: ignore[attr-defined]
    job_a.register = "santai"  # type: ignore[attr-defined]
    job_a.temperature = 0.2  # type: ignore[attr-defined]
    job_a.extra_params = {}  # type: ignore[attr-defined]
    job_a.style_profile = None  # type: ignore[attr-defined]
    job_a.snapshot = job_a.snapshot.model_copy(  # type: ignore[attr-defined]
        update={"status": "running", "pause_reason": "auth_error"}
    )

    with patch.object(jm, "_build_ai_config", side_effect=AssertionError("must not be called")):
        snap = jm.resume_job("job-a")

    assert snap.status == "running"
    assert job_a.backend_dirty is False  # type: ignore[attr-defined]
    assert job_a.pending_resume_config is None  # type: ignore[attr-defined]


def test_m2_get_editor_qa_context_excludes_custom_rules_from_cache_key(tmp_path: Path) -> None:
    jm, _, job_a, _ = _make_fake_sibling_pair(tmp_path)
    job_a.style_profile = GameStyleProfile(  # type: ignore[attr-defined]
        genre_and_tone="Fantasy",
        glossary={"Town": GlossaryTerm(target="Kota", mode="translate", category="Place")},
    )
    job_a.custom_qa_rules = CustomQARules(qa_forbidden_words=("foo",))  # type: ignore[attr-defined]
    ctx1, _ = jm._get_editor_qa_context(job_a)  # type: ignore[arg-type]

    job_a.custom_qa_rules = CustomQARules(qa_forbidden_words=("bar", "baz"))  # type: ignore[attr-defined]
    ctx2, _ = jm._get_editor_qa_context(job_a)  # type: ignore[arg-type]

    assert ctx1 is ctx2


# --- 2. Three Wave 3 Cleanups ---


def test_w3_cleanup_build_patch_zip_checks_size_before_read_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    game_root = _copy_fixture_game(tmp_path / "game_big")
    profile = inspector.inspect_project(game_root)
    parsed = parser.extract_project(profile)
    # Force inject_project to emit a staged JSON file whose size exceeds MAX_JSON_FILE_BYTES
    # so we specifically test build_patch_zip's own pre-read size guard at builder.py:494/499.
    monkeypatch.setattr(inspector, "MAX_JSON_FILE_BYTES", 5)

    def _fake_inject(
        _parsed: object,
        _translations: object,
        *,
        output_data_dir: Path,
        **_kwargs: object,
    ) -> None:
        (output_data_dir / "System.json").write_bytes(b'{"a":123456}')

    read_called = False
    orig_read_bytes = Path.read_bytes

    def _guard_read_bytes(self: Path) -> bytes:
        nonlocal read_called
        if self.suffix.lower() in (".json", ".csv"):
            read_called = True
        return orig_read_bytes(self)

    with (
        patch("lokarpg.core.builder.inject_project", side_effect=_fake_inject),
        patch.object(Path, "read_bytes", _guard_read_bytes),
        pytest.raises(EncryptedOrCorruptDataError) as exc_info,
    ):
        build_patch_zip(parsed, {}, tmp_path / "out.zip")

    assert exc_info.value.code == "json_too_large"
    assert read_called is False


def test_w3_cleanup_validator_auto_matches_none_for_mixed_and_jp() -> None:
    mixed_src = r"Shrug ツ \r[foo,bar] ok"
    res_auto_same = validate_translation(mixed_src, mixed_src, source_lang="auto")
    res_none_same = validate_translation(mixed_src, mixed_src, source_lang=None)
    assert res_auto_same.valid == res_none_same.valid is True

    res_auto_no_ruby = validate_translation(mixed_src, "Shrug ツ foo ok", source_lang="auto")
    res_none_no_ruby = validate_translation(mixed_src, "Shrug ツ foo ok", source_lang=None)
    assert res_auto_no_ruby.valid == res_none_no_ruby.valid is False

    jp_src = r"\N<Hero>こんにちは\r[漢字,かんじ]"
    jp_auto = validate_translation(jp_src, r"\N<Hero>Halo", source_lang="auto")
    jp_none = validate_translation(jp_src, r"\N<Hero>Halo", source_lang=None)
    assert jp_auto.valid == jp_none.valid is True


def test_w3_cleanup_security_keyring_broken_invalidates_all_providers() -> None:
    class _FlakyKeyring:
        def __init__(self) -> None:
            self.fail = False

        def get_password(self, service: str, user: str) -> str | None:
            if self.fail:
                raise RuntimeError("keyring died")
            return f"secret-{user}"

        def set_password(self, service: str, user: str, val: str) -> None:
            raise RuntimeError("write failed")

        def delete_password(self, service: str, user: str) -> None:
            return None

    fake = _FlakyKeyring()
    store = CredentialStore(keyring_backend=fake, environ={}, keyring_cache_ttl=60.0)
    assert store._read_keyring_entries("gemini")
    assert store._read_keyring_entries("openai")
    assert "gemini" in store._keyring_cache
    assert "openai" in store._keyring_cache

    fake.fail = True
    # Trigger keyring failure on an uncached provider so cached sibling providers must be evicted.
    assert store._read_keyring_entries("anthropic") == []
    assert store._keyring_broken is True
    assert store._keyring_cache == {}


# --- 3. Frontend Contracts (H6-H10, M8) ---


def test_h10_css_has_zero_undefined_custom_properties() -> None:
    css = STYLES_CSS.read_text(encoding="utf-8")
    html = INDEX_HTML.read_text(encoding="utf-8")
    defined = set(re.findall(r"(--[a-zA-Z0-9_-]+)\s*:", css))
    used_css = set(re.findall(r"var\(\s*(--[a-zA-Z0-9_-]+)", css))
    used_html = set(re.findall(r"var\(\s*(--[a-zA-Z0-9_-]+)", html))
    undefined = sorted((used_css | used_html) - defined)
    assert undefined == [], f"Undefined CSS custom properties: {undefined}"


def test_h10_css_reduced_motion_mobile_targets_and_slot_option_contrast() -> None:
    css = STYLES_CSS.read_text(encoding="utf-8")

    # Reduced motion block should disable smooth scrolling too.
    rm_match = re.search(
        r"@media\s*\(prefers-reduced-motion:\s*reduce\)\s*\{(.+?)\n\}",
        css,
        re.DOTALL,
    )
    assert rm_match is not None
    assert "scroll-behavior: auto !important" in rm_match.group(1)

    # Mobile <= 640px touch targets.
    mob_match = re.search(r"@media\s*\(max-width:\s*640px\)\s*\{(.+)\}\s*$", css, re.DOTALL)
    assert mob_match is not None
    mob_css = mob_match.group(1)
    for selector in (
        ".editor-tag-chip",
        ".editor-file-item",
        ".slot-option",
        ".choice-pill",
        ".loka-select-trigger",
    ):
        assert selector in mob_css, f"Missing mobile touch-target rule for {selector}"

    # Disabled .slot-option should carry explicit opacity.
    slot_dis_match = re.search(
        r'\.slot-option\[aria-disabled="true"\]\s*\{([^}]+)\}',
        css,
        re.DOTALL,
    )
    assert slot_dis_match is not None
    assert "opacity:" in slot_dis_match.group(1)


def test_h6_h7_h8_h9_frontend_js_guards_and_csp() -> None:
    editor_js = EDITOR_JS.read_text(encoding="utf-8")
    app_js = APP_JS.read_text(encoding="utf-8")

    for name, src in (("editor.js", editor_js), ("app.js", app_js)):
        for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", ".style."):
            assert forbidden not in src, f"Forbidden {forbidden!r} in {name}"
        assert re.search(r"https?://", src) is None, f"External URL found in {name}"

    assert "hasUnsavedChanges" in editor_js
    assert "hasUnsavedChanges" in app_js
    assert "AbortController" in editor_js
    assert 'role", "alert"' in editor_js or '"alert"' in editor_js
    assert "saveSeq" in editor_js
    assert "replacePreviewMeta" in editor_js or "replacePreviewSnapshot" in editor_js

    # app.js keeps #btn-job-resume and adds async race guards
    assert "btn-job-resume" in app_js
    assert re.search(r"estimateSeq|estimateAbort", app_js) is not None
    assert re.search(r"credSeq|credAbort|credentialsSeq", app_js) is not None
