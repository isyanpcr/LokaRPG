"""TDD tests for v0.4.4 Wave 7: 【...】 ornament peel and non-item JP replacements."""

from __future__ import annotations

import pytest

from lokarpg.core.models import (
    GameStyleProfile,
    GlossaryTerm,
    build_jp_term_replacements,
)
from lokarpg.core.shield import normalize_for_translation, restore_normalization


def test_normalize_peels_full_lenticular_brackets_ja_only() -> None:
    st = normalize_for_translation("【企画】", bucket="SCROLL", source_lang="ja")
    assert st.normalized_body == "企画"
    assert st.leading_ornaments == "["
    assert st.trailing_ornaments == "]"
    assert restore_normalization("Perencanaan", st) == "[Perencanaan]"

    # Nested inner ornaments must be preserved, not overwritten.
    st_inner = normalize_for_translation("【…企画】", bucket="SCROLL", source_lang="ja")
    assert st_inner.normalized_body == "企画"
    assert st_inner.leading_ornaments.startswith("[")
    assert "…" in st_inner.leading_ornaments
    assert st_inner.trailing_ornaments == "]"

    # Partial lenticular bracket must NOT be peeled.
    st_partial = normalize_for_translation("【企画】テスト", bucket="SCROLL", source_lang="ja")
    assert st_partial.normalized_body == "【企画】テスト"
    assert st_partial.leading_ornaments == ""
    assert st_partial.trailing_ornaments == ""

    # EN path must NOT peel 【...】.
    st_en = normalize_for_translation("【Note】", bucket="SCROLL", source_lang="en")
    assert st_en.normalized_body == "【Note】"
    assert st_en.leading_ornaments == ""
    assert st_en.trailing_ornaments == ""


@pytest.mark.parametrize("cat", ["Terms", "Concepts", "Setting", "General", "Location"])
def test_build_jp_term_replacements_accepts_high_conf_llm_categories(cat: str) -> None:
    prof = GameStyleProfile(
        game_title="TestJP",
        genre_and_tone="RPG",
        glossary={
            "バックルーム": GlossaryTerm(
                target="Backroom",
                mode="translate",
                confidence="high",
                category=cat,
            ),
            "鉄鉱石": GlossaryTerm(
                target="Bijih Besi",
                mode="translate",
                confidence="high",
                category="Items",
            ),
            "鉄の剣": GlossaryTerm(
                target="Pedang Besi",
                mode="translate",
                confidence="high",
                category="Weapons",
            ),
            "ファイア": GlossaryTerm(
                target="Api",
                mode="translate",
                confidence="high",
                category="Skills",
            ),
        },
    )
    repl = build_jp_term_replacements(prof, "ja")
    assert repl.get("バックルーム") == "Backroom"
    assert "鉄鉱石" not in repl
    assert "鉄の剣" not in repl
    assert "ファイア" not in repl
    assert build_jp_term_replacements(prof, "en") == {}
