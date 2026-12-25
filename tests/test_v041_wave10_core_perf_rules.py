from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import openpyxl
import pytest

from lokarpg.core import builder as builder_mod
from lokarpg.core.builder import (
    _atomic_write_text,
    _build_unit_manual_xlsx_key,
    _make_str_cell,
    apply_delta_patch,
    export_review_xlsx,
    import_mtool_json,
    import_review_xlsx,
    resolve_cached_translations,
)
from lokarpg.core.cache import (
    AsyncCacheWriter,
    TranslationCache,
    hash_source_text,
)
from lokarpg.core.layout import (
    _ICON_WIDTH_PX,
    LayoutConfig,
    _step_font_size,
    resolve_layout_config,
)
from lokarpg.core.models import (
    CacheEntry,
    DatabaseTerms,
    DeltaPatchEntry,
    DeltaPatchFile,
    ExternalLocalizationInfo,
    FontInfo,
    LogicScanReport,
    ParsedProject,
    PluginFlags,
    ProjectProfile,
    TextUnit,
)
from lokarpg.core.qa import check_unit_qa
from lokarpg.core.shield import EscapeToken, tokenize_mv_escapes
from lokarpg.core.validator import collect_command_skeleton
from lokarpg.engines.rm_json.external_l10n import inject_hendrix_csv
from lokarpg.engines.rm_json.logic_scanner import _scan_command_list
from lokarpg.engines.rm_json.parser import extract_project
from lokarpg.l10n.en_id.postedit import PostEditor


def _make_unit(
    uid: str,
    source_text: str,
    *,
    bucket: str = "DIALOGUE",
    speaker: str = "Hero",
    file_name: str = "Map001.json",
) -> TextUnit:
    return TextUnit(
        unit_id=uid,
        file_name=file_name,
        location="events[1].pages[0].list[0]",
        json_path=("events", 1, "pages", 0, "list", 0, "parameters", 0),
        bucket=bucket,  # type: ignore[arg-type]
        speaker=speaker,
        source_text=source_text,
    )


def _make_profile(
    project_root: Path,
    *,
    engine: str = "mv",
    plugins: PluginFlags | None = None,
    external_localization: ExternalLocalizationInfo | None = None,
) -> ProjectProfile:
    return ProjectProfile(
        project_root=project_root,
        app_root=project_root / "www",
        data_dir=project_root / "www" / "data",
        game_title="Wave10Test",
        engine=engine,  # type: ignore[arg-type]
        plugins=plugins or PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(),
        external_localization=external_localization,
    )


def _make_minimal_game(
    root: Path,
    event_list: list[dict[str, object]],
    *,
    engine: str = "mv",
) -> ProjectProfile:
    data_dir = (root / "data") if engine == "mz" else (root / "www" / "data")
    data_dir.mkdir(parents=True, exist_ok=True)
    system = {
        "gameTitle": "Wave10",
        "locale": "en_US",
        "currencyUnit": "G",
        "terms": {"basic": [], "commands": [], "params": [], "messages": {}},
        "switches": [None],
        "variables": [None],
    }
    (data_dir / "System.json").write_text(json.dumps(system), encoding="utf-8")
    (data_dir / "MapInfos.json").write_text(
        json.dumps([None, {"id": 1, "name": "Town"}]),
        encoding="utf-8",
    )
    map1 = {
        "displayName": "",
        "events": [
            None,
            {
                "id": 1,
                "name": "NPC",
                "pages": [{"list": [*event_list, {"code": 0, "indent": 0, "parameters": []}]}],
            },
        ],
    }
    (data_dir / "Map001.json").write_text(json.dumps(map1), encoding="utf-8")
    return ProjectProfile(
        project_root=root,
        app_root=root if engine == "mz" else root / "www",
        data_dir=data_dir,
        game_title="Wave10",
        engine=engine,  # type: ignore[arg-type]
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(),
    )


# --- Builder & Storage (C2-H1, C2-M1, C2-M2, C2-M13, C2-M15, C2-Low#7/8) ---


