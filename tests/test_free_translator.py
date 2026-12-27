from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest

from lokarpg.core.cache import TranslationCache, build_cache_key, hash_source_text
from lokarpg.core.models import (
    BatchTranslationResult,
    CacheEntry,
    TranslationItem,
)
from lokarpg.l10n.en_id.postedit import PostEditor
from lokarpg.translators.base import (
    AsyncRateLimiter,
    CircuitBreaker,
    CircuitBreakerOpenError,
)
from lokarpg.translators.free_google import FreeGoogleTranslator


def _instant_clock_and_sleep() -> tuple[list[float], object, object]:
    now = [100.0]
    sleeps: list[float] = []

    def clock() -> float:
        return now[0]

    async def sleep_fn(delay: float) -> None:
        sleeps.append(delay)
        now[0] += delay

    return sleeps, clock, sleep_fn


def test_short_phrase_dict_bypasses_http_and_preserves_polysemy_and_wrappers() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=[])

    items = [
        TranslationItem(unit_id="u1", source_text="Thank goodness!", bucket="DIALOGUE"),
        TranslationItem(unit_id="u2", source_text="*sigh*", bucket="DIALOGUE"),
        TranslationItem(unit_id="u3", source_text="Back", bucket="UI_MENU"),
        TranslationItem(unit_id="u4", source_text="Back", bucket="CHOICE"),
        TranslationItem(unit_id="u5", source_text="Miss", bucket="BATTLE_LOG"),
        TranslationItem(unit_id="u6", source_text=r"\n<Lyra>Wait!\^", bucket="DIALOGUE"),
        TranslationItem(unit_id="u7", source_text="WATCH OUT!", bucket="DIALOGUE"),
    ]

    async def run() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(handler),
            sleep_fn=sleep_fn,
            clock=clock,
        ) as translator:
            return await translator.translate_batch(items)

    result = asyncio.run(run())
    assert calls == 0
    by_id = {r.unit_id: r for r in result.results}
    assert by_id["u1"].translated_text == "Syukurlah!"
    assert by_id["u2"].translated_text == "*menghela napas*"
    assert by_id["u3"].translated_text == "Kembali"
    assert by_id["u4"].translated_text == "Mundur"
    assert by_id["u5"].translated_text == "Meleset"
    assert by_id["u6"].translated_text == r"\n<Lyra>Tunggu!\^"
    assert by_id["u7"].translated_text == "AWAS!"


def test_clients5_post_multi_q_mapping_html_unescape_and_char_budget_split() -> None:
    seen_batches: list[list[str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.host == "clients5.google.com"
        assert request.url.params["client"] == "dict-chrome-ex"
        assert request.url.params["sl"] == "en"
        assert request.url.params["tl"] == "id"
        assert request.url.params["format"] == "html"
        form = parse_qs(request.content.decode("utf-8"))
        queries = form["q"]
        assert sum(len(q) for q in queries) <= 2000
        seen_batches.append(queries)
        return httpx.Response(
            200,
            json=[f"ID[{i}] &amp; &quot;ok&quot;: {q}" for i, q in enumerate(queries)],
        )

    long_a = "This is a moderately long RPG sentence " + ("word " * 250)
    long_b = "Another completely separate RPG sentence " + ("item " * 250)
    items = [
        TranslationItem(unit_id="a", source_text=long_a.strip(), bucket="DIALOGUE"),
        TranslationItem(unit_id="b", source_text=long_b.strip(), bucket="DIALOGUE"),
    ]

    async def run() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        limiter = AsyncRateLimiter(
            max_concurrency=1,
            min_delay=0.8,
            max_delay=1.5,
            sleep_fn=sleep_fn,
            clock=clock,
            rng=lambda: 0.5,
        )
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(handler),
            rate_limiter=limiter,
            sleep_fn=sleep_fn,
            clock=clock,
            max_batch_chars=2000,
        ) as translator:
            return await translator.translate_batch(items)

    result = asyncio.run(run())
    assert len(seen_batches) == 2
    assert '& "ok":' in result.results[0].translated_text
    assert result.results[1].unit_id == "b"


def test_gtx_fallback_joins_all_segments_and_bisects_on_mismatch_or_414() -> None:
    calls: list[tuple[str, int]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "clients5.google.com":
            form = parse_qs(request.content.decode("utf-8"))
            queries = form["q"]
            calls.append(("clients5", len(queries)))
            if len(queries) > 1:
                return httpx.Response(414, text="URI Too Long")
            # Force fallback to gtx on singleton via 500 from clients5.
            return httpx.Response(500, text="clients5 unavailable")

        # gtx GET endpoint: verify multi-segment data[0] joining and sl=en.
        assert request.url.params["sl"] == "en"
        assert request.url.params["tl"] == "id"
        q_text = request.url.params["q"]
        calls.append(("gtx", 1))
        payload = [
            [
                [f"Terjemahan bagian 1 ({q_text[:12]}), ", q_text, None, None],
                ["dan bagian 2.", q_text, None, None],
            ],
            None,
            "en",
        ]
        return httpx.Response(200, json=payload)

    items = [
        TranslationItem(
            unit_id="u1",
            source_text="First distinct dungeon line.",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="u2",
            source_text="Second distinct castle line.",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="u3",
            source_text="Third distinct forest line.",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="u4",
            source_text="Fourth distinct harbor line.",
            bucket="DIALOGUE",
        ),
    ]

    async def run() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(handler),
            sleep_fn=sleep_fn,
            clock=clock,
        ) as translator:
            return await translator.translate_batch(items)

    result = asyncio.run(run())
    assert all(not r.quarantined for r in result.results)
    assert all(
        "Terjemahan bagian 1" in r.translated_text and "dan bagian 2." in r.translated_text
        for r in result.results
    )
    assert ("clients5", 4) in calls
    assert ("clients5", 2) in calls
    assert ("clients5", 1) in calls
    assert ("gtx", 1) in calls


def test_shared_circuit_breaker_opens_on_429_without_binary_bisection() -> None:
    requested_batch_sizes: list[tuple[str, int]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        host = "clients5" if request.url.host == "clients5.google.com" else "gtx"
        if host == "clients5":
            q_count = len(parse_qs(request.content.decode("utf-8"))["q"])
        else:
            q_count = 1
        requested_batch_sizes.append((host, q_count))
        return httpx.Response(429, text="Too Many Requests")

    sleeps, clock, sleep_fn = _instant_clock_and_sleep()
    breaker = CircuitBreaker(
        failure_threshold=2,
        cooldown_seconds=30.0,
        jitter_ratio=0.0,
        clock=clock,
        rng=lambda: 0.0,
    )
    items = [
        TranslationItem(
            unit_id=f"u{i}",
            source_text=f"Unique quest sentence {i}.",
            bucket="DIALOGUE",
        )
        for i in range(8)
    ]

    async def run() -> BatchTranslationResult:
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(handler),
            circuit_breaker=breaker,
            sleep_fn=sleep_fn,
            clock=clock,
            max_rate_limit_retries=1,
            max_batch_items=8,
        ) as translator:
            return await translator.translate_batch(items)

    result = asyncio.run(run())
    # Must NEVER binary bisect from 8 -> 4 -> 2 -> 1 on HTTP 429.
    assert requested_batch_sizes == [("clients5", 8), ("clients5", 8)]
    assert breaker.state == "open"
    assert len(sleeps) >= 1
    assert all(r.quarantined is True for r in result.results)
    assert [r.translated_text for r in result.results] == [it.source_text for it in items]

    # Shared breaker also blocks immediate gtx/next-batch calls until cooldown elapses.
    with pytest.raises(CircuitBreakerOpenError):
        breaker.ensure_closed()


def test_three_tier_token_fallback_and_quarantine() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        form = parse_qs(request.content.decode("utf-8"))
        queries = form["q"]
        fmt = request.url.params.get("format", "html")
        outs: list[str] = []
        for q in queries:
            if "Clean sentence" in q:
                outs.append(q.replace("Clean sentence", "Kalimat bersih"))
            elif "Drops HTML" in q and fmt == "html":
                # Tier 1 failure: corrupts HTML tag <x id="0"/>.
                outs.append("Menjatuhkan HTML rusak")
            elif "Drops HTML" in q and fmt == "text":
                # Tier 2 recovery via free_plain mode.
                outs.append(q.replace("Drops HTML", "Pulih via plain"))
            elif q == "Mangles plain":
                outs.append("Segmen aman")
            elif q == "kept":
                outs.append("terjaga")
            elif "Mangles plain" in q:
                # Tier 1 & 2 both fail by dropping token; Tier 3 translates segment-by-segment.
                outs.append("Kalimat tanpa token")
            elif q == "Always invalid":
                # Force Tier 3 output to still fail Layer 3 via raw newline injection.
                outs.append("Baris\nrusak")
            elif "Always invalid" in q:
                outs.append("Hilang semua token")
            else:
                outs.append(q)
        return httpx.Response(200, json=outs)

    items = [
        TranslationItem(unit_id="t1", source_text=r"Clean sentence \N[1].", bucket="DIALOGUE"),
        TranslationItem(unit_id="t2", source_text=r"Drops HTML \N[1].", bucket="DIALOGUE"),
        TranslationItem(unit_id="t3", source_text=r"Mangles plain \V[1] kept", bucket="DIALOGUE"),
        TranslationItem(unit_id="t4", source_text=r"Always invalid \N[1]", bucket="DIALOGUE"),
    ]

    async def run() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(handler),
            sleep_fn=sleep_fn,
            clock=clock,
        ) as translator:
            return await translator.translate_batch(items)

    result = asyncio.run(run())
    by_id = {r.unit_id: r for r in result.results}

    assert by_id["t1"].quarantined is False
    assert by_id["t1"].translated_text == r"Kalimat bersih \N[1]."

    assert by_id["t2"].quarantined is False
    assert "fallback_free_plain" in by_id["t2"].qa_flags
    assert r"\N[1]" in by_id["t2"].translated_text

    assert by_id["t3"].quarantined is False
    assert "fallback_per_segment" in by_id["t3"].qa_flags
    assert by_id["t3"].translated_text == r"Segmen aman \V[1] terjaga"

    assert by_id["t4"].quarantined is True
    assert by_id["t4"].translated_text == r"Always invalid \N[1]"


def test_postedit_yaml_rules_pronouns_calques_honorifics_and_token_safety() -> None:
    editor = PostEditor()

    # Casual default: Saya/Anda/milik Anda -> Aku/Kamu/milikmu; Sayangnya/kesayangan untouched.
    out_casual = editor.postedit(
        r"\C[1]selamat pagi ! Sayangnya Saya melihat Anda dan pedang milik Anda di Red Potion ?",
        bucket="DIALOGUE",
        speaker="Lyra",
        protected_terms=("Red Potion",),
    )
    assert out_casual == (
        r"\C[1]Selamat pagi! Sayangnya aku melihat kamu dan pedang milikmu di Red Potion?"
    )

    # Mid-sentence color tag must NOT trigger forced capitalization.
    mid_color = editor.postedit(r"Ambil \C[2]pedang api\C[0] sekarang !", bucket="DIALOGUE")
    assert mid_color == r"Ambil \C[2]pedang api\C[0] sekarang!"

    # Formal speaker override keeps Saya / Anda.
    formal_king = editor.postedit(
        "Saya berterima kasih kepada Anda.",
        bucket="DIALOGUE",
        speaker="King",
    )
    assert formal_king == "Saya berterima kasih kepada Anda."

    # Calques, honorifics, and bucket scoping (Miss Lyra vs BATTLE_LOG Miss!).
    calques = editor.postedit(
        "Hey, Lord Aldric dan Miss Lyra mendapat Poin kesehatan, Poin sihir, Poin pengalaman! "
        "Naik tingkat !",
        bucket="DIALOGUE",
    )
    assert calques == "Hei, Tuan Aldric dan Nona Lyra mendapat HP, MP, EXP! Naik Level!"

    battle_out = editor.postedit("Tidak ada efek pada %1 !", bucket="BATTLE_LOG")
    assert battle_out == "Tidak mempan pada %1!"

    ui_out = editor.postedit("Lengkapi", bucket="UI_MENU")
    assert ui_out == "Pasang"

    # Protected DB term containing "Saya" or "Poin kesehatan" must stay untouched.
    db_safe = editor.postedit(
        "Gunakan Poin kesehatan untuk Anda.",
        bucket="DIALOGUE",
        speaker="Lyra",
        protected_terms=("Poin kesehatan",),
    )
    assert db_safe == "Gunakan Poin kesehatan untuk kamu."


def test_free_google_integrates_with_translation_cache_and_human_edit(tmp_path: Path) -> None:
    db_path = tmp_path / "free_cache.db"
    http_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        form = parse_qs(request.content.decode("utf-8"))
        return httpx.Response(200, json=[f"ID: {q}" for q in form["q"]])

    human_src = "Follow me into the ruins."
    human_key = build_cache_key(
        mode="free_html",
        provider="google_free",
        model_id="clients5+gtx",
        prompt_ver="v1",
        glossary_hash="none",
        pronoun_matrix_hash="none",
        style_guide_hash="none",
        speaker_id="Aldric",
        context_bucket="DIALOGUE",
        normalized_source=human_src,
    )

    items = [
        TranslationItem(
            unit_id="u_human",
            source_text=human_src,
            bucket="DIALOGUE",
            speaker="Aldric",
        ),
        TranslationItem(
            unit_id="u_mt",
            source_text="The ancient gate creaks open.",
            bucket="DIALOGUE",
            speaker="Lyra",
        ),
    ]

    async def run() -> tuple[BatchTranslationResult, BatchTranslationResult]:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        with TranslationCache(db_path) as cache:
            cache.upsert_translations(
                [
                    CacheEntry(
                        cache_key=human_key,
                        source_hash=hash_source_text(human_src),
                        context_bucket="DIALOGUE",
                        speaker_id="Aldric",
                        mode="free_html",
                        provider="google_free",
                        model_id="clients5+gtx",
                        source_text=human_src,
                        translated_text="Ikuti aku masuk ke reruntuhan.",
                        origin="human_edit",
                    )
                ]
            )
            async with FreeGoogleTranslator(
                cache=cache,
                transport=httpx.MockTransport(handler),
                sleep_fn=sleep_fn,
                clock=clock,
            ) as translator:
                first = await translator.translate_batch(items)
                second = await translator.translate_batch(items)
            return first, second

    first_res, second_res = asyncio.run(run())
    assert http_calls == 1
    assert first_res.results[0].translated_text == "Ikuti aku masuk ke reruntuhan."
    assert first_res.results[0].from_cache is True
    assert first_res.results[1].from_cache is False
    assert first_res.results[1].origin == "draft_mt"

    assert second_res.results[0].from_cache is True
    assert second_res.results[1].from_cache is True
    assert second_res.results[1].translated_text == first_res.results[1].translated_text


def test_short_phrases_json_has_no_unreachable_trailing_ellipsis() -> None:
    from lokarpg.translators.free_google import DEFAULT_SHORT_PHRASES_PATH

    data = json.loads(DEFAULT_SHORT_PHRASES_PATH.read_text(encoding="utf-8"))
    assert not any(key.endswith("...") for key in data["shared"])

    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=[])

    items = [
        TranslationItem(unit_id="s1", source_text="Phew...", bucket="DIALOGUE"),
        TranslationItem(unit_id="s2", source_text="Wait...", bucket="DIALOGUE"),
        TranslationItem(unit_id="s3", source_text="Right...", bucket="DIALOGUE"),
        TranslationItem(unit_id="s4", source_text="Right.", bucket="DIALOGUE"),
    ]

    async def run() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(handler),
            sleep_fn=sleep_fn,
            clock=clock,
        ) as translator:
            return await translator.translate_batch(items)

    res = asyncio.run(run())
    assert calls == 0
    by_id = {r.unit_id: r for r in res.results}
    assert by_id["s1"].translated_text == "Huft..."
    assert by_id["s2"].translated_text == "Tunggu..."
    assert by_id["s3"].translated_text == "Benar..."
    assert by_id["s4"].translated_text == "Benar."


def test_human_edit_cache_overrides_short_phrase_dictionary(tmp_path: Path) -> None:
    db_path = tmp_path / "override_cache.db"
    http_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        return httpx.Response(200, json=[])

    human_key = build_cache_key(
        mode="free_html",
        provider="google_free",
        model_id="clients5+gtx",
        prompt_ver="v1",
        glossary_hash="none",
        pronoun_matrix_hash="none",
        style_guide_hash="none",
        speaker_id="NARRATOR",
        context_bucket="UI_MENU",
        normalized_source="Save",
    )
    items = [
        TranslationItem(
            unit_id="exact_ui",
            source_text="Save",
            bucket="UI_MENU",
            speaker="NARRATOR",
        ),
        TranslationItem(
            unit_id="tm_ui",
            source_text="Save",
            bucket="UI_MENU",
            speaker="MenuActor",
        ),
    ]

    async def run() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        with TranslationCache(db_path) as cache:
            cache.upsert_translations(
                [
                    CacheEntry(
                        cache_key=human_key,
                        source_hash=hash_source_text("Save"),
                        context_bucket="UI_MENU",
                        speaker_id="NARRATOR",
                        mode="free_html",
                        provider="google_free",
                        model_id="clients5+gtx",
                        source_text="Save",
                        translated_text="Rekam",
                        origin="human_edit",
                    )
                ]
            )
            async with FreeGoogleTranslator(
                cache=cache,
                transport=httpx.MockTransport(handler),
                sleep_fn=sleep_fn,
                clock=clock,
            ) as translator:
                return await translator.translate_batch(items)

    res = asyncio.run(run())
    assert http_calls == 0
    assert res.results[0].translated_text == "Rekam"
    assert res.results[0].origin == "human_edit"
    assert res.results[0].from_cache is True
    assert res.results[1].translated_text == "Rekam"
    assert res.results[1].origin == "human_edit"
    assert res.results[1].from_cache is True


def test_dedup_groups_preserve_wrappers_case_stutter_and_terms() -> None:
    seen_queries: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        queries = parse_qs(request.content.decode("utf-8"))["q"]
        seen_queries.extend(queries)
        outs: list[str] = []
        for q in queries:
            if "Hurry forward!" in q:
                outs.append(q.replace("Hurry forward!", "Cepat maju!"))
            elif "Stop running!" in q:
                outs.append(q.replace("Stop running!", "Berhenti berlari!"))
            elif "Bring the " in q:
                outs.append(
                    q.replace("Bring the ", "Bawa ")
                    .replace("Crystal", "Kristal")
                    .replace(" now.", " sekarang.")
                )
            else:
                outs.append(q)
        return httpx.Response(200, json=outs)

    items = [
        TranslationItem(unit_id="d1", source_text="Hurry forward!", bucket="DIALOGUE"),
        TranslationItem(
            unit_id="d2",
            source_text=r"\n<Lyra>HURRY FORWARD!\^",
            bucket="DIALOGUE",
        ),
        TranslationItem(unit_id="d3", source_text="S-stop running!", bucket="DIALOGUE"),
        TranslationItem(unit_id="d4", source_text="Stop running!", bucket="DIALOGUE"),
        TranslationItem(
            unit_id="t_prot",
            source_text="Bring the Crystal now.",
            bucket="DIALOGUE",
            protected_terms=("Crystal",),
        ),
        TranslationItem(
            unit_id="t_unprot",
            source_text="Bring the Crystal now.",
            bucket="DIALOGUE",
            protected_terms=(),
        ),
    ]

    async def run() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(handler),
            sleep_fn=sleep_fn,
            clock=clock,
        ) as translator:
            return await translator.translate_batch(items)

    res = asyncio.run(run())
    # Four unique keys: Hurry forward, Stop running, Crystal-protected, and unprotected.
    assert len(seen_queries) == 4
    by_id = {r.unit_id: r for r in res.results}
    assert by_id["d1"].translated_text == "Cepat maju!"
    assert by_id["d2"].translated_text == r"\n<Lyra>CEPAT MAJU!\^"
    assert by_id["d3"].translated_text == "B-berhenti berlari!"
    assert by_id["d4"].translated_text == "Berhenti berlari!"
    assert by_id["t_prot"].translated_text == "Bawa Crystal sekarang."
    assert by_id["t_unprot"].translated_text == "Bawa Kristal sekarang."


