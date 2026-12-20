"""Wave 16 TDD regression tests: language guards, EN/JP labels, and EN->ID quality fixes."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
from pydantic import SecretStr

from lokarpg.cli_ui import CliConsole
from lokarpg.core.cache import TranslationCache
from lokarpg.core.models import (
    BatchTranslationResult,
    JobSnapshot,
    TextUnit,
    TranslationItem,
)
from lokarpg.core.qa import check_unit_qa
from lokarpg.core.shield import (
    is_common_english_term,
    restore_normalization,
    shield_text,
    unshield_text,
)
from lokarpg.l10n.en_id.postedit import PostEditor
from lokarpg.translators.ai_client import (
    PROVIDER_METADATA,
    PROVIDER_MODEL_PRESETS,
    AIProviderConfig,
)
from lokarpg.translators.ai_translator import AITranslator
from lokarpg.translators.free_google import FreeGoogleTranslator

ROOT = Path(__file__).resolve().parent.parent
RUN_BAT = ROOT / "run.bat"
INDEX_HTML = ROOT / "src" / "lokarpg" / "web" / "templates" / "index.html"
APP_JS = ROOT / "src" / "lokarpg" / "web" / "static" / "app.js"
STYLES_CSS = ROOT / "src" / "lokarpg" / "web" / "static" / "styles.css"


def _instant_clock_and_sleep() -> tuple[list[float], Any, Any]:
    now = [0.0]
    sleeps: list[float] = []

    def clock() -> float:
        return now[0]

    async def sleep_fn(delay: float) -> None:
        sleeps.append(delay)
        now[0] += max(0.0, delay)

    return sleeps, clock, sleep_fn


def _fn_body(text: str, marker: str, length: int = 4000) -> str:
    idx = text.find(marker)
    assert idx != -1, f"Marker not found: {marker!r}"
    return text[idx : idx + length]


def test_w16_a1_labels_use_en_jp_everywhere() -> None:
    bat = RUN_BAT.read_text(encoding="utf-8")
    assert "LokaRPG - RPG Maker MV ^& MZ (EN/JP -^> ID) Localizer" in bat

    buf: list[str] = []
    console = CliConsole(
        stdout=type(
            "_Sink", (), {"write": lambda self, s: buf.append(s), "isatty": lambda self: False}
        )()
    )
    console.header("0.4.1")
    out = "".join(buf)
    assert "(EN/JP -> ID)" in out
    assert "(EN -> ID)" not in out

    ds_models = [m for m in PROVIDER_MODEL_PRESETS["deepseek"] if m.get("id") == "deepseek-v4-pro"]
    assert ds_models
    assert "EN/JP->ID" in str(ds_models[0].get("note", ""))
    assert "EN/JP->ID" in str(PROVIDER_METADATA["gemini"]["hint"])
    assert "EN/JP->ID" in str(PROVIDER_METADATA["deepseek"]["hint"])


def test_w16_a2_evaluate_source_lang_mismatch_ratios_and_zh_ko() -> None:
    from lokarpg.core.script_detect import evaluate_source_lang_mismatch

    # Strong mismatch: EN game run with ja.
    en_counts = {
        "ja_kana": 1,
        "ja_kanji_only": 0,
        "zh_simplified": 0,
        "ko_hangul": 0,
        "en_latin": 100,
    }
    res_en = evaluate_source_lang_mismatch("ja", "en", en_counts)
    assert res_en["level"] == "strong_mismatch"
    assert res_en["suggested_lang"] == "en"
    assert res_en["total"] == 101

    # Strong mismatch: JP game run with en.
    jp_counts = {
        "ja_kana": 85,
        "ja_kanji_only": 10,
        "zh_simplified": 0,
        "ko_hangul": 0,
        "en_latin": 5,
    }
    res_jp = evaluate_source_lang_mismatch("en", "ja", jp_counts)
    assert res_jp["level"] == "strong_mismatch"
    assert res_jp["suggested_lang"] == "ja"

    # Mixed JP+EN game: info only, not strong_mismatch.
    mix_counts = {
        "ja_kana": 20,
        "ja_kanji_only": 5,
        "zh_simplified": 0,
        "ko_hangul": 0,
        "en_latin": 75,
    }
    res_mix = evaluate_source_lang_mismatch("ja", "en", mix_counts)
    assert res_mix["level"] == "mixed"

    # zh_simplified is a subset of ja_kanji_only — must NOT double-count into total.
    zh_counts = {
        "ja_kana": 0,
        "ja_kanji_only": 40,
        "zh_simplified": 35,
        "ko_hangul": 0,
        "en_latin": 10,
    }
    res_zh = evaluate_source_lang_mismatch("ja", "zh", zh_counts)
    assert res_zh["level"] == "unsupported_script"
    assert res_zh["total"] == 50

    ko_counts = {
        "ja_kana": 0,
        "ja_kanji_only": 0,
        "zh_simplified": 0,
        "ko_hangul": 40,
        "en_latin": 5,
    }
    res_ko = evaluate_source_lang_mismatch("en", "ko", ko_counts)
    assert res_ko["level"] == "unsupported_script"


def test_w16_a3_job_snapshot_exposes_resolved_source_lang() -> None:
    assert "resolved_source_lang" in JobSnapshot.model_fields
    snap = JobSnapshot(
        job_id="j1",
        scan_id="s1",
        mode="free",
        provider="free",
        model_id="google_free",
        status="queued",
        resolved_source_lang="ja",
    )
    assert snap.resolved_source_lang == "ja"


def test_w16_a4_qa_ja_mode_catches_long_en_passthrough_spares_acronyms() -> None:
    src_en = 'He says that human boys my "age" play with these kinds of things.'
    unit_en = TextUnit(
        unit_id="u1",
        file_name="Map001.json",
        location="1",
        source_text=src_en,
        bucket="DIALOGUE",
    )
    flags = check_unit_qa(unit_en, src_en, source_lang="ja", force_no_lingua=True)
    codes = {f.code for f in flags}
    assert "qa_untranslated_exact" in codes

    # Acronyms must stay clean in ja mode.
    unit_acr = TextUnit(
        unit_id="u2",
        file_name="System.json",
        location="2",
        source_text="HP MP SP",
        bucket="UI_MENU",
    )
    acr_flags = check_unit_qa(unit_acr, "HP MP SP", source_lang="ja", force_no_lingua=True)
    assert acr_flags == []


def test_w16_a5_free_google_ja_quarantines_en_passthrough_and_tracks_dedup_hits(
    tmp_path: Path,
) -> None:
    src_en = "He says that human boys always play with these strange wooden toys."

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[src_en])

    items = [
        TranslationItem(unit_id="u1", source_text=src_en, bucket="DIALOGUE"),
        TranslationItem(unit_id="u2", source_text=src_en, bucket="DIALOGUE"),
    ]
    db_path = tmp_path / "w16_free_ja.db"

    async def run() -> tuple[BatchTranslationResult, int]:
        _, clk, slp = _instant_clock_and_sleep()
        with TranslationCache(db_path) as cache:
            async with FreeGoogleTranslator(
                cache=cache,
                source_lang="ja",
                transport=httpx.MockTransport(handler),
                sleep_fn=slp,
                clock=clk,
            ) as tr:
                res = await tr.translate_batch(items)
                row = cache._conn.execute("SELECT COUNT(*) FROM translations").fetchone()
                return res, int(row[0] if row else 0)

    res, cached_count = asyncio.run(run())
    by_id = {r.unit_id: r for r in res.results}
    assert by_id["u1"].quarantined is True
    assert by_id["u2"].quarantined is True
    assert cached_count == 0
    assert res.stats.get("dedup_hits", 0) == 1


def test_w16_a6_step2_mismatch_ux_and_session_persistence() -> None:
    html = INDEX_HTML.read_text(encoding="utf-8")
    app = APP_JS.read_text(encoding="utf-8")
    css = STYLES_CSS.read_text(encoding="utf-8")

    # Session persistence must preserve explicit sourceLang choice.
    persist_body = _fn_body(app, "function persistSessionState()", 800)
    assert "sourceLang:" in persist_body
    assert "sourceLangTouched:" in persist_body

    # Step 2 UI elements: detected badge, inline switcher, alert banner, 1-click switch.
    assert "scan-detected-lang-badge" in html
    assert "scan-lang-mismatch-banner" in html
    assert 'role="alert"' in _fn_body(html, "scan-lang-mismatch-banner", 300)
    assert "btn-switch-detected-lang" in html
    assert "step2-lang-switcher" in html

    # No forbidden patterns.
    assert "innerHTML" not in app
    assert ".style." not in app
    assert "#ffffff" not in css.lower()


def test_w16_b1_ai_singleton_truncated_rejected_and_not_cached(tmp_path: Path) -> None:
    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        api_key=SecretStr("sk-w16-trunc-12345"),
    )
    src = 'He says that human boys my "age" play with these kinds of things.'
    partial = "Katanya anak laki-laki manusia se"
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "length",
                        "message": {
                            "content": json.dumps({"translations": [{"id": 0, "text": partial}]})
                        },
                    }
                ]
            },
        )

    item = TranslationItem(unit_id="t1", source_text=src, bucket="DIALOGUE")
    db_path = tmp_path / "w16_singleton_trunc.db"

    async def run() -> tuple[BatchTranslationResult, str | None]:
        _, clk, slp = _instant_clock_and_sleep()
        with TranslationCache(db_path) as cache:
            async with AITranslator(
                cfg,
                cache=cache,
                transport=httpx.MockTransport(handler),
                sleep_fn=slp,
                clock=clk,
            ) as tr:
                res = await tr.translate_batch([item])
                cached = cache.get_translation(tr._build_key(item))
                return res, (cached.translated_text if cached else None)

    res, cached_text = asyncio.run(run())
    assert calls >= 2
    assert res.results[0].quarantined is True
    assert cached_text is None


def test_w16_b2_ai_midword_truncation_stop_retries_and_quarantines(tmp_path: Path) -> None:
    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        api_key=SecretStr("sk-w16-trunc-stop-123"),
    )
    src = 'He says that human boys my "age" play with these kinds of things.'
    trunc = "Katanya anak laki-laki manusia se"
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": json.dumps({"translations": [{"id": 0, "text": trunc}]})
                        },
                    }
                ]
            },
        )

    item = TranslationItem(unit_id="t2", source_text=src, bucket="CHOICE")
    db_path = tmp_path / "w16_stop_trunc.db"

    async def run() -> tuple[BatchTranslationResult, str | None]:
        _, clk, slp = _instant_clock_and_sleep()
        with TranslationCache(db_path) as cache:
            async with AITranslator(
                cfg,
                cache=cache,
                transport=httpx.MockTransport(handler),
                sleep_fn=slp,
                clock=clk,
            ) as tr:
                res = await tr.translate_batch([item])
                cached = cache.get_translation(tr._build_key(item))
                return res, (cached.translated_text if cached else None)

    res, cached_text = asyncio.run(run())
    assert calls >= 2
    assert res.results[0].quarantined is True
    assert cached_text is None


def test_w16_b3_loanword_puzzle_no_false_positive_still_english() -> None:
    unit = TextUnit(
        unit_id="p1",
        file_name="Map001.json",
        location="1",
        source_text="Want to play a puzzle?",
        bucket="DIALOGUE",
    )
    flags = check_unit_qa(unit, "Mau main puzzle?")
    codes = {f.code for f in flags}
    assert "qa_still_english" not in codes


def test_w16_b4_shield_free_html_and_ai_fi_wait_spacing_and_leading_space() -> None:
    # free_html: void \. followed by italic \fi must keep space between them.
    src_html = r"Like,\. \fiway\fi too many!"
    p_html = shield_text(src_html, mode="free_html")
    assert p_html.masked_text.count("<x ") == 1
    out_html = unshield_text('Kayak,<x id="0"/><i id="1">jauh</i> terlalu banyak!', p_html)
    assert out_html == r"Kayak,\. \fijauh\fi terlalu banyak!"

    # free_plain: restore dropped boundary spaces around \fi and keep midword_closing_tag raw.
    src_plain = r"Like,\. \fiway\fi too many!"
    p_plain = shield_text(src_plain, mode="free_plain")
    out_plain = unshield_text(
        p_plain.masked_text.replace("Like,", "Kayak,").replace(" ", "", 1),
        p_plain,
    )
    assert r"\. \fi" in out_plain

    # ai: ellipsis / quote before \fi retains space when dropped.
    src_ai = r"Wait… \fireally\fi sour!"
    p_ai = shield_text(src_ai, mode="ai")
    mt_ai = p_ai.masked_text.replace("Wait", "Tunggu").replace("really", "benar-benar")
    mt_ai_dropped = mt_ai.replace("… <Y", "…<Y")
    out_ai = unshield_text(mt_ai_dropped, p_ai)
    assert r"Tunggu… \fibenar-benar\fi" in out_ai

    # Plain dialogue leading space must be stripped, BATTLE_LOG preserved.
    p_dlg = shield_text("The medal sparkles!", mode="free_html", bucket="DIALOGUE")
    assert restore_normalization(" Medalinya berkilau!", p_dlg.normalization) == (
        "Medalinya berkilau!"
    )
    p_btl = shield_text(" attacks!", mode="free_html", bucket="BATTLE_LOG")
    assert restore_normalization(" menyerang!", p_btl.normalization) == " menyerang!"


def test_w16_b5_ai_translator_capitalizes_dialogue_start() -> None:
    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        api_key=SecretStr("sk-w16-cap-123456"),
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": json.dumps(
                                {
                                    "translations": [
                                        {"id": 0, "text": "lagi ngapain, Celeste?"},
                                        {"id": 1, "text": " menyerang!"},
                                    ]
                                }
                            )
                        },
                    }
                ]
            },
        )

    items = [
        TranslationItem(
            unit_id="c0", source_text="What are you doing, Celeste?", bucket="DIALOGUE"
        ),
        TranslationItem(unit_id="c1", source_text=" attacks!", bucket="BATTLE_LOG"),
    ]

    async def run() -> BatchTranslationResult:
        _, clk, slp = _instant_clock_and_sleep()
        async with AITranslator(
            cfg,
            transport=httpx.MockTransport(handler),
            sleep_fn=slp,
            clock=clk,
        ) as tr:
            return await tr.translate_batch(items)

    res = asyncio.run(run())
    by_id = {r.unit_id: r for r in res.results}
    assert by_id["c0"].translated_text == "Lagi ngapain, Celeste?"
    assert by_id["c1"].translated_text == " menyerang!"


def test_w16_b6_postedit_spaced_clitics_puebi_and_celestial_term() -> None:
    pe = PostEditor()
    assert pe.postedit("buka mata mu", bucket="DIALOGUE", speaker="Lina") == "buka matamu"
    assert pe.postedit("mata nya", bucket="DIALOGUE", speaker="Lina") == "matanya"
    assert pe.postedit("mata ku", bucket="DIALOGUE", speaker="Lina") == "mataku"

    # Deliberate conventions must stay untouched.
    assert (
        pe.postedit("HP ku, HP mu, dan HP nya!", bucket="DIALOGUE", speaker="Lina")
        == "HP ku, HP mu, dan HP nya!"
    )
    assert pe.postedit("KTPmu dan ATMnya", bucket="DIALOGUE", speaker="Lina") == "KTPmu dan ATMnya"

    # PUEBI prepositions + calque preservation.
    assert pe.postedit("Kamu mau kemana?", bucket="DIALOGUE", speaker="Lina") == (
        "Kamu mau ke mana?"
    )
    assert pe.postedit("Dimana kuncinya?", bucket="DIALOGUE", speaker="Lina") == (
        "Di mana kuncinya?"
    )
    assert pe.postedit("darimana kamu tahu?", bucket="DIALOGUE", speaker="Lina") == (
        "dari mana kamu tahu?"
    )
    assert pe.postedit("tempat dimana dia tinggal", bucket="DIALOGUE", speaker="Lina") == (
        "tempat dia tinggal"
    )

    # Common English term guard for profiler.
    assert is_common_english_term("Celestial") is True


def test_w16_review_fixes_protected_term_passthrough_and_cli_resume_auto() -> None:
    from lokarpg.core.qa import is_strict_en_passthrough

    # Protected proper nouns echoed verbatim in ja mode must not be flagged as untranslated.
    assert (
        is_strict_en_passthrough(
            "Knights of Avalon", "Knights of Avalon", protected_terms=("Knights of Avalon",)
        )
        is False
    )
    cli_src = (ROOT / "src" / "lokarpg" / "cli.py").read_text(encoding="utf-8")
    assert 'if source_explicit and req_source_lang in ("en", "ja"):' in cli_src
    jm_src = (ROOT / "src" / "lokarpg" / "web" / "job_manager.py").read_text(encoding="utf-8")
    assert 'extract_project(prof, source_lang="auto")' in jm_src