def test_c2_h1_import_mtool_overwrite_updates_unit_manual_key(tmp_path: Path) -> None:
    unit = _make_unit("u_mt_ov", "Open the gate.")
    parsed = ParsedProject(
        profile=_make_profile(tmp_path),
        units=[unit],
        logic_scan=LogicScanReport(),
    )
    src_hash = hash_source_text(unit.source_text)
    unit_manual_key = _build_unit_manual_xlsx_key(
        unit.unit_id,
        unit.speaker,
        unit.bucket,
        unit.source_text,
        source_lang="en",
    )
    mtool_path = tmp_path / "mtool.json"
    mtool_path.write_text(json.dumps({unit.source_text: "Buka gerbang baru."}), encoding="utf-8")

    with TranslationCache(tmp_path / "cache.sqlite") as cache:
        cache.upsert_translations(
            [
                CacheEntry(
                    cache_key=unit_manual_key,
                    source_hash=src_hash,
                    context_bucket=unit.bucket,
                    speaker_id=unit.speaker,
                    mode="human",
                    provider="manual",
                    model_id="xlsx",
                    source_text=unit.source_text,
                    translated_text="Buka gerbang lama.",
                    origin="human_edit",
                )
            ]
        )

        import_mtool_json(mtool_path, parsed, cache, allow_overwrite_human=False)
        resolved_kept, _ = resolve_cached_translations(parsed, cache)
        assert resolved_kept["u_mt_ov"] == "Buka gerbang lama."

        import_mtool_json(mtool_path, parsed, cache, allow_overwrite_human=True)
        resolved_over, _ = resolve_cached_translations(parsed, cache)
        assert resolved_over["u_mt_ov"] == "Buka gerbang baru."


def test_c2_m1_import_review_xlsx_preserves_int_zero(tmp_path: Path) -> None:
    xlsx_path = tmp_path / "zero.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Review"
    ws.append(
        [
            "unit_id",
            "file_name",
            "location",
            "bucket",
            "speaker",
            "source_en",
            "translation_id",
            "qa_flags",
            "status",
        ]
    )
    ws.append([0, "Map001.json", "loc", 0, 0, 0, "nol", "", "ok"])
    wb.save(xlsx_path)

    with TranslationCache(tmp_path / "cache.sqlite") as cache:
        count = import_review_xlsx(xlsx_path, cache)
        assert count == 1


def test_c2_m2_make_str_cell_truncates_over_excel_limit(caplog: pytest.LogCaptureFixture) -> None:
    wb = openpyxl.Workbook(write_only=True)
    ws = wb.create_sheet("Review")
    huge = "x" * 33_000
    with caplog.at_level(logging.WARNING):
        cell = _make_str_cell(ws, huge)
    assert len(cell.value) == 32_767
    assert cell.data_type == "s"
    assert cell.number_format == "@"
    assert any("32767" in rec.message or "32,767" in rec.message for rec in caplog.records)


def test_c2_m13_atomic_temp_prefix_is_short_and_retry_used(tmp_path: Path) -> None:
    seen_prefixes: list[str] = []
    real_mkstemp = tempfile.mkstemp

    def spy_mkstemp(*args: object, **kwargs: object) -> tuple[int, str]:
        prefix = str(kwargs.get("prefix", ""))
        seen_prefixes.append(prefix)
        return real_mkstemp(*args, **kwargs)  # type: ignore[arg-type]

    long_name = "a" * 80 + ".txt"
    with patch("lokarpg.core.builder.tempfile.mkstemp", side_effect=spy_mkstemp):
        _atomic_write_text(tmp_path / long_name, "ok")
    assert seen_prefixes and all(p == ".lokarpg-" for p in seen_prefixes)

    seen_prefixes.clear()
    unit = _make_unit("u1", "Hello")
    parsed = ParsedProject(
        profile=_make_profile(tmp_path),
        units=[unit],
        logic_scan=LogicScanReport(),
    )
    with (
        patch("lokarpg.core.builder.tempfile.mkstemp", side_effect=spy_mkstemp),
        patch.object(
            builder_mod, "_replace_with_retry", wraps=builder_mod._replace_with_retry
        ) as spy_rep,
    ):
        export_review_xlsx(parsed, {"u1": "Halo"}, tmp_path / ("b" * 80 + ".xlsx"))
    assert seen_prefixes and all(p == ".lokarpg-" for p in seen_prefixes)
    assert spy_rep.call_count >= 1


