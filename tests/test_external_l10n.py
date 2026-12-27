"""Focused tests for external localization adapters (Hendrix CSV) and <Show Switch: ...>."""

from __future__ import annotations

import asyncio
import csv
import json
import zipfile
from pathlib import Path

from lokarpg.cli_ui import humanize_qa_flag
from lokarpg.core.builder import build_patch_zip
from lokarpg.core.layout import LayoutConfig, apply_layout, resolve_layout_config
from lokarpg.core.models import DatabaseTerms, TextUnit, TranslationItem
from lokarpg.core.qa import _is_compatible_end_punctuation, check_unit_qa, run_qa
from lokarpg.core.shield import (
    collect_actor_shield_terms,
    expand_conjunction_shield_terms,
    normalize_for_translation,
    restore_normalization,
    shield_text,
    tokenize_mv_escapes,
)
from lokarpg.core.validator import validate_translation
from lokarpg.engines.rm_json.external_l10n import inject_hendrix_csv
from lokarpg.engines.rm_json.inspector import inspect_project
from lokarpg.engines.rm_json.parser import extract_project
from lokarpg.l10n.en_id.postedit import PostEditor
from lokarpg.translators.free_google import FreeGoogleTranslator
from lokarpg.web.job_manager import JobManager


def _write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _write_plugins_js(js_dir: Path, plugins: list[dict[str, object]]) -> None:
    js_dir.mkdir(parents=True, exist_ok=True)
    payload = "var $plugins =\n" + json.dumps(plugins, ensure_ascii=False) + ";\n"
    (js_dir / "plugins.js").write_text(payload, encoding="utf-8")


def _write_hendrix_csv(path: Path, rows: list[list[str]], *, delimiter: str = ",") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f, delimiter=delimiter, lineterminator="\r\n")
        writer.writerows(rows)


def _make_hendrix_plugins(*, default_lang: str = "en") -> list[dict[str, object]]:
    langs = [
        json.dumps({"Name": "한국어", "Symbol": "ko", "Font": "GameFont", "FontSize": ""}),
        json.dumps({"Name": "English", "Symbol": "en", "Font": "GameFont", "FontSize": "28"}),
    ]
    return [
        {
            "name": "Hendrix_Localization",
            "status": True,
            "description": "CSV localization",
            "parameters": {
                "Languages": json.dumps(langs),
                "Default Language": default_lang,
            },
        }
    ]


def _make_synthetic_project(
    root: Path,
    *,
    mv_www: bool = False,
    csv_rows: list[list[str]] | None = None,
) -> Path:
    app_root = root / "www" if mv_www else root
    data_dir = app_root / "data"
    _write_json(
        data_dir / "System.json",
        {
            "gameTitle": "GardenStory",
            "locale": "ko_KR",
            "currencyUnit": "G",
            "terms": {"commands": ["New Game", "Continue"]},
            "switches": ["", "DoorOpen"],
            "variables": ["", "Score"],
            "advanced": {"fontSize": 26, "uiAreaWidth": 816} if not mv_www else {},
        },
    )
    _write_json(
        data_dir / "CommonEvents.json",
        [
            None,
            {
                "id": 1,
                "name": "Intro",
                "list": [
                    {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, ""]},
                    {"code": 401, "indent": 0, "parameters": ["안녕하세요, 여행자님."]},
                    {"code": 0, "indent": 0, "parameters": []},
                ],
            },
        ],
    )
    _write_plugins_js(app_root / "js", _make_hendrix_plugins())
    rows = csv_rows or [
        ["Change", "Excluded", "Original", "ko", "en"],
        ["", "", "시작", "시작", "Start"],
        ["", "", "안녕하세요, 여행자님.", "안녕하세요, 여행자님.", "Hello, traveler."],
        ["", "", "빈 줄", "빈 줄", ""],
    ]
    _write_hendrix_csv(app_root / "game_messages.csv", rows)
    return root


def test_show_switch_tag_tokenized_and_non_latin_choice_skipped() -> None:
    ko_choice = "<Show Switch: 201>“오늘 어디 갈까?”"
    tokens = tokenize_mv_escapes(ko_choice)
    assert tokens[0].kind == "ESCAPE_YANFLY"
    assert tokens[0].raw == "<Show Switch: 201>"

    state_ko = normalize_for_translation(ko_choice, bucket="CHOICE")
    assert state_ko.skip_translation is True

    state_en = normalize_for_translation("<Hide Switch: 12>Go to the garden", bucket="CHOICE")
    assert state_en.skip_translation is False
    assert state_en.normalized_body == "<Hide Switch: 12>Go to the garden"


