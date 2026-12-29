"""Targeted TDD regression tests for Batch 4.9-C (l10n, translators, QA, benchmarks)."""

from __future__ import annotations

import asyncio
import json
import re
import time
import urllib.parse
from pathlib import Path
from typing import Any

import httpx
from pydantic import SecretStr

from lokarpg import __version__ as LOKARPG_VERSION
from lokarpg.core.custom_rules import CustomQARules
from lokarpg.core.models import (
    DatabaseTerms,
    FontInfo,
    GameStyleProfile,
    GlossaryTerm,
    LogicScanReport,
    ParsedProject,
    PluginFlags,
    ProjectProfile,
    PronounRule,
    TextUnit,
    TranslationItem,
)
from lokarpg.core.qa import _QAContext, check_unit_qa, is_truncated_translation
from lokarpg.core.shield import ShieldedPayload, normalize_for_translation, shield_text
from lokarpg.l10n.en_id.postedit import (
    PostEditor,
    _apply_compiled_rules,
    _compile_rule,
    _normalize_cross_letter_stutters,
    build_free_style_guide_hash,
    collapse_duplicate_furigana_parens,
    recover_hybrid_fantasy_words,
)
from lokarpg.l10n.ja_id.romanize import extract_furigana_readings
from lokarpg.translators.ai_client import AIClient, AIProviderConfig
from lokarpg.translators.ai_translator import AITranslator, _PreparedItem
from lokarpg.translators.free_google import (
    FreeGoogleTranslator,
    _capitalize_jp_speaker_label,
    _decode_gtx_payload,
)
from lokarpg.translators.profiler import _parse_profiler_response


def _make_parsed(
    root: Path,
    units: list[TextUnit],
    *,
    terms_by_table: dict[str, tuple[str, ...]] | None = None,
) -> ParsedProject:
    profile = ProjectProfile(
        project_root=root,
        app_root=root,
        data_dir=root / "data",
        engine="mv",
        game_title="CBench",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(terms_by_table=terms_by_table or {}),
    )
    return ParsedProject(profile=profile, units=tuple(units), logic_scan=LogicScanReport())