def test_c2_m15_import_mtool_warns_duplicate_key_and_matches_crlf_key(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    unit = _make_unit("u_crlf", "Line1\nLine2")
    parsed = ParsedProject(
        profile=_make_profile(tmp_path),
        units=[unit],
        logic_scan=LogicScanReport(),
    )
    mtool_path = tmp_path / "mtool_dup.json"
    mtool_path.write_text(
        '{"Line1\\r\\nLine2": "Baris1\\nBaris2", "Line1\\r\\nLine2": "Baris1B\\nBaris2B"}',
        encoding="utf-8",
    )
    with caplog.at_level(logging.WARNING):
        mapped = import_mtool_json(mtool_path, parsed)
    assert mapped == {"u_crlf": "Baris1B\nBaris2B"}
    assert any("duplicate" in rec.message.lower() for rec in caplog.records)


def test_c2_low7_8_apply_delta_patch_uses_read_bytes_capped(tmp_path: Path) -> None:
    game_root = tmp_path / "game"
    prof = _make_minimal_game(
        game_root,
        [
            {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
            {"code": 401, "indent": 0, "parameters": ["Hello"]},
        ],
    )
    parsed = extract_project(prof)
    unit = parsed.units[0]
    delta_path = tmp_path / "delta.json"
    delta = DeltaPatchFile(
        source_game_title="Test",
        entries=(
            DeltaPatchEntry(
                unit_id=unit.unit_id,
                file_name=unit.file_name,
                location=unit.location,
                bucket=unit.bucket,
                source_hash=hash_source_text(unit.source_text),
                translation="Halo",
            ),
        ),
    )
    delta_path.write_text(delta.model_dump_json(), encoding="utf-8")
    out_zip = tmp_path / "patch.zip"

    with patch.object(
        builder_mod, "_read_bytes_capped", wraps=builder_mod._read_bytes_capped
    ) as spy_read:
        _, _, matched = apply_delta_patch(game_root, delta_path, out_zip, force_fallback_font=True)
    assert matched == 1
    assert any(call.args[0] == delta_path for call in spy_read.call_args_list)


# --- SQLite Cache (C2-H2, C1-M19, C2-M12, C2-Low#6) ---


def test_c2_h2_translation_cache_close_passive_and_closes_on_error(tmp_path: Path) -> None:
    cache = TranslationCache(tmp_path / "cache.sqlite")
    executed: list[str] = []
    closed_flag = False

    class FakeConn:
        def execute(self, sql: str, *args: object) -> object:
            executed.append(sql)
            if "wal_checkpoint" in sql:
                raise RuntimeError("boom")
            return None

        def close(self) -> None:
            nonlocal closed_flag
            closed_flag = True

    cache._conn.close()
    cache._conn = FakeConn()  # type: ignore[assignment]
    with pytest.raises(RuntimeError, match="boom"):
        cache.close()
    assert any("PASSIVE" in sql for sql in executed)
    assert closed_flag is True
    assert cache._closed is True


def test_c1_m19_async_cache_writer_close_resets_task_on_drain_error(tmp_path: Path) -> None:
    async def run() -> None:
        with TranslationCache(tmp_path / "cache.sqlite") as cache:
            async with AsyncCacheWriter(cache) as writer:
                with (
                    patch.object(
                        writer, "_drain_pending_sync", side_effect=RuntimeError("drain fail")
                    ),
                    pytest.raises(RuntimeError, match="drain fail"),
                ):
                    await writer.close()
                assert writer._task is None

    asyncio.run(run())


def test_w22_async_cache_writer_close_honors_class_drain_patch(tmp_path: Path) -> None:
    async def run() -> None:
        with TranslationCache(tmp_path / "cache_cls.sqlite") as cache:
            async with AsyncCacheWriter(cache) as writer:
                with (
                    patch.object(
                        AsyncCacheWriter,
                        "_drain_pending_sync",
                        side_effect=RuntimeError("cls drain fail"),
                    ),
                    pytest.raises(RuntimeError, match="cls drain fail"),
                ):
                    await writer.close()
                assert writer._task is None

    asyncio.run(run())


def test_c2_m12_jobs_index_exists(tmp_path: Path) -> None:
    db_path = tmp_path / "cache.sqlite"
    with TranslationCache(db_path):
        pass
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='jobs'"
        ).fetchall()
    finally:
        conn.close()
    assert "idx_jobs_project_updated" in {r[0] for r in rows}


def test_c2_low6_non_ascii_project_root_casefold(tmp_path: Path) -> None:
    db_path = tmp_path / "cache.sqlite"
    stored_root = str(tmp_path / "CAFÉ_Game")
    query_root = Path(str(tmp_path / "café_game"))
    with TranslationCache(db_path) as cache:
        cache.create_job(
            job_id="job-cafe",
            project_root=stored_root,
            mode="free",
            provider="google",
            model_id="gtx",
            config={"source_lang": "en"},
            total_units=1,
        )
        # Patch cache's module reference instead of global os.name so pathlib stays POSIX on Linux.
        fake_os = SimpleNamespace(name="nt", path=os.path)
        with patch("lokarpg.core.cache.os", fake_os):
            latest = cache.get_latest_job_for_project(query_root)
    assert latest is not None
    assert latest.job_id == "job-cafe"


# --- Engine, Layout, Scanner, Validator, Shield (C2-H3..5, C2-M8..11, C2-Low#4, C1-H14) ---


def test_c2_h3_visumz_camelcase_ui_area_width_and_fallback(tmp_path: Path) -> None:
    flags_camel = PluginFlags(
        visumz_core_engine=True,
        plugin_params={
            "VisuMZ_0_CoreEngine": {
                "Resolution:struct": json.dumps(
                    {"ScreenWidth:num": "1280", "uiAreaWidth:num": "960"}
                )
            }
        },
    )
    cfg = resolve_layout_config(_make_profile(tmp_path / "g1", engine="mz", plugins=flags_camel))
    assert cfg.box_width == 960

    flags_no_ui = PluginFlags(
        visumz_core_engine=True,
        plugin_params={
            "VisuMZ_0_CoreEngine": {"Resolution:struct": json.dumps({"ScreenWidth:num": "1280"})}
        },
    )
    cfg_fb = resolve_layout_config(_make_profile(tmp_path / "g2", engine="mz", plugins=flags_no_ui))
    assert cfg_fb.box_width == 816


def test_c2_h4_layout_override_does_not_leak_across_branches(tmp_path: Path) -> None:
    cmd_list = [
        {"code": 111, "indent": 0, "parameters": [0, 1, 0]},
        {
            "code": 357,
            "indent": 1,
            "parameters": [
                "VisuMZ_1_MessageCore",
                "MessageWindowProperties",
                "MsgProps",
                {"Width:num": "500", "Rows:num": "2", "WordWrap:eval": "true"},
            ],
        },
        {"code": 101, "indent": 1, "parameters": ["", 0, 0, 2, ""]},
        {"code": 401, "indent": 1, "parameters": ["Inside if."]},
        {"code": 411, "indent": 0, "parameters": []},
        {"code": 101, "indent": 1, "parameters": ["", 0, 0, 2, ""]},
        {"code": 401, "indent": 1, "parameters": ["Inside else."]},
        {"code": 412, "indent": 0, "parameters": []},
        {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, ""]},
        {"code": 401, "indent": 0, "parameters": ["After branch."]},
        {"code": 102, "indent": 0, "parameters": [["Yes", "No"], 1, 0, 2, 0]},
        {"code": 402, "indent": 0, "parameters": [0, "Yes"]},
        {
            "code": 357,
            "indent": 1,
            "parameters": [
                "VisuMZ_1_MessageCore",
                "MessageWindowProperties",
                "MsgProps",
                {"Width:num": "400", "Rows:num": "3", "WordWrap:eval": "true"},
            ],
        },
        {"code": 101, "indent": 1, "parameters": ["", 0, 0, 2, ""]},
        {"code": 401, "indent": 1, "parameters": ["Choice yes."]},
        {"code": 402, "indent": 0, "parameters": [1, "No"]},
        {"code": 101, "indent": 1, "parameters": ["", 0, 0, 2, ""]},
        {"code": 401, "indent": 1, "parameters": ["Choice no."]},
        {"code": 404, "indent": 0, "parameters": []},
        {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, ""]},
        {"code": 401, "indent": 0, "parameters": ["After choice."]},
    ]
    parsed = extract_project(_make_minimal_game(tmp_path, cmd_list, engine="mz"))
    blocks = parsed.dialogue_blocks
    assert len(blocks) == 6
    assert blocks[0].layout_width == 500
    assert blocks[0].layout_rows == 2
    assert blocks[0].layout_word_wrap is True
    assert blocks[1].layout_width is None
    assert blocks[1].layout_rows is None
    assert blocks[1].layout_word_wrap is None
    assert blocks[2].layout_width is None
    assert blocks[3].layout_width == 400
    assert blocks[3].layout_rows == 3
    assert blocks[4].layout_width is None
    assert blocks[5].layout_width is None


