from __future__ import annotations

from pathlib import Path

from lokarpg.core.models import (
    DatabaseTerms,
    FontInfo,
    GameStyleProfile,
    GlossaryTerm,
    LogicScanReport,
    ParsedProject,
    PluginFlags,
    ProjectProfile,
    TextUnit,
)
from lokarpg.core.qa import (
    _JP_LEAK_RE,
    _extract_end_punctuation_from_tokens,
    _extract_prose_numbers,
    _is_compatible_end_punctuation,
    _is_url_only_text,
    _QAContext,
    audit_hapax_legomena,
    check_unit_qa,
    is_strict_en_passthrough,
    is_truncated_translation,
    run_qa,
)
from lokarpg.core.shield import tokenize_mv_escapes


def _make_unit(
    source_text: str,
    unit_id: str = "u1",
    *,
    bucket: str = "DIALOGUE",
    speaker: str = "NARRATOR",
) -> TextUnit:
    return TextUnit(
        unit_id=unit_id,
        file_name="Map001.json",
        bucket=bucket,
        speaker=speaker,
        source_text=source_text,
        location="events[1].pages[0].list[0]",
    )


def _make_parsed(
    units: list[TextUnit],
    *,
    terms_by_table: dict[str, tuple[str, ...]] | None = None,
    protected_terms: frozenset[str] = frozenset(),
) -> ParsedProject:
    profile = ProjectProfile(
        engine="mz",
        project_root=Path("."),
        app_root=Path("."),
        data_dir=Path("."),
        game_title="Wave 19 JP QA Test",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(
            terms_by_table=terms_by_table or {},
            protected_terms=protected_terms,
        ),
    )
    return ParsedProject(profile=profile, logic_scan=LogicScanReport(), units=tuple(units))


def test_is_url_only_text_plain_and_markdown() -> None:
    plain_url = "https://sozaino.site/archives/18311"
    md_url = f"[{plain_url}]({plain_url})"

    assert _is_url_only_text(plain_url) is True
    assert _is_url_only_text("www.sozaino.site/archives/18311.") is True
    assert _is_url_only_text(f"({plain_url})") is True
    assert _is_url_only_text(md_url) is True

    assert _is_url_only_text("") is False
    assert _is_url_only_text("   ") is False
    assert _is_url_only_text("...") is False
    assert _is_url_only_text(f"[Click here]({plain_url})") is False
    assert _is_url_only_text(f"Please visit our website at {plain_url}") is False
    assert _is_url_only_text("This is a regular English sentence.") is False


def test_url_only_exempt_from_strict_passthrough_and_check_unit_qa() -> None:
    plain_url = "https://sozaino.site/archives/18311"
    md_url = f"[{plain_url}]({plain_url})"
    prose = f"Please visit our website at {plain_url}"
    en_plain = "You should really leave this room now."
    only_exact = frozenset({"qa_untranslated_exact"})

    for sample in (plain_url, md_url):
        assert is_strict_en_passthrough(sample, sample) is False
        for lang in ("ja", "en"):
            issues = check_unit_qa(
                _make_unit(sample),
                sample,
                source_lang=lang,
                force_no_lingua=True,
                only_codes=only_exact,
            )
            assert issues == [], (lang, sample, issues)

    for sample in (prose, en_plain):
        assert is_strict_en_passthrough(sample, sample) is True
        for lang in ("ja", "en"):
            issues = check_unit_qa(
                _make_unit(sample),
                sample,
                source_lang=lang,
                force_no_lingua=True,
                only_codes=only_exact,
            )
            assert "qa_untranslated_exact" in {iss.code for iss in issues}, (lang, sample)


def test_jp_end_punctuation_allows_bare_to_question_only_for_ja() -> None:
    assert _is_compatible_end_punctuation("bare", "?", source_lang="ja") is True
    assert _is_compatible_end_punctuation("bare", "?", source_lang="en") is False
    only_end = frozenset({"qa_end_punctuation_mismatch"})

    for src, dst in (
        ("大人数で...出来ないのか", "Memangnya tidak bisa dengan banyak orang?"),
        ("それでそいつどこにいるんだよ", "Jadi di mana dia berada?"),
    ):
        issues = check_unit_qa(
            _make_unit(src),
            dst,
            source_lang="ja",
            force_no_lingua=True,
            only_codes=only_end,
        )
        assert issues == [], (src, dst, issues)

    en_issues = check_unit_qa(
        _make_unit("Where did he even go"),
        "Jadi di mana dia berada?",
        source_lang="en",
        force_no_lingua=True,
        only_codes=only_end,
    )
    assert "qa_end_punctuation_mismatch" in {iss.code for iss in en_issues}


