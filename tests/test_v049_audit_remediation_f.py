"""Gelombang 6F TDD remediation tests (v0.4.9 cross-audit Codex + Antigravity)."""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest
from conftest import require_node

# ── Task 1: AsyncCacheWriter (Codex P1-1, Codex P2-1 + AG P1-1, AG P2-5) ─────


def test_f_cache_late_commit_after_close_timeout_does_not_overwrite_newer_write(
    tmp_path: Path,
) -> None:
    from lokarpg.core import cache as cache_mod
    from lokarpg.core.cache import AsyncCacheWriter, TranslationCache

    with TranslationCache(tmp_path / "late_commit.db") as cache:
        cache.create_job(
            "j-late", tmp_path, "ai", "openai", "gpt-4o-mini", {}, status="queued", total_units=1
        )
        entered = threading.Event()
        release = threading.Event()
        finished = threading.Event()
        orig_exec = cache_mod._execute_write_batch

        def _stalled_exec(cache_obj: TranslationCache, batch: list[object]) -> list[object]:
            first_op, first_payload, _, _ = batch[0]  # type: ignore[misc]
            if first_op == "update_job_status" and first_payload == ("j-late", "running"):
                entered.set()
                release.wait(timeout=4.0)
                try:
                    return orig_exec(cache_obj, batch)
                finally:
                    finished.set()
            return orig_exec(cache_obj, batch)

        async def _run() -> None:
            writer = AsyncCacheWriter(cache, max_batch_size=1, close_timeout=0.05)
            await writer.__aenter__()
            with patch.object(cache_mod, "_execute_write_batch", side_effect=_stalled_exec):
                t0 = asyncio.create_task(writer.update_job_status("j-late", "running"))
                assert await asyncio.to_thread(entered.wait, 3.0)
                await writer.close(timeout=0.05)
                cache.update_job_status("j-late", "cancelled")
                release.set()
                assert await asyncio.to_thread(finished.wait, 3.0)
                await asyncio.gather(t0, return_exceptions=True)

        asyncio.run(_run())
        job = cache.get_job("j-late")
        assert job is not None
        assert job.status == "cancelled"


def test_f_cache_drain_pending_async_cancel_unstarted_drains_sync(tmp_path: Path) -> None:
    from lokarpg.core.cache import AsyncCacheWriter, TranslationCache

    with TranslationCache(tmp_path / "drain_unstarted.db") as cache:
        cache.create_job(
            "j-drain-sync",
            tmp_path,
            "ai",
            "openai",
            "gpt-4o-mini",
            {},
            status="queued",
            total_units=1,
        )
        blocker = threading.Event()

        async def _run() -> None:
            pool = ThreadPoolExecutor(max_workers=1)
            loop = asyncio.get_running_loop()
            loop.set_default_executor(pool)
            pool.submit(blocker.wait, 2.0)
            writer = AsyncCacheWriter(cache, max_batch_size=1, close_timeout=0.05)
            await writer.__aenter__()
            t0 = asyncio.create_task(writer.update_job_status("j-drain-sync", "completed"))
            await asyncio.sleep(0.01)
            close_task = asyncio.create_task(writer.close(timeout=0.05))
            await asyncio.sleep(0.08)
            close_task.cancel()
            try:
                with pytest.raises(asyncio.CancelledError):
                    await close_task
            finally:
                blocker.set()
                pool.shutdown(wait=True)
            assert t0.done() and not t0.cancelled() and t0.exception() is None

        asyncio.run(_run())
        job = cache.get_job("j-drain-sync")
        assert job is not None
        assert job.status == "completed"


def test_f_cache_close_live_pending_cancellation_cancels_writer_and_reraises(
    tmp_path: Path,
) -> None:
    from lokarpg.core import cache as cache_mod
    from lokarpg.core.cache import AsyncCacheWriter, TranslationCache

    with TranslationCache(tmp_path / "live_cancel.db") as cache:
        cache.create_job(
            "j-live", tmp_path, "ai", "openai", "gpt-4o-mini", {}, status="queued", total_units=1
        )
        entered = threading.Event()
        release = threading.Event()
        orig_exec = cache_mod._execute_write_batch

        def _slow_exec(cache_obj: TranslationCache, batch: list[object]) -> list[object]:
            first_op, first_payload, _, _ = batch[0]  # type: ignore[misc]
            if first_op == "update_job_status" and first_payload == ("j-live", "running"):
                entered.set()
                release.wait(timeout=3.0)
            return orig_exec(cache_obj, batch)

        async def _run() -> None:
            writer = AsyncCacheWriter(cache, max_batch_size=1, close_timeout=1.0)
            await writer.__aenter__()
            task_ref = writer._task
            assert task_ref is not None
            t0: asyncio.Task[None] | None = None

            async def _caller() -> None:
                nonlocal t0
                t0 = asyncio.create_task(writer.update_job_status("j-live", "running"))
                assert await asyncio.to_thread(entered.wait, 3.0)
                writer._queue.put_nowait(
                    ("update_job_status", ("j-live", "completed"), False, None)
                )
                cur = asyncio.current_task()
                assert cur is not None
                cur.cancel()
                await writer.close()

            with patch.object(cache_mod, "_execute_write_batch", side_effect=_slow_exec):
                wt = asyncio.create_task(_caller())
                timer = threading.Timer(0.05, release.set)
                timer.start()
                try:
                    with pytest.raises(asyncio.CancelledError):
                        await wt
                finally:
                    timer.cancel()
                    release.set()
                    if t0 is not None:
                        await asyncio.gather(t0, return_exceptions=True)
                    if not task_ref.done():
                        task_ref.cancel()
                        await asyncio.gather(task_ref, return_exceptions=True)
            assert task_ref.done()

        asyncio.run(_run())
        job = cache.get_job("j-live")
        assert job is not None
        assert job.status == "completed"