def test_postedit_edge_cases_register_face_case_cleanup_and_escapes(tmp_path: Path) -> None:
    editor = PostEditor()

    assert editor.postedit("I miss you.", bucket="DIALOGUE") == "I miss you."
    assert editor.postedit("Don't miss the train.", bucket="DIALOGUE") == "Don't miss the train."
    assert (
        editor.postedit("Pedang ini milik Anda.", bucket="DIALOGUE", speaker="Hero")
        == "Pedang ini milikmu."
    )
    assert (
        editor.postedit("Milik Anda! MILIK ANDA!", bucket="DIALOGUE", speaker="Hero")
        == "Milikmu! MILIKMU!"
    )
    assert editor.postedit("HEY! ANDA!", bucket="DIALOGUE", speaker="Hero") == "HEI! KAMU!"
    assert editor.postedit("Tidak ada efek.", bucket="BATTLE_LOG") == "Tidak mempan."
    assert editor.postedit("Tidak ada efek.", bucket="DIALOGUE") == "Tidak ada efek."

    # Speaker style overrides default casual register.
    assert (
        editor.postedit(
            "Saya berterima kasih kepada Anda.",
            bucket="DIALOGUE",
            speaker="Lyra",
            speaker_style="formal",
        )
        == "Saya berterima kasih kepada Anda."
    )
    assert (
        editor.postedit(
            "Saya berterima kasih kepada Anda.",
            bucket="DIALOGUE",
            speaker="Lyra",
            speaker_style="netral",
        )
        == "Saya berterima kasih kepada Anda."
    )

    # Non-namebox escapes and digits must consume sentence start instead of over-capitalizing.
    assert (
        editor.postedit(r"\C[1]\N[1] mengambil pedang.", bucket="DIALOGUE")
        == r"\C[1]\N[1] mengambil pedang."
    )
    assert (
        editor.postedit(r"\C[1]100 emas terjatuh.", bucket="DIALOGUE") == r"\C[1]100 emas terjatuh."
    )
    assert editor.postedit(r"  \C[1]selamat pagi !", bucket="DIALOGUE") == r"  \C[1]Selamat pagi!"

    custom_yaml = tmp_path / "face_rules.yaml"
    custom_yaml.write_text(
        (
            "default_register: santai\n"
            "formal_speakers: []\n"
            "formal_face_names:\n"
            "  - People1_3\n"
            "  - Actor2\n"
            "registers:\n"
            "  santai:\n"
            '    - pattern: "Saya"\n'
            '      replacement: "Aku"\n'
            "      preserve_initial_case: true\n"
            '    - pattern: "Anda"\n'
            '      replacement: "Kamu"\n'
            "      preserve_initial_case: true\n"
            "  formal: []\n"
            "calques:\n"
            "  global: []\n"
            "  by_bucket: {}\n"
            "interjections_and_honorifics: []\n"
        ),
        encoding="utf-8",
    )
    face_editor = PostEditor(rules_path=custom_yaml)
    assert (
        face_editor.postedit(
            "Saya percaya kepada Anda.",
            bucket="DIALOGUE",
            speaker="face:People1_3",
        )
        == "Saya percaya kepada Anda."
    )
    assert (
        face_editor.postedit(
            "Saya percaya kepada Anda.",
            bucket="DIALOGUE",
            speaker="face:Actor2_5",
        )
        == "Saya percaya kepada Anda."
    )
    assert (
        face_editor.postedit(
            "Saya percaya kepada Anda.",
            bucket="DIALOGUE",
            speaker="face:People1_4",
        )
        == "Aku percaya kepada kamu."
    )


def test_tier3_preserves_protected_terms_and_quarantine_records_issues() -> None:
    tier3_queries: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        form = parse_qs(request.content.decode("utf-8"))
        queries = form["q"]
        outs: list[str] = []
        for q in queries:
            if q == "Keeps":
                tier3_queries.append(q)
                outs.append("Menjaga")
            elif q == "safe":
                tier3_queries.append(q)
                outs.append("aman")
            elif "Keeps" in q:
                # Tier 1 & Tier 2 drop the MV escape token to trigger Tier 3.
                outs.append("Menjaga ramuan")
            elif q == "Broken forever":
                tier3_queries.append(q)
                outs.append("Rusak\nselamanya")
            elif "Broken forever" in q:
                outs.append("Hilang token")
            else:
                tier3_queries.append(q)
                outs.append(q)
        return httpx.Response(200, json=outs)

    items = [
        TranslationItem(
            unit_id="p1",
            source_text=r"Keeps Red Potion \N[1] safe",
            bucket="DIALOGUE",
            protected_terms=("Red Potion",),
        ),
        TranslationItem(
            unit_id="p2",
            source_text=r"Broken forever \N[1]",
            bucket="DIALOGUE",
        ),
    ]

    async def run() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(handler),
            sleep_fn=sleep_fn,
            clock=clock,
        ) as translator:
            return await translator.translate_batch(items)

    res = asyncio.run(run())
    by_id = {r.unit_id: r for r in res.results}

    assert "Red Potion" not in tier3_queries
    assert by_id["p1"].quarantined is False
    assert by_id["p1"].translated_text == r"Menjaga Red Potion \N[1] aman"
    assert "fallback_per_segment" in by_id["p1"].qa_flags

    assert by_id["p2"].quarantined is True
    assert by_id["p2"].translated_text == r"Broken forever \N[1]"
    assert len(by_id["p2"].issues) >= 1
    assert res.stats["quarantined"] == 1


def test_clients5_5xx_falls_back_directly_to_gtx_and_isolates_item_failure() -> None:
    calls: list[tuple[str, int, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "clients5.google.com":
            queries = parse_qs(request.content.decode("utf-8"))["q"]
            calls.append(("clients5", len(queries), queries[0]))
            return httpx.Response(502, text="Bad Gateway")

        q_text = request.url.params["q"]
        calls.append(("gtx", 1, q_text))
        if "Beta" in q_text:
            return httpx.Response(500, text="gtx single failure")
        return httpx.Response(
            200,
            json=[[["Jalur ruang bawah tanah Alfa.", q_text, None, None]], None, "en"],
        )

    items = [
        TranslationItem(unit_id="c1", source_text="Alpha dungeon line.", bucket="DIALOGUE"),
        TranslationItem(unit_id="c2", source_text="Beta castle line.", bucket="DIALOGUE"),
    ]

    async def run() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(handler),
            sleep_fn=sleep_fn,
            clock=clock,
        ) as translator:
            return await translator.translate_batch(items)

    res = asyncio.run(run())
    by_id = {r.unit_id: r for r in res.results}

    # Retries clients5 once on 502 before falling back directly to gtx per item (no bisection).
    assert calls[:4] == [
        ("clients5", 2, "Alpha dungeon line."),
        ("clients5", 2, "Alpha dungeon line."),
        ("gtx", 1, "Alpha dungeon line."),
        ("gtx", 1, "Beta castle line."),
    ]
    assert ("clients5", 1, "Alpha dungeon line.") not in calls
    assert by_id["c1"].quarantined is False
    assert by_id["c1"].translated_text == "Jalur ruang bawah tanah Alfa."
    assert by_id["c2"].quarantined is True
    assert by_id["c2"].translated_text == "Beta castle line."


def test_clients5_bisects_on_400_and_mismatch_and_opens_breaker_on_403_503() -> None:
    mismatch_sizes: list[int] = []

    def mismatch_handler(request: httpx.Request) -> httpx.Response:
        queries = parse_qs(request.content.decode("utf-8"))["q"]
        mismatch_sizes.append(len(queries))
        if len(queries) > 1:
            return httpx.Response(200, json=["Only one returned"])
        return httpx.Response(200, json=[f"ID: {queries[0]}"])

    http400_sizes: list[int] = []

    def bad_request_handler(request: httpx.Request) -> httpx.Response:
        queries = parse_qs(request.content.decode("utf-8"))["q"]
        http400_sizes.append(len(queries))
        if len(queries) > 1:
            return httpx.Response(400, text="Bad Request")
        return httpx.Response(200, json=[f"OK: {queries[0]}"])

    items = [
        TranslationItem(unit_id="m1", source_text="First lantern room.", bucket="DIALOGUE"),
        TranslationItem(unit_id="m2", source_text="Second tavern room.", bucket="DIALOGUE"),
    ]

    async def run_bisect(
        handler: object,
    ) -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(handler),  # type: ignore[arg-type]
            sleep_fn=sleep_fn,
            clock=clock,
        ) as translator:
            return await translator.translate_batch(items)

    mismatch_res = asyncio.run(run_bisect(mismatch_handler))
    assert mismatch_sizes == [2, 1, 1]
    assert [r.translated_text for r in mismatch_res.results] == [
        "ID: First lantern room.",
        "ID: Second tavern room.",
    ]

    http400_res = asyncio.run(run_bisect(bad_request_handler))
    assert http400_sizes == [2, 1, 1]
    assert [r.translated_text for r in http400_res.results] == [
        "OK: First lantern room.",
        "OK: Second tavern room.",
    ]

    statuses = iter([403, 503])

    def rate_handler(request: httpx.Request) -> httpx.Response:
        code = next(statuses, 503)
        return httpx.Response(code, text="Rate blocked")

    sleeps, clock, sleep_fn = _instant_clock_and_sleep()
    breaker = CircuitBreaker(
        failure_threshold=2,
        cooldown_seconds=20.0,
        jitter_ratio=0.0,
        clock=clock,
        rng=lambda: 0.0,
    )

    async def run_rate_limit() -> BatchTranslationResult:
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(rate_handler),
            circuit_breaker=breaker,
            sleep_fn=sleep_fn,
            clock=clock,
            max_rate_limit_retries=1,
        ) as translator:
            return await translator.translate_batch(items)

    rate_res = asyncio.run(run_rate_limit())
    assert breaker.state == "open"
    assert len(sleeps) >= 1
    assert all(r.quarantined is True for r in rate_res.results)


def test_async_rate_limiter_enforces_concurrency_and_staggered_delays() -> None:
    sleeps, clock, sleep_fn = _instant_clock_and_sleep()
    limiter = AsyncRateLimiter(
        max_concurrency=2,
        min_delay=0.8,
        max_delay=1.5,
        sleep_fn=sleep_fn,
        clock=clock,
        rng=lambda: 0.5,
    )
    active = 0
    max_active = 0

    async def worker() -> None:
        nonlocal active, max_active
        async with limiter:
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0)
            active -= 1

    async def run_all() -> None:
        await asyncio.gather(worker(), worker(), worker())

    asyncio.run(run_all())
    assert max_active <= 2
    assert len(sleeps) == 2
    assert all(delay == pytest.approx(1.15) for delay in sleeps)


def test_circuit_breaker_open_half_open_and_recovery_lifecycle() -> None:
    now = [100.0]
    breaker = CircuitBreaker(
        failure_threshold=3,
        cooldown_seconds=10.0,
        jitter_ratio=0.0,
        clock=lambda: now[0],
        rng=lambda: 0.0,
    )

    breaker.record_failure()
    breaker.record_failure()
    assert breaker.state == "closed"

    breaker.record_failure()
    assert breaker.state == "open"
    with pytest.raises(CircuitBreakerOpenError):
        breaker.ensure_closed()

    # Success signals emitted before cooldown expires must not prematurely close the breaker.
    breaker.record_success()
    assert breaker.state == "open"

    now[0] += 10.0
    assert breaker.state == "half_open"

    # Single failure in half_open immediately re-opens without waiting for failure_threshold.
    breaker.record_failure()
    assert breaker.state == "open"

    now[0] += 10.0
    assert breaker.state == "half_open"
    breaker.record_success()
    assert breaker.state == "closed"
    breaker.ensure_closed()


def test_clients5_puts_metadata_in_url_params_not_only_form_body() -> None:
    """Verify Google 302 `/sorry/index` contract passes when metadata uses URL query params."""
    seen: list[tuple[str, dict[str, str], list[str]]] = []

    def live_contract_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "clients5.google.com":
            params = dict(request.url.params)
            body_form = parse_qs(request.content.decode("utf-8"))
            seen.append(("clients5", params, body_form.get("q", [])))
            has_query_meta = (
                params.get("client") == "dict-chrome-ex"
                and params.get("sl") == "en"
                and params.get("tl") == "id"
                and params.get("format") in ("html", "text")
            )
            if not has_query_meta:
                return httpx.Response(
                    302,
                    headers={"Location": "https://www.google.com/sorry/index"},
                    text="302 Moved",
                )
            return httpx.Response(200, json=[f"Halo: {q}" for q in body_form["q"]])

        seen.append(("gtx", dict(request.url.params), []))
        return httpx.Response(429, text="gtx rate limited")

    items = [
        TranslationItem(unit_id="u1", source_text="Hello world!", bucket="DIALOGUE"),
        TranslationItem(unit_id="u2", source_text="The stars shimmer tonight.", bucket="DIALOGUE"),
    ]

    async def run() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(live_contract_handler),
            sleep_fn=sleep_fn,
            clock=clock,
        ) as translator:
            return await translator.translate_batch(items)

    res = asyncio.run(run())
    assert all(not r.quarantined for r in res.results)
    assert res.results[0].translated_text == "Halo: Hello world!"
    assert res.results[1].translated_text == "Halo: The stars shimmer tonight."
    assert [host for host, _, _ in seen] == ["clients5"]


def test_postedit_mid_sentence_pronouns_natural_possessives_and_i_do_short_phrases() -> None:
    editor = PostEditor()

    # Mid-sentence Anda/Saya -> lowercase kamu/aku; sentence-start -> capitalized Kamu/Aku.
    assert (
        editor.postedit("Apakah itu keputusan Anda?", bucket="DIALOGUE", speaker="Hero")
        == "Apakah itu keputusan kamu?"
    )
    assert (
        editor.postedit(
            "Bantu \\C[2]Saya\\C[0] dulu! Anda siap?", bucket="DIALOGUE", speaker="Hero"
        )
        == "Bantu \\C[2]aku\\C[0] dulu! Kamu siap?"
    )
    assert (
        editor.postedit(
            "\\n<Lyra>Saya siap! Mereka menunggu Anda.", bucket="DIALOGUE", speaker="Lyra"
        )
        == "\\n<Lyra>Aku siap! Mereka menunggu kamu."
    )

    # Literal possessives and stiff textbook words in DIALOGUE / CHOICE (santai).
    possessives = editor.postedit(
        "Maafkan pertanyaan Anda tentang studi saya, hidup saya, rumah saya, nama saya, "
        "teman saya, tangan saya, hati saya, keluarga saya, suara saya, dan mata saya.",
        bucket="DIALOGUE",
        speaker="Hero",
    )
    assert possessives == (
        "Maafkan pertanyaanmu tentang studiku, hidupku, rumahku, namaku, "
        "temanku, tanganku, hatiku, keluargaku, suaraku, dan mataku."
    )

    casual = editor.postedit(
        "Ya Tuhanku! Sayangku pergi sehingga aku tidak dapat menemuinya. Oh Tuhanku!",
        bucket="CHOICE",
    )
    assert casual == "Ya Tuhan! Sayang pergi jadi aku tidak bisa menemuinya. Ya Tuhan!"

    # Stiff lexical swaps stay scoped to DIALOGUE/CHOICE so UI/SYSTEM strings remain untouched.
    assert editor.postedit("Tidak dapat menyimpan.", bucket="UI_MENU") == "Tidak dapat menyimpan."

    # Short phrases "I do!" and "I do." bypass Google Translate wedding literal.
    calls = 0

    def fail_if_called(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(500)

    items = [
        TranslationItem(unit_id="d1", source_text="I do!", bucket="DIALOGUE"),
        TranslationItem(unit_id="d2", source_text="I do.", bucket="DIALOGUE"),
    ]
    _, clock, sleep_fn = _instant_clock_and_sleep()

    async def run() -> BatchTranslationResult:
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(fail_if_called),
            sleep_fn=sleep_fn,
            clock=clock,
        ) as tr:
            return await tr.translate_batch(items)

    res = asyncio.run(run())
    assert calls == 0
    assert [r.translated_text for r in res.results] == ["Aku serius!", "Aku serius."]


def test_gtx_rate_limit_does_not_trip_clients5_breaker() -> None:
    """HTTP 429 on gtx fallback must never trip clients5's circuit breaker."""
    batch_num = 0

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "clients5.google.com":
            queries = parse_qs(request.content.decode("utf-8"))["q"]
            if batch_num == 1:
                return httpx.Response(502, text="transient clients5 error")
            return httpx.Response(200, json=[f"Terjemahan: {q}" for q in queries])
        return httpx.Response(429, text="gtx IP rate-limited")

    _, clock, sleep_fn = _instant_clock_and_sleep()
    breaker = CircuitBreaker(
        failure_threshold=2,
        cooldown_seconds=30.0,
        jitter_ratio=0.0,
        clock=clock,
        rng=lambda: 0.0,
    )

    async def run() -> tuple[BatchTranslationResult, BatchTranslationResult, str]:
        nonlocal batch_num
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(handler),
            circuit_breaker=breaker,
            sleep_fn=sleep_fn,
            clock=clock,
            max_rate_limit_retries=0,
        ) as translator:
            batch_num = 1
            res1 = await translator.translate_batch(
                [
                    TranslationItem(
                        unit_id="a1",
                        source_text="First gate closes.",
                        bucket="DIALOGUE",
                    ),
                    TranslationItem(
                        unit_id="a2",
                        source_text="Second gate locks.",
                        bucket="DIALOGUE",
                    ),
                    TranslationItem(
                        unit_id="a3",
                        source_text="Third gate opens.",
                        bucket="DIALOGUE",
                    ),
                ]
            )
            batch_num = 2
            res2 = await translator.translate_batch(
                [
                    TranslationItem(
                        unit_id="b1",
                        source_text="The village lantern shines.",
                        bucket="DIALOGUE",
                    )
                ]
            )
            return res1, res2, translator.circuit_breaker.state

    res1, res2, final_state = asyncio.run(run())
    assert all(r.quarantined for r in res1.results)
    assert final_state == "closed"
    assert res2.results[0].quarantined is False
    assert res2.results[0].translated_text == "Terjemahan: The village lantern shines."


def test_possessive_clitics_netral_formal_verb_guards_and_casual_line() -> None:
    """Verify aku/-ku and kamu/-mu collapse safely without touching verbs or formal speakers."""

    def mt_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[
                ("Aku harus menyelesaikan studi aku dulu, sehingga aku dapat memandu Alden besok!")
            ],
        )

    item = TranslationItem(
        unit_id="casual_dialogue_1",
        source_text="I must finish my studies first, so I can guide Alden tomorrow!",
        bucket="DIALOGUE",
    )
    _, clock, sleep_fn = _instant_clock_and_sleep()

    async def run() -> BatchTranslationResult:
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(mt_handler),
            sleep_fn=sleep_fn,
            clock=clock,
        ) as tr:
            return await tr.translate_batch([item])

    mt_res = asyncio.run(run())
    assert mt_res.results[0].translated_text == (
        "Aku harus menyelesaikan studiku dulu, jadi aku bisa memandu Alden besok!"
    )

    editor = PostEditor()
    casual_mt = "Aku harus menyelesaikan studi aku dulu, sehingga aku dapat memandu Alden besok!"
    expected_casual = "Aku harus menyelesaikan studiku dulu, jadi aku bisa memandu Alden besok!"
    assert editor.postedit(casual_mt, bucket="DIALOGUE") == expected_casual
    assert editor.postedit(casual_mt, bucket="DIALOGUE", speaker_style="netral") == expected_casual
    assert editor.postedit(casual_mt, bucket="DIALOGUE", speaker="King") == casual_mt

    # Both kamu and Anda collapse for curated RPG nouns; case-insensitive bucket match works too.
    assert editor.postedit("Apa pertanyaan kamu?", bucket="dialogue") == "Apa pertanyaanmu?"  # type: ignore[arg-type]
    assert editor.postedit("Apa pertanyaan Anda?", bucket="CHOICE") == "Apa pertanyaanmu?"
    assert editor.postedit("Mereka datang di rumah kamu.", bucket="DIALOGUE") == (
        "Mereka datang di rumahmu."
    )
    assert editor.postedit("Dia teman kamu.", bucket="DIALOGUE") == "Dia temanmu."
    assert editor.postedit("Ambil tas aku di kamar kamu!", bucket="DIALOGUE") == (
        "Ambil tasku di kamarmu!"
    )
    assert editor.postedit("Rahasia aku dan kekuatan kamu.", bucket="DIALOGUE") == (
        "Rahasiaku dan kekuatanmu."
    )

    # Prepositions & verbs preceding aku/kamu must NEVER receive -ku/-mu suffixes.
    assert (
        editor.postedit("Aku punya pertanyaan untuk kamu.", bucket="DIALOGUE")
        == "Aku punya pertanyaan untuk kamu."
    )
    assert editor.postedit("Tolong bantu aku!", bucket="DIALOGUE") == "Tolong bantu aku!"
    assert (
        editor.postedit("Aku melihat kamu di sana.", bucket="DIALOGUE")
        == "Aku melihat kamu di sana."
    )
    assert editor.postedit("Tunggu aku!", bucket="DIALOGUE") == "Tunggu aku!"
    assert editor.postedit("Aku ajak kamu pergi.", bucket="DIALOGUE") == "Aku ajak kamu pergi."
    assert editor.postedit("Tolong percaya aku.", bucket="DIALOGUE") == "Tolong percaya aku."


