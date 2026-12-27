"""Phase 6 TDD regression tests for JP -> ID audit hardening (#1-#11, #13)."""

from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from lokarpg.core.custom_rules import _validate_regex_safety
from lokarpg.core.models import (
    GameStyleProfile,
    GlossaryTerm,
    TextUnit,
    TranslationItem,
)
from lokarpg.core.qa import _QAContext, check_unit_qa
from lokarpg.core.shield import (
    _match_bracket_code,
    normalize_for_translation,
    restore_normalization,
)
from lokarpg.core.validator import validate_translation
from lokarpg.l10n.en_id.postedit import PostEditor, _cleanup_punctuation
from lokarpg.translators.ai_translator import _GlossaryIndex, _PrefixLongestMatcher
from lokarpg.translators.free_google import FreeGoogleTranslator, _split_ja_gtx_text
from lokarpg.web.job_manager import JobManager

_JA_SYSTEM_MESSAGES_PATH = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "lokarpg"
    / "data"
    / "ja_id"
    / "system_messages_id.json"
)
_EN_SYSTEM_MESSAGES_PATH = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "lokarpg"
    / "data"
    / "en_id"
    / "system_messages_id.json"
)


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _make_minimal_jp_project(root: Path) -> Path:
    data_dir = root / "data"
    (root / "js").mkdir(parents=True, exist_ok=True)
    (root / "js" / "rmmz_core.js").write_text("// rmmz", encoding="utf-8")
    _write_json(
        data_dir / "System.json",
        {
            "gameTitle": "テストゲーム",
            "versionId": 1,
            "encryptionKey": "",
            "advanced": {"screenWidth": 816, "screenHeight": 624, "fontSize": 26},
            "terms": {
                "basic": ["レベル", "Lv", "ＨＰ", "HP"],
                "commands": ["戦う", "逃げる"],
                "params": ["最大ＨＰ", "攻撃力"],
                "messages": {"alwaysDash": "常時ダッシュ"},
            },
        },
    )
    for name in (
        "Classes",
        "Skills",
        "Items",
        "Weapons",
        "Armors",
        "Enemies",
        "States",
        "CommonEvents",
        "Troops",
    ):
        _write_json(data_dir / f"{name}.json", [None])
    _write_json(data_dir / "Actors.json", [None, {"id": 1, "name": "勇者", "nickname": ""}])
    _write_json(
        data_dir / "MapInfos.json",
        [None, {"id": 1, "name": "村", "parentId": 0, "order": 1}],
    )
    _write_json(
        data_dir / "Map001.json",
        {
            "displayName": "始まりの村",
            "events": [
                None,
                {
                    "id": 1,
                    "name": "EV001",
                    "pages": [
                        {
                            "list": [
                                {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2, ""]},
                                {"code": 401, "indent": 0, "parameters": ["こんにちは、世界！"]},
                                {"code": 0, "indent": 0, "parameters": []},
                            ]
                        }
                    ],
                },
            ],
        },
    )
    return root


# #1 Ruby tags in validator.py
@pytest.mark.parametrize(
    ("source", "translated"),
    [
        (r"\rb[漢字,かんじ]の剣だ！", "Itu adalah pedang kanji!"),
        (r"\r[勇者,ゆうしゃ]よ、立て！", "Bangkitlah, pahlawan!"),
        (r"\rb[漢字,\C[1]かんじ]を読む。", "Membaca kanji."),
    ],
)
def test_validator_accepts_stripped_ja_ruby_tags(source: str, translated: str) -> None:
    res = validate_translation(source, translated, source_lang="ja")
    assert res.valid, res.issues


