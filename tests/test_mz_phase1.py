from __future__ import annotations

import io
import json
import shutil
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest

from lokarpg.cli import main as cli_main
from lokarpg.core.builder import (
    OutputBuildError,
    _verify_system_json_invariants,
    apply_delta_patch,
    build_patch_zip,
    export_delta_patch,
)
from lokarpg.core.layout import apply_layout, resolve_layout_config
from lokarpg.core.models import (
    DeltaPatchFile,
    EncryptedOrCorruptDataError,
    NotMVProjectError,
)
from lokarpg.core.validator import verify_structure_invariant
from lokarpg.engines.base import ENGINE_SPECS, get_engine_spec
from lokarpg.engines.rm_json import inspector as inspector_mod
from lokarpg.engines.rm_json.inspector import (
    MAX_JSON_NESTING_DEPTH,
    inspect_project,
    parse_plugins_js,
    read_mv_json,
    resolve_mv_layout,
    resolve_project_layout,
    write_mv_json,
)
from lokarpg.engines.rm_json.logic_scanner import _scan_plugin_value
from lokarpg.engines.rm_json.parser import extract_project, inject_project
from lokarpg.web.security import UnsafeArchiveError, safe_extract_zip
from lokarpg.web.server import create_app

MZ_FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures" / "sample_mz_game"
MV_FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures" / "sample_mv_game"


def _copy_mz_fixture(dst_root: Path) -> Path:
    shutil.copytree(MZ_FIXTURE_ROOT, dst_root)
    return dst_root


def _copy_mv_fixture(dst_root: Path) -> Path:
    shutil.copytree(MV_FIXTURE_ROOT, dst_root)
    return dst_root


def test_engine_specs_defaults() -> None:
    mv_spec = get_engine_spec("mv")
    mz_spec = get_engine_spec("mz")
    assert set(ENGINE_SPECS) == {"mv", "mz"}
    assert mv_spec.default_font_size == 28
    assert mv_spec.default_data_prefix == "www/data"
    assert mv_spec.encrypted_img_exts == (".rpgmvp",)
    assert mv_spec.supports_101_speaker_name is False
    assert mz_spec.default_font_size == 26
    assert mz_spec.default_data_prefix == "data"
    assert mz_spec.encrypted_img_exts == (".png_",)
    assert mz_spec.supports_101_speaker_name is True


def test_mz_detection_full_loose_ambiguous_and_upward_climb_guard(tmp_path: Path) -> None:
    # 1. Full MZ fixture folder.
    profile = inspect_project(MZ_FIXTURE_ROOT)
    assert profile.engine == "mz"
    assert profile.engine_display_name == "RPG Maker MZ"
    assert profile.app_root == MZ_FIXTURE_ROOT.resolve()
    assert profile.data_dir == (MZ_FIXTURE_ROOT / "data").resolve()
    assert profile.encrypted_asset_count == 1
    assert "cmd_item" in profile.asset_bound_ui_stems

    # Backward-compatible resolve_mv_layout still returns 2-tuple.
    app_root, data_dir = resolve_mv_layout(MZ_FIXTURE_ROOT)
    assert (app_root, data_dir) == (profile.app_root, profile.data_dir)

    # 2. Loose data/ folder detected as MZ via System.json -> advanced / exclusive keys.
    loose_mz = tmp_path / "loose_mz"
    loose_mz.mkdir()
    write_mv_json(
        loose_mz / "System.json",
        {
            "gameTitle": "Loose MZ",
            "battleSystem": 0,
            "optAutosave": True,
            "advanced": {"screenWidth": 816, "uiAreaWidth": 816, "fontSize": 26},
            "terms": {"basic": [], "commands": [], "params": [], "messages": {}},
        },
    )
    loose_prof = inspect_project(loose_mz)
    assert loose_prof.engine == "mz"
    assert loose_prof.app_root == loose_mz.resolve()
    assert loose_prof.data_dir == loose_mz.resolve()

    # 3. Ambiguous both www/data/System.json and data/System.json without JS disambiguation.
    ambig = tmp_path / "ambig_game"
    for rel in ("www/data/System.json", "data/System.json"):
        p = ambig / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        write_mv_json(p, {"gameTitle": "Ambig", "terms": {}})
    with pytest.raises(NotMVProjectError) as exc_info:
        resolve_project_layout(ambig)
    assert exc_info.value.code == "ambiguous_layout"

    # Disambiguated cleanly when js/rmmz_core.js exists at root only.
    (ambig / "js").mkdir()
    (ambig / "js" / "rmmz_core.js").write_text("// mz", encoding="utf-8")
    eng, resolved_app, resolved_data = resolve_project_layout(ambig)
    assert eng == "mz"
    assert resolved_app == ambig.resolve()
    assert resolved_data == (ambig / "data").resolve()

    # 4. Upward climb guard: loose data/ inside parent with random img/ does NOT climb.
    parent_decoy = tmp_path / "decoy_parent"
    (parent_decoy / "img" / "menus").mkdir(parents=True)
    (parent_decoy / "img" / "menus" / "Item.png").write_bytes(b"PNG")
    nested_data = parent_decoy / "data"
    nested_data.mkdir()
    write_mv_json(
        nested_data / "System.json",
        {"gameTitle": "Isolated Data", "advanced": {"uiAreaWidth": 816}},
    )
    nested_prof = inspect_project(nested_data)
    assert nested_prof.engine == "mz"
    assert nested_prof.app_root == nested_data.resolve()
    assert nested_prof.data_dir == nested_data.resolve()
    assert nested_prof.has_img_dir is False