def test_jp_end_punctuation_collapses_four_plus_dots_only_for_ja() -> None:
    dst_tokens = tokenize_mv_escapes("...baik-baik saja......』")
    assert _extract_end_punctuation_from_tokens(dst_tokens, normalize_jp=True) == "..."
    assert (
        _extract_end_punctuation_from_tokens(
            tokenize_mv_escapes("Wait......"),
            normalize_jp=False,
        )
        == "......"
    )
    assert (
        _extract_end_punctuation_from_tokens(
            tokenize_mv_escapes("待って…..."),
            normalize_jp=True,
        )
        == "..."
    )

    only_end = frozenset({"qa_end_punctuation_mismatch"})
    jp_issues = check_unit_qa(
        _make_unit("...でしょうか・・・・・・』"),
        "...baik-baik saja......』",
        source_lang="ja",
        force_no_lingua=True,
        only_codes=only_end,
    )
    assert jp_issues == []

    en_issues = check_unit_qa(
        _make_unit("Wait..."),
        "Tunggu......",
        source_lang="en",
        force_no_lingua=True,
        only_codes=only_end,
    )
    assert "qa_end_punctuation_mismatch" in {iss.code for iss in en_issues}


def test_script_leak_exempt_excludes_romanized_actors_only() -> None:
    style = GameStyleProfile(
        genre_and_tone="JRPG",
        glossary={
            "デルカ": GlossaryTerm(target="Deruka", mode="translate", category="Actors"),
            "蒼井海斗": GlossaryTerm(target="蒼井海斗", mode="keep", category="Actors"),
            "ミライ": GlossaryTerm(target="", mode="translate", category="Actors"),
            "ノア": GlossaryTerm(target="ノア", mode="translate", category="Actors"),
            "王国騎士団": GlossaryTerm(target="王国騎士団", mode="keep", category="Factions"),
        },
    )
    units = [
        _make_unit("デルカが来た。", unit_id="u_delka"),
        _make_unit("蒼井海斗が来た。", unit_id="u_aoi"),
        _make_unit("リリスが来た。", unit_id="u_lilith"),
        _make_unit("ミライが来た。", unit_id="u_mirai"),
        _make_unit("ノアが来た。", unit_id="u_noa"),
        _make_unit("王国騎士団が来た。", unit_id="u_faction"),
        _make_unit("ポーションを見つけた。", unit_id="u_item"),
    ]
    parsed = _make_parsed(
        units,
        terms_by_table={
            "Actors": ("デルカ", "蒼井海斗", "リリス", "ミライ", "ノア"),
            "Items": ("ポーション",),
        },
        protected_terms=frozenset({"デルカ", "蒼井海斗", "リリス", "ミライ", "ノア", "ポーション"}),
    )
    report = run_qa(
        parsed,
        {
            "u_delka": "デルカ telah tiba.",
            "u_aoi": "蒼井海斗 telah tiba.",
            "u_lilith": "リリス telah tiba.",
            "u_mirai": "ミライ telah tiba.",
            "u_noa": "ノア telah tiba.",
            "u_faction": "王国騎士団 telah tiba.",
            "u_item": "Menemukan ポーション.",
        },
        style_profile=style,
        source_lang="ja",
        force_no_lingua=True,
    )
    assert "qa_script_leak" in report.unit_flags.get("u_delka", ())
    assert "qa_script_leak" in report.unit_flags.get("u_item", ())
    assert "qa_script_leak" not in report.unit_flags.get("u_aoi", ())
    assert "qa_script_leak" not in report.unit_flags.get("u_lilith", ())
    assert "qa_script_leak" not in report.unit_flags.get("u_mirai", ())
    assert "qa_script_leak" not in report.unit_flags.get("u_noa", ())
    # v0.4.4 contract: non-custom mode="keep" (category="Factions") is not script_leak-exempt.
    assert "qa_script_leak" in report.unit_flags.get("u_faction", ())

    # Explicit caller exemptions remain respected even when glossary translates the term.
    ctx = _QAContext(
        (),
        style,
        source_lang="ja",
        script_leak_exempt_terms=("デルカ",),
    )
    explicit_issues = check_unit_qa(
        _make_unit("デルカが来た。", unit_id="u_explicit"),
        "デルカ telah tiba.",
        style_profile=style,
        source_lang="ja",
        force_no_lingua=True,
        only_codes=frozenset({"qa_script_leak"}),
        _qa_context=ctx,
    )
    assert explicit_issues == []
    assert _JP_LEAK_RE.search("\u30fb") is None


