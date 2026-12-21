"""Unit tests for Phase 2 JP -> ID support across translators, profiler, and Web UI."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx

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
from lokarpg.translators.ai_client import AIProviderConfig
from lokarpg.translators.ai_translator import (
    _INDONESIAN_PRAGMATIC_RULES,
    AITranslator,
    _GlossaryIndex,
    filter_batch_glossary,
    translation_items_from_parsed,
)
from lokarpg.translators.free_google import (
    BaseFreeTranslator,
    ShortPhraseDict,
    _chunk_by_char_budget,
)
from lokarpg.translators.profiler import (
    GameStyleProfiler,
    _build_profiler_prompts,
    build_profiler_sample,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_parsed(
    units: list[TextUnit], db_terms: dict[str, tuple[str, ...]] | None = None
) -> ParsedProject:
    db = DatabaseTerms(terms_by_table=db_terms or {})
    profile = ProjectProfile(
        project_root=Path("/tmp/game"),
        app_root=Path("/tmp/game/www"),
        data_dir=Path("/tmp/game/www/data"),
        game_title="テストRPG",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=db,
    )
    return ParsedProject(profile=profile, logic_scan=LogicScanReport(), units=units)


def _make_unit(
    uid: str, text: str, speaker: str = "勇者", file_name: str = "Map001.json"
) -> TextUnit:
    return TextUnit(
        unit_id=uid,
        file_name=file_name,
        location=f"events/1/pages/0/list/{uid}",
        bucket="DIALOGUE",
        speaker=speaker,
        source_text=text,
    )


def _make_ai_config() -> AIProviderConfig:
    return AIProviderConfig(provider="gemini", model_id="gemini-2.5-flash", api_key="test-key")


class TestGlossaryIndexCJK:
    def test_longest_match_first_kanji(self) -> None:
        glossary = {
            "魔王": GlossaryTerm(target="Raja Iblis", mode="keep", category="custom"),
            "大魔王": GlossaryTerm(target="Raja Iblis Agung", mode="keep", category="custom"),
        }
        idx = _GlossaryIndex.from_glossary(glossary)
        matched = idx.match_keys(["大魔王が降臨した。"])
        assert "大魔王" in matched
        assert "魔王" not in matched

    def test_katakana_boundary_blocks_partial_but_allows_ascii_prefix(self) -> None:
        glossary = {
            "ポーション": GlossaryTerm(target="Ramuan", mode="translate", category="Items"),
        }
        idx = _GlossaryIndex.from_glossary(glossary)
        assert idx.match_keys(["ハイポーションを飲んだ"]) == set()
        assert idx.match_keys(["HPポーションを飲んだ"]) == {"ポーション"}
        assert idx.match_keys(["ポーションを使った"]) == {"ポーション"}

    def test_ascii_boundary_blocks_partial_word(self) -> None:
        glossary = {
            "HP": GlossaryTerm(target="HP", mode="keep", category="custom"),
        }
        idx = _GlossaryIndex.from_glossary(glossary)
        assert idx.match_keys(["HTTPS接続を確認"]) == set()
        assert idx.match_keys(["HPが足りない"]) == {"HP"}

    def test_skips_protected_escape_placeholders(self) -> None:
        glossary = {
            "魔王": GlossaryTerm(target="Raja Iblis", mode="keep", category="custom"),
        }
        idx = _GlossaryIndex.from_glossary(glossary)
        assert idx.match_keys([r"\N[1]のテスト<魔王>"]) == set()
        assert idx.match_keys([r"\C[2]魔王\C[0]が来た"]) == {"魔王"}

    def test_en_regression_and_nfkc_lookup(self) -> None:
        glossary = {
            "Iron Sword": GlossaryTerm(target="Pedang Besi", mode="translate", category="Weapons"),
            "ポーション": GlossaryTerm(target="Ramuan", mode="translate", category="Items"),
        }
        matched = filter_batch_glossary(glossary, ["He swung the Iron Sword.", "ﾎﾟｰｼｮﾝを使う"])
        assert set(matched) == {"Iron Sword", "ポーション"}

    def test_translation_items_from_parsed_matches_ja_actor_inside_sentence(self) -> None:
        unit = _make_unit("u1", "大魔王がアリスを呼んだ。")
        parsed = _make_parsed(
            [unit],
            db_terms={"Actors": ("アリス",), "Enemies": ("魔王", "大魔王")},
        )
        items = translation_items_from_parsed(parsed)
        assert len(items) == 1
        assert "アリス" in items[0].protected_terms
        assert "大魔王" in items[0].protected_terms
        assert "魔王" not in items[0].protected_terms


class TestAITranslatorPhase2:
    def test_translate_does_not_skip_pure_ja_text(self) -> None:
        captured_system_prompts: list[str] = []

        def _handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content.decode("utf-8"))
            sys_inst = payload.get("systemInstruction", {}).get("parts", [{}])[0].get("text", "")
            captured_system_prompts.append(sys_inst)
            body = {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {"translations": [{"id": 0, "text": "Selamat pagi!"}]}
                                    )
                                }
                            ]
                        },
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 10},
            }
            return httpx.Response(200, json=body)

        tr = AITranslator(
            _make_ai_config(),
            transport=httpx.MockTransport(_handler),
            source_lang="ja",
            use_short_phrases=False,
        )
        item = TranslationItem(
            unit_id="u1",
            source_text="おはよう！",
            bucket="DIALOGUE",
            speaker="アリス",
            file_name="Map001.json",
            event_id="e1",
        )
        batch = asyncio.run(tr.translate_batch([item]))
        assert batch.results[0].translated_text == "Selamat pagi!"
        assert len(captured_system_prompts) == 1
        assert "Japanese" in captured_system_prompts[0] or "JA->ID" in captured_system_prompts[0]

    def test_build_prompts_preserves_en_and_switches_ja(self) -> None:
        from lokarpg.core.shield import normalize_for_translation, shield_text
        from lokarpg.translators.ai_translator import _PreparedItem

        item_en = TranslationItem(
            unit_id="e1",
            source_text="Good morning!",
            bucket="DIALOGUE",
            speaker="Alice",
            file_name="Map001.json",
            event_id="ev1",
        )
        prep_en = _PreparedItem(
            index=0,
            item=item_en,
            state=normalize_for_translation(
                item_en.source_text, bucket=item_en.bucket, source_lang="en"
            ),
        )
        payload_en = shield_text(prep_en.state.normalized_body, mode="ai", normalize=False)
        tr_en = AITranslator(_make_ai_config(), source_lang="en", use_short_phrases=False)
        sys_en, _ = tr_en._build_prompts(
            [prep_en], [payload_en], fmt="json_schema", prev_context=(), next_context=()
        )
        assert "You are an expert EN->ID RPG localizer." in sys_en
        assert _INDONESIAN_PRAGMATIC_RULES in sys_en

        sys_en_plain, _ = tr_en._build_prompts(
            [prep_en], [payload_en], fmt="plain_text", prev_context=(), next_context=()
        )
        assert "Translate the English RPG line to Indonesian" in sys_en_plain

        item_ja = TranslationItem(
            unit_id="j1",
            source_text="おはようございます。",
            bucket="DIALOGUE",
            speaker="アリス",
            file_name="Map001.json",
            event_id="ev1",
        )
        prep_ja = _PreparedItem(
            index=0,
            item=item_ja,
            state=normalize_for_translation(
                item_ja.source_text, bucket=item_ja.bucket, source_lang="ja"
            ),
        )
        payload_ja = shield_text(prep_ja.state.normalized_body, mode="ai", normalize=False)
        tr_ja = AITranslator(_make_ai_config(), source_lang="ja", use_short_phrases=False)
        sys_ja, _ = tr_ja._build_prompts(
            [prep_ja], [payload_ja], fmt="json_schema", prev_context=(), next_context=()
        )
        assert "You are an expert JA->ID RPG localizer." in sys_ja
        assert "EN->ID" not in sys_ja
        assert "pro-drop" in sys_ja.lower() or "subjek" in sys_ja.lower()
        assert "keigo" in sys_ja.lower() or "teineigo" in sys_ja.lower()
        assert len(sys_ja) <= len(sys_en)
        assert 3700 <= len(sys_ja) <= 4200
        for required_term in (
            "daring->online",
            "luring->offline",
            "swafoto->selfie",
            "gawai",
            "telepon genggam",
            "surel",
            "pranala->link",
            "tetikus->mouse",
            "papan ketik->keyboard",
            "kelekatan",
            "baal",
            "selerang",
            "tetemu",
            "ya/oh tuhanku",
            "bener2",
            "90-an",
            "di-ghosting",
            "vibes-nya",
            "kayak",
            "kaya",
            "kami",
            "kita",
            "tier_1_sopan_santai",
            "tier_2_santai_natural",
            "tier_3_sangat_gaul",
        ):
            assert required_term in sys_ja.lower(), f"Missing {required_term!r} in JA prompt"

        sys_ja_jsonl, _ = tr_ja._build_prompts(
            [prep_ja], [payload_ja], fmt="jsonl", prev_context=(), next_context=()
        )
        sys_en_jsonl, _ = tr_en._build_prompts(
            [prep_en], [payload_en], fmt="jsonl", prev_context=(), next_context=()
        )
        assert len(sys_ja_jsonl) <= len(sys_en_jsonl)

        sys_ja_plain, _ = tr_ja._build_prompts(
            [prep_ja], [payload_ja], fmt="plain_text", prev_context=(), next_context=()
        )
        assert "Translate the Japanese RPG line to natural Indonesian" in sys_ja_plain
        assert len(sys_ja_plain) <= len(sys_en_plain)

    def test_effective_prompt_ver_busts_jp_only(self) -> None:
        tr_en = AITranslator(_make_ai_config(), source_lang="en", use_short_phrases=False)
        tr_en_reg = AITranslator(
            _make_ai_config(), source_lang="en", register="santai", use_short_phrases=False
        )
        tr_ja = AITranslator(_make_ai_config(), source_lang="ja", use_short_phrases=False)
        tr_ja_reg = AITranslator(
            _make_ai_config(), source_lang="ja", register="santai", use_short_phrases=False
        )
        assert tr_en.effective_prompt_ver == "v1"
        assert tr_en_reg.effective_prompt_ver == "v1:santai"
        assert tr_ja.effective_prompt_ver == "v1:jp2"
        assert tr_ja_reg.effective_prompt_ver == "v1:santai:jp2"

    def test_keep_terms_not_dropped_by_common_english_filter_for_ja(self) -> None:
        style = GameStyleProfile(
            version=1,
            game_title="テストRPG",
            genre_and_tone="Fantasy",
            glossary={
                "Item": GlossaryTerm(target="Item", mode="keep", category="Items"),
                "勇者": GlossaryTerm(target="勇者", mode="keep", category="Actors"),
            },
        )
        idx = _GlossaryIndex.from_glossary(style.glossary, source_lang="ja")
        assert "勇者" in idx.protectable_keep_terms


class TestProfilerPhase2:
    def test_profiler_accepts_source_lang_and_samples_ja(self) -> None:
        units = [
            _make_unit("u1", "あ……", speaker="勇者"),
            _make_unit("u2", "俺に任せろ、行くぞ！", speaker="勇者"),
            _make_unit("u3", "お待たせいたしました。ご案内します。", speaker="メイド"),
            _make_unit("u4", "うむ。", speaker="メイド"),
            _make_unit("u5", "はい。", speaker="村人"),
            _make_unit("u6", "村の東に洞窟があるんじゃ。", speaker="村人"),
        ]
        parsed = _make_parsed(units, db_terms={"Actors": ("アリス",), "Items": ("薬草", "鍵")})
        profiler = GameStyleProfiler(_make_ai_config(), source_lang="ja")
        assert profiler.source_lang == "ja"

        sample = build_profiler_sample(parsed, max_samples=4, source_lang="ja")
        assert len(sample) == 4
        picked_texts = {u.source_text for u in sample}
        assert "俺に任せろ、行くぞ！" in picked_texts
        assert "お待たせいたしました。ご案内します。" in picked_texts

        sys_p, user_p = _build_profiler_prompts(
            parsed, sample, {"勇者": 2, "メイド": 2, "村人": 2}, source_lang="ja"
        )
        assert "Japanese" in sys_p
        assert "薬草" in sys_p
        assert "鍵" in sys_p
        payload = json.loads(user_p)
        assert "薬草" in payload["database_terms"]["Items"]


class TestFreeGooglePhase2:
    def test_chunk_by_char_budget_en_and_ja(self) -> None:
        en_items = ["a" * 100] * 25
        en_chunks = _chunk_by_char_budget(en_items, max_chars=2000, max_items=25)
        assert len(en_chunks) == 2

        ja_items = ["あ" * 100] * 10
        ja_chunks = _chunk_by_char_budget(ja_items, max_chars=650, max_items=15)
        assert all(sum(len(s) for s in ch) <= 650 for ch in ja_chunks)
        assert len(ja_chunks) == 2

        ja_url_items = ["あ" * 200] * 4
        ja_url_chunks = _chunk_by_char_budget(
            ja_url_items, max_chars=650, max_items=15, max_encoded_bytes=5500
        )
        assert len(ja_url_chunks) >= 2

        # BaseFreeTranslator selects tighter JA defaults.
        tr_ja = BaseFreeTranslator(source_lang="ja")
        assert tr_ja.max_batch_chars == 650
        assert tr_ja.max_batch_items == 15

        tr_en = BaseFreeTranslator(source_lang="en")
        assert tr_en.max_batch_chars == 2000
        assert tr_en.max_batch_items == 25

    def test_ja_short_phrases_loaded_and_excludes_ambiguous_words(self) -> None:
        ja_dict = ShortPhraseDict(source_lang="ja")
        assert ja_dict.lookup("はい", "CHOICE") == "Ya"
        assert ja_dict.lookup("いいえ", "CHOICE") == "Tidak"
        assert ja_dict.lookup("セーブ", "UI_MENU") is not None
        assert ja_dict.lookup("戦う", "UI_MENU") is not None
        assert ja_dict.lookup("了解！", "DIALOGUE") is not None

        ambiguous = (
            "いいよ",
            "大丈夫",
            "いいです",
            "結構です",
            "ちょっと",
            "そう",
            "なに",
            "何",
            "すごい",
            "なるほど",
            "すみません",
        )
        for word in ambiguous:
            assert ja_dict.lookup(word, "DIALOGUE") is None
            assert ja_dict.lookup(word, "CHOICE") is None
            assert ja_dict.lookup(word, "UI_MENU") is None

        en_dict = ShortPhraseDict(source_lang="en")
        assert en_dict.lookup("Yes", "CHOICE") == "Ya"


class TestWebUIPhase2:
    def test_index_html_enables_jp_and_keeps_cn_disabled(self) -> None:
        html_text = (REPO_ROOT / "src/lokarpg/web/templates/index.html").read_text(encoding="utf-8")
        assert 'data-lang-slot="jp-id" aria-pressed="false" aria-disabled="true"' not in html_text
        assert 'data-lang-slot="jp-id"' in html_text
        assert 'data-lang-slot="cn-id" aria-pressed="false" aria-disabled="true"' in html_text

    def test_app_js_no_hardcoded_en_and_sends_source_lang(self) -> None:
        js_text = (REPO_ROOT / "src/lokarpg/web/static/app.js").read_text(encoding="utf-8")
        assert 'sourceLanguage: "en"' not in js_text
        assert "body.source_lang" in js_text
        assert "detected_source_lang" in js_text
        assert "chromeTranslatorCache" in js_text


class TestPhase2BFixes:
    def test_resume_job_guards_source_lang_mutation_and_checks_override(self) -> None:
        from types import SimpleNamespace

        from lokarpg.web.job_manager import JobConflictError, JobManager

        mgr = JobManager(transport=httpx.MockTransport(lambda req: httpx.Response(200)))
        ws_summary = SimpleNamespace(detected_source_lang="en")
        ws = SimpleNamespace(summary=ws_summary)

        running_job = SimpleNamespace(
            job_id="job-run",
            source_lang="en",
            resolved_source_lang="en",
            workspace=ws,
            snapshot=SimpleNamespace(status="running"),
        )
        mgr._jobs["job-run"] = running_job  # type: ignore[assignment]
        try:
            mgr.resume_job("job-run", source_lang="ja")
        except JobConflictError:
            pass
        else:
            raise AssertionError(
                "Expected JobConflictError when overriding source_lang on running job"
            )
        assert running_job.source_lang == "en"
        assert running_job.resolved_source_lang == "en"

        done_job = SimpleNamespace(
            job_id="job-done",
            source_lang="en",
            resolved_source_lang="en",
            workspace=ws,
            snapshot=SimpleNamespace(status="completed"),
        )
        mgr._jobs["job-done"] = done_job  # type: ignore[assignment]
        try:
            mgr.resume_job("job-done", source_lang="ja")
        except JobConflictError:
            pass
        else:
            raise AssertionError("Expected JobConflictError when resuming completed job")
        assert done_job.source_lang == "en"
        assert done_job.resolved_source_lang == "en"

    def test_ja_gtx_split_preserves_newlines_when_endpoint_strips(self) -> None:
        from lokarpg.translators.free_google import FreeGoogleTranslator

        def _gtx_strip_handler(request: httpx.Request) -> httpx.Response:
            q = request.url.params.get("q", "").strip()
            return httpx.Response(200, json=[[[f"ID:{q[:6]}", q]]])

        async def _run() -> list[str | None]:
            async with FreeGoogleTranslator(
                transport=httpx.MockTransport(_gtx_strip_handler),
                source_lang="ja",
            ) as tr:
                long_text = ("あ" * 120) + "。\n" + ("い" * 120) + "。"
                return await tr._fallback_chunk_to_gtx([long_text], fmt="text", stats={})

        out = asyncio.run(_run())
        assert len(out) == 1 and out[0] is not None
        assert "\n" in out[0]
        assert out[0].count("\n") == 1

    def test_cli_passes_source_ja_to_game_style_profiler(self, tmp_path: Path) -> None:
        from unittest.mock import patch

        from lokarpg import cli
        from lokarpg.translators.profiler import GameStyleProfiler

        data_dir = tmp_path / "www" / "data"
        data_dir.mkdir(parents=True)
        (data_dir / "System.json").write_text(
            json.dumps({"gameTitle": "テストJP", "currencyUnit": "G"}),
            encoding="utf-8",
        )
        (data_dir / "Actors.json").write_text(json.dumps([None]), encoding="utf-8")
        (data_dir / "Classes.json").write_text(json.dumps([None]), encoding="utf-8")
        (data_dir / "Skills.json").write_text(json.dumps([None]), encoding="utf-8")
        (data_dir / "Items.json").write_text(json.dumps([None]), encoding="utf-8")
        (data_dir / "Weapons.json").write_text(json.dumps([None]), encoding="utf-8")
        (data_dir / "Armors.json").write_text(json.dumps([None]), encoding="utf-8")
        (data_dir / "Enemies.json").write_text(json.dumps([None]), encoding="utf-8")
        (data_dir / "Troops.json").write_text(json.dumps([None]), encoding="utf-8")
        (data_dir / "States.json").write_text(json.dumps([None]), encoding="utf-8")
        (data_dir / "MapInfos.json").write_text(
            json.dumps([None, {"id": 1, "name": "村", "parentId": 0, "order": 1}]),
            encoding="utf-8",
        )
        (data_dir / "Map001.json").write_text(
            json.dumps(
                {
                    "displayName": "村",
                    "events": [
                        None,
                        {
                            "id": 1,
                            "name": "EV001",
                            "pages": [
                                {
                                    "list": [
                                        {
                                            "code": 101,
                                            "indent": 0,
                                            "parameters": ["", 0, 0, 2],
                                        },
                                        {
                                            "code": 401,
                                            "indent": 0,
                                            "parameters": ["おはよう！"],
                                        },
                                        {"code": 0, "indent": 0, "parameters": []},
                                    ]
                                }
                            ],
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )

        captured_langs: list[str] = []
        orig_init = GameStyleProfiler.__init__

        def _spy_init(self: GameStyleProfiler, *a: object, **kw: object) -> None:
            orig_init(self, *a, **kw)  # type: ignore[arg-type]
            captured_langs.append(self.source_lang)

        def _handler(request: httpx.Request) -> httpx.Response:
            body_text = json.dumps(
                {
                    "genre_and_tone": "Fantasy",
                    "default_casualness_tier": "tier_2_santai_natural",
                    "genre_guard": "",
                    "pronoun_entries": [],
                    "glossary_entries": [],
                }
            )
            if "genre_and_tone" in request.content.decode("utf-8", errors="ignore"):
                resp_text = body_text
            else:
                resp_text = json.dumps({"translations": [{"id": 0, "text": "Selamat pagi!"}]})
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "content": {"parts": [{"text": resp_text}]},
                            "finishReason": "STOP",
                        }
                    ],
                    "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 5},
                },
            )

        args = cli.build_parser().parse_args(
            [
                "translate",
                str(tmp_path),
                "--mode",
                "ai",
                "--provider",
                "gemini",
                "--source",
                "ja",
                "--no-color",
                "--quiet",
                "--no-progress",
            ]
        )
        with (
            patch.object(GameStyleProfiler, "__init__", _spy_init),
            patch.dict("os.environ", {"GEMINI_API_KEY": "test-key"}, clear=False),
        ):
            asyncio.run(cli._run_translate_async(args, transport=httpx.MockTransport(_handler)))
        assert captured_langs == ["ja"]