def test_free_mode_cache_invalidates_when_postedit_or_short_phrases_change(
    tmp_path: Path,
) -> None:
    """Changing postedit rules or short phrases must bust stale Mode Gratis SQLite cache keys."""
    from lokarpg.core.cache import compute_free_rules_fingerprint

    fp1 = compute_free_rules_fingerprint()
    assert len(fp1) == 64

    db_path = tmp_path / "rules_cache.db"
    rules_path = tmp_path / "rules.yaml"
    phrases_path = tmp_path / "phrases.json"

    base_rules = (
        "default_register: santai\n"
        "formal_speakers: []\n"
        "formal_face_names: []\n"
        "registers:\n"
        "  santai:\n"
        '    - pattern: "dapat"\n'
        '      replacement: "dapat"\n'
        "  netral: []\n"
        "  formal: []\n"
        "calques:\n"
        "  global: []\n"
        "  by_bucket: {}\n"
        "interjections_and_honorifics: []\n"
    )
    rules_path.write_text(base_rules, encoding="utf-8")
    phrases_path.write_text('{"by_bucket": {}, "shared": {}}', encoding="utf-8")

    custom_fp_v1 = compute_free_rules_fingerprint(rules_path, phrases_path)
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=["Aku dapat mencoba lagi."])

    item = TranslationItem(
        unit_id="r1", source_text="I can try again.", bucket="DIALOGUE", speaker="Hero"
    )
    human_item = TranslationItem(unit_id="h1", source_text="Keep human edit.", bucket="DIALOGUE")
    _, clock, sleep_fn = _instant_clock_and_sleep()

    with TranslationCache(db_path) as cache:
        cache.upsert_translations(
            [
                CacheEntry(
                    cache_key=build_cache_key(
                        mode="human",
                        provider="manual",
                        model_id="xlsx",
                        prompt_ver="v1",
                        glossary_hash="none",
                        pronoun_matrix_hash="none",
                        style_guide_hash="none",
                        speaker_id="NARRATOR",
                        context_bucket="DIALOGUE",
                        normalized_source=human_item.source_text,
                    ),
                    source_hash=hash_source_text(human_item.source_text),
                    context_bucket="DIALOGUE",
                    speaker_id="NARRATOR",
                    mode="human",
                    provider="manual",
                    model_id="xlsx",
                    source_text=human_item.source_text,
                    translated_text="Suntingan manual tetap aman.",
                    origin="human_edit",
                )
            ]
        )

        async def run_pass() -> BatchTranslationResult:
            async with FreeGoogleTranslator(
                cache=cache,
                transport=httpx.MockTransport(handler),
                post_editor=PostEditor(rules_path=rules_path),
                short_phrases_path=phrases_path,
                sleep_fn=sleep_fn,
                clock=clock,
            ) as tr:
                return await tr.translate_batch([item, human_item])

        res_v1 = asyncio.run(run_pass())
        assert res_v1.results[0].translated_text == "Aku dapat mencoba lagi."
        assert res_v1.results[0].from_cache is False
        assert calls == 1

        # Update YAML rule cleanly without deleting cache.db.
        rules_path.write_text(
            base_rules.replace('replacement: "dapat"', 'replacement: "bisa"'),
            encoding="utf-8",
        )
        custom_fp_v2 = compute_free_rules_fingerprint(rules_path, phrases_path)
        assert custom_fp_v2 != custom_fp_v1

        res_v2 = asyncio.run(run_pass())
        assert calls == 2
        assert res_v2.results[0].from_cache is False
        assert res_v2.results[0].translated_text == "Aku bisa mencoba lagi."
        assert res_v2.results[1].translated_text == "Suntingan manual tetap aman."
        assert res_v2.results[1].from_cache is True


def test_postedit_replaces_forbidden_tech_words_decades_and_busts_cache(
    tmp_path: Path,
) -> None:
    """v0.2 forbidden words/decades replace deterministically and bust Free SQLite cache."""
    from lokarpg.core.cache import compute_free_rules_fingerprint
    from lokarpg.l10n.en_id.postedit import DEFAULT_FORBIDDEN_WORDS_PATH

    assert DEFAULT_FORBIDDEN_WORDS_PATH.is_file()
    assert "lokarpg" in DEFAULT_FORBIDDEN_WORDS_PATH.parts

    editor = PostEditor()
    raw = (
        "Cek gawai dan telepon genggam untuk surel daring atau luring lewat pranala, "
        "pakai tetikus, papan ketik, lalu swafoto lagu tahun 90-an dan film 90-an, ya tuhanku!"
    )
    cleaned = editor.postedit(raw, bucket="DIALOGUE")
    assert cleaned == (
        "Cek HP dan HP untuk email daring atau offline lewat link, "
        "pakai mouse, keyboard, lalu selfie lagu tahun 90an dan film tahun 90an, ya Tuhan!"
    )

    custom_fw = tmp_path / "forbidden.yaml"
    custom_fw.write_text(
        'replacements:\n  - pattern: "gawai"\n    replacement: "HP"\n',
        encoding="utf-8",
    )
    fp_a = compute_free_rules_fingerprint(forbidden_words_path=custom_fw)

    db_path = tmp_path / "fw_cache.db"
    calls = 0

    def mt_handler(_req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=["Buka gawai sekarang!"])

    item = TranslationItem(unit_id="fw_c1", source_text="Open your phone now!", bucket="DIALOGUE")
    _, clock, sleep_fn = _instant_clock_and_sleep()

    with TranslationCache(db_path) as cache:

        async def run_once() -> BatchTranslationResult:
            async with FreeGoogleTranslator(
                cache=cache,
                transport=httpx.MockTransport(mt_handler),
                post_editor=PostEditor(forbidden_words_path=custom_fw),
                sleep_fn=sleep_fn,
                clock=clock,
            ) as tr:
                return await tr.translate_batch([item])

        r1 = asyncio.run(run_once())
        assert r1.results[0].translated_text == "Buka HP sekarang!"
        assert r1.results[0].from_cache is False
        assert calls == 1

        custom_fw.write_text(
            'replacements:\n  - pattern: "gawai"\n    replacement: "ponsel"\n',
            encoding="utf-8",
        )
        fp_b = compute_free_rules_fingerprint(forbidden_words_path=custom_fw)
        assert fp_b != fp_a

        r2 = asyncio.run(run_once())
        assert r2.results[0].translated_text == "Buka ponsel sekarang!"
        assert r2.results[0].from_cache is False
        assert calls == 2

    # Ensure _cleanup_punctuation cleans colons/punctuation without gluing ASCII emoticons.
    emoticon_line = PostEditor().postedit(
        "Bagus :D! Lucu :3 dan aman :) , bukan ? Pukul 10 : 30 ya !",
        bucket="DIALOGUE",
    )
    assert emoticon_line == "Bagus :D! Lucu :3 dan aman :), bukan? Pukul 10: 30 ya!"


def test_postedit_v021_spacing_ellipsis_and_smartphone_clitics() -> None:
    """Verify comma->escape spacing, ellipsis->word spacing, and ponsel cerdas -> HP mu."""
    editor = PostEditor()
    assert (
        editor.postedit(
            r"Berhenti,\N[1]! Tunggu...apakah itu benar...?! Jangan...",
            bucket="DIALOGUE",
        )
        == r"Berhenti, \N[1]! Tunggu... apakah itu benar...?! Jangan..."
    )

    assert (
        editor.postedit(
            "Cek ponsel cerdas kamu dan telepon pintar aku sekarang!",
            bucket="DIALOGUE",
        )
        == "Cek HP mu dan HP ku sekarang!"
    )


def test_postedit_deep_indonesian_naturalization_from_rulebooks() -> None:
    """Verify expanded SFW rulebook replacements, clitics, connectors, and short phrases."""
    editor = PostEditor()

    # Stiff tech calques, machine artifacts, and hyphenated loanwords -> natural ID.
    assert editor.postedit(
        "Cek telepon seluler kamu di laman itu, buka pos-el atau posel lewat "
        "aplikasi percakapan pakai papan tombol, ya tuhanku!",
        bucket="DIALOGUE",
    ) == (
        "Cek HP mu di situs itu, buka email atau email lewat aplikasi chat "
        "pakai keyboard, ya Tuhan!"
    )
    assert editor.postedit("Buka halaman buku harianmu.", bucket="DIALOGUE") == (
        "Buka halaman buku harianmu."
    )
    assert (
        editor.postedit(
            "Oh Tuhanku! Aku tetemu dia selarang dengan browsertku dan tanganku baal.",
            bucket="DIALOGUE",
        )
        == "Ya Tuhan! Aku ketemu dia sekarang dengan browserku dan tanganku kebas."
    )
    # Capitalized proper noun Baal must stay intact.
    assert editor.postedit("Baal menunggu di altar.", bucket="DIALOGUE") == (
        "Baal menunggu di altar."
    )
    assert editor.postedit(
        "Aku nggak bakal sudi menunggu lama sekali di ruangan kecil sekali ini, cepat sekali! "
        "Mereka bilang itu bodoh sekali.",
        bucket="DIALOGUE",
        speaker="Hero",
    ) == (
        "Aku ogah banget menunggu lama banget di ruangan kecil banget ini, cepat banget! "
        "Mereka bilang itu bodoh banget."
    )
    assert editor.postedit(
        "Jangan di-ghosting atau nge-chat HP-mu dengan vibes-nya dan outfit-nya saat non-stop "
        "pakai make-up, nanti di-ban loh!",
        bucket="DIALOGUE",
    ) == (
        "Jangan dighosting atau ngechat HP mu dengan vibesnya dan outfitnya saat nonstop "
        "pakai makeup, nanti diban lho!"
    )

    # Stiff formal connectors & extended clitics apply in DIALOGUE/CHOICE (santai/netral),
    # leaving UI_MENU and formal speakers untouched.
    assert editor.postedit(
        "Mengapa dia memiliki pedang kamu apabila maksud kamu jelas, tetapi aku salah aku "
        "di toko kamu dan nyawa kamu dalam bahaya?",
        bucket="DIALOGUE",
    ) == (
        "Kenapa dia punya pedangmu kalau maksudmu jelas, tapi aku salah aku "
        "di tokomu dan nyawamu dalam bahaya?"
    )
    assert editor.postedit("Apa kabar kamu dan urusan kamu?", bucket="CHOICE") == (
        "Apa kabarmu dan urusanmu?"
    )
    assert (
        editor.postedit(
            "Mengapa dia memiliki kunci apabila tidak dapat keluar, tetapi aman?",
            bucket="UI_MENU",
        )
        == "Mengapa dia memiliki kunci apabila tidak dapat keluar, tetapi aman?"
    )
    assert (
        editor.postedit(
            "Mengapa Raja memiliki pedang itu apabila musuh dapat masuk, tetapi bertahan?",
            bucket="DIALOGUE",
            speaker="King",
        )
        == "Mengapa Raja memiliki pedang itu apabila musuh dapat masuk, tetapi bertahan?"
    )

    # Naturalized short RPG phrases avoid textbook calques ("Jangan khawatir.", "[adj] sekali").
    calls = 0

    def fail_if_called(_req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(500)

    async def run_short() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(fail_if_called),
            sleep_fn=sleep_fn,
            clock=clock,
        ) as tr:
            return await tr.translate_batch(
                [
                    TranslationItem(
                        unit_id="sp1",
                        source_text="Don't worry.",
                        bucket="DIALOGUE",
                        speaker="Hero",
                    ),
                    TranslationItem(
                        unit_id="sp2", source_text="Amazing!", bucket="DIALOGUE", speaker="Hero"
                    ),
                    TranslationItem(
                        unit_id="sp3", source_text="How awful", bucket="DIALOGUE", speaker="Hero"
                    ),
                    TranslationItem(
                        unit_id="sp4", source_text="I see.", bucket="DIALOGUE", speaker="Hero"
                    ),
                ]
            )

    res = asyncio.run(run_short())
    assert calls == 0
    assert [r.translated_text for r in res.results] == [
        "Tenang saja.",
        "Keren banget!",
        "Mengerikan banget",
        "Oh begitu.",
    ]

    assert editor.postedit("Simpan di ponsel kamu dulu.", bucket="DIALOGUE") == (
        "Simpan di ponselmu dulu."
    )


def test_ws7_free_mode_calques_color_preposition_and_fingerprint_invalidation(
    tmp_path: Path,
) -> None:
    from lokarpg.core.cache import compute_free_rules_fingerprint
    from lokarpg.core.shield import shield_text, unshield_text

    editor = PostEditor()

    # 1. ", bukan?" -> ", kan?" in santai/netral dialogue & choice, untouched in formal/UI.
    assert (
        editor.postedit("Kamu sudah makan, bukan?", bucket="DIALOGUE", speaker="Alden")
        == "Kamu sudah makan, kan?"
    )
    assert (
        editor.postedit("Dia temanmu, bukan?", bucket="CHOICE", speaker_style="netral")
        == "Dia temanmu, kan?"
    )
    assert (
        editor.postedit("Anda setuju, bukan?", bucket="DIALOGUE", speaker="King")
        == "Anda setuju, bukan?"
    )

    # 2. "Aku pikir" / "Saya pikir" -> "Kurasa"
    assert editor.postedit("Aku pikir Alden benar.", bucket="DIALOGUE") == "Kurasa Alden benar."
    assert (
        editor.postedit("Kalau aku pikir lagi, itu masuk akal.", bucket="DIALOGUE")
        == "Kalau kurasa lagi, itu masuk akal."
    )
    assert (
        editor.postedit("Saya pikir itu rencana bagus.", bucket="DIALOGUE", speaker_style="netral")
        == "Kurasa itu rencana bagus."
    )

    # 3. "mencoba untuk " -> "berusaha "
    assert (
        editor.postedit("Lina mencoba untuk membantu Raka.", bucket="DIALOGUE")
        == "Lina berusaha membantu Raka."
    )

    # 4. "tahu begitu" -> "memang tahu"
    assert (
        editor.postedit("Aku tahu begitu sejak awal.", bucket="DIALOGUE")
        == "Aku memang tahu sejak awal."
    )

    # 5. "kue keju" -> "cheesecake"
    assert (
        editor.postedit("Alden membeli kue keju di toko.", bucket="DIALOGUE")
        == "Alden membeli cheesecake di toko."
    )

    # 6. Prepositions before color tags ("untuk" / "buat") survive shield + unshield + postedit.
    for prep in ("untuk", "buat"):
        payload = shield_text("A gift for \\C[3]Alden\\C[0]!", mode="free_html")
        translated_masked = payload.masked_text.replace("A gift for ", f"Hadiah {prep} ")
        restored = unshield_text(translated_masked, payload)
        final = editor.postedit(restored, bucket="DIALOGUE", protected_terms=("Alden",))
        assert final == f"Hadiah {prep} \\C[3]Alden\\C[0]!"

    # 7. Fingerprint changes when postedit_rules_id.yaml changes (auto cache invalidation).
    from lokarpg.l10n.en_id.postedit import DEFAULT_POSTEDIT_RULES_PATH

    baseline_fp = compute_free_rules_fingerprint()
    modified_rules = tmp_path / "postedit_rules_id.yaml"
    modified_rules.write_text(
        DEFAULT_POSTEDIT_RULES_PATH.read_text(encoding="utf-8") + "\n# ws7-test-marker\n",
        encoding="utf-8",
    )
    assert compute_free_rules_fingerprint(rules_path=modified_rules) != baseline_fp


def test_postedit_normalizes_free_mt_leetspeak_artifacts_and_preserves_tech_tokens() -> None:
    """Normalize upstream Google Free MT leetspeak artifacts without touching technical tokens."""
    editor = PostEditor()

    # Case-preserving normalization across base stem, clitics (-nya/-ku/-mu), and clinical -l.
    assert editor.postedit("Pemeriksaan anatomi v4gina tercatat normal.", bucket="DIALOGUE") == (
        "Pemeriksaan anatomi vagina tercatat normal."
    )
    assert editor.postedit("Kondisi jaringan v4ginanya stabil.", bucket="DIALOGUE") == (
        "Kondisi jaringan vaginanya stabil."
    )
    assert editor.postedit("Kondisi v4gina-nya, v4ginaku, dan v4ginamu.", bucket="DIALOGUE") == (
        "Kondisi vaginanya, vaginaku, dan vaginamu."
    )
    assert editor.postedit(
        "V4gina dan V4ginanya serta pemeriksaan V4ginal.", bucket="DIALOGUE"
    ) == ("Vagina dan Vaginanya serta pemeriksaan Vaginal.")
    assert editor.postedit("CATATAN ANATOMI V4GINA DAN V4GINANYA!", bucket="DIALOGUE") == (
        "CATATAN ANATOMI VAGINA DAN VAGINANYA!"
    )

    # Technical identifiers, version tags, map IDs, and MV escape codes must remain 100% intact.
    tech_sample = (
        r"Protokol v4 dan v4.0 di sektor A1, Map001, serta Map004 bernilai \V[4] dan \C[4]V4\C[0]."
    )
    assert editor.postedit(tech_sample, bucket="DIALOGUE") == tech_sample

    # End-to-end FreeGoogleTranslator verification with synthetic clinical payload.
    def mt_handler(request: httpx.Request) -> httpx.Response:
        queries = parse_qs(request.content.decode("utf-8"))["q"]
        outs = [
            q.replace(
                "Clinical log records anatomical mucosa and tissue on v4.0 in ",
                "Catatan klinis merekam mukosa v4gina dan jaringan v4ginanya pada v4.0 di ",
            )
            for q in queries
        ]
        return httpx.Response(200, json=outs)

    item = TranslationItem(
        unit_id="u_leet_clinical",
        source_text=(
            r"Clinical log records anatomical mucosa and tissue on v4.0 in Map004 [\V[4]]."
        ),
        bucket="DIALOGUE",
        protected_terms=("Map004",),
    )

    async def run() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(mt_handler),
            sleep_fn=sleep_fn,
            clock=clock,
        ) as translator:
            return await translator.translate_batch([item])

    res = asyncio.run(run())
    assert res.results[0].quarantined is False
    assert res.results[0].translated_text == (
        r"Catatan klinis merekam mukosa vagina dan jaringan vaginanya pada v4.0 di Map004 [\V[4]]."
    )


def test_dummy_name_survival_triggers_tier1_and_tier2_fallback_and_masks_possessives() -> None:
    """Cluster 2: dummy name loss falls back Tier 1->2->3; possessives/objects unshield cleanly."""
    from lokarpg.translators.free_google import _all_dummy_names_preserved

    assert _all_dummy_names_preserved("Teks bebas tanpa nama.", {}) is True
    assert _all_dummy_names_preserved("Pegang tangan Alex.", {"Alex": "Metcalfe"}) is True
    assert _all_dummy_names_preserved("Pegang tangan alex.", {"Alex": "Metcalfe"}) is True
    assert _all_dummy_names_preserved("Pegang tangan Alexander.", {"Alex": "Metcalfe"}) is False
    assert (
        _all_dummy_names_preserved("Alex menemui dia.", {"Alex": "Metcalfe", "Maya": "Logan"})
        is False
    )

    def handler(request: httpx.Request) -> httpx.Response:
        queries = parse_qs(request.content.decode("utf-8"))["q"]
        fmt = request.url.params.get("format", "html")
        outs: list[str] = []
        for q in queries:
            if "Visit " in q and "workshop." in q and fmt == "html":
                # Tier 1 drops dummy name on prose with zero MV escapes -> must trigger Tier 2.
                outs.append("Kunjungi bengkel dia.")
            elif "Visit " in q and "workshop." in q and fmt == "text":
                # Tier 2 keeps dummy name intact.
                outs.append(q.replace("Visit ", "Kunjungi bengkel ").replace("'s workshop.", "."))
            elif q == "Meet":
                outs.append("Temui")
            elif q == "outside.":
                outs.append("di luar.")
            elif "Meet " in q and "outside." in q:
                # Both Tier 1 and Tier 2 drop dummy name -> must fall back to Tier 3.
                outs.append("Temui seseorang di luar.")
            elif "Hold " in q and "'s hand." in q:
                outs.append(q.replace("Hold ", "Pegang tangan ").replace("'s hand.", "."))
            elif "Wait, you lost to " in q:
                outs.append(q.replace("Wait, you lost to ", "Tunggu, Anda kalah dari "))
            elif "Check " in q and "'s lantern." in q:
                outs.append(q.replace("Check ", "Periksa lentera ").replace("'s lantern.", "."))
            else:
                outs.append(q)
        return httpx.Response(200, json=outs)

    items = [
        TranslationItem(
            unit_id="fb12",
            source_text="Visit Metcalfe's workshop.",
            bucket="DIALOGUE",
            protected_terms=("Metcalfe",),
        ),
        TranslationItem(
            unit_id="fb23",
            source_text="Meet Logan outside.",
            bucket="DIALOGUE",
            protected_terms=("Logan",),
        ),
        TranslationItem(
            unit_id="poss",
            source_text="Hold Metcalfe's hand.",
            bucket="DIALOGUE",
            protected_terms=("Metcalfe",),
        ),
        TranslationItem(
            unit_id="obj",
            source_text="Wait, you lost to Logan.",
            bucket="DIALOGUE",
            speaker="Hero",
            protected_terms=("Logan",),
        ),
        TranslationItem(
            unit_id="actor_poss",
            source_text=r"Check \N[1]'s lantern.",
            bucket="DIALOGUE",
        ),
    ]

    async def run() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(handler),
            sleep_fn=sleep_fn,
            clock=clock,
        ) as translator:
            return await translator.translate_batch(items)

    res = asyncio.run(run())
    by_id = {r.unit_id: r for r in res.results}

    assert by_id["fb12"].quarantined is False
    assert by_id["fb12"].translated_text == "Kunjungi bengkel Metcalfe."
    assert "fallback_free_plain" in by_id["fb12"].qa_flags

    assert by_id["fb23"].quarantined is False
    assert by_id["fb23"].translated_text == "Temui Logan di luar."
    assert "fallback_per_segment" in by_id["fb23"].qa_flags

    assert by_id["poss"].quarantined is False
    assert by_id["poss"].translated_text == "Pegang tangan Metcalfe."

    assert by_id["obj"].quarantined is False
    assert by_id["obj"].translated_text == "Tunggu, kamu kalah dari Logan."

    assert by_id["actor_poss"].quarantined is False
    assert by_id["actor_poss"].translated_text == r"Periksa lentera \N[1]."


