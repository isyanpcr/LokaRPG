from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from lokarpg.core.layout import (
    LayoutConfig,
    TextWidthMeasurer,
    apply_layout,
    has_dynamic_face_code,
    has_pixel_positioning,
    normalize_typography,
    paginate_dialogue_lines,
    resolve_layout_config,
    wrap_text_to_lines,
)
from lokarpg.core.models import FontInfo, PluginFlags
from lokarpg.core.shield import tokenize_mv_escapes
from lokarpg.core.validator import verify_structure_invariant
from lokarpg.engines.rm_json.inspector import inspect_project, read_mv_json, write_mv_json
from lokarpg.engines.rm_json.parser import extract_project, inject_project

FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures" / "sample_mv_game"


def _find_system_ttf() -> Path | None:
    candidates = [
        Path(r"C:\Windows\Fonts\arial.ttf"),
        Path(r"C:\Windows\Fonts\segoeui.ttf"),
        Path(r"C:\Windows\Fonts\tahoma.ttf"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
    ]
    return next((p for p in candidates if p.is_file()), None)


def _copy_fixture_game(dst_root: Path) -> Path:
    src_data = FIXTURE_ROOT / "www" / "data"
    dst_www = dst_root / "www"
    (dst_www / "data").mkdir(parents=True)
    (dst_www / "js").mkdir(parents=True)
    (dst_www / "fonts").mkdir(parents=True)

    for src_file in src_data.glob("*.json"):
        (dst_www / "data" / src_file.name).write_bytes(src_file.read_bytes())

    for rel in (
        Path("js") / "plugins.js",
        Path("fonts") / "gamefont.css",
    ):
        src_p = FIXTURE_ROOT / "www" / rel
        if src_p.is_file():
            (dst_www / rel).write_bytes(src_p.read_bytes())
    return dst_root


def test_normalize_typography_maps_unicode_to_ascii_and_preserves_escapes() -> None:
    raw = (
        r"\n<Aldric’s>\C[2]“Wait—don’t go…”"
        "\u00a0said\u200b the knight \\\\ \\V[1]"
    )
    cleaned = normalize_typography(raw)
    assert "\u200b" not in cleaned
    assert "\u00a0" not in cleaned
    assert cleaned == r"""\n<Aldric's>\C[2]"Wait-don't go..." said the knight \\ \V[1]"""


def test_text_width_measurer_pillow_getlength_and_missing_font_fallback(tmp_path: Path) -> None:
    profile = inspect_project(FIXTURE_ROOT)

    # Fallback heuristic when font_path is None or unreadable (.woff2 / bad bytes).
    no_font_profile = profile.model_copy(update={"font": FontInfo()})
    fallback_measurer = TextWidthMeasurer(no_font_profile)
    assert fallback_measurer.using_fallback_font is True
    assert fallback_measurer.measure_text("MMMM") > fallback_measurer.measure_text("iiii")

    bad_font = tmp_path / "broken.woff2"
    bad_font.write_bytes(b"not a real woff2 font")
    bad_measurer = TextWidthMeasurer(
        profile.model_copy(update={"font": FontInfo(font_path=bad_font)})
    )
    assert bad_measurer.using_fallback_font is True

    ttf_path = _find_system_ttf()
    if ttf_path is not None:
        ttf_measurer = TextWidthMeasurer(
            profile.model_copy(update={"font": FontInfo(font_path=ttf_path)})
        )
        assert ttf_measurer.using_fallback_font is False
        assert ttf_measurer.measure_text("MMMM") > ttf_measurer.measure_text("iiii")


def test_plugin_layout_overrides_yep_core_message_core_and_galv_busts() -> None:
    base_profile = inspect_project(FIXTURE_ROOT)
    base_cfg = resolve_layout_config(base_profile)
    assert base_cfg.box_width == 816
    assert base_cfg.default_rows == 4
    assert base_cfg.font_size == 28
    assert base_cfg.face_indent == 168
    assert base_cfg.safety_margin == 0.94
    assert base_cfg.effective_width(has_face=False) == (816 - 36) * 0.94
    assert base_cfg.effective_width(has_face=True) == (816 - 36 - 168) * 0.94

    yep_plugins = PluginFlags(
        yep_core_engine=True,
        yep_message_core=True,
        galv_message_busts=True,
        mog_plugins=("MOG_SceneMenu",),
        plugin_params={
            "YEP_CoreEngine": {"Screen Width": "1280", "Font Size": "24"},
            "YEP_MessageCore": {
                "Default Width": "Graphics.boxWidth",
                "Default Rows": "5",
                "Face Indent": "Window_Base._faceWidth + 24",
                "Word Wrapping": "true",
            },
            "GALV_MessageBusts": {"Text X Offset": "350"},
        },
    )
    yep_cfg = resolve_layout_config(base_profile.model_copy(update={"plugins": yep_plugins}))
    assert yep_cfg.box_width == 1280
    assert yep_cfg.font_size == 24
    assert yep_cfg.default_rows == 5
    assert yep_cfg.face_indent == 350
    assert yep_cfg.yep_word_wrap is True
    assert yep_cfg.mog_active is True
    assert yep_cfg.effective_width(has_face=True) == (1280 - 36 - 350) * 0.94


def test_escape_token_pixel_width_accounting_and_font_scaling() -> None:
    profile = inspect_project(FIXTURE_ROOT)
    ttf_path = _find_system_ttf()
    measurer = TextWidthMeasurer(
        profile,
        font_path_override=ttf_path,
        force_fallback=(ttf_path is None),
    )

    plain_w = measurer.measure_line("Halo")
    decorated_w = measurer.measure_line(r"\n<Aldric>\C[2]\.\|\!\>\<\$Halo\C[0]\^")
    assert decorated_w == plain_w

    icon_w = measurer.measure_line(r"\I[16]")
    assert icon_w == 34.0

    actor_w = measurer.measure_line(r"\N[1]")
    assert actor_w == measurer.measure_text("Aldric")

    var_w = measurer.measure_line(r"\V[1]")
    assert var_w == measurer.measure_text("9999")

    gold_w = measurer.measure_line(r"\G")
    assert gold_w == measurer.measure_text(profile.currency_unit or "G")

    normal_w = measurer.measure_line("Besar")
    bigger_w = measurer.measure_line(r"\{Besar\}")
    reset_w = measurer.measure_line(r"\{Besar\fr")
    assert bigger_w > normal_w
    assert reset_w == bigger_w
    assert has_dynamic_face_code(r"Halo \af[1] teman") is True
    assert has_dynamic_face_code(r"Halo \pf[2] teman") is True
    assert has_pixel_positioning(r"\px[120]Halo") is True
    assert has_pixel_positioning(r"\py[80]Halo") is True


def test_wrapping_paths_wordwrap_vs_vanilla_and_punctuation_preservation() -> None:
    profile = inspect_project(FIXTURE_ROOT)
    measurer = TextWidthMeasurer(profile, force_fallback=True)
    max_w = 240.0

    # Path A: YEP WordWrap preserves single paragraph & <br> instead of inserting line breaks.
    yep_para = r"<WordWrap>Ini adalah kalimat panjang sekali untuk dialog.<br>Baris kedua pendek."
    wrapped_a, _ = wrap_text_to_lines(
        yep_para,
        max_width=max_w,
        measurer=measurer,
        word_wrap_mode=True,
    )
    assert wrapped_a == [yep_para]

    # Path B: Vanilla hard wrap respects max_w, keeps escapes atomic, avoids orphaned punctuation.
    vanilla_para = (
        r"Apakah kamu membawa \C[2]Ramuan Merah\C[0] yang \N[2] minta tadi malam , kawan !"
    )
    wrapped_b, _ = wrap_text_to_lines(
        vanilla_para,
        max_width=max_w,
        measurer=measurer,
        word_wrap_mode=False,
    )
    assert len(wrapped_b) >= 2
    joined_b = " ".join(wrapped_b)
    assert r"\C[2]" in joined_b
    assert r"\C[0]" in joined_b
    assert r"\N[2]" in joined_b
    for line in wrapped_b:
        assert measurer.measure_line(line) <= max_w
        assert not line.lstrip().startswith(("!", "?", ",", ".", ";", ":"))


def test_auto_pagination_carries_namebox_color_font_size_and_pins_caret() -> None:
    lines = [
        r"\n<Lyra>\C[2]\{Baris pertama yang panjang.\!",
        "Baris kedua lanjutan.",
        "Baris ketiga lanjutan.",
        r"Baris keempat sebelum halaman baru.\!",
        "Baris kelima di halaman kedua.",
        r"Baris keenam penutup.\^\C[0]",
    ]
    pages = paginate_dialogue_lines(lines, max_rows=4, allow_pagination=True)
    assert len(pages) == 2

    page1, page2 = pages
    assert len(page1) == 4
    assert len(page2) == 2
    assert page1[0].startswith(r"\n<Lyra>")
    assert r"\^" not in "\n".join(page1)
    assert not page1[-1].endswith(r"\!")

    # Continuation page carries namebox, active non-zero \C[2], and \{; \^ stays on final page.
    assert page2[0].startswith(r"\n<Lyra>\C[2]\{")
    assert r"\^" in page2[-1]

    # Once \C[0] resets color before a break, continuation pages must NEVER carry \C[0].
    reset_lines = [
        r"\n<Aldric>\C[2]Teks berwarna\C[0] kembali normal.",
        "Baris dua.",
        "Baris tiga.",
        "Baris empat.",
        "Baris lima halaman dua.",
    ]
    reset_pages = paginate_dialogue_lines(reset_lines, max_rows=4, allow_pagination=True)
    assert len(reset_pages) == 2
    assert reset_pages[1][0].startswith(r"\n<Aldric>Baris lima")
    assert r"\C[0]" not in reset_pages[1][0]


def test_pagination_disabled_on_scroll_pixel_coords_and_this_index(tmp_path: Path) -> None:
    game_root = _copy_fixture_game(tmp_path)
    map_path = game_root / "www" / "data" / "Map001.json"
    map_data = read_mv_json(map_path)

    # Event 2 uses this._index in a 355 script call, and has a 6-line dialogue block.
    long_text = " ".join(f"kalimat{i}" for i in range(45))
    long_scroll = " ".join(f"gulir{i}" for i in range(45))
    map_data["events"].append(
        {
            "id": 2,
            "name": "IndexSensitiveNPC",
            "note": "",
            "pages": [
                {
                    "list": [
                        {"code": 355, "indent": 0, "parameters": ["this._index += 2;"]},
                        {"code": 101, "indent": 0, "parameters": ["Actor1", 0, 0, 2]},
                        {"code": 401, "indent": 0, "parameters": [long_text]},
                        {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                        {"code": 401, "indent": 0, "parameters": [r"\px[120]" + long_text]},
                        {"code": 105, "indent": 0, "parameters": [2, False]},
                        {"code": 405, "indent": 0, "parameters": [long_scroll]},
                        {"code": 0, "indent": 0, "parameters": []},
                    ]
                }
            ],
        }
    )
    write_mv_json(map_path, map_data)

    profile = inspect_project(game_root)
    parsed = extract_project(profile)
    assert any("ev2:p0" in loc for loc in parsed.logic_scan.index_sensitive_locations)

    translations = {u.unit_id: u.source_text for u in parsed.units}
    plan = apply_layout(parsed, translations, force_fallback_font=True)

    # Neither event 2 dialogue block nor scroll block may auto-paginate into extra headers.
    ev2_paginated = [bid for bid in plan.paginated_blocks if bid.startswith("Map001:ev2:p0")]
    assert ev2_paginated == []
    disabled_warnings = [w for w in plan.report.warnings if w.code == "pagination_disabled"]
    assert len(disabled_warnings) >= 2


def test_choice_102_overflow_guard_with_mpp_prefix_and_mog_without_truncation() -> None:
    profile = inspect_project(FIXTURE_ROOT)
    mog_plugins = profile.plugins.model_copy(update={"mog_plugins": ("MOG_TitlePictureCom",)})
    parsed = extract_project(profile.model_copy(update={"plugins": mog_plugins}))

    # Make choice 0 overflow safe choice width (~744px), while choice 1 fits comfortably.
    long_choice = "Pergi ke menara timur " + ("sekarang juga " * 12)
    translations = {u.unit_id: u.source_text for u in parsed.units}
    choice_units = [u for u in parsed.units if u.bucket == "CHOICE" and not u.unsupported]
    translations[choice_units[0].unit_id] = long_choice

    plan = apply_layout(parsed, translations, force_fallback_font=True)
    overflows = [w for w in plan.report.warnings if w.code == "choice_overflow"]
    assert len(overflows) == 1
    assert overflows[0].unit_id == choice_units[0].unit_id
    assert "(MOG active)" in overflows[0].detail
    # Never silently truncate overflowing choices.
    assert plan.translations[choice_units[0].unit_id] == normalize_typography(long_choice)


def test_end_to_end_layout_inject_roundtrip_passes_structure_invariant(tmp_path: Path) -> None:
    game_root = _copy_fixture_game(tmp_path)
    out_data_dir = tmp_path / "out_data"
    out_data_dir.mkdir(parents=True)

    profile = inspect_project(game_root)
    parsed = extract_project(profile)

    orig_map = read_mv_json(profile.data_dir / "Map001.json")
    orig_cmds = copy.deepcopy(orig_map["events"][1]["pages"][0]["list"])

    translations = {u.unit_id: u.source_text for u in parsed.units}
    first_dialogue = next(u for u in parsed.units if u.bucket == "DIALOGUE")
    # Inject > 4 wrapped lines with active namebox, color, dynamic face, and trailing caret.
    translations[first_dialogue.unit_id] = (
        r"\n<Aldric>\C[2]\af[1]Berhenti sekarang juga wahai pengelana! Apakah kamu sedang "
        r"membawa \C[3]Ramuan Merah\C[2] yang sangat langka dan berharga milik \N[2] untuk "
        r"perjalanan panjang melewati Pegunungan Utara sebelum malam tiba dan badai besar "
        r"datang menghancurkan jembatan batu tua menuju ibu kota?\^"
    )

    plan = apply_layout(parsed, translations, force_fallback_font=True)
    assert plan.report.paginated_blocks_count >= 1
    assert plan.report.extra_pages_added >= 1

    inject_project(
        parsed,
        plan.translations,
        output_data_dir=out_data_dir,
        paginated_blocks=plan.paginated_blocks,
    )

    patched_map = read_mv_json(out_data_dir / "Map001.json")
    patched_cmds = patched_map["events"][1]["pages"][0]["list"]

    # Must inject multiple code=101 headers with identical parameters, all valid structurally.
    headers_101 = [cmd for cmd in patched_cmds if isinstance(cmd, dict) and cmd.get("code") == 101]
    orig_101 = [cmd for cmd in orig_cmds if isinstance(cmd, dict) and cmd.get("code") == 101]
    assert len(headers_101) > len(orig_101)
    assert verify_structure_invariant(orig_cmds, patched_cmds).valid is True
    assert json.loads((out_data_dir / "System.json").read_text(encoding="utf-8"))["terms"]


def test_path_a_wordwrap_pagination_br_multi_para_and_disabled_overflow(tmp_path: Path) -> None:
    game_root = _copy_fixture_game(tmp_path)
    plugins_js = game_root / "www" / "js" / "plugins.js"
    plugins_js.write_text(
        "var $plugins = "
        + json.dumps(
            [
                {
                    "name": "YEP_MessageCore",
                    "status": True,
                    "description": "",
                    "parameters": {"Word Wrapping": "true", "Default Rows": "4"},
                }
            ]
        )
        + ";\n",
        encoding="utf-8",
    )

    profile = inspect_project(game_root)
    parsed = extract_project(profile)
    measurer = TextWidthMeasurer(profile, force_fallback=True)
    max_w = 500.0

    # Long <WordWrap> paragraph + explicit <br> overflowing 4 visual rows must paginate cleanly.
    long_br = (
        "<WordWrap>Baris pertama sangat panjang sekali untuk menguji pembagian kata otomatis "
        "pada jendela dialog ini.<br>Baris kedua pendek.<br>Baris ketiga pendek.<br>"
        "Baris keempat melampaui batas maksimal halaman pertama."
    )
    pages = paginate_dialogue_lines(
        [long_br],
        max_rows=4,
        allow_pagination=True,
        measurer=measurer,
        max_width=max_w,
        word_wrap_mode=True,
    )
    assert len(pages) == 2
    assert pages[0][0].startswith("<WordWrap>")
    assert "<br>" in pages[0][0]
    assert pages[1][0].startswith("<WordWrap>")

    # Multi-paragraph Path A with 2 x 3-row paragraphs + spacer splits cleanly across 2 pages.
    multi_pages = paginate_dialogue_lines(
        [
            "<WordWrap>Paragraf awal cukup panjang hingga memakan beberapa baris di layar dialog.",
            "",
            "<WordWrap>Paragraf kedua juga panjang sekali hingga melampaui empat baris total.",
        ],
        max_rows=4,
        allow_pagination=True,
        measurer=measurer,
        max_width=240.0,
        word_wrap_mode=True,
    )
    assert len(multi_pages) >= 2
    assert all(p[0] != "" for p in multi_pages)

    # Path A block with \px[10] triggers pagination_disabled even as a single-paragraph unit.
    first_dlg = next(u for u in parsed.units if u.bucket == "DIALOGUE")
    long_px = r"<WordWrap>\px[10]" + (
        "Kalimat panjang untuk menguji peringatan ketika paginasi dimatikan. " * 6
    )
    plan = apply_layout(parsed, {first_dlg.unit_id: long_px}, force_fallback_font=True)
    assert first_dlg.unit_id in plan.translations
    assert any(w.code == "pagination_disabled" for w in plan.report.warnings)


def test_font_scaling_expressions_nested_escapes_and_carry_order() -> None:
    base_profile = inspect_project(FIXTURE_ROOT)
    expr_plugins = PluginFlags(
        yep_core_engine=True,
        yep_message_core=True,
        plugin_params={
            "YEP_CoreEngine": {"Screen Width": "1000", "Box Width": "0", "Font Size": "28"},
            "YEP_MessageCore": {
                "Default Width": "Graphics.boxWidth - 80",
                "Face Indent": "Window_Base._faceWidth+24",
            },
        },
    )
    expr_cfg = resolve_layout_config(base_profile.model_copy(update={"plugins": expr_plugins}))
    assert expr_cfg.box_width == 920
    assert expr_cfg.face_indent == 168

    measurer = TextWidthMeasurer(base_profile, force_fallback=True)
    # \fs[42] increases width, \} shrinks width, \fr resets back to box 28px even on line 2+.
    w_base = measurer.measure_line("Halo")
    w_base_sp = measurer.measure_line(" Halo")
    w_large = measurer.measure_line(r"\fs[42]Halo")
    w_small = measurer.measure_line(r"\}Halo")
    w_after_fr, end_size = measurer.measure_tokens(
        tokenize_mv_escapes(r"\fr Halo"),
        base_font_size=42,
    )
    assert w_large > w_base > w_small
    assert w_after_fr == w_base_sp
    assert end_size == 28

    # Unknown \N[99] and \P[2] fall back to max actor name width rather than 0 px.
    w_max_actor = max(
        measurer.measure_text(name) for name in base_profile.database.actor_names_by_id.values()
    )
    assert measurer.measure_line(r"\N[99]") == w_max_actor
    assert measurer.measure_line(r"\P[2]") == w_max_actor

    # Nested face/pixel escape codes must still trigger face indent and pixel-pos guards.
    assert has_dynamic_face_code(r"Halo \af[\V[1]]") is True
    assert has_dynamic_face_code(r"Halo \pf[\V[1]]") is True
    assert has_pixel_positioning(r"\px[\V[1]]Geser") is True
    assert has_pixel_positioning(r"\py[\V[1]]Geser") is True

    # Punctuation glued to escapes stays attached; literal \\! survives boundary pause stripping.
    wrapped_glued, _ = wrap_text_to_lines(
        r"Kata pertama kedua ketiga keempat !\C[0]",
        max_width=185.0,
        measurer=measurer,
    )
    assert all(not line.lstrip().startswith("!") for line in wrapped_glued)

    mixed_size_pages = paginate_dialogue_lines(
        [
            r"\n<Lyra>\C[2]\fs[34]\{Satu\\!",
            r"Dua\!",
            "Tiga",
            r"Empat\!\C[0]",
            r"\C[2]Lima",
            r"Enam\fr",
            "Tujuh",
        ],
        max_rows=4,
        allow_pagination=True,
    )
    # Trailing \! pause before \C[0] strips while preserving \fs[34]\{ across break.
    assert len(mixed_size_pages) == 2
    assert mixed_size_pages[0][-1].endswith(r"\C[0]") and r"\!" not in mixed_size_pages[0][-1]
    assert mixed_size_pages[1][0].startswith(r"\n<Lyra>\fs[34]\{")

    # Test mixed \n<...> with literal \\! pause safety and \fr reset clearing size carry.
    lit_and_reset = paginate_dialogue_lines(
        [
            r"\n<Aldric>\C[2]\{Baris 1\\!",
            "Baris 2",
            "Baris 3",
            r"Baris 4\fr",
            "Baris 5",
        ],
        max_rows=4,
        allow_pagination=True,
    )
    assert lit_and_reset[0][-1].endswith(r"\fr")
    assert lit_and_reset[1][0].startswith(r"\n<Aldric>Baris 5")

    literal_slash_bang = paginate_dialogue_lines(
        [
            r"\n<Aldric>Baris 1",
            "Baris 2",
            "Baris 3",
            r"Teriak\\!",
            "Lanjut",
        ],
        max_rows=4,
        allow_pagination=True,
    )
    assert literal_slash_bang[0][-1] == r"Teriak\\!"


def test_font_fallback_line_overflow_guards_and_nested_pixel_pos_disable(tmp_path: Path) -> None:
    game_root = _copy_fixture_game(tmp_path)
    broken_woff = game_root / "www" / "fonts" / "broken.woff2"
    broken_woff.write_bytes(b"corrupt")
    common_path = game_root / "www" / "data" / "CommonEvents.json"
    common_data = [
        None,
        {
            "id": 1,
            "name": "CommentOnly",
            "trigger": 0,
            "switchId": 1,
            "list": [
                {"code": 355, "indent": 0, "parameters": ["// disabled comment: this._index"]},
                {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                {"code": 401, "indent": 0, "parameters": ["Comment ignored here."]},
                {"code": 0, "indent": 0, "parameters": []},
            ],
        },
        {
            "id": 2,
            "name": "IndexCommon",
            "trigger": 0,
            "switchId": 1,
            "list": [
                {"code": 355, "indent": 0, "parameters": ["$gameTemp._x = this._index;"]},
                {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                {"code": 401, "indent": 0, "parameters": ["Common event line."]},
                {"code": 0, "indent": 0, "parameters": []},
            ],
        },
    ]
    write_mv_json(common_path, common_data)

    # Also set Map001 event 1 note/nested pixel pos check cleanly via translations.
    profile = inspect_project(game_root)
    parsed = extract_project(profile)
    assert "CommonEvents:ce2" in parsed.logic_scan.index_sensitive_locations
    assert "CommonEvents:ce1" not in parsed.logic_scan.index_sensitive_locations

    # Check MPP_ChoiceEX prefix is NOT counted as overflow when visible text is short,
    # and protected_logic units are omitted from plan.translations.
    protected_units = [u for u in parsed.units if u.protected_logic or u.unsupported]
    ce2_dlg = next(u for u in parsed.units if u.unit_id.startswith("CommonEvents:ce2"))
    map_dlg = next(u for u in parsed.units if u.unit_id.startswith("Map001:ev1"))
    short_choice = next(u for u in parsed.units if u.bucket == "CHOICE" and not u.unsupported)

    translations = {
        ce2_dlg.unit_id: " ".join(f"kata{i}" for i in range(45)),
        map_dlg.unit_id: r"\px[\V[1]]" + ("A" * 120) + r"\V[1]",
        short_choice.unit_id: "Singkat",
        **{u.unit_id: "TAMPERED" for u in protected_units},
    }
    plan = apply_layout(
        parsed,
        translations,
        font_path_override=broken_woff,
        force_fallback_font=False,
    )
    codes = {w.code for w in plan.report.warnings}
    assert "font_fallback" in codes
    assert "line_overflow" in codes
    assert "pagination_disabled" in codes
    assert "choice_overflow" not in codes
    for u in protected_units:
        assert u.unit_id not in plan.translations

    # Test inject_project safely ignores malformed empty paginated inner pages ((),).
    out_dir = tmp_path / "empty_page_out"
    out_dir.mkdir(parents=True)
    first_block = next(b for b in parsed.dialogue_blocks if ce2_dlg.unit_id in b.unit_ids)
    inject_project(
        parsed,
        {ce2_dlg.unit_id: "Baris aman"},
        output_data_dir=out_dir,
        paginated_blocks={first_block.block_id: ((),)},
    )
    patched_common = read_mv_json(out_dir / "CommonEvents.json")
    assert verify_structure_invariant(common_data[2]["list"], patched_common[2]["list"]).valid


def test_conservative_safety_margin_for_custom_and_fallback_fonts(tmp_path: Path) -> None:
    from lokarpg.core.models import LayoutConfig

    assert LayoutConfig().safety_margin == 0.94

    base_profile = inspect_project(FIXTURE_ROOT)
    assert resolve_layout_config(base_profile).safety_margin == 0.94

    fallback_cfg = resolve_layout_config(base_profile, used_fallback_font=True)
    assert fallback_cfg.safety_margin == 0.82

    custom_font_profile = base_profile.model_copy(
        update={"font": FontInfo(font_filename="pixel-retro.ttf")}
    )
    custom_cfg = resolve_layout_config(custom_font_profile)
    assert custom_cfg.safety_margin == 0.93
    custom_fallback_cfg = resolve_layout_config(custom_font_profile, used_fallback_font=True)
    assert custom_fallback_cfg.safety_margin == 0.82

    broken_woff = tmp_path / "broken.woff2"
    broken_woff.write_bytes(b"invalid font bytes")
    parsed = extract_project(base_profile)
    sample_unit = next(u for u in parsed.units if u.unit_id.startswith("Map001:ev1"))
    plan = apply_layout(
        parsed,
        {sample_unit.unit_id: "Baris uji sangat panjang " * 3},
        font_path_override=broken_woff,
        force_fallback_font=False,
    )
    assert plan.report.used_fallback_font is True
    assert plan.config.safety_margin == 0.82


def test_text_width_measurer_caches_getlength_and_caps_memory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from PIL import ImageFont

    profile = inspect_project(FIXTURE_ROOT)
    fake_font = tmp_path / "GameFont.ttf"
    fake_font.write_bytes(b"synthetic-ttf-bytes")

    getlength_calls: list[tuple[int, str]] = []

    class _SpyFont:
        def __init__(self, size: int) -> None:
            self._size = size

        def getlength(self, text: str) -> float:
            getlength_calls.append((self._size, text))
            scale = self._size / 28.0
            return sum((16.0 if ch.isupper() else 10.0) * scale for ch in text)

    monkeypatch.setattr(ImageFont, "truetype", lambda _path, size: _SpyFont(size))

    measurer = TextWidthMeasurer(profile, font_path_override=fake_font)
    assert measurer.using_fallback_font is False
    assert measurer.measure_text("") == 0.0
    assert getlength_calls == []

    first_w = measurer.measure_text("Halo")
    for _ in range(5):
        assert measurer.measure_text("Halo") == first_w
    scaled_w = measurer.measure_text("Halo", font_size=32)
    for _ in range(3):
        assert measurer.measure_text("Halo", font_size=32) == scaled_w

    line_w = measurer.measure_line(r"\V[1] \V[1]")
    assert measurer.measure_line(r"\V[1] \V[1]") == line_w

    assert getlength_calls.count((28, "Halo")) == 1
    assert getlength_calls.count((32, "Halo")) == 1
    assert getlength_calls.count((28, "9999")) == 1
    assert measurer._measure_cache[(28, "Halo")] == first_w

    for idx in range(65600):
        measurer.measure_text(f"kata_{idx}")
    assert len(measurer._measure_cache) <= 65536


def test_apply_layout_identical_with_and_without_measure_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from PIL import ImageFont

    game_root = _copy_fixture_game(tmp_path)
    profile = inspect_project(game_root)
    parsed = extract_project(profile)

    fake_font = tmp_path / "GameFont.ttf"
    fake_font.write_bytes(b"synthetic-ttf-bytes")

    class _StubFont:
        def __init__(self, size: int) -> None:
            self._size = size

        def getlength(self, text: str) -> float:
            scale = self._size / 28.0
            return sum((15.0 if ch.isupper() else 9.5) * scale for ch in text)

    monkeypatch.setattr(ImageFont, "truetype", lambda _path, size: _StubFont(size))

    translations = {u.unit_id: u.source_text for u in parsed.units}
    first_dlg = next(u for u in parsed.units if u.bucket == "DIALOGUE")
    translations[first_dlg.unit_id] = (
        r"\n<Aldric>\C[2]\{Halo \N[1]! Apakah kamu membawa \C[3]Ramuan\C[2] "
        r"seharga \V[1]\G dengan \I[16] untuk perjalanan panjang menuju benteng utara "
        r"sebelum malam tiba dan gerbang kota ditutup rapat?\fr\}"
    )

    plan_cached_font = apply_layout(parsed, translations, font_path_override=fake_font)
    plan_cached_fallback = apply_layout(parsed, translations, force_fallback_font=True)

    orig_measure_text = TextWidthMeasurer.measure_text

    def uncached_measure_text(
        self: TextWidthMeasurer,
        text: str,
        *,
        font_size: int | None = None,
    ) -> float:
        self._measure_cache.clear()
        return orig_measure_text(self, text, font_size=font_size)

    monkeypatch.setattr(TextWidthMeasurer, "measure_text", uncached_measure_text)

    plan_uncached_font = apply_layout(parsed, translations, font_path_override=fake_font)
    plan_uncached_fallback = apply_layout(parsed, translations, force_fallback_font=True)

    assert plan_cached_font.model_dump() == plan_uncached_font.model_dump()
    assert plan_cached_fallback.model_dump() == plan_uncached_fallback.model_dump()


def test_check_lines_overflow_no_double_step_on_multiline_braces() -> None:
    """Multi-line \\{ scaling must step font size once per token, not twice."""
    from lokarpg.core.layout import _check_lines_overflow
    from lokarpg.core.models import LayoutWarning

    profile = inspect_project(FIXTURE_ROOT)
    measurer = TextWidthMeasurer(profile, force_fallback=True)
    # Base font_size=28; line 1 steps \{ once -> 40px.
    # Line 2 "MMMMM" = 5 * 0.82 * 40 = 164.0px (vs buggy double-step 52px -> 213.2px).
    warnings_ok: list[LayoutWarning] = []
    _check_lines_overflow(
        [r"\{A", "MMMMM"],
        max_width=180.0,
        measurer=measurer,
        unit_id="u_step_ok",
        file_name="Map001.json",
        location="ev1:p0/401[0]",
        warnings=warnings_ok,
    )
    assert warnings_ok == []

    # True overflow at single-step 40px (164.0px > 150.0px) must still warn.
    warnings_over: list[LayoutWarning] = []
    _check_lines_overflow(
        [r"\{A", "MMMMM"],
        max_width=150.0,
        measurer=measurer,
        unit_id="u_step_over",
        file_name="Map001.json",
        location="ev1:p0/401[0]",
        warnings=warnings_over,
    )
    assert len(warnings_over) == 1
    assert warnings_over[0].code == "line_overflow"
    assert warnings_over[0].measured_px == pytest.approx(164.0)


def test_resolve_layout_config_mv_vs_mz_defaults_and_plugin_override() -> None:
    """MZ uses padding=40, face_indent=160 (776/616) while MV keeps 36/168 (780/612)."""
    mv_profile = inspect_project(FIXTURE_ROOT)
    mv_cfg = resolve_layout_config(mv_profile)
    assert mv_cfg.padding == 36
    assert mv_cfg.face_indent == 168
    assert mv_cfg.effective_width(has_face=False) == pytest.approx(780 * 0.94)
    assert mv_cfg.effective_width(has_face=True) == pytest.approx(612 * 0.94)

    mz_fixture = Path(__file__).resolve().parent / "fixtures" / "sample_mz_game"
    mz_profile = inspect_project(mz_fixture)
    mz_cfg = resolve_layout_config(mz_profile)
    assert mz_cfg.padding == 40
    assert mz_cfg.face_indent == 160
    assert mz_cfg.effective_width(has_face=False) == pytest.approx(776 * 0.94)
    assert mz_cfg.effective_width(has_face=True) == pytest.approx(616 * 0.94)

    # Plugin override on MZ (e.g. GALV_MessageBustsMZ) still overrides default_face_indent.
    galv_mz_plugins = mz_profile.plugins.model_copy(
        update={
            "galv_message_busts_mz": True,
            "plugin_params": {
                **mz_profile.plugins.plugin_params,
                "GALV_MessageBustsMZ": {"Text X Offset": "210"},
            },
        }
    )
    galv_mz_cfg = resolve_layout_config(mz_profile.model_copy(update={"plugins": galv_mz_plugins}))
    assert galv_mz_cfg.padding == 40
    assert galv_mz_cfg.face_indent == 210


def test_bare_c_color_reset_does_not_carry_over_to_next_page() -> None:
    """Bare \\C resets active_color so page 2 does not inherit page 1's color."""
    reset_lines = [
        r"\n<Aldric>\C[18]PERINGATAN\C kembali normal.",
        "Baris dua.",
        "Baris tiga.",
        "Baris empat.",
        "Baris lima halaman dua.",
    ]
    pages = paginate_dialogue_lines(reset_lines, max_rows=4, allow_pagination=True)
    assert len(pages) == 2
    assert pages[1][0].startswith(r"\n<Aldric>Baris lima")
    assert r"\C[18]" not in pages[1][0]
    assert r"\C" not in pages[1][0]


def test_wave_c_normalize_typography_strips_bom_unconditionally() -> None:
    raw = "\ufeffHalo\ufeff dunia\u200b!"
    cleaned = normalize_typography(raw)
    assert "\ufeff" not in cleaned
    assert "\u200b" not in cleaned
    assert cleaned == "Halo dunia!"


def test_layout_wraps_centered_text_when_wordwrap_off_and_carries_align_on_pagination(
    tmp_path: Path,
) -> None:
    root = _copy_fixture_game(tmp_path / "mv_center")
    _write_json_map = root / "www" / "data" / "Map001.json"
    long_center = (
        "<CENTER>Penelitian tentang hal supranatural sudah dimulai sejak abad kedelapan belas "
        "namun hingga kini belum ada bukti pasti bahwa hantu benar-benar ada di dunia ini "
        "dan semua kesaksian harus diuji secara ketat oleh para peneliti modern."
    )
    _write_json_map.write_text(
        json.dumps(
            {
                "displayName": "Intro",
                "events": [
                    None,
                    {
                        "id": 1,
                        "name": "IntroCenter",
                        "pages": [
                            {
                                "list": [
                                    {"code": 101, "indent": 0, "parameters": ["", 0, 2, 2]},
                                    {"code": 401, "indent": 0, "parameters": [long_center]},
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

    parsed_off = extract_project(inspect_project(root))
    uid = next(u.unit_id for u in parsed_off.units if u.bucket == "DIALOGUE")
    plan_off = apply_layout(parsed_off, {uid: long_center}, force_fallback_font=True)
    wrapped_lines = plan_off.translations[uid].split("\n")
    assert len(wrapped_lines) >= 2
    assert wrapped_lines[0].startswith("<CENTER>")

    # Pagination (>4 lines) carries <CENTER> onto page 2 line 0.
    five_center = f"{long_center} Tambahan kalimat agar lebih dari empat baris penuh."
    plan_paged = apply_layout(parsed_off, {uid: five_center}, force_fallback_font=True)
    pages = plan_paged.paginated_blocks[parsed_off.dialogue_blocks[0].block_id]
    assert len(pages) >= 2
    assert pages[1][0].startswith("<CENTER>")

    # When auto_word_wrap=True, <CENTER> text is NOT hard-wrapped.
    plugins_js = root / "www" / "js" / "plugins.js"
    plugins_js.write_text(
        "var $plugins = "
        + json.dumps(
            [
                {
                    "name": "YEP_MessageCore",
                    "status": True,
                    "description": "",
                    "parameters": {"Word Wrapping": "true"},
                }
            ]
        )
        + ";\n",
        encoding="utf-8",
    )
    parsed_on = extract_project(inspect_project(root))
    plan_on = apply_layout(parsed_on, {uid: long_center}, force_fallback_font=True)
    assert "\n" not in plan_on.translations[uid]


def test_layout_preserves_standalone_namebox_and_leading_spacer_on_pagination(
    tmp_path: Path,
) -> None:
    root = _copy_fixture_game(tmp_path / "mv_namebox")
    (root / "www" / "data" / "Map001.json").write_text(
        json.dumps(
            {
                "displayName": "Room",
                "events": [
                    None,
                    {
                        "id": 1,
                        "name": "StandaloneNamebox",
                        "pages": [
                            {
                                "list": [
                                    {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                                    {"code": 401, "indent": 0, "parameters": ["\\n<[ ??? ]> "]},
                                    {"code": 401, "indent": 0, "parameters": ["Line one."]},
                                    {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                                    {
                                        "code": 401,
                                        "indent": 0,
                                        "parameters": ["\\pop[1]Popup line."],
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

    parsed = extract_project(inspect_project(root))
    uids = [u.unit_id for u in parsed.units if u.bucket == "DIALOGUE"]
    four_lines = "Baris satu.\nBaris dua.\nBaris tiga.\nBaris empat."
    five_lines = f"\\pop[1] {four_lines}\nBaris lima."
    plan = apply_layout(
        parsed,
        {uids[0]: four_lines, uids[1]: five_lines},
        force_fallback_font=True,
    )

    pages = plan.paginated_blocks[parsed.dialogue_blocks[0].block_id]
    assert len(pages) == 2
    assert all(len(p) <= 4 for p in pages)
    assert pages[0][0] == "\\n<[ ??? ]> "
    assert pages[1][0] == "\\n<[ ??? ]> "

    # Leading spacer "" on page 0 is preserved during pagination.
    spacer_pages = paginate_dialogue_lines(
        ["", "Satu", "Dua", "Tiga", "Empat"],
        max_rows=4,
    )
    assert len(spacer_pages) == 2
    assert spacer_pages[0][0] == ""

    # \pop[1] disables auto-pagination.
    assert parsed.dialogue_blocks[1].block_id not in plan.paginated_blocks
    assert any(w.code == "pagination_disabled" for w in plan.report.warnings)


def test_paginate_dialogue_lines_word_wrap_with_standalone_namebox_respects_max_rows() -> None:
    """word_wrap_mode=True with standalone_namebox must not exceed max_rows on page 2+."""
    cfg = LayoutConfig(
        box_width=816,
        padding=36,
        safety_margin=0.94,
        default_rows=4,
        font_size=28,
    )
    profile = inspect_project(FIXTURE_ROOT)
    measurer = TextWidthMeasurer(profile, config=cfg, force_fallback=True)
    lines = [
        "\\n<Elena>",
        "Baris satu.",
        "Baris dua.",
        "Baris tiga.",
        "Baris empat.",
        "Baris lima.",
        "Baris enam.",
        "Baris tujuh.",
    ]
    pages = paginate_dialogue_lines(
        lines,
        max_rows=4,
        measurer=measurer,
        max_width=cfg.effective_width(has_face=False),
        word_wrap_mode=True,
    )
    assert len(pages) >= 3
    assert all(page[0] == "\\n<Elena>" for page in pages)
    assert all(len(page) <= 4 for page in pages)


def test_position_with_width_wraps_prose_segments_and_keeps_center_header_single_line(
    tmp_path: Path,
) -> None:
    """<Position: x, y, w, h> uses width w, disables word-wrap & pagination, wraps prose only."""
    root = tmp_path / "mz_pos_wrap"
    data_dir = root / "data"
    fonts_dir = root / "fonts"
    js_dir = root / "js"
    data_dir.mkdir(parents=True)
    fonts_dir.mkdir(parents=True)
    js_dir.mkdir(parents=True)

    (data_dir / "System.json").write_text(
        json.dumps(
            {
                "gameTitle": "Synth Pos",
                "locale": "en_US",
                "currencyUnit": "G",
                "advanced": {"screenWidth": 960, "uiAreaWidth": 960, "fontSize": 24},
            }
        ),
        encoding="utf-8",
    )
    for tbl in ("Actors", "Items", "Skills", "Weapons", "Armors", "Enemies", "Classes", "States"):
        (data_dir / f"{tbl}.json").write_text(json.dumps([None]), encoding="utf-8")
    (data_dir / "MapInfos.json").write_text(json.dumps([None]), encoding="utf-8")
    (js_dir / "plugins.js").write_text(
        "var $plugins = "
        + json.dumps(
            [
                {
                    "name": "VisuMZ_1_MessageCore",
                    "status": True,
                    "parameters": {
                        "General:struct": json.dumps(
                            {"MessageRows:num": "3", "MessageWidth:num": "640"}
                        ),
                        "WordWrap:struct": json.dumps(
                            {"EnableWordWrap": "", "MessageWindow:eval": "true"}
                        ),
                    },
                }
            ]
        )
        + ";",
        encoding="utf-8",
    )
    (data_dir / "Map001.json").write_text(
        json.dumps(
            {
                "displayName": "Test",
                "events": [
                    None,
                    {
                        "id": 1,
                        "name": "Notice",
                        "pages": [
                            {
                                "list": [
                                    {
                                        "code": 357,
                                        "indent": 0,
                                        "parameters": [
                                            "VisuMZ_1_MessageCore",
                                            "MessageWindowProperties",
                                            "Message: Properties",
                                            {
                                                "Rows:num": "10",
                                                "Width:num": "752",
                                                "WordWrap:str": "No Change",
                                            },
                                        ],
                                    },
                                    {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, ""]},
                                    {
                                        "code": 401,
                                        "indent": 0,
                                        "parameters": [
                                            (
                                                "<Position: 64, 64, 800, 344>"
                                                "<Center>Title Notice Header That Stays "
                                                "Centered On One Line</Center>"
                                            )
                                        ],
                                    },
                                    {
                                        "code": 401,
                                        "indent": 0,
                                        "parameters": [
                                            " ".join(f"kalimatpanjang{i}" for i in range(18))
                                        ],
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

    parsed = extract_project(inspect_project(root))
    block = parsed.dialogue_blocks[0]
    assert block.layout_rows == 10
    assert block.layout_width == 752
    header_uid, body_uid = block.unit_ids
    translations = {u.unit_id: u.source_text for u in parsed.units}
    plan = apply_layout(parsed, translations, force_fallback_font=True)

    assert "\n" not in plan.translations[header_uid]
    assert "\n" in plan.translations[body_uid]
    assert block.block_id not in plan.paginated_blocks
    assert not any(w.code == "pagination_disabled" for w in plan.report.warnings)

    # Lines wrapped at width 800 must exceed 640-box safe width (showing 800 override took effect).
    cfg_640 = resolve_layout_config(parsed.profile, used_fallback_font=True)
    measurer = TextWidthMeasurer(parsed.profile, config=cfg_640, force_fallback=True)
    max_line_px = max(measurer.measure_line(ln) for ln in plan.translations[body_uid].split("\n"))
    assert max_line_px > cfg_640.effective_width(has_face=False)
    assert max_line_px <= (800 - cfg_640.padding) * cfg_640.safety_margin + 1e-6


def test_position_width_inherited_to_followup_101_when_rows_gt_4_and_non_align_position_joins(
    tmp_path: Path,
) -> None:
    """Inherit <Position: x,y,w,h> to next 101 in >4-row box and merge non-align <Position>."""
    root = tmp_path / "mz_pos_inherit"
    data_dir = root / "data"
    fonts_dir = root / "fonts"
    js_dir = root / "js"
    data_dir.mkdir(parents=True)
    fonts_dir.mkdir(parents=True)
    js_dir.mkdir(parents=True)

    (data_dir / "System.json").write_text(
        json.dumps(
            {
                "gameTitle": "Synth Inherit",
                "locale": "en_US",
                "currencyUnit": "G",
                "advanced": {"screenWidth": 960, "uiAreaWidth": 960, "fontSize": 24},
            }
        ),
        encoding="utf-8",
    )
    for tbl in ("Actors", "Items", "Skills", "Weapons", "Armors", "Enemies", "Classes", "States"):
        (data_dir / f"{tbl}.json").write_text(json.dumps([None]), encoding="utf-8")
    (data_dir / "MapInfos.json").write_text(json.dumps([None]), encoding="utf-8")
    (js_dir / "plugins.js").write_text(
        "var $plugins = "
        + json.dumps(
            [
                {
                    "name": "VisuMZ_1_MessageCore",
                    "status": True,
                    "parameters": {
                        "General:struct": json.dumps(
                            {"MessageRows:num": "4", "MessageWidth:num": "640"}
                        ),
                        "WordWrap:struct": json.dumps(
                            {"EnableWordWrap": "", "MessageWindow:eval": "true"}
                        ),
                    },
                }
            ]
        )
        + ";",
        encoding="utf-8",
    )
    long_followup = " ".join(f"kalimatlanjutan{i}" for i in range(18))
    (data_dir / "Map001.json").write_text(
        json.dumps(
            {
                "displayName": "Test",
                "events": [
                    None,
                    {
                        "id": 1,
                        "name": "NoticeAndNarration",
                        "pages": [
                            {
                                "list": [
                                    {
                                        "code": 357,
                                        "indent": 0,
                                        "parameters": [
                                            "VisuMZ_1_MessageCore",
                                            "MessageWindowProperties",
                                            "Message: Properties",
                                            {
                                                "Rows:num": "10",
                                                "Width:num": "752",
                                                "WordWrap:str": "No Change",
                                            },
                                        ],
                                    },
                                    {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, ""]},
                                    {
                                        "code": 401,
                                        "indent": 0,
                                        "parameters": [
                                            "<Position: 64, 64, 800, 344><Center>Notice</Center>"
                                        ],
                                    },
                                    {"code": 401, "indent": 0, "parameters": ["Line two here."]},
                                    {"code": 401, "indent": 0, "parameters": ["Line three here."]},
                                    {"code": 401, "indent": 0, "parameters": ["Line four here."]},
                                    {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, ""]},
                                    {"code": 401, "indent": 0, "parameters": [long_followup]},
                                    {
                                        "code": 102,
                                        "indent": 0,
                                        "parameters": [["Confirm", "Cancel"], -1, 0, 1, 0],
                                    },
                                    {"code": 404, "indent": 0, "parameters": []},
                                    {
                                        "code": 357,
                                        "indent": 0,
                                        "parameters": [
                                            "VisuMZ_1_MessageCore",
                                            "MessageWindowProperties",
                                            "Message: Properties",
                                            {
                                                "Rows:num": "14",
                                                "Width:num": "0",
                                                "WordWrap:str": "false",
                                            },
                                        ],
                                    },
                                    {"code": 101, "indent": 0, "parameters": ["", 0, 2, 2, ""]},
                                    {
                                        "code": 401,
                                        "indent": 0,
                                        "parameters": [
                                            "<Position: 184, 16, 640, 500>The sun rises slowly "
                                        ],
                                    },
                                    {
                                        "code": 401,
                                        "indent": 0,
                                        "parameters": [
                                            "over the northern valley while travelers prepare "
                                        ],
                                    },
                                    {
                                        "code": 401,
                                        "indent": 0,
                                        "parameters": ["their supplies for a long journey ahead."],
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

    parsed = extract_project(inspect_project(root))
    _b0, b1, b2 = parsed.dialogue_blocks
    assert b1.layout_width == 800
    assert b1.layout_word_wrap is False
    assert len(b2.unit_ids) == 1
    assert b2.paragraphs == (
        (
            "<Position: 184, 16, 640, 500>The sun rises slowly "
            "over the northern valley while travelers prepare "
            "their supplies for a long journey ahead."
        ),
    )

    translations = {u.unit_id: u.source_text for u in parsed.units}
    plan = apply_layout(parsed, translations, force_fallback_font=True)

    b1_uid = b1.unit_ids[0]
    assert "\n" in plan.translations[b1_uid]
    cfg_640 = resolve_layout_config(parsed.profile, used_fallback_font=True)
    measurer = TextWidthMeasurer(parsed.profile, config=cfg_640, force_fallback=True)
    b1_max_px = max(measurer.measure_line(ln) for ln in plan.translations[b1_uid].split("\n"))
    assert b1_max_px > cfg_640.effective_width(has_face=False)
    assert b1_max_px <= (800 - cfg_640.padding) * cfg_640.safety_margin + 1e-6

    b2_uid = b2.unit_ids[0]
    assert "\n" in plan.translations[b2_uid]
    b2_lines = plan.translations[b2_uid].split("\n")
    assert b2_lines[0].startswith("<Position: 184, 16, 640, 500>The sun")
    assert (
        max(measurer.measure_line(ln) for ln in b2_lines)
        <= (640 - cfg_640.padding) * cfg_640.safety_margin + 1e-6
    )