def test_c2_h5_logic_scanner_scans_122_script_and_205_move_route() -> None:
    cmd_list = [
        {"code": 122, "indent": 0, "parameters": [1, 1, 0, 4, "'SecretQuest'"]},
        {
            "code": 205,
            "indent": 0,
            "parameters": [
                -1,
                {
                    "list": [
                        {"code": 45, "parameters": ["this.check('DoorKey')"]},
                        {"code": 0, "parameters": []},
                    ]
                },
            ],
        },
    ]
    hits: list = []
    counts: dict[str, int] = {}
    _scan_command_list(cmd_list, "Map001.json", "ev1", "scene1", set(), hits, counts, set())
    found = {h.literal for h in hits}
    assert "SecretQuest" in found
    assert "DoorKey" in found


def test_c2_m8_collect_command_skeleton_collapses_mz_speakers_symmetrically() -> None:
    orig = [
        {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, "Alice"]},
        {"code": 401, "indent": 0, "parameters": ["Hello"]},
        {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, "Bob"]},
        {"code": 401, "indent": 0, "parameters": ["Hi"]},
    ]
    translated_ok = [
        {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, "Alisa"]},
        {"code": 401, "indent": 0, "parameters": ["Halo"]},
        {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, "Bobi"]},
        {"code": 401, "indent": 0, "parameters": ["Hai"]},
    ]
    orig_skel, _ = collect_command_skeleton(orig, "orig")
    tr_skel, _ = collect_command_skeleton(translated_ok, "tr")
    assert len(orig_skel) == 1
    assert orig_skel == tr_skel