def test_bucket_normalization_and_postedit_before_stutter_restoration() -> None:
    """Cluster 3: bucket-scoped speaker strip & PostEditor before stutter across all tiers."""
    seen_queries: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        queries = parse_qs(request.content.decode("utf-8"))["q"]
        fmt = request.url.params.get("format", "html")
        seen_queries.extend(queries)
        outs: list[str] = []
        for q in queries:
            if q == "I am sorry.":
                outs.append("Saya minta maaf.")
            elif "hello!" in q:
                outs.append(q.replace("hello!", "halo!"))
            elif q == "Aldric: Ready":
                outs.append("Aldric: Siap")
            elif "I found" in q and fmt == "html":
                # Drop escape tag in Tier 1 to exercise Tier 2 postedit-before-stutter.
                outs.append("Saya menemukan koin.")
            elif "I found" in q and fmt == "text":
                outs.append(q.replace("I found", "Saya menemukan").replace("coins.", "koin."))
            elif q == "I took":
                outs.append("Saya mengambil")
            elif q == "gems.":
                outs.append("permata.")
            elif "I took" in q:
                # Drop escape tag in Tier 1 & Tier 2 to exercise Tier 3 postedit-before-stutter.
                outs.append("Saya mengambil permata.")
            else:
                outs.append(q)
        return httpx.Response(200, json=outs)

    items = [
        TranslationItem(
            unit_id="st1", source_text="I-I am sorry.", bucket="DIALOGUE", speaker="Hero"
        ),
        TranslationItem(
            unit_id="st2",
            source_text="Aldric: I-I am sorry.",
            bucket="DIALOGUE",
            speaker="Aldric",
        ),
        TranslationItem(
            unit_id="st3",
            source_text="Lyra: I-I am sorry.",
            bucket="DIALOGUE",
            speaker="Lyra",
        ),
        TranslationItem(unit_id="sp_caps", source_text="WATCH OUT!", bucket="DIALOGUE"),
        TranslationItem(
            unit_id="sp_spk_caps",
            source_text="Aldric: WATCH OUT!",
            bucket="DIALOGUE",
            speaker="Aldric",
        ),
        TranslationItem(unit_id="sp_nb", source_text=r"\n<Lyra>Wait!\^", bucket="DIALOGUE"),
        TranslationItem(unit_id="sp_stut", source_text="Aldric: W-wait!", bucket="DIALOGUE"),
        TranslationItem(unit_id="lead_c", source_text=r"  \C[1]hello!", bucket="DIALOGUE"),
        TranslationItem(unit_id="ui_lbl", source_text="Aldric: Ready", bucket="UI_MENU"),
        TranslationItem(
            unit_id="t2_stut",
            source_text=r"I-I found \V[1] coins.",
            bucket="DIALOGUE",
            speaker="Hero",
        ),
        TranslationItem(
            unit_id="t3_stut",
            source_text=r"I-I took \V[2] gems.",
            bucket="DIALOGUE",
            speaker="Hero",
        ),
    ]

    async def run() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(handler),
            sleep_fn=sleep_fn,
            clock=clock,
        ) as translator:
            return await translator.translate_batch(items)

    res = asyncio.run(run())
    by_id = {r.unit_id: r for r in res.results}

    assert by_id["st1"].translated_text == "A-aku minta maaf."
    assert by_id["st2"].translated_text == "Aldric: A-aku minta maaf."
    assert by_id["st3"].translated_text == "Lyra: A-aku minta maaf."
    assert by_id["sp_caps"].translated_text == "AWAS!"
    assert by_id["sp_spk_caps"].translated_text == "Aldric: AWAS!"
    assert by_id["sp_nb"].translated_text == r"\n<Lyra>Tunggu!\^"
    assert by_id["sp_stut"].translated_text == "Aldric: T-tunggu!"
    assert by_id["lead_c"].translated_text == r"  \C[1]Halo!"
    # UI_MENU must NOT strip "Aldric: " as an inline dialogue speaker prefix.
    assert "Aldric: Ready" in seen_queries
    assert by_id["ui_lbl"].translated_text == "Aldric: Siap"
    # Tier 2 and Tier 3 must also convert Saya -> Aku BEFORE applying stutter.
    assert by_id["t2_stut"].translated_text == r"A-aku menemukan \V[1] koin."
    assert "fallback_free_plain" in by_id["t2_stut"].qa_flags
    assert by_id["t3_stut"].translated_text == r"A-aku mengambil \V[2] permata."
    assert "fallback_per_segment" in by_id["t3_stut"].qa_flags


def test_short_phrase_case_insensitive_fallback_and_nonverbal_onomatopoeia_bypass(
    tmp_path: Path,
) -> None:
    """Cluster 4: CI ShortPhraseDict fallback and vowel-less onomatopoeia bypass."""
    from lokarpg.translators.free_google import ShortPhraseDict, _is_nonverbal_onomatopoeia

    custom_phrases = tmp_path / "phrases.json"
    custom_phrases.write_text(
        json.dumps(
            {
                "by_bucket": {
                    "CHOICE": {"Back": "Mundur", "Go": "Pergi", "go": "Jalan"},
                },
                "shared": {
                    "back": "Kembali",
                    "Hello!": "Halo!",
                },
            }
        ),
        encoding="utf-8",
    )
    sp = ShortPhraseDict(custom_phrases)
    assert sp.lookup("Go", "CHOICE") == "Pergi"
    assert sp.lookup("go", "CHOICE") == "Jalan"
    assert sp.lookup("GO", "CHOICE") == "Pergi"
    assert sp.lookup("back", "CHOICE") == "Mundur"
    assert sp.lookup("back", "DIALOGUE") == "Kembali"
    assert sp.lookup("hello!", "DIALOGUE") == "Halo!"

    for vocal in (
        "Ngh♥!",
        "Nngg♥!",
        "Nnh...",
        "Nrgh...",
        "Hngh...",
        "Mmph!",
        "Hmm...",
        "Hmph!",
        "Grr...",
        "Shh!",
        "MMMPH!",
        "HNGH!",
        "NRGH!",
        "NNGG!",
        "NGH!",
        "NNH...",
        r"\C[1]Mmph!\C[0]",
    ):
        assert _is_nonverbal_onomatopoeia(vocal) is True, f"Expected True for {vocal!r}"

    for non_vocal in (
        "Why?",
        "Cry!",
        "Try",
        "Shy",
        "By",
        "My",
        "Fly",
        "Sky",
        "Spy",
        "Dry",
        "Gym",
        "Myth",
        "Sync",
        "HP",
        "SP",
        "MP",
        "TP",
        "EXP",
        "No",
        "Mr.",
        "Dr.",
        "Ms.",
        "Mrs.",
        "Jr.",
        "Sr.",
        "St.",
        "TV",
        "PC",
        "ID",
        "OK",
        "VS",
        "XP",
        "LV",
        "NPC",
        "RPG",
        "BGM",
        "BGS",
        "SFX",
        "CG",
        "UI",
        "AI",
        "DM",
        "PM",
        "AM",
        "B",
        "K",
        "S",
        "XYZ",
        "KGB",
        "HTML",
        "CTRL",
        "NG",
        "HM",
        "MPH",
        "Sgt.",
        "Lt.",
        "Cpt.",
        "Cpl.",
        "Pvt.",
        "Cmdr.",
        "Bldg.",
        "Dept.",
        "Mgmt.",
        "MHz",
        "GHz",
        "kHz",
        "Ngh... stop!",
        "B2",
        "10 mm",
        "...",
        "",
    ):
        assert _is_nonverbal_onomatopoeia(non_vocal) is False, f"Expected False for {non_vocal!r}"

    http_seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        queries = parse_qs(request.content.decode("utf-8"))["q"]
        http_seen.extend(queries)
        return httpx.Response(200, json=[q.replace("Cry!", "Menangis!") for q in queries])

    db_path = tmp_path / "nonverbal_cache.db"
    items = [
        TranslationItem(unit_id="ci_ch", source_text="back", bucket="CHOICE"),
        TranslationItem(unit_id="ci_ui", source_text="back", bucket="UI_MENU"),
        TranslationItem(unit_id="ci_sh", source_text="thank goodness!", bucket="DIALOGUE"),
        TranslationItem(unit_id="ci_sp", source_text="not enough sp!", bucket="BATTLE_LOG"),
        TranslationItem(unit_id="nv1", source_text="Ngh♥!", bucket="DIALOGUE"),
        TranslationItem(unit_id="nv2", source_text="Nngg♥!", bucket="DIALOGUE"),
        TranslationItem(unit_id="nv3", source_text="Nnh...", bucket="DIALOGUE"),
        TranslationItem(unit_id="nv4", source_text="Nrgh...", bucket="DIALOGUE"),
        TranslationItem(unit_id="nv5", source_text="Hngh...", bucket="DIALOGUE"),
        TranslationItem(unit_id="nv6", source_text="Aldric: Mmph!", bucket="DIALOGUE"),
        TranslationItem(unit_id="nv7", source_text=r"\n<Lyra>Ngh...\^", bucket="DIALOGUE"),
        TranslationItem(unit_id="nv_human", source_text="Mmph!", bucket="DIALOGUE"),
        TranslationItem(unit_id="y_word", source_text="Cry!", bucket="DIALOGUE"),
    ]

    async def run() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        with TranslationCache(db_path) as cache:
            cache.upsert_translations(
                [
                    CacheEntry(
                        cache_key=build_cache_key(
                            mode="human",
                            provider="manual",
                            model_id="xlsx",
                            prompt_ver="v1",
                            glossary_hash="none",
                            pronoun_matrix_hash="none",
                            style_guide_hash="none",
                            speaker_id="NARRATOR",
                            context_bucket="DIALOGUE",
                            normalized_source="Mmph!",
                        ),
                        source_hash=hash_source_text("Mmph!"),
                        context_bucket="DIALOGUE",
                        speaker_id="NARRATOR",
                        mode="human",
                        provider="manual",
                        model_id="xlsx",
                        source_text="Mmph!",
                        translated_text="Hmmph!",
                        origin="human_edit",
                    )
                ]
            )
            async with FreeGoogleTranslator(
                cache=cache,
                transport=httpx.MockTransport(handler),
                sleep_fn=sleep_fn,
                clock=clock,
            ) as translator:
                return await translator.translate_batch(items)

    res = asyncio.run(run())
    by_id = {r.unit_id: r for r in res.results}

    assert http_seen == ["Cry!"]
    assert by_id["ci_ch"].translated_text == "Mundur"
    assert by_id["ci_ui"].translated_text == "Kembali"
    assert by_id["ci_sh"].translated_text == "Syukurlah!"
    assert by_id["ci_sp"].translated_text == "Tidak cukup SP!"

    for uid, expected in (
        ("nv1", "Ngh♥!"),
        ("nv2", "Nngg♥!"),
        ("nv3", "Nnh..."),
        ("nv4", "Nrgh..."),
        ("nv5", "Hngh..."),
        ("nv6", "Aldric: Mmph!"),
        ("nv7", r"\n<Lyra>Ngh...\^"),
    ):
        assert by_id[uid].translated_text == expected
        assert by_id[uid].origin == "draft_mt"
        assert by_id[uid].qa_flags == ("nonverbal_onomatopoeia",)

    assert by_id["nv_human"].translated_text == "Hmmph!"
    assert by_id["nv_human"].origin == "human_edit"
    assert by_id["nv_human"].from_cache is True

    assert by_id["y_word"].translated_text == "Menangis!"


def test_free_google_rejects_empty_mt_across_tiers_and_quarantines_without_speaker_stub() -> None:
    """Empty or punctuation-only MT outputs must cascade tiers and quarantine, never emit stubs."""

    def handler(request: httpx.Request) -> httpx.Response:
        fmt = request.url.params.get("format", "text")
        queries = parse_qs(request.content.decode("utf-8"))["q"]
        outs: list[str] = []
        for q in queries:
            if fmt == "html":
                if "Please wait here." in q:
                    outs.append("")
                elif "Tell me everything." in q:
                    outs.append("<b>...</b>")
                elif "over there." in q:
                    outs.append("Alex")
                else:
                    outs.append(q)
            else:
                if "Please wait here." in q:
                    outs.append("...")
                elif "Tell me everything." in q:
                    outs.append("Beri tahu aku semuanya.")
                elif q == "I see":
                    outs.append("Aku melihat")
                elif q == "over there.":
                    outs.append("di sana.")
                elif "over there." in q:
                    outs.append("...")
                else:
                    outs.append("")
        return httpx.Response(200, json=outs)

    items = [
        TranslationItem(
            unit_id="empty_all",
            source_text="Logan: Please wait here.",
            bucket="DIALOGUE",
            speaker="Logan",
        ),
        TranslationItem(
            unit_id="tier2_ok",
            source_text="Legislator Carter: Tell me everything.",
            bucket="DIALOGUE",
            speaker="Legislator Carter",
        ),
        TranslationItem(
            unit_id="tier3_ok",
            source_text=r"I see \N[1] over there.",
            bucket="DIALOGUE",
        ),
        TranslationItem(unit_id="noise_dots", source_text="...", bucket="DIALOGUE"),
    ]

    async def run() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(handler),
            sleep_fn=sleep_fn,
            clock=clock,
        ) as translator:
            return await translator.translate_batch(items)

    res = asyncio.run(run())
    by_id = {r.unit_id: r for r in res.results}

    assert by_id["empty_all"].quarantined is True
    assert by_id["empty_all"].translated_text == "Logan: Please wait here."
    assert by_id["tier2_ok"].quarantined is False
    assert by_id["tier2_ok"].translated_text == "Legislator Carter: Beri tahu aku semuanya."
    assert by_id["tier2_ok"].qa_flags == ("fallback_free_plain",)
    assert by_id["tier3_ok"].quarantined is False
    assert by_id["tier3_ok"].translated_text == r"Aku melihat \N[1] di sana."
    assert by_id["tier3_ok"].qa_flags == ("fallback_per_segment",)
    assert by_id["noise_dots"].translated_text == "..."


def test_free_google_rejects_partial_english_first_sentence_and_heals_corrupt_cache(
    tmp_path: Path,
) -> None:
    """Tier 1 rejects <S1_EN> <S2_ID>, guards short/protected text, and heals corrupt cache."""
    api_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        fmt = request.url.params.get("format", "text")
        queries = parse_qs(request.content.decode("utf-8"))["q"]
        outs: list[str] = []
        for q in queries:
            api_calls.append(f"{fmt}:{q}")
            if fmt == "html":
                if q.startswith("Please check the front gate now."):
                    outs.append("Please check the front gate now. Semua orang menunggu di dalam.")
                elif q.startswith("[Notice] Check the front gate now."):
                    outs.append("[Notice] Check the front gate now. Penjaga sedang menunggu.")
                elif q.startswith("Wait!"):
                    outs.append("Wait! Aku datang.")
                elif q.startswith("Where is the key?"):
                    outs.append("Di mana kuncinya?")
                elif q.startswith("Please bring the lantern outside."):
                    outs.append("Tolong bawa lentera ke luar. Di sini gelap.")
                else:
                    outs.append(q)
            else:
                if "Please check the front gate now." in q:
                    outs.append(
                        "Tolong periksa gerbang depan sekarang. Semua orang menunggu di dalam."
                    )
                elif "[Notice] Check the front gate now." in q:
                    outs.append(
                        "[Pemberitahuan] Periksa gerbang depan sekarang. Penjaga sedang menunggu."
                    )
                else:
                    outs.append(q)
        return httpx.Response(200, json=outs)

    db_path = tmp_path / "heal_cache.db"
    corrupt_empty = TranslationItem(
        unit_id="c_empty",
        source_text="Logan: Where is the key?",
        bucket="DIALOGUE",
        speaker="Logan",
    )
    corrupt_partial = TranslationItem(
        unit_id="c_partial",
        source_text="Please bring the lantern outside. It is dark here.",
        bucket="DIALOGUE",
    )
    tier1_partial = TranslationItem(
        unit_id="t1_partial",
        source_text="Please check the front gate now. Everyone is waiting inside.",
        bucket="DIALOGUE",
    )
    tag_partial = TranslationItem(
        unit_id="tag_partial",
        source_text="[Notice] Check the front gate now. The guard is waiting.",
        bucket="DIALOGUE",
    )
    short_ok = TranslationItem(
        unit_id="short_ok",
        source_text="Wait! Come inside.",
        bucket="DIALOGUE",
    )
    items = [corrupt_empty, corrupt_partial, tier1_partial, tag_partial, short_ok]

    async def run() -> tuple[BatchTranslationResult, BatchTranslationResult]:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        with TranslationCache(db_path) as cache:
            async with FreeGoogleTranslator(
                cache=cache,
                transport=httpx.MockTransport(handler),
                sleep_fn=sleep_fn,
                clock=clock,
            ) as translator:
                cache.upsert_translations(
                    [
                        CacheEntry(
                            cache_key=translator._build_key(corrupt_empty, "free_html"),
                            source_hash=hash_source_text(corrupt_empty.source_text),
                            context_bucket=corrupt_empty.bucket,
                            speaker_id=corrupt_empty.speaker,
                            mode="free_html",
                            provider=translator.provider_name,
                            model_id=translator.model_id,
                            source_text=corrupt_empty.source_text,
                            translated_text="Logan: ...",
                            origin="draft_mt",
                        ),
                        CacheEntry(
                            cache_key=translator._build_key(corrupt_partial, "free_html"),
                            source_hash=hash_source_text(corrupt_partial.source_text),
                            context_bucket=corrupt_partial.bucket,
                            speaker_id=corrupt_partial.speaker,
                            mode="free_html",
                            provider=translator.provider_name,
                            model_id=translator.model_id,
                            source_text=corrupt_partial.source_text,
                            translated_text="Please bring the lantern outside. Di sini gelap.",
                            origin="draft_mt",
                        ),
                    ]
                )
                first = await translator.translate_batch(items)
                calls_after_first = len(api_calls)
                second = await translator.translate_batch(items)
                assert len(api_calls) == calls_after_first
                return first, second

    first_res, second_res = asyncio.run(run())
    by_id = {r.unit_id: r for r in first_res.results}

    assert by_id["c_empty"].from_cache is False
    assert by_id["c_empty"].translated_text == "Logan: Di mana kuncinya?"
    assert by_id["c_partial"].from_cache is False
    assert by_id["c_partial"].translated_text == "Tolong bawa lentera ke luar. Di sini gelap."
    assert by_id["t1_partial"].translated_text == (
        "Tolong periksa gerbang depan sekarang. Semua orang menunggu di dalam."
    )
    assert by_id["t1_partial"].qa_flags == ("fallback_free_plain",)
    assert by_id["tag_partial"].translated_text == (
        "[Pemberitahuan] Periksa gerbang depan sekarang. Penjaga sedang menunggu."
    )
    assert by_id["tag_partial"].qa_flags == ("fallback_free_plain",)
    assert by_id["short_ok"].translated_text == "Wait! Aku datang."
    assert by_id["short_ok"].qa_flags == ()

    for r in second_res.results:
        assert r.from_cache is True