def test_script_leak_flags_translated_actor_even_when_unit_speaker_matches() -> None:
    style = GameStyleProfile(
        genre_and_tone="JRPG",
        glossary={
            "デルカ": GlossaryTerm(target="Deruka", mode="translate", category="Actors"),
            "蒼井海斗": GlossaryTerm(target="蒼井海斗", mode="keep", category="Actors"),
            "aルカ": GlossaryTerm(target="Aruka", mode="translate", category="Actors"),
        },
    )
    units = [
        _make_unit("デルカが来た。", unit_id="u_delka_sp", speaker="デルカ"),
        _make_unit("蒼井海斗が来た。", unit_id="u_aoi_sp", speaker="蒼井海斗"),
        _make_unit("リリスが来た。", unit_id="u_lilith_sp", speaker="リリス"),
        _make_unit("Aルカが来た。", unit_id="u_casefold_sp", speaker="Aルカ"),
    ]
    parsed = _make_parsed(
        units,
        terms_by_table={"Actors": ("デルカ", "蒼井海斗", "リリス", "Aルカ")},
        protected_terms=frozenset({"デルカ", "蒼井海斗", "リリス", "Aルカ"}),
    )
    report = run_qa(
        parsed,
        {
            "u_delka_sp": "デルカ telah tiba.",
            "u_aoi_sp": "蒼井海斗 telah tiba.",
            "u_lilith_sp": "リリス telah tiba.",
            "u_casefold_sp": "Aルカ telah tiba.",
        },
        style_profile=style,
        source_lang="ja",
        force_no_lingua=True,
    )
    assert "qa_script_leak" in report.unit_flags.get("u_delka_sp", ())
    assert "qa_script_leak" in report.unit_flags.get("u_casefold_sp", ())
    assert "qa_script_leak" not in report.unit_flags.get("u_aoi_sp", ())
    assert "qa_script_leak" not in report.unit_flags.get("u_lilith_sp", ())

    ctx = _QAContext(
        ("デルカ",),
        style,
        source_lang="ja",
        script_leak_exempt_terms=(),
    )
    direct_issues = check_unit_qa(
        _make_unit("デルカが来た。", unit_id="u_direct_sp", speaker="デルカ"),
        "デルカ telah tiba.",
        style_profile=style,
        source_lang="ja",
        force_no_lingua=True,
        only_codes=frozenset({"qa_script_leak"}),
        _qa_context=ctx,
    )
    assert "qa_script_leak" in {iss.code for iss in direct_issues}


def test_jp_ruby_tags_stripped_in_qa_and_truncation_while_keeping_raw_leaks() -> None:
    ruby_src = r"これは\ruby[伝説,でんせつ]の{剣|けん}だ。本当に長い台詞でありますよ！"
    dst_ok = "Ini pedang legendaris. Benar-benar dialog yang panjang sekali!"
    issues = check_unit_qa(
        _make_unit(ruby_src, unit_id="u_ruby_ok"),
        dst_ok,
        source_lang="ja",
        force_no_lingua=True,
        only_codes=frozenset({"qa_length_ratio", "qa_end_punctuation_mismatch", "qa_lost_number"}),
    )
    assert issues == []

    # Truncation strips ruby so base length (2*6 + 13 = 25) drives the threshold check.
    trunc_src = r"\r[漢字,かんじ]" * 6 + "長い文章をここに書いておく。"
    assert is_truncated_translation(trunc_src, "Pendek saja", source_lang="ja") is True
    assert (
        is_truncated_translation(r"\ruby[冒険者,ぼうけんしゃ]の旅", "Perjalanan.", source_lang="ja")
        is False
    )

    # Raw source_text_eval is still passed to choice condition leak & tag leak checks.
    raw_choice = _make_unit(r"if(s[1]) \ruby[進,すす]む", unit_id="u_ruby_choice", bucket="CHOICE")
    choice_issues = check_unit_qa(
        raw_choice,
        "Maju",
        source_lang="ja",
        force_no_lingua=True,
        only_codes=frozenset({"qa_choice_condition_leak"}),
    )
    assert "qa_choice_condition_leak" in {iss.code for iss in choice_issues}

    # EN source_lang must not strip ruby-like braces/brackets.
    en_src = r"Choose {Sword|Blade} right now!"
    en_issues = check_unit_qa(
        _make_unit(en_src, unit_id="u_en_brace"),
        "Pilih sekarang!",
        source_lang="en",
        force_no_lingua=True,
        only_codes=frozenset({"qa_length_ratio"}),
    )
    assert en_issues == []