# #2 Tier-3 per-segment fallback on pure JP and mixed JP+ASCII
def test_free_google_tier3_translates_pure_and_mixed_ja() -> None:
    class _FakeSegTranslator(FreeGoogleTranslator):
        def __init__(self) -> None:
            super().__init__(source_lang="ja")
            self.seen_inputs: list[str] = []

        async def _translate_texts(
            self,
            texts: list[str],
            *,
            fmt: str,
            stats: dict[str, int],
        ) -> list[str | None]:
            self.seen_inputs.extend(texts)
            mapping = {
                "勇者よ、冒険へ出よ！": "Wahai pahlawan, pergilah berpetualang!",
                "HPが減っている。薬草を使おう！": "HP berkurang. Ayo pakai ramuan!",
                "HP": "HP",
                "が減っている。": " berkurang.",
                "薬草を使おう！": "Ayo pakai ramuan!",
            }
            return [mapping.get(t, f"ID:{t}") for t in texts]

    async def _run() -> None:
        tr = _FakeSegTranslator()
        try:
            pure_item = TranslationItem(
                unit_id="u_pure",
                source_text="勇者よ、冒険へ出よ！",
                bucket="DIALOGUE",
            )
            pure_state = normalize_for_translation(pure_item.source_text, source_lang="ja")
            pure_res, pure_issues = await tr._try_tier3_per_segment(pure_item, pure_state, {})
            assert pure_res is not None, pure_issues
            assert pure_res.translated_text == "Wahai pahlawan, pergilah berpetualang!"

            mixed_item = TranslationItem(
                unit_id="u_mixed",
                source_text="HPが減っている。薬草を使おう！",
                bucket="DIALOGUE",
            )
            mixed_state = normalize_for_translation(mixed_item.source_text, source_lang="ja")
            mixed_res, mixed_issues = await tr._try_tier3_per_segment(mixed_item, mixed_state, {})
            assert mixed_res is not None, mixed_issues
            assert "が減っている" not in mixed_res.translated_text
            assert "薬草を使おう" not in mixed_res.translated_text
        finally:
            await tr.aclose()

    asyncio.run(_run())


# #3 QA regex compilation performance with 645 JP glossary terms + extra_forbidden_words cache
def test_qa_645_ja_terms_and_extra_forbidden_avoid_recompile_storm() -> None:
    gloss = {
        f"魔導器{i}": GlossaryTerm(
            target=f"Relik{i}",
            mode="keep" if i % 2 == 0 else "translate",
        )
        for i in range(645)
    }
    prof = GameStyleProfile(genre_and_tone="fantasy", glossary=gloss)
    ctx = _QAContext((), prof, source_lang="ja")
    unit = TextUnit(
        unit_id="u_perf",
        file_name="Map001.json",
        bucket="DIALOGUE",
        source_text="今日はいい天気ですね。",
        location="evt1",
    )

    # Warm one-time YAML forbidden/contextual rule caches before measuring glossary compiles.
    check_unit_qa(unit, "Hari ini cuacanya bagus ya.", source_lang="ja")
    re.purge()
    orig_compiler = re._compiler.compile
    compile_count = 0

    def _counting_compile(*args: Any, **kwargs: Any) -> Any:
        nonlocal compile_count
        compile_count += 1
        return orig_compiler(*args, **kwargs)

    t0 = time.process_time()
    with patch("re._compiler.compile", side_effect=_counting_compile):
        check_unit_qa(
            unit,
            "Hari ini cuacanya bagus ya.",
            style_profile=prof,
            _qa_context=ctx,
            source_lang="ja",
        )
    elapsed_ms = (time.process_time() - t0) * 1000.0
    assert compile_count < 50, f"Expected <50 compiles for 645 JP terms, got {compile_count}"
    assert elapsed_ms < 1500.0, f"Expected <1500ms QA CPU overhead, got {elapsed_ms:.2f}ms"

    extra = tuple(f"terlarang_{i}" for i in range(200))
    check_unit_qa(unit, "Hari ini cerah.", extra_forbidden_words=extra, source_lang="ja")
    compile_count = 0
    with patch("re._compiler.compile", side_effect=_counting_compile):
        check_unit_qa(unit, "Hari ini cerah.", extra_forbidden_words=extra, source_lang="ja")
    assert compile_count == 0, (
        f"Expected 0 recompiles on cached extra_forbidden_words, got {compile_count}"
    )


# #4 PostEditor preserves leaked JP characters for QA visibility while still stripping Cyrillic
def test_postedit_preserves_ja_leak_in_ja_mode() -> None:
    editor = PostEditor(source_lang="ja")
    leaked = editor.postedit("Dia pergi の rumah", source_text="家へ行った")
    assert leaked == "Dia pergi の rumah"
    assert "の" in leaked

    foreign = editor.postedit("Dia pergi Д rumah", source_text="家へ行った")
    assert "Д" not in foreign


