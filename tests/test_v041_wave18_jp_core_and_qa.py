from __future__ import annotations

import json
from pathlib import Path

from lokarpg.core.models import (
    CommandLocation,
    DatabaseTerms,
    FontInfo,
    PluginFlags,
    ProjectProfile,
    TextUnit,
)
from lokarpg.core.qa import (
    _detect_script_leak,
    _extract_end_punctuation_from_tokens,
    check_unit_qa,
    is_strict_en_passthrough,
)
from lokarpg.core.shield import (
    _BARE_DOMAIN_RE,
    _LEADING_ORNAMENTS_RE,
    strip_trailing_ornaments,
    tokenize_mv_escapes,
)
from lokarpg.engines.rm_json.inspector import inspect_project
from lokarpg.engines.rm_json.parser import (
    _extract_command_list,
    _is_extractable_jp_label,
    extract_project,
    inject_project,
)


def _make_unit(source_text: str, unit_id: str = "u1") -> TextUnit:
    return TextUnit(
        unit_id=unit_id,
        file_name="Map001.json",
        bucket="DIALOGUE",
        source_text=source_text,
        location="events[1].pages[0].list[0]",
    )


def _make_mz_profile(
    *,
    actor_names_by_id: dict[int, str],
    protected_terms: list[str],
) -> ProjectProfile:
    return ProjectProfile(
        engine="mz",
        project_root=Path("."),
        app_root=Path("."),
        data_dir=Path("."),
        game_title="Wave 18 Test",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(
            actor_names_by_id=actor_names_by_id,
            protected_terms=protected_terms,
        ),
    )


def test_tokenize_gold_escape_before_jp_vs_latin() -> None:
    upper_tokens = tokenize_mv_escapes("一泊100\\Gになります。")
    assert any(t.kind == "ESCAPE_CORE" and t.raw == "\\G" for t in upper_tokens)

    lower_tokens = tokenize_mv_escapes("100\\gです。")
    assert any(t.kind == "ESCAPE_CORE" and t.raw == "\\g" for t in lower_tokens)

    latin_tokens = tokenize_mv_escapes("\\Goyang")
    assert all(t.kind == "TEXT" for t in latin_tokens)


def test_ornaments_regex_matches_katakana_middle_dots() -> None:
    lead_three = _LEADING_ORNAMENTS_RE.match("・・・そうか")
    assert lead_three is not None
    assert lead_three.group(1) == "・・・"

    lead_six = _LEADING_ORNAMENTS_RE.match("・・・・・・ まあいい")
    assert lead_six is not None
    assert lead_six.group(1) == "・・・・・・ "

    assert strip_trailing_ornaments("そうか・・・") == "そうか"
    assert strip_trailing_ornaments("まあいい ・・・・・・") == "まあいい"


def test_bare_domain_regex_matches_site_tld() -> None:
    match = _BARE_DOMAIN_RE.search("sozaino.site/archives/18311")
    assert match is not None
    assert match.group(0) == "sozaino.site/archives/18311"


def test_qa_end_punctuation_bare_to_period_jp_only() -> None:
    jp_unit = _make_unit("はい、大丈夫です")
    jp_issues = check_unit_qa(
        jp_unit,
        "Ya, aman kok.",
        source_lang="ja",
        force_no_lingua=True,
        only_codes=frozenset({"qa_end_punctuation_mismatch"}),
    )
    assert jp_issues == []

    en_unit = _make_unit("Yes, totally fine")
    en_issues = check_unit_qa(
        en_unit,
        "Ya, aman kok.",
        source_lang="en",
        force_no_lingua=True,
        only_codes=frozenset({"qa_end_punctuation_mismatch"}),
    )
    assert "qa_end_punctuation_mismatch" in {iss.code for iss in en_issues}


