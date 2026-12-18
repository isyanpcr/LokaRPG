from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from lokarpg.core.layout import (
    _split_by_br_tokens,
    apply_layout,
    has_visumz_alignment_tag,
    has_visumz_layout_control,
    paginate_dialogue_lines,
    resolve_layout_config,
)
from lokarpg.core.models import (
    CommandLocation,
    DatabaseTerms,
    DialogueBlock,
    EncryptedOrCorruptDataError,
    FontInfo,
    LogicScanReport,
    ParsedProject,
    PluginFlags,
    ProjectProfile,
    TextSegment,
    TextUnit,
)
from lokarpg.core.qa import _extract_end_punctuation
from lokarpg.core.shield import shield_text, tokenize_mv_escapes, unshield_text
from lokarpg.core.validator import validate_translation
from lokarpg.engines.rm_json.inspector import (
    MAX_JSON_NESTING_DEPTH,
    has_image_menu_plugin,
    inspect_project,
    parse_plugins_js,
    write_mv_json,
)
from lokarpg.engines.rm_json.logic_scanner import scan_project_logic


def _make_mz_profile(
    tmp_path: Path,
    *,
    plugins: PluginFlags | None = None,
    system_font_size: int | None = 26,
    ui_area_width: int | None = 816,
) -> ProjectProfile:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    return ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path,
        data_dir=data_dir,
        game_title="Oakvale Phase 2",
        engine="mz",
        engine_display_name="RPG Maker MZ",
        plugins=plugins or PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(),
        system_font_size=system_font_size,
        ui_area_width=ui_area_width,
    )


def _make_single_dialogue_parsed(
    profile: ProjectProfile,
    text: str,
    *,
    lines: tuple[str, ...] | None = None,
) -> tuple[ParsedProject, str]:
    uid = "Map001:ev1:p0:cmd0:101:p0"
    loc = CommandLocation(file_name="Map001.json", container_kind="map_event", owner_id=1)
    raw_lines = lines or (text,)
    block = DialogueBlock(
        block_id="Map001:ev1:p0:cmd0:101",
        location=loc,
        header_index=0,
        indent=0,
        header_parameters=("", 0, 0, 2, ""),
        line_start_index=1,
        line_end_index=1 + len(raw_lines),
        speaker="NARRATOR",
        has_choices_after=False,
        segments=(
            TextSegment(
                is_spacer=False,
                text=text,
                original_lines=raw_lines,
                unit_id=uid,
            ),
        ),
        paragraphs=(text,),
        unit_ids=(uid,),
    )
    unit = TextUnit(
        unit_id=uid,
        file_name="Map001.json",
        bucket="DIALOGUE",
        source_text=text,
        speaker="NARRATOR",
        location="Map001:ev1:p0.list[0]",
    )
    parsed = ParsedProject(
        profile=profile,
        logic_scan=LogicScanReport(),
        units=(unit,),
        dialogue_blocks=(block,),
    )
    return parsed, uid


def test_shield_trap1_html_tags_and_free_html_roundtrip() -> None:
    plain_html = "Use <b>bold</b> and <i>italic</i> here."
    plain_payload = shield_text(plain_html, mode="free_html", normalize=False)
    assert "<b>" not in plain_payload.masked_text
    assert "</b>" not in plain_payload.masked_text
    assert "<i>" not in plain_payload.masked_text
    assert "</i>" not in plain_payload.masked_text
    assert "<b id=" not in plain_payload.masked_text
    assert "<i id=" not in plain_payload.masked_text
    assert plain_payload.masked_text.count("<x id=") == 4

    src = r"\c[1]Use <b>bold</b> and <i>italic</i> inside \fi<i>nested</i>\fr\c[0]!"
    payload = shield_text(src, mode="free_html", normalize=False)

    # <b>/</b>/<i>/</i> must be void <x id="..."/> tags; the single </b> and </i> belong only
    # to paired \c[1]...\c[0] (<b id="0">...</b>) and \fi...\fr (<i id="5">...</i>).
    assert payload.masked_text.count("<b id=") == 1
    assert payload.masked_text.count("</b>") == 1
    assert payload.masked_text.count("<i id=") == 1
    assert payload.masked_text.count("</i>") == 1
    assert "<b>" not in payload.masked_text
    assert "<i>" not in payload.masked_text
    assert payload.masked_text.count("<x id=") == 6

    # Simulate MT inserting space after void tag <b> / <i>.
    simulated_mt = payload.masked_text.replace("bold", " bold").replace("italic", " italic")
    restored = unshield_text(simulated_mt, payload, restore_norm=False)
    assert restored == src
    assert validate_translation(src, restored).valid

    # Tight prefix check handles uppercase <B>/<I> cleanly without breaking plain </b>.
    upper_src = "<B>Alert</B> message!"
    upper_payload = shield_text(upper_src, mode="free_html", normalize=False)
    mt_upper = upper_payload.masked_text.replace("Alert", " Peringatan")
    assert (
        unshield_text(mt_upper, upper_payload, restore_norm=False) == "<B>Peringatan</B> message!"
    )


