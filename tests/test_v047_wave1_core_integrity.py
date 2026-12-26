"""Wave 1 v0.4.7 TDD tests: layout, Hendrix CP932, import precedence, validator, shield, xlsx."""

from __future__ import annotations

import csv
import gc
import json
import warnings
from pathlib import Path

import openpyxl
import pytest

from lokarpg.core.builder import (
    apply_delta_patch,
    export_delta_patch,
    export_review_xlsx,
    import_mtool_json,
    import_review_xlsx,
    resolve_cached_translations,
)
from lokarpg.core.cache import TranslationCache, build_cache_key, hash_source_text
from lokarpg.core.layout import TextWidthMeasurer, paginate_dialogue_lines
from lokarpg.core.models import (
    CacheEntry,
    DatabaseTerms,
    ExternalLocalizationInfo,
    FontInfo,
    LogicScanReport,
    ParsedProject,
    PluginFlags,
    ProjectProfile,
    TextUnit,
    UnitProgressRecord,
)
from lokarpg.core.precedence import build_unit_manual_xlsx_key
from lokarpg.core.shield import (
    normalize_for_translation,
    restore_normalization,
    tokenize_mv_escapes,
)
from lokarpg.core.validator import validate_batch
from lokarpg.engines.rm_json.external_l10n import inject_hendrix_csv


def _make_profile(
    root: Path,
    *,
    engine: str = "mv",
    custom_text_macros: tuple[str, ...] = (),
    external_l10n: ExternalLocalizationInfo | None = None,
) -> ProjectProfile:
    app_root = root / "www" if engine == "mv" else root
    data_dir = app_root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    return ProjectProfile(
        project_root=root,
        app_root=app_root,
        data_dir=data_dir,
        engine=engine,  # type: ignore[arg-type]
        game_title="Wave1Test",
        plugins=PluginFlags(custom_text_macros=custom_text_macros),
        font=FontInfo(),
        database=DatabaseTerms(),
        external_localization=external_l10n,
    )


# ---------------------------------------------------------------------------
# 1. P0-1: Mid-block standalone namebox must never overflow max_rows (4 lines)
# ---------------------------------------------------------------------------


def test_p0_1_mid_block_standalone_namebox_non_wordwrap_respects_max_rows() -> None:
    lines = [
        "Narration 1",
        "Narration 2",
        r"\N<Bob>",
        "Bob 1",
        "Bob 2",
        "Bob 3",
        "Bob 4",
        "Bob 5",
        "Bob 6",
    ]
    pages = paginate_dialogue_lines(lines, max_rows=4, word_wrap_mode=False)
    assert len(pages) >= 3
    for page in pages:
        assert len(page) <= 4, f"Page overflowed max_rows=4: {page!r}"
    # Bob's namebox must carry into subsequent Bob pages without dropping any Bob line.
    assert pages[1][0] == r"\N<Bob>"
    assert pages[2][0] == r"\N<Bob>"
    flat_content = [ln for p in pages for ln in p if ln != r"\N<Bob>"]
    assert flat_content == ["Narration 1", "Narration 2", *(f"Bob {i}" for i in range(1, 7))]


def test_p0_1_mid_block_standalone_namebox_word_wrap_mode_respects_max_rows(
    tmp_path: Path,
) -> None:
    profile = _make_profile(tmp_path, engine="mv")
    measurer = TextWidthMeasurer(profile, force_fallback=True)
    lines = [
        "Narration 1",
        "Narration 2",
        r"\N<Bob>",
        "Bob 1",
        "Bob 2",
        "Bob 3",
        "Bob 4",
        "Bob 5",
        "Bob 6",
    ]
    pages = paginate_dialogue_lines(
        lines,
        max_rows=4,
        word_wrap_mode=True,
        measurer=measurer,
        max_width=600.0,
    )
    assert len(pages) >= 3
    for page in pages:
        assert len(page) <= 4, f"Word-wrap page overflowed max_rows=4: {page!r}"
    assert pages[1][0] == r"\N<Bob>"
    assert pages[2][0] == r"\N<Bob>"
    flat_content = [ln for p in pages for ln in p if ln != r"\N<Bob>"]
    assert flat_content == ["Narration 1", "Narration 2", *(f"Bob {i}" for i in range(1, 7))]