# #5 Placeholder ordering in ja_id/system_messages_id.json
def test_ja_system_messages_parameter_order_and_commands() -> None:
    data = json.loads(_JA_SYSTEM_MESSAGES_PATH.read_text(encoding="utf-8"))
    msgs = data["messages"]
    for key in (
        "actorRecovery",
        "actorGain",
        "actorLoss",
        "actorDrain",
        "enemyRecovery",
        "enemyGain",
        "enemyLoss",
        "enemyDrain",
    ):
        template = msgs[key]["id"]
        assert "%3 %2" in template, f"{key} has wrong order: {template!r}"
        assert "%2 %3" not in template, f"{key} still swaps %2/%3: {template!r}"
    assert data["commands"]["装備する"] == "Pasang"
    assert data["commands"]["戻す"] == "Kembali"


# #6 Nested ruby/namebox bracket matching and JP-only keep-term validation
def test_nested_ruby_namebox_and_jp_only_keep_term_validation() -> None:
    ruby_nested = r"\rb[\C[1]漢字,かんじ]"
    hit_rb = _match_bracket_code(ruby_nested, 0)
    assert hit_rb is not None
    assert hit_rb[1] == ruby_nested

    nw_nested = r"\nw[\C[1]アリス]"
    hit_nw = _match_bracket_code(nw_nested, 0)
    assert hit_nw is not None
    assert hit_nw[1] == nw_nested

    val_keep = validate_translation("スライム", "スライム", bucket="UI_MENU", source_lang="ja")
    assert val_keep.valid, val_keep.issues


# #7 Fullwidth ASCII uppercase in JP text must not trigger ALL CAPS shouting
def test_fullwidth_latin_in_ja_does_not_trigger_all_caps() -> None:
    st = normalize_for_translation("伝説のＡＢＣＤを手に入れた！", source_lang="ja")
    assert st.was_all_caps is False
    assert (
        restore_normalization("Aku mendapatkan ABCD legendaris!", st)
        == "Aku mendapatkan ABCD legendaris!"
    )


# #8 Glossary matcher supports nakaguro separator, NFKC fullwidth Latin, and accented Latin
def test_ai_glossary_matcher_nakaguro_nfkc_and_accented_latin() -> None:
    pm = _PrefixLongestMatcher(["アリス", "ボブ"])
    hits: set[str] = set()
    pm.match("アリス・ボブが来た", hits)
    assert hits == {"アリス", "ボブ"}

    gi = _GlossaryIndex.from_glossary(
        {
            "Éclair": GlossaryTerm(target="Éclair", mode="keep"),
            "Alice": GlossaryTerm(target="Alice", mode="keep"),
            "アリス": GlossaryTerm(target="Alice", mode="translate"),
        },
        source_lang="ja",
    )
    matched = gi.match_keys(["ÉclairとＡｌｉｃｅとアリスが来た。"])
    assert {"Éclair", "Alice", "アリス"}.issubset(matched)


# #9 Terminal punctuation recovery for JP source punctuation
def test_free_google_recovers_jp_terminal_punctuation() -> None:
    async def _run() -> None:
        tr = FreeGoogleTranslator(source_lang="ja")
        try:
            ui_item = TranslationItem(
                unit_id="u_ui",
                source_text="攻撃を受けた。",
                bucket="UI_MENU",
            )
            ui_state = normalize_for_translation(
                ui_item.source_text, bucket="UI_MENU", source_lang="ja"
            )
            assert tr._finalize_candidate(ui_item, "Menerima serangan.", state=ui_state) == (
                "Menerima serangan."
            )

            dlg_item = TranslationItem(
                unit_id="u_dlg",
                source_text="待て！",
                bucket="DIALOGUE",
            )
            dlg_state = normalize_for_translation(
                dlg_item.source_text, bucket="DIALOGUE", source_lang="ja"
            )
            assert tr._finalize_candidate(dlg_item, "Tunggu", state=dlg_state) == "Tunggu!"
        finally:
            await tr.aclose()

    asyncio.run(_run())