def test_jp_length_ratio_scales_with_kanji_ratio() -> None:
    only_len = frozenset({"qa_length_ratio"})

    # 8..11 chars: 0.50..5.00
    u_short = _make_unit("あいうえおかきく")  # 8 chars
    assert check_unit_qa(u_short, "a" * 40, source_lang="ja", only_codes=only_len) == []
    assert "qa_length_ratio" in {
        i.code for i in check_unit_qa(u_short, "a" * 41, source_lang="ja", only_codes=only_len)
    }

    # 12..24 chars: 0.75..min(5.25, 4.00 + 2.00 * kanji_ratio)
    u_mid_kana = _make_unit("あいうえおかきくけこさし")  # 12 kana, kanji_ratio=0 -> max 4.00
    assert check_unit_qa(u_mid_kana, "a" * 48, source_lang="ja", only_codes=only_len) == []
    assert check_unit_qa(u_mid_kana, "a" * 9, source_lang="ja", only_codes=only_len) == []
    assert "qa_length_ratio" in {
        i.code for i in check_unit_qa(u_mid_kana, "a" * 49, source_lang="ja", only_codes=only_len)
    }

    u_mid_kanji = _make_unit(
        "黒竜伝説英雄王剣士魔法騎士団"
    )  # 14 kanji, ratio=1.0 -> cap 5.25 (73.5)
    assert check_unit_qa(u_mid_kanji, "a" * 73, source_lang="ja", only_codes=only_len) == []
    assert "qa_length_ratio" in {
        i.code for i in check_unit_qa(u_mid_kanji, "a" * 74, source_lang="ja", only_codes=only_len)
    }

    # >=25 chars: 0.80..min(4.80, 3.80 + 1.50 * kanji_ratio)
    u_long_kana = _make_unit("あ" * 25)  # kanji_ratio=0 -> max 3.80 (95 chars)
    assert check_unit_qa(u_long_kana, "a" * 95, source_lang="ja", only_codes=only_len) == []
    assert "qa_length_ratio" in {
        i.code for i in check_unit_qa(u_long_kana, "a" * 96, source_lang="ja", only_codes=only_len)
    }

    u_long_kanji = _make_unit(
        "黒竜伝説英雄王剣士魔法騎士団城砦神殿帝国軍砦城王剣"
    )  # 25 kanji -> cap 4.80
    assert check_unit_qa(u_long_kanji, "a" * 120, source_lang="ja", only_codes=only_len) == []
    assert "qa_length_ratio" in {
        i.code
        for i in check_unit_qa(u_long_kanji, "a" * 121, source_lang="ja", only_codes=only_len)
    }

    # EN unchanged: >=25 chars still 0.65..2.2
    u_en = _make_unit("We walked down the quiet street inside the village.")
    assert "qa_length_ratio" in {
        i.code for i in check_unit_qa(u_en, "a" * 120, source_lang="en", only_codes=only_len)
    }