def test_shield_trap2_trap3_token_kinds_and_roundtrips() -> None:
    # Trap 3: [Locked] and [???] must stay TEXT.
    for prose in ("[Locked] Check the chest.", "[???] Unknown voice"):
        toks = tokenize_mv_escapes(prose)
        assert all(t.kind == "TEXT" for t in toks), prose

    # Trap 2: \fiHello still splits \fi + Hello while longer VisuMZ backslash codes match first.
    fi_tokens = tokenize_mv_escapes(r"\fiHello")
    assert [(t.kind, t.raw) for t in fi_tokens] == [
        ("ESCAPE_YANFLY", r"\fi"),
        ("TEXT", "Hello"),
    ]

    # Verify ESCAPE_CORE vs ESCAPE_YANFLY classification across VisuMZ/MZ/DKTools codes.
    core_samples = (
        r"\ItemName[5]",
        r"\Item[5]",
        r"\ItemQuantity[5]",
        r"\Class[1]",
        r"\ClassName[1]",
        r"\Skill[12]",
        r"\SkillName[12]",
        r"\Weapon[3]",
        r"\WeaponName[3]",
        r"\WeaponQuantity[3]",
        r"\Armor[2]",
        r"\ArmorName[2]",
        r"\ArmorQuantity[2]",
        r"\State[4]",
        r"\StateName[4]",
        r"\Enemy[1]",
        r"\EnemyName[1]",
        r"\Troop[1]",
        r"\TroopName[1]",
        r"\LastGainObj",
        r"\LastGainObjName",
        r"\tl{quest_1}",
        r"\translate{ui.ok}",
        r"\loc{menu.save}",
        r"\locale{title}",
        r"\localize{shop.buy}",
    )
    for sample in core_samples:
        toks = tokenize_mv_escapes(sample)
        assert len(toks) == 1 and toks[0].kind == "ESCAPE_CORE", sample

    # QA end-punctuation check must treat trailing ESCAPE_CORE like \ItemName[5] as content.
    assert _extract_end_punctuation(r"You found \ItemName[5]") == "bare"

    yanfly_samples = (
        "<b>",
        "</b>",
        "<i>",
        "</i>",
        "<line break>",
        "<Next Page>",
        "<Help>",
        "</Help>",
        "<RNG>",
        "</RNG>",
        "<left>",
        "</left>",
        "<center>",
        "</center>",
        "<right>",
        "</right>",
        "<Caps>",
        "</Caps>",
        "<Upper>",
        "</Upper>",
        "<Lower>",
        "</Lower>",
        "<Alt>",
        "</Alt>",
        "<Chaos>",
        "</Chaos>",
        "<ColorLock>",
        "</ColorLock>",
        "<Show>",
        "<Hide>",
        "<Enable>",
        "<Disable>",
        "<Auto>",
        "<Position: 100, 200>",
        "<Coordinates: 10, 20>",
        "<Dimensions: 400, 120>",
        "<Offset: 0, -10>",
        "<Choice Width: 300>",
        "<Choice Indent: 24>",
        "<BgColor: #112233>",
        "<BgImg: banner_sky>",
        "<FgImg2: frame_gold>",
        "<Shuffle>",
        r"\FontChange<RuneFont>",
        r"\HexColor<#ff00aa>",
        r"\picture<oak_crest>",
        r"\CenterPicture<banner_1>",
        r"\ChangeFace<Actor2,1>",
        r"\OutlineColor[#000000]",
        r"\OutlineWidth[4]",
        r"\ActorFace[1]",
        r"\PartyFace[2]",
        r"\FaceIndex[3]",
        r"\TextDelay[10]",
        r"\Wait[30]",
        r"\CommonEvent[7]",
        r"\ResetFont",
        r"\ResetColor",
        r"\NormalBG",
        r"\DimBG",
        r"\TransparentBG",
    )
    for sample in yanfly_samples:
        toks = tokenize_mv_escapes(sample)
        assert len(toks) == 1 and toks[0].kind == "ESCAPE_YANFLY", sample

    mixed = (
        r"\fiHello \FontChange<Serif>\HexColor<#ff00aa>Check\ResetColor \ItemName[5] "
        r"\Skill[12] \tl{quest_1} \LastGainObjName<line break><center>Go</center>"
        r"<Next Page><Auto><Position: 100, 200><Choice Width: 300>\ResetFont!"
    )
    for mode in ("free_plain", "free_html", "ai"):
        shielded = shield_text(mixed, mode=mode, normalize=False)
        restored = unshield_text(shielded.masked_text, shielded, restore_norm=False)
        assert restored == mixed, mode
        assert validate_translation(mixed, restored).valid, mode


