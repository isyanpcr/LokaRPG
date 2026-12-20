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
    _is_compatible_end_punctuation,
    _is_url_only_text,
    _QAContext,
    check_unit_qa,
    is_strict_en_passthrough,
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
    assert "qa_script_leak" not in report.unit_flags.get("u_faction", ())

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
