"""TDD tests for v0.4.4 Wave 7: 【...】 ornament peel, non-item JP replacements, inspector."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lokarpg.core.models import (
    GameStyleProfile,
    GlossaryTerm,
    build_jp_term_replacements,
)
from lokarpg.core.shield import normalize_for_translation, restore_normalization
from lokarpg.engines.rm_json.inspector import inspect_project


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


def test_inspector_filters_unused_and_underscore_id_suffix_from_actors(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "System.json").write_text(
        json.dumps({"gameTitle": "TestGame", "currencyUnit": "G"}), encoding="utf-8"
    )
    (data_dir / "Actors.json").write_text(
        json.dumps(
            [
                None,
                {"id": 1, "name": "未使用", "nickname": ""},
                {"id": 2, "name": "よんねこ1_1", "nickname": ""},
                {"id": 3, "name": "スズミン", "nickname": ""},
                {"id": 4, "name": "夜川涼巳", "nickname": ""},
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    profile = inspect_project(tmp_path)
    actors = profile.database.terms_by_table.get("Actors", ())
    assert "未使用" not in actors
    assert "よんねこ1_1" not in actors
    assert "スズミン" in actors
    assert "夜川涼巳" in actors