def test_inspect_and_extract_hendrix_csv_mz(tmp_path: Path) -> None:
    root = _make_synthetic_project(tmp_path / "mz_game", mv_www=False)
    profile = inspect_project(root)

    assert profile.engine == "mz"
    assert profile.plugins.hendrix_localization is True
    assert profile.external_localization is not None
    assert profile.external_localization.adapter_kind == "hendrix_csv"
    assert profile.external_localization.file_rel_path == "game_messages.csv"
    assert profile.external_localization.default_language == "en"
    assert profile.external_localization.selected_source_language == "en"
    assert profile.external_localization.available_languages == ("ko", "en")

    parsed = extract_project(profile)
    assert len(parsed.units) == 2
    assert parsed.dialogue_blocks == ()
    assert [u.unit_id for u in parsed.units] == [
        "ext_csv:game_messages.csv:r2",
        "ext_csv:game_messages.csv:r3",
    ]
    assert parsed.units[0].bucket == "UI_MENU"
    assert parsed.units[0].source_text == "Start"
    assert parsed.units[1].bucket == "DIALOGUE"
    assert parsed.units[1].source_text == "Hello, traveler."


def test_inject_hendrix_csv_preserves_bom_crlf_original_and_other_langs(tmp_path: Path) -> None:
    long_en = "This is a fairly long garden story sentence that should wrap cleanly across lines."
    rows = [
        ["Change", "Excluded", "Original", "ko", "en"],
        ["NEW", "\\n<Hero>", "\n[인트로]\n", "\n[인트로]\n", "\n[Intro]\n"],
        ["", "", "긴 문장입니다.", "긴 문장입니다.", long_en],
        ["", "", "공백", "공백", ""],
    ]
    root = _make_synthetic_project(tmp_path / "mz_inject", mv_www=False, csv_rows=rows)
    profile = inspect_project(root)

    out_csv = tmp_path / "out" / "game_messages.csv"
    translations = {
        "ext_csv:game_messages.csv:r2": "[Prolog]",
        "ext_csv:game_messages.csv:r3": (
            "Ini adalah kalimat cerita taman yang cukup panjang agar terbungkus rapi di layar."
        ),
    }
    cfg = LayoutConfig(max_width_px=260.0, font_size=26, padding_px=0.0)
    inject_hendrix_csv(profile, translations, out_csv, layout_config=cfg)

    raw_bytes = out_csv.read_bytes()
    assert raw_bytes.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" in raw_bytes

    with out_csv.open("r", encoding="utf-8-sig", newline="") as f:
        out_rows = list(csv.reader(f))

    assert len(out_rows) == 4
    assert out_rows[0] == ["Change", "Excluded", "Original", "ko", "en"]
    assert out_rows[1][:4] == ["NEW", "\\n<Hero>", "\n[인트로]\n", "\n[인트로]\n"]
    assert out_rows[1][4] == "\n[Prolog]\n"
    assert "\n" in out_rows[2][4]
    assert out_rows[3] == ["", "", "공백", "공백", ""]


def test_build_patch_zip_packages_hendrix_csv_at_root_mz(tmp_path: Path) -> None:
    root = _make_synthetic_project(tmp_path / "mz_zip", mv_www=False)
    profile = inspect_project(root)
    parsed = extract_project(profile)

    translations = {
        "ext_csv:game_messages.csv:r2": "Mulai",
        "ext_csv:game_messages.csv:r3": "Halo, pengelana.",
    }
    out_zip = tmp_path / "patch-id.zip"
    zip_path, manifest = build_patch_zip(parsed, translations, out_zip, translate_system=False)

    with zipfile.ZipFile(zip_path, "r") as zf:
        names = set(zf.namelist())
        assert "game_messages.csv" in names
        assert "data/game_messages.csv" not in names
        assert "data/CommonEvents.json" not in names
        assert "manifest.json" in names
        assert "CARA_PASANG.txt" in names

    assert [f["archive_path"] for f in manifest["files"]] == ["game_messages.csv"]


