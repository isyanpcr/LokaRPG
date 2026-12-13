from __future__ import annotations

import asyncio
import json
from pathlib import Path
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
    assert by_id["u5"].translated_text == "Meleset!"
    assert by_id["u6"].translated_text == r"\n<Lyra>Tunggu!\^"
    assert by_id["u7"].translated_text == "AWAS!"


def test_clients5_post_multi_q_mapping_html_unescape_and_char_budget_split() -> None:
    seen_batches: list[list[str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert "clients5.google.com" in str(request.url)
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
        if "clients5.google.com" in str(request.url):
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
        host = "clients5" if "clients5.google.com" in str(request.url) else "gtx"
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
    assert editor.postedit("Pedang ini milik Anda.", bucket="DIALOGUE") == "Pedang ini milikmu."
    assert editor.postedit("Milik Anda! MILIK ANDA!", bucket="DIALOGUE") == "Milikmu! MILIKMU!"
    assert editor.postedit("HEY! ANDA!", bucket="DIALOGUE") == "HEI! KAMU!"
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
        == "Aku percaya kepada Kamu."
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
        if "clients5.google.com" in str(request.url):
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

    # No clients5 bisection after batch 502; Tier 1 goes directly to gtx per item.
    assert calls[:3] == [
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
        if "clients5.google.com" in str(request.url):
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
        editor.postedit("Apakah itu keputusan Anda?", bucket="DIALOGUE")
        == "Apakah itu keputusan kamu?"
    )
    assert (
        editor.postedit("Bantu \\C[2]Saya\\C[0] dulu! Anda siap?", bucket="DIALOGUE")
        == "Bantu \\C[2]aku\\C[0] dulu! Kamu siap?"
    )
    assert (
        editor.postedit("\\n<Lyra>Saya siap! Mereka menunggu Anda.", bucket="DIALOGUE")
        == "\\n<Lyra>Aku siap! Mereka menunggu kamu."
    )

    # Literal possessives and stiff textbook words in DIALOGUE / CHOICE (santai).
    possessives = editor.postedit(
        "Maafkan pertanyaan Anda tentang studi saya, hidup saya, rumah saya, nama saya, "
        "teman saya, tangan saya, hati saya, keluarga saya, suara saya, dan mata saya.",
        bucket="DIALOGUE",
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
        if "clients5.google.com" in str(request.url):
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

    item = TranslationItem(unit_id="r1", source_text="I can try again.", bucket="DIALOGUE")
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
        "Cek HP dan HP untuk email online atau offline lewat link, "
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
    """Verify comma->escape spacing, ellipsis->word spacing, and ponsel cerdas -> HPmu."""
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
        == "Cek HPmu dan HPku sekarang!"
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
        "Cek HPmu di situs itu, buka email atau email lewat aplikasi chat pakai keyboard, ya Tuhan!"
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
    ) == (
        "Aku ogah banget menunggu lama banget di ruangan kecil banget ini, cepat banget! "
        "Mereka bilang itu bodoh banget."
    )
    assert editor.postedit(
        "Jangan di-ghosting atau nge-chat HP-mu dengan vibes-nya dan outfit-nya saat non-stop "
        "pakai make-up, nanti di-ban loh!",
        bucket="DIALOGUE",
    ) == (
        "Jangan dighosting atau ngechat HPmu dengan vibesnya dan outfitnya saat nonstop "
        "pakai makeup, nanti diban lho!"
    )

    # Stiff formal connectors & extended clitics apply in DIALOGUE/CHOICE (santai/netral),
    # leaving UI_MENU and formal speakers untouched.
    assert editor.postedit(
        "Mengapa dia memiliki pedang kamu apabila maksud kamu jelas, tetapi aku salah aku "
        "di toko kamu dan nyawa kamu dalam bahaya?",
        bucket="DIALOGUE",
    ) == (
        "Kenapa dia punya pedangmu kalau maksudmu jelas, tapi aku salahku "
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
                    TranslationItem(unit_id="sp1", source_text="Don't worry.", bucket="DIALOGUE"),
                    TranslationItem(unit_id="sp2", source_text="Amazing!", bucket="DIALOGUE"),
                    TranslationItem(unit_id="sp3", source_text="How awful", bucket="DIALOGUE"),
                    TranslationItem(unit_id="sp4", source_text="I see.", bucket="DIALOGUE"),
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