# ── Task 2: Shield & Inspector JS Scanner / Fullwidth Performance ────────────


def test_f_shield_skip_js_quote_closed_linear_nested_unclosed_backticks() -> None:
    import time

    from lokarpg.core.shield import (
        _build_js_paren_map,
        _ChoiceDirectiveScanner,
        _scan_balanced_paren,
        match_choice_directive_at,
        tokenize_mv_escapes,
    )
    from lokarpg.core.validator import validate_translation
    from lokarpg.engines.rm_json.parser import parse_mpp_choice_affixes

    for n in (20, 1000):
        p_and = "if(s[1] && " + ("`${" * n) + ")"
        p_open = "if(" + ("`${" * n) + ")"
        t0 = time.perf_counter()
        _build_js_paren_map(p_and)
        _scan_balanced_paren(p_open, 2)
        match_choice_directive_at(p_and, 0)
        parse_mpp_choice_affixes(p_and)
        tokenize_mv_escapes(p_and)
        validate_translation(p_and, p_and, bucket="CHOICE")
        elapsed = time.perf_counter() - t0
        assert elapsed < 0.2, f"O(2^n) blowup for n={n}: {elapsed:.4f}s"

    s_bt = "if(`a ${if(`b)` && s[1])}"
    assert _ChoiceDirectiveScanner(s_bt).match_at(8) == ("if(`b)` && s[1])", 24)


def test_f_shield_division_after_dotted_js_keyword_property() -> None:
    from lokarpg.core.shield import _is_regex_slash_start, tokenize_mv_escapes
    from lokarpg.engines.rm_json.inspector import _can_start_js_regex
    from lokarpg.engines.rm_json.parser import parse_mpp_choice_affixes

    s_rx = "if(s[1] && obj.in / 2 > 0 && /[a]/.test(x))Go"
    assert parse_mpp_choice_affixes(s_rx) == (
        "if(s[1] && obj.in / 2 > 0 && /[a]/.test(x))",
        "Go",
        "",
        True,
    )
    for kw in ("in", "return", "delete", "of"):
        for expr_prefix in (f"obj.{kw}", f"obj?.{kw}", f"obj. {kw}"):
            line = f"if(s[1] && {expr_prefix} / 2 > 0)Pick"
            assert parse_mpp_choice_affixes(line) == (
                f"if(s[1] && {expr_prefix} / 2 > 0)",
                "Pick",
                "",
                True,
            )
            toks = tokenize_mv_escapes(line)
            assert any(
                t.kind == "ESCAPE_CHOICE_COND" and t.raw == f"if(s[1] && {expr_prefix} / 2 > 0)"
                for t in toks
            ), toks
            div_sample = f"{expr_prefix} / 2"
            slash_idx = div_sample.index("/")
            assert _is_regex_slash_start(div_sample, 0, slash_idx) is False
            assert _can_start_js_regex(div_sample, slash_idx) is False


def test_f_shield_fullwidth_escape_slice_linear_with_eol_closer() -> None:
    import time

    from lokarpg.core.shield import strip_ruby_tags, tokenize_mv_escapes

    samples = [
        ("tok_lt", lambda: tokenize_mv_escapes("\uff3c\uff58\uff1c" * 1500 + "\uff1e")),
        (
            "tok_dbl",
            lambda: tokenize_mv_escapes("\uff3c\uff58\uff1c\uff1c" * 1500 + "\uff1e\uff1e"),
        ),
        ("tok_brace", lambda: tokenize_mv_escapes("\uff3c\uff58\uff5b" * 1500 + "\uff5d")),
        ("ruby_x", lambda: strip_ruby_tags("\uff3c\uff58\uff1c" * 1500 + "\uff1e")),
        ("ruby_n", lambda: strip_ruby_tags("\uff3c\uff4e\uff1c" * 1500 + "\uff1e")),
    ]
    for label, fn in samples:
        t0 = time.perf_counter()
        fn()
        elapsed = time.perf_counter() - t0
        assert elapsed < 0.2, f"O(n^2) fullwidth escape in {label}: {elapsed:.4f}s"

    toks = tokenize_mv_escapes("\uff3cn\uff1c\uff1cunclosed \uff3cn\uff1cHero\uff1e")
    assert any(t.kind == "ESCAPE_YANFLY" and t.code_key == "\\n<hero>" for t in toks)


def test_f_shield_js_template_4096_truncated_linear_without_false_poison() -> None:
    import time

    from lokarpg.core.shield import tokenize_mv_escapes

    for label, payload in (
        ("ascii", ("${" * 2047 + "}") * 3),
        ("fw", ("${" * 2047 + "\uff5d") * 2),
    ):
        t0 = time.perf_counter()
        toks = tokenize_mv_escapes(payload)
        elapsed = time.perf_counter() - t0
        assert elapsed < 0.2, f"4096-slice degradation on {label}: {elapsed:.4f}s"
        assert all(t.kind != "ESCAPE_CORE" for t in toks)

    s_4096 = "\uff04\uff5b{x}" + ("a" * 4088) + "${foo}"
    assert any(t.kind == "ESCAPE_CORE" and t.raw == "${foo}" for t in tokenize_mv_escapes(s_4096))