def test_jp_end_punctuation_qa02_rules_and_en_unchanged() -> None:
    for dst_p in ("!", "...", "?!", "!?"):
        assert _is_compatible_end_punctuation("bare", dst_p, source_lang="ja") is True
        assert _is_compatible_end_punctuation("bare", dst_p, source_lang="en") is False

    # ("!", "?!") / ("!", "!?") allowed for JA only with question cue.
    for src in (
        "これでいいのか！",
        "そうかな！",
        "本当かしら！",
        "来るのか！",
        "本当だろう！",
        "そうでしょ！",
        "なんだっけ！",
        "なんでこんなことに！",
        "なぜここに！",
        "なにやってる！",
        "何だそれは！",
        "誰だ！",
        "どこへ行く！",
        "いつ来る！",
        "どうした！",
    ):
        for dst_p in ("?!", "!?"):
            assert (
                _is_compatible_end_punctuation(
                    "!",
                    dst_p,
                    source_lang="ja",
                    source_text=src,
                )
                is True
            ), (src, dst_p)

    # Without JP question cue, ("!", "?!") and ("!", "!?") are rejected.
    for src in ("行くぞ！", "すごい！", "待ってくれ！"):
        assert _is_compatible_end_punctuation("!", "?!", source_lang="ja", source_text=src) is False
        assert _is_compatible_end_punctuation("!", "!?", source_lang="ja", source_text=src) is False

    # Always reject ("!", "?") and ("?", ".") even for JA.
    assert _is_compatible_end_punctuation("!", "?", source_lang="ja", source_text="誰だ！") is False
    assert _is_compatible_end_punctuation("?", ".", source_lang="ja", source_text="誰だ？") is False
    # EN stays rejected even with question cue.
    assert (
        _is_compatible_end_punctuation("!", "?!", source_lang="en", source_text="誰だ！") is False
    )


def test_jp_hapax_skips_non_initial_title_case_single_3c_only() -> None:
    units = [
        _make_unit("物語の舞台。", unit_id="u_ok_title"),
        _make_unit("始まり。", unit_id="u_init_title"),
        _make_unit("魔法。", unit_id="u_bad_4c"),
        _make_unit("呪い。", unit_id="u_bad_rep"),
        _make_unit("伝説。", unit_id="u_bad_two_3c"),
    ]
    translations = {
        "u_ok_title": "Di kota Kaldros yang sunyi.",
        "u_init_title": "Kaldron sudah tiba.",
        "u_bad_4c": "Di kota Kaldrst yang gelap.",
        "u_bad_rep": "Di desa Bllldrt yang tua.",
        "u_bad_two_3c": "Di negeri Brtkldor kuno.",
    }
    ja_flagged = {
        iss.unit_id for iss in audit_hapax_legomena(units, translations, source_lang="ja")
    }
    assert "u_ok_title" not in ja_flagged
    assert "u_init_title" in ja_flagged
    assert "u_bad_4c" in ja_flagged
    assert "u_bad_rep" in ja_flagged
    assert "u_bad_two_3c" in ja_flagged

    # EN mode keeps flagging non-initial Title Case 3-consonant hapax.
    en_flagged = {
        iss.unit_id for iss in audit_hapax_legomena(units, translations, source_lang="en")
    }
    assert "u_ok_title" in en_flagged


def test_jp_prose_numbers_fullwidth_latin_and_collective_people_counters() -> None:
    assert _extract_prose_numbers("CG３Ｄ") == []
    assert _extract_prose_numbers("ＣＧ３Ｄ") == []
    assert _extract_prose_numbers("h3ro") == []
    assert _extract_prose_numbers("sw0rd") == []
    assert _extract_prose_numbers("５００円") == ["500"]

    only_num = frozenset({"qa_lost_number"})
    for src, dst in (
        ("1人で行く", "Pergi sendiri."),
        ("1人で行く", "Pergi sendirian."),
        ("1人の剣士", "Seorang pendekar."),
        ("1人だけ", "Satu orang saja."),
        ("2人で戦う", "Bertarung berdua."),
        ("2人が来た", "Dua orang datang."),
        ("3人で進む", "Maju bertiga."),
        ("3人いる", "Ada tiga orang."),
        ("4人で歌う", "Bernyanyi berempat."),
        ("5人で守る", "Menjaga berlima."),
        ("6人で走る", "Berlari berenam."),
        ("7人で探す", "Mencari bertujuh."),
        ("8人で運ぶ", "Mengangkat berdelapan."),
        ("9人で集まる", "Berkumpul bersembilan."),
        ("10人で挑む", "Menantang bersepuluh."),
        ("10人いる", "Ada sepuluh orang."),
        ("２人で戦う", "Bertarung berdua."),
    ):
        issues = check_unit_qa(
            _make_unit(src),
            dst,
            source_lang="ja",
            force_no_lingua=True,
            only_codes=only_num,
        )
        assert issues == [], (src, dst, issues)

    # Mismatched counter still gets flagged.
    mismatch = check_unit_qa(
        _make_unit("1人で行く"),
        "Pergi berlima.",
        source_lang="ja",
        force_no_lingua=True,
        only_codes=only_num,
    )
    assert "qa_lost_number" in {i.code for i in mismatch}

    # Double source occurrence with only one collective word still gets flagged.
    partial = check_unit_qa(
        _make_unit("2人と2人で戦う"),
        "Bertarung berdua saja.",
        source_lang="ja",
        force_no_lingua=True,
        only_codes=only_num,
    )
    assert "qa_lost_number" in {i.code for i in partial}