def test_build_patch_zip_packages_hendrix_csv_under_www_mv(tmp_path: Path) -> None:
    root = _make_synthetic_project(tmp_path / "mv_zip", mv_www=True)
    profile = inspect_project(root)
    assert profile.engine == "mv"
    assert profile.external_localization is not None
    assert profile.external_localization.file_rel_path == "www/game_messages.csv"

    parsed = extract_project(profile)
    translations = {
        "ext_csv:game_messages.csv:r2": "Mulai",
        "ext_csv:game_messages.csv:r3": "Halo, pengelana.",
    }
    out_zip = tmp_path / "patch-mv-id.zip"
    zip_path, manifest = build_patch_zip(parsed, translations, out_zip, translate_system=False)

    with zipfile.ZipFile(zip_path, "r") as zf:
        names = set(zf.namelist())
        assert "www/game_messages.csv" in names
        assert "game_messages.csv" not in names

    assert [f["archive_path"] for f in manifest["files"]] == ["www/game_messages.csv"]


def test_validator_allows_newline_when_present_in_source_and_rejects_spurious() -> None:
    ok = validate_translation("Line one.\nLine two.", "Baris satu.\nBaris dua.", bucket="DIALOGUE")
    assert ok.valid is True

    bad = validate_translation("Line one. Line two.", "Baris satu.\nBaris dua.", bucket="DIALOGUE")
    assert bad.valid is False
    assert "raw_newline_forbidden" in [issue.code for issue in bad.issues]


def test_free_google_preserves_multiline_bracketed_lines() -> None:
    translator = FreeGoogleTranslator()

    async def fake_post_clients5(texts, *, fmt, stats):  # type: ignore[no-untyped-def]
        mapping = {
            "[Line one,]": "[Baris satu,]",
            "[line two.]": "[baris dua.]",
        }
        return [mapping.get(t, t) for t in texts]

    translator._post_clients5 = fake_post_clients5  # type: ignore[method-assign]
    item = TranslationItem(
        unit_id="ext_csv:game_messages.csv:r10",
        file_name="game_messages.csv",
        bucket="DIALOGUE",
        source_text="[Line one,]\n[line two.]",
    )
    res = asyncio.run(translator.translate_batch([item]))
    assert len(res.results) == 1
    assert res.results[0].quarantined is False
    assert res.results[0].translated_text == "[Baris satu,]\n[baris dua.]"


def test_hendrix_extract_skips_map_section_headers(tmp_path: Path) -> None:
    rows = [
        ["Change", "Excluded", "Original", "ko", "en"],
        ["", "", "\n[인트로]\n", "\n[인트로]\n", "\n[Intro]\n"],
        ["", "", "\n[공통 이벤트]\n", "\n[공통 이벤트]\n", "\n[Common Events]\n"],
        ["", "", "안녕", "안녕", "Hello, world."],
    ]
    root = _make_synthetic_project(tmp_path / "mz_headers", mv_www=False, csv_rows=rows)
    profile = inspect_project(root)
    parsed = extract_project(profile)
    assert [u.source_text for u in parsed.units] == ["Hello, world."]


def test_ellipsis_split_by_mt_and_spaced_trailing_ornament_cleaned() -> None:
    cleaned = PostEditor().postedit(
        "Mungkinkah. .....",
        bucket="DIALOGUE",
        source_text="Could it be......",
    )
    assert ". ....." not in cleaned
    assert cleaned == "Mungkinkah......"

    state = normalize_for_translation("Could it be ......", bucket="DIALOGUE")
    restored = restore_normalization("Mungkinkah.", state)
    assert ". ....." not in restored


def test_qa_repetition_allows_ahahahaha_and_humanize_quarantined_flag() -> None:
    unit = TextUnit(
        unit_id="u1",
        file_name="Map001.json",
        bucket="DIALOGUE",
        source_text="Ahahahaha......",
        speaker="NARRATOR",
        location="Map001:ev1",
    )
    issues = check_unit_qa(unit, "Ahahahaha......", force_no_lingua=True)
    assert "qa_repetition" not in [i.code for i in issues]
    assert (
        humanize_qa_flag("quarantined_fallback_en", is_quarantine=True) == "Karantina: fallback en"
    )


def test_scan_summary_counts_external_dialogues_and_file(tmp_path: Path) -> None:
    root = _make_synthetic_project(tmp_path / "mz_scan", mv_www=False)
    manager = JobManager()
    summary = asyncio.run(manager.register_scan(project_path=root))
    assert summary.dialogue_blocks == 1
    assert summary.external_localization_file == "game_messages.csv"