def test_mz_font_ui_width_and_font_traversal_rejection(tmp_path: Path) -> None:
    profile = inspect_project(MZ_FIXTURE_ROOT)
    assert profile.system_font_size == 26
    assert profile.ui_area_width == 816
    assert profile.font.font_filename == "mplus-1m-regular.woff"
    assert profile.font.font_path == (MZ_FIXTURE_ROOT / "fonts" / "mplus-1m-regular.woff").resolve()

    cfg = resolve_layout_config(profile)
    assert cfg.font_size == 26
    assert cfg.box_width == 816

    # Path traversal in advanced.mainFontFilename must be rejected safely.
    bad_game = _copy_mz_fixture(tmp_path / "bad_font_mz")
    (tmp_path / "evil.ttf").write_bytes(b"BAD")
    sys_path = bad_game / "data" / "System.json"
    sys_data = read_mv_json(sys_path)
    for bad_name in ("../../evil.ttf", "sub/mplus.ttf", "..\\evil.ttf"):
        sys_data["advanced"]["mainFontFilename"] = bad_name
        write_mv_json(sys_path, sys_data)
        bad_prof = inspect_project(bad_game)
        assert bad_prof.font.font_filename is None
        assert bad_prof.font.font_path is None


def test_mz_speaker_name_extraction_pagination_injection_and_validator(tmp_path: Path) -> None:
    mz_root = _copy_mz_fixture(tmp_path / "mz_game")
    profile = inspect_project(mz_root)
    parsed = extract_project(profile)

    # Guard (translatable) emits :speaker unit; \N[1] and "" do not.
    speaker_units = [u for u in parsed.units if u.unit_id.endswith(":speaker")]
    assert len(speaker_units) == 1
    sp_unit = speaker_units[0]
    assert sp_unit.source_text == "Guard"
    assert sp_unit.bucket == "UI_MENU"
    assert sp_unit.location.endswith("/101[0].speaker")

    guard_block = next(
        b for b in parsed.dialogue_blocks if b.speaker_name_unit_id == sp_unit.unit_id
    )
    assert guard_block.speaker == "Guard"
    assert guard_block.speaker_name_source == "Guard"

    # \N[1] resolves speaker to "Aldric" without emitting a speaker unit.
    actor_block = next(b for b in parsed.dialogue_blocks if b.speaker == "Aldric")
    assert actor_block.speaker_name_unit_id is None
    assert actor_block.speaker_name_source == r"\N[1]"

    # Empty speakerName "" falls back to NARRATOR and emits no speaker unit.
    narrator_block = next(b for b in parsed.dialogue_blocks if b.speaker == "NARRATOR")
    assert narrator_block.speaker_name_unit_id is None

    # \C[2]Aldric\C[0] is protected because Aldric is in Actors.json.
    ce_path = mz_root / "data" / "CommonEvents.json"
    ce_data = read_mv_json(ce_path)
    ce_data[1]["list"][0]["parameters"][4] = r"\C[2]Aldric\C[0]"
    write_mv_json(ce_path, ce_data)
    parsed2 = extract_project(inspect_project(mz_root))
    assert len([u for u in parsed2.units if u.unit_id.endswith(":speaker")]) == 1

    # Translate Guard + long dialogue so layout paginates >4 lines across multiple 101 headers.
    long_dlg = (
        "Berhenti! Hanya pelancong resmi dengan lambang Oakvale bersegel yang boleh "
        "melewati jembatan batu utara setelah senja. Tunggu sebentar sementara saya memeriksa "
        "lentera serikat, surat jalan, serta tas perbekalan milikmu sebelum membuka gerbang."
    )
    dlg_uid = guard_block.unit_ids[0]
    translations = {
        sp_unit.unit_id: "Penjaga Gerbang",
        dlg_uid: long_dlg,
    }
    plan = apply_layout(parsed, translations, force_fallback_font=True)
    assert guard_block.block_id in plan.paginated_blocks
    assert len(plan.paginated_blocks[guard_block.block_id]) >= 2

    out_data = tmp_path / "patched_data"
    inject_project(
        parsed,
        plan.translations,
        output_data_dir=out_data,
        paginated_blocks=plan.paginated_blocks,
    )
    orig_map = read_mv_json(mz_root / "data" / "Map001.json")
    patched_map = read_mv_json(out_data / "Map001.json")
    orig_list = orig_map["events"][1]["pages"][0]["list"]
    patched_list = patched_map["events"][1]["pages"][0]["list"]

    headers_101 = [
        cmd for cmd in patched_list if cmd.get("code") == 101 and len(cmd["parameters"]) == 5
    ]
    guard_headers = [cmd for cmd in headers_101 if cmd["parameters"][4] == "Penjaga Gerbang"]
    assert len(guard_headers) >= 2
    assert verify_structure_invariant(orig_list, patched_list).valid

    # Changing arity (5 -> 4) or str -> None must fail verify_structure_invariant.
    bad_arity = json.loads(json.dumps(patched_list))
    bad_arity[0]["parameters"] = bad_arity[0]["parameters"][:4]
    assert not verify_structure_invariant(orig_list, bad_arity).valid

    bad_type = json.loads(json.dumps(patched_list))
    bad_type[0]["parameters"][4] = None
    assert not verify_structure_invariant(orig_list, bad_type).valid


