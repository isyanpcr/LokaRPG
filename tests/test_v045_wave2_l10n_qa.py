"""Wave 2 v0.4.5 tests: continuation pronouns, dup word QA, JP rules, profiler, SCROLL routing."""

from __future__ import annotations

import json
from pathlib import Path

from lokarpg.core.models import (
    DatabaseTerms,
    FontInfo,
    LogicScanReport,
    ParsedProject,
    PluginFlags,
    ProjectProfile,
    TextUnit,
    TranslationItem,
)
from lokarpg.core.qa import check_unit_qa, get_qa_flag_severity
from lokarpg.l10n.en_id.postedit import PostEditor
from lokarpg.translators.ai_translator import _JA_ID_PRAGMATIC_RULES, classify_hybrid_route
from lokarpg.translators.profiler import _build_profiler_prompts


def _make_unit(
    unit_id: str,
    source_text: str,
    *,
    bucket: str = "DIALOGUE",
    speaker: str = "Hero",
    location: str = "Map001:ev1:0:0",
) -> TextUnit:
    return TextUnit(
        unit_id=unit_id,
        file_name="Map001.json",
        bucket=bucket,  # type: ignore[arg-type]
        speaker=speaker,
        source_text=source_text,
        location=location,
    )


def _make_parsed(
    tmp_path: Path, units: list[TextUnit], *, actors: tuple[str, ...] = ()
) -> ParsedProject:
    profile = ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path,
        data_dir=tmp_path / "data",
        game_title="Wave2 Test Game",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(terms_by_table={"Actors": list(actors)} if actors else {}),
    )
    return ParsedProject(profile=profile, logic_scan=LogicScanReport(), units=tuple(units))


def test_continuation_box_guard_prevents_over_capitalization() -> None:
    editor = PostEditor(source_lang="ja")
    assert editor.postedit('Pa: "...aku merasa..."', bucket="DIALOGUE", speaker="Pa") == (
        'Pa: "... aku merasa..."'
    )
    assert editor.postedit('Pa: "…aku merasa..."', bucket="DIALOGUE", speaker="Pa") == (
        'Pa: "... aku merasa..."'
    )
    assert editor.postedit('Pa: "—aku merasa..."', bucket="DIALOGUE", speaker="Pa") == (
        'Pa: "—aku merasa..."'
    )
    assert editor.postedit('Pa: "aku merasa..."', bucket="DIALOGUE", speaker="Pa") == (
        'Pa: "Aku merasa..."'
    )
    assert editor.postedit("Pa: aku merasa...", bucket="DIALOGUE", speaker="Pa") == (
        "Pa: Aku merasa..."
    )


def test_qa_adjacent_duplicate_word_flags_and_exemptions() -> None:
    assert get_qa_flag_severity("qa_adjacent_duplicate_word") == "low"

    u_dup = _make_unit("dup1", "I tried to open it.")
    flags_dup = {
        i.code
        for i in check_unit_qa(
            u_dup,
            "Aku mencoba mencoba membukanya.",
            only_codes=frozenset({"qa_adjacent_duplicate_word"}),
        )
    }
    assert "qa_adjacent_duplicate_word" in flags_dup

    u_clitic = _make_unit("dup2", "I kept trying it.")
    flags_clitic = {
        i.code
        for i in check_unit_qa(
            u_clitic,
            "Aku terus mencoba mencobanya.",
            only_codes=frozenset({"qa_adjacent_duplicate_word"}),
        )
    }
    assert "qa_adjacent_duplicate_word" in flags_clitic

    # Exempt: hyphenated reduplication, dialogue stutters, laughs, and short interjections.
    safe_cases = (
        "Tiba-tiba dia berlari pelan-pelan sambil mencoba-coba kunci itu.",
        "T-tidak, tidak! Aku baik-baik saja!",
        "Ha ha ha, lucu sekali!",
        "Ya ya, aku mengerti.",
        "Oh oh, gawat!",
        "Hm hm, begitu ya.",
        "Mm mm, enak sekali.",
    )
    for idx, dst in enumerate(safe_cases):
        u_safe = _make_unit(f"safe{idx}", "Source dialogue line here.")
        issues = check_unit_qa(
            u_safe,
            dst,
            only_codes=frozenset({"qa_adjacent_duplicate_word"}),
        )
        assert issues == [], f"Unexpected flag for {dst!r}: {issues}"