def test_midword_truncation_allows_horizontal_bars_and_double_dashes() -> None:
    for tail in ("\u2015", "\u2015\u2015", "\u2014\u2014"):
        assert (
            is_truncated_translation(f"待ってくれ{tail}", "Tunggu sebentar-", source_lang="ja")
            is False
        )
        issues = check_unit_qa(
            _make_unit(f"待ってくれ{tail}"),
            "Tunggu sebentar-",
            source_lang="ja",
            force_no_lingua=True,
            only_codes=frozenset({"qa_midword_truncation"}),
        )
        assert issues == [], tail


def test_jp_term_pattern_str_uses_actor_kanji_suffixes() -> None:
    import re

    from lokarpg.core.qa import _jp_term_pattern_str

    ark_re = re.compile(_jp_term_pattern_str("アーク"))
    assert ark_re.search("アーク溶接") is None
    assert ark_re.search("アークが来た") is not None
    assert ark_re.search("アーク様") is not None
    assert ark_re.search("アーク家") is not None

    delka_re = re.compile(_jp_term_pattern_str("デルカ"))
    assert delka_re.search("デルカ様") is not None
    assert delka_re.search("デルカ家") is not None
    assert delka_re.search("デルカ隊") is not None
    assert delka_re.search("デルカ溶接") is None

    # 4+ katakana terms keep matching before non-suffix kanji.
    long_kata_re = re.compile(_jp_term_pattern_str("クロノス"))
    assert long_kata_re.search("クロノス帝国") is not None


def test_script_leak_flags_low_confidence_ja_auto_seeded_actor_and_npc() -> None:
    style = GameStyleProfile(
        genre_and_tone="JRPG",
        glossary={
            "蒼井海斗": GlossaryTerm(
                target="蒼井海斗", mode="keep", confidence="low", category="Actors"
            ),
            "構成員": GlossaryTerm(target="構成員", mode="keep", confidence="low", category="NPCs"),
            "黒木": GlossaryTerm(target="黒木", mode="keep", confidence="high", category="Actors"),
            "特別語": GlossaryTerm(
                target="特別語", mode="keep", confidence="low", category="Custom"
            ),
        },
    )
    units = [
        _make_unit("蒼井海斗が来た。", unit_id="u_low_actor"),
        _make_unit("構成員が来た。", unit_id="u_low_npc"),
        _make_unit("黒木が来た。", unit_id="u_high_actor"),
        _make_unit("特別語を見た。", unit_id="u_low_custom"),
    ]
    parsed = _make_parsed(
        units,
        terms_by_table={"Actors": ()},
        protected_terms=frozenset(),
    )
    report = run_qa(
        parsed,
        {
            "u_low_actor": "蒼井海斗 telah tiba.",
            "u_low_npc": "構成員 telah tiba.",
            "u_high_actor": "黒木 telah tiba.",
            "u_low_custom": "Melihat 特別語.",
        },
        style_profile=style,
        source_lang="ja",
    )
    flagged = {issue.unit_id for issue in report.issues if issue.code == "qa_script_leak"}
    assert "u_low_actor" in flagged
    assert "u_low_npc" in flagged
    # v0.4.4 contract: only category="custom" or terms_by_table["Actors"] are exempt.
    assert "u_high_actor" in flagged
    assert "u_low_custom" not in flagged