def test_mz_357_read_only_protection_and_recursion_guards(tmp_path: Path) -> None:
    profile = inspect_project(MZ_FIXTURE_ROOT)
    parsed = extract_project(profile)

    assert "QUEST_OAK_GATE" in parsed.logic_scan.protected_literals
    assert "OAK_SEAL_TOKEN" in parsed.logic_scan.protected_literals
    assert "GATE_PASSED" in parsed.logic_scan.protected_literals
    assert parsed.logic_scan.mz_plugin_command_count == 1
    assert parsed.logic_scan.untouched_english_like_counts.get("plugin_command", 0) >= 1
    assert not any("QUEST_OAK_GATE" in u.source_text for u in parsed.units)

    # _scan_plugin_value max_depth guard handles deep nested JSON strings without RecursionError.
    deep_json = '{"a":"STOP_AT_LEAF"}'
    for _ in range(10):
        deep_json = json.dumps({"nested": deep_json})
    protected: set[str] = set()
    hits: list[Any] = []
    counts: dict[str, int] = {}
    _scan_plugin_value(deep_json, "DeepPlugin", "p.deep", protected, hits, counts, max_depth=8)
    assert "STOP_AT_LEAF" not in protected

    # Anti-DoS JSON guards: size limit, recursion depth, and NaN in plugins.js.
    big_json = tmp_path / "big.json"
    big_json.write_text('{"gameTitle": "Big"}', encoding="utf-8")
    old_limit = inspector_mod.MAX_JSON_FILE_BYTES
    inspector_mod.MAX_JSON_FILE_BYTES = 5
    try:
        with pytest.raises(EncryptedOrCorruptDataError) as big_exc:
            read_mv_json(big_json)
        assert big_exc.value.code == "json_too_large"
    finally:
        inspector_mod.MAX_JSON_FILE_BYTES = old_limit

    deep_depth = MAX_JSON_NESTING_DEPTH + 12
    deep_file = tmp_path / "too_deep.json"
    deep_file.write_text("[" * deep_depth + "1" + "]" * deep_depth, encoding="utf-8")
    with pytest.raises(EncryptedOrCorruptDataError) as deep_exc:
        read_mv_json(deep_file)
    assert deep_exc.value.code == "json_too_deep"

    # Brackets inside JSON strings (and escaped quotes/backslashes) must not trip depth guard.
    quoted_text = "[" * 200 + ' \\" \\\\ ' + "]" * 200
    quoted_file = tmp_path / "quoted_brackets.json"
    write_mv_json(quoted_file, {"text": quoted_text})
    assert read_mv_json(quoted_file) == {"text": quoted_text}

    nan_plugins_root = tmp_path / "nan_plug"
    (nan_plugins_root / "js").mkdir(parents=True)
    (nan_plugins_root / "js" / "plugins.js").write_text(
        'var $plugins = [{"name":"Bad","status":true,"parameters":{"x":NaN}}];',
        encoding="utf-8",
    )
    with pytest.raises(EncryptedOrCorruptDataError) as nan_exc:
        parse_plugins_js(nan_plugins_root)
    assert nan_exc.value.code == "invalid_plugins_js"