def test_inspector_phase2_plugins_depth_guard_and_fossil_hybrid_scanner(tmp_path: Path) -> None:
    game_root = tmp_path / "hybrid_mz"
    (game_root / "js").mkdir(parents=True)
    (game_root / "data").mkdir(parents=True)
    (game_root / "js" / "rmmz_core.js").write_text("// rmmz", encoding="utf-8")

    plugins_payload = [
        {"name": "VisuMZ_0_CoreEngine", "status": True, "parameters": {}},
        {"name": "VisuMZ_1_MessageCore", "status": True, "parameters": {}},
        {"name": "GALV_MessageBustsMZ", "status": True, "parameters": {"Text X Offset": "180"}},
        {"name": "FOSSIL", "status": True, "parameters": {}},
        {"name": "FOSSIL_Post", "status": True, "parameters": {}},
        {"name": "DKTools_Localization", "status": True, "parameters": {}},
        {"name": "CGMZ_MenuCommandWindow", "status": True, "parameters": {}},
        {"name": "MOG_TitlePictureCom", "status": True, "parameters": {}},
    ]
    (game_root / "js" / "plugins.js").write_text(
        f"var $plugins = {json.dumps(plugins_payload)};\n",
        encoding="utf-8",
    )
    write_mv_json(
        game_root / "data" / "System.json",
        {
            "gameTitle": "Hybrid FOSSIL Quest",
            "advanced": {"fontSize": 26, "uiAreaWidth": 816},
            "terms": {"basic": [], "commands": [], "params": [], "messages": {}},
        },
    )

    # 12-step nested struct inside code 357 + MV code 356 in the same Map001.json (FOSSIL.js).
    # Each json.dumps wrapper adds 2 recursion steps (outer dict + decoded JSON), so keep within 16
    # while still exceeding the Phase 1 depth limit of 8; add an 18-step leaf to verify bound.
    nested_357: Any = {"leafLiteral": "DEEP_FOSSIL_FLAG_12"}
    for lvl in range(9):
        nested_357 = {f"lvl{lvl}": json.dumps(nested_357) if lvl == 0 else nested_357}

    too_deep_357: Any = {"tooDeep": "BEYOND_DEPTH_16_GUARD"}
    for lvl in range(18):
        too_deep_357 = {f"deep{lvl}": too_deep_357}
    nested_357["overflowBranch"] = too_deep_357

    write_mv_json(
        game_root / "data" / "Map001.json",
        {
            "displayName": "Oakvale Plaza",
            "events": [
                None,
                {
                    "id": 1,
                    "name": "HybridNPC",
                    "pages": [
                        {
                            "list": [
                                {
                                    "code": 356,
                                    "indent": 0,
                                    "parameters": ['QuestLog Set "MV_COMPAT_TAG"'],
                                },
                                {
                                    "code": 357,
                                    "indent": 0,
                                    "parameters": [
                                        "SyntheticMZ_Plugin",
                                        "RunTask",
                                        "Run Task",
                                        nested_357,
                                    ],
                                },
                                {"code": 0, "indent": 0, "parameters": []},
                            ]
                        }
                    ],
                },
            ],
        },
    )

    profile = inspect_project(game_root)
    assert profile.plugins.visumz_core_engine is True
    assert profile.plugins.visumz_message_core is True
    assert profile.plugins.galv_message_busts_mz is True
    assert profile.plugins.fossil_active is True
    assert profile.plugins.dktools_localization is True
    assert profile.plugins.cgmz_menu_command_window is True
    assert "MOG_TitlePictureCom" in profile.plugins.mog_plugins
    assert has_image_menu_plugin(profile.plugins) is True

    scan = scan_project_logic(profile)
    assert "MV_COMPAT_TAG" in scan.protected_literals
    assert "DEEP_FOSSIL_FLAG_12" in scan.protected_literals
    assert "BEYOND_DEPTH_16_GUARD" not in scan.protected_literals
    assert scan.mz_plugin_command_count == 1

    # plugins.js exceeding MAX_JSON_NESTING_DEPTH must fail deterministically with json_too_deep.
    deep_plug_root = tmp_path / "deep_plugins_mz"
    (deep_plug_root / "js").mkdir(parents=True)
    deep_depth = MAX_JSON_NESTING_DEPTH + 10
    (deep_plug_root / "js" / "plugins.js").write_text(
        f"var $plugins = {'[' * deep_depth}1{']' * deep_depth};\n",
        encoding="utf-8",
    )
    with pytest.raises(EncryptedOrCorruptDataError) as exc_info:
        parse_plugins_js(deep_plug_root)
    assert exc_info.value.code == "json_too_deep"