def test_free_google_persists_nonverbal_onomatopoeia_to_cache_and_exports(
    tmp_path: Path,
) -> None:
    """Bypassed nonverbal_onomatopoeia items must persist in cache.db for 100% export coverage."""
    import openpyxl

    from lokarpg.core.builder import (
        build_coverage_report,
        export_mtool_json,
        export_review_xlsx,
        resolve_cached_translations,
    )
    from lokarpg.core.models import UnitProgressRecord
    from lokarpg.engines.rm_json.inspector import inspect_project, write_mv_json
    from lokarpg.engines.rm_json.parser import extract_project, inject_project

    game_dir = tmp_path / "nv_game"
    data_dir = game_dir / "www" / "data"
    js_dir = game_dir / "www" / "js"
    data_dir.mkdir(parents=True)
    js_dir.mkdir(parents=True)
    (js_dir / "plugins.js").write_text("var $plugins = [];\n", encoding="utf-8")
    write_mv_json(
        data_dir / "System.json",
        {
            "gameTitle": "NV Test",
            "locale": "en_US",
            "currencyUnit": "G",
            "switches": ["", "S1"],
            "variables": ["", "V1"],
            "terms": {
                "basic": ["Level", "Lv", "HP", "HP"],
                "params": ["Max HP"],
                "commands": ["Fight"],
                "messages": {},
            },
        },
    )
    write_mv_json(
        data_dir / "Actors.json",
        [None, {"id": 1, "name": "Aldric", "faceName": "Actor1", "faceIndex": 0}],
    )
    write_mv_json(data_dir / "MapInfos.json", [None, {"id": 1, "name": "Map001"}])
    write_mv_json(
        data_dir / "Map001.json",
        {
            "displayName": "",
            "events": [
                None,
                {
                    "id": 1,
                    "name": "Ev",
                    "pages": [
                        {
                            "list": [
                                {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                                {"code": 401, "indent": 0, "parameters": ["Ngh♥!"]},
                                {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                                {"code": 401, "indent": 0, "parameters": ["Aldric: Mmph!"]},
                                {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                                {"code": 401, "indent": 0, "parameters": ["Hello friend."]},
                                {"code": 0, "indent": 0, "parameters": []},
                            ]
                        }
                    ],
                },
            ],
        },
    )

    parsed = extract_project(inspect_project(game_dir))
    items = [
        TranslationItem(
            unit_id=u.unit_id,
            source_text=u.source_text,
            bucket=u.bucket,
            speaker=u.speaker,
        )
        for u in parsed.units
        if not u.protected_logic and not u.unsupported
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        queries = parse_qs(request.content.decode("utf-8"))["q"]
        return httpx.Response(
            200, json=[q.replace("Hello friend.", "Halo teman.") for q in queries]
        )

    db_path = tmp_path / "nv_export.db"

    async def run() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        with TranslationCache(db_path) as cache:
            async with FreeGoogleTranslator(
                cache=cache,
                transport=httpx.MockTransport(handler),
                sleep_fn=sleep_fn,
                clock=clock,
            ) as translator:
                res = await translator.translate_batch(items)
                cache.create_job(
                    job_id="job_nv",
                    project_root=parsed.profile.project_root,
                    mode="free",
                    provider="google_free",
                    model_id="clients5+gtx",
                    config={"mode": "free"},
                    total_units=len(items),
                )
                cache.mark_unit_progress(
                    [
                        UnitProgressRecord(
                            job_id="job_nv",
                            unit_id=it.unit_id,
                            file_name=parsed.units[0].file_name,
                            cache_key=translator._build_key(it, "free_html"),
                            status="translated",
                        )
                        for it in items
                    ]
                )
                cache.update_job_status("job_nv", "completed")
                return res

    asyncio.run(run())

    with TranslationCache(db_path) as cache:
        resolved, quarantined = resolve_cached_translations(parsed, cache, job_id="job_nv")
    assert quarantined == []
    assert len(resolved) == len(items) == 4

    xlsx_path = tmp_path / "review.xlsx"
    export_review_xlsx(parsed, resolved, xlsx_path)
    wb = openpyxl.load_workbook(xlsx_path)
    try:
        ws = wb.active
        assert ws is not None
        rows = list(ws.iter_rows(values_only=True))
    finally:
        wb.close()
    header = rows[0]
    status_idx = header.index("status")
    src_idx = header.index("source_en")
    dst_idx = header.index("translation_id")
    data_rows = rows[1:]
    assert all(r[status_idx] == "translated" for r in data_rows)
    for r in data_rows:
        if r[src_idx] in ("Ngh♥!", "Aldric: Mmph!"):
            assert r[dst_idx] == r[src_idx]

    cov = build_coverage_report(parsed, resolved, quarantined_items=quarantined)
    assert cov.translated_percent == 100.0
    assert cov.translated_units == 4

    mtool_path = tmp_path / "ManualTransFile.json"
    export_mtool_json(parsed, resolved, mtool_path)
    mtool_data = json.loads(mtool_path.read_text(encoding="utf-8"))
    assert mtool_data["Ngh♥!"] == "Ngh♥!"
    assert mtool_data["Aldric: Mmph!"] == "Aldric: Mmph!"

    out_data_dir = tmp_path / "out_data"
    inject_project(parsed, resolved, output_data_dir=out_data_dir, translate_system=False)


def test_sentence_split_cross_re_preserves_title_abbreviations() -> None:
    """Honorific abbreviations (Mr., Mrs., Ms., Dr., Prof., St.) must not split sentences."""
    from lokarpg.translators.free_google import _SENTENCE_SPLIT_CROSS_RE

    assert _SENTENCE_SPLIT_CROSS_RE.split("Mr. Smith went home. Then he slept.") == [
        "Mr. Smith went home.",
        "Then he slept.",
    ]
    assert _SENTENCE_SPLIT_CROSS_RE.split("Mrs. Bright met Dr. Vance. Prof. Oak agreed.") == [
        "Mrs. Bright met Dr. Vance.",
        "Prof. Oak agreed.",
    ]
    assert _SENTENCE_SPLIT_CROSS_RE.split("Ms. Vale walked past St. Jude Hall. Quiet night.") == [
        "Ms. Vale walked past St. Jude Hall.",
        "Quiet night.",
    ]
    assert _SENTENCE_SPLIT_CROSS_RE.split("Ask Jr. or Sr. first. Then decide.") == [
        "Ask Jr. or Sr. first.",
        "Then decide.",
    ]


def test_tier2_rejects_partial_english_first_sentence_and_falls_back_to_tier3() -> None:
    """When both Tier 1 and Tier 2 return <S1_EN> <S2_ID>, Tier 2 must fall through to Tier 3."""
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        fmt = request.url.params.get("format", "text")
        queries = parse_qs(request.content.decode("utf-8"))["q"]
        outs: list[str] = []
        for q in queries:
            calls.append((fmt, q))
            if fmt == "html":
                outs.append(
                    'Please inspect the north gate now. <x id="0"/> Penjaga sedang menunggu.'
                )
            elif q.startswith("Please inspect the north gate now.") and "ZXC" in q:
                outs.append("Please inspect the north gate now. ZXC00 Penjaga sedang menunggu.")
            elif q == "Please inspect the north gate now.":
                outs.append("Tolong periksa gerbang utara sekarang.")
            elif q == "The guard is waiting.":
                outs.append("Penjaga sedang menunggu.")
            else:
                outs.append(q)
        return httpx.Response(200, json=outs)

    item = TranslationItem(
        unit_id="t2_partial",
        source_text=r"Please inspect the north gate now. \i[5] The guard is waiting.",
        bucket="DIALOGUE",
    )

    async def run() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(handler),
            sleep_fn=sleep_fn,
            clock=clock,
        ) as translator:
            return await translator.translate_batch([item])

    res = asyncio.run(run())
    result = res.results[0]
    assert result.quarantined is False
    assert result.qa_flags == ("fallback_per_segment",)
    assert result.translated_text == (
        r"Tolong periksa gerbang utara sekarang. \i[5] Penjaga sedang menunggu."
    )
    assert res.stats["fallback_tier3"] == 1


def test_tier3_protects_honorifics_and_roman_numerals() -> None:
    """Tier 3 per-segment fallback must protect honorific proper nouns and Roman numerals."""
    import re

    sent_to_mt: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        fmt = request.url.params.get("format", "text")
        queries = parse_qs(request.content.decode("utf-8"))["q"]
        outs: list[str] = []
        for q in queries:
            sent_to_mt.append((fmt, q))
            if fmt == "html":
                # Drop <x> placeholder to force Tier 2 fallback.
                outs.append("Tanya Dokter dan lihat Pertolongan Pertama.")
            elif "ZXC" in q:
                # Drop ZXC token to force Tier 3 per-segment fallback.
                outs.append("Tanya Dokter dan lihat Pertolongan Pertama.")
            elif q == "Ask Doctor":
                outs.append("Tanya Dokter")
            elif q == "as Cure":
                outs.append("karena Obat")
            elif q == "restores HP.":
                outs.append("memulihkan HP.")
            else:
                outs.append(q)
        return httpx.Response(200, json=outs)

    item = TranslationItem(
        unit_id="t3_ent",
        source_text=r"Ask Doctor Sage \w[10] as Cure I restores HP.",
        bucket="DIALOGUE",
    )

    async def run() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(handler),
            sleep_fn=sleep_fn,
            clock=clock,
        ) as translator:
            return await translator.translate_batch([item])

    res = asyncio.run(run())
    result = res.results[0]
    assert result.quarantined is False
    assert result.qa_flags == ("fallback_per_segment",)
    assert result.translated_text == r"Tanya Dokter Sage \w[10] karena Obat I memulihkan HP."
    tier3_texts = [q for fmt, q in sent_to_mt if fmt == "text" and "ZXC" not in q]
    assert all("Sage" not in q for q in tier3_texts)
    assert not any(re.search(r"\bI\b", q) for q in tier3_texts)


def test_tier3_rejects_partial_english_first_sentence_and_quarantines() -> None:
    """Tier 3 must also reject <S1_EN> <S2_ID> and quarantine rather than cache corrupt MT."""

    def handler(request: httpx.Request) -> httpx.Response:
        queries = parse_qs(request.content.decode("utf-8"))["q"]
        return httpx.Response(
            200,
            json=[
                "Please inspect the north gate now. Penjaga sedang menunggu."
                if "Please inspect the north gate now." in q
                else q
                for q in queries
            ],
        )

    item = TranslationItem(
        unit_id="t3_partial",
        source_text="Please inspect the north gate now. The guard is waiting.",
        bucket="DIALOGUE",
    )

    async def run() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(handler),
            sleep_fn=sleep_fn,
            clock=clock,
        ) as translator:
            return await translator.translate_batch([item])

    res = asyncio.run(run())
    result = res.results[0]
    assert result.quarantined is True
    assert result.qa_flags == ("quarantined_fallback_en",)
    assert any(iss.code == "partial_english_first_sentence" for iss in result.issues)


def test_async_rate_limiter_exposes_max_concurrency_and_sleeps_outside_gate_lock() -> None:
    limiter = AsyncRateLimiter(max_concurrency=3, min_delay=1.0, max_delay=1.0, rng=lambda: 0.0)
    assert limiter.max_concurrency == 3
    assert AsyncRateLimiter(max_concurrency=0).max_concurrency == 1

    now = [0.0]
    entered_sleeps: list[float] = []
    two_sleeping = asyncio.Event()
    release_sleeps = asyncio.Event()
    release_worker1 = asyncio.Event()

    async def gated_sleep(delay: float) -> None:
        entered_sleeps.append(delay)
        if len(entered_sleeps) >= 2:
            two_sleeping.set()
        await release_sleeps.wait()

    async def run() -> None:
        gated_limiter = AsyncRateLimiter(
            max_concurrency=3,
            min_delay=1.0,
            max_delay=1.0,
            sleep_fn=gated_sleep,
            clock=lambda: now[0],
            rng=lambda: 0.0,
        )

        async def worker1() -> None:
            async with gated_limiter:
                await release_worker1.wait()

        async def sleeping_worker() -> None:
            async with gated_limiter:
                return

        t1 = asyncio.create_task(worker1())
        await asyncio.sleep(0)
        t2 = asyncio.create_task(sleeping_worker())
        t3 = asyncio.create_task(sleeping_worker())
        try:
            await asyncio.wait_for(two_sleeping.wait(), timeout=1.0)
            assert entered_sleeps == [1.0, 2.0]
        finally:
            release_sleeps.set()
            release_worker1.set()
            await asyncio.gather(t1, t2, t3)

    asyncio.run(run())


def test_free_google_translates_chunks_concurrently_and_aborts_queued_on_429() -> None:
    in_flight = 0
    max_in_flight = 0

    async def concurrent_handler(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            await asyncio.sleep(0.01)
            queries = parse_qs(request.content.decode("utf-8"))["q"]
            return httpx.Response(200, json=[f"ID: {q}" for q in queries])
        finally:
            in_flight -= 1

    items = [
        TranslationItem(
            unit_id=f"u{i}",
            source_text=f"Traveler quest line {i} is ready.",
            bucket="DIALOGUE",
        )
        for i in range(8)
    ]

    async def run_concurrent() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        limiter = AsyncRateLimiter(
            max_concurrency=2,
            min_delay=0.0,
            max_delay=0.0,
            sleep_fn=sleep_fn,
            clock=clock,
        )
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(concurrent_handler),
            rate_limiter=limiter,
            sleep_fn=sleep_fn,
            clock=clock,
            max_batch_items=2,
        ) as translator:
            return await translator.translate_batch(items)

    res = asyncio.run(run_concurrent())
    assert max_in_flight == 2
    assert res.stats["api_calls"] == 4
    assert [r.unit_id for r in res.results] == [f"u{i}" for i in range(8)]
    assert [r.translated_text for r in res.results] == [
        f"ID: Traveler quest line {i} is ready." for i in range(8)
    ]

    rate_calls = 0

    async def always_429_handler(request: httpx.Request) -> httpx.Response:
        nonlocal rate_calls
        rate_calls += 1
        await asyncio.sleep(0)
        return httpx.Response(429, text="Too Many Requests")

    async def run_429() -> tuple[BatchTranslationResult, CircuitBreaker]:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        breaker = CircuitBreaker(
            failure_threshold=2,
            cooldown_seconds=30.0,
            jitter_ratio=0.0,
            clock=clock,
            rng=lambda: 0.0,
        )
        limiter = AsyncRateLimiter(
            max_concurrency=2,
            min_delay=0.0,
            max_delay=0.0,
            sleep_fn=sleep_fn,
            clock=clock,
        )
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(always_429_handler),
            circuit_breaker=breaker,
            rate_limiter=limiter,
            sleep_fn=sleep_fn,
            clock=clock,
            max_batch_items=2,
            max_rate_limit_retries=0,
        ) as translator:
            return await translator.translate_batch(items), breaker

    res_429, breaker = asyncio.run(run_429())
    assert breaker.state == "open"
    assert rate_calls == 2
    assert all(r.quarantined is True for r in res_429.results)


