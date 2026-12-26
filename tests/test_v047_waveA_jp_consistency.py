"""Wave A (Run 6 JP->ID consistency) TDD contract tests for A1-A4."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import get_args

import httpx
from pydantic import SecretStr

from lokarpg.cli_ui import QA_FLAG_LABELS
from lokarpg.core.cache import TranslationCache, build_cache_key, hash_source_text
from lokarpg.core.models import (
    CacheEntry,
    DatabaseTerms,
    FontInfo,
    GameStyleProfile,
    GlossaryTerm,
    LogicScanReport,
    ParsedProject,
    PluginFlags,
    ProjectProfile,
    QAFlagCode,
    TextUnit,
    TranslationItem,
    UnitProgressRecord,
    build_jp_term_replacements,
)
from lokarpg.core.qa import QA_FLAG_SEVERITY, check_unit_qa, run_qa
from lokarpg.core.shield import (
    normalize_for_translation,
    restore_normalization,
    shield_text,
    unshield_text,
)
from lokarpg.core.validator import validate_translation
from lokarpg.l10n.en_id.postedit import (
    PostEditor,
    _jp_source_allows_cap_start,
)
from lokarpg.translators.ai_client import AIProviderConfig
from lokarpg.translators.ai_translator import (
    _CRITICAL_REPAIR_QA_CODES,
    _QA_RETRY_CODES,
    _UNIVERSAL_CRITICAL_QA_CODES,
    AITranslator,
)
from lokarpg.translators.auto_repair import (
    AutoRepairConfig,
    _build_repair_user_prompt,
    select_repair_candidates,
)
from lokarpg.translators.free_google import FreeGoogleTranslator, ShortPhraseDict
from lokarpg.translators.profiler import (
    _build_profiler_prompts,
    _extract_recurring_ja_dialogue_terms,
    _parse_profiler_response,
)


def _make_unit(
    uid: str,
    text: str,
    *,
    file_name: str = "Map001.json",
    bucket: str = "DIALOGUE",
    speaker: str = "Hero",
    location: str = "",
) -> TextUnit:
    return TextUnit(
        unit_id=uid,
        file_name=file_name,
        bucket=bucket,  # type: ignore[arg-type]
        source_text=text,
        speaker=speaker,
        location=location or f"{file_name}:0:{uid}",
    )


def _make_parsed(
    tmp_path: Path,
    units: list[TextUnit],
    *,
    actors: tuple[str, ...] = (),
) -> ParsedProject:
    profile = ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path,
        data_dir=tmp_path / "data",
        game_title="WaveA JP Test",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(terms_by_table={"Actors": actors} if actors else {}),
    )
    return ParsedProject(profile=profile, logic_scan=LogicScanReport(), units=tuple(units))


# A1: Stage-1 Profiler (Actors:nickname, _compact_jp_name, recurring terms)


def test_a1_profiler_harvests_ja_actors_nickname_only_not_en(tmp_path: Path) -> None:
    ja_units = [
        _make_unit(
            "Actors:1:nickname",
            "スズミン",
            file_name="Actors.json",
            bucket="UI_MENU",
            speaker="NARRATOR",
            location="Actors[1].nickname",
        ),
        _make_unit(
            "Actors:2:nickname",
            "蒼き剣士",
            file_name="Actors.json",
            bucket="UI_MENU",
            speaker="NARRATOR",
            location="Actors[2].nickname",
        ),
        _make_unit("u1", "スズミン、行くよ！"),
    ]
    parsed_ja = _make_parsed(tmp_path, ja_units, actors=("夜川涼巳",))
    _, user_json = _build_profiler_prompts(parsed_ja, ja_units, {"Hero": 1}, source_lang="ja")
    payload = json.loads(user_json)
    assert "スズミン" in payload["database_terms"]["Actors"]

    raw_resp = json.dumps(
        {
            "genre_and_tone": "Modern RPG",
            "default_casualness_tier": "tier_2_santai_natural",
            "glossary_entries": [
                {
                    "term": "夜川涼巳",
                    "target": "Yorukawa Suzumi",
                    "mode": "translate",
                    "confidence": "high",
                    "category": "Actors",
                }
            ],
        }
    )
    prof_ja = _parse_profiler_response(raw_resp, parsed_ja, source_lang="ja")
    assert "スズミン" in prof_ja.glossary
    assert prof_ja.glossary["スズミン"].target == "Suzumin"
    assert prof_ja.glossary["スズミン"].mode == "translate"
    assert prof_ja.glossary["スズミン"].confidence == "high"
    # Kanji epithet nickname must not be forced into keep/low.
    assert "蒼き剣士" not in prof_ja.glossary

    en_units = [
        _make_unit(
            "Actors:1:nickname",
            "The Wandering Knight",
            file_name="Actors.json",
            bucket="UI_MENU",
            speaker="NARRATOR",
            location="Actors[1].nickname",
        ),
        _make_unit("u1", "Hello there."),
    ]
    parsed_en = _make_parsed(tmp_path, en_units, actors=("Harold",))
    _, en_user_json = _build_profiler_prompts(parsed_en, en_units, {"Hero": 1}, source_lang="en")
    en_payload = json.loads(en_user_json)
    assert "The Wandering Knight" not in en_payload["database_terms"].get("Actors", [])


def test_a1_compact_jp_name_unifies_spaced_and_unspaced_variants(tmp_path: Path) -> None:
    from lokarpg.translators.profiler import _compact_jp_name

    assert _compact_jp_name("夜川 涼巳") == "夜川涼巳"
    assert _compact_jp_name("夜川\u3000涼巳") == "夜川涼巳"
    assert _compact_jp_name("夜川涼巳") == "夜川涼巳"
    assert _compact_jp_name("John Smith") == "John Smith"

    units = [_make_unit("u1", "夜川 涼巳と夜川涼巳は同じ人物だ。")]
    parsed = _make_parsed(tmp_path, units, actors=("夜川涼巳",))
    raw_resp = json.dumps(
        {
            "genre_and_tone": "Modern RPG",
            "default_casualness_tier": "tier_2_santai_natural",
            "glossary_entries": [
                {
                    "term": "夜川 涼巳",
                    "target": "Yorukawa Suzumi",
                    "mode": "translate",
                    "confidence": "high",
                    "category": "Actors",
                }
            ],
        }
    )
    prof = _parse_profiler_response(raw_resp, parsed, source_lang="ja")
    matching = [k for k in prof.glossary if _compact_jp_name(k) == "夜川涼巳"]
    assert len(matching) == 1
    assert prof.glossary[matching[0]].target == "Yorukawa Suzumi"
    assert prof.glossary[matching[0]].mode == "translate"

    spaced_profile = GameStyleProfile(
        genre_and_tone="Modern RPG",
        glossary={
            "夜川 涼巳": GlossaryTerm(
                target="Yorukawa Suzumi",
                mode="translate",
                confidence="high",
                category="Actors",
            )
        },
    )
    repl = build_jp_term_replacements(spaced_profile, "ja")
    assert repl.get("夜川 涼巳") == "Yorukawa Suzumi"
    assert repl.get("夜川\u3000涼巳") == "Yorukawa Suzumi"
    assert repl.get("夜川涼巳") == "Yorukawa Suzumi"


def test_a1_recurring_ja_dialogue_terms_multifile_no_connector_and_stopwords(
    tmp_path: Path,
) -> None:
    units = [
        _make_unit(
            "m1_1",
            "リムドのコマンダーがいにしえのバックルームへ向かった。ゲームとレベルを確認。",
            file_name="Map001.json",
        ),
        _make_unit(
            "m1_2",
            "リムドはローカル専用だ。ローカル専用だ。ローカル専用だ。ゴゴゴと鳴る。",
            file_name="Map001.json",
        ),
        _make_unit(
            "m2_1",
            "コマンダー！いにしえのバックルームでリムドを見た！ゲームだ！レベルだ！ゴゴゴ！",
            file_name="Map002.json",
        ),
        _make_unit(
            "m2_2",
            "いにしえのバックルームのコマンダー。ゲームとレベルとゴゴゴ。",
            file_name="Map002.json",
        ),
        _make_unit(
            "m1_3",
            "ダーク・ナイトが来た。",
            file_name="Map001.json",
        ),
        _make_unit(
            "m2_3",
            "ダーク・ナイトと戦う。ダーク・ナイトだ！",
            file_name="Map002.json",
        ),
    ]
    parsed = _make_parsed(tmp_path, units)
    recurring = _extract_recurring_ja_dialogue_terms(parsed, set())

    assert "リムド" in recurring
    assert "コマンダー" in recurring
    assert "いにしえのバックルーム" in recurring
    assert "ダーク・ナイト" in recurring
    # Single-file-only term is excluded in multi-file projects.
    assert "ローカル専用" not in recurring
    # Generic katakana UI/SFX stopwords are excluded.
    for stop in ("ゲーム", "レベル", "ゴゴゴ"):
        assert stop not in recurring


# A2: Opening quote spacing/cap and bare JP speaker prefix without colon


def test_a2_postedit_bare_jp_speaker_prefix_and_quote_spacing() -> None:
    from lokarpg.l10n.en_id.postedit import add_space_before_dialogue_quote

    assert (
        _jp_source_allows_cap_start("パ「……わからない」", bucket_key="DIALOGUE", source_tokens=None)
        is False
    )
    assert (
        _jp_source_allows_cap_start("＊「……そうか」", bucket_key="DIALOGUE", source_tokens=None)
        is False
    )
    assert (
        _jp_source_allows_cap_start("王「よく来たな」", bucket_key="DIALOGUE", source_tokens=None)
        is True
    )
    assert (
        _jp_source_allows_cap_start("パ「ありがとう」", bucket_key="DIALOGUE", source_tokens=None)
        is True
    )
    # Narrative sentence before quote remains allowed to capitalize.
    assert (
        _jp_source_allows_cap_start(
            "彼は言った「……そう」", bucket_key="DIALOGUE", source_tokens=None
        )
        is True
    )

    assert add_space_before_dialogue_quote('Alice"aku pergi"') == 'Alice "aku pergi"'
    assert add_space_before_dialogue_quote('＊"skill aktif"') == '＊ "skill aktif"'
    assert (
        add_space_before_dialogue_quote(r'\C[1]Alice"aku pergi"\C[0]')
        == r'\C[1]Alice "aku pergi"\C[0]'
    )
    assert add_space_before_dialogue_quote('"Halo" kata dia.') == '"Halo" kata dia.'

    ja_editor = PostEditor(source_lang="ja")
    assert (
        ja_editor.postedit(
            'Alice"aku pergi sekarang."',
            source_text="アリス「今行くよ。」",
            bucket="DIALOGUE",
        )
        == 'Alice "Aku pergi sekarang."'
    )


def test_a2_ai_translator_ja_full_capitalizes_pa_and_spaces_speaker_quotes() -> None:
    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="test-model",
        base_url="http://127.0.0.1:1234/v1",
        api_key=SecretStr("sk-test-123456"),
    )
    items = [
        TranslationItem(unit_id="u1", source_text="パ「すごく驚いたよ。」", bucket="DIALOGUE"),
        TranslationItem(unit_id="u2", source_text="パ「もう終わったよ。」", bucket="DIALOGUE"),
        TranslationItem(unit_id="u3", source_text="アリス「今行くよ。」", bucket="DIALOGUE"),
        TranslationItem(unit_id="u4", source_text="パ「……わからない。」", bucket="DIALOGUE"),
    ]
    jsonl_body = "\n".join(
        [
            json.dumps({"id": 0, "text": '"aku sangat terkejut."'}),
            json.dumps({"id": 1, "text": '"sudah selesai."'}),
            json.dumps({"id": 2, "text": 'Alice"aku pergi sekarang."'}),
            json.dumps({"id": 3, "text": '"... tidak tahu."'}),
        ]
    )

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"content": jsonl_body},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 50, "completion_tokens": 50},
            },
        )

    async def run() -> dict[str, str]:
        async with AITranslator(
            cfg,
            transport=httpx.MockTransport(handler),
            source_lang="ja",
        ) as tr:
            res = await tr.translate_batch(items)
            return {r.unit_id: r.translated_text for r in res.results}

    out = asyncio.run(run())
    assert out["u1"] == 'Pa: "Aku sangat terkejut."'
    assert out["u2"] == 'Pa: "Sudah selesai."'
    assert out["u3"] == 'Alice "Aku pergi sekarang."'
    assert out["u4"] == 'Pa: "... tidak tahu."'


# A3: QA polarity inversion detector, parity, and auto-repair wiring


def test_a3_qa_polarity_inversion_detects_run6_and_guards_false_positives() -> None:
    def _codes(src: str, dst: str, *, source_lang: str = "ja") -> set[str]:
        unit = _make_unit("u_pol", src)
        issues = check_unit_qa(unit, dst, source_lang=source_lang)
        return {i.code for i in issues}

    # Positive Run 6 cases
    assert "qa_polarity_inversion" in _codes("ウナの勝利！", "Una dikalahkan!")
    assert "qa_polarity_inversion" in _codes("大会で優勝した！", "Dia kalah di turnamen!")

    # Guard: JP negation
    assert "qa_polarity_inversion" not in _codes(
        "勝利できなかった！", "Kita dikalahkan karena tidak bisa."
    )
    assert "qa_polarity_inversion" not in _codes("優勝を逃した！", "Dia kalah di babak akhir!")

    # Guard: ID negation
    assert "qa_polarity_inversion" not in _codes("勝利し続けた。", "Dia tidak pernah kalah.")
    assert "qa_polarity_inversion" not in _codes("勝利し続けた。", "Dia tak terkalahkan.")

    # Guard: Explicit enemy victory
    assert "qa_polarity_inversion" not in _codes("敵の勝利だ！", "Kita dikalahkan musuh!")

    # Guard: Non-outcome compound nouns
    assert "qa_polarity_inversion" not in _codes("勝利条件を確認せよ。", "Periksa syarat kalah.")
    assert "qa_polarity_inversion" not in _codes("優勝候補に敗れた。", "Dikalahkan kandidat utama.")

    # Guard: Target contains win term
    assert "qa_polarity_inversion" not in _codes(
        "勝利を収めた！", "Meraih kemenangan meski hampir kalah!"
    )

    # Guard: EN source is excluded
    assert "qa_polarity_inversion" not in _codes("Victory!", "Dikalahkan!", source_lang="en")


def test_a3_qa_polarity_inversion_parity_and_auto_repair_wiring(tmp_path: Path) -> None:
    assert "qa_polarity_inversion" in get_args(QAFlagCode)
    assert QA_FLAG_SEVERITY["qa_polarity_inversion"] == "high"
    assert "qa_polarity_inversion" in QA_FLAG_LABELS
    assert "qa_polarity_inversion" in _QA_RETRY_CODES
    assert "qa_polarity_inversion" in _CRITICAL_REPAIR_QA_CODES
    assert "qa_polarity_inversion" in _UNIVERSAL_CRITICAL_QA_CODES

    unit = _make_unit("u_pol", "ウナの勝利！")
    parsed = _make_parsed(tmp_path, [unit])
    qa_report = run_qa(parsed, {"u_pol": "Una dikalahkan!"}, source_lang="ja")
    assert "qa_polarity_inversion" in qa_report.unit_flags.get("u_pol", ())
    cache = TranslationCache(tmp_path / "cache.sqlite")
    try:
        cache.create_job(
            job_id="job_pol",
            project_root=tmp_path,
            mode="hybrid",
            provider="openai_compat",
            model_id="test-model",
            config={},
            total_units=1,
        )
        ckey = build_cache_key(
            mode="hybrid",
            provider="free_google",
            model_id="google",
            prompt_ver="v1",
            glossary_hash="none",
            pronoun_matrix_hash="none",
            style_guide_hash="none",
            speaker_id=unit.speaker,
            context_bucket=unit.bucket,
            normalized_source=unit.source_text,
            source_lang="ja",
        )
        cache.upsert_translations(
            [
                CacheEntry(
                    cache_key=ckey,
                    source_hash=hash_source_text(unit.source_text),
                    context_bucket=unit.bucket,
                    speaker_id=unit.speaker,
                    mode="hybrid",
                    provider="free_google",
                    model_id="google",
                    source_text=unit.source_text,
                    translated_text="Una dikalahkan!",
                    origin="draft_mt",
                    source_lang="ja",
                )
            ]
        )
        cache.register_job_units(
            "job_pol",
            [
                UnitProgressRecord(
                    job_id="job_pol",
                    unit_id="u_pol",
                    file_name="Map001.json",
                    status="translated",
                    cache_key=ckey,
                )
            ],
        )
        candidates = select_repair_candidates(
            parsed,
            cache,
            job_id="job_pol",
            source_lang="ja",
            qa_report=qa_report,
            winner_tiers={"u_pol": "mt"},
            config=AutoRepairConfig(enabled=True, budget_ratio=1.0, budget_cap=10),
        )
    finally:
        cache.close()
    assert len(candidates) == 1
    assert candidates[0].unit.unit_id == "u_pol"
    prompt = _build_repair_user_prompt(candidates[0], source_lang="ja")
    assert "qa_polarity_inversion" in prompt
    assert "victory" in prompt.lower() or "menang" in prompt.lower()


# A4: Skills.json short phrases, MV BATTLE_LOG leading space, and SCROLL shield


def test_a4_skills_message1_short_phrases_and_mv_battle_log_leading_space() -> None:
    sp = ShortPhraseDict(source_lang="ja")
    for phrase in ("は身を守っている。", "は逃げてしまった。", "は様子を見ている。"):
        hit = sp.lookup(phrase, "BATTLE_LOG")
        assert hit is not None and hit.startswith(" "), f"Missing/unspaced hit for {phrase!r}"
        assert validate_translation(phrase, hit, bucket="BATTLE_LOG", source_lang="ja").valid

        mz_hit = sp.lookup(f"%1{phrase}", "BATTLE_LOG")
        assert mz_hit is not None and mz_hit.startswith("%1 ")

    # Leading space in source must NOT produce double space.
    st_spaced = normalize_for_translation(
        " は身を守っている。", bucket="BATTLE_LOG", source_lang="ja"
    )
    hit_guard = sp.lookup(st_spaced.normalized_body, "BATTLE_LOG")
    assert hit_guard is not None
    restored_spaced = restore_normalization(hit_guard, st_spaced, preserve_leading_space=True)
    assert restored_spaced.startswith(" ") and not restored_spaced.startswith("  ")

    items = [
        TranslationItem(
            unit_id="Skills:2:message1",
            source_text="は身を守っている。",
            bucket="BATTLE_LOG",
            file_name="Skills.json",
        ),
        TranslationItem(
            unit_id="Skills:6:message1",
            source_text="は逃げてしまった。",
            bucket="BATTLE_LOG",
            file_name="Skills.json",
        ),
        TranslationItem(
            unit_id="Skills:7:message1",
            source_text="は様子を見ている。",
            bucket="BATTLE_LOG",
            file_name="Skills.json",
        ),
    ]

    def forbid_network(_req: httpx.Request) -> httpx.Response:
        raise AssertionError("Should resolve via short_phrases_id.json without network")

    async def run_both() -> tuple[dict[str, str], dict[str, str]]:
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(forbid_network),
            source_lang="ja",
        ) as free_tr:
            free_res = await free_tr.translate_batch(items)

        cfg = AIProviderConfig(
            provider="openai_compat",
            model_id="test-model",
            base_url="http://127.0.0.1:1234/v1",
            api_key=SecretStr("sk-test-123456"),
        )
        async with AITranslator(
            cfg,
            transport=httpx.MockTransport(forbid_network),
            source_lang="ja",
        ) as ai_tr:
            ai_res = await ai_tr.translate_batch(items)

        assert all(not r.quarantined for r in free_res.results)
        assert all(not r.quarantined for r in ai_res.results)
        return (
            {r.unit_id: r.translated_text for r in free_res.results},
            {r.unit_id: r.translated_text for r in ai_res.results},
        )

    free_out, ai_out = asyncio.run(run_both())
    for uid in ("Skills:2:message1", "Skills:6:message1", "Skills:7:message1"):
        assert free_out[uid].startswith(" ") and not free_out[uid].startswith("  ")
        assert ai_out[uid].startswith(" ") and not ai_out[uid].startswith("  ")


def test_a4_shield_protects_tsukuru_longest_first_and_notion_strictly_ja_scroll() -> None:
    # RPGツクール longest-match-first -> RPG Maker (never "RPG RPG Maker")
    p_rpg = shield_text("RPGツクールMZ製", mode="free_html", source_lang="ja", bucket="SCROLL")
    assert "ツクール" not in p_rpg.masked_text
    restored_rpg = unshield_text(p_rpg.masked_text, p_rpg)
    assert "RPG Maker" in restored_rpg
    assert "RPG RPG Maker" not in restored_rpg
    assert "MZ" in restored_rpg

    # Bare ツクール2003 -> RPG Maker + 2003
    p_2003 = shield_text("ツクール2003", mode="free_html", source_lang="ja", bucket="SCROLL")
    assert "ツクール" not in p_2003.masked_text
    restored_2003 = unshield_text(p_2003.masked_text, p_2003)
    assert "RPG Maker" in restored_2003 and "2003" in restored_2003

    # Notion protected strictly in source_lang="ja" + bucket="SCROLL" (case-sensitive)
    p_notion = shield_text("工程管理：Notion", mode="free_html", source_lang="ja", bucket="SCROLL")
    assert "Notion" not in p_notion.masked_text
    assert "Notion" in unshield_text(p_notion.masked_text, p_notion)

    # Guard: NOT masked in DIALOGUE, NOT masked in EN, NOT masked when lowercase
    p_dlg = shield_text("工程管理：Notion", mode="free_html", source_lang="ja", bucket="DIALOGUE")
    assert "Notion" in p_dlg.masked_text

    p_en = shield_text("Notion", mode="free_html", source_lang="en", bucket="SCROLL")
    assert "Notion" in p_en.masked_text

    p_lower = shield_text("strange notion", mode="free_html", source_lang="ja", bucket="SCROLL")
    assert "notion" in p_lower.masked_text


def test_a_microfix_mv_battle_log_percent1_skill_preserves_leading_space() -> None:
    from lokarpg.core.shield import needs_ja_mv_battle_leading_space

    assert needs_ja_mv_battle_leading_space("は%1を唱えた！", bucket="BATTLE_LOG", source_lang="ja")
    assert needs_ja_mv_battle_leading_space("は%1を使った！", bucket="BATTLE_LOG", source_lang="ja")
    assert not needs_ja_mv_battle_leading_space(
        "%1は身を守っている。", bucket="BATTLE_LOG", source_lang="ja"
    )
    assert not needs_ja_mv_battle_leading_space(
        "%1は%2を唱えた！", bucket="BATTLE_LOG", source_lang="ja"
    )

    state = normalize_for_translation("は%1を唱えた！", bucket="BATTLE_LOG", source_lang="ja")
    hit = ShortPhraseDict(source_lang="ja").lookup(state.normalized_body, "BATTLE_LOG")
    assert hit == " merapal %1!"
    restored = restore_normalization(
        hit,
        state,
        preserve_leading_space=needs_ja_mv_battle_leading_space(
            "は%1を唱えた！", bucket="BATTLE_LOG", source_lang="ja"
        ),
    )
    assert restored == " merapal %1!"


def test_a_microfix_postedit_protected_actor_quote_and_en_isolation() -> None:
    ja_editor = PostEditor(source_lang="ja")
    assert (
        ja_editor.postedit(
            'Alice"aku pergi."',
            source_text="アリス「今行くよ。」",
            protected_terms=("Alice",),
            bucket="DIALOGUE",
        )
        == 'Alice "Aku pergi."'
    )

    en_editor = PostEditor(source_lang="en")
    assert en_editor.postedit('Hero"s sword "glows"', bucket="DIALOGUE") == 'Hero"s sword "glows"'


def test_a_microfix_profiler_duplicate_spaced_actor_preserves_valid_romanization(
    tmp_path: Path,
) -> None:
    units = [_make_unit("u1", "夜川涼巳と夜川 涼巳")]
    parsed = _make_parsed(tmp_path, units, actors=("夜川涼巳",))
    raw_resp = json.dumps(
        {
            "genre_and_tone": "Modern RPG",
            "glossary_entries": [
                {
                    "term": "夜川涼巳",
                    "target": "Yorukawa Suzumi",
                    "mode": "translate",
                    "confidence": "high",
                    "category": "Actors",
                },
                {
                    "term": "夜川 涼巳",
                    "target": "夜川 涼巳",
                    "mode": "keep",
                    "confidence": "low",
                    "category": "Actors",
                },
            ],
        }
    )
    prof = _parse_profiler_response(raw_resp, parsed, source_lang="ja")
    assert prof.glossary["夜川涼巳"].target == "Yorukawa Suzumi"
    assert prof.glossary["夜川涼巳"].mode == "translate"
    assert "夜川 涼巳" not in prof.glossary


def test_a_microfix_qa_polarity_inversion_fp_fn_edge_cases() -> None:
    def _codes(src: str, dst: str) -> set[str]:
        return {i.code for i in check_unit_qa(_make_unit("u_pol2", src), dst, source_lang="ja")}

    # FN fixed: kekalahan must be caught
    assert "qa_polarity_inversion" in _codes("ウナの勝利！", "Una mengalami kekalahan!")

    # FPs fixed: enemy with が, concession 君/お前/あなた, jangan sampai kalah, 諦め, 勝利ポーズ
    assert "qa_polarity_inversion" not in _codes("敵が勝利した！", "Kita dikalahkan musuh!")
    assert "qa_polarity_inversion" not in _codes("君の勝利だ…", "Aku kalah...")
    assert "qa_polarity_inversion" not in _codes("お前の勝利だ。", "Aku kalah.")
    assert "qa_polarity_inversion" not in _codes(
        "優勝を目指す！", "Jangan sampai kalah demi gelar itu!"
    )
    assert "qa_polarity_inversion" not in _codes("勝利を諦めた。", "Menyerah dan kalah.")
    assert "qa_polarity_inversion" not in _codes("勝利ポーズ", "Pose kalah")


def test_a_microfix_recurring_no_phrase_excludes_hiragana_pronouns(tmp_path: Path) -> None:
    units = [
        _make_unit(
            "m1_1",
            "あなたのランクが上がった。みんなのコマンダーはいにしえのバックルームにいる。",
            file_name="Map001.json",
        ),
        _make_unit(
            "m1_2",
            "あなたのランクを確認しよう。みんなのコマンダーだ。",
            file_name="Map001.json",
        ),
        _make_unit(
            "m2_1",
            "あなたのランクは最高だ！みんなのコマンダーがいにしえのバックルームへ向かう。",
            file_name="Map002.json",
        ),
        _make_unit(
            "m2_2",
            "いにしえのバックルームで戦おう。",
            file_name="Map002.json",
        ),
    ]
    parsed = _make_parsed(tmp_path, units)
    recurring = _extract_recurring_ja_dialogue_terms(parsed, set())
    assert "いにしえのバックルーム" in recurring
    assert "あなたのランク" not in recurring
    assert "みんなのコマンダー" not in recurring