def test_mz_skeleton_merge_different_speakers_to_same_translation(tmp_path: Path) -> None:
    """Two adjacent MZ boxes with distinct speakers translated to the same speaker must pass."""
    from lokarpg.core.builder import build_patch_zip
    from lokarpg.core.layout import apply_layout
    from lokarpg.engines.rm_json.inspector import inspect_project
    from lokarpg.engines.rm_json.parser import extract_project

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    (data_dir / "System.json").write_text(
        '{"gameTitle": "MZ Merge", "currencyUnit": "G", "terms": {}}',
        encoding="utf-8",
    )
    (data_dir / "MapInfos.json").write_text(
        '[null, {"id": 1, "name": "Town"}]',
        encoding="utf-8",
    )
    (data_dir / "Map001.json").write_text(
        '{"events": [null, {"id": 1, "name": "EV001", "pages": [{"list": ['
        '{"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, "Townsman"]},'
        '{"code": 401, "indent": 0, "parameters": ["Hello there."]},'
        '{"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, "Villager"]},'
        '{"code": 401, "indent": 0, "parameters": ["Nice weather today."]},'
        '{"code": 0, "indent": 0, "parameters": []}'
        "]}]}]}",
        encoding="utf-8",
    )
    js_dir = tmp_path / "js"
    js_dir.mkdir()
    (js_dir / "rmmz_core.js").write_text("// mz", encoding="utf-8")

    profile = inspect_project(tmp_path)
    parsed = extract_project(profile)
    translations: dict[str, str] = {}
    for unit in parsed.units:
        if unit.source_text in ("Townsman", "Villager"):
            translations[unit.unit_id] = "Warga"
        elif unit.source_text == "Hello there.":
            translations[unit.unit_id] = "Halo di sana."
        elif unit.source_text == "Nice weather today.":
            translations[unit.unit_id] = "Cuaca hari ini cerah."

    plan = apply_layout(parsed, translations)
    zip_path = tmp_path / "patch-id.zip"
    build_patch_zip(parsed, translations, zip_path, layout_plan=plan)
    assert zip_path.is_file()