def test_ai_client_openai_usage_tokens_not_overwritten() -> None:
    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-test",
        api_key=SecretStr("sk-test-token-check"),
        base_url="https://api.openai.com/v1",
    )
    client = AIClient(cfg)
    payload = {
        "choices": [
            {
                "message": {"content": "Halo!"},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": 0,
            "completion_tokens": 42,
        },
    }
    res = client._parse_response(payload)
    assert res.input_tokens == 0
    assert res.output_tokens == 42

    payload_alt = {
        "choices": [
            {
                "message": {"content": "Halo!"},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "input_tokens": 120,
            "output_tokens": 35,
        },
    }
    res_alt = client._parse_response(payload_alt)
    assert res_alt.input_tokens == 120
    assert res_alt.output_tokens == 35


def test_free_google_decode_gtx_rejects_null_segment() -> None:
    bad_payload = [[["Halo ", "Hello ", None, None], [None, "world.", None, None]]]
    assert _decode_gtx_payload(bad_payload, unescape=True) is None

    good_payload = [[["Halo ", "Hello ", None, None], ["dunia.", "world.", None, None]], None, "en"]
    assert _decode_gtx_payload(good_payload, unescape=True) == "Halo dunia."


def test_free_google_multiline_single_postedit_and_speaker_capitalize_per_line() -> None:
    assert _capitalize_jp_speaker_label("bos\nlogres") == "Bos\nLogres"
    assert _capitalize_jp_speaker_label(r"\c[2]bos\c[0]" + "\nlogres") == (
        r"\c[2]Bos\c[0]" + "\nLogres"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "clients5.google.com":
            parsed = urllib.parse.parse_qs(request.content.decode("utf-8"))
            qs = parsed.get("q", [])
            return httpx.Response(200, json=[f"baris-{i}" for i in range(len(qs))])
        return httpx.Response(500)

    calls = {"count": 0}

    async def _run() -> list[str]:
        async with FreeGoogleTranslator(
            source_lang="en",
            transport=httpx.MockTransport(handler),
            sleep_fn=lambda _s: asyncio.sleep(0),
            clock=time.monotonic,
        ) as tr:
            orig_pe = tr.post_editor.postedit

            def _spy_pe(*args: Any, **kwargs: Any) -> str:
                calls["count"] += 1
                return orig_pe(*args, **kwargs)

            tr.post_editor.postedit = _spy_pe  # type: ignore[method-assign]
            item = TranslationItem(
                unit_id="u_ml",
                file_name="Map001.json",
                bucket="DIALOGUE",
                source_text="First line here\nSecond line here",
            )
            res = await tr.translate_batch([item])
            return [r.translated_text for r in res.results]

    outs = asyncio.run(_run())
    assert outs == ["Baris-0\nbaris-1"]
    assert calls["count"] == 1


def test_ai_translator_single_postedit_unshielded_clitic_and_refusal_fallback() -> None:
    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-test",
        api_key=SecretStr("sk-test-ai"),
        base_url="https://api.openai.com/v1",
    )
    custom = CustomQARules(
        replacements=({"pattern": "ramuan ajaib", "replacement": "eliksir super"},),
    )

    async def _fake_fb(item: TranslationItem, masked: str, reason: str) -> tuple[str, str] | None:
        del item, masked, reason
        return ("Saya bawa ramuan ajaib untuk Anda.", "stub")

    tr = AITranslator(
        cfg,
        register="netral",
        custom_qa_rules=custom,
        refusal_fallback_fn=_fake_fb,
        sleep_fn=lambda _s: asyncio.sleep(0),
        clock=time.monotonic,
    )
    fb_editor = tr._get_fallback_post_editor()
    fb_out = fb_editor.postedit(
        "Saya bawa ramuan ajaib untuk Anda.",
        bucket="DIALOGUE",
        speaker="Hero",
    )
    assert "eliksir super" in fb_out
    assert "Anda" in fb_out

    # Protected <T0>-mu unshielding where <T0> == "HP" must yield "HP mu" (not "HP-mu").
    item = TranslationItem(
        unit_id="u_t0",
        file_name="Map001.json",
        bucket="DIALOGUE",
        source_text="Check your HP!",
    )
    state = normalize_for_translation(item.source_text, bucket=item.bucket, source_lang="en")
    payload = ShieldedPayload(
        mode="ai",
        masked_text="Check your <T0>!",
        inline_map={"<T0>": "HP"},
        normalization=state,
    )
    prep = _PreparedItem(index=0, item=item, state=state)
    cand, *_ = tr._postprocess_candidate_output(
        prep,
        payload,
        "Cek <T0>-mu!",
        ("HP",),
        fmt="json_schema",
    )
    assert cand == "Cek HP mu!"


def test_ai_translator_br_newline_roundtrip_and_tm_overfetch() -> None:
    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-test",
        api_key=SecretStr("sk-test-br"),
        base_url="https://api.openai.com/v1",
    )
    seen_limits: list[int] = []

    class _FakeCache:
        def search_tm_fuzzy(
            self,
            query: str,
            *,
            source_lang: str | None = None,
            limit: int = 10,
            score_cutoff: int = 70,
        ) -> list[tuple[Any, float]]:
            del query, source_lang, score_cutoff
            seen_limits.append(limit)
            return []

    tr = AITranslator(
        cfg,
        cache=_FakeCache(),  # type: ignore[arg-type]
        sleep_fn=lambda _s: asyncio.sleep(0),
        clock=time.monotonic,
    )
    item = TranslationItem(
        unit_id="u_br",
        file_name="Map001.json",
        bucket="DIALOGUE",
        source_text="Line one<br>still one\nLine two",
    )
    state = normalize_for_translation(item.source_text, bucket=item.bucket, source_lang="en")
    payload = shield_text(state.normalized_body)
    prep = _PreparedItem(index=0, item=item, state=state)
    sys_p, usr_p = tr._build_prompts(
        [prep],
        [payload],
        prev_context=(),
        next_context=(),
        fmt="jsonl",
    )
    assert sys_p
    assert "<br>" in usr_p.lower()
    # Extract the encoded text sent for row id 0 and echo it back as the model output.
    line_match = re.search(r'"text":\s*"((?:[^"\\]|\\.)*)"', usr_p)
    assert line_match is not None
    encoded_text = json.loads(f'"{line_match.group(1)}"')
    cand, *_ = tr._postprocess_candidate_output(
        prep,
        payload,
        encoded_text,
        (),
        fmt="jsonl",
    )
    assert cand is not None
    assert "\n" in cand
    assert "<br>" in cand.lower()

    tr._lookup_dynamic_tm(["This is a sufficiently long sentence for fuzzy TM lookup."], limit=6)
    assert seen_limits == [18]


def test_postedit_hp_only_di_hp_roman_numeral_and_invariants() -> None:
    ed_santai = PostEditor(default_register="santai")

    # HP stays spaced; MP/TP/EP/SP/EXP/NPC/KTP stay glued without space or hyphen.
    assert ed_santai.postedit("HPmu HP-ku HP nya di-HP!") == "HP mu HP ku HP nya di HP!"
    assert ed_santai.postedit("HPku-ku") == "HP ku"
    assert ed_santai.postedit("MPmu MP-ku TP-mu EP-mu SP-nya EXP-nya NPC-nya KTP-mu") == (
        "MPmu MPku TPmu EPmu SPnya EXPnya NPCnya KTPmu"
    )
    assert ed_santai.postedit("HP kamu penuh, MP kamu penuh.") == "HP mu penuh, MP kamu penuh."

    # Forbidden words with clitics + Miss Attack / Frost Lord + permanent invariants.
    assert ed_santai.postedit("Ambil swafotomu dan cek surelnya di ponsel cerdasmu!") == (
        "Ambil selfiemu dan cek emailnya di HP mu!"
    )
    assert ed_santai.postedit("Laman itu, gawai ini, papan tombol rusak.") == (
        "Situs itu, HP ini, keyboard rusak."
    )
    assert ed_santai.postedit("Miss Attack!") == "Miss Attack!"
    assert ed_santai.postedit("Miss Clara!") == "Nona Clara!"
    assert ed_santai.postedit("Frost Lord!") == "Frost Lord!"

    # Uppercase Roman numerals exempted from hyphen_prefixed_loanword; lowercase still flagged.
    u_ok = TextUnit(
        unit_id="u_rom",
        file_name="Map001.json",
        location="e1",
        bucket="DIALOGUE",
        source_text="See chapter II.",
    )
    assert not any(
        i.code == "qa_forbidden_format"
        for i in check_unit_qa(u_ok, "Bab di-II selesai.", force_no_lingua=True)
    )
    assert any(
        i.code == "qa_forbidden_format"
        for i in check_unit_qa(u_ok, "Bab di-ii selesai.", force_no_lingua=True)
    )
    assert any(
        i.code == "qa_forbidden_format"
        for i in check_unit_qa(u_ok, "Cek HP-mu, TP-mu, NPC-nya!", force_no_lingua=True)
    )


def test_resolve_effective_register_8_tier_and_free_style_guide_hash_conditional() -> None:
    from lokarpg.l10n.en_id.postedit import resolve_effective_register

    prof = GameStyleProfile(
        genre_and_tone="Fantasy",
        default_casualness_tier="tier_2_santai_natural",
        pronoun_matrix={
            "Alice": PronounRule(
                self_pronoun="saya",
                other_pronoun="Anda",
                tone="polite",
                casualness_tier="tier_1_sopan_santai",
            ),
        },
    )
    assert resolve_effective_register(speaker="国王", style_profile=prof) == "formal"
    assert resolve_effective_register(speaker="アリス様", style_profile=prof) == "formal"
    assert (
        resolve_effective_register(
            speaker="General Store",
            style_profile=prof,
            default_register="santai",
        )
        == "santai"
    )
    assert resolve_effective_register(speaker="Alice", style_profile=prof) == "netral"
    assert (
        resolve_effective_register(speaker="Hero", speaker_style="santai", style_profile=prof)
        == "santai"
    )
    assert (
        resolve_effective_register(
            speaker="NARRATOR", bucket="UI_MENU", style_profile=prof, default_register="santai"
        )
        == "netral"
    )

    # Default hash remains byte-for-byte identical.
    base_prof = GameStyleProfile(genre_and_tone="Fantasy")
    base_hash = build_free_style_guide_hash("santai", base_prof)
    assert base_hash == build_free_style_guide_hash("santai", None)
    formal_prof = base_prof.model_copy(update={"formal_speakers": ("Chancellor",)})
    assert build_free_style_guide_hash("santai", formal_prof) != base_hash
    sfx_prof = base_prof.model_copy(update={"sfx_mode": "keep"})
    assert build_free_style_guide_hash("santai", sfx_prof) != base_hash
    slang_prof = base_prof.model_copy(update={"slang_allowlist": ("santuy",)})
    assert build_free_style_guide_hash("santai", slang_prof) != base_hash


def test_postedit_furigana_prose_only_hybrid_fantasy_xpotion_and_backref_case() -> None:
    # R2-04: furigana dedup only on TEXT spans, works with \rb[...] source too.
    assert (
        collapse_duplicate_furigana_parens(
            r"Taro (Taro) memakai \n<Taro (Taro)>.",
            r"\rb[太郎,たろう]が使う。",
        )
        == r"Taro memakai \n<Taro (Taro)>."
    )
    # P1 #2: do not overwrite English word present in source when recovering hybrid fantasy word.
    assert (
        recover_hybrid_fantasy_words(
            "Selamat tinggal, farewell di bintangwell.",
            "Goodbye, farewell at Starwell.",
        )
        == "Selamat tinggal, farewell di Starwell."
    )
    # P1 #3: X-Potion / X-Slash preserved.
    assert _normalize_cross_letter_stutters("X-Potion dan X-Slash!") == "X-Potion dan X-Slash!"
    # P2 #7: match.expand(\1) runs before preserve_initial_case.
    rule = _compile_rule(
        {
            "pattern": r"\b(pedang)nya\b",
            "replacement": r"\1mu",
            "regex": True,
            "preserve_initial_case": True,
        }
    )
    assert (
        _apply_compiled_rules("Pedangnya tajam.", (rule,), bucket="DIALOGUE") == "Pedangmu tajam."
    )


def test_profiler_keeps_jp_names_skips_generic_nickname_and_romanize_1kanji_furigana(
    tmp_path: Path,
) -> None:
    assert extract_furigana_readings(["凛（りん）が微笑んだ。"]) == {"凛": "Rin"}

    parsed = _make_parsed(
        tmp_path,
        [
            TextUnit(
                unit_id="Actors.json::1:nickname",
                file_name="Actors.json",
                location="actors[1].nickname",
                bucket="UI_MENU",
                speaker="NARRATOR",
                source_text="勇者",
            ),
            TextUnit(
                unit_id="Map001.json::1",
                file_name="Map001.json",
                location="e1",
                bucket="DIALOGUE",
                speaker="太郎",
                source_text="こんにちは。",
            ),
        ],
        terms_by_table={"Actors": ("太郎",)},
    )
    raw = json.dumps({"genre_and_tone": "JRPG", "glossary": {}})
    profile = _parse_profiler_response(raw, parsed, source_lang="ja")
    assert profile.glossary["太郎"].mode == "keep"
    assert "勇者" not in profile.glossary


def test_qa_mask_single_quoted_spans_linear_and_semantics() -> None:
    from lokarpg.core.qa import mask_single_quoted_spans

    assert "roll" not in mask_single_quoted_spans("He likes 'Rock 'n' roll' and kamu.")
    assert "kamu" in mask_single_quoted_spans("He likes 'Rock 'n' roll' and kamu.")
    assert "roll" not in mask_single_quoted_spans("He likes \u2018Rock \u2018n\u2019 roll\u2019!")
    assert "Jum'at" in mask_single_quoted_spans("Hari Jum'at bersama O'Brien.")
    assert "O'Brien" in mask_single_quoted_spans("Hari Jum'at bersama O'Brien.")
    assert "\u2018gue" in mask_single_quoted_spans("Kata dia \u2018gue tidak mau.")
    assert "'anjir" in mask_single_quoted_spans("Dia teriak 'anjir banget.")

    evil = "'" * 50_000 + "a"
    t0 = time.monotonic()
    _ = mask_single_quoted_spans(evil)
    assert (time.monotonic() - t0) < 0.2


def test_qa_is_truncated_translation_bucket_thresholds() -> None:
    # CHOICE: min_src_len=35, ratio=0.50
    src_choice = "A" * 30 + "."
    assert not is_truncated_translation(src_choice, "B" * 10, bucket="CHOICE")
    src_choice_long = "A" * 40 + "."
    assert is_truncated_translation(src_choice_long, "B" * 18, bucket="CHOICE")
    assert not is_truncated_translation(src_choice_long, "B" * 24, bucket="CHOICE")

    # UI_MENU label vs description
    src_menu = "A" * 34 + "."
    assert not is_truncated_translation(src_menu, "B" * 16, bucket="UI_MENU", location="label")
    assert is_truncated_translation(src_menu, "B" * 16, bucket="UI_MENU", location="description")

    # DIALOGUE default: min_src_len=25, ratio=0.65
    src_dlg = "A" * 26 + "."
    assert is_truncated_translation(src_dlg, "B" * 15, bucket="DIALOGUE")
    # Midword truncation always active.
    assert is_truncated_translation("Hello world", "Halo dun-", bucket="UI_MENU")


def test_qa_nfkc_halfwidth_katakana_batch_context_and_ui_passthrough_keep_exact() -> None:
    prof = GameStyleProfile(
        genre_and_tone="JRPG",
        glossary={
            "ポーション": GlossaryTerm(target="Ramuan", mode="translate"),
            "Status": GlossaryTerm(target="Status", mode="keep"),
        },
    )
    qa_ctx = _QAContext((), prof, source_lang="ja")
    unit_hw = TextUnit(
        unit_id="u_hw",
        file_name="Map001.json",
        location="e1",
        bucket="DIALOGUE",
        source_text="ﾎﾟｰｼｮﾝを使う。",
    )
    issues_hw = check_unit_qa(
        unit_hw,
        "Gunakan sesuatu.",
        style_profile=prof,
        _qa_context=qa_ctx,
        source_lang="ja",
        force_no_lingua=True,
    )
    assert any(i.code == "qa_glossary_mismatch" for i in issues_hw)

    for label in (
        "New Game",
        "Game Over",
        "Save Game",
        "Load Game",
        "Key Item",
        "Attack",
        "Options",
        "Continue",
        "Equip",
        "Formation",
        "Skill",
        "Item",
        "Quit",
    ):
        u = TextUnit(
            unit_id=f"u_{label}",
            file_name="System.json",
            location="terms",
            bucket="UI_MENU",
            source_text=label,
        )
        assert any(
            i.code == "qa_untranslated_exact"
            for i in check_unit_qa(u, label, source_lang="en", force_no_lingua=True)
        ), f"Expected qa_untranslated_exact for {label!r}"
        assert not any(
            i.code == "qa_untranslated_exact"
            for i in check_unit_qa(
                u, label, source_lang="en", force_no_lingua=True, keep_exact={label}
            )
        )

    u_status = TextUnit(
        unit_id="u_Status",
        file_name="System.json",
        location="terms",
        bucket="UI_MENU",
        source_text="Status",
    )
    assert not any(
        i.code == "qa_untranslated_exact"
        for i in check_unit_qa(
            u_status, "Status", style_profile=prof, source_lang="en", force_no_lingua=True
        )
    )


def test_benchmarks_v2_metadata_no_lingua_and_na_layout_safety(tmp_path: Path) -> None:
    import sys

    repo_root = str(Path(__file__).resolve().parent.parent)
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    from benchmarks import export_judge_pack, run_benchmark, run_lokabench_lite

    payload = run_benchmark.run_benchmark(offline=True, output_dir=tmp_path / "bench1")
    assert payload["scoring_policy_version"] == "2.0.0"
    assert "dataset_version" in payload
    assert payload["lingua_enabled"] is False
    assert "qa_mode" in payload
    assert "layout_evaluation_scope" in payload
    pipelines = {p["key"]: p for p in payload["pipelines"]}
    assert pipelines["raw_google"]["layout_safety_pct"] is None
    assert pipelines["lokarpg"]["layout_safety_pct"] == 100.0

    lb_report = run_lokabench_lite.evaluate_lokabench_lite(
        run_lokabench_lite.DEFAULT_DATASET_PATH,
        {},
    )
    assert lb_report["scoring_policy_version"] == "2.0.0"
    assert "dataset_version" in lb_report
    assert "lingua_enabled" in lb_report
    assert "qa_mode" in lb_report

    assert LOKARPG_VERSION in export_judge_pack._TOOL_DISPLAY_NAMES["lokarpg_v030_free"]