# ── Task 3: Nested Template Backticks & Fullwidth / #RGBA Color Tags ─────────


def test_f_js_nested_backtick_interpolation_literals_comments_and_plugins_js() -> None:
    import time

    from lokarpg.engines.rm_json.inspector import _find_plugins_array_start
    from lokarpg.engines.rm_json.logic_scanner import (
        _strip_js_comments,
        extract_js_string_literals,
    )

    assert extract_js_string_literals('`outer ${`inner ${"`"}`} after`') == [
        "outer ",
        "inner ",
        "`",
        " after",
    ]
    assert (
        _strip_js_comments('var s = `a ${"`"} b`; var t = "ok"; // strip me')
        == 'var s = `a ${"`"} b`; var t = "ok"; '
    )
    js = 'const x = `a ${"`"} $plugins = [999]`; var $plugins = [1];'
    assert _find_plugins_array_start(js) == js.index("[1]")

    # Unclosed nested backtick interpolation must stay linear O(n).
    adv = "const s = " + ("`${" * 3000)
    t0 = time.perf_counter()
    extract_js_string_literals(adv)
    _strip_js_comments(adv)
    _find_plugins_array_start(adv)
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.25, f"Unclosed nested backtick took {elapsed:.4f}s"


def test_f_color_tags_fullwidth_hash_and_4digit_rgba_parity() -> None:
    from types import SimpleNamespace

    from lokarpg.core.layout import TextWidthMeasurer
    from lokarpg.core.models import LayoutConfig
    from lokarpg.core.preview_assets import build_preview_layout
    from lokarpg.core.shield import tokenize_mv_escapes
    from lokarpg.core.validator import validate_translation

    toks_fw = tokenize_mv_escapes("\\c[\uff03ff0000]Hi")
    assert [(t.kind, t.code_key) for t in toks_fw] == [
        ("ESCAPE_COLOR", "\\c[#ff0000]"),
        ("TEXT", ""),
    ]
    toks_rgba = tokenize_mv_escapes(r"\c[#f008]Hi")
    assert [(t.kind, t.code_key) for t in toks_rgba] == [
        ("ESCAPE_COLOR", "\\c[#f008]"),
        ("TEXT", ""),
    ]
    toks_oc = tokenize_mv_escapes(r"\oc[#f008]Hi")
    assert [(t.kind, t.code_key) for t in toks_oc] == [
        ("ESCAPE_YANFLY", "\\oc[#f008]"),
        ("TEXT", ""),
    ]
    for sample in ("\\HexColor<\uff0300ff00>Hi", "\\HexColor<\uff0300ff00\uff1eHi"):
        toks_hx = tokenize_mv_escapes(sample)
        assert toks_hx[0].kind == "ESCAPE_YANFLY"
        assert toks_hx[0].code_key == "\\hexcolor<#00ff00>"

    assert validate_translation(r"\c[#ff0000]Hello", "\\c[\uff03ff0000]Halo").valid is True
    assert (
        validate_translation(r"\HexColor<#00ff00>Hello", "\\HexColor<\uff0300ff00>Halo").valid
        is True
    )
    assert tokenize_mv_escapes(r"\c[#12]Hi")[0].kind == "TEXT"
    assert tokenize_mv_escapes(r"\c[#12345]Hi")[0].kind == "TEXT"

    profile = SimpleNamespace(
        engine="mz",
        font=SimpleNamespace(font_path=None),
        plugins=SimpleNamespace(custom_text_macros=()),
        database=SimpleNamespace(actor_names_by_id={}),
        currency_unit="G",
    )
    cfg = LayoutConfig()
    measurer = TextWidthMeasurer(profile, config=cfg, force_fallback=True)  # type: ignore[arg-type]
    for tag, expected_hex in (
        ("\\c[\uff03ff0000]", "#ff0000"),
        (r"\c[#f008]", "#f008"),
        ("\\HexColor<\uff0300ff00>", "#00ff00"),
    ):
        lay = build_preview_layout(f"{tag}Hi", cfg, measurer, has_face=False)
        assert lay["lines"][0]["tokens"][0]["color_hex"].lower() == expected_hex


# ── Task 4: Layout <WordWrap> Namebox & Standalone -> Inline Transition ──────


def test_f_layout_wordwrap_leading_namebox_preserved_and_switched() -> None:
    from pathlib import Path

    from lokarpg.core.layout import TextWidthMeasurer, paginate_dialogue_lines
    from lokarpg.core.models import (
        DatabaseTerms,
        FontInfo,
        LayoutConfig,
        PluginFlags,
        ProjectProfile,
    )

    profile = ProjectProfile(
        project_root=Path("."),
        app_root=Path("."),
        data_dir=Path("data"),
        game_title="Demo",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(),
    )
    measurer = TextWidthMeasurer(profile, config=LayoutConfig(), force_fallback=True)

    p1 = paginate_dialogue_lines(
        ["<WordWrap>\\n<Alice>" + (" word" * 60)],
        max_rows=4,
        measurer=measurer,
        max_width=400.0,
        word_wrap_mode=True,
    )
    assert len(p1) >= 2
    assert all(pg[0].startswith("<WordWrap>\\n<Alice>") for pg in p1), p1

    p2 = paginate_dialogue_lines(
        ["\\n<Alice>", "<WordWrap>\\n<Bob>" + (" word" * 60)],
        max_rows=4,
        measurer=measurer,
        max_width=400.0,
        word_wrap_mode=True,
    )
    assert len(p2) >= 2
    assert p2[0][0] == "\\n<Alice>"
    assert all(pg[0].startswith("<WordWrap>\\n<Bob>") for pg in p2[1:]), p2