def test_mz_skeleton_split_same_speaker_with_blank_or_quarantined_second_box(
    tmp_path: Path,
) -> None:
    """Adjacent MZ boxes with same speaker where box 2 is blank/untranslated must not fail."""
    from lokarpg.core.builder import build_patch_zip
    from lokarpg.core.layout import apply_layout
    from lokarpg.engines.rm_json.inspector import inspect_project
    from lokarpg.engines.rm_json.parser import extract_project

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    (data_dir / "System.json").write_text(
        '{"gameTitle": "MZ Split", "currencyUnit": "G", "terms": {}}',
        encoding="utf-8",
    )
    (data_dir / "MapInfos.json").write_text(
        '[null, {"id": 1, "name": "Gate"}]',
        encoding="utf-8",
    )
    (data_dir / "Map001.json").write_text(
        '{"events": [null, {"id": 1, "name": "EV001", "pages": [{"list": ['
        '{"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, "Guard"]},'
        '{"code": 401, "indent": 0, "parameters": ["Halt!"]},'
        '{"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, "Guard"]},'
        '{"code": 401, "indent": 0, "parameters": ["   "]},'
        '{"code": 0, "indent": 0, "parameters": []}'
        "]}]}]}",
        encoding="utf-8",
    )
    js_dir = tmp_path / "js"
    js_dir.mkdir()
    (js_dir / "rmmz_core.js").write_text("// mz", encoding="utf-8")

    profile = inspect_project(tmp_path)
    parsed = extract_project(profile)
    translations: dict[str, str] = {}
    for unit in parsed.units:
        if unit.source_text == "Guard":
            translations[unit.unit_id] = "Penjaga"
        elif unit.source_text == "Halt!":
            translations[unit.unit_id] = "Berhenti!"

    plan = apply_layout(parsed, translations)
    zip_path = tmp_path / "patch-id.zip"
    build_patch_zip(parsed, translations, zip_path, layout_plan=plan)
    assert zip_path.is_file()


def test_c2_m10_inject_hendrix_csv_applies_dynamic_face_margin(tmp_path: Path) -> None:
    csv_path = tmp_path / "game_messages.csv"
    long_line = "\\af[1] " + " ".join(["panjang"] * 6)
    csv_path.write_text(f"Original,en\n{long_line},{long_line}\n", encoding="utf-8")
    info = ExternalLocalizationInfo(
        plugin_name="Hendrix_Localization",
        adapter_kind="hendrix_csv",
        file_rel_path="game_messages.csv",
        available_languages=("en",),
        default_language="en",
        selected_source_language="en",
        delimiter=",",
    )
    prof = _make_profile(tmp_path, external_localization=info)
    cfg = LayoutConfig(
        box_width=816,
        font_size=28,
        padding=0,
        face_indent=168,
        default_rows=4,
    )
    out_path = tmp_path / "out.csv"
    inject_hendrix_csv(
        prof,
        {"ext_csv:game_messages.csv:r2": long_line},
        out_path,
        layout_config=cfg,
        force_fallback=True,
    )
    import csv

    with out_path.open("r", encoding="utf-8", newline="") as handle:
        out_rows = list(csv.reader(handle))
    assert "\n" in out_rows[1][1]


def test_c2_m11_step_font_size_relative_plus_minus_and_icon_width_locked() -> None:
    assert _ICON_WIDTH_PX == 34.0
    tok_up = EscapeToken(kind="ESCAPE_YANFLY", raw="\\fs[+4]", code_key="\\fs[+4]")
    tok_dn = EscapeToken(kind="ESCAPE_YANFLY", raw="\\fs[-4]", code_key="\\fs[-4]")
    assert _step_font_size(tok_up, 28, 28) == 32
    assert _step_font_size(tok_dn, 28, 28) == 24


def test_c2_low4_and_c1_h14_tokenize_mv_escapes_slug_opt_out_and_parity() -> None:
    mv_tokens = tokenize_mv_escapes("[note] hello", enable_mz_slug_macros=False)
    assert all(t.raw != "[note]" for t in mv_tokens)
    default_tokens = tokenize_mv_escapes("[hero] hi")
    assert any(t.kind == "ESCAPE_CORE" and t.raw == "[hero]" for t in default_tokens)

    sample = "Hello \\C[2]hero\\C[0], if(s[1])\\I[5] <br> %1 [item] en(v[2]==1)!"
    toks = tokenize_mv_escapes(sample)
    assert "".join(t.raw for t in toks) == sample