def test_qa_end_punctuation_strips_jp_and_ascii_parens() -> None:
    jp_tokens = tokenize_mv_escapes("（そうかな。）")
    assert _extract_end_punctuation_from_tokens(jp_tokens, normalize_jp=True) == "."

    id_tokens = tokenize_mv_escapes("(Begitu ya.)")
    assert _extract_end_punctuation_from_tokens(id_tokens, normalize_jp=True) == "."

    jp_unit = _make_unit("（そうかな。）")
    issues = check_unit_qa(
        jp_unit,
        "(Begitu ya).",
        source_lang="ja",
        force_no_lingua=True,
        only_codes=frozenset({"qa_end_punctuation_mismatch"}),
    )
    assert issues == []


def test_strict_en_passthrough_exempts_explicit_url_strings() -> None:
    url = "https://sozaino.site/archives/18311"
    assert is_strict_en_passthrough(url, url) is False
    sentence = f"Please visit our website at {url}"
    assert is_strict_en_passthrough(sentence, sentence) is True


def test_detect_script_leak_ja_reports_foreign_coexistence() -> None:
    src = "ヴァイスです。以後お見知りおきを"
    dst = "ヴァイス입니다.以後お見知りおきを"

    detail = _detect_script_leak(src, dst, source_lang="ja")
    assert detail is not None
    assert "Japanese script leak" in detail
    assert "Hangul" in detail
    assert "입니다" in detail

    unit = _make_unit(src)
    qa_no_dnt = check_unit_qa(
        unit,
        dst,
        source_lang="ja",
        force_no_lingua=True,
        only_codes=frozenset({"qa_script_leak"}),
    )
    assert len(qa_no_dnt) == 1
    assert "Japanese script leak" in qa_no_dnt[0].detail
    assert "Hangul" in qa_no_dnt[0].detail

    qa_with_dnt = check_unit_qa(
        unit,
        dst,
        source_lang="ja",
        protected_terms=("ヴァイス",),
        force_no_lingua=True,
        only_codes=frozenset({"qa_script_leak"}),
    )
    assert len(qa_with_dnt) == 1
    assert "Japanese script leak" in qa_with_dnt[0].detail
    assert "Hangul" in qa_with_dnt[0].detail

    cyr_detail = _detect_script_leak("こんにちは", "こんにちはпривет", source_lang="ja")
    assert cyr_detail is not None
    assert "Japanese script leak" in cyr_detail
    assert "Cyrillic" in cyr_detail

    assert _detect_script_leak("テスト", "Tes・・・♪♥", source_lang="ja") is None


def test_parser_mz_speaker_namebox_ja_skips_only_actors() -> None:
    profile = _make_mz_profile(
        actor_names_by_id={1: "クロノ"},
        protected_terms=["クロノ", "ギャング"],
    )
    loc = CommandLocation(
        file_name="Map001.json", container_kind="map_event", event_id=1, page_index=0
    )
    cmd_list = [
        {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, "クロノ"]},
        {"code": 401, "indent": 0, "parameters": ["やあ。"]},
        {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, "ギャング"]},
        {"code": 401, "indent": 0, "parameters": ["おい。"]},
        {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, r"\N[1]"]},
        {"code": 401, "indent": 0, "parameters": ["ふむ。"]},
        {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, r"\C[1]クロノ\C[0]"]},
        {"code": 401, "indent": 0, "parameters": ["行くぞ。"]},
        {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, r"<NameColor:2>\N[1]"]},
        {"code": 401, "indent": 0, "parameters": ["待て。"]},
    ]

    units_ja: list[TextUnit] = []
    blocks_ja: list = []
    _extract_command_list(
        cmd_list,
        loc,
        "events[1].pages[0]",
        profile,
        frozenset(),
        units_ja,
        blocks_ja,
        [],
        [],
        source_lang="ja",
    )
    assert blocks_ja[0].speaker_name_unit_id is not None
    assert any(u.source_text == "クロノ" for u in units_ja)
    assert blocks_ja[1].speaker_name_unit_id is not None
    assert any(u.source_text == "ギャング" for u in units_ja)
    assert blocks_ja[2].speaker_name_unit_id is None
    assert blocks_ja[3].speaker_name_unit_id is not None
    assert any(u.source_text == r"\C[1]クロノ\C[0]" for u in units_ja)
    assert blocks_ja[4].speaker_name_unit_id is None

    units_en: list[TextUnit] = []
    blocks_en: list = []
    en_profile = _make_mz_profile(
        actor_names_by_id={1: "Chrono"},
        protected_terms=["Chrono", "Gangster"],
    )
    en_cmds = [
        {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, "Chrono"]},
        {"code": 401, "indent": 0, "parameters": ["Hi."]},
        {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, "Gangster"]},
        {"code": 401, "indent": 0, "parameters": ["Hey."]},
    ]
    _extract_command_list(
        en_cmds,
        loc,
        "events[1].pages[0]",
        en_profile,
        frozenset(),
        units_en,
        blocks_en,
        [],
        [],
        source_lang="en",
    )
    assert blocks_en[0].speaker_name_unit_id is None
    assert blocks_en[1].speaker_name_unit_id is None