def test_free_google_translate_batch_memoizes_human_tm_lookups(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "tm_memo.db"
    src_hit = "Watch the northern bridge carefully."
    src_miss = "Check the eastern lantern gate."
    items = [
        TranslationItem(unit_id="h1", source_text=src_hit, bucket="DIALOGUE", speaker="Alice"),
        TranslationItem(unit_id="h2", source_text=src_hit, bucket="DIALOGUE", speaker="Bob"),
        TranslationItem(unit_id="h3", source_text=src_hit, bucket="DIALOGUE", speaker="Cara"),
        TranslationItem(unit_id="m1", source_text=src_miss, bucket="DIALOGUE", speaker="Alice"),
        TranslationItem(unit_id="m2", source_text=src_miss, bucket="DIALOGUE", speaker="Bob"),
        TranslationItem(unit_id="m3", source_text=src_miss, bucket="DIALOGUE", speaker="Cara"),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        queries = parse_qs(request.content.decode("utf-8"))["q"]
        return httpx.Response(200, json=["Periksa gerbang lentera timur." for _ in queries])

    async def run() -> tuple[BatchTranslationResult, int]:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        with TranslationCache(db_path) as cache:
            cache.upsert_translations(
                [
                    CacheEntry(
                        cache_key=build_cache_key(
                            mode="free_html",
                            provider="google_free",
                            model_id="clients5+gtx",
                            prompt_ver="v1",
                            glossary_hash="none",
                            pronoun_matrix_hash="none",
                            style_guide_hash="none",
                            speaker_id="Hero",
                            context_bucket="DIALOGUE",
                            normalized_source=src_hit,
                        ),
                        source_hash=hash_source_text(src_hit),
                        context_bucket="DIALOGUE",
                        speaker_id="Hero",
                        mode="free_html",
                        provider="google_free",
                        model_id="clients5+gtx",
                        source_text=src_hit,
                        translated_text="Awasi jembatan utara dengan hati-hati.",
                        origin="human_edit",
                    )
                ]
            )
            orig_batch = cache.lookup_human_tm_batch
            tm_calls = 0

            def spy_batch(keys: Any, **kwargs: Any) -> dict[tuple[str, str], CacheEntry]:
                nonlocal tm_calls
                tm_calls += len(set(keys))
                return orig_batch(keys, **kwargs)

            monkeypatch.setattr(cache, "lookup_human_tm_batch", spy_batch)

            async with FreeGoogleTranslator(
                cache=cache,
                transport=httpx.MockTransport(handler),
                sleep_fn=sleep_fn,
                clock=clock,
            ) as translator:
                batch_res = await translator.translate_batch(items)
            return batch_res, tm_calls

    res, tm_calls = asyncio.run(run())
    assert tm_calls == 2
    by_id = {r.unit_id: r for r in res.results}
    assert by_id["h1"].translated_text == "Awasi jembatan utara dengan hati-hati."
    assert by_id["h2"].translated_text == "Awasi jembatan utara dengan hati-hati."
    assert by_id["h3"].translated_text == "Awasi jembatan utara dengan hati-hati."
    assert by_id["m1"].translated_text == "Periksa gerbang lentera timur."


def test_role_words_excluded_and_honorific_possessive_apostrophe_preserved() -> None:
    """Generic role nouns never auto-lock, and honorific possessives stop before 's."""
    from lokarpg.core.models import DatabaseTerms, TextUnit
    from lokarpg.core.shield import (
        collect_actor_shield_terms,
        collect_safe_speaker_names,
        collect_shield_terms,
        is_common_english_term,
        shield_text,
        unshield_text,
    )

    sfw_roles = (
        "landlord",
        "landlady",
        "escort",
        "waitress",
        "waitresses",
        "bartender",
        "innkeeper",
        "receptionist",
        "maid",
        "nurse",
        "clerk",
        "warden",
        "caretaker",
        "housekeeper",
        "gatekeeper",
        "bodyguard",
        "bouncer",
        "chauffeur",
        "prosecutor",
        "defendant",
        "informant",
        "passerby",
        "bystander",
        "townsfolk",
        "villager",
        "patron",
        "customer",
        "client",
        "beggar",
        "thug",
        "priestess",
        "nun",
        "nuns",
        "landladies",
    )
    for role in sfw_roles:
        assert is_common_english_term(role) is True, f"Expected common English term: {role}"

    db = DatabaseTerms(
        terms_by_table={
            "Actors": ("Aldric", "Landlord", "Waitress", "Warden"),
            "Items": ("Landlady", "Bartender", "Sunstone Charm"),
        },
        protected_terms=frozenset({"Aldric", "Sunstone Charm"}),
    )
    assert collect_shield_terms(db) == ("Sunstone Charm",)
    assert collect_actor_shield_terms(db) == ("Aldric",)

    units = [
        TextUnit(
            unit_id=f"u_{idx}_{spk}",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text="Welcome inside.",
            speaker=spk,
            location="ev1",
        )
        for spk in (
            "Landlord",
            "Landlady",
            "Waitress",
            "Receptionist",
            "Caretaker",
            "Housekeeper",
            "Townsfolk",
            "Bystander",
            "Passerby",
            "Prosecutor",
            "Defendant",
            "Informant",
            "Nun",
            "Priestess",
            "Aldric",
        )
        for idx in (1, 2)
    ]
    assert collect_safe_speaker_names(units) == ("Aldric",)

    for src, expected_name, suffix in (
        ("Doctor Holloway's House", "Holloway", "'s House"),
        ("Doctor Bramwell's Clinic", "Bramwell", "'s Clinic"),
        ("Doctor Bramwell’s Clinic", "Bramwell", "’s Clinic"),
        ("Mr. O'Connor's Shop", "O'Connor", "'s Shop"),
        ("Mr. O’Connor’s Shop", "O’Connor", "’s Shop"),
        ("Mr. O'Sullivan's Shop", "O'Sullivan", "'s Shop"),
        ("Dr. O'Shea's Clinic", "O'Shea", "'s Clinic"),
        ("Dr. Jean-Luc's Lab", "Jean-Luc", "'s Lab"),
        ("Dr. Al's Diner", "Al", "'s Diner"),
        ("Dr. James' Clinic", "James", "' Clinic"),
    ):
        payload = shield_text(src, mode="free_html")
        assert set(payload.name_map.values()) == {expected_name}, (src, payload.name_map)
        dummy = next(iter(payload.name_map))
        assert payload.masked_text.endswith(f"{dummy}{suffix}"), (src, payload.masked_text)
        assert unshield_text(payload.masked_text, payload) == src

    sage_payload = shield_text("Ask Doctor Sage today.", mode="free_html")
    assert set(sage_payload.name_map.values()) == {"Sage"}

    # Contractions and common pronoun/adverb starters after honorifics must stay unlocked.
    for unlocked_src in (
        "Doctor It's cold!",
        "Sir I'm ready.",
        "Sir You're early.",
    ):
        unlocked_payload = shield_text(unlocked_src, mode="free_html")
        assert unlocked_payload.name_map == {}, (unlocked_src, unlocked_payload.name_map)

    caps_payload = shield_text("ASK DR. VANCE'S ASSISTANT!", mode="free_html")
    assert [v.lower() for v in caps_payload.name_map.values()] == ["vance"]
    dummy_v = next(iter(caps_payload.name_map))
    assert unshield_text(f"Tanya asisten dr. {dummy_v}!", caps_payload) == (
        "TANYA ASISTEN DR. VANCE!"
    )


def test_expressive_vocalizations_avoid_empty_quarantine_and_ornament_doubling(
    tmp_path: Path,
) -> None:
    """Expressive vocalizations localize cleanly without empty quarantine or dot doubling."""
    from lokarpg.core.shield import (
        is_expressive_vocalization,
        normalize_for_translation,
        restore_normalization,
    )
    from lokarpg.translators.free_google import _is_nonverbal_onomatopoeia

    # Existing vowel-less nonverbal check contract must stay intact.
    assert _is_nonverbal_onomatopoeia("Why?") is False
    assert _is_nonverbal_onomatopoeia("Cry!") is False
    assert _is_nonverbal_onomatopoeia("Ngh... stop!") is False
    assert _is_nonverbal_onomatopoeia("Ugh......") is False
    assert _is_nonverbal_onomatopoeia("Ngh♥!") is True

    # Shared vocalization helper strips stutter/speaker prefixes and guards prose/acronyms.
    assert is_expressive_vocalization("H-haah... Phew......") is True
    assert is_expressive_vocalization("Aldric: H-haah... Phew......") is True
    assert is_expressive_vocalization("Ngh... haah... whew......") is True
    for non_vocal_line in (
        "OH",
        "UM",
        "Aah! Look out!",
        "I'm... ugh...",
        "Haah... look at that chest!",
    ):
        assert is_expressive_vocalization(non_vocal_line) is False, non_vocal_line

    # Ornament deduplication prevents ... + ...... dot inflation on MT outputs.
    state_six = normalize_for_translation("Ugh......")
    assert restore_normalization("Ugh...", state_six) == "Ugh......"
    state_three = normalize_for_translation("Wait...")
    assert restore_normalization("Tunggu...", state_three) == "Tunggu..."
    assert restore_normalization("Tunggu.", state_three) == "Tunggu..."
    state_lead = normalize_for_translation("...No.")
    assert restore_normalization("...Tidak.", state_lead) == "...Tidak."
    state_four = normalize_for_translation("Wait....")
    assert restore_normalization("Tunggu.", state_four) == "Tunggu...."

    seen_http: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        queries = parse_qs(request.content.decode("utf-8"))["q"]
        seen_http.extend(queries)
        outs: list[str] = []
        for q in queries:
            if "close!" in q:
                outs.append("Huft, hampir saja!")
            elif "wait here." in q.lower():
                outs.append("...")
            else:
                outs.append("")
        return httpx.Response(200, json=outs)

    items = [
        TranslationItem(
            unit_id="voc_phew",
            source_text="Haah, haah, haah, haah... Phew......",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="voc_haa",
            source_text="Haa... haa... haah......",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="voc_ugh",
            source_text="Ugh......",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="voc_caps",
            source_text="HAA... HAA... HAAH......",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="voc_wrap",
            source_text=r"\n<Lyra>Haah, haah... Phew......\^",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="voc_stutter",
            source_text="Aldric: H-haah... Phew......",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="voc_mixed_ngh",
            source_text="Ngh... haah... whew......",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="prose_phew",
            source_text="Phew, that was close!",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="empty_prose",
            source_text="Logan: Please wait here.",
            bucket="DIALOGUE",
            speaker="Logan",
        ),
    ]

    db_path = tmp_path / "vocalization_cache.db"

    async def run() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        with TranslationCache(db_path) as cache:
            async with FreeGoogleTranslator(
                cache=cache,
                transport=httpx.MockTransport(handler),
                sleep_fn=sleep_fn,
                clock=clock,
            ) as translator:
                return await translator.translate_batch(items)

    res = asyncio.run(run())
    by_id = {r.unit_id: r for r in res.results}

    assert by_id["voc_phew"].quarantined is False
    assert by_id["voc_phew"].translated_text == "Haah, haah, haah, haah... Huft......"
    assert by_id["voc_haa"].quarantined is False
    assert by_id["voc_haa"].translated_text == "Haa... haa... haah......"
    assert by_id["voc_ugh"].quarantined is False
    assert by_id["voc_ugh"].translated_text == "Ugh......"
    assert by_id["voc_caps"].quarantined is False
    assert by_id["voc_caps"].translated_text == "HAA... HAA... HAAH......"
    assert by_id["voc_wrap"].quarantined is False
    assert by_id["voc_wrap"].translated_text == r"\n<Lyra>Haah, haah... Huft......\^"
    assert by_id["voc_stutter"].quarantined is False
    assert by_id["voc_stutter"].translated_text == "Aldric: H-haah... Huft......"
    assert by_id["voc_mixed_ngh"].quarantined is False
    assert by_id["voc_mixed_ngh"].translated_text == "Ngh... haah... whew......"
    assert by_id["prose_phew"].quarantined is False
    assert by_id["prose_phew"].translated_text == "Huft, hampir saja!"
    assert by_id["empty_prose"].quarantined is True
    assert not any("Haah" in q or "Haa" in q or "Ugh" in q for q in seen_http)

    # Cached expressive vocalizations must stay valid on subsequent cache hits.
    async def run_cached() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        with TranslationCache(db_path) as cache:
            async with FreeGoogleTranslator(
                cache=cache,
                transport=httpx.MockTransport(handler),
                sleep_fn=sleep_fn,
                clock=clock,
            ) as translator:
                return await translator.translate_batch(items[:3])

    cached_res = asyncio.run(run_cached())
    assert all(r.from_cache is True and not r.quarantined for r in cached_res.results)
    assert cached_res.results[0].translated_text == "Haah, haah, haah, haah... Huft......"


def test_hotfix_d2_free_google_glossary_keep_terms_and_glossary_hash() -> None:
    """FreeGoogleTranslator shields mode='keep' glossary terms (excluding common EN) & hashes."""
    from urllib.parse import parse_qsl

    seen_q: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        q_vals = [v for k, v in parse_qsl(request.content.decode("utf-8")) if k == "q"]
        seen_q.extend(q_vals)
        return httpx.Response(200, json=q_vals)

    item = TranslationItem(
        unit_id="fg_gloss_1",
        source_text="Visit Zephyria and buy a star.",
        bucket="DIALOGUE",
        speaker="Hero",
    )

    async def run_free(
        keep_terms: tuple[str, ...], g_hash: str
    ) -> tuple[str, BatchTranslationResult]:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(handler),
            sleep_fn=sleep_fn,
            clock=clock,
            glossary_keep_terms=keep_terms,
            glossary_hash=g_hash,
        ) as tr:
            key = tr._build_key(item, "free_html")
            res = await tr.translate_batch([item])
            return key, res

    key_a, res_a = asyncio.run(run_free(("Zephyria", "star"), "hash_v1"))
    key_b, _ = asyncio.run(run_free(("Zephyria", "star"), "hash_v2"))
    assert key_a != key_b
    # "Zephyria" must be masked before hitting Google; common word "star" must NOT be masked.
    assert seen_q
    assert "Zephyria" not in seen_q[0]
    assert "star" in seen_q[0]
    assert "Zephyria" in res_a.results[0].translated_text


def test_hotfix_d3_short_phrase_casual_skip_for_narrator_and_neutral_buckets(
    tmp_path: Path,
) -> None:
    """Hotfix D3: ShortPhraseDict skips casual slang hits for NARRATOR and neutral buckets."""
    from urllib.parse import parse_qsl

    sp_file = tmp_path / "short_phrases_d3.json"
    sp_file.write_text(
        json.dumps(
            {
                "by_bucket": {
                    "DIALOGUE": {"That is great!": "Keren banget!"},
                    "SCROLL": {"That is great!": "Keren banget!"},
                    "UI_MENU": {"Not ready": "Nggak siap"},
                },
                "shared": {},
            }
        ),
        encoding="utf-8",
    )

    mt_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        q_vals = [v for k, v in parse_qsl(request.content.decode("utf-8")) if k == "q"]
        mt_calls.extend(q_vals)
        return httpx.Response(
            200, json=["Sangat hebat!" if "great" in q else "Belum siap" for q in q_vals]
        )

    items = [
        TranslationItem(
            unit_id="sp_hero",
            source_text="That is great!",
            bucket="DIALOGUE",
            speaker="Hero",
        ),
        TranslationItem(
            unit_id="sp_narr",
            source_text="That is great!",
            bucket="DIALOGUE",
            speaker="NARRATOR",
        ),
        TranslationItem(
            unit_id="sp_scroll",
            source_text="That is great!",
            bucket="SCROLL",
            speaker="Hero",
        ),
        TranslationItem(
            unit_id="sp_ui",
            source_text="Not ready",
            bucket="UI_MENU",
            speaker="Hero",
        ),
    ]

    async def run() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(handler),
            sleep_fn=sleep_fn,
            clock=clock,
            short_phrases_path=sp_file,
        ) as tr:
            return await tr.translate_batch(items)

    res = asyncio.run(run())
    by_id = {r.unit_id: r for r in res.results}
    assert by_id["sp_hero"].translated_text == "Keren banget!"
    assert "short_phrase_dict" in by_id["sp_hero"].qa_flags
    assert by_id["sp_narr"].translated_text == "Sangat hebat!"
    assert "short_phrase_dict" not in by_id["sp_narr"].qa_flags
    assert by_id["sp_scroll"].translated_text == "Sangat hebat!"
    assert by_id["sp_ui"].translated_text == "Belum siap"
    assert len(mt_calls) == 3


def test_hotfix_d3_free_mt_terminal_punctuation_recovery() -> None:
    """Hotfix D3: deterministic terminal punctuation strip/restore without overwriting mismatch."""
    from urllib.parse import parse_qsl

    mt_map = {
        "Start Game": "Mulai Permainan.",
        "Lv. 5": "Lv.",
        "Watch out!": "Awas",
        '"Watch out!"': '"Awas"',
        "Wait...": "Tunggu",
        "Hold the gate!": "Tahan gerbangnya.",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        q_vals = [v for k, v in parse_qsl(request.content.decode("utf-8")) if k == "q"]
        return httpx.Response(200, json=[mt_map.get(q, q) for q in q_vals])

    items = [
        TranslationItem(
            unit_id="p_strip_ui",
            source_text="Start Game",
            bucket="UI_MENU",
            speaker="NARRATOR",
        ),
        TranslationItem(
            unit_id="p_keep_abbr",
            source_text="Lv. 5",
            bucket="UI_MENU",
            speaker="NARRATOR",
        ),
        TranslationItem(
            unit_id="p_restore_excl",
            source_text="Watch out!",
            bucket="DIALOGUE",
            speaker="Hero",
        ),
        TranslationItem(
            unit_id="p_restore_wrap",
            source_text=r'"Watch out!"\^',
            bucket="DIALOGUE",
            speaker="Hero",
        ),
        TranslationItem(
            unit_id="p_restore_dots",
            source_text="Wait...",
            bucket="DIALOGUE",
            speaker="Hero",
        ),
        TranslationItem(
            unit_id="p_keep_mismatch",
            source_text="Hold the gate!",
            bucket="DIALOGUE",
            speaker="Hero",
        ),
    ]

    async def run() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(handler),
            sleep_fn=sleep_fn,
            clock=clock,
        ) as tr:
            return await tr.translate_batch(items)

    res = asyncio.run(run())
    by_id = {r.unit_id: r.translated_text for r in res.results}
    assert by_id["p_strip_ui"] == "Mulai Permainan"
    assert by_id["p_keep_abbr"] == "Lv."
    assert by_id["p_restore_excl"] == "Awas!"
    assert by_id["p_restore_wrap"] == r'"Awas!"\^'
    assert by_id["p_restore_dots"] == "Tunggu..."
    # Cross-mismatch (! vs .) must NOT be overwritten.
    assert by_id["p_keep_mismatch"] == "Tahan gerbangnya."


def test_hotfix_d3_glossary_keep_terms_parity_in_finalize_and_tier3() -> None:
    """Hotfix D3: _finalize_candidate and _try_tier3_per_segment respect glossary_keep_terms."""
    from urllib.parse import parse_qsl

    from lokarpg.core.models import TranslatedItemResult
    from lokarpg.core.shield import normalize_for_translation

    seen_tier3_q: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        q_vals = [v for k, v in parse_qsl(request.content.decode("utf-8")) if k == "q"]
        seen_tier3_q.extend(q_vals)
        return httpx.Response(
            200, json=["Kunjungi" if "Visit" in q else "hari ini." for q in q_vals]
        )

    item_fin = TranslationItem(
        unit_id="d3_fin_keep",
        source_text="Check the Gawai now.",
        bucket="DIALOGUE",
        speaker="Hero",
    )
    item_t3 = TranslationItem(
        unit_id="d3_t3_keep",
        source_text=r"Visit Zephyria \N[1] today.",
        bucket="DIALOGUE",
        speaker="Hero",
    )

    async def run() -> tuple[str, TranslatedItemResult | None]:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(handler),
            sleep_fn=sleep_fn,
            clock=clock,
            glossary_keep_terms=("Gawai", "Zephyria"),
            glossary_hash="d3_keep_hash",
        ) as tr:
            finalized = tr._finalize_candidate(item_fin, "Periksa Gawai sekarang.")
            state = normalize_for_translation(item_t3.source_text, bucket=item_t3.bucket)
            t3_res, _issues = await tr._try_tier3_per_segment(item_t3, state, {})
            return finalized, t3_res

    finalized, t3_res = asyncio.run(run())
    # Without glossary_keep_terms parity, forbidden_words_id.yaml replaces "Gawai" -> "HP".
    assert finalized == "Periksa Gawai sekarang."
    assert t3_res is not None
    assert "Zephyria" in t3_res.translated_text
    assert all("Zephyria" not in q for q in seen_tier3_q)


def test_free_google_prevents_double_ellipsis_quote_space_and_contracted_stutter() -> None:
    """FreeGoogleTranslator avoids double ellipsis, quote/color space leaks, and stutter bugs."""
    from urllib.parse import parse_qsl

    seen_queries: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        q_vals = [v for k, v in parse_qsl(request.content.decode("utf-8")) if k == "q"]
        seen_queries.extend(q_vals)
        outs: list[str] = []
        for q in q_vals:
            if q in ('"Dad"', '"Dad..."'):
                outs.append('"ayah"')
            elif q == '<b id="0">Milky Way</b>':
                outs.append('<b id="0">Bima Sakti</b>')
            elif q == '"<b id="0">Milky Way</b>"?':
                outs.append('" <b id="0">Bima Sakti</b> "?')
            elif q == "I'm glad":
                outs.append("Aku senang")
            else:
                outs.append(q)
        return httpx.Response(200, json=outs)

    items = [
        TranslationItem(unit_id="ce1_cmd21", source_text='"Dad"...', bucket="DIALOGUE"),
        TranslationItem(unit_id="ce1_inner", source_text='"Dad..."', bucket="DIALOGUE"),
        TranslationItem(
            unit_id="map6_cmd82",
            source_text=r"\C[17]Milky Way\C...",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="map6_cmd85",
            source_text=r'"\C[17]Milky Way\C"?',
            bucket="DIALOGUE",
        ),
        TranslationItem(unit_id="stutter_1", source_text="I-I'm glad...", bucket="DIALOGUE"),
    ]

    async def run() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(handler),
            sleep_fn=sleep_fn,
            clock=clock,
        ) as tr:
            return await tr.translate_batch(items)

    res = asyncio.run(run())
    by_id = {r.unit_id: r.translated_text for r in res.results}
    assert by_id["ce1_cmd21"] == '"Ayah"...'
    assert by_id["ce1_inner"] == '"Ayah..."'
    assert by_id["map6_cmd82"] == r"\C[17]Bima Sakti\C..."
    assert by_id["map6_cmd85"] == r'"\C[17]Bima Sakti\C"?'
    assert by_id["stutter_1"] == "A-aku senang..."
    assert "I'm glad" in seen_queries


def test_derive_free_register_style_guide_hash_and_posteditor_sync() -> None:
    from lokarpg.core.cache import hash_source_text
    from lokarpg.core.models import GameStyleProfile, PronounRule
    from lokarpg.l10n.en_id.postedit import (
        build_free_style_guide_hash,
        derive_free_register,
    )

    tier1_prof = GameStyleProfile(
        genre_and_tone="Royal Chronicle",
        default_casualness_tier="tier_1_sopan_santai",
        pronoun_matrix={
            "narrator": PronounRule(
                speaker="narrator",
                self_pronoun="saya",
                other_pronoun="Anda",
                tone="sopan",
                casualness_tier="tier_1_sopan_santai",
            )
        },
    )
    tier2_prof = GameStyleProfile(
        genre_and_tone="Fantasy",
        default_casualness_tier="tier_2_santai_natural",
    )
    tier3_prof = GameStyleProfile(
        genre_and_tone="Modern Comedy",
        pronoun_matrix={
            "NARRATOR": PronounRule(
                speaker="NARRATOR",
                self_pronoun="aku",
                other_pronoun="kamu",
                tone="gaul",
                casualness_tier="tier_3_sangat_gaul",
            )
        },
    )

    assert derive_free_register(None, tier1_prof) == "netral"
    assert derive_free_register("santai", tier1_prof) == "santai"
    assert derive_free_register(None, tier2_prof) == "santai"
    assert derive_free_register(None, None) == "santai"

    # Standard tier_2 / empty narrator keeps exact baseline hash (0 cache invalidation).
    assert build_free_style_guide_hash("santai", tier2_prof) == hash_source_text("register=santai")
    assert build_free_style_guide_hash("santai", None) == hash_source_text("register=santai")
    # tier_1 / tier_3 NARRATOR produces distinct hash.
    assert build_free_style_guide_hash("netral", tier1_prof) == hash_source_text(
        "register=netral:narrator=tier_1_sopan_santai"
    )
    assert build_free_style_guide_hash("santai", tier3_prof) == hash_source_text(
        "register=santai:narrator=tier_3_sangat_gaul"
    )

    # FreeGoogleTranslator passes style_profile into PostEditor.postedit().
    tr = FreeGoogleTranslator(style_profile=tier1_prof)
    assert tr.pronoun_matrix_hash == "none"
    item = TranslationItem(unit_id="n1", source_text="I see you.", bucket="DIALOGUE")
    # With tier_1 NARRATOR in style_profile, NARRATOR resolves to netral -> keeps "Saya"/"Anda".
    assert tr._finalize_candidate(item, "Saya melihat Anda.") == "Saya melihat Anda."


def test_free_battle_log_short_phrases_and_medal_medan_guard() -> None:
    """FreeGoogleTranslator handles standard MV/MZ BATTLE_LOG phrases and Medal->Medan guard."""
    from urllib.parse import parse_qsl

    http_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        q_vals = [v for k, v in parse_qsl(request.content.decode("utf-8")) if k == "q"]
        http_calls.extend(q_vals)
        mt_map = {
            "Easy Puzzle Medal": "Medan Teka-teki Mudah",
            "Normal Puzzle Medal": "Medan Teka-teki Normal",
            "Hard Puzzle Medal": "Medan Teka-teki Sulit",
            "Battlefield Medal": "Medali Medan Perang",
        }
        return httpx.Response(200, json=[mt_map.get(q, q) for q in q_vals])

    items = [
        TranslationItem(unit_id="b1", source_text=" attacks!", bucket="BATTLE_LOG"),
        TranslationItem(unit_id="b2", source_text=" guards.", bucket="BATTLE_LOG"),
        TranslationItem(unit_id="b3", source_text=" casts %1!", bucket="BATTLE_LOG"),
        TranslationItem(unit_id="b4", source_text=" has fallen!", bucket="BATTLE_LOG"),
        TranslationItem(unit_id="b5", source_text=" is poisoned!", bucket="BATTLE_LOG"),
        TranslationItem(unit_id="b6", source_text="Attacks!", bucket="BATTLE_LOG"),
        TranslationItem(unit_id="m1", source_text="Easy Puzzle Medal", bucket="UI_MENU"),
        TranslationItem(unit_id="m2", source_text="Normal Puzzle Medal", bucket="UI_MENU"),
        TranslationItem(unit_id="m3", source_text="Hard Puzzle Medal", bucket="UI_MENU"),
        TranslationItem(unit_id="m4", source_text="Battlefield Medal", bucket="UI_MENU"),
    ]

    async def run() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(handler),
            sleep_fn=sleep_fn,
            clock=clock,
        ) as tr:
            return await tr.translate_batch(items)

    res = asyncio.run(run())
    by_id = {r.unit_id: r for r in res.results}

    # Standard MV/MZ BATTLE_LOG phrases hit ShortPhraseDict (0 HTTP calls) and preserve MV
    # leading space.
    assert " attacks!" not in http_calls and "attacks!" not in http_calls
    assert "guards." not in http_calls
    assert "casts %1!" not in http_calls
    assert "has fallen!" not in http_calls
    assert "is poisoned!" not in http_calls
    assert by_id["b1"].translated_text == " menyerang!"
    assert by_id["b2"].translated_text == " bertahan."
    assert by_id["b3"].translated_text.startswith(" ") and "%1" in by_id["b3"].translated_text
    assert by_id["b4"].translated_text == " telah tumbang!"
    assert by_id["b5"].translated_text == " terkena racun!"
    assert by_id["b6"].translated_text == "Menyerang!"

    # Medal->Medan guard fixes Puzzle Medals while preserving Battlefield Medal.
    assert by_id["m1"].translated_text == "Medali Teka-teki Mudah"
    assert by_id["m2"].translated_text == "Medali Teka-teki Normal"
    assert by_id["m3"].translated_text == "Medali Teka-teki Sulit"
    assert by_id["m4"].translated_text == "Medali Medan Perang"


