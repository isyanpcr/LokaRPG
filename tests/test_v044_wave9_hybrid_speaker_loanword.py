"""TDD tests for v0.4.4 Wave 9: 1-katakana inline speaker, loanword prompt, spaced kanji."""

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
    apply_jp_entity_prereplace,
    build_jp_term_replacements,
)
from lokarpg.core.shield import normalize_for_translation, restore_normalization
from lokarpg.translators.profiler import _build_profiler_prompts


def _make_parsed(tmp_path: Path) -> ParsedProject:
    profile = ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path,
        data_dir=tmp_path / "data",
        game_title="TestGame",
        plugins=PluginFlags(),
        font=FontInfo(family="GameFont", has_indonesian_diacritics=True, font_file=None),
        database=DatabaseTerms(),
    )
    return ParsedProject(profile=profile, logic_scan=LogicScanReport(), units=())


def test_single_katakana_inline_speaker_prefix() -> None:
    st = normalize_for_translation("パ「テストです」", source_lang="ja", bucket="DIALOGUE")
    assert st.leading_speaker_prefix == "Pa: "
    assert st.normalized_body == "「テストです」"
    assert restore_normalization('"Ini tes"', st) == 'Pa: "Ini tes"'

    # Multi-katakana before 「 must NOT be truncated to 1 char.
    st_multi = normalize_for_translation(
        "アリス「こんにちは」", source_lang="ja", bucket="DIALOGUE"
    )
    assert st_multi.leading_speaker_prefix == ""
    assert st_multi.normalized_body == "アリス「こんにちは」"

    # Without 「 must NOT trigger.
    st_noq = normalize_for_translation("パテスト", source_lang="ja", bucket="DIALOGUE")
    assert st_noq.leading_speaker_prefix == ""
    assert st_noq.normalized_body == "パテスト"

    # Non-JA or non-DIALOGUE must NOT trigger.
    st_en = normalize_for_translation("パ「Hello」", source_lang="en", bucket="DIALOGUE")
    assert st_en.leading_speaker_prefix == ""
    st_ui = normalize_for_translation("パ「テスト」", source_lang="ja", bucket="UI_MENU")
    assert st_ui.leading_speaker_prefix == ""


def test_profiler_ja_prompt_mentions_katakana_loanword_retention(tmp_path: Path) -> None:
    parsed = _make_parsed(tmp_path)
    sys_ja, _usr_ja = _build_profiler_prompts(parsed, [], {}, source_lang="ja")
    low = sys_ja.lower()
    assert "loanword" in low
    assert "literal" in low


def test_build_jp_term_replacements_adds_spaced_variants_for_4_kanji_actors() -> None:
    prof = GameStyleProfile(
        game_title="TestJP",
        genre_and_tone="RPG",
        glossary={
            "夜川涼巳": GlossaryTerm(
                target="Yorukawa Suzumi",
                category="Actors",
                mode="translate",
                confidence="high",
            ),
            "王都城門": GlossaryTerm(
                target="Gerbang Ibu Kota",
                category="Locations",
                mode="translate",
                confidence="high",
            ),
            "蒼井海": GlossaryTerm(
                target="Aoi Kai",
                category="Actors",
                mode="translate",
                confidence="high",
            ),
        },
    )
    repl = build_jp_term_replacements(prof, "ja")
    assert repl.get("夜川涼巳") == "Yorukawa Suzumi"
    assert repl.get("夜川 涼巳") == "Yorukawa Suzumi"
    assert repl.get("夜川\u3000涼巳") == "Yorukawa Suzumi"

    out = apply_jp_entity_prereplace("夜川 涼巳(主役)", repl)
    assert out.startswith("Yorukawa Suzumi")

    # Non-actor or non-4-kanji must NOT gain spaced variants.
    assert "王都 城門" not in repl
    assert "王都\u3000城門" not in repl
    assert "蒼井 海" not in repl