def test_mz_patch_zip_system_invariants_and_cross_engine_delta_rejection(tmp_path: Path) -> None:
    mz_root = _copy_mz_fixture(tmp_path / "mz_game")
    profile = inspect_project(mz_root)
    parsed = extract_project(profile)

    translations = {
        u.unit_id: f"ID: {u.source_text}"
        for u in parsed.units
        if not u.protected_logic and not u.unsupported
    }
    zip_path, manifest = build_patch_zip(
        parsed,
        translations,
        tmp_path / "mz_patch.zip",
        force_fallback_font=True,
    )
    assert manifest["engine"] == "RPG Maker MZ"
    assert manifest["engine_id"] == "mz"
    assert manifest["data_prefix"] == "data"

    with zipfile.ZipFile(zip_path, "r") as zf:
        names = set(zf.namelist())
        assert "data/Map001.json" in names
        assert "data/System.json" in names
        assert not any(name.startswith("www/") for name in names)

        cara = zf.read("CARA_PASANG.txt").decode("utf-8")
        assert "data/" in cara
        assert "RPG Maker MZ" in cara

        patched_sys = json.loads(zf.read("data/System.json").decode("utf-8"))
        orig_sys = read_mv_json(mz_root / "data" / "System.json")
        assert patched_sys["terms"]["messages"]["touchUI"] == "UI Sentuh"
        assert patched_sys["terms"]["messages"]["autosave"] == "Simpan Otomatis"
        # Protected by img/menus/cmd_item.png_.
        assert "Item" in patched_sys["terms"]["commands"]
        assert patched_sys["versionId"] == orig_sys["versionId"]
        assert patched_sys["encryptionKey"] == orig_sys["encryptionKey"]

        # Ensure 357 plugin command in Map001.json was never mutated.
        patched_map = json.loads(zf.read("data/Map001.json").decode("utf-8"))
        orig_map = read_mv_json(mz_root / "data" / "Map001.json")
        orig_357 = next(
            c for c in orig_map["events"][1]["pages"][0]["list"] if c.get("code") == 357
        )
        patched_357 = next(
            c for c in patched_map["events"][1]["pages"][0]["list"] if c.get("code") == 357
        )
        assert orig_357 == patched_357

    # _verify_system_json_invariants rejects type drift in terms.commands.
    bad_sys = tmp_path / "bad_sys.json"
    bad_payload = read_mv_json(mz_root / "data" / "System.json")
    bad_payload["terms"]["commands"][0] = 123
    write_mv_json(bad_sys, bad_payload)
    with pytest.raises(OutputBuildError, match="Type changed"):
        _verify_system_json_invariants(mz_root / "data" / "System.json", bad_sys)

    # Cross-engine delta rejection: MZ delta cannot be applied to MV project (and vice versa).
    mz_delta = tmp_path / "mz_delta.json"
    delta = export_delta_patch(parsed, translations, mz_delta)
    assert delta.engine == "mz"
    mv_root = _copy_mv_fixture(tmp_path / "mv_game")
    with pytest.raises(OutputBuildError, match="engine"):
        apply_delta_patch(mv_root, mz_delta, tmp_path / "cross_bad.zip", force_fallback_font=True)

    mv_delta = tmp_path / "mv_delta.json"
    mv_delta.write_text(
        json.dumps(DeltaPatchFile(schema_version=1, game_title="Old MV", entries=()).model_dump()),
        encoding="utf-8",
    )
    with pytest.raises(OutputBuildError, match="engine"):
        apply_delta_patch(mz_root, mv_delta, tmp_path / "cross_bad2.zip", force_fallback_font=True)