def test_f_layout_standalone_to_inline_mid_page_no_single_line_fragment() -> None:
    from pathlib import Path

    from lokarpg.core.layout import TextWidthMeasurer, paginate_dialogue_lines
    from lokarpg.core.models import (
        DatabaseTerms,
        FontInfo,
        LayoutConfig,
        PluginFlags,
        ProjectProfile,
    )

    profile = ProjectProfile(
        project_root=Path("."),
        app_root=Path("."),
        data_dir=Path("data"),
        game_title="Demo",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(),
    )
    measurer = TextWidthMeasurer(profile, config=LayoutConfig(), force_fallback=True)

    lines = ["\\n<Alice>", "L1", "L2", "L3", "L4", "\\n<Bob>L5", "L6", "L7", "L8"]
    expected = (
        ("\\n<Alice>", "L1", "L2", "L3"),
        ("\\n<Alice>", "L4", "\\n<Bob>L5", "L6"),
        ("\\n<Bob>L7", "L8"),
    )
    for ww in (False, True):
        pages = paginate_dialogue_lines(
            lines,
            max_rows=4,
            measurer=measurer,
            max_width=500.0,
            word_wrap_mode=ww,
        )
        assert pages == expected, f"word_wrap_mode={ww}: {pages}"


# ── Task 5: Custom Rules YAML Explicit Tags & QA NFKC Script-Leak Parity ─────


def test_f_custom_rules_yaml_explicit_bool_timestamp_return_http_400() -> None:
    from fastapi.testclient import TestClient

    from lokarpg.core.custom_rules import (
        parse_custom_glossary_text,
        parse_custom_qa_rules_text,
    )
    from lokarpg.web.server import create_app

    for bad_glossary in ("Hero: !!bool ''", "Hero: !!bool 'maybe'"):
        with pytest.raises(ValueError):
            parse_custom_glossary_text(bad_glossary)

    bad_qa = "replacements:\n  - pattern: x\n    replacement: !!timestamp 'bad'"
    with pytest.raises(ValueError):
        parse_custom_qa_rules_text(bad_qa)

    client = TestClient(
        create_app(port=18470, session_token="tok-f5"),
        base_url="http://127.0.0.1:18470",
        raise_server_exceptions=False,
    )
    hdrs = {"X-Local-Token": "tok-f5", "Origin": "http://127.0.0.1:18470"}
    r1 = client.post(
        "/api/glossary/parse",
        json={"custom_glossary_yaml": "Hero: !!bool ''"},
        headers=hdrs,
    )
    assert r1.status_code == 400, r1.text

    r2 = client.post(
        "/api/custom-rules/validate",
        json={"kind": "qa_rules", "content": bad_qa},
        headers=hdrs,
    )
    assert r2.status_code == 400, r2.text


def test_f_qa_script_leak_halfwidth_speaker_and_actor_nfkc_match() -> None:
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
    )
    from lokarpg.core.qa import (
        _QAContext,
        build_script_leak_exempt_terms,
        check_unit_qa,
        run_qa,
    )

    prof = GameStyleProfile(
        genre_and_tone="JRPG",
        glossary={"\u30a2\u30ea\u30b9": GlossaryTerm(target="Alice", mode="translate")},
    )
    exempt = build_script_leak_exempt_terms({"Actors": ["\uff71\uff98\uff7d"]}, prof, "ja")
    assert exempt == ()

    u_hw = TextUnit(
        unit_id="u1",
        file_name="Map001.json",
        location="ev1:cmd0",
        bucket="DIALOGUE",
        source_text="\u3053\u3093\u306b\u3061\u306f",
        speaker="\uff71\uff98\uff7d",
    )
    ctx = _QAContext((), prof, source_lang="ja", script_leak_exempt_terms=exempt)
    assert [
        i.code
        for i in check_unit_qa(
            u_hw,
            "\u30a2\u30ea\u30b9 tertawa.",
            style_profile=prof,
            source_lang="ja",
            _qa_context=ctx,
            force_no_lingua=True,
        )
    ] == ["qa_script_leak"]
    assert [
        i.code
        for i in check_unit_qa(
            u_hw,
            "\u30a2\u30ea\u30b9 tertawa.",
            style_profile=prof,
            source_lang="ja",
            _qa_context=None,
            force_no_lingua=True,
        )
    ] == ["qa_script_leak"]

    pprof = ProjectProfile(
        project_root=Path("."),
        app_root=Path("."),
        data_dir=Path("data"),
        game_title="Demo",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(
            terms_by_table={"Actors": ("\uff71\uff98\uff7d",)},
            protected_terms=frozenset({"\uff71\uff98\uff7d"}),
        ),
    )
    parsed = ParsedProject(profile=pprof, logic_scan=LogicScanReport(), units=(u_hw,))
    rep = run_qa(
        parsed,
        {"u1": "\u30a2\u30ea\u30b9 tertawa."},
        style_profile=prof,
        source_lang="ja",
        force_no_lingua=True,
    )
    assert [i.code for i in rep.issues] == ["qa_script_leak"]

    # Non-glossary halfwidth speaker remains exempt from qa_script_leak.
    u_other = TextUnit(
        unit_id="u2",
        file_name="Map001.json",
        location="ev2:cmd0",
        bucket="DIALOGUE",
        source_text="\u3053\u3093\u306b\u3061\u306f",
        speaker="\uff8e\uff9e\uff8c\uff9e",
    )
    assert (
        check_unit_qa(
            u_other,
            "\u30dc\u30d6 tertawa.",
            style_profile=prof,
            source_lang="ja",
            _qa_context=ctx,
            force_no_lingua=True,
        )
        == []
    )