def test_parser_mz_speaker_namebox_auto_jp_skips_only_actors() -> None:
    profile = _make_mz_profile(
        actor_names_by_id={1: "クロノ"},
        protected_terms=["クロノ", "ギャング"],
    )
    loc = CommandLocation(
        file_name="Map001.json", container_kind="map_event", event_id=1, page_index=0
    )
    cmd_list = [
        {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, "クロノ"]},
        {"code": 401, "indent": 0, "parameters": ["やあ。"]},
        {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, "ギャング"]},
        {"code": 401, "indent": 0, "parameters": ["おい。"]},
        {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, r"\N[1]"]},
        {"code": 401, "indent": 0, "parameters": ["ふむ。"]},
        {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, r"\C[1]クロノ\C[0]"]},
        {"code": 401, "indent": 0, "parameters": ["行くぞ。"]},
    ]

    units_auto_jp: list[TextUnit] = []
    blocks_auto_jp: list = []
    _extract_command_list(
        cmd_list,
        loc,
        "events[1].pages[0]",
        profile,
        frozenset(),
        units_auto_jp,
        blocks_auto_jp,
        [],
        [],
        source_lang="auto",
    )
    assert blocks_auto_jp[0].speaker_name_unit_id is not None
    assert any(u.source_text == "クロノ" for u in units_auto_jp)
    assert blocks_auto_jp[1].speaker_name_unit_id is not None
    assert any(u.source_text == "ギャング" for u in units_auto_jp)
    assert blocks_auto_jp[2].speaker_name_unit_id is None
    assert blocks_auto_jp[3].speaker_name_unit_id is not None
    assert any(u.source_text == r"\C[1]クロノ\C[0]" for u in units_auto_jp)

    units_auto_en: list[TextUnit] = []
    blocks_auto_en: list = []
    en_profile = _make_mz_profile(
        actor_names_by_id={1: "Chrono"},
        protected_terms=["Chrono", "Gangster"],
    )
    en_cmds = [
        {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, "Chrono"]},
        {"code": 401, "indent": 0, "parameters": ["Hi."]},
        {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, "Gangster"]},
        {"code": 401, "indent": 0, "parameters": ["Hey."]},
    ]
    _extract_command_list(
        en_cmds,
        loc,
        "events[1].pages[0]",
        en_profile,
        frozenset(),
        units_auto_en,
        blocks_auto_en,
        [],
        [],
        source_lang="auto",
    )
    assert blocks_auto_en[0].speaker_name_unit_id is None
    assert blocks_auto_en[1].speaker_name_unit_id is None


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _make_wave19_mz_project(root: Path, actors: list[object]) -> Path:
    data_dir = root / "data"
    _write_json(
        data_dir / "System.json",
        {
            "gameTitle": "Wave 19 MZ",
            "versionId": 1,
            "terms": {"commands": ["戦う"], "messages": {}},
        },
    )
    _write_json(data_dir / "Actors.json", actors)
    _write_json(data_dir / "Classes.json", [None])
    _write_json(data_dir / "Skills.json", [None])
    _write_json(data_dir / "States.json", [None])
    _write_json(data_dir / "Items.json", [None])
    _write_json(data_dir / "Weapons.json", [None])
    _write_json(data_dir / "Armors.json", [None])
    _write_json(data_dir / "Enemies.json", [None])
    _write_json(
        data_dir / "MapInfos.json",
        [None, {"id": 1, "name": "村", "parentId": 0, "order": 1}],
    )
    _write_json(
        data_dir / "Map001.json",
        {
            "displayName": "村",
            "events": [
                None,
                {
                    "id": 1,
                    "name": "EV001",
                    "pages": [
                        {
                            "conditions": {},
                            "list": [
                                {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, "デルカ"]},
                                {"code": 401, "indent": 0, "parameters": ["やあ。"]},
                                {"code": 320, "indent": 0, "parameters": [1, "デルカ"]},
                                {"code": 324, "indent": 0, "parameters": [1, r"\C[1]勇者\C[0]"]},
                                {"code": 320, "indent": 0, "parameters": [1, r"\N[1]"]},
                                {"code": 324, "indent": 0, "parameters": [1, "   "]},
                                {"code": 320, "indent": 0, "parameters": [1, "Hero"]},
                                {"code": 0, "indent": 0, "parameters": []},
                            ],
                        }
                    ],
                },
            ],
        },
    )
    _write_json(
        data_dir / "CommonEvents.json",
        [
            None,
            {
                "id": 1,
                "name": "CE1",
                "list": [
                    {"code": 320, "indent": 0, "parameters": [2, "ヴァイス"]},
                    {"code": 324, "indent": 0, "parameters": [2, "白狼"]},
                    {"code": 0, "indent": 0, "parameters": []},
                ],
            },
        ],
    )
    _write_json(
        data_dir / "Troops.json",
        [
            None,
            {
                "id": 1,
                "name": "TR1",
                "pages": [
                    {
                        "conditions": {},
                        "list": [
                            {"code": 320, "indent": 0, "parameters": [1, "カルド"]},
                            {"code": 0, "indent": 0, "parameters": []},
                        ],
                    }
                ],
            },
        ],
    )
    return root