def test_multiline_groups_falls_back_to_tier3_when_tags_corrupted() -> None:
    translator = FreeGoogleTranslator()

    async def fake_post_clients5(texts, *, fmt, stats):  # type: ignore[no-untyped-def]
        outs: list[str] = []
        for t in texts:
            if fmt == "html" or "ZXC" in t:
                outs.append("terjemahan tanpa tag")
            elif "refurbished" in t:
                outs.append("Setelah tutup, bagian dalamnya direnovasi")
            elif "shared creative space" in t:
                outs.append("dan diubah menjadi ruang kreatif bersama")
            else:
                outs.append(t)
        return outs

    translator._post_clients5 = fake_post_clients5  # type: ignore[method-assign]
    src = (
        "\\>\u201cAfter it closed down, the interior was refurbished \\.\\.\\.\\.\n"
        '\\>and turned into a shared creative space.\u201d\\.\\.\\.\\.\\^"'
    )
    item = TranslationItem(
        unit_id="ext_csv:game_messages.csv:r845",
        file_name="game_messages.csv",
        bucket="DIALOGUE",
        source_text=src,
    )
    res = asyncio.run(translator.translate_batch([item]))
    assert len(res.results) == 1
    out = res.results[0]
    assert out.quarantined is False
    assert "\n" in out.translated_text
    assert out.translated_text.count("\\>") == 2
    assert out.translated_text.count("\\.") == 8
    assert out.translated_text.count("\\^") == 1


def test_restore_normalization_cleans_spaced_trailing_ornament() -> None:
    state = normalize_for_translation("Could it be .....", bucket="DIALOGUE")
    restored = restore_normalization("Mungkinkah.", state)
    assert ". ....." not in restored
    assert " ....." not in restored


def test_shield_rejects_punctuation_only_actor_terms_and_preserves_ellipsis() -> None:
    assert expand_conjunction_shield_terms("...", allow_common=False) == ()
    assert expand_conjunction_shield_terms("???", allow_common=False) == ()
    assert expand_conjunction_shield_terms("---", allow_common=False) == ()

    db = DatabaseTerms(
        terms_by_table={"Actors": ("...", "???", "---", "***", "\u2014", "Alex", "레이")}
    )
    terms = collect_actor_shield_terms(db)
    assert set(terms) == {"Alex", "레이"}

    payload = shield_text("Could it be......\u201d", mode="free_html", protected_terms=terms)
    assert payload.name_map == {}
    assert payload.masked_text == "Could it be......\u201d"


def test_qa_end_punctuation_compatible_across_dash_variants_after_layout(tmp_path: Path) -> None:
    assert _is_compatible_end_punctuation("\u2014", "-") is True
    assert _is_compatible_end_punctuation("\u2014", "--") is True
    assert _is_compatible_end_punctuation("\u2013", "-") is True

    rows = [
        ["Change", "Excluded", "Original", "ko", "en"],
        ["", "", "x", "x", "\u201cNo matter what sort of person you are\u2014\u201d"],
    ]
    root = _make_synthetic_project(tmp_path / "mz_dash", mv_www=False, csv_rows=rows)
    profile = inspect_project(root)
    parsed = extract_project(profile)
    uid = parsed.units[0].unit_id
    plan = apply_layout(
        parsed,
        {uid: '"Tidak peduli orang macam apa kamu\u2014"'},
        force_fallback_font=True,
    )
    qa_report = run_qa(parsed, plan.translations, force_no_lingua=True)
    assert qa_report.unit_flags == {}


def test_posteditor_cleans_nbsp_before_ellipsis() -> None:
    assert PostEditor().postedit('"Mungkinkah.\u00a0....."') == '"Mungkinkah......"'


def _make_standard_project(root: Path, *, mv_www: bool) -> Path:
    app_root = root / "www" if mv_www else root
    data_dir = app_root / "data"
    _write_json(
        data_dir / "System.json",
        {
            "gameTitle": "GardenStory",
            "locale": "en_US",
            "currencyUnit": "G",
            "terms": {"commands": ["New Game", "Continue"]},
            "switches": ["", "DoorOpen"],
            "variables": ["", "Score"],
            "advanced": {"fontSize": 26, "uiAreaWidth": 816} if not mv_www else {},
        },
    )
    _write_json(
        data_dir / "CommonEvents.json",
        [
            None,
            {
                "id": 1,
                "name": "Intro",
                "list": [
                    {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, ""]},
                    {"code": 401, "indent": 0, "parameters": ["Hello, traveler."]},
                    {"code": 0, "indent": 0, "parameters": []},
                ],
            },
        ],
    )
    _write_plugins_js(app_root / "js", [])
    return root


