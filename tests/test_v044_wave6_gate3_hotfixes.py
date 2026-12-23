"""TDD tests for v0.4.4 Wave 6 (Gate 3 hotfixes)."""

from __future__ import annotations

from lokarpg.core.models import (
    GameStyleProfile,
    GlossaryTerm,
    TextUnit,
    build_jp_term_replacements,
)
from lokarpg.core.qa import check_unit_qa
from lokarpg.core.shield import shield_text, unshield_text
from lokarpg.translators.free_google import FreeGoogleTranslator, ShortPhraseDict


def test_free_google_normalizes_lenticular_brackets_before_mt_ja_only() -> None:
    tr_ja = FreeGoogleTranslator(source_lang="ja")
    p_ja = tr_ja._shield_text_for_free(
        "【企画】", mode="free_html", protected_terms=(), bucket="SCROLL", ignore_case=False
    )
    assert p_ja.masked_text == "[企画]"

    tr_en = FreeGoogleTranslator(source_lang="en")
    p_en = tr_en._shield_text_for_free(
        "【Title】", mode="free_html", protected_terms=(), bucket="SCROLL", ignore_case=False
    )
    assert p_en.masked_text == "【Title】"


def test_jp_replacement_categories_include_locations_maps_but_exclude_items() -> None:
    profile = GameStyleProfile(
        game_title="TestJP",
        genre_and_tone="RPG",
        glossary={
            "バックルーム": GlossaryTerm(target="Backroom", mode="translate", category="Locations"),
            "王都": GlossaryTerm(target="Ibu Kota", mode="translate", category="Maps"),
            "鉄鉱石": GlossaryTerm(target="Bijih Besi", mode="translate", category="Items"),
        },
    )
    repl = build_jp_term_replacements(profile, "ja")
    assert repl.get("バックルーム") == "Backroom"
    assert repl.get("王都") == "Ibu Kota"
    assert "鉄鉱石" not in repl


def test_dummy_name_unshield_preserves_indonesian_spaces_and_keeps_bgm1_pad() -> None:
    p = shield_text(
        "ルカBGM1を再生する",
        mode="free_html",
        protected_terms=("ルカ",),
        term_replacements={"ルカ": "Suzumin"},
        source_lang="ja",
    )
    assert "Alex BGM1" in p.masked_text
    assert unshield_text("karakter utama Alex", p) == "karakter utama Suzumin"
    assert unshield_text("Alex March", p) == "Suzumin March"


def test_qa_skips_scroll_credit_lines_without_false_flags() -> None:
    unit = TextUnit(
        unit_id="scr_1",
        file_name="CommonEvents.json",
        location="e1",
        bucket="SCROLL",
        speaker="NARRATOR",
        source_text="効果音ラボ様",
    )
    issues = check_unit_qa(unit, "効果音ラボ様", source_lang="ja")
    codes = {i.code for i in issues}
    assert "qa_untranslated_exact" not in codes
    assert "qa_script_leak" not in codes


def test_collapse_duplicate_furigana_parens_ja_only() -> None:
    from lokarpg.l10n.en_id.postedit import PostEditor, collapse_duplicate_furigana_parens

    src_furi = "夜川涼巳(よるかわ すずみ) 「こんにちは」"
    assert (
        collapse_duplicate_furigana_parens('Yorukawa Suzumi (Yorukawa Suzumi) "Halo"', src_furi)
        == 'Yorukawa Suzumi "Halo"'
    )
    # Different parenthetical content must remain intact.
    assert (
        collapse_duplicate_furigana_parens("Suzumi (Protagonis)", src_furi) == "Suzumi (Protagonis)"
    )
    # Source without parens must remain intact.
    assert collapse_duplicate_furigana_parens("Suzumi (Suzumi)", "涼巳だ") == "Suzumi (Suzumi)"
    # EN PostEditor must not alter text.
    pe_en = PostEditor(source_lang="en")
    assert (
        pe_en.postedit("Alex (Alex) arrives.", source_text="Alex (Alex) arrives.", source_lang="en")
        == "Alex (Alex) arrives."
    )


def test_battle_log_short_phrases_include_defeated_and_poisoned() -> None:
    sp = ShortPhraseDict(source_lang="ja")
    assert sp.lookup("を倒した！", "BATTLE_LOG") == " berhasil dikalahkan!"
    assert sp.lookup("に毒をかけた！", "BATTLE_LOG") == " terkena racun!"