# #10 resume_job validates AI config before mutating source_lang and resets stale state on switch
def test_resume_job_atomic_source_lang_and_stale_reset(tmp_path: Path) -> None:
    jp_game = _make_minimal_jp_project(tmp_path / "jm_atomic_resume")

    async def _run() -> None:
        jm = JobManager()
        try:
            summary = await jm.register_scan(project_path=jp_game, provider="ollama")
            snap = await jm.start_job(scan_id=summary.scan_id, mode="free", source_lang="auto")
            job = jm._jobs[snap.job_id]
            job.snapshot = job.snapshot.model_copy(update={"status": "paused"})

            with (
                patch.object(jm, "_build_ai_config", side_effect=ValueError("Missing API key")),
                pytest.raises(ValueError, match="Missing API key"),
            ):
                jm.resume_job(
                    snap.job_id,
                    mode="ai",
                    provider="openai_compat",
                    source_lang="en",
                )
            assert job.source_lang == "auto"
            assert job.resolved_source_lang == "ja"

            job.style_profile = GameStyleProfile(genre_and_tone="stale-jp")
            job.editor_state_cache = ([], {}, None, 0.0)  # type: ignore[assignment]
            jm.resume_job(snap.job_id, mode="free", source_lang="en")
            assert job.source_lang == "en"
            assert job.resolved_source_lang == "en"
            assert job.style_profile is None
            assert job.editor_state_cache is None
            jm.cancel_job(snap.job_id)
        finally:
            await jm.shutdown()

    asyncio.run(_run())


# #11 Polynomial ReDoS bypass through optional single token in _validate_regex_safety
def test_custom_rules_rejects_polynomial_optional_gap_regex() -> None:
    with pytest.raises(ValueError):
        _validate_regex_safety(r"^a+b?a+b?a+b?a+b?a+b?a+!$", label="test")
    _validate_regex_safety(r"(?:sang )?raja", label="valid_1")
    _validate_regex_safety(r"(?:di|ke)?sana", label="valid_2")


# #13 _split_ja_gtx_text preserves long tags and inserts space between translated ID sentences
def test_split_ja_gtx_text_and_sentence_join() -> None:
    long_tag = '<span translate="no">' + ("x" * 200) + "</span>こんにちは"
    parts = _split_ja_gtx_text(long_tag, limit=180)
    assert parts[0].endswith("</span>"), f"Tag was split across chunks: {parts[0][-20:]!r}"

    long_jp = ("あ" * 105) + "。" + ("い" * 105) + "。"
    responses = iter(["Halo dunia.", "Apa kabar?"])

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[[[next(responses), "src"]]])

    async def _run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
            tr = FreeGoogleTranslator(client=client, source_lang="ja")
            outs = await tr._fallback_chunk_to_gtx([long_jp], fmt="text", stats={})
            assert outs == ["Halo dunia. Apa kabar?"]

    asyncio.run(_run())


def test_en_system_messages_battle_parameter_order() -> None:
    data = json.loads(_EN_SYSTEM_MESSAGES_PATH.read_text(encoding="utf-8"))
    msgs = data["messages"]
    for key in (
        "actorRecovery",
        "actorGain",
        "actorLoss",
        "actorDrain",
        "enemyRecovery",
        "enemyGain",
        "enemyLoss",
        "enemyDrain",
    ):
        assert "%3 %2" in msgs[key]["id"], f"{key} id wrong order: {msgs[key]['id']!r}"
        assert "%2 %3" not in msgs[key]["id"], f"{key} id still swaps %2/%3: {msgs[key]['id']!r}"
        assert "%2 %3" in msgs[key]["en"], f"{key} en must remain unchanged: {msgs[key]['en']!r}"


def test_postedit_literal_replacement_with_backslashes_avoids_re_error() -> None:
    editor = PostEditor(extra_replacements=[{"pattern": "path_lama", "replacement": r"C:\Games\1"}])
    assert editor.postedit("Simpan di path_lama") == r"Simpan di C:\Games\1"


def test_postedit_whitespace_punct_regexes_run_linear_time() -> None:
    for ws_char in (" ", "\u00a0"):
        payload = (ws_char * 8000) + "x"
        t0 = time.process_time()
        result = _cleanup_punctuation(payload)
        elapsed_ms = (time.process_time() - t0) * 1000.0
        assert result.endswith("x")
        assert elapsed_ms < 2000.0, f"Expected linear time for {ws_char!r}, got {elapsed_ms:.2f}ms"


def test_postedit_no_leading_space_after_comma_newline_before_escape() -> None:
    editor = PostEditor()
    assert editor.postedit("Halo,\n\\N[1]") == "Halo,\n\\N[1]"
    assert editor.postedit("Halo;\n\\C[1]ya") == "Halo;\n\\C[1]Ya"
    assert editor.postedit("Berhenti,\\N[1]") == "Berhenti, \\N[1]"