def test_cara_pasang_format_for_mz_mv_standard_and_external(tmp_path: Path) -> None:
    # 1. MZ standard (data/)
    mz_std_root = _make_standard_project(tmp_path / "mz_std", mv_www=False)
    mz_std_parsed = extract_project(inspect_project(mz_std_root))
    mz_std_tr = {mz_std_parsed.units[0].unit_id: "Halo, pengelana."}
    mz_std_zip, _ = build_patch_zip(
        mz_std_parsed, mz_std_tr, tmp_path / "mz_std.zip", translate_system=False
    )
    with zipfile.ZipFile(mz_std_zip, "r") as zf:
        cara_mz_std = zf.read("CARA_PASANG.txt").decode("utf-8")
    joiplay_note = (
        "\nCatatan JoiPlay (Android):\n"
        "- Ekstrak ZIP memakai ZArchiver agar struktur folder & huruf besar/kecil tetap utuh.\n"
        "- Jika patch belum terbaca, hapus file .file_list dan .path_cache di folder game.\n"
    )
    assert cara_mz_std == (
        "CARA PASANG - GardenStory (RPG Maker MZ)\n\n"
        "1. Cadangkan folder data/ asli.\n"
        "2. Ekstrak ZIP ini ke folder utama game (sejajar .exe).\n"
        "3. Pilih Replace / Timpa saat diminta.\n\n"
        "Uninstall: kembalikan folder data/ cadangan Anda.\n"
        f"{joiplay_note}"
    )

    # 2. MV standard (www/data/)
    mv_std_root = _make_standard_project(tmp_path / "mv_std", mv_www=True)
    mv_std_parsed = extract_project(inspect_project(mv_std_root))
    mv_std_tr = {mv_std_parsed.units[0].unit_id: "Halo, pengelana."}
    mv_std_zip, _ = build_patch_zip(
        mv_std_parsed, mv_std_tr, tmp_path / "mv_std.zip", translate_system=False
    )
    with zipfile.ZipFile(mv_std_zip, "r") as zf:
        cara_mv_std = zf.read("CARA_PASANG.txt").decode("utf-8")
    assert cara_mv_std == (
        "CARA PASANG - GardenStory (RPG Maker MV)\n\n"
        "1. Cadangkan folder www/data/ asli.\n"
        "2. Ekstrak ZIP ini ke folder utama game (sejajar .exe).\n"
        "3. Pilih Replace / Timpa saat diminta.\n\n"
        "Uninstall: kembalikan folder www/data/ cadangan Anda.\n"
        f"{joiplay_note}"
    )

    # 3. MZ external (game_messages.csv)
    mz_ext_root = _make_synthetic_project(tmp_path / "mz_ext", mv_www=False)
    mz_ext_parsed = extract_project(inspect_project(mz_ext_root))
    mz_ext_tr = {
        "ext_csv:game_messages.csv:r2": "Mulai",
        "ext_csv:game_messages.csv:r3": "Halo, pengelana.",
    }
    mz_ext_zip, _ = build_patch_zip(
        mz_ext_parsed, mz_ext_tr, tmp_path / "mz_ext.zip", translate_system=False
    )
    with zipfile.ZipFile(mz_ext_zip, "r") as zf:
        cara_mz_ext = zf.read("CARA_PASANG.txt").decode("utf-8")
    assert cara_mz_ext == (
        "CARA PASANG - GardenStory (RPG Maker MZ - Hendrix Localization)\n\n"
        "1. Cadangkan file game_messages.csv asli.\n"
        "2. Ekstrak ZIP ini ke folder utama game (sejajar .exe).\n"
        "3. Pilih Replace / Timpa saat diminta (folder data/ tidak berubah).\n\n"
        "Uninstall: kembalikan file game_messages.csv cadangan Anda.\n"
        f"{joiplay_note}"
    )

    # 4. MV external (www/game_messages.csv)
    mv_ext_root = _make_synthetic_project(tmp_path / "mv_ext", mv_www=True)
    mv_ext_parsed = extract_project(inspect_project(mv_ext_root))
    mv_ext_tr = {
        "ext_csv:game_messages.csv:r2": "Mulai",
        "ext_csv:game_messages.csv:r3": "Halo, pengelana.",
    }
    mv_ext_zip, _ = build_patch_zip(
        mv_ext_parsed, mv_ext_tr, tmp_path / "mv_ext.zip", translate_system=False
    )
    with zipfile.ZipFile(mv_ext_zip, "r") as zf:
        cara_mv_ext = zf.read("CARA_PASANG.txt").decode("utf-8")
    assert cara_mv_ext == (
        "CARA PASANG - GardenStory (RPG Maker MV - Hendrix Localization)\n\n"
        "1. Cadangkan file www/game_messages.csv asli.\n"
        "2. Ekstrak ZIP ini ke folder utama game (sejajar .exe).\n"
        "3. Pilih Replace / Timpa saat diminta (folder www/data/ tidak berubah).\n\n"
        "Uninstall: kembalikan file www/game_messages.csv cadangan Anda.\n"
        f"{joiplay_note}"
    )