def test_ja_id_pragmatic_rules_include_tournament_progression() -> None:
    assert "N回戦突破" in _JA_ID_PRAGMATIC_RULES
    assert "Lolos Babak N!" in _JA_ID_PRAGMATIC_RULES
    assert "N回戦進出" in _JA_ID_PRAGMATIC_RULES
    assert "Lolos ke Babak N!" in _JA_ID_PRAGMATIC_RULES
    assert "N回戦敗退" in _JA_ID_PRAGMATIC_RULES
    assert "Gugur di Babak N" in _JA_ID_PRAGMATIC_RULES


def test_profiler_extracts_recurring_ja_dialogue_terms(tmp_path: Path) -> None:
    units = [
        _make_unit("u1", "王都のギルドに行こう。ギルドの依頼だよ。アルテマ剣だ。"),
        _make_unit("u2", "ギルドの前に集合！アルテマ剣はすごい。"),
        _make_unit("u3", "今日も王国を歩く。アルテマ剣だ。"),
        _make_unit("u4", "単発のクリスタルが出てきた。"),
    ]
    parsed = _make_parsed(tmp_path, units, actors=("王都",))
    _, user_json = _build_profiler_prompts(parsed, units, {"Hero": 4}, source_lang="ja")
    payload = json.loads(user_json)
    db_terms = payload["database_terms"]
    assert "RecurringDialogueTerms" in db_terms
    recurring = db_terms["RecurringDialogueTerms"]
    assert "ギルド" in recurring
    assert "アルテマ" in recurring
    # Deduped against existing Actors DB term and excludes low-frequency terms.
    assert "王都" not in recurring
    assert "クリスタル" not in recurring


def test_hybrid_scroll_routing_and_qa_lost_number_credit_guard() -> None:
    # JA SCROLL prose -> ai; JA SCROLL credits/short lines -> free; EN Chapter One -> free.
    assert (
        classify_hybrid_route(
            TranslationItem(
                unit_id="s1",
                source_text="昔々、遠い北の国に小さな村がありました。",
                bucket="SCROLL",
            ),
            source_lang="ja",
        )
        == "ai"
    )
    assert (
        classify_hybrid_route(
            TranslationItem(
                unit_id="s2",
                source_text="長い旅路の果てに、ついに伝説の扉が静かに開かれたのであった",
                bucket="SCROLL",
            ),
            source_lang="ja",
        )
        == "ai"
    )
    assert (
        classify_hybrid_route(
            TranslationItem(unit_id="s3", source_text="BGM: 魔王城のテーマ", bucket="SCROLL"),
            source_lang="ja",
        )
        == "free"
    )
    assert (
        classify_hybrid_route(
            TranslationItem(unit_id="s4", source_text="CV: 山田太郎", bucket="SCROLL"),
            source_lang="ja",
        )
        == "free"
    )
    assert (
        classify_hybrid_route(
            TranslationItem(unit_id="s5", source_text="© 2026 Studio Example", bucket="SCROLL"),
            source_lang="ja",
        )
        == "free"
    )
    assert (
        classify_hybrid_route(
            TranslationItem(unit_id="s6", source_text="Chapter One", bucket="SCROLL"),
            source_lang="en",
        )
        == "free"
    )

    # JA SCROLL spelled-out credit numbers accepted (English & Indonesian).
    u_scroll_en = _make_unit("sc1", "制作 2人", bucket="SCROLL", speaker="NARRATOR")
    assert (
        check_unit_qa(
            u_scroll_en,
            "Production: Two people",
            source_lang="ja",
            only_codes=frozenset({"qa_lost_number"}),
        )
        == []
    )
    u_scroll_id = _make_unit("sc2", "協力 3人", bucket="SCROLL", speaker="NARRATOR")
    assert (
        check_unit_qa(
            u_scroll_id,
            "Dukungan: Tiga orang",
            source_lang="ja",
            only_codes=frozenset({"qa_lost_number"}),
        )
        == []
    )

    # Non-SCROLL DIALOGUE must STILL flag lost numbers when digits vanish into English words.
    u_dlg = _make_unit("dl1", "2人来たぞ。", bucket="DIALOGUE")
    flags_dlg = {
        i.code
        for i in check_unit_qa(
            u_dlg,
            "Two people arrived.",
            source_lang="ja",
            only_codes=frozenset({"qa_lost_number"}),
        )
    }
    assert "qa_lost_number" in flags_dlg