def test_postedit_en_id_sync_new_calques_loanwords_and_decade_context() -> None:
    """Verify PostEditor syncs new SFW calques, loanword hyphens, and decade vs age/price."""
    editor = PostEditor()

    assert editor.postedit(
        "Dia senantiasa membuka peramban, mengambil tangkapan layar, menulis tagar di "
        "jejaring sosial, memainkan gim lewat mesin pencari, lalu mengecek basis data, "
        "perangkat lunak, dan perangkat keras.",
        bucket="DIALOGUE",
    ) == (
        "Dia selalu membuka browser, mengambil screenshot, menulis hashtag di "
        "media sosial, memainkan game lewat search engine, lalu mengecek database, "
        "software, dan hardware."
    )

    assert (
        editor.postedit(
            "Aku nggak bakal sudi, dia enggak bakal sudi, mereka gak bakal sudi!",
            bucket="DIALOGUE",
            speaker="Hero",
        )
        == "Aku ogah banget, dia ogah banget, mereka ogah banget!"
    )

    assert editor.postedit(
        "File sudah di-download, sedang nge-download lagi, lalu di-upload dan nge-upload "
        "hasil yang sudah di-screenshot.",
        bucket="DIALOGUE",
    ) == (
        "File sudah didownload, sedang ngedownload lagi, lalu diupload dan ngeupload "
        "hasil yang sudah discreenshot."
    )

    assert (
        editor.postedit(
            "Tahun 80-an hingga 1990-an dan 2000-an dari era 80-an hingga tahun 90-an.",
            bucket="DIALOGUE",
        )
        == "Tahun 80an hingga tahun 1990an dan tahun 2000an dari era 80an hingga tahun 90an."
    )
    assert (
        editor.postedit(
            "Serangan cepat sekali lagi tidak mempan!",
            bucket="DIALOGUE",
            speaker="Hero",
        )
        == "Serangan cepat sekali lagi tidak mempan!"
    )

    # Age, price, level, count ranges must NOT be rewritten to 'tahun XXan'.
    for safe_range in (
        "Dia masih umur 20-an tahun.",
        "Dia berumur 20-an tahun.",
        "Harganya cuma harga 50-an ribu.",
        "Musuh level 80-an datang!",
        "Ada 80-an orang di sini.",
    ):
        assert editor.postedit(safe_range, bucket="DIALOGUE") == safe_range

    # Trailing cutoff dash repair restores -/--/em-dash when MT turns it into ellipsis.
    assert (
        editor.postedit(
            "Kukira kamu bilang...",
            bucket="DIALOGUE",
            source_text="I thought you said-",
        )
        == "Kukira kamu bilang-"
    )
    assert (
        editor.postedit(
            "Tunggu...",
            bucket="DIALOGUE",
            source_text="Wait...",
        )
        == "Tunggu..."
    )


def test_free_rejects_partial_english_after_pause_token_and_falls_back_to_tier3() -> None:
    """Tier 1 & Tier 2 reject untranslated English clauses after \\. / \\| / \\! pause tags."""
    seen_calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        fmt = request.url.params.get("format", "text")
        queries = parse_qs(request.content.decode("utf-8"))["q"]
        outs: list[str] = []
        for q in queries:
            seen_calls.append((fmt, q))
            if fmt == "html":
                if '<x id="0"/>' in q and "what else can we talk about" in q:
                    outs.append('Mari kita lihat,<x id="0"/> what else can we talk about...')
                elif "Planet Popstar" in q or "Maya" in q or "Alex" in q:
                    outs.append('Lihat,<x id="0"/> Alex dan Maya sedang menunggu di luar!')
                elif "HP, MP, item" in q:
                    outs.append('Mari kita lihat,<x id="0"/> cek HP, MP, item, dan skill kamu!')
                else:
                    outs.append(q)
            elif "ZXC" in q and "what else can we talk about" in q:
                outs.append("Mari kita lihat, ZXC00 what else can we talk about...")
            elif q == "Let's see,":
                outs.append("Mari kita lihat,")
            elif q.rstrip(".") == "what else can we talk about":
                outs.append("apa lagi yang bisa kita bicarakan")
            else:
                outs.append(q)
        return httpx.Response(200, json=outs)

    items = [
        TranslationItem(
            unit_id="pause_leak",
            source_text=r"Let's see,\. what else can we talk about...",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="pause_loan_ok",
            source_text=r"Let's see,\. check your HP, MP, item, and skill!",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="pause_prot_ok",
            source_text=r"Look,\. Planet Popstar and Crystal Cave are waiting outside!",
            bucket="DIALOGUE",
            protected_terms=("Planet Popstar", "Crystal Cave"),
        ),
    ]

    async def run() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(handler),
            sleep_fn=sleep_fn,
            clock=clock,
        ) as translator:
            return await translator.translate_batch(items)

    res = asyncio.run(run())
    by_id = {r.unit_id: r for r in res.results}

    assert by_id["pause_leak"].quarantined is False
    assert by_id["pause_leak"].qa_flags == ("fallback_per_segment",)
    assert (
        by_id["pause_leak"].translated_text
        == r"Mari kita lihat,\. apa lagi yang bisa kita bicarakan..."
    )
    assert by_id["pause_loan_ok"].qa_flags == ()
    assert (
        by_id["pause_loan_ok"].translated_text
        == r"Mari kita lihat,\. cek HP, MP, item, dan skill kamu!"
    )
    assert by_id["pause_prot_ok"].qa_flags == ()
    assert "Planet Popstar" in by_id["pause_prot_ok"].translated_text
    assert "Crystal Cave" in by_id["pause_prot_ok"].translated_text


def test_postedit_strips_unicode_ellipsis_punct_garbage_and_preserves_safe_dots() -> None:
    """Strip Unicode stray letters after ..!/...? while preserving domains, decimals, abbrs."""
    editor = PostEditor()

    for src, raw_dst, expected in (
        ("Sorry, Luma..!", "M-maaf ya, Luma..!č", "M-maaf ya, Luma..!"),
        ('"Luma..!"', '"Luma..!č"', '"Luma..!"'),
        (r"Luma..!\.", r"Luma..!č\.", r"Luma..!\."),
        ("Wait..?", "Tunggu..?é", "Tunggu..?"),
    ):
        assert editor.postedit(raw_dst, bucket="DIALOGUE", source_text=src) == expected

    for src, safe_dst in (
        ("Visit example.com", "Kunjungi example.com"),
        ("Open config.json", "Buka config.json"),
        ("Value is 3.14", "Nilainya 3.14"),
        ("Release v0.3", "Rilis v0.3"),
        ("Ask Mr. Tanaka", "Tanya Mr. Tanaka"),
        ("Luma!", "Luma..!j"),
    ):
        assert editor.postedit(safe_dst, bucket="DIALOGUE", source_text=src) == safe_dst


def test_free_google_wave_a_shake_zw_and_scroll_credits(tmp_path: Path) -> None:
    """Verify \\ShakeA, zero-width stripping before cache, and SCROLL credit vs narrative."""
    sent_queries: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        queries = parse_qs(request.content.decode("utf-8"))["q"]
        sent_queries.extend(queries)
        outs: list[str] = []
        for q in queries:
            if "skeleton" in q.lower():
                outs.append(
                    q.replace(
                        "A skeleton? What is this doing here?",
                        "Sebuah kerangka? Apa yang dilakukannya di sini?",
                    )
                )
            elif "investigator" in q.lower():
                outs.append("Bukankah penyidik \u200b\u200bitu juga bilang begitu?")
            elif "silent hall" in q.lower():
                outs.append(
                    q.replace("walked through the silent hall.", "berjalan melewati aula sunyi.")
                )
            else:
                outs.append(q)
        return httpx.Response(200, json=outs)

    items = [
        TranslationItem(
            unit_id="u_shake",
            source_text=r"\n<[ ELENA ]> \ShakeA skeleton? What is this doing here?",
            bucket="DIALOGUE",
            speaker="ELENA",
        ),
        TranslationItem(
            unit_id="u_zw",
            source_text=r"\n<[ MARCUS ]> Didn't that investigator say the same?",
            bucket="DIALOGUE",
            speaker="MARCUS",
        ),
        TranslationItem(
            unit_id="u_credit_1",
            source_text="Mr. Vance",
            bucket="SCROLL",
        ),
        TranslationItem(
            unit_id="u_credit_2",
            source_text="Elena, Marcus, Himeworks, Waynee95, Mr. Vance,",
            bucket="SCROLL",
        ),
        TranslationItem(
            unit_id="u_scroll_nar",
            source_text="Mr. Vance walked through the silent hall.",
            bucket="SCROLL",
        ),
    ]

    db_path = tmp_path / "free_wave_a.db"

    async def run() -> tuple[BatchTranslationResult, str | None]:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        with TranslationCache(db_path) as cache:
            async with FreeGoogleTranslator(
                cache=cache,
                transport=httpx.MockTransport(handler),
                sleep_fn=sleep_fn,
                clock=clock,
            ) as tr:
                res = await tr.translate_batch(items)
                zw_entry = cache.get_translation(tr._build_key(items[1], "free_html"))
                return res, (zw_entry.translated_text if zw_entry else None)

    res, cached_zw = asyncio.run(run())
    by_id = {r.unit_id: r for r in res.results}

    assert by_id["u_shake"].quarantined is False
    assert by_id["u_shake"].translated_text == (
        r"\n<[ ELENA ]> \ShakeSebuah kerangka? Apa yang dilakukannya di sini?"
    )

    assert (
        by_id["u_zw"].translated_text == r"\n<[ MARCUS ]> Bukankah penyidik itu juga bilang begitu?"
    )
    assert "\u200b" not in (cached_zw or "")
    assert cached_zw == r"\n<[ MARCUS ]> Bukankah penyidik itu juga bilang begitu?"

    assert by_id["u_credit_1"].translated_text == "Mr. Vance"
    assert by_id["u_credit_2"].translated_text == "Elena, Marcus, Himeworks, Waynee95, Mr. Vance,"
    assert "berjalan melewati aula sunyi." in by_id["u_scroll_nar"].translated_text
    assert any("silent hall" in q for q in sent_queries)


def test_wave_d_free_partial_english_paragraph_and_battle_log_mz() -> None:
    """Detect partial-EN multi-sentence output without pause escapes and handle MZ BATTLE_LOG."""
    from urllib.parse import parse_qsl

    http_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        q_vals = [v for k, v in parse_qsl(request.content.decode("utf-8")) if k == "q"]
        http_calls.extend(q_vals)
        outs: list[str] = []
        for q in q_vals:
            if "We reached the old harbor at dawn." in q and "The silver gate" in q:
                outs.append(
                    "Kami tiba di pelabuhan tua saat fajar. "
                    "The silver gate was already open for us."
                )
            elif q == "We reached the old harbor at dawn.":
                outs.append("Kami tiba di pelabuhan tua saat fajar.")
            elif q == "The silver gate was already open for us.":
                outs.append("Gerbang perak itu sudah terbuka untuk kita.")
            elif "lunges forward!" in q:
                # Dummy name + verb -> verb translation
                outs.append(q.replace("lunges forward!", "menerjang maju!"))
            else:
                outs.append(q)
        return httpx.Response(200, json=outs)

    items = [
        TranslationItem(
            unit_id="u_para",
            source_text=(
                "We reached the old harbor at dawn. The silver gate was already open for us."
            ),
            bucket="DIALOGUE",
            speaker="NARRATOR",
        ),
        TranslationItem(unit_id="b_atk", source_text="%1 attacks!", bucket="BATTLE_LOG"),
        TranslationItem(unit_id="b_grd", source_text="%1 guards.", bucket="BATTLE_LOG"),
        TranslationItem(unit_id="b_lunge", source_text="%1 lunges forward!", bucket="BATTLE_LOG"),
    ]

    async def run() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(handler),
            sleep_fn=sleep_fn,
            clock=clock,
        ) as tr:
            return await tr.translate_batch(items)

    res = asyncio.run(run())
    by_id = {r.unit_id: r for r in res.results}

    assert by_id["u_para"].quarantined is False
    assert (
        by_id["u_para"].translated_text
        == "Kami tiba di pelabuhan tua saat fajar. Gerbang perak itu sudah terbuka untuk kita."
    )
    assert by_id["b_atk"].translated_text == "%1 menyerang!"
    assert by_id["b_grd"].translated_text == "%1 bertahan."
    assert by_id["b_lunge"].translated_text == "%1 menerjang maju!"
    assert "%1 attacks!" not in http_calls
    assert "%1 guards." not in http_calls


def test_ui_menu_rpg_classic_and_location_short_phrases_scoped_no_dialogue_bleed(
    tmp_path: Path,
) -> None:
    from lokarpg.engines.rm_json.parser import (
        read_mv_json,
        translate_system_json,
        write_mv_json,
    )
    from lokarpg.translators.free_google import DEFAULT_SHORT_PHRASES_PATH, ShortPhraseDict

    phrases = ShortPhraseDict()
    expected_ui_menu = {
        "Options": "Pengaturan",
        "Clear": "Kosongkan",
        "Load Game": "Muat Permainan",
        "Key Item": "Barang Penting",
        "Inn": "Penginapan",
        "Tavern": "Kedai",
        "Blacksmith": "Pandai Besi",
        "Alchemist": "Alkemis",
        "Magic Shop": "Toko Sihir",
        "General Store": "Toko Umum",
        "Adventurers Guild": "Guild Petualang",
        "Throne Room": "Ruang Takhta",
    }
    for src, target in expected_ui_menu.items():
        assert phrases.lookup(src, "UI_MENU") == target

    for no_bleed in (
        "Options",
        "Clear",
        "Inn",
        "Tavern",
        "Blacksmith",
        "Magic Shop",
        "Stables",
    ):
        assert phrases.lookup(no_bleed, "DIALOGUE") is None

    raw_data = json.loads(DEFAULT_SHORT_PHRASES_PATH.read_text(encoding="utf-8"))
    ui_menu_lower = {k.lower() for k in raw_data["by_bucket"]["UI_MENU"]}
    shared_lower = {k.lower() for k in raw_data["shared"]}
    for homograph in ("Keep", "Mine", "Spring", "Bar", "Forge", "Stable", "Party"):
        assert homograph.lower() not in ui_menu_lower
        assert homograph.lower() not in shared_lower

    sys_path = tmp_path / "System.json"
    write_mv_json(
        sys_path,
        {
            "terms": {
                "commands": ["Options"],
                "messages": {},
            }
        },
    )
    report = translate_system_json(sys_path)
    after = read_mv_json(sys_path)
    assert report.commands_translated == 1
    assert after["terms"]["commands"] == ["Pengaturan"]


def test_short_phrase_dict_choice_ui_fallback_and_outer_tag_preservation() -> None:
    """CHOICE falls back to UI_MENU (preserving CHOICE overrides) and keeps outer tags."""
    from lokarpg.translators.free_google import ShortPhraseDict

    phrases = ShortPhraseDict()
    assert phrases.lookup("Confirm", "CHOICE") == "Konfirmasi"
    assert phrases.lookup("Load Game<Continue>", "CHOICE") == "Muat Permainan<Continue>"
    assert phrases.lookup("Load Game<Continue>", "UI_MENU") == "Muat Permainan<Continue>"
    assert phrases.lookup(r"\C[1]Confirm\C[0]", "CHOICE") == r"\C[1]Konfirmasi\C[0]"
    assert phrases.lookup("<Center>Confirm</Center>", "CHOICE") == "<Center>Konfirmasi</Center>"
    assert (
        phrases.lookup("<hl>Confirm<rhl>", "CHOICE", custom_tags=("hl", "rhl"))
        == "<hl>Konfirmasi<rhl>"
    )
    # CHOICE-specific mappings must take precedence over UI_MENU.
    assert phrases.lookup("Back", "CHOICE") == "Mundur"
    assert phrases.lookup("Save", "CHOICE") == "Selamatkan"
    assert phrases.lookup("Back", "UI_MENU") == "Kembali"

    calls = 0

    def fail_if_called(_req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(500)

    items = [
        TranslationItem(unit_id="c1", source_text="Confirm", bucket="CHOICE"),
        TranslationItem(unit_id="c2", source_text="Load Game<Continue>", bucket="CHOICE"),
        TranslationItem(unit_id="u1", source_text="Load Game<Continue>", bucket="UI_MENU"),
    ]

    async def run() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(fail_if_called),
            sleep_fn=sleep_fn,  # type: ignore[arg-type]
            clock=clock,  # type: ignore[arg-type]
        ) as tr:
            return await tr.translate_batch(items)

    res = asyncio.run(run())
    assert calls == 0
    assert [r.translated_text for r in res.results] == [
        "Konfirmasi",
        "Muat Permainan<Continue>",
        "Muat Permainan<Continue>",
    ]


def test_w22_free_google_keeps_exempt_common_english_actor_and_custom_terms() -> None:
    from lokarpg.core.models import GameStyleProfile, GlossaryTerm

    profile = GameStyleProfile(
        game_title="ExemptTest",
        genre_and_tone="RPG",
        glossary={
            "Hope": GlossaryTerm(target="Hope", mode="keep", category="Actors"),
            "Light": GlossaryTerm(target="Light", mode="keep", category="Custom"),
            "Apple": GlossaryTerm(target="Apple", mode="keep", category="Items"),
        },
    )
    tr = FreeGoogleTranslator(
        source_lang="en",
        style_profile=profile,
        glossary_keep_terms=("Hope", "Light", "Apple"),
    )
    assert tr._glossary_keep_terms == ("Hope", "Light")


def test_w22_dummy_names_preserved_allows_indonesian_clitics() -> None:
    from lokarpg.translators.free_google import _all_dummy_names_preserved

    for clitic_form in (
        "Pegang tangan Alexnya.",
        "Pegang tangan Alex-nya!",
        "Tanya Alexku.",
        "Bantu Alex-mu.",
        "Apakah Alexkah itu?",
        "Hanya Alexlah yang bisa.",
        "Entah Alextah.",
        "Bahkan Alexpun diam.",
        "Itu milik Alex'nya.",
    ):
        assert _all_dummy_names_preserved(clitic_form, {"Alex": "Metcalfe"}) is True

    assert _all_dummy_names_preserved("Pegang tangan Alexander.", {"Alex": "Metcalfe"}) is False
    assert (
        _all_dummy_names_preserved("Alex menemui dia.", {"Alex": "Metcalfe", "Maya": "Logan"})
        is False
    )


def test_w22_free_google_fail_fast_raises_only_when_configured() -> None:
    from lokarpg.translators.base import TranslationBackendError

    def html_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/html"}, text="<html>cap</html>")

    items = [TranslationItem(unit_id="u1", source_text="Hello there.", bucket="DIALOGUE")]

    async def _run(raise_flag: bool) -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(html_handler),
            sleep_fn=sleep_fn,  # type: ignore[arg-type]
            clock=clock,  # type: ignore[arg-type]
            raise_on_breaker_exhausted=raise_flag,
        ) as tr:
            return await tr.translate_batch(items)

    swallowed = asyncio.run(_run(False))
    assert swallowed.results[0].quarantined is True

    with pytest.raises(TranslationBackendError) as exc_info:
        asyncio.run(_run(True))
    assert exc_info.value.fail_fast is True