# ── Task 6: Mixed Clitic Chain One-Pass Idempotency ──────────────────────────


def test_f_clitic_mixed_chain_one_pass_idempotent_postedit_and_ai() -> None:
    from lokarpg.l10n.en_id.postedit import PostEditor
    from lokarpg.translators.ai_translator import _apply_ai_clitic_cleanups

    ed = PostEditor(default_register="santai")
    mixed_cases = (
        "rumah-ku-mu-ku",
        "rumah-ku-mu",
        "rumah-mu-ku-ku",
        "rumah-ku-nya-nya",
        "buku-ku-mu",
        "HP-ku-mu-ku",
        "NPC-ku-mu-nya",
        "NPC-mu-ku-ku",
        "Tuhan-Nya-Nya",
        "tanyanyanya",
        "di-HPnyanyanya",
        "HPku-ku",
    )
    for raw in mixed_cases:
        p1 = ed.postedit(raw, bucket="DIALOGUE")
        p2 = ed.postedit(p1, bucket="DIALOGUE")
        assert p2 == p1, f"PostEditor not 1-pass idempotent for {raw!r}: {p1!r} -> {p2!r}"

        a1 = _apply_ai_clitic_cleanups(raw, protected_values=(), has_deity_ctx=False)
        a2 = _apply_ai_clitic_cleanups(a1, protected_values=(), has_deity_ctx=False)
        assert a2 == a1, f"AI clitic not 1-pass idempotent for {raw!r}: {a1!r} -> {a2!r}"
        assert p1 == a1, f"PostEditor vs AI mismatch for {raw!r}: {p1!r} != {a1!r}"

    # Locked v0.4.9 localization invariants must stay intact.
    assert (
        ed.postedit("HP nya, HP ku, HP mu, HP-mu, di-HP", bucket="DIALOGUE")
        == "HP nya, HP ku, HP mu, HP mu, di HP"
    )
    assert (
        ed.postedit(
            "MP ku, TP mu, TP-mu, EP mu, SP nya, EXP nya, NPC nya, NPC-nya, KTP mu",
            bucket="DIALOGUE",
        )
        == "MPku, TPmu, TPmu, EPmu, SPnya, EXPnya, NPCnya, NPCnya, KTPmu"
    )
    assert (
        ed.postedit(
            "tanyanya Sanyanya bukuku Tuhan-Nya Bab II Bab IV Bab XX",
            bucket="DIALOGUE",
        )
        == "tanyanya Sanyanya bukuku Tuhan-Nya Bab II Bab IV Bab XX"
    )
    assert ed.postedit("Raja-ku", bucket="DIALOGUE", protected_terms=("Raja",)) == "Raja-ku"


# ── Task 7: _redact_local_paths Dotted/Numeric Dirs & file:// URI Variants ───


def test_f_redact_local_paths_dotted_ext_dir_numeric_dir_and_file_uri_variants() -> None:
    from lokarpg.web.job_manager import _redact_local_paths, _sanitize_and_localize_event_text

    assert _redact_local_paths(r"C:\Users\Alice.zip Games\Private\a.json") == "[path-lokal]/a.json"
    assert _redact_local_paths("/home/Alice.zip Games/Private/a.json") == "[path-lokal]/a.json"
    assert _redact_local_paths("/home/Alice Smith 2/Private/a.json") == "[path-lokal]/a.json"
    assert _redact_local_paths("/home/Alice 2025/01/a.json") == "[path-lokal]/a.json"
    assert (
        _sanitize_and_localize_event_text(
            "Error reading /home/alice/Map001.json on attempt 1/3 failed"
        )
        == "Error reading [path-lokal]/Map001.json on attempt 1/3 failed"
    )
    assert (
        _sanitize_and_localize_event_text("Error reading /home/alice/Map001.json and/or retry")
        == "Error reading [path-lokal]/Map001.json and/or retry"
    )
    assert _redact_local_paths("file://localhost/D:/Secret/a.json") == "[path-lokal]/a.json"
    assert (
        _redact_local_paths(r"file://localhost/C:\Users\Alice\Secret\a.json")
        == "[path-lokal]/a.json"
    )
    assert (
        _redact_local_paths(r"file:////fileserver\share\Alice\Secret\a.json")
        == "[path-lokal]/a.json"
    )
    assert (
        _redact_local_paths(r'{"err": "open file:///C:\\Users\\Alice\\Secret\\a.json\nretry 1/3"}')
        == r'{"err": "open [path-lokal]/a.json\nretry 1/3"}'
    )
    assert (
        _redact_local_paths(
            r'{"err": "open file:////fileserver\\share\\Alice\\Secret\\a.json\nretry 1/3"}'
        )
        == r'{"err": "open [path-lokal]/a.json\nretry 1/3"}'
    )