# ---------------------------------------------------------------------------
# 2. P0-2: Hendrix CSV CP932 fallback to utf-8-sig on non-CP932 characters
# ---------------------------------------------------------------------------


def test_p0_2_hendrix_csv_cp932_falls_back_to_utf8_sig_on_non_cp932_chars(
    tmp_path: Path,
) -> None:
    csv_rel = "game_messages.csv"
    src_csv = tmp_path / csv_rel
    rows = [
        ["Original", "JA"],
        ["こんにちは", "こんにちは"],
        ["カフェへ行こう", "カフェへ行こう"],
    ]
    with src_csv.open("w", encoding="cp932", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\r\n")
        writer.writerows(rows)

    ext_info = ExternalLocalizationInfo(
        adapter_kind="hendrix_csv",
        plugin_name="Hendrix_Localization",
        file_rel_path=csv_rel,
        delimiter=",",
        default_language="JA",
        available_languages=("JA",),
        selected_source_language="JA",
    )
    profile = _make_profile(tmp_path, engine="mz", external_l10n=ext_info)
    out_csv = tmp_path / "staged" / "game_messages.csv"
    # Contains em-dash, curly quotes, and Latin accent (é) outside Shift-JIS (cp932).
    tr_text = "“Kafé itu tutup — ayo pergi!”"
    result_path = inject_hendrix_csv(
        profile,
        {"ext_csv:game_messages.csv:r3": tr_text},
        out_csv,
    )
    raw = result_path.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")
    with result_path.open("r", encoding="utf-8-sig", newline="") as handle:
        parsed_rows = list(csv.reader(handle))
    assert parsed_rows[0] == ["Original", "JA"]
    assert parsed_rows[1] == ["こんにちは", "こんにちは"]
    assert parsed_rows[2] == ["カフェへ行こう", tr_text]


# ---------------------------------------------------------------------------
# 3. P0-3: import_review_xlsx & import_mtool_json must not overwrite job_key MT
# ---------------------------------------------------------------------------


def test_p0_3_import_review_xlsx_and_mtool_preserve_job_key_mt(tmp_path: Path) -> None:
    profile = _make_profile(tmp_path, engine="mv")
    u1 = TextUnit(
        unit_id="Map001.json:ev1:p0:0",
        file_name="Map001.json",
        location="events[1].pages[0].list[0]",
        bucket="DIALOGUE",
        speaker="Hero",
        source_text="Hello world!",
    )
    u2 = TextUnit(
        unit_id="Map001.json:ev2:p0:0",
        file_name="Map001.json",
        location="events[2].pages[0].list[0]",
        bucket="DIALOGUE",
        speaker="Mage",
        source_text="Good morning!",
    )
    parsed = ParsedProject(profile=profile, units=(u1, u2), logic_scan=LogicScanReport())

    key1 = build_cache_key(
        mode="ai_cerdas",
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        prompt_ver="v1",
        glossary_hash="g",
        pronoun_matrix_hash="p",
        style_guide_hash="s",
        speaker_id=u1.speaker,
        context_bucket=u1.bucket,
        normalized_source=u1.source_text,
        source_lang="en",
    )
    key2 = build_cache_key(
        mode="ai_cerdas",
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        prompt_ver="v1",
        glossary_hash="g",
        pronoun_matrix_hash="p",
        style_guide_hash="s",
        speaker_id=u2.speaker,
        context_bucket=u2.bucket,
        normalized_source=u2.source_text,
        source_lang="en",
    )

    db_path = tmp_path / "p03.db"
    with TranslationCache(db_path) as cache:
        cache.create_job("job-1", tmp_path, mode="ai_cerdas", provider="gemini", model_id="m")
        cache.register_job_units(
            "job-1",
            [
                UnitProgressRecord(
                    job_id="job-1",
                    unit_id=u1.unit_id,
                    file_name=u1.file_name,
                    cache_key=key1,
                    status="translated",
                ),
                UnitProgressRecord(
                    job_id="job-1",
                    unit_id=u2.unit_id,
                    file_name=u2.file_name,
                    cache_key=key2,
                    status="translated",
                ),
            ],
        )
        cache.upsert_translations(
            [
                CacheEntry(
                    cache_key=key1,
                    source_hash=hash_source_text(u1.source_text),
                    context_bucket=u1.bucket,
                    speaker_id=u1.speaker,
                    mode="ai_cerdas",
                    provider="gemini",
                    model_id="gemini-3.5-flash-lite",
                    source_text=u1.source_text,
                    translated_text="Halo dunia MT!",
                    origin="ai_cerdas",
                    source_lang="en",
                ),
                CacheEntry(
                    cache_key=key2,
                    source_hash=hash_source_text(u2.source_text),
                    context_bucket=u2.bucket,
                    speaker_id=u2.speaker,
                    mode="ai_cerdas",
                    provider="gemini",
                    model_id="gemini-3.5-flash-lite",
                    source_text=u2.source_text,
                    translated_text="Selamat pagi MT!",
                    origin="ai_cerdas",
                    source_lang="en",
                ),
            ]
        )

        xlsx_path = tmp_path / "review.xlsx"
        export_review_xlsx(parsed, {u1.unit_id: "Halo dunia XLSX!"}, xlsx_path)
        assert import_review_xlsx(xlsx_path, cache, parsed=parsed, job_id="job-1") == 1

        # Original MT job_key must stay intact; resolution wins via T1/T2.
        mt1 = cache.get_translation(key1)
        assert mt1 is not None
        assert mt1.origin == "ai_cerdas"
        assert mt1.translated_text == "Halo dunia MT!"

        mtool_path = tmp_path / "mtool.json"
        mtool_path.write_text(
            json.dumps({"Good morning!": "Selamat pagi MTool!"}),
            encoding="utf-8",
        )
        import_mtool_json(mtool_path, parsed, cache, source_lang="en")

        mt2 = cache.get_translation(key2)
        assert mt2 is not None
        assert mt2.origin == "ai_cerdas"
        assert mt2.translated_text == "Selamat pagi MT!"

        resolved, _ = resolve_cached_translations(parsed, cache, job_id="job-1")
        assert resolved[u1.unit_id] == "Halo dunia XLSX!"
        assert resolved[u2.unit_id] == "Selamat pagi MTool!"


# ---------------------------------------------------------------------------
# 4. P0-4: import_mtool_json must not skip sibling units after T1 editor edit
# ---------------------------------------------------------------------------


def test_p0_4_import_mtool_json_does_not_skip_sibling_after_t1_editor_edit(
    tmp_path: Path,
) -> None:
    profile = _make_profile(tmp_path, engine="mv")
    u1 = TextUnit(
        unit_id="Map001.json:ev1:p0:0",
        file_name="Map001.json",
        location="events[1].pages[0].list[0]",
        bucket="DIALOGUE",
        speaker="Alice",
        source_text="Hello",
    )
    u2 = TextUnit(
        unit_id="Map001.json:ev2:p0:0",
        file_name="Map001.json",
        location="events[2].pages[0].list[0]",
        bucket="DIALOGUE",
        speaker="Bob",
        source_text="Hello",
    )
    parsed = ParsedProject(profile=profile, units=(u1, u2), logic_scan=LogicScanReport())

    db_path = tmp_path / "p04.db"
    with TranslationCache(db_path) as cache:
        cache.create_job("job-sib", tmp_path, mode="ai_cerdas", provider="gemini", model_id="m")
        u1_t1_key = build_unit_manual_xlsx_key(
            u1.unit_id, u1.speaker, u1.bucket, u1.source_text, source_lang="en"
        )
        cache.upsert_translations(
            [
                CacheEntry(
                    cache_key=u1_t1_key,
                    source_hash=hash_source_text(u1.source_text),
                    context_bucket=u1.bucket,
                    speaker_id=u1.speaker,
                    mode="human",
                    provider="manual",
                    model_id="editor",
                    source_text=u1.source_text,
                    translated_text="Halo A",
                    origin="human_edit",
                    source_lang="en",
                )
            ]
        )

        mtool_path = tmp_path / "mtool_sib.json"
        mtool_path.write_text(json.dumps({"Hello": "Halo A"}), encoding="utf-8")
        import_mtool_json(mtool_path, parsed, cache, source_lang="en")

        resolved, _ = resolve_cached_translations(parsed, cache, job_id="job-sib")
        assert resolved[u1.unit_id] == "Halo A"
        assert resolved[u2.unit_id] == "Halo A"


def test_p0_4_import_mtool_json_shared_collision_isolates_t1_and_imports_sibling(
    tmp_path: Path,
) -> None:
    profile = _make_profile(tmp_path, engine="mv")
    u1 = TextUnit(
        unit_id="Map001.json:ev1:p0:0",
        file_name="Map001.json",
        location="events[1].pages[0].list[0]",
        bucket="DIALOGUE",
        speaker="Hero",
        source_text="Yes",
    )
    u2 = TextUnit(
        unit_id="Map001.json:ev2:p0:0",
        file_name="Map001.json",
        location="events[2].pages[0].list[0]",
        bucket="DIALOGUE",
        speaker="Hero",
        source_text="Yes",
    )
    parsed = ParsedProject(profile=profile, units=(u1, u2), logic_scan=LogicScanReport())

    db_path = tmp_path / "p04_col.db"
    with TranslationCache(db_path) as cache:
        cache.create_job("job-col", tmp_path, mode="ai_cerdas", provider="gemini", model_id="m")
        u1_t1_key = build_unit_manual_xlsx_key(
            u1.unit_id, u1.speaker, u1.bucket, u1.source_text, source_lang="en"
        )
        cache.upsert_translations(
            [
                CacheEntry(
                    cache_key=u1_t1_key,
                    source_hash=hash_source_text(u1.source_text),
                    context_bucket=u1.bucket,
                    speaker_id=u1.speaker,
                    mode="human",
                    provider="manual",
                    model_id="editor",
                    source_text=u1.source_text,
                    translated_text="Siap!",
                    origin="human_edit",
                    source_lang="en",
                )
            ]
        )

        mtool_path = tmp_path / "mtool_col.json"
        mtool_path.write_text(json.dumps({"Yes": "Ya"}), encoding="utf-8")
        import_mtool_json(
            mtool_path,
            parsed,
            cache,
            allow_overwrite_human=False,
            source_lang="en",
        )

        resolved, _ = resolve_cached_translations(parsed, cache, job_id="job-col")
        assert resolved[u1.unit_id] == "Siap!"
        assert resolved[u2.unit_id] == "Ya"


# ---------------------------------------------------------------------------
# 5. P1-6: validate_batch & apply_delta_patch propagate enable_mz_slug_macros & custom_tags
# ---------------------------------------------------------------------------


def test_p1_6_validate_batch_and_apply_delta_patch_mv_vs_mz_and_custom_tags(
    tmp_path: Path,
) -> None:
    mv_profile = _make_profile(tmp_path / "mv_proj", engine="mv", custom_text_macros=("fx",))
    mz_profile = _make_profile(tmp_path / "mz_proj", engine="mz", custom_text_macros=("fx",))
    unit = TextUnit(
        unit_id="Actors:1:name",
        file_name="Actors.json",
        location="Actors[1].name",
        bucket="UI_MENU",
        speaker="",
        source_text="<fx>Check [status_bar]",
    )
    mv_parsed = ParsedProject(profile=mv_profile, units=(unit,), logic_scan=LogicScanReport())
    mz_parsed = ParsedProject(profile=mz_profile, units=(unit,), logic_scan=LogicScanReport())

    # On MV, [status_bar] is literal text and may be translated to [bilah_status].
    mv_rep = validate_batch(
        mv_parsed,
        {unit.unit_id: "<fx>Periksa [bilah_status]"},
        source_lang="en",
        custom_tags=("fx",),
        enable_mz_slug_macros=False,
    )
    assert unit.unit_id in mv_rep.accepted_translations
    assert not mv_rep.quarantined_units

    # On MZ, [status_bar] is treated as an MZ slug macro and must remain untouched.
    mz_rep = validate_batch(
        mz_parsed,
        {unit.unit_id: "<fx>Periksa [bilah_status]"},
        source_lang="en",
        custom_tags=("fx",),
        enable_mz_slug_macros=True,
    )
    assert unit.unit_id not in mz_rep.accepted_translations
    assert len(mz_rep.quarantined_units) == 1

    # End-to-end apply_delta_patch on MV must preserve custom_tags & disable MZ slug macros.
    mv_root = mv_profile.project_root
    (mv_profile.app_root / "js").mkdir(parents=True, exist_ok=True)
    (mv_profile.app_root / "js" / "plugins.js").write_text(
        'var $plugins = [{"name":"CustomMacro","status":true,"parameters":{"tag":"<fx>"}}];',
        encoding="utf-8",
    )
    (mv_profile.data_dir / "System.json").write_text(
        json.dumps({"gameTitle": "MVDelta", "terms": {}}),
        encoding="utf-8",
    )
    (mv_profile.data_dir / "MapInfos.json").write_text(
        json.dumps([None, {"id": 1, "name": "Room", "order": 1, "parentId": 0}]),
        encoding="utf-8",
    )
    (mv_profile.data_dir / "Map001.json").write_text(
        json.dumps(
            {
                "displayName": "",
                "events": [
                    None,
                    {
                        "id": 1,
                        "name": "EV001",
                        "note": "",
                        "pages": [
                            {
                                "list": [
                                    {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                                    {
                                        "code": 401,
                                        "indent": 0,
                                        "parameters": ["<fx>Check [status_bar]"],
                                    },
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
    from lokarpg.engines.rm_json.inspector import inspect_project
    from lokarpg.engines.rm_json.parser import extract_project

    inspected_mv = inspect_project(mv_root, source_lang="en")
    extracted_mv = extract_project(inspected_mv, source_lang="en")
    dlg_unit = next(u for u in extracted_mv.units if u.source_text == "<fx>Check [status_bar]")
    delta_path = tmp_path / "mv_delta.json"
    export_delta_patch(
        extracted_mv,
        {dlg_unit.unit_id: "<fx>Periksa [bilah_status]"},
        delta_path,
    )
    out_zip = tmp_path / "mv_patch.zip"
    _, _, matched_count = apply_delta_patch(
        mv_root,
        delta_path,
        out_zip,
        source_lang="en",
    )
    assert matched_count == 1
    import zipfile

    with zipfile.ZipFile(out_zip, "r") as zf:
        patched_map = json.loads(zf.read("www/data/Map001.json").decode("utf-8"))
    cmd_401 = next(
        cmd for cmd in patched_map["events"][1]["pages"][0]["list"] if cmd["code"] == 401
    )
    assert cmd_401["parameters"][0] == "<fx>Periksa [bilah_status]"


# ---------------------------------------------------------------------------
# 6. P1-8 & Wave 1.1: Fullwidth JP escapes, \u00a5 guard, and double leading space
# ---------------------------------------------------------------------------


def test_p1_8_fullwidth_angle_brace_escapes_and_halfwidth_yen_guard() -> None:
    # Fullwidth angle/brace/punctuation escapes must tokenize as escape codes, not TEXT.
    for sample in ("￥Ｎ＜勇者＞", "＼ｎ＜勇者＞", "￥｛", "￥｝", "￥！"):
        toks = tokenize_mv_escapes(sample)
        assert len(toks) == 1, f"Expected single escape token for {sample!r}, got {toks!r}"
        assert toks[0].kind != "TEXT", f"Fullwidth escape leaked as TEXT: {sample!r}"

    # Halfwidth yen (\u00a5) valid RPG Maker escapes must tokenize as escapes.
    for sample in ("\u00a5N[1]", "\u00a5C[2]", "\u00a5!", "\u00a5{", "\u00a5}"):
        toks = tokenize_mv_escapes(sample)
        assert len(toks) == 1, f"Expected single escape token for {sample!r}, got {toks!r}"
        assert toks[0].kind != "TEXT", f"Halfwidth yen escape leaked as TEXT: {sample!r}"

    # Currency amounts (\u00a51000, \u00a5 500) must remain plain TEXT.
    for price in ("\u00a51000", "\u00a5 500", "Harga \u00a51,200 saja"):
        toks = tokenize_mv_escapes(price)
        assert all(t.kind == "TEXT" for t in toks), f"Currency misclassified as escape: {toks!r}"


def test_w1_1_restore_normalization_prevents_double_leading_space() -> None:
    # Case 1: leading space + leading ornaments where MT returns a leading space.
    st_orn = normalize_for_translation(" ...Hello", bucket="DIALOGUE", source_lang="en")
    restored_orn = restore_normalization(" Halo", st_orn)
    assert not restored_orn.startswith("  ")
    assert restored_orn == " ...Halo"

    # Case 2: leading space + speaker prefix where MT returns a leading space.
    st_sp = normalize_for_translation(" Alice: Hello", bucket="DIALOGUE", source_lang="en")
    restored_sp = restore_normalization(" Halo", st_sp)
    assert "  " not in restored_sp
    assert restored_sp == " Alice: Halo"

    # Case 3: leading space + BATTLE_LOG static phrase starting with space.
    st_bl = normalize_for_translation(" は%1を唱えた！", bucket="BATTLE_LOG", source_lang="ja")
    restored_bl = restore_normalization(" merapal %1!", st_bl)
    assert not restored_bl.startswith("  ")
    assert restored_bl == " merapal %1!"


# ---------------------------------------------------------------------------
# 7. Wave 5.2: _close_write_only_workbook closes cleanly on error path without warning
# ---------------------------------------------------------------------------


def test_w5_2_close_write_only_workbook_error_path_no_unraisable_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lokarpg.core.builder import _close_write_only_workbook

    wb = openpyxl.Workbook(write_only=True)
    ws_used = wb.create_sheet(title="Review")
    ws_used.append(["unit_id", "source"])
    ws_unused = wb.create_sheet(title="Unused")
    assert getattr(ws_used, "_writer", None) is not None
    assert getattr(ws_unused, "_writer", None) is None

    unused_close_called = False
    orig_unused_close = ws_unused.close

    def _spy_close() -> None:
        nonlocal unused_close_called
        unused_close_called = True
        orig_unused_close()

    monkeypatch.setattr(ws_unused, "close", _spy_close)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        _close_write_only_workbook(wb)
        del ws_used, ws_unused, wb
        gc.collect()

    assert not unused_close_called, "Unused WriteOnlyWorksheet.close() should not spawn a temp file"
    unraisable = [
        w for w in caught if issubclass(w.category, pytest.PytestUnraisableExceptionWarning)
    ]
    assert not unraisable, f"Unexpected unraisable warnings: {unraisable!r}"


def test_p0_1_word_wrap_leading_namebox_and_mid_block_speaker_switch_no_orphan(
    tmp_path: Path,
) -> None:
    profile = _make_profile(tmp_path, engine="mv")
    measurer = TextWidthMeasurer(profile, force_fallback=True)
    lines = [
        r"\N<Alice>",
        "Alice 1",
        "Alice 2",
        r"\N<Bob>",
        "Bob 1",
        "Bob 2",
        "Bob 3",
    ]
    pages = paginate_dialogue_lines(
        lines,
        max_rows=4,
        word_wrap_mode=True,
        measurer=measurer,
        max_width=600.0,
    )
    assert len(pages) >= 2
    for page in pages:
        assert len(page) <= 4, f"Page overflowed max_rows=4: {page!r}"
        assert page[-1] != r"\N<Bob>", f"Orphan standalone namebox at end of page: {page!r}"
    assert pages[0][0] == r"\N<Alice>"
    assert pages[1][0] == r"\N<Bob>"
    flat_content = [ln for p in pages for ln in p if ln not in (r"\N<Alice>", r"\N<Bob>")]
    assert flat_content == ["Alice 1", "Alice 2", "Bob 1", "Bob 2", "Bob 3"]