def test_parser_actors_json_jp_extract_and_roundtrip_inject(tmp_path: Path) -> None:
    actors: list[object] = [
        None,
        {"id": 1, "name": "デルカ", "nickname": "蒼き刃"},
        {"id": 2, "name": r"\N[1]", "nickname": ""},
        {"id": 3, "name": r"\C[2]マイリ\C[0]", "nickname": "Chrono"},
    ]
    game_dir = _make_wave19_mz_project(tmp_path / "game", actors)
    profile = inspect_project(game_dir)

    parsed_en = extract_project(profile, source_lang="en")
    assert [u.source_text for u in parsed_en.units if u.file_name == "Actors.json"] == [
        "デルカ",
        "蒼き刃",
        r"\N[1]",
        r"\C[2]マイリ\C[0]",
        "Chrono",
    ]

    parsed_auto = extract_project(profile, source_lang="auto")
    auto_actor_texts = [u.source_text for u in parsed_auto.units if u.file_name == "Actors.json"]
    assert auto_actor_texts == ["デルカ", "蒼き刃", r"\C[2]マイリ\C[0]", r"\N[1]", "Chrono"]

    parsed_ja = extract_project(profile, source_lang="ja")
    actor_units = [u for u in parsed_ja.units if u.file_name == "Actors.json"]
    assert [u.source_text for u in actor_units] == [
        "デルカ",
        "蒼き刃",
        r"\C[2]マイリ\C[0]",
        "Chrono",
        r"\N[1]",
    ]
    assert all(u.bucket == "UI_MENU" for u in actor_units)

    by_text = {u.source_text: u.unit_id for u in actor_units}
    out_data_dir = tmp_path / "out_data"
    out_data_dir.mkdir()
    inject_project(
        parsed_ja,
        {
            by_text["デルカ"]: "Deruka",
            by_text["蒼き刃"]: "Bilah Biru",
            by_text[r"\C[2]マイリ\C[0]"]: "Mairi",
        },
        output_data_dir=out_data_dir,
        translate_system=False,
        source_lang="ja",
    )
    patched = json.loads((out_data_dir / "Actors.json").read_text(encoding="utf-8"))
    assert len(patched) == len(actors)
    assert patched[0] is None
    assert patched[1]["id"] == 1
    # Actor 1 name is locked by cross_ref_lock:320 (Troops.json code 320 references actor 1).
    assert patched[1]["name"] == "デルカ"
    assert patched[1]["nickname"] == "Bilah Biru"
    assert patched[2] == {"id": 2, "name": r"\N[1]", "nickname": ""}
    # Dropped \C[2]/\C[0] macro must fail validation and keep original text intact.
    assert patched[3]["name"] == r"\C[2]マイリ\C[0]"

    inject_project(
        parsed_ja,
        {by_text[r"\C[2]マイリ\C[0]"]: r"\C[2]Mairi\C[0]"},
        output_data_dir=out_data_dir,
        translate_system=False,
        source_lang="ja",
    )
    patched_macro = json.loads((out_data_dir / "Actors.json").read_text(encoding="utf-8"))
    assert patched_macro[3]["name"] == r"\C[2]Mairi\C[0]"