def test_hendrix_detect_and_layout_use_language_font_size(tmp_path: Path) -> None:
    root = _make_synthetic_project(tmp_path / "mz_hendrix_font", mv_www=False)
    profile = inspect_project(root)

    assert profile.system_font_size == 26
    assert profile.external_localization is not None
    assert profile.external_localization.selected_source_language == "en"
    assert profile.external_localization.font_size == 28

    cfg = resolve_layout_config(profile)
    assert cfg.font_size == 28


def test_hendrix_layout_respects_explicit_plugin_font_size_override(tmp_path: Path) -> None:
    root = _make_synthetic_project(tmp_path / "mz_hendrix_override", mv_www=False)
    plugins = _make_hendrix_plugins()
    plugins.append(
        {
            "name": "VisuMZ_1_MessageCore",
            "status": True,
            "description": "MessageCore",
            "parameters": {
                "General:struct": json.dumps({"MessageRows:num": "2", "MessageWidth:num": "816"}),
                "Font:struct": json.dumps({"FontSize:num": "30"}),
            },
        }
    )
    _write_plugins_js(root / "js", plugins)

    profile = inspect_project(root)
    assert profile.external_localization is not None
    assert profile.external_localization.font_size == 28

    cfg = resolve_layout_config(profile)
    assert cfg.font_size == 30


def test_inject_hendrix_csv_inserts_pause_at_page_boundary_when_exceeding_default_rows(
    tmp_path: Path,
) -> None:
    rows = [
        ["Change", "Excluded", "Original", "ko", "en"],
        ["", "", "o1", "o1", "Line one wraps.\nLine two."],
        ["", "", "o2", "o2", "Line one wraps.\nLine two.\\!"],
        ["", "", "o3", "o3", "Line one wraps.\n\\!Line two."],
        ["", "", "o4", "o4", "Short one.\nShort two."],
    ]
    root = _make_synthetic_project(tmp_path / "mz_pause_wrap", mv_www=False, csv_rows=rows)
    profile = inspect_project(root)
    cfg = LayoutConfig(
        box_width=500,
        padding=0,
        safety_margin=1.0,
        default_rows=2,
        font_size=28,
    )
    out_csv = tmp_path / "out" / "game_messages.csv"
    translations = {
        "ext_csv:game_messages.csv:r2": (
            "[Baris pertama yang cukup panjang agar terbungkus dua.]\n[Baris kedua.]"
        ),
        "ext_csv:game_messages.csv:r3": (
            "[Baris pertama yang cukup panjang sudah ada jeda.]\\!\n[Baris kedua.]"
        ),
        "ext_csv:game_messages.csv:r4": (
            "[Baris pertama yang cukup panjang sebelum jeda itu.]\n\\![Baris kedua.]"
        ),
        "ext_csv:game_messages.csv:r5": "[Pendek satu.]\n[Pendek dua.]",
    }

    inject_hendrix_csv(profile, translations, out_csv, layout_config=cfg)

    with out_csv.open("r", encoding="utf-8-sig", newline="") as f:
        out_rows = list(csv.reader(f))

    # r2: subline 1 wraps into 2 lines + subline 2 = 3 lines -> \! inserted at end of line 2
    r2_lines = out_rows[1][4].split("\n")
    assert len(r2_lines) == 3
    assert r2_lines[1].endswith("\\!")
    assert not r2_lines[1].endswith("\\!\\!")
    assert not r2_lines[0].endswith("\\!")
    assert not r2_lines[2].endswith("\\!")

    # r3: boundary line already ends with \! -> do not duplicate
    r3_lines = out_rows[2][4].split("\n")
    assert len(r3_lines) == 3
    assert r3_lines[1].endswith("\\!")
    assert not r3_lines[1].endswith("\\!\\!")

    # r4: next line already starts with \! -> do not insert \! at end of line 2
    r4_lines = out_rows[3][4].split("\n")
    assert len(r4_lines) == 3
    assert not r4_lines[1].endswith("\\!")
    assert r4_lines[2].startswith("\\!")

    # r5: only 2 lines <= default_rows=2 -> no \! inserted
    r5_lines = out_rows[4][4].split("\n")
    assert len(r5_lines) == 2
    assert r5_lines == ["[Pendek satu.]", "[Pendek dua.]"]