def test_layout_visumz_structs_alignment_control_line_break_and_style_carry(
    tmp_path: Path,
) -> None:
    flags = PluginFlags(
        visumz_core_engine=True,
        visumz_message_core=True,
        galv_message_busts_mz=True,
        plugin_params={
            "VisuMZ_0_CoreEngine": {
                "Resolution:struct": json.dumps(
                    {"ScreenWidth:num": "1024", "UIAreaWidth:num": "960"}
                ),
                "Font:struct": json.dumps({"FontSize:num": "24"}),
            },
            "VisuMZ_1_MessageCore": {
                "WordWrap:struct": json.dumps({"EnableWordWrap:eval": "true"}),
                "MessageWindow:struct": json.dumps(
                    {"MessageWidth:num": "900", "MessageRows:num": "5"}
                ),
            },
            "GALV_MessageBustsMZ": {
                "Text X Offset": "210",
            },
        },
    )
    prof = _make_mz_profile(tmp_path / "visu_cfg", plugins=flags)
    cfg = resolve_layout_config(prof)
    assert cfg.box_width == 900
    assert cfg.default_rows == 5
    assert cfg.font_size == 24
    assert cfg.face_indent == 210
    assert cfg.visumz_word_wrap is True
    assert cfg.auto_word_wrap is True

    # Corrupt / deeply nested / NaN plugin structs must gracefully fall back without crashing.
    bad_flags = PluginFlags(
        visumz_core_engine=True,
        visumz_message_core=True,
        plugin_params={
            "VisuMZ_0_CoreEngine": {
                "Resolution:struct": "{broken json",
                "Font:struct": json.dumps({"FontSize:num": "NaN"}),
            },
            "VisuMZ_1_MessageCore": {
                "WordWrap:struct": "[" * (MAX_JSON_NESTING_DEPTH + 10) + "1" + "]" * 140,
                "MessageWindow:struct": '{"MessageWidth:num": NaN}',
            },
        },
    )
    bad_prof = _make_mz_profile(tmp_path / "bad_cfg", plugins=bad_flags)
    bad_cfg = resolve_layout_config(bad_prof)
    assert bad_cfg.box_width == 816
    assert bad_cfg.font_size == 26
    assert bad_cfg.visumz_word_wrap is False

    # Trap 4a: <center>/<left>/<right> disables hard-wrap without injecting <WordWrap>.
    align_prof = _make_mz_profile(tmp_path / "align_cfg", plugins=PluginFlags())
    centered = (
        "<center>Pengumuman penting untuk seluruh anggota serikat Oakvale mengenai "
        "ekspedisi malam ini di gerbang utara.</center>"
    )
    assert has_visumz_alignment_tag(centered) is True
    parsed_align, uid_align = _make_single_dialogue_parsed(align_prof, centered)
    plan_align = apply_layout(parsed_align, {uid_align: centered}, force_fallback_font=True)
    assert plan_align.translations[uid_align] == centered
    assert "<WordWrap>" not in plan_align.translations[uid_align]
    assert uid_align not in plan_align.paginated_blocks

    # Trap 4b: <Auto>/<Position: ...>/<Next Page> disables auto-pagination cleanly.
    for ctrl_tag in ("<Auto>", "<Position: 100, 200>", "<Next Page>"):
        assert has_visumz_layout_control(ctrl_tag) is True
        five_lines = tuple(f"{ctrl_tag} Baris dialog ke-{i}" for i in range(1, 6))
        joined = "\n".join(five_lines)
        parsed_ctrl, uid_ctrl = _make_single_dialogue_parsed(
            align_prof,
            "Source text",
            lines=("Source text",),
        )
        plan_ctrl = apply_layout(parsed_ctrl, {uid_ctrl: joined}, force_fallback_font=True)
        assert not plan_ctrl.paginated_blocks
        assert any(w.code == "pagination_disabled" for w in plan_ctrl.report.warnings)

    # <line break> splits identically to <br> and survives WordWrap simulation.
    assert _split_by_br_tokens("Alpha<line break>Beta<br>Gamma") == ["Alpha", "Beta", "Gamma"]
    ww_flags = PluginFlags(
        visumz_message_core=True,
        plugin_params={"VisuMZ_1_MessageCore": {"EnableWordWrap:eval": "true"}},
    )
    ww_prof = _make_mz_profile(tmp_path / "ww_lb", plugins=ww_flags)
    lb_text = "Satu<line break>Dua<line break>Tiga<line break>Empat<line break>Lima"
    parsed_lb, uid_lb = _make_single_dialogue_parsed(ww_prof, lb_text)
    plan_lb = apply_layout(parsed_lb, {uid_lb: lb_text}, force_fallback_font=True)
    pages_lb = plan_lb.paginated_blocks["Map001:ev1:p0:cmd0:101"]
    assert len(pages_lb) == 2
    assert "<line break>" in pages_lb[0][0]
    assert "<br>" not in pages_lb[0][0]

    # Style carry across paginated boxes recognizes \HexColor<...>, \ResetColor, and \ResetFont.
    pages_style = paginate_dialogue_lines(
        [
            r"\HexColor<#ff00aa>\fs[36]Baris satu",
            "Baris dua",
            "Baris tiga",
            "Baris empat",
            "Baris lima",
        ],
        max_rows=4,
    )
    assert len(pages_style) == 2
    assert pages_style[1][0].startswith(r"\HexColor<#ff00aa>\fs[36]")

    pages_reset = paginate_dialogue_lines(
        [
            r"\HexColor<#ff00aa>\fs[36]Satu\ResetColor\ResetFont",
            "Dua",
            "Tiga",
            "Empat",
            "Lima",
        ],
        max_rows=4,
    )
    assert len(pages_reset) == 2
    assert pages_reset[1][0] == "Lima"


