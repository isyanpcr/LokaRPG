"""Wave C TDD regressions for DELCA TRIGGER (JP->ID) localization fixes."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import openpyxl
import pytest
from pydantic import SecretStr

from lokarpg.core.builder import export_review_xlsx, resolve_cached_translations
from lokarpg.core.cache import TranslationCache
from lokarpg.core.models import (
    BatchTranslationResult,
    DatabaseTerms,
    FontInfo,
    GameStyleProfile,
    LogicScanReport,
    ParsedProject,
    PluginFlags,
    ProjectProfile,
    PronounRule,
    TextUnit,
    TranslatedItemResult,
    TranslationItem,
    UnitProgressRecord,
    _normalize_speaker_lookup_keys,
)
from lokarpg.core.qa import _LOANWORDS, audit_hapax_legomena
from lokarpg.core.shield import (
    JA_GENERIC_SPEAKER_ROLES,
    collect_safe_ja_speaker_names,
    is_jp_ellipsis_only_unit,
    needs_ja_mv_battle_leading_space,
    normalize_for_translation,
    resolve_skipped_unit_text,
    restore_normalization,
)
from lokarpg.l10n.en_id.postedit import (
    PostEditor,
    normalize_jp_punctuation_preserving_urls,
)
from lokarpg.translators.ai_client import AIProviderConfig
from lokarpg.translators.ai_translator import (
    _JA_ID_PRAGMATIC_RULES,
    _QA_RETRY_CODES,
    AITranslator,
    _PreparedItem,
)
from lokarpg.translators.free_google import FreeGoogleTranslator, ShortPhraseDict
from lokarpg.translators.profiler import _build_profiler_prompts, _parse_profiler_response


def _instant_clock_and_sleep() -> tuple[list[float], Any, Any]:
    now = [0.0]

    def clock() -> float:
        return now[0]

    async def sleep(sec: float) -> None:
        now[0] += max(0.0, sec)

    return now, clock, sleep


def _make_parsed_project(units: list[TextUnit], *, actors: tuple[str, ...] = ()) -> ParsedProject:
    root = Path("C:/fake/delca")
    profile = ProjectProfile(
        project_root=root,
        app_root=root,
        data_dir=root / "data",
        game_title="DELCA TRIGGER",
        engine="mz",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(
            protected_terms=actors,
            terms_by_table={"Actors": actors} if actors else {},
        ),
    )
    return ParsedProject(profile=profile, logic_scan=LogicScanReport(), units=tuple(units))


def test_wc1_foreign_script_fallback_quarantines_instead_of_orphaning_cache(
    tmp_path: Path,
) -> None:
    """Fallback with foreign script leak must never return quarantined=False without a cache row."""
    cfg = AIProviderConfig(
        provider="deepseek",
        model_id="deepseek-chat",
        api_key=SecretStr("sk-wc1-foreign-12345"),
        output_format="json_schema",
    )
    item = TranslationItem(
        unit_id="Map001.json:ev1:0",
        file_name="Map001.json",
        event_id="ev1",
        source_text="えっと・・・・・・（聞いてたのかよ地獄耳じゃねえか？）",
        bucket="DIALOGUE",
        speaker="デルカ",
    )
    leaked_fb = TranslatedItemResult(
        unit_id=item.unit_id,
        source_text=item.source_text,
        translated_text="Anu... (Jangan-jangan dia dengar? Привет!)",
        origin="ai_cerdas",
        qa_flags=("qa_script_leak",),
    )

    def handler_bad(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="repair failed")

    db_path = tmp_path / "wc1_foreign.db"
    with TranslationCache(db_path) as cache:
        _, clk, slp = _instant_clock_and_sleep()

        async def run_all_paths() -> list[TranslatedItemResult]:
            out: list[TranslatedItemResult] = []
            async with (
                cache.async_writer() as wr,
                AITranslator(
                    cfg,
                    cache=cache,
                    source_lang="ja",
                    qa_retry_enabled=True,
                    use_short_phrases=False,
                    transport=httpx.MockTransport(handler_bad),
                    sleep_fn=slp,
                    clock=clk,
                ) as tr,
            ):
                prep = _PreparedItem(
                    index=0,
                    item=item,
                    state=normalize_for_translation(
                        item.source_text, bucket=item.bucket, source_lang="ja"
                    ),
                )
                res_a: dict[str, TranslatedItemResult] = {}
                await tr._resolve_fallbacks_or_quarantine(
                    [prep],
                    fallback_map={item.unit_id: leaked_fb},
                    writer=wr,
                    results_by_unit=res_a,
                    refused_by_unit={},
                    stats={"quarantined": 0},
                )
                out.append(res_a[item.unit_id])

                from lokarpg.translators.ai_translator import _RepairCandidate

                res_b: dict[str, TranslatedItemResult] = {}
                await tr._finalize_repair_fallbacks(
                    [
                        _RepairCandidate(
                            prep=prep,
                            retry_fmt="json_schema",
                            fail_reason=None,
                            fail_issues=(),
                            feedback=("script leak",),
                            qa_fallback=leaked_fb,
                        )
                    ],
                    writer=wr,
                    results_by_unit=res_b,
                    refused_by_unit={},
                    stats={"quarantined": 0},
                )
                out.append(res_b[item.unit_id])
            return out

        results = asyncio.run(run_all_paths())
        key = AITranslator(cfg, source_lang="ja", use_short_phrases=False)._build_key(item)
        assert cache.get_translation(key) is None
        for res in results:
            assert "qa_script_leak" in res.qa_flags
            assert res.quarantined is True


def test_wc1_cross_speaker_dedup_sibling_with_qa_flag_commits_cache_and_not_pending(
    tmp_path: Path,
) -> None:
    """Cross-speaker dedup sibling with non-quarantined QA flag must not export as pending."""
    cfg = AIProviderConfig(
        provider="deepseek",
        model_id="deepseek-chat",
        api_key=SecretStr("sk-wc1-dedup-12345"),
        output_format="json_schema",
    )
    items = [
        TranslationItem(
            unit_id="Map001.json:ev1:0",
            file_name="Map001.json",
            event_id="ev1",
            source_text="5枚ある。",
            bucket="DIALOGUE",
            speaker="DELCA",
        ),
        TranslationItem(
            unit_id="Map001.json:ev1:1",
            file_name="Map001.json",
            event_id="ev1",
            source_text="5枚ある。",
            bucket="DIALOGUE",
            speaker="KANON",
        ),
    ]
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "content": json.dumps(
                                    {"translations": [{"id": 0, "text": "Ada beberapa lembar."}]}
                                )
                            },
                        }
                    ]
                },
            )
        return httpx.Response(500, text="repair down")

    db_path = tmp_path / "wc1_dedup_export.db"
    with TranslationCache(db_path) as cache:
        _, clk, slp = _instant_clock_and_sleep()

        async def run() -> tuple[BatchTranslationResult, dict[str, str]]:
            async with AITranslator(
                cfg,
                cache=cache,
                source_lang="ja",
                qa_retry_enabled=True,
                use_short_phrases=False,
                transport=httpx.MockTransport(handler),
                sleep_fn=slp,
                clock=clk,
            ) as tr:
                tr._client.max_retries = 0
                batch_res = await tr.translate_batch(items)
                keys = {it.unit_id: tr._build_key(it) for it in items}
                return batch_res, keys

        batch_res, keys = asyncio.run(run())
        assert keys[items[0].unit_id] != keys[items[1].unit_id]
        by_id = {r.unit_id: r for r in batch_res.results}
        assert by_id[items[0].unit_id].quarantined is False
        assert by_id[items[1].unit_id].quarantined is False
        assert "qa_lost_number" in by_id[items[1].unit_id].qa_flags

        cache.create_job(
            "job_wc1",
            "C:/fake/delca",
            mode="hybrid",
            provider=cfg.provider,
            model_id=cfg.model_id,
            config={},
            total_units=2,
        )
        cache.register_job_units(
            "job_wc1",
            [
                UnitProgressRecord(
                    job_id="job_wc1",
                    unit_id=it.unit_id,
                    file_name=it.file_name,
                    cache_key=keys[it.unit_id],
                    status="translated",
                )
                for it in items
            ],
        )

        parsed = _make_parsed_project(
            [
                TextUnit(
                    unit_id=it.unit_id,
                    file_name=it.file_name,
                    location=f"ev1:{idx}",
                    bucket=it.bucket,
                    speaker=it.speaker,
                    source_text=it.source_text,
                )
                for idx, it in enumerate(items)
            ]
        )
        translations, quarantined_items = resolve_cached_translations(
            parsed, cache, job_id="job_wc1", source_lang="ja"
        )
        assert items[0].unit_id in translations
        assert items[1].unit_id in translations
        assert not quarantined_items

        xlsx_path = tmp_path / "review.xlsx"
        export_review_xlsx(parsed, translations, xlsx_path)
        wb = openpyxl.load_workbook(xlsx_path)
        ws = wb["Review"]
        headers = [cell.value for cell in ws[1]]
        status_idx = headers.index("status")
        tr_idx = headers.index("translation_id")
        rows = list(ws.iter_rows(min_row=2, values_only=True))
        assert len(rows) == 2
        for row in rows:
            assert row[status_idx] != "pending"
            assert row[tr_idx] == "Ada beberapa lembar."


def test_wc1_hybrid_ai_worker_falls_back_to_free_mt_for_quarantined_dialogue(
    tmp_path: Path,
) -> None:
    """Hybrid AI worker falls back to Free MT for quarantined DIALOGUE so 0 rows stay pending."""
    from lokarpg.core.models import JobSnapshot
    from lokarpg.web.job_manager import (
        JobManager,
        _HybridBatchSync,
        _JobProgressState,
        _JobTelemetry,
        _ManagedJob,
        _WorkspaceEntry,
    )

    dialogue_item = TranslationItem(
        unit_id="Map001.json:ev9:0",
        file_name="Map001.json",
        event_id="ev9",
        source_text="えっと・・・・・・（聞いてたのかよ地獄耳じゃねえか？）",
        bucket="DIALOGUE",
        speaker="デルカ",
    )
    parsed = _make_parsed_project(
        [
            TextUnit(
                unit_id=dialogue_item.unit_id,
                file_name=dialogue_item.file_name,
                location="ev9:0",
                bucket="DIALOGUE",
                speaker="デルカ",
                source_text=dialogue_item.source_text,
            )
        ]
    )

    class _StubAI:
        async def translate_batch(
            self, items: list[TranslationItem], **_kwargs: Any
        ) -> BatchTranslationResult:
            return BatchTranslationResult(
                results=tuple(
                    TranslatedItemResult(
                        unit_id=it.unit_id,
                        source_text=it.source_text,
                        translated_text=it.source_text,
                        origin="ai_cerdas",
                        qa_flags=("quarantined_fallback_en",),
                        quarantined=True,
                    )
                    for it in items
                ),
                stats={"quarantined": len(items), "cache_hits": 0},
            )

    def free_handler(request: httpx.Request) -> httpx.Response:
        from urllib.parse import parse_qs

        queries = parse_qs(request.content.decode("utf-8"))["q"]
        return httpx.Response(
            200,
            json=["Anu... (Dia dengar ya, tajam banget telinganya?)" for _ in queries],
        )

    db_path = tmp_path / "wc1_hybrid_fb.db"
    with TranslationCache(db_path) as cache:
        _, clk, slp = _instant_clock_and_sleep()
        cache.create_job(
            "job_hyb_fb",
            "C:/fake/delca",
            mode="hybrid",
            provider="deepseek",
            model_id="deepseek-chat",
            config={},
            total_units=1,
        )
        key_for_item = {dialogue_item.unit_id: "ai_orphan_key"}
        cache.register_job_units(
            "job_hyb_fb",
            [
                UnitProgressRecord(
                    job_id="job_hyb_fb",
                    unit_id=dialogue_item.unit_id,
                    file_name=dialogue_item.file_name,
                    cache_key="ai_orphan_key",
                    status="pending",
                )
            ],
        )

        ws_entry = _WorkspaceEntry(
            scan_id="scan1",
            project_root=parsed.profile.project_root,
            profile=parsed.profile,
            parsed=parsed,
            items=(dialogue_item,),
            work_dir=tmp_path,
            db_path=db_path,
            style_profile_path=tmp_path / "style_profile.yaml",
        )
        snap = JobSnapshot(
            job_id="job_hyb_fb",
            scan_id="scan1",
            mode="hybrid",
            provider="deepseek",
            model_id="deepseek-chat",
            status="running",
            total_units=1,
            source_lang="ja",
        )
        job = _ManagedJob(
            workspace=ws_entry,
            snapshot=snap,
            mode="hybrid",
            provider="deepseek",
            model_id="deepseek-chat",
            register=None,
            base_url=None,
            style_profile=None,
            artifact_dir=tmp_path / "artifacts",
            free_engine="google_free",
            resolved_source_lang="ja",
            telemetry=_JobTelemetry(),
        )
        job.pause_event.set()
        jm = JobManager()
        state = _JobProgressState(pending_units=[dialogue_item])
        sync = _HybridBatchSync(progress_lock=asyncio.Lock(), stop_event=asyncio.Event())

        async def run_worker() -> None:
            async with FreeGoogleTranslator(
                cache=cache,
                transport=httpx.MockTransport(free_handler),
                sleep_fn=slp,
                clock=clk,
                source_lang="ja",
            ) as free_tr:
                await jm._hybrid_ai_worker(
                    job,
                    cache,
                    _StubAI(),  # type: ignore[arg-type]
                    [[dialogue_item]],
                    [dialogue_item],
                    state,
                    sync,
                    key_for_item,
                    free_tr=free_tr,
                )

        asyncio.run(run_worker())
        translations, quarantined_items = resolve_cached_translations(
            parsed, cache, job_id="job_hyb_fb", source_lang="ja"
        )
        assert not quarantined_items
        assert dialogue_item.unit_id in translations
        assert "telinganya" in translations[dialogue_item.unit_id]


@pytest.mark.parametrize(
    ("mz_source", "mv_source", "expected_mz", "expected_mv"),
    [
        ("%1は%2を行った！", "は%2を行った！", "%1 melancarkan %2!", " melancarkan %2!"),
        ("%1は%2を始めた！", "は%2を始めた！", "%1 mulai %2!", " mulai %2!"),
        ("%1は体当たりをした！", "は体当たりをした！", "%1 menerjang!", " menerjang!"),
        ("%1は一喝した！", "は一喝した！", "%1 membentak keras!", " membentak keras!"),
    ],
)
def test_wc2_ja_battle_log_short_phrases_four_new_patterns(
    mz_source: str,
    mv_source: str,
    expected_mz: str,
    expected_mv: str,
) -> None:
    """ShortPhraseDict covers all 4 remaining DELCA TRIGGER BATTLE_LOG JP patterns (MZ and MV)."""
    sp = ShortPhraseDict(source_lang="ja")

    mz_hit = sp.lookup(mz_source, "BATTLE_LOG")
    assert mz_hit == expected_mz

    mv_state = normalize_for_translation(mv_source, bucket="BATTLE_LOG", source_lang="ja")
    mv_hit = sp.lookup(mv_state.normalized_body, "BATTLE_LOG")
    assert mv_hit is not None
    restored = restore_normalization(
        mv_hit,
        mv_state,
        preserve_leading_space=needs_ja_mv_battle_leading_space(
            mv_source, bucket="BATTLE_LOG", source_lang="ja"
        ),
    )
    assert restored == expected_mv


def test_wc3_strip_unrequested_markdown_emphasis() -> None:
    """strip_unrequested_markdown_emphasis removes LLM *...*/**...** only when source has no *."""
    from lokarpg.l10n.en_id.postedit import strip_unrequested_markdown_emphasis

    assert (
        strip_unrequested_markdown_emphasis(
            "Inti mengalami *thermal runaway* sekarang!",
            "コアが熱暴走を起こしている！",
        )
        == "Inti mengalami thermal runaway sekarang!"
    )
    assert (
        strip_unrequested_markdown_emphasis(
            "Ini **sangat berbahaya** dan *kritis*.",
            "これは非常に危険だ。",
        )
        == "Ini sangat berbahaya dan kritis."
    )
    # Preserve explicit asterisk SFX when source contains '*' or fullwidth '＊'.
    assert (
        strip_unrequested_markdown_emphasis("*menghela napas* Sudahlah.", "*sigh* Whatever.")
        == "*menghela napas* Sudahlah."
    )
    assert (
        strip_unrequested_markdown_emphasis("Mode *emphasis* aktif.", "＊注意＊")
        == "Mode *emphasis* aktif."
    )
    # Stray and compact math asterisks must stay intact.
    assert (
        strip_unrequested_markdown_emphasis("Hitung 2 * 3 dulu.", "2かける3を計算して。")
        == "Hitung 2 * 3 dulu."
    )
    assert strip_unrequested_markdown_emphasis("2*3*4", "2倍") == "2*3*4"


def test_wc3_latin_interpunct_skipped_ellipsis_and_clitic_typos() -> None:
    """Normalize Latin-bounded U+30FB, skipped JP ellipsis+punct, clitic typos, and dup retry."""
    # Single U+30FB between Latin letters becomes space; JP katakana compound stays intact.
    assert normalize_jp_punctuation_preserving_urls("Delca・Weiss") == "Delca Weiss"
    assert normalize_jp_punctuation_preserving_urls("Deruka・Vaisu") == "Deruka Vaisu"
    assert normalize_jp_punctuation_preserving_urls("アリス・ボブ") == "アリス・ボブ"

    # Skipped JP ellipsis with trailing punctuation normalizes without cached job_entry_text.
    assert is_jp_ellipsis_only_unit("・・・・・・！", source_lang="ja") is True
    assert is_jp_ellipsis_only_unit("・・・・・・？", source_lang="ja") is True
    assert resolve_skipped_unit_text("・・・・・・！", source_lang="ja") == "...!"
    assert resolve_skipped_unit_text("・・・・・・？", source_lang="ja") == "...?"
    assert resolve_skipped_unit_text("・・・・・・！", source_lang="en") == "・・・・・・！"

    # Clitic typo corrections preserve casing.
    editor = PostEditor(source_lang="ja")
    assert (
        editor.postedit(
            "Ini berat bagiu, tapi denganu aku tenang.",
            bucket="DIALOGUE",
            source_text="私には重いけど、君と一緒なら落ち着く。",
            source_lang="ja",
        )
        == "Ini berat bagiku, tapi denganku aku tenang."
    )
    assert (
        editor.postedit(
            "Bagiu itu penting. Denganu semua beres.",
            bucket="DIALOGUE",
            source_text="私には大事だ。君となら大丈夫。",
            source_lang="ja",
        )
        == "Bagiku itu penting. Denganku semua beres."
    )

    # qa_adjacent_duplicate_word must trigger Stage-2 AI retry.
    assert "qa_adjacent_duplicate_word" in _QA_RETRY_CODES


def test_wc4_profiler_roles_prompts_speaker_alias_and_hapax_loanwords() -> None:
    """Guard generic JP speaker roles, prompt rules, nakaguro speaker alias, and hapax loanwords."""
    assert "エンジニア" in JA_GENERIC_SPEAKER_ROLES
    assert "ギャング" in JA_GENERIC_SPEAKER_ROLES

    parsed = _make_parsed_project(
        [
            TextUnit(
                unit_id=f"Map001.json:ev1:{idx}",
                file_name="Map001.json",
                location=f"ev1:{idx}",
                bucket="DIALOGUE",
                speaker=sp,
                source_text="テストだ。",
            )
            for idx, sp in enumerate(
                ("エンジニア", "エンジニア", "ギャング1", "ギャング1", "花音", "花音")
            )
        ]
    )
    safe_names = collect_safe_ja_speaker_names(parsed, min_count=2)
    assert "エンジニア" not in safe_names
    assert "ギャング1" not in safe_names
    assert "花音" in safe_names

    raw_prof = json.dumps(
        {
            "genre_and_tone": "Sci-Fi Action",
            "default_casualness_tier": "tier_2_santai_natural",
            "pronoun_entries": [],
            "glossary_entries": [],
        }
    )
    prof = _parse_profiler_response(raw_prof, parsed, source_lang="ja")
    assert "エンジニア" not in prof.glossary

    # Profiler JA prompt and AI JA->ID prompt explicitly cover NPC names and single self_pronoun.
    prof_sys, _ = _build_profiler_prompts(
        parsed, parsed.units, {"花音": 2, "デルカ・ヴァイス": 5}, source_lang="ja"
    )
    assert "speaker_counts" in prof_sys
    assert "self_pronoun" in prof_sys
    assert "aku/gue" in prof_sys or "single" in prof_sys.lower()
    assert "gue" in _JA_ID_PRAGMATIC_RULES.lower() and "aku" in _JA_ID_PRAGMATIC_RULES.lower()

    # Compound speaker alias fallback on '・' is 2-pass and non-colliding.
    assert "デルカ" not in _normalize_speaker_lookup_keys("デルカ・ヴァイス")
    prof_pm = GameStyleProfile(
        genre_and_tone="Sci-Fi",
        pronoun_matrix={
            "デルカ・ヴァイス": PronounRule(self_pronoun="aku", other_pronoun="kamu", tone="santai")
        },
    )
    assert prof_pm.resolve_speaker_rule("デルカ") is not None
    assert prof_pm.resolve_speaker_rule("デルカ").self_pronoun == "aku"  # type: ignore[union-attr]

    # (a) Distinct compound names sharing a prefix must never cross-match;
    # (b) Ambiguous first-name lookup returns None when >1 compound keys share the prefix.
    prof_ambig = GameStyleProfile(
        genre_and_tone="Sci-Fi",
        pronoun_matrix={
            "アレク・ヴァイス": PronounRule(
                self_pronoun="aku", other_pronoun="kamu", tone="santai"
            ),
            "アレク・クロード": PronounRule(
                self_pronoun="saya", other_pronoun="Anda", tone="formal"
            ),
        },
    )
    prof_single_other = GameStyleProfile(
        genre_and_tone="Sci-Fi",
        pronoun_matrix={
            "アレク・クロード": PronounRule(
                self_pronoun="saya", other_pronoun="Anda", tone="formal"
            ),
        },
    )
    assert prof_single_other.resolve_speaker_rule("アレク・ヴァイス") is None
    assert prof_ambig.resolve_speaker_rule("アレク") is None

    # (c) Pass-1 full face:-prefixed match beats Pass-2 nakaguro first-name fallback.
    prof_prio = GameStyleProfile(
        genre_and_tone="Sci-Fi",
        pronoun_matrix={
            "デルカ": PronounRule(self_pronoun="gue", other_pronoun="lo", tone="gaul"),
            "face:デルカ・ヴァイス": PronounRule(
                self_pronoun="aku", other_pronoun="kamu", tone="santai"
            ),
        },
    )
    prio_rule = prof_prio.resolve_speaker_rule("デルカ・ヴァイス")
    assert prio_rule is not None and prio_rule.self_pronoun == "aku"

    # Loanwords exempt from qa_hapax_consonant_anomaly while browsertku stays flagged.
    for word in ("smartphone", "partner", "konslet", "konsleting", "throttling"):
        assert word in _LOANWORDS

    units = [
        TextUnit(
            unit_id=f"u_{idx}",
            file_name="Map001.json",
            location=f"ev:{idx}",
            bucket="DIALOGUE",
            speaker="DELCA",
            source_text="テスト。",
        )
        for idx in range(6)
    ]
    translations = {
        "u_0": "Cek smartphone ini.",
        "u_1": "Dia partner yang andal.",
        "u_2": "Kabelnya konslet parah.",
        "u_3": "Mesinnya kena konsleting.",
        "u_4": "CPU kena throttling berat.",
        "u_5": "Tutup browsertku sekarang.",
    }
    issues = audit_hapax_legomena(units, translations, source_lang="ja")
    flagged_ids = {iss.unit_id for iss in issues}
    assert {"u_0", "u_1", "u_2", "u_3", "u_4"}.isdisjoint(flagged_ids)
    assert "u_5" in flagged_ids


def test_wc5_cli_hybrid_ai_lane_skips_free_fallback_when_cancelled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CLI hybrid _run_ai_lane skips free_tr fallback when cancel_event is already set."""
    from lokarpg.cli import _run_translate_async_impl, build_parser

    game_dir = tmp_path / "game"
    data_dir = game_dir / "data"
    data_dir.mkdir(parents=True)
    (game_dir / "package.json").write_text('{"name":"delca"}', encoding="utf-8")
    (data_dir / "System.json").write_text(
        json.dumps(
            {
                "gameTitle": "DELCA TRIGGER",
                "terms": {"basic": [], "commands": [], "params": [], "messages": {}},
                "locale": "ja_JP",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (data_dir / "MapInfos.json").write_text(
        json.dumps([None, {"id": 1, "name": "Map001"}], ensure_ascii=False),
        encoding="utf-8",
    )
    (data_dir / "Map001.json").write_text(
        json.dumps(
            {
                "displayName": "",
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
                                        "parameters": ["", 0, 0, 2, "デルカ"],
                                    },
                                    {
                                        "code": 401,
                                        "indent": 0,
                                        "parameters": [
                                            "えっと・・・・・・（聞いてたのかよ地獄耳じゃねえか？）"
                                        ],
                                    },
                                    {"code": 0, "indent": 0, "parameters": []},
                                ]
                            }
                        ],
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    work_dir = tmp_path / "work"
    work_dir.mkdir()
    GameStyleProfile(genre_and_tone="Sci-Fi Action").save_yaml(work_dir / "style_profile.yaml")

    cancel_event = asyncio.Event()
    free_fallback_calls: list[list[str]] = []

    async def fake_ai_translate_batch(
        _self: AITranslator,
        items: list[TranslationItem],
        **_kwargs: Any,
    ) -> BatchTranslationResult:
        cancel_event.set()
        return BatchTranslationResult(
            results=tuple(
                TranslatedItemResult(
                    unit_id=it.unit_id,
                    source_text=it.source_text,
                    translated_text=it.source_text,
                    origin="ai_cerdas",
                    qa_flags=("quarantined_fallback_en",),
                    quarantined=True,
                )
                for it in items
            ),
            stats={"quarantined": len(items), "cache_hits": 0},
        )

    async def fake_free_translate_batch(
        _self: FreeGoogleTranslator,
        items: list[TranslationItem],
        **_kwargs: Any,
    ) -> BatchTranslationResult:
        free_fallback_calls.append([it.unit_id for it in items])
        return BatchTranslationResult(
            results=tuple(
                TranslatedItemResult(
                    unit_id=it.unit_id,
                    source_text=it.source_text,
                    translated_text="fallback",
                    origin="draft_mt",
                )
                for it in items
            ),
            stats={"cache_hits": 0},
        )

    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    monkeypatch.setattr(AITranslator, "translate_batch", fake_ai_translate_batch)
    monkeypatch.setattr(FreeGoogleTranslator, "translate_batch", fake_free_translate_batch)

    args = build_parser().parse_args(
        [
            "translate",
            str(game_dir),
            "--mode",
            "hybrid",
            "--provider",
            "deepseek",
            "--source",
            "ja",
            "--profile",
            str(work_dir / "style_profile.yaml"),
            "--db",
            str(work_dir / "cache.db"),
            "--no-auto-repair",
            "--yes",
            "--no-progress",
        ]
    )
    asyncio.run(_run_translate_async_impl(args, cancel_event=cancel_event))
    assert free_fallback_calls == []
