"""Regression suite for v0.4.1 Wave 5 core EN + JP blockers."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lokarpg.core.custom_rules import parse_custom_qa_rules_text
from lokarpg.core.layout import (
    TextWidthMeasurer,
    _split_by_br_tokens_with_seps,
    paginate_dialogue_lines,
)
from lokarpg.core.models import (
    DatabaseTerms,
    FontInfo,
    GlossaryTerm,
    LogicScanReport,
    ParsedProject,
    PluginFlags,
    ProjectProfile,
    TextUnit,
)
from lokarpg.core.qa import check_unit_qa, run_qa
from lokarpg.core.shield import (
    normalize_for_translation,
    shield_text,
    strip_ruby_tags,
    unshield_text,
)
from lokarpg.core.validator import validate_batch, validate_translation
from lokarpg.l10n.en_id.postedit import (
    PostEditor,
    _normalize_cross_letter_stutters,
    _preserve_replacement_case,
    recover_hybrid_fantasy_words,
)
from lokarpg.translators.profiler import _parse_profiler_response

_REPO_ROOT = Path(__file__).resolve().parents[1]
_EN_SHORT_PHRASES_PATH = _REPO_ROOT / "src" / "lokarpg" / "data" / "en_id" / "short_phrases_id.json"
_JA_SHORT_PHRASES_PATH = _REPO_ROOT / "src" / "lokarpg" / "data" / "ja_id" / "short_phrases_id.json"


def _make_unit(
    source_text: str,
    *,
    unit_id: str = "u1",
    bucket: str = "DIALOGUE",
    speaker: str = "NARRATOR",
) -> TextUnit:
    return TextUnit(
        unit_id=unit_id,
        file_name="Map001.json",
        bucket=bucket,  # type: ignore[arg-type]
        source_text=source_text,
        speaker=speaker,
        location="Map001.events[1].pages[0].list[0]",
    )


def _make_parsed(
    units: list[TextUnit],
    *,
    terms_by_table: dict[str, tuple[str, ...]] | None = None,
    protected_terms: frozenset[str] = frozenset(),
) -> ParsedProject:
    profile = ProjectProfile(
        project_root=Path("."),
        app_root=Path("."),
        data_dir=Path("."),
        game_title="Wave 5 Test",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(
            terms_by_table=terms_by_table or {},
            protected_terms=protected_terms,
        ),
    )
    return ParsedProject(
        profile=profile,
        logic_scan=LogicScanReport(),
        units=tuple(units),
    )


def test_jp1_restore_name_map_handles_adjacent_jp_and_id_clitics() -> None:
    payload = shield_text(r"\n[1]の剣を装備した", mode="free_html", source_lang="ja")
    assert unshield_text(payload.masked_text, payload) == r"\n[1]の剣を装備した"
    assert unshield_text("Alexnya sangat kuat", payload) == r"\n[1]nya sangat kuat"

    # Preserve existing Latin anti-substring and Indonesian homonym guards.
    assert "Alexander" in unshield_text("Alexander bertemu Alex.", payload)
    maya_payload = shield_text(r"\n[1] and \n[2] meet.", mode="free_html", source_lang="en")
    restored_maya = unshield_text("Maya masuk ke dunia maya.", maya_payload)
    assert "dunia maya" in restored_maya


def test_jp3_compile_terms_regex_masks_cjk_without_spaces_and_keeps_katakana_bound() -> None:
    payload = shield_text(
        "勇者は魔王を倒した。",
        mode="ai",
        protected_terms=("勇者", "魔王"),
        source_lang="ja",
    )
    assert "勇者" not in payload.masked_text
    assert "魔王" not in payload.masked_text
    assert unshield_text(payload.masked_text, payload) == "勇者は魔王を倒した。"

    kata_payload = shield_text(
        "ハイポーションとポーションを使う。",
        mode="ai",
        protected_terms=("ポーション",),
        source_lang="ja",
    )
    assert "ハイ" in kata_payload.masked_text
    assert (
        unshield_text(kata_payload.masked_text, kata_payload)
        == "ハイポーションとポーションを使う。"
    )


def test_jp4_normalize_strips_fullwidth_space_only_before_leading_namebox() -> None:
    with_nb = normalize_for_translation("\u3000\\n<勇者>こんにちは！", source_lang="ja")
    assert with_nb.leading_namebox == "\\n<勇者>"
    assert with_nb.leading_spaces == "\u3000"
    assert with_nb.normalized_body == "こんにちは！"

    plain = normalize_for_translation("\u3000こんにちは世界！\u3000", source_lang="ja")
    assert plain.normalized_body == "\u3000こんにちは世界！\u3000"


def test_en12_jp5_strip_ruby_tags_ignores_escaped_double_backslash() -> None:
    assert strip_ruby_tags(r"\\rb[base,yomi]") == r"\\rb[base,yomi]"
    assert strip_ruby_tags(r"\\r[勇者,ゆうしゃ]") == r"\\r[勇者,ゆうしゃ]"
    assert strip_ruby_tags(r"\rb[剣,つるぎ]") == "剣"
    assert strip_ruby_tags(r"\r[勇者,ゆうしゃ]") == "勇者"


def test_en11_jp6_validator_supports_source_lang_and_ruby_only_auto_detect() -> None:
    unit = _make_unit(r"\r[勇者,ゆうしゃ]はHPが回復した！")
    parsed = _make_parsed([unit])
    report = validate_batch(parsed, {"u1": "Pahlawan memulihkan HP!"}, source_lang="ja")
    assert report.total_passed == 1
    assert report.total_quarantined == 0

    assert validate_translation(r"\rb[剣,つるぎ]", "Pedang", source_lang="auto").valid
    assert not validate_translation(
        r"Shrug ツ \r[foo,bar] ok", "Angkat bahu ツ ok", source_lang="auto"
    ).valid


def test_en7_layout_handles_self_closing_and_spaced_br_tags() -> None:
    parts, seps = _split_by_br_tokens_with_seps("Hello<br/>World")
    assert parts == ["Hello", "World"]
    assert seps == ["<br/>"]

    profile = _make_parsed([]).profile
    measurer = TextWidthMeasurer(profile, force_fallback=True)
    ref = paginate_dialogue_lines(
        ["Line 1<br>Line 2<br>Line 3<br>Line 4<br>Line 5"],
        max_rows=4,
        allow_pagination=True,
        measurer=measurer,
        max_width=500.0,
        word_wrap_mode=True,
    )
    assert len(ref) == 2
    assert ref[1] == ("Line 5",)
    for tag in ("<br/>", "<br />"):
        got = paginate_dialogue_lines(
            [f"Line 1{tag}Line 2{tag}Line 3{tag}Line 4{tag}Line 5"],
            max_rows=4,
            allow_pagination=True,
            measurer=measurer,
            max_width=500.0,
            word_wrap_mode=True,
        )
        assert len(got) == len(ref) == 2
        assert got[0][0].count(tag) == 3
        assert got[1] == ("Line 5",)


def test_en1_en10_custom_rules_rejects_redos_bad_backref_and_bad_types() -> None:
    for bad_pat in (
        r"\w+a\w+a\w+a\w+a\w+a\w+a\w+a\w+!",
        r"a+aa+aa+aa+aa+aa+aa+aa+b",
    ):
        yaml_text = (
            f'replacements:\n  - pattern: "{bad_pat}"\n    replacement: "x"\n    regex: true\n'
        )
        with pytest.raises(ValueError):
            parse_custom_qa_rules_text(yaml_text)

    bad_backref = 'replacements:\n  - pattern: "(foo)"\n    replacement: "\\\\9"\n    regex: true\n'
    with pytest.raises(ValueError):
        parse_custom_qa_rules_text(bad_backref)

    bad_bucket = (
        'replacements:\n  - pattern: "foo"\n    replacement: "bar"\n    buckets: "DIALOGUE"\n'
    )
    with pytest.raises((TypeError, ValueError)):
        parse_custom_qa_rules_text(bad_bucket)

    bad_reg_type = (
        'replacements:\n  - pattern: "foo"\n    replacement: "bar"\n    registers: "santai"\n'
    )
    with pytest.raises((TypeError, ValueError)):
        parse_custom_qa_rules_text(bad_reg_type)

    bad_reg_val = (
        'replacements:\n  - pattern: "foo"\n    replacement: "bar"\n    registers: ["ngasal"]\n'
    )
    with pytest.raises(ValueError):
        parse_custom_qa_rules_text(bad_reg_val)


def test_en2_recover_hybrid_fantasy_words_guards_common_id_words() -> None:
    cases = (
        ("Ini paling kuat.", "This is Baling strong."),
        ("Mereka saling bantu.", "They Saling help."),
        ("Dia keliling kota.", "He Geliling town."),
        ("Dia sering datang.", "He Gering comes."),
        ("Tanah itu kering.", "The ground Bering dry."),
        ("Banding ini adil.", "This Ganding is fair."),
        ("Lihat dinding itu.", "Look at that Binding."),
        ("Cari sumber air.", "Find the Bumber of water."),
        ("Atur klaster ini.", "Set up this Blaster."),
        ("Ada gangster di sana.", "There is a Bangster there."),
        ("Anak itu pinter.", "That kid is Binter."),
        ("Pakai voucher ini.", "Use this Boucher."),
        ("Kepalaku pening.", "My head is Bening."),
        ("Dia sedang pening.", "He is Gening."),
    )
    for dst, src in cases:
        assert recover_hybrid_fantasy_words(dst, src) == dst

    assert (
        recover_hybrid_fantasy_words("Pergi ke bintangwell.", "Go to Starwell.")
        == "Pergi ke Starwell."
    )
    assert (
        recover_hybrid_fantasy_words("Bawa bulanblade itu.", "Bring that Moonblade.")
        == "Bawa Moonblade itu."
    )


def test_en9_preserve_replacement_case_handles_empty_replacement() -> None:
    assert _preserve_replacement_case("Hello", "") == ""
    assert _preserve_replacement_case("hello", "") == ""


def test_en16_jp11_short_phrases_en_and_ja_contracts() -> None:
    en_raw = _EN_SHORT_PHRASES_PATH.read_text(encoding="utf-8")
    en_data = json.loads(en_raw)
    battle = en_data["by_bucket"]["BATTLE_LOG"]
    for key in ("Guard", "Miss", "Run"):
        unit = _make_unit(key, bucket="BATTLE_LOG")
        issues = check_unit_qa(unit, battle[key], force_no_lingua=True)
        assert "qa_end_punctuation_mismatch" not in {iss.code for iss in issues}

    assert en_raw.lower().count('"lemme go"') == 1

    ja_data = json.loads(_JA_SHORT_PHRASES_PATH.read_text(encoding="utf-8"))
    ui_ja = ja_data["by_bucket"]["UI_MENU"]
    assert ui_ja["装備"] == "Perlengkapan"
    assert ui_ja["ゲーム終了"] == "Akhiri Game"
    assert ui_ja["やめる"] == "Batal"


def test_en17_cross_letter_stutter_preserves_common_letter_compounds() -> None:
    for line in (
        "Ukuran A-cup dan B-cup.",
        "Ruang A-level siap.",
        "Golongan darah O-negative.",
        "Gunakan E-voucher ini.",
        "Dia membuat V-sign.",
        "Ancaman H-bomb itu nyata.",
        "Potongan A-line rapi.",
    ):
        assert _normalize_cross_letter_stutters(line) == line

    assert _normalize_cross_letter_stutters("A-Senang bertemu.") == "S-Senang bertemu."
    assert _normalize_cross_letter_stutters("I-Aku tidak tahu.") == "A-Aku tidak tahu."
    assert _normalize_cross_letter_stutters("W-Kita harus pergi.") == "K-Kita harus pergi."


def test_en18_hendak_to_mau_covers_mem_men_vowels_and_sentence_initial_cap() -> None:
    editor = PostEditor(default_register="santai")
    for src, expected in (
        ("Aku hendak memilih jalan ini.", "Aku mau memilih jalan ini."),
        ("Dia hendak memakan roti.", "Dia mau memakan roti."),
        ("Adik hendak menangis keras.", "Adik mau menangis keras."),
        ("Kami hendak menunggu di sini.", "Kami mau menunggu di sini."),
        ("Saya hendak menulis surat.", "Aku mau menulis surat."),
        ("Hendak pergi ke mana?", "Mau pergi ke mana?"),
    ):
        assert editor.postedit(src, bucket="DIALOGUE", speaker="Hero") == expected

    assert (
        editor.postedit("Itu hendak Aldric dan hendak pedang.", bucket="DIALOGUE", speaker="Hero")
        == "Itu hendak Aldric dan hendak pedang."
    )


def test_en8_qa_untranslated_exact_runs_before_loanword_stripping() -> None:
    for line in ("Save the game!", "Load the game!", "Open the item menu!"):
        unit = _make_unit(line)
        issues = check_unit_qa(unit, line, force_no_lingua=True)
        assert "qa_untranslated_exact" in {iss.code for iss in issues}

    save_unit = _make_unit("Save", bucket="UI_MENU")
    save_issues = check_unit_qa(save_unit, "Save", force_no_lingua=True)
    assert "qa_untranslated_exact" not in {iss.code for iss in save_issues}


def test_en5_jp2_profiler_keeps_translate_overrides_and_skips_ja_non_actor_autokeep() -> None:
    en_parsed = _make_parsed(
        [],
        terms_by_table={"Actors": ("Aldric",), "Items": ("Potion", "Apple", "Key")},
        protected_terms=frozenset({"Aldric", "Potion", "Apple", "Key"}),
    )
    en_raw = json.dumps(
        {
            "genre_and_tone": "Fantasy RPG",
            "glossary": {
                "Potion": {"target": "Ramuan", "mode": "translate", "category": "Items"},
                "Apple": {"target": "Apel", "mode": "translate", "category": "Items"},
                "Key": {"target": "Kunci", "mode": "translate", "category": "Items"},
            },
        }
    )
    en_profile = _parse_profiler_response(en_raw, en_parsed, source_lang="en")
    assert en_profile.glossary["Potion"].mode == "translate"
    assert en_profile.glossary["Apple"].mode == "translate"
    assert en_profile.glossary["Key"].mode == "translate"

    ja_parsed = _make_parsed(
        [],
        terms_by_table={
            "Actors": ("クロノ", "蒼井海斗"),
            "Items": ("ポーション",),
            "MapInfos": ("村",),
        },
        protected_terms=frozenset({"クロノ", "蒼井海斗", "ポーション", "村"}),
    )
    ja_raw = json.dumps({"genre_and_tone": "JRPG"})
    ja_profile = _parse_profiler_response(ja_raw, ja_parsed, source_lang="ja")
    assert ja_profile.glossary["クロノ"].mode == "translate"
    assert ja_profile.glossary["クロノ"].target == "Kurono"
    assert ja_profile.glossary["クロノ"].confidence == "high"
    assert ja_profile.glossary["クロノ"].category == "Actors"
    assert ja_profile.glossary["蒼井海斗"].mode == "keep"
    assert ja_profile.glossary["蒼井海斗"].target == "蒼井海斗"
    assert ja_profile.glossary["蒼井海斗"].confidence == "low"
    assert ja_profile.glossary["蒼井海斗"].category == "Actors"
    assert "ポーション" not in ja_profile.glossary
    assert "村" not in ja_profile.glossary


def test_en5_jp2_qa_script_leak_not_blinded_by_non_actor_db_terms() -> None:
    u1 = _make_unit("ポーションを見つけた！", unit_id="u1")
    u2 = _make_unit("ここに村がある！", unit_id="u2")
    u3 = _make_unit("クロノは元気だ。", unit_id="u3")
    parsed = _make_parsed(
        [u1, u2, u3],
        terms_by_table={"Actors": ("クロノ",), "Items": ("ポーション",), "MapInfos": ("村",)},
        protected_terms=frozenset({"クロノ", "ポーション", "村"}),
    )
    report = run_qa(
        parsed,
        {
            "u1": "Menemukan ポーション!",
            "u2": "Ada 村 di sini!",
            "u3": "クロノ baik-baik saja.",
        },
        source_lang="ja",
        force_no_lingua=True,
    )
    assert "qa_script_leak" in report.unit_flags["u1"]
    assert "qa_script_leak" in report.unit_flags["u2"]
    assert "qa_script_leak" not in report.unit_flags.get("u3", ())


def test_jp10_jp12_qa_short_kanji_boundaries_and_punctuation_parity() -> None:
    from lokarpg.core.models import GameStyleProfile

    glossary = {
        "剣": GlossaryTerm(target="Pedang", mode="translate", category="Custom"),
        "回復": GlossaryTerm(target="Pulih", mode="translate", category="Custom"),
        "力": GlossaryTerm(target="Kekuatan", mode="translate", category="Custom"),
    }
    style = GameStyleProfile(genre_and_tone="JRPG", glossary=glossary)
    for src, dst in (
        ("彼は剣士だ。", "Dia seorang pendekar."),
        ("回復薬を飲んだ。", "Minum obat."),
        ("協力してほしい。", "Tolong bekerja sama."),
    ):
        issues = check_unit_qa(
            _make_unit(src),
            dst,
            style_profile=style,
            source_lang="ja",
            force_no_lingua=True,
            only_codes=frozenset({"qa_glossary_mismatch"}),
        )
        assert "qa_glossary_mismatch" not in {iss.code for iss in issues}

    for src, dst in (
        ("本当ですか！？", "Benarkah?!"),
        ("待ってくれ――", "Tunggu aku—"),
    ):
        issues = check_unit_qa(
            _make_unit(src),
            dst,
            source_lang="ja",
            force_no_lingua=True,
            only_codes=frozenset({"qa_end_punctuation_mismatch"}),
        )
        assert "qa_end_punctuation_mismatch" not in {iss.code for iss in issues}


def test_wave5_review_regressions() -> None:
    from lokarpg.core.models import GameStyleProfile
    from lokarpg.core.shield import _compile_terms_regex, _restore_name_map

    # Critical #1: keep-mode faction term must not trigger
    # qa_script_leak/qa_glossary_mismatch Catch-22.
    faction_style = GameStyleProfile(
        genre_and_tone="JRPG",
        glossary={
            "王国騎士団": GlossaryTerm(target="王国騎士団", mode="keep", category="Factions"),
        },
    )
    u_fac = _make_unit("王国騎士団が来た。", unit_id="uf")
    u_db = _make_unit("ポーションを見つけた！", unit_id="ud")
    parsed_no_tables = _make_parsed([u_fac, u_db], protected_terms=frozenset({"ポーション"}))
    rep = run_qa(
        parsed_no_tables,
        {"uf": "王国騎士団 telah tiba.", "ud": "Menemukan ポーション!"},
        style_profile=faction_style,
        source_lang="ja",
        force_no_lingua=True,
    )
    # v0.4.4 contract: non-custom mode="keep" (Factions) triggers qa_script_leak,
    # while user category="custom" stays exempt from both flags.
    assert "qa_script_leak" in rep.unit_flags.get("uf", ())
    assert "qa_glossary_mismatch" not in rep.unit_flags.get("uf", ())
    assert "qa_script_leak" in rep.unit_flags.get("ud", ())

    custom_style = GameStyleProfile(
        genre_and_tone="JRPG",
        glossary={
            "王国騎士団": GlossaryTerm(target="王国騎士団", mode="keep", category="custom"),
        },
    )
    rep_custom = run_qa(
        parsed_no_tables,
        {"uf": "王国騎士団 telah tiba.", "ud": "Menemukan ポーション!"},
        style_profile=custom_style,
        source_lang="ja",
        force_no_lingua=True,
    )
    assert "qa_script_leak" not in rep_custom.unit_flags.get("uf", ())
    assert "qa_glossary_mismatch" not in rep_custom.unit_flags.get("uf", ())

    # Important #2: Latin terms adjacent to JP particles must still match.
    lat_pat = _compile_terms_regex(("Hero", "Alice", "Bob"), False)
    assert lat_pat.findall("Heroの剣") == ["Hero"]
    assert lat_pat.findall("AliceとBob") == ["Alice", "Bob"]
    assert lat_pat.findall("Heroes") == []

    # Important #3: JP ruby + ASCII stat (HP/OK) auto-detects as ja while Shrug+ASCII ruby stays en.
    assert validate_translation(
        r"\r[勇者,ゆうしゃ]はHPが回復した！", "Pahlawan memulihkan HP!", source_lang="auto"
    ).valid
    assert validate_translation(r"\rb[剣,つるぎ] OK", "Pedang OK", source_lang="auto").valid
    assert not validate_translation(
        r"Shrug ツ \r[foo,bar] ok", "Angkat bahu ツ ok", source_lang="auto"
    ).valid

    # Important #4: Maya collision guard stays case-insensitive for Indonesian words like mayaku.
    assert _restore_name_map("Dunia mayaku hancur.", {"Maya": r"\n[1]"}) == "Dunia mayaku hancur."
    assert (
        _restore_name_map("Maya masuk ke dunia maya.", {"Maya": "Alden"})
        == "Alden masuk ke dunia maya."
    )

    # Important #5: qa_forbidden_words validates buckets/registers types.
    with pytest.raises((TypeError, ValueError)):
        parse_custom_qa_rules_text(
            'qa_forbidden_words:\n  - pattern: "foo"\n    buckets: "DIALOGUE"\n'
        )
    with pytest.raises((TypeError, ValueError)):
        parse_custom_qa_rules_text(
            'qa_forbidden_words:\n  - pattern: "foo"\n    registers: "santai"\n'
        )

    # Minor: plural A-lines stays preserved.
    assert _normalize_cross_letter_stutters("Potongan A-lines rapi.") == "Potongan A-lines rapi."