# ── Task 8: Web UI Draft Check, jobEpoch Guards, & artifactsDirty Reset ──────


def _run_web_node_probe(body_js: str) -> str:
    import subprocess
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[1]
    editor_path = repo_root / "src" / "lokarpg" / "web" / "static" / "editor.js"
    app_path = repo_root / "src" / "lokarpg" / "web" / "static" / "app.js"

    harness = (
        r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const editorSrc = fs.readFileSync(process.argv[1], "utf8");
const appSrc = fs.readFileSync(process.argv[2], "utf8");

function bootRealWebUi() {
  const elements = new Map();
  const docListeners = {};
  const dynamicMissing = new Set([
    "editor-textarea",
    "bc-sync-banner",
    "btn-bc-load-job",
    "btn-bc-dismiss-job",
    "bc-sync-banner-text",
  ]);
  function makeEl(id, tag = "div") {
    const classes = new Set();
    const listeners = {};
    const children = [];
    let _id = id || "";
    const el = {
      get id() { return _id; },
      set id(v) { _id = v; if (v) elements.set(v, el); },
      tagName: tag.toUpperCase(),
      className: "",
      value: "",
      textContent: "",
      checked: false,
      disabled: false,
      open: false,
      dataset: {},
      options: [],
      children,
      parentNode: { insertBefore: (n) => { if (n.id) elements.set(n.id, n); } },
      nextSibling: null,
      classList: {
        add: (...c) => c.forEach((x) => classes.add(x)),
        remove: (...c) => c.forEach((x) => classes.delete(x)),
        toggle: (c, f) => {
          const has = classes.has(c);
          const on = f === undefined ? !has : Boolean(f);
          if (on) classes.add(c);
          else classes.delete(c);
        },
        contains: (c) => classes.has(c),
      },
      addEventListener: (t, fn) => {
        (listeners[t] = listeners[t] || []).push(fn);
      },
      dispatchEvent: (ev) => {
        (listeners[ev.type] || []).forEach((fn) => fn(ev));
      },
      click: async () => {
        for (const fn of listeners.click || []) await fn({ preventDefault: () => {} });
      },
      appendChild: (c) => {
        c.parentNode = el;
        children.push(c);
        if (c.id) elements.set(c.id, c);
        return c;
      },
      append: (...cs) => cs.forEach((c) => el.appendChild(c)),
      insertBefore: (n) => {
        if (n.id) elements.set(n.id, n);
        return n;
      },
      replaceChildren: (...cs) => {
        children.length = 0;
        cs.forEach((c) => el.appendChild(c));
      },
      querySelector: (sel) => {
        if (sel === "textarea.editor-textarea") {
          return elements.get("__real_editor_ta__") || null;
        }
        return null;
      },
      querySelectorAll: () => [],
      setAttribute: () => {},
      removeAttribute: () => {},
      getAttribute: () => null,
      getBoundingClientRect: () => ({
        top: 0, left: 0, bottom: 0, right: 0, width: 100, height: 20,
      }),
      focus: () => {},
      closest: () => null,
      scrollIntoView: () => {},
      remove: () => {},
    };
    if (_id) elements.set(_id, el);
    return el;
  }

  function getOrCreate(id) {
    if (dynamicMissing.has(id) && !elements.has(id)) return null;
    if (!elements.has(id)) makeEl(id);
    return elements.get(id);
  }

  const realTa = makeEl("", "textarea");
  realTa.className = "editor-textarea";
  realTa.value = "saved";
  elements.set("__real_editor_ta__", realTa);

  let fetchImpl = async () => ({
    ok: true, status: 200, headers: new Map(), json: async () => ({}), blob: async () => ({}),
  });
  let sseAbortedCount = 0;
  const bcListeners = [];
  class MockBC {
    addEventListener(t, fn) { if (t === "message") bcListeners.push(fn); }
    postMessage() {}
  }
  class MockAbortController {
    constructor() { this.signal = { aborted: false }; }
    abort() { this.signal.aborted = true; sseAbortedCount += 1; }
  }
  const storage = new Map();
  const doc = {
    body: makeEl("body", "body"),
    getElementById: (id) => getOrCreate(id),
    querySelector: (sel) => (sel === "textarea.editor-textarea" ? realTa : null),
    querySelectorAll: () => [],
    createElement: (tag) => makeEl("", tag),
    addEventListener: (t, fn) => {
      (docListeners[t] = docListeners[t] || []).push(fn);
    },
  };
  const sandbox = {
    console,
    setTimeout: () => 1,
    clearTimeout: () => {},
    setInterval: () => 1,
    clearInterval: () => {},
    Promise, JSON, Math, Date, Array, Object, String, Number, Boolean, Set, Map, RegExp, Error,
    encodeURIComponent, decodeURIComponent,
    BroadcastChannel: MockBC,
    AbortController: MockAbortController,
    EventSource: undefined,
    localStorage: {
      getItem: (k) => storage.get(k) ?? null,
      setItem: (k, v) => storage.set(k, String(v)),
      removeItem: (k) => storage.delete(k),
    },
    sessionStorage: {
      getItem: (k) => storage.get(k) ?? null,
      setItem: (k, v) => storage.set(k, String(v)),
      removeItem: (k) => storage.delete(k),
    },
    document: doc,
    navigator: {},
    innerHeight: 900,
    URL: { createObjectURL: () => "blob:1", revokeObjectURL: () => {} },
    fetch: (url, opts) => fetchImpl(url, opts),
  };
  sandbox.window = sandbox;
  sandbox.self = sandbox;
  sandbox.location = { origin: "http://127.0.0.1:18470", reload: () => {} };
  sandbox.history = { replaceState: () => {} };
  sandbox.confirm = () => true;
  sandbox.alert = () => {};

  const instEditor = editorSrc.replace(
    "window.LokaEditor = {",
    "window.__editorTestHook = { editorState };\n    window.LokaEditor = {"
  );
  const instApp = appSrc.replace(
    "window.__LOKARPG_EDITOR_BRIDGE__ = {",
    "window.__testHook = { state, applyJobSnapshot, attachJob, " +
      "resyncActiveJobFromServer, startJob, renderScanSummary };\n" +
      "      window.__LOKARPG_EDITOR_BRIDGE__ = {"
  );
  vm.runInNewContext(instEditor, sandbox);
  vm.runInNewContext(instApp, sandbox);
  for (const fn of docListeners.DOMContentLoaded || []) fn();
  return {
    sandbox, elements, realTa, bcListeners,
    setFetch: (fn) => { fetchImpl = fn; },
    getSseAbortedCount: () => sseAbortedCount,
  };
}
async function flush() {
  for (let i = 0; i < 20; i++) await Promise.resolve();
}
(async () => {
"""
        + body_js
        + r"""
})().catch((err) => { console.error(err); process.exit(1); });
"""
    )
    node_bin = require_node()
    proc = subprocess.run(
        [node_bin, "-e", harness, str(editor_path), str(app_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return proc.stdout


@pytest.mark.node
def test_f_web_bc_load_job_post_await_dirty_recheck_with_real_editor_js() -> None:
    out = _run_web_node_probe(
        r"""
  const h = bootRealWebUi();
  await flush();
  const { state } = h.sandbox.__testHook;
  const { editorState } = h.sandbox.__editorTestHook;
  state.jobId = "job-1";
  state.scanId = "scan-1";
  editorState.isOpen = true;
  editorState.jobId = "job-1";
  editorState.units = [{ unit_id: "u1", translated_text: "saved", machine_text: "saved" }];
  editorState.activeUnitId = "u1";
  h.realTa.value = "draft v1";

  let resolveJobFetch = null;
  h.setFetch(async (url) => {
    if (url === "/api/jobs/job-2") {
      return new Promise((res) => {
        resolveJobFetch = () => res({
          ok: true,
          status: 200,
          headers: new Map(),
          json: async () => ({
            job_id: "job-2",
            scan_id: "scan-1",
            status: "completed",
            total_units: 1,
            completed_units: 1,
          }),
        });
      });
    }
    if (url === "/api/scans/scan-1") {
      return {
        ok: true,
        status: 200,
        headers: new Map(),
        json: async () => ({ scan_id: "scan-1", engine: "mv" }),
      };
    }
    return { ok: true, status: 200, headers: new Map(), json: async () => ({}) };
  });

  for (const fn of h.bcListeners) await fn({ data: { type: "job", jobId: "job-2" } });
  const loadBtn = h.elements.get("btn-bc-load-job");
  const modal = h.sandbox.document.getElementById("app-confirm-modal");
  const modalOk = h.sandbox.document.getElementById("btn-app-confirm-ok");
  const modalCancel = h.sandbox.document.getElementById("btn-app-confirm-cancel");
  let confirmCalls = 0;
  const origRemove = modal.classList.remove;
  modal.classList.remove = function (...args) {
    origRemove.apply(this, args);
    if (args.includes("hidden")) {
      confirmCalls += 1;
      if (confirmCalls === 1) Promise.resolve().then(() => modalOk.click());
      else if (confirmCalls === 2) Promise.resolve().then(() => modalCancel.click());
    }
  };

  const clickP = loadBtn.click();
  await flush();
  h.realTa.value = "draft v2 typed during fetch!";
  assert.ok(resolveJobFetch, "GET /api/jobs/job-2 should be pending");
  resolveJobFetch();
  await clickP;

  assert.strictEqual(confirmCalls, 2, "Post-await dirty edit must trigger second confirm modal");
  assert.strictEqual(state.jobId, "job-1", "Cancelling second modal must keep job-1 active");
  console.log("WEB_P1_4_OK");
"""
    )
    assert "WEB_P1_4_OK" in out


@pytest.mark.node
def test_f_web_resync_409_and_attach_job_respect_job_epoch() -> None:
    out = _run_web_node_probe(
        r"""
  // Part A: resyncActiveJobFromServer (HTTP 409) vs #btn-retry-quarantined
  {
    const h = bootRealWebUi();
    await flush();
    const { state, resyncActiveJobFromServer } = h.sandbox.__testHook;
    state.jobId = "job-c";
    state.jobStatus = "completed";
    state.lastJobSnap = {
      job_id: "job-c",
      status: "completed",
      total_units: 10,
      completed_units: 10,
      event_seq: 5,
    };
    let resolveJobsList = null;
    h.setFetch(async (url) => {
      if (url === "/api/jobs") {
        return new Promise((res) => {
          resolveJobsList = () => res({
            ok: true,
            status: 200,
            headers: new Map(),
            json: async () => ([{
              job_id: "job-c",
              status: "completed",
              total_units: 10,
              completed_units: 10,
              event_seq: 5,
            }]),
          });
        });
      }
      if (url === "/api/jobs/job-c/resume") {
        return {
          ok: true,
          status: 200,
          headers: new Map(),
          json: async () => ({
            job_id: "job-c",
            status: "running",
            total_units: 10,
            completed_units: 8,
            event_seq: 6,
          }),
        };
      }
      if (url.includes("/events")) return new Promise(() => {});
      return { ok: true, status: 200, headers: new Map(), json: async () => ({}) };
    });

    const resyncP = resyncActiveJobFromServer();
    await flush();
    const sseBefore = h.getSseAbortedCount();
    await h.elements.get("btn-retry-quarantined").click();
    assert.strictEqual(state.jobStatus, "running");
    assert.ok(state.sseController, "SSE must be active after resume");
    resolveJobsList();
    await resyncP;
    assert.strictEqual(
      state.jobStatus, "running", "Stale 409 resync must NOT revert running to completed"
    );
    assert.strictEqual(
      h.getSseAbortedCount() - sseBefore, 0, "Stale 409 resync must NOT abort active SSE"
    );
    assert.ok(state.sseController, "SSE controller must remain active");
  }

  // Part B: in-flight attachJob("job-old") vs startJob() incrementing jobEpoch
  {
    const h = bootRealWebUi();
    await flush();
    const { state, attachJob, startJob } = h.sandbox.__testHook;
    state.scanId = "scan-1";
    let resolveAttach = null;
    h.setFetch(async (url) => {
      if (url === "/api/jobs/job-old") {
        return new Promise((res) => {
          resolveAttach = () => res({
            ok: true,
            status: 200,
            headers: new Map(),
            json: async () => ({
              job_id: "job-old",
              scan_id: "scan-1",
              status: "completed",
              total_units: 5,
              completed_units: 5,
            }),
          });
        });
      }
      if (url === "/api/jobs") {
        return {
          ok: true,
          status: 200,
          headers: new Map(),
          json: async () => ({
            job_id: "job-new",
            scan_id: "scan-1",
            status: "running",
            total_units: 5,
            completed_units: 0,
          }),
        };
      }
      if (url.includes("/events")) return new Promise(() => {});
      return { ok: true, status: 200, headers: new Map(), json: async () => ({}) };
    });

    const attachP = attachJob("job-old");
    await flush();
    await startJob("free");
    assert.strictEqual(state.jobId, "job-new");
    resolveAttach();
    await attachP;
    assert.strictEqual(
      state.jobId, "job-new", "Stale attachJob must NOT overwrite newly started job-new"
    );
    assert.strictEqual(state.jobStatus, "running");
  }
  console.log("WEB_EPOCH_OK");
"""
    )
    assert "WEB_EPOCH_OK" in out


@pytest.mark.node
def test_f_web_start_job_and_render_scan_summary_clear_artifacts_dirty() -> None:
    out = _run_web_node_probe(
        r"""
  const h = bootRealWebUi();
  await flush();
  const { state, startJob, renderScanSummary } = h.sandbox.__testHook;
  const { editorState } = h.sandbox.__editorTestHook;

  state.scanId = "scan-1";
  state.jobId = "job-1";
  editorState.jobId = "job-1";
  editorState.artifactsDirty = true;
  const calledUrls = [];
  h.setFetch(async (url, opts) => {
    calledUrls.push(`${(opts && opts.method) || "GET"} ${url}`);
    if (url === "/api/jobs") {
      return {
        ok: true,
        status: 200,
        headers: new Map(),
        json: async () => ({
          job_id: "job-2",
          scan_id: "scan-1",
          status: "completed",
          total_units: 1,
          completed_units: 1,
        }),
      };
    }
    return {
      ok: true,
      status: 200,
      headers: new Map(),
      json: async () => ({}),
      blob: async () => ({}),
    };
  });

  await startJob("free");
  assert.strictEqual(
    h.sandbox.window.LokaEditor.hasDirtyArtifacts(),
    false,
    "startJob must clear artifactsDirty"
  );
  await h.sandbox.window.__LOKARPG_EDITOR_BRIDGE__.triggerPatchDownload();
  assert.ok(
    !calledUrls.some((u) => u.includes("/rebuild")),
    `Unexpected rebuild on new job: ${JSON.stringify(calledUrls)}`
  );

  editorState.artifactsDirty = true;
  renderScanSummary({ scan_id: "scan-2", engine: "mv" });
  assert.strictEqual(
    h.sandbox.window.LokaEditor.hasDirtyArtifacts(),
    false,
    "renderScanSummary must clear artifactsDirty"
  );
  console.log("WEB_ARTIFACTS_CLEAN_OK");
"""
    )
    assert "WEB_ARTIFACTS_CLEAN_OK" in out
