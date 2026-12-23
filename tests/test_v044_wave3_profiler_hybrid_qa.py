"""TDD tests for v0.4.4 Wave 3: furigana, profiler JP hygiene, hybrid parity, script_leak."""

from __future__ import annotations

import json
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
    TranslationItem,
)
from lokarpg.core.qa import check_unit_qa
from lokarpg.translators.free_google import FreeGoogleTranslator, seed_free_ja_actor_profile
from lokarpg.translators.profiler import _parse_profiler_response

_BASELINE_EN_HASH = "e06bb21503b66a336b9c0d3742398a3e7aa71c6c92cf35f5074f903b1ca37a1d"
_BASELINE_JA_HASH = "18c5159d230ccafcf7b3eeb3ab3e8647989d1da90b01f8546f29c984e3c5c3d6"


def _make_parsed(
    tmp_path: Path,
    *,
    units: tuple[TextUnit, ...] = (),
    terms_by_table: dict[str, tuple[str, ...]] | None = None,
) -> ParsedProject:
    profile = ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path,
        data_dir=tmp_path / "data",
        game_title="TestGame",
        plugins=PluginFlags(),
        font=FontInfo(family="GameFont", has_indonesian_diacritics=True, font_file=None),
        database=DatabaseTerms(terms_by_table=terms_by_table or {}),
    )
    return ParsedProject(profile=profile, logic_scan=LogicScanReport(), units=units)


def test_romanize_kana_and_furigana_extraction_into_profiler(tmp_path: Path) -> None:
    from lokarpg.l10n.ja_id.romanize import extract_furigana_readings, romanize_kana

    assert romanize_kana("よるかわ すずみ") == "Yorukawa Suzumi"
    assert romanize_kana("よるかわ\u3000すずみ") == "Yorukawa Suzumi"
    assert extract_furigana_readings(["夜川涼巳(よるかわ すずみ)"]) == {
        "夜川涼巳": "Yorukawa Suzumi"
    }

    parsed = _make_parsed(
        tmp_path,
        units=(
            TextUnit(
                unit_id="u1",
                file_name="Map001.json",
                location="e1",
                bucket="DIALOGUE",
                speaker="NARRATOR",
                source_text="夜川涼巳(よるかわ すずみ)が現れた。",
            ),
        ),
        terms_by_table={"Actors": ("夜川涼巳",)},
    )
    raw = json.dumps({"genre_and_tone": "JRPG", "glossary": {}})
    profile = _parse_profiler_response(raw, parsed, source_lang="ja")
    assert "夜川涼巳" in profile.glossary
    assert profile.glossary["夜川涼巳"].target == "Yorukawa Suzumi"
    assert profile.glossary["夜川涼巳"].mode == "translate"
    assert profile.glossary["夜川涼巳"].confidence == "high"
    assert profile.glossary["夜川涼巳"].category == "Actors"


def test_profiler_sanitizes_llm_custom_and_drops_nondb_jp_keep(tmp_path: Path) -> None:
    parsed = _make_parsed(
        tmp_path,
        terms_by_table={"Actors": ("マイリ",)},
    )
    raw = json.dumps(
        {
            "genre_and_tone": "JRPG",
            "glossary": {
                "バックルーム": {
                    "target": "バックルーム",
                    "mode": "keep",
                    "confidence": "high",
                    "category": "locations",
                },
                "聖剣アルカ": {
                    "target": "聖剣アルカ",
                    "mode": "keep",
                    "confidence": "high",
                    "category": "custom",
                },
            },
        }
    )
    profile = _parse_profiler_response(raw, parsed, source_lang="ja")
    # LLM cannot inject category="custom".
    assert all(
        entry.category.strip().casefold() != "custom" for entry in profile.glossary.values()
    )
    # Non-DB JP mode="keep" entries must be dropped.
    assert "バックルーム" not in profile.glossary
    assert "聖剣アルカ" not in profile.glossary