def test_postedit_replaces_aduh_buyung_without_blocking_solo_buyung() -> None:
    editor = PostEditor()
    assert editor.postedit("[Aduh Buyung! Kamu pingsan.]") == "[Ya ampun! Kamu pingsan.]"
    assert editor.postedit("Si Buyung pergi.") == "Si Buyung pergi."


def test_multiline_groups_strips_spurious_subline_quotes_and_keeps_trailing_space() -> None:
    translator = FreeGoogleTranslator()

    async def fake_post_clients5(texts, *, fmt, stats):  # type: ignore[no-untyped-def]
        outs: list[str] = []
        for t in texts:
            if "run away" in t:
                outs.append('"Aku tidak bisa melakukan itu. Kamu akan langsung lari."')
            elif "listen" in t:
                outs.append('"Kamu bahkan tidak mau mendengarkan sepatah kata pun yang kukatakan."')
            else:
                outs.append(t)
        return outs

    translator._post_clients5 = fake_post_clients5  # type: ignore[method-assign]
    src = (
        "\u201cI can\u2019t do that. You\u2019ll run away straight away. \n"
        "You won\u2019t even listen to a word I say.\u201d"
    )
    item = TranslationItem(
        unit_id="ext_csv:game_messages.csv:r448",
        file_name="game_messages.csv",
        bucket="DIALOGUE",
        source_text=src,
    )
    res = asyncio.run(translator.translate_batch([item]))
    assert len(res.results) == 1
    out = res.results[0]
    assert out.quarantined is False
    lines = out.translated_text.split("\n")
    assert lines == [
        '"Aku tidak bisa melakukan itu. Kamu akan langsung lari. ',
        'Kamu bahkan tidak mau mendengarkan sepatah kata pun yang kukatakan."',
    ]


def test_multiline_groups_preserves_legitimate_caret_and_wait_pair_quotes() -> None:
    translator = FreeGoogleTranslator()

    async def fake_post_clients5(texts, *, fmt, stats):  # type: ignore[no-untyped-def]
        outs: list[str] = []
        for t in texts:
            if "refurbished" in t:
                outs.append(
                    t.replace(
                        "After it closed down, the interior was refurbished",
                        "Setelah tutup, bagian dalamnya direnovasi",
                    )
                )
            elif "shared creative space" in t:
                outs.append(
                    t.replace(
                        "and turned into a shared creative space.",
                        "dan diubah menjadi ruang kreatif bersama.",
                    )
                )
            else:
                outs.append(t)
        return outs

    translator._post_clients5 = fake_post_clients5  # type: ignore[method-assign]
    src = (
        "\\>\u201cAfter it closed down, the interior was refurbished \\.\\.\\.\\.\n"
        '\\>and turned into a shared creative space.\u201d\\.\\.\\.\\.\\^"'
    )
    item = TranslationItem(
        unit_id="ext_csv:game_messages.csv:r845_quotes",
        file_name="game_messages.csv",
        bucket="DIALOGUE",
        source_text=src,
    )
    res = asyncio.run(translator.translate_batch([item]))
    assert len(res.results) == 1
    out = res.results[0]
    assert out.quarantined is False
    lines = out.translated_text.split("\n")
    assert len(lines) == 2
    assert lines[0].startswith('\\>"')
    assert lines[1].endswith('\\^"')


def test_inject_hendrix_csv_skips_page_boundary_pauses_for_ui_menu(tmp_path: Path) -> None:
    rows = [
        ["Change", "Excluded", "Original", "ko", "en"],
        ["", "", "o1", "o1", "Open Menu"],
    ]
    root = _make_synthetic_project(tmp_path / "mz_ui_nopause", mv_www=False, csv_rows=rows)
    profile = inspect_project(root)
    cfg = LayoutConfig(
        box_width=320,
        padding=0,
        safety_margin=1.0,
        default_rows=2,
        font_size=28,
    )
    out_csv = tmp_path / "out" / "game_messages.csv"
    translations = {
        "ext_csv:game_messages.csv:r2": (
            "Menu sangat panjang sekali hingga terbungkus melebihi dua baris"
        ),
    }

    inject_hendrix_csv(profile, translations, out_csv, layout_config=cfg)

    with out_csv.open("r", encoding="utf-8-sig", newline="") as f:
        out_rows = list(csv.reader(f))

    lines = out_rows[1][4].split("\n")
    assert len(lines) > 2
    assert all(not line.endswith("\\!") for line in lines)