def test_visumz_wordwrap_messagewindow_key_macros_and_opentype_pixel_font(tmp_path: Path) -> None:
    """Detect WordWrap MessageWindow:eval, TextMacros, and OpenTypePixelFont fontList."""
    ww_flags = PluginFlags(
        visumz_message_core=True,
        plugin_params={
            "VisuMZ_1_MessageCore": {
                "WordWrap:struct": json.dumps(
                    {
                        "EnableWordWrap": "",
                        "MessageWindow:eval": "true",
                        "HelpWindow:eval": "false",
                    }
                )
            }
        },
    )
    ww_prof = _make_mz_profile(tmp_path / "ww_msg_win", plugins=ww_flags)
    ww_cfg = resolve_layout_config(ww_prof)
    assert ww_cfg.visumz_word_wrap is True
    assert ww_cfg.auto_word_wrap is True

    proj = tmp_path / "ot_mz_proj"
    data_dir = proj / "data"
    fonts_dir = proj / "fonts"
    js_dir = proj / "js"
    data_dir.mkdir(parents=True)
    fonts_dir.mkdir(parents=True)
    js_dir.mkdir(parents=True)
    sample_font = (
        Path(__file__).parent / "fixtures" / "sample_mz_game" / "fonts" / "mplus-1m-regular.woff"
    )
    (fonts_dir / "PixelTest.woff").write_bytes(sample_font.read_bytes())
    (data_dir / "System.json").write_text(
        json.dumps(
            {
                "gameTitle": "Synth MZ",
                "locale": "en_US",
                "currencyUnit": "G",
                "advanced": {
                    "screenWidth": 960,
                    "screenHeight": 540,
                    "uiAreaWidth": 960,
                    "uiAreaHeight": 540,
                    "fontSize": 28,
                    "mainFontFilename": "mplus-1m-regular.woff",
                },
            }
        ),
        encoding="utf-8",
    )
    for tbl in ("Actors", "Items", "Skills", "Weapons", "Armors", "Enemies", "Classes", "States"):
        (data_dir / f"{tbl}.json").write_text(json.dumps([None]), encoding="utf-8")
    (data_dir / "MapInfos.json").write_text(json.dumps([None]), encoding="utf-8")

    text_macros = [
        json.dumps(
            {
                "Match:str": "Example Macro",
                "TextStr:str": "Plain prose without control tags",
                "TextJS:func": '"return 1;"',
            }
        ),
        json.dumps({"Match:str": "hl", "TextStr:str": "\\C[14]", "TextJS:func": '""'}),
        json.dumps({"Match:str": "rhl", "TextStr:str": "\\C[0]", "TextJS:func": '""'}),
        json.dumps(
            {
                "Match:str": "announcement",
                "TextStr:str": "<Center><Auto Height>",
                "TextJS:func": '""',
            }
        ),
    ]
    font_list = [
        json.dumps(
            {
                "family": "rmmz-mainfont",
                "file": "PixelTest.woff",
                "snapToPixel": "true",
                "baseSize": "16",
            }
        )
    ]
    plugins_payload = [
        {
            "name": "VisuMZ_1_MessageCore",
            "status": True,
            "parameters": {
                "TextMacros:arraystruct": json.dumps(text_macros),
                "WordWrap:struct": json.dumps({"EnableWordWrap": "", "MessageWindow:eval": "true"}),
            },
        },
        {
            "name": "OpenTypePixelFont",
            "status": True,
            "parameters": {"fontList": json.dumps(font_list)},
        },
    ]
    (js_dir / "plugins.js").write_text(
        f"var $plugins = {json.dumps(plugins_payload)};",
        encoding="utf-8",
    )

    inspected = inspect_project(proj)
    assert inspected.plugins.custom_text_macros == ("hl", "rhl", "announcement")
    assert inspected.font.font_filename == "PixelTest.woff"
    assert inspected.font.font_path == (fonts_dir / "PixelTest.woff").resolve()
    assert inspected.font.base_size == 16

    ot_cfg = resolve_layout_config(inspected)
    assert ot_cfg.visumz_word_wrap is True
    assert ot_cfg.font_size == 32