def test_hybrid_seed_free_ja_actor_profile_preserves_llm_targets() -> None:
    style = GameStyleProfile(
        genre_and_tone="JRPG",
        glossary={
            "夜川涼巳": GlossaryTerm(
                target="Yorukawa Suzumi",
                mode="translate",
                confidence="high",
                category="Actors",
            )
        },
    )
    seeded, unlocked = seed_free_ja_actor_profile(
        style,
        ("夜川涼巳", "マイリ", "蒼井海斗"),
        source_lang="ja",
    )
    assert seeded is not None
    assert seeded.glossary["夜川涼巳"].target == "Yorukawa Suzumi"
    assert seeded.glossary["マイリ"].target == "Mairi"
    assert "蒼井海斗" in unlocked
    assert "夜川涼巳" not in unlocked

    # Verify both cli.py and job_manager.py invoke seed_free_ja_actor_profile in hybrid mode.
    cli_src = Path("src/lokarpg/cli.py").read_text(encoding="utf-8")
    jm_src = Path("src/lokarpg/web/job_manager.py").read_text(encoding="utf-8")
    assert 'job.mode in ("free", "hybrid") and job.resolved_source_lang == "ja"' in jm_src
    hybrid_idx = cli_src.index('mode == "hybrid"')
    assert "seed_free_ja_actor_profile(" in cli_src[hybrid_idx:]
    assert "fold_unlocked_actors_into_rules_hash(" in cli_src[hybrid_idx:]


def test_script_leak_exempt_helper_and_custom_only_keep_exemption() -> None:
    from lokarpg.core.qa import build_script_leak_exempt_terms

    style = GameStyleProfile(
        genre_and_tone="JRPG",
        glossary={
            "マイリ": GlossaryTerm(
                target="Mairi",
                mode="translate",
                confidence="high",
                category="Actors",
            ),
            "蒼井海斗": GlossaryTerm(
                target="蒼井海斗",
                mode="keep",
                confidence="high",
                category="Actors",
            ),
            "一般語": GlossaryTerm(
                target="一般語",
                mode="keep",
                confidence="high",
                category="general",
            ),
            "聖剣アルカ": GlossaryTerm(
                target="聖剣アルカ",
                mode="keep",
                confidence="high",
                category="custom",
            ),
        },
    )
    exempt = build_script_leak_exempt_terms(
        {"Actors": ("マイリ", "蒼井海斗")},
        style,
        "ja",
    )
    assert "マイリ" not in exempt
    assert "蒼井海斗" in exempt

    # Non-custom mode="keep" (category="general") must NOT suppress qa_script_leak.
    unit_gen = TextUnit(
        unit_id="u_gen",
        file_name="Map001.json",
        location="e1",
        bucket="DIALOGUE",
        speaker="Hero",
        source_text="一般語を見る。",
    )
    gen_codes = {
        i.code
        for i in check_unit_qa(
            unit_gen,
            "Melihat 一般語.",
            style_profile=style,
            source_lang="ja",
            only_codes=frozenset({"qa_script_leak"}),
        )
    }
    assert "qa_script_leak" in gen_codes

    # User custom keep (category="custom") MUST remain exempt from qa_script_leak.
    unit_cust = TextUnit(
        unit_id="u_cust",
        file_name="Map001.json",
        location="e2",
        bucket="DIALOGUE",
        speaker="Hero",
        source_text="聖剣アルカを使う。",
    )
    cust_codes = {
        i.code
        for i in check_unit_qa(
            unit_cust,
            "Gunakan 聖剣アルカ.",
            style_profile=style,
            source_lang="ja",
            only_codes=frozenset({"qa_script_leak"}),
        )
    }
    assert "qa_script_leak" not in cust_codes


def test_free_google_cache_key_bumps_ja_only_en_unchanged() -> None:
    item = TranslationItem(
        unit_id="u1",
        file_name="Map001.json",
        bucket="DIALOGUE",
        speaker="Hero",
        source_text="Hello",
        location="e1",
    )
    tr_en = FreeGoogleTranslator(source_lang="en")
    tr_ja = FreeGoogleTranslator(source_lang="ja")
    assert tr_en._build_key(item, "free_html") == _BASELINE_EN_HASH
    assert tr_ja._build_key(item, "free_html") != _BASELINE_JA_HASH