def test_security_zip_hardening_and_symlink_escape(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Case-insensitive duplicate path collision.
    dup_buf = io.BytesIO()
    with zipfile.ZipFile(dup_buf, "w") as zf:
        zf.writestr("data/Map001.json", "{}")
        zf.writestr("data/map001.json", "{}")
    with pytest.raises(UnsafeArchiveError, match="collision"):
        safe_extract_zip(dup_buf.getvalue(), tmp_path / "dup")

    # 2. Windows reserved device names rejected across segments/extensions.
    for bad_name in ("CON", "data/con.json", "NUL/System.json", "data/com1.txt", "LPT9.dat"):
        res_buf = io.BytesIO()
        with zipfile.ZipFile(res_buf, "w") as zf:
            zf.writestr(bad_name, "{}")
        with pytest.raises(UnsafeArchiveError, match="reserved"):
            safe_extract_zip(res_buf.getvalue(), tmp_path / "reserved")

    # 3. Single top-level wrapper folder around data/System.json unwraps cleanly.
    wrap_buf = io.BytesIO()
    with zipfile.ZipFile(wrap_buf, "w") as zf:
        for file_path in MZ_FIXTURE_ROOT.rglob("*"):
            if file_path.is_file():
                rel = file_path.relative_to(MZ_FIXTURE_ROOT).as_posix()
                zf.writestr(f"OakvaleWrapped/{rel}", file_path.read_bytes())
    unwrapped_dest = tmp_path / "wrapped_mz"
    safe_extract_zip(wrap_buf.getvalue(), unwrapped_dest)
    assert (unwrapped_dest / "data" / "System.json").is_file()
    wrapped_prof = inspect_project(unwrapped_dest)
    assert wrapped_prof.engine == "mz"

    # 4. Symlink escape detection in project layout.
    outside_dir = tmp_path / "outside_secret"
    outside_dir.mkdir()
    write_mv_json(outside_dir / "System.json", {"gameTitle": "Outside"})
    sym_game = tmp_path / "sym_game"
    sym_game.mkdir()
    linked_data = sym_game / "data"
    try:
        linked_data.symlink_to(outside_dir, target_is_directory=True)
    except OSError:
        orig_is_symlink = Path.is_symlink
        orig_resolve = Path.resolve

        def fake_is_symlink(self: Path) -> bool:
            if self == linked_data:
                return True
            return orig_is_symlink(self)

        def fake_resolve(self: Path, strict: bool = False) -> Path:
            if self == linked_data:
                return outside_dir.resolve()
            return orig_resolve(self, strict=strict)

        monkeypatch.setattr(Path, "is_symlink", fake_is_symlink)
        monkeypatch.setattr(Path, "resolve", fake_resolve)

    with pytest.raises(NotMVProjectError) as sym_exc:
        resolve_project_layout(sym_game)
    assert sym_exc.value.code == "symlink_escape"


@pytest.mark.anyio
async def test_web_api_scan_mz_and_cli_scan_json(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    app = create_app(port=18470, session_token="mz-tok-123")
    headers = {"X-Local-Token": "mz-tok-123", "Origin": "http://127.0.0.1:18470"}

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:18470",
        ) as client,
    ):
        resp = await client.post(
            "/api/scan",
            headers=headers,
            json={"project_path": str(MZ_FIXTURE_ROOT), "provider": "gemini"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["engine"] == "mz"
        assert data["engine_display_name"] == "RPG Maker MZ"
        assert data["layout_kind"] == "data"
        assert data["speaker_name_units"] == 1
        assert data["mz_plugin_commands_skipped"] == 1
        assert data["encrypted_asset_count"] == 1

        js_resp = await client.get("/static/app.js")
        assert js_resp.status_code == 200
        assert "maxPluginChips = 50" in js_resp.text
        assert "innerHTML" not in js_resp.text

    mz_copy = _copy_mz_fixture(tmp_path / "cli_mz")
    assert cli_main(["scan", str(mz_copy), "--json"]) == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["engine"] == "mz"
    assert cli_out["engine_display_name"] == "RPG Maker MZ"


def test_wave_d_mz_slug_speaker_identity_and_skip_export(tmp_path: Path) -> None:
    """MZ [slug] speakerName preserves speaker identity and skipped status avoids pending/nan."""
    from lokarpg.core.builder import resolve_cached_translations
    from lokarpg.core.cache import TranslationCache
    from lokarpg.core.models import UnitProgressRecord
    from lokarpg.core.shield import normalize_for_translation

    mz_root = _copy_mz_fixture(tmp_path / "mz_slug_speaker")
    ce_path = mz_root / "data" / "CommonEvents.json"
    ce_data = read_mv_json(ce_path)
    ce_data[1]["list"][0]["parameters"] = ["", 0, 0, 2, "[hero]"]
    write_mv_json(ce_path, ce_data)

    parsed = extract_project(inspect_project(mz_root))
    hero_block = next(b for b in parsed.dialogue_blocks if b.speaker_name_source == "[hero]")
    assert hero_block.speaker == "[hero]"
    assert hero_block.speaker_name_unit_id is None
    assert normalize_for_translation("[hero]", bucket="UI_MENU").skip_translation is True

    # Also verify a skipped :speaker unit (e.g. if present in a job) resolves without pending/nan.
    sp_unit = next(u for u in parsed.units if u.unit_id.endswith(":speaker"))
    db_path = tmp_path / "slug_skip.db"
    with TranslationCache(db_path) as cache:
        cache.create_job(
            "job-slug-1",
            str(mz_root),
            mode="hybrid",
            provider="gemini",
            model_id="gemini-2.5-flash",
            config={},
            total_units=len(parsed.units),
        )
        cache.register_job_units(
            "job-slug-1",
            [
                UnitProgressRecord(
                    job_id="job-slug-1",
                    unit_id=u.unit_id,
                    file_name=u.file_name,
                    cache_key=f"k:{u.unit_id}",
                    status="skipped" if u.unit_id == sp_unit.unit_id else "pending",
                    error_detail="skip_translation" if u.unit_id == sp_unit.unit_id else None,
                )
                for u in parsed.units
            ],
        )
        resolved, _ = resolve_cached_translations(parsed, cache, job_id="job-slug-1")
        assert resolved[sp_unit.unit_id] == sp_unit.source_text


def test_run_translate_async_clears_active_cli_secrets_on_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Direct _run_translate_async() must clear _ACTIVE_CLI_SECRETS even when an error occurs."""
    import asyncio

    import lokarpg.cli as cli_mod

    mz_root = _copy_mz_fixture(tmp_path / "mz_secret_cleanup")
    secret_key = "AIzaSecretCleanupTestKey987654321"
    monkeypatch.setenv("GEMINI_API_KEY", secret_key)

    parser = cli_mod.build_parser()
    args = parser.parse_args(
        [
            "translate",
            str(mz_root),
            "--mode",
            "ai",
            "--provider",
            "gemini",
            "--db",
            str(tmp_path / "cleanup.db"),
            "--profile",
            str(tmp_path / "style.yaml"),
            "--quiet",
            "--no-progress",
        ]
    )

    def _fail_transport(_request: httpx.Request) -> httpx.Response:
        raise RuntimeError("boom during transport")

    cli_mod._ACTIVE_CLI_SECRETS.clear()
    with pytest.raises(RuntimeError, match="boom during transport"):
        asyncio.run(
            cli_mod._run_translate_async(
                args,
                transport=httpx.MockTransport(_fail_transport),
            )
        )
    assert secret_key not in cli_mod._ACTIVE_CLI_SECRETS
    assert cli_mod._ACTIVE_CLI_SECRETS == set()