def test_parser_event_320_324_jp_extract_and_roundtrip_inject(tmp_path: Path) -> None:
    game_dir = _make_wave19_mz_project(
        tmp_path / "game_320",
        [None, {"id": 1, "name": "デルカ", "nickname": ""}],
    )
    profile = inspect_project(game_dir)

    parsed_en = extract_project(profile, source_lang="en")
    assert not any(u.unit_id.endswith((":320", ":324")) for u in parsed_en.units)

    parsed_auto = extract_project(profile, source_lang="auto")
    auto_320_324 = [
        u.source_text for u in parsed_auto.units if u.unit_id.endswith((":320", ":324"))
    ]
    assert auto_320_324 == ["デルカ", r"\C[1]勇者\C[0]", "ヴァイス", "白狼", "カルド"]

    parsed_ja = extract_project(profile, source_lang="ja")
    change_units = [u for u in parsed_ja.units if u.unit_id.endswith((":320", ":324"))]
    assert [u.source_text for u in change_units] == [
        "デルカ",
        r"\C[1]勇者\C[0]",
        "Hero",
        "ヴァイス",
        "白狼",
        "カルド",
    ]
    assert all(u.bucket == "UI_MENU" for u in change_units)

    by_loc = {(u.file_name, u.source_text): u.unit_id for u in change_units}
    dlg_unit = next(u for u in parsed_ja.units if u.source_text == "やあ。")
    out_data_dir = tmp_path / "out_320"
    out_data_dir.mkdir()
    inject_project(
        parsed_ja,
        {
            dlg_unit.unit_id: (
                "Halo.\nApa kabar?\nSudah lama tidak bertemu.\nAyo berangkat.\nHalaman dua."
            ),
            by_loc[("Map001.json", "デルカ")]: "Deruka",
            by_loc[("Map001.json", r"\C[1]勇者\C[0]")]: r"\C[1]Pahlawan\C[0]",
            by_loc[("CommonEvents.json", "ヴァイス")]: "Vaisu",
            by_loc[("CommonEvents.json", "白狼")]: "Serigala Putih",
            by_loc[("Troops.json", "カルド")]: "Karudo",
        },
        output_data_dir=out_data_dir,
        translate_system=False,
        source_lang="ja",
    )

    map_patched = json.loads((out_data_dir / "Map001.json").read_text(encoding="utf-8"))
    map_cmds = map_patched["events"][1]["pages"][0]["list"]
    assert any(c["code"] == 320 and c["parameters"] == [1, "Deruka"] for c in map_cmds)
    assert any(c["code"] == 324 and c["parameters"] == [1, r"\C[1]Pahlawan\C[0]"] for c in map_cmds)
    assert any(c["code"] == 320 and c["parameters"] == [1, r"\N[1]"] for c in map_cmds)
    assert any(c["code"] == 324 and c["parameters"] == [1, "   "] for c in map_cmds)

    ce_patched = json.loads((out_data_dir / "CommonEvents.json").read_text(encoding="utf-8"))
    ce_cmds = ce_patched[1]["list"]
    assert ce_cmds[0]["parameters"] == [2, "Vaisu"]
    assert ce_cmds[1]["parameters"] == [2, "Serigala Putih"]

    tr_patched = json.loads((out_data_dir / "Troops.json").read_text(encoding="utf-8"))
    tr_cmds = tr_patched[1]["pages"][0]["list"]
    assert tr_cmds[0]["parameters"] == [1, "Karudo"]