def test_scan_summary_ignores_external_localization_when_source_lang_empty(
    tmp_path: Path,
) -> None:
    rows = [
        ["Change", "Excluded", "Original", "ko", "en"],
        ["", "", "o1", "o1", ""],
    ]
    root = _make_synthetic_project(tmp_path / "mz_scan_empty_en", mv_www=False, csv_rows=rows)
    manager = JobManager()
    summary = asyncio.run(manager.register_scan(project_path=root))
    assert summary.external_localization_file is None


def test_wave1c_hendrix_extract_preserves_protected_literals_and_macos_mz_bundle(
    tmp_path: Path,
) -> None:
    """Hendrix CSV respects scan.protected_literals and build_patch_zip accepts macOS MZ .app."""
    from lokarpg.engines.rm_json.external_l10n import has_csv_formula_prefix

    assert has_csv_formula_prefix('=HYPERLINK("http://x","y")') is True
    assert has_csv_formula_prefix("\n=1+1") is True
    assert has_csv_formula_prefix("@SUM(A1:A2)") is True
    assert has_csv_formula_prefix("+10% ATK") is True
    assert has_csv_formula_prefix("-5 HP") is True
    assert has_csv_formula_prefix("Halo dunia") is False

    # 1. Protected literal referenced in a 111 script branch must be marked protected_logic=True.
    csv_rows = [
        ["Change", "Excluded", "Original", "ko", "en"],
        ["", "", "SecretPass", "SecretPass", "SecretPass"],
        ["", "", "Hello", "Hello", "Hello"],
    ]
    root = _make_synthetic_project(tmp_path / "mz_hendrix_logic", mv_www=False, csv_rows=csv_rows)
    _write_json(
        root / "data" / "CommonEvents.json",
        [
            None,
            {
                "id": 1,
                "name": "CheckPass",
                "list": [
                    {
                        "code": 111,
                        "indent": 0,
                        "parameters": [12, "$gameVariables.value(1) === 'SecretPass'"],
                    },
                    {"code": 0, "indent": 0, "parameters": []},
                ],
            },
        ],
    )
    parsed = extract_project(inspect_project(root))
    by_src = {u.source_text: u for u in parsed.units}
    assert by_src["SecretPass"].protected_logic is True
    assert by_src["Hello"].protected_logic is False

    # 2. macOS MZ .app bundle (Contents/Resources/app.nw/data) packages cleanly.
    mac_root = tmp_path / "Game.app"
    mac_app = mac_root / "Contents" / "Resources" / "app.nw"
    mac_data = mac_app / "data"
    mac_js = mac_app / "js"
    mac_data.mkdir(parents=True)
    mac_js.mkdir(parents=True)
    (mac_js / "rmmz_core.js").write_text("// mz", encoding="utf-8")
    _write_plugins_js(mac_js, [])
    _write_json(mac_data / "System.json", {"gameTitle": "MacMZ", "currencyUnit": "G", "terms": {}})
    _write_json(mac_data / "MapInfos.json", [None, {"id": 1, "name": "Intro"}])
    _write_json(
        mac_data / "CommonEvents.json",
        [
            None,
            {
                "id": 1,
                "name": "Intro",
                "list": [
                    {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, ""]},
                    {"code": 401, "indent": 0, "parameters": ["Hello from macOS."]},
                    {"code": 0, "indent": 0, "parameters": []},
                ],
            },
        ],
    )
    mac_profile = inspect_project(mac_root)
    assert mac_profile.engine == "mz"
    mac_parsed = extract_project(mac_profile)
    mac_tr = {mac_parsed.units[0].unit_id: "Halo dari macOS."}
    mac_zip, manifest = build_patch_zip(
        mac_parsed, mac_tr, tmp_path / "mac_mz.zip", translate_system=False
    )
    assert mac_zip.is_file()
    assert manifest["data_prefix"] == "Contents/Resources/app.nw/data"