def test_c2_h4_extract_project_smoke_mv(tmp_path: Path) -> None:
    prof = _make_minimal_game(
        tmp_path,
        [
            {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
            {"code": 401, "indent": 0, "parameters": ["[note] test line."]},
        ],
    )
    parsed = extract_project(prof)
    assert len(parsed.units) == 1


# --- Rules, Post-Edit, QA & Dead Code (C2-H6..8, C2-M5, C2-Low#2/3, C1-H13) ---


def test_c2_h6_decade_ke_10_an_preserved_and_hp_space_kept() -> None:
    editor = PostEditor()
    assert editor.postedit("Tahun ke-10-an sangat ramai.", bucket="DIALOGUE") == (
        "Tahun ke-10-an sangat ramai."
    )
    assert editor.postedit("Cek HP-ku, HP-mu, dan HP-nya!", bucket="DIALOGUE") == (
        "Cek HP ku, HP mu, dan HP nya!"
    )
    u = _make_unit("u_dec", "The 10th year.")
    flags = {i.code for i in check_unit_qa(u, "Tahun ke-10-an sangat ramai.")}
    assert "qa_forbidden_format" not in flags


def test_c2_h7_deity_nya_ku_mu_prepositions_preserved_in_context() -> None:
    editor = PostEditor()
    text = "Kami berdoa kepada Tuhan, percaya pada-Nya, kepada-Nya, dan milik-Nya."
    out = editor.postedit(text, bucket="DIALOGUE")
    assert "pada-Nya" in out
    assert "kepada-Nya" in out
    assert "milik-Nya" in out

    u = _make_unit("u_deity", "We pray to God, trusting Him.")
    for phrase in ("percaya pada-Nya.", "berdoa kepada-Nya.", "ini milik-Nya."):
        issues = check_unit_qa(u, f"Kami memuja Tuhan dan {phrase}")
        assert not any(i.code == "qa_forbidden_format" for i in issues), (phrase, issues)


def test_c2_h8_narrator_bakal_sudi_sekali_verbs_and_amat_guards() -> None:
    editor = PostEditor()
    narr = editor.postedit("Aku nggak bakal sudi mundur.", bucket="DIALOGUE", speaker="NARRATOR")
    assert "banget" not in narr.lower()

    assert "banget" not in editor.postedit("Dia cepat sekali tebas musuh.", bucket="DIALOGUE")
    assert "banget" not in editor.postedit("Dia lama sekali jalan pulang.", bucket="DIALOGUE")

    assert editor.postedit("Nama saya Amat.", bucket="DIALOGUE") == "Namaku Amat."
    assert editor.postedit("Amat datang ke sini.", bucket="DIALOGUE") == "Amat datang ke sini."
    assert editor.postedit("Dia tidak amat senang.", bucket="DIALOGUE") == "Dia tidak amat senang."


def test_c2_m5_lord_of_the_flies_preserved_and_lord_aldric_translated() -> None:
    editor = PostEditor()
    assert editor.postedit("Baca Lord of the Flies.", bucket="DIALOGUE") == (
        "Baca Lord of the Flies."
    )
    assert editor.postedit("Hey, Lord Aldric!", bucket="DIALOGUE") == "Hei, Tuan Aldric!"


def test_c2_low2_3_dead_code_removed() -> None:
    import yaml

    from lokarpg.core import qa, shield, validator

    assert not hasattr(qa, "_load_formal_speakers")
    assert not hasattr(validator, "_normalize_command_skeleton")
    assert not hasattr(shield, "_YANFLY_ANGLE_RE")

    rules_path = Path("src/lokarpg/data/en_id/postedit_rules_id.yaml")
    data = yaml.safe_load(rules_path.read_text(encoding="utf-8"))
    for section_rules in data.get("registers", {}).values():
        for rule in section_rules:
            assert not (
                rule.get("pattern") == "diri Anda" and rule.get("replacement") == "diri Anda"
            )


def test_c1_h13_posteditor_output_parity() -> None:
    editor = PostEditor()
    assert editor.postedit("\\C[2]STOP!\\C[0]", source_text="STOP!", bucket="DIALOGUE") == (
        "\\C[2]STOP!\\C[0]"
    )
    assert editor.postedit("I am happy.", source_text="I am happy.", bucket="DIALOGUE") == (
        "I am happy."
    )