def test_w22_gtx_fallback_does_not_clear_5xx_or_steal_half_open_probe() -> None:
    calls = 0

    def gtx_ok(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=[[["Halo", "Hello"]]])

    async def _run() -> tuple[str, bool, bool]:
        t = [100.0]

        def clock() -> float:
            return t[0]

        async def sleep_fn(delay: float) -> None:
            t[0] += delay

        breaker = CircuitBreaker(failure_threshold=1, cooldown_seconds=5.0, clock=clock)
        breaker.record_failure()
        assert breaker.state == "open"
        t[0] = 106.0
        assert breaker.state == "half_open"

        tr = FreeGoogleTranslator(
            transport=httpx.MockTransport(gtx_ok),
            circuit_breaker=breaker,
            sleep_fn=sleep_fn,  # type: ignore[arg-type]
            clock=clock,  # type: ignore[arg-type]
        )
        tr._clients5_open_via_5xx = True
        try:
            # Consume half-open probe for clients5; gtx must not touch it or clear 5xx flag.
            assert breaker.try_enter() is True
            out = await tr._get_gtx_singleton("Hello", fmt="text", stats={})
            with pytest.raises(CircuitBreakerOpenError):
                breaker.try_enter()
            breaker.release_half_open_probe()
            return out, tr._clients5_open_via_5xx, breaker.try_enter()
        finally:
            await tr.aclose()

    out, flag_kept, second_probe_allowed = asyncio.run(_run())
    assert out == "Halo"
    assert calls == 1
    assert flag_kept is True
    assert second_probe_allowed is True


def test_w22_free_google_tier1_jp_passthrough_quarantined_counted_once() -> None:
    def echo_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=["Attack now"])

    items = [TranslationItem(unit_id="jp1", source_text="Attack now", bucket="DIALOGUE")]

    async def _run() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with FreeGoogleTranslator(
            source_lang="ja",
            transport=httpx.MockTransport(echo_handler),
            sleep_fn=sleep_fn,  # type: ignore[arg-type]
            clock=clock,  # type: ignore[arg-type]
            max_rate_limit_retries=0,
        ) as tr:
            return await tr.translate_batch(items)

    res = asyncio.run(_run())
    assert res.results[0].quarantined is True
    assert res.stats["quarantined"] == 1


def test_w22_free_google_capitalizes_jp_speaker_box_single_and_multiline() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = request.content.decode("utf-8")
        if "ボス" in body or "%E3%83%9C%E3%82%B9" in body:
            return httpx.Response(200, json=["bos"])
        if "ログレス" in body or "%E3%83%AD%E3%82%B0%E3%83%AC%E3%82%B9" in body:
            return httpx.Response(200, json=["logres"])
        return httpx.Response(200, json=["bos"])

    items = [
        TranslationItem(unit_id="ev1:speaker", source_text="ボス", bucket="UI_MENU"),
        TranslationItem(unit_id="ev2:speaker", source_text="ログレス", bucket="UI_MENU"),
        TranslationItem(unit_id="ev3:0", source_text="ボス", bucket="DIALOGUE"),
    ]

    async def _run() -> tuple[list[str], str]:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with FreeGoogleTranslator(
            source_lang="ja",
            transport=httpx.MockTransport(handler),
            sleep_fn=sleep_fn,  # type: ignore[arg-type]
            clock=clock,  # type: ignore[arg-type]
        ) as tr:
            res = await tr.translate_batch(items)
            tag_item = TranslationItem(
                unit_id="ev4:speaker",
                source_text=r"\c[2]ボス\c[0]",
                bucket="UI_MENU",
            )
            tag_cand = tr._finalize_candidate(tag_item, r"\c[2]bos\c[0]")
            return [r.translated_text for r in res.results], tag_cand

    got, tag_cand = asyncio.run(_run())
    assert got == ["Bos", "Logres", "Bos"]
    assert tag_cand == r"\c[2]Bos\c[0]"


def test_w22_free_google_multiline_speaker_applies_postedit_fn() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "clients5.google.com":
            import urllib.parse

            parsed = urllib.parse.parse_qs(request.content.decode("utf-8"))
            qs = parsed.get("q", [])
            return httpx.Response(200, json=["bos" if i == 0 else "logres" for i in range(len(qs))])
        return httpx.Response(500)

    items = [
        TranslationItem(unit_id="ev1:speaker", source_text="ボス\nログレス", bucket="UI_MENU"),
    ]

    async def _run() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with FreeGoogleTranslator(
            source_lang="ja",
            transport=httpx.MockTransport(handler),
            sleep_fn=sleep_fn,  # type: ignore[arg-type]
            clock=clock,  # type: ignore[arg-type]
        ) as tr:
            return await tr.translate_batch(items)

    res = asyncio.run(_run())
    assert res.results[0].translated_text == "Bos\nLogres"


def test_w22_free_google_tier3_and_cache_recheck_pass_custom_tags_and_source_lang(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import lokarpg.translators.free_google as fg_mod

    seen_tokenize_kwargs: list[dict[str, object]] = []
    orig_tokenize = fg_mod.tokenize_mv_escapes

    def spy_tokenize(text: str, *args, **kwargs):  # type: ignore[no-untyped-def]
        seen_tokenize_kwargs.append(dict(kwargs))
        return orig_tokenize(text, *args, **kwargs)

    seen_norm_kwargs: list[dict[str, object]] = []
    orig_norm = fg_mod.normalize_for_translation

    def spy_norm(text: str, *args, **kwargs):  # type: ignore[no-untyped-def]
        seen_norm_kwargs.append(dict(kwargs))
        return orig_norm(text, *args, **kwargs)

    monkeypatch.setattr(fg_mod, "tokenize_mv_escapes", spy_tokenize)
    monkeypatch.setattr(fg_mod, "normalize_for_translation", spy_norm)

    cache = TranslationCache(tmp_path / "cache.sqlite")
    item = TranslationItem(
        unit_id="u_cache",
        source_text="Hello there",
        bucket="DIALOGUE",
    )

    async def _run() -> None:
        _, clock, sleep_fn = _instant_clock_and_sleep()

        def ok_handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=["Halo di sana"])

        async with FreeGoogleTranslator(
            cache=cache,
            custom_tags=("hl",),
            source_lang="ja",
            transport=httpx.MockTransport(ok_handler),
            sleep_fn=sleep_fn,  # type: ignore[arg-type]
            clock=clock,  # type: ignore[arg-type]
        ) as tr:
            state = orig_norm(item.source_text, bucket=item.bucket, source_lang="ja")
            await tr._translate_tier3_body(item, state, {})
            cache.upsert_translations(
                [
                    CacheEntry(
                        cache_key=tr._build_key(item, tr._primary_shield_mode),
                        source_hash=hash_source_text(item.source_text),
                        context_bucket=item.bucket,
                        speaker_id=item.speaker,
                        mode=tr._primary_shield_mode,
                        provider=tr.provider_name,
                        model_id=tr.model_id,
                        source_text=item.source_text,
                        translated_text="Halo di sana",
                        origin="draft_mt",
                        source_lang="ja",
                    )
                ]
            )
            await tr.translate_batch([item])

    try:
        asyncio.run(_run())
    finally:
        cache.close()

    assert any(kw.get("custom_tags") == ("hl",) for kw in seen_tokenize_kwargs)
    assert any(
        kw.get("custom_tags") == ("hl",) and kw.get("source_lang") == "ja"
        for kw in seen_norm_kwargs
    )


def test_free_ja_actor_profile_seeder_romanizes_katakana_and_unlocks_kanji() -> None:
    from lokarpg.core.models import GameStyleProfile, GlossaryTerm
    from lokarpg.translators.free_google import seed_free_ja_actor_profile

    actors = ("デルカ", "カイト", "バーリ", "ヴァイス", "デルカ・ヴァイス", "蒼井海斗")
    seeded, unlocked = seed_free_ja_actor_profile(None, actors, source_lang="ja", game_title="JP")
    assert seeded is not None
    assert seeded.glossary["デルカ"].mode == "translate"
    assert seeded.glossary["デルカ"].target == "Deruka"
    assert seeded.glossary["デルカ"].category == "Actors"
    assert seeded.glossary["カイト"].target == "Kaito"
    assert seeded.glossary["バーリ"].target == "Baari"
    assert seeded.glossary["ヴァイス"].target == "Vaisu"
    assert seeded.glossary["デルカ・ヴァイス"].target == "Deruka Vaisu"
    assert "蒼井海斗" not in seeded.glossary
    assert "蒼井海斗" in unlocked

    # EN source mode leaves profile and unlock list untouched.
    en_profile, en_unlocked = seed_free_ja_actor_profile(None, actors, source_lang="en")
    assert en_profile is None
    assert en_unlocked == ()

    # Explicit user mode='keep' entries (custom or saved profile) must never be overridden.
    user_profile = GameStyleProfile(
        game_title="JP",
        genre_and_tone="RPG",
        glossary={
            "蒼井海斗": GlossaryTerm(target="蒼井海斗", mode="keep", category="Actors"),
            "デルカ": GlossaryTerm(target="デルカ", mode="keep", category="Custom"),
        },
    )
    merged, merged_unlocked = seed_free_ja_actor_profile(
        user_profile, actors, source_lang="ja", game_title="JP"
    )
    assert merged is not None
    assert merged.glossary["蒼井海斗"].mode == "keep"
    assert merged.glossary["デルカ"].mode == "keep"
    assert merged.glossary["デルカ"].category == "Custom"
    assert merged.glossary["カイト"].target == "Kaito"
    assert "蒼井海斗" not in merged_unlocked


def test_free_ja_translates_actors_and_dialogue_while_respecting_explicit_keep() -> None:
    from lokarpg.translators.free_google import seed_free_ja_actor_profile

    actors = ("デルカ", "カイト", "ヴァイス", "デルカ・ヴァイス", "蒼井海斗")
    seeded, unlocked = seed_free_ja_actor_profile(None, actors, source_lang="ja", game_title="JP")
    assert seeded is not None

    def handler(request: httpx.Request) -> httpx.Response:
        queries = parse_qs(request.content.decode("utf-8"))["q"]
        out: list[str] = []
        for q in queries:
            if "蒼井海斗" in q:
                out.append(q.replace("蒼井海斗", "Kaito Aoi"))
            elif "の部屋" in q:
                out.append(q.replace("の部屋", " kamar"))
            elif "を手に入れた！" in q:
                out.append(q.replace("を手に入れた！", " berhasil didapatkan!"))
            else:
                out.append(q)
        return httpx.Response(200, json=out)

    items = [
        TranslationItem(
            unit_id="Map001:ev12:p0:cmd10:101:speaker",
            source_text="デルカ",
            bucket="UI_MENU",
            speaker="デルカ",
            protected_terms=("デルカ",),
        ),
        TranslationItem(
            unit_id="Map004:ev5:p0:cmd12:101:speaker",
            source_text="デルカ・ヴァイス",
            bucket="UI_MENU",
            speaker="デルカ・ヴァイス",
            protected_terms=("デルカ・ヴァイス", "デルカ", "ヴァイス"),
        ),
        TranslationItem(
            unit_id="Actors:1:name",
            source_text="カイト",
            bucket="UI_MENU",
            protected_terms=("カイト",),
        ),
        TranslationItem(
            unit_id="Map001:displayName",
            source_text="デルカの部屋",
            bucket="UI_MENU",
            protected_terms=("デルカ",),
        ),
        TranslationItem(
            unit_id="Actors:10:name",
            source_text="蒼井海斗",
            bucket="UI_MENU",
            protected_terms=("蒼井海斗",),
        ),
        TranslationItem(
            unit_id="Map001:ev2:p0:cmd1:101:p0",
            source_text="エクスカリバーを手に入れた！",
            bucket="DIALOGUE",
        ),
    ]

    async def _run() -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(handler),
            sleep_fn=sleep_fn,  # type: ignore[arg-type]
            clock=clock,  # type: ignore[arg-type]
            source_lang="ja",
            style_profile=seeded,
            glossary_keep_terms=("エクスカリバー",),
            unlocked_actor_terms=unlocked,
        ) as tr:
            return await tr.translate_batch(items)

    res = asyncio.run(_run())
    by_id = {r.unit_id: r for r in res.results}
    assert by_id["Map001:ev12:p0:cmd10:101:speaker"].translated_text == "Deruka"
    assert by_id["Map004:ev5:p0:cmd12:101:speaker"].translated_text == "Deruka Vaisu"
    assert by_id["Actors:1:name"].translated_text == "Kaito"
    assert "Deruka" in by_id["Map001:displayName"].translated_text
    assert "デルカ" not in by_id["Map001:displayName"].translated_text
    assert by_id["Actors:10:name"].translated_text == "Kaito Aoi"
    assert "エクスカリバー" in by_id["Map001:ev2:p0:cmd1:101:p0"].translated_text


def test_free_ja_normalizes_u30fb_and_u00b7_ellipsis_across_all_three_paths() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        queries = parse_qs(request.content.decode("utf-8"))["q"]
        out: list[str] = []
        for q in queries:
            if "これ話すの長くなるけどいい？" in q:
                out.append("Ini akan menjadi cerita yang panjang, tapi oke?")
            elif "ええ" in q:
                out.append("Ya······")
            else:
                out.append(q)
        return httpx.Response(200, json=out)

    ja_items = [
        TranslationItem(unit_id="skip_dots", source_text="・・・・・・", bucket="DIALOGUE"),
        TranslationItem(unit_id="skip_bang", source_text="・・・・・・！", bucket="DIALOGUE"),
        TranslationItem(unit_id="skip_q", source_text="・・・・・・？", bucket="DIALOGUE"),
        TranslationItem(unit_id="skip_dash", source_text="---", bucket="DIALOGUE"),
        TranslationItem(unit_id="skip_punct", source_text="！？", bucket="DIALOGUE"),
        TranslationItem(
            unit_id="lead_orn",
            source_text="・・・・・・これ話すの長くなるけどいい？",
            bucket="DIALOGUE",
        ),
        TranslationItem(unit_id="mt_u00b7", source_text="ええ・・・・・・", bucket="DIALOGUE"),
        TranslationItem(
            unit_id="keep_dot",
            source_text="アリス・ボブ",
            bucket="DIALOGUE",
            protected_terms=("アリス・ボブ",),
        ),
    ]

    async def _run(src_lang: str, batch: list[TranslationItem]) -> BatchTranslationResult:
        _, clock, sleep_fn = _instant_clock_and_sleep()
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(handler),
            sleep_fn=sleep_fn,  # type: ignore[arg-type]
            clock=clock,  # type: ignore[arg-type]
            source_lang=src_lang,
        ) as tr:
            return await tr.translate_batch(batch)

    ja_res = {r.unit_id: r.translated_text for r in asyncio.run(_run("ja", ja_items)).results}
    assert ja_res["skip_dots"] == "..."
    assert ja_res["skip_bang"] == "...!"
    assert ja_res["skip_q"] == "...?"
    assert ja_res["skip_dash"] == "---"
    assert ja_res["skip_punct"] == "！？"
    assert ja_res["lead_orn"].startswith("...")
    assert "・・・" not in ja_res["lead_orn"]
    assert ja_res["mt_u00b7"] == "Ya..."
    assert ja_res["keep_dot"] == "アリス・ボブ"

    en_items = [
        TranslationItem(unit_id="en_skip", source_text="・・・・・・", bucket="DIALOGUE"),
        TranslationItem(unit_id="en_dots", source_text="Wait (´・ω・｀)", bucket="DIALOGUE"),
    ]
    en_res = {r.unit_id: r.translated_text for r in asyncio.run(_run("en", en_items)).results}
    assert en_res["en_skip"] == "・・・・・・"
    assert "(´・ω・｀)" in en_res["en_dots"]


def test_job_manager_free_ja_seeds_actors_and_unlocks_kanji_without_profile_yaml(
    tmp_path: Path,
) -> None:
    from lokarpg.web.job_manager import JobManager

    game_root = tmp_path / "jp_free_game"
    data_dir = game_root / "data"
    data_dir.mkdir(parents=True)
    (game_root / "js" / "plugins").mkdir(parents=True)
    (game_root / "fonts").mkdir(parents=True)
    (game_root / "js" / "rmmz_core.js").write_text("", encoding="utf-8")
    (game_root / "js" / "plugins.js").write_text("var $plugins = [];", encoding="utf-8")
    (data_dir / "System.json").write_text(
        json.dumps({"gameTitle": "デルカテスト", "locale": "ja_JP"}),
        encoding="utf-8",
    )
    (data_dir / "Actors.json").write_text(
        json.dumps(
            [
                None,
                {"id": 1, "name": "デルカ"},
                {"id": 2, "name": "蒼井海斗"},
            ]
        ),
        encoding="utf-8",
    )
    (data_dir / "MapInfos.json").write_text(
        json.dumps([None, {"id": 1, "name": "デルカの部屋"}]),
        encoding="utf-8",
    )
    (data_dir / "Map001.json").write_text(
        json.dumps(
            {
                "displayName": "デルカの部屋",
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
                                    {"code": 401, "indent": 0, "parameters": ["・・・・・・！"]},
                                    {
                                        "code": 101,
                                        "indent": 0,
                                        "parameters": ["", 0, 0, 2, "蒼井海斗"],
                                    },
                                    {"code": 401, "indent": 0, "parameters": ["ええ・・・・・・"]},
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
    for tbl in (
        "Classes",
        "Skills",
        "Items",
        "Weapons",
        "Armors",
        "Enemies",
        "Troops",
        "States",
        "CommonEvents",
    ):
        (data_dir / f"{tbl}.json").write_text("[null]", encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        queries = parse_qs(request.content.decode("utf-8"))["q"]
        out: list[str] = []
        for q in queries:
            if "蒼井海斗" in q:
                out.append(q.replace("蒼井海斗", "Kaito Aoi"))
            elif "の部屋" in q:
                out.append(q.replace("の部屋", " kamar"))
            elif "ええ" in q:
                out.append("Ya······")
            else:
                out.append(q)
        return httpx.Response(200, json=out)

    async def _run() -> dict[str, str]:
        jm = JobManager(transport=httpx.MockTransport(handler))
        try:
            scan = await jm.register_scan(project_path=game_root)
            snap = await jm.start_job(scan_id=scan.scan_id, mode="free", source_lang="ja")
            job = jm._jobs[snap.job_id]
            assert job.task is not None
            await asyncio.wait_for(job.task, timeout=10.0)
            assert jm.get_snapshot(snap.job_id).status == "completed"
            ws = jm._get_workspace(scan.scan_id)
            with TranslationCache(ws.db_path) as cache:
                rows = cache.list_job_progress(snap.job_id)
                tr_map = cache.get_translations_batch([r.cache_key for r in rows])
                return {
                    r.unit_id: tr_map[r.cache_key].translated_text
                    for r in rows
                    if r.cache_key in tr_map
                }
        finally:
            await jm.shutdown()

    got = asyncio.run(_run())
    assert got["Actors:1:name"] == "Deruka"
    assert got["Actors:2:name"] == "Kaito Aoi"
    assert "Deruka" in got["Map001:displayName"]
    assert "デルカ" not in got["Map001:displayName"]
    assert got["Map001:ev1:p0:cmd0:101:speaker"] == "Deruka"
    assert got["Map001:ev1:p0:cmd0:101:p0"] == "...!"
    assert got["Map001:ev1:p0:cmd2:101:speaker"] == "Kaito Aoi"
    assert got["Map001:ev1:p0:cmd2:101:p0"] == "Ya..."


def test_wave2d_free_google_flushes_incremental_cache_before_midbatch_failure(
    tmp_path: Path,
) -> None:
    """When chunk 2 fails mid-batch, chunk 1 translations are already persisted in cache.db."""
    from lokarpg.core.cache import TranslationCache

    db_path = tmp_path / "inc_free.db"
    items = [
        TranslationItem(
            unit_id=f"u_{i:03d}",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text=f"Unique dialogue sentence number {i} arrives.",
        )
        for i in range(130)
    ]
    call_counter = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        import urllib.parse

        call_counter["n"] += 1
        if call_counter["n"] == 1:
            parsed = urllib.parse.parse_qs(request.content.decode("utf-8"))
            qs = parsed.get("q", [])
            return httpx.Response(200, json=[f"Kalimat {idx}" for idx in range(len(qs))])
        return httpx.Response(403, text="captcha blocked")

    async def _run() -> None:
        _, clk, slp = _instant_clock_and_sleep()
        with TranslationCache(db_path) as cache:
            async with FreeGoogleTranslator(
                cache=cache,
                transport=httpx.MockTransport(handler),
                sleep_fn=slp,  # type: ignore[arg-type]
                clock=clk,  # type: ignore[arg-type]
                max_batch_items=25,
                max_batch_chars=2000,
                raise_on_breaker_exhausted=True,
            ) as tr:
                from lokarpg.translators.base import (
                    CircuitBreakerOpenError,
                    PauseableBackendError,
                )

                with pytest.raises((PauseableBackendError, CircuitBreakerOpenError)):
                    await tr.translate_batch(items)

    asyncio.run(_run())
    with TranslationCache(db_path) as cache:
        keys = [FreeGoogleTranslator(source_lang="en")._build_key(it, "free_html") for it in items]
        saved = cache.get_translations_batch(keys)
    assert len(saved) >= 25, f"Expected first chunk persisted before failure, got {len(saved)}"
    assert len(saved) < len(items)