def test_w21_jp_label_rejects_uppercase_digit_code_labels() -> None:
    for code_label in ("END２", "STAGE１", "HP９９", "MAP_01", "BOSS1"):
        ok, plain = _is_extractable_jp_label(code_label, "ja")
        assert ok is False, code_label
        assert plain == ""

    for allowed in ("Hero", "Chrono", "END", "STAGE 1", "レベル１", "デルカ"):
        ok, plain = _is_extractable_jp_label(allowed, "ja")
        assert ok is True, allowed
        assert plain == allowed


def test_w3b_speaker_ruby_ellipsis_csv_script_and_js_quote_guards() -> None:
    from lokarpg.core.script_detect import detect_project_source_lang
    from lokarpg.core.shield import is_jp_ellipsis_only_unit, resolve_skipped_unit_text
    from lokarpg.engines.rm_json.external_l10n import _should_insert_csv_page_pauses
    from lokarpg.engines.rm_json.logic_scanner import extract_js_string_literals
    from lokarpg.engines.rm_json.parser import _canonicalize_mz_speaker_name

    # 1. MZ speaker ruby stripping (MPP + fullwidth backslash).
    assert _canonicalize_mz_speaker_name("{勇者|ゆうしゃ}", {}) == "勇者"
    assert _canonicalize_mz_speaker_name("＼r[勇者,ゆうしゃ]", {}) == "勇者"

    # 2. Ellipsis-only predicate checked before job_entry_text; EN->ID stays untouched.
    assert is_jp_ellipsis_only_unit("・・・・・・", source_lang="ja") is True
    assert is_jp_ellipsis_only_unit("   ", source_lang="ja") is False
    assert is_jp_ellipsis_only_unit("・・・・・・", source_lang="en") is False
    assert (
        resolve_skipped_unit_text("・・・・・・", source_lang="ja", job_entry_text="stale") == "..."
    )
    assert (
        resolve_skipped_unit_text("・・・・・・！", source_lang="ja", job_entry_text="...!")
        == "...!"
    )
    assert (
        resolve_skipped_unit_text("・・・・・・", source_lang="en", job_entry_text="...")
        == "・・・・・・"
    )

    # 3. Hendrix CSV pause guard skips short EN labels, does not apply split<=3 heuristic to JP.
    assert _should_insert_csv_page_pauses("Save Complete!", "Save Complete!", source_lang="en") is (
        False
    )
    assert _should_insert_csv_page_pauses("これはテストです。", "Ini tes.", source_lang="ja") is (
        True
    )

    # 4. Shift-JIS/CP932-encodable kanji do not trigger false ZH classification.
    ja_lang, _ = detect_project_source_lang(["攻撃", "防御", "装備", "什器", "回復"])
    assert ja_lang == "ja"
    zh_lang, _ = detect_project_source_lang(["你好世界", "欢迎来到这个游戏", "开始游戏"])
    assert zh_lang == "zh"

    # 5. Minified JS keyword+single-quote extracted; contractions & 'do' remain prose.
    assert extract_js_string_literals("return'Sword'; case'Boss': typeof'x';") == [
        "Sword",
        "Boss",
        "x",
    ]
    assert extract_js_string_literals("don't it's Player's Jum'at Al-Qur'an myreturn'x' do't") == []
