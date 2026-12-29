"""Gelombang 6E-1 TDD remediation tests (v0.4.9 audit)."""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

# ── Tahap 1: Packaging PowerShell (P1-1 AG) ──────────────────────────────────


def test_e1_portable_zip_ps1_captures_version_without_select_first_pipe() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    ps1_path = repo_root / "packaging" / "windows" / "build_portable_zip.ps1"
    ps1 = ps1_path.read_text(encoding="utf-8")

    # Must NOT pipe --version directly into Select-Object -First 1 (triggers $LASTEXITCODE = -1).
    assert re.search(r"lokarpg\.cli\s+--version\s*\|\s*Select-Object", ps1) is None

    # Must capture output into an array variable first, validate $LASTEXITCODE, then take line 0.
    m_cap = re.search(
        r"\$(\w+)\s*=\s*@\(\s*&\s*\$portablePyExe\s+-B\s+-m\s+lokarpg\.cli\s+--version\s*\)",
        ps1,
    )
    assert m_cap is not None, (
        "Expected array capture @(& $portablePyExe -B -m lokarpg.cli --version)"
    )
    var_name = m_cap.group(1)
    after_cap = ps1[m_cap.end() :]
    m_exit = re.search(r"if\s*\(\s*\$LASTEXITCODE\s+-ne\s+0\s*\)", after_cap)
    assert m_exit is not None, "Expected $LASTEXITCODE check immediately after version capture"
    m_first = re.search(rf"\${re.escape(var_name)}\[0\]", after_cap[m_exit.end() :])
    assert m_first is not None, (
        f"Expected first-line indexing ${var_name}[0] after $LASTEXITCODE check"
    )

    if os.name == "nt":
        py_escaped = sys.executable.replace("'", "''")
        ps_cmd = (
            "$ErrorActionPreference = 'Stop'; "
            "$PSNativeCommandUseErrorActionPreference = $true; "
            f"$lines = @(& '{py_escaped}' -B -m lokarpg.cli --version); "
            "if ($LASTEXITCODE -ne 0) { exit 42 }; "
            "$first = if ($lines.Count -gt 0) { $lines[0].ToString().Trim() } else { '' }; "
            "if (-not $first) { exit 43 }; "
            "Write-Output ('OK:' + $first)"
        )
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "OK:" in proc.stdout


# ── Tahap 2: AsyncCacheWriter (P1-2 Codex + P2-1 & P2-2 AG) ──────────────────


def test_e1_async_cache_writer_in_flight_wait_timeout_aborts_drain_no_reversed_commit(
    tmp_path: Path,
) -> None:
    from lokarpg.core import cache as cache_mod
    from lokarpg.core.cache import AsyncCacheWriter, TranslationCache

    with TranslationCache(tmp_path / "timeout_order.db") as cache:
        cache.create_job(
            "j-order", tmp_path, "ai", "openai", "gpt-4o-mini", {}, status="queued", total_units=1
        )
        entered = threading.Event()
        release = threading.Event()
        finished = threading.Event()
        orig_exec = cache_mod._execute_write_batch
        exec_order: list[str] = []

        def _slow_first(cache_obj: TranslationCache, batch: list[object]) -> list[object]:
            first_op = batch[0][0]  # type: ignore[index]
            first_payload = batch[0][1]  # type: ignore[index]
            if first_op == "update_job_status" and first_payload == ("j-order", "running"):
                entered.set()
                release.wait(timeout=6.0)
                try:
                    res = orig_exec(cache_obj, batch)
                    exec_order.append("running")
                    return res
                finally:
                    finished.set()
            res = orig_exec(cache_obj, batch)
            if first_op == "update_job_status":
                exec_order.append(str(first_payload[1]))  # type: ignore[index]
            return res

        async def _run() -> None:
            writer = AsyncCacheWriter(cache, max_batch_size=1, close_timeout=0.05)
            await writer.__aenter__()
            loop = asyncio.get_running_loop()
            fut1: asyncio.Future[object] = loop.create_future()
            fut2: asyncio.Future[object] = loop.create_future()
            with patch.object(cache_mod, "_execute_write_batch", side_effect=_slow_first):
                t0 = asyncio.create_task(writer.update_job_status("j-order", "running"))
                assert await asyncio.to_thread(entered.wait, 3.0)
                writer._queue.put_nowait(
                    ("update_job_status", ("j-order", "verifying"), False, fut1)
                )
                writer._queue.put_nowait(
                    ("update_job_status", ("j-order", "completed"), False, fut2)
                )

                close_task = asyncio.create_task(writer.close(timeout=0.05))
                await asyncio.sleep(0.01)
                close_task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await close_task

                # In-flight thread 0 had not finished; queued [1, 2] must NOT drain ahead of 0.
                assert exec_order == []
                assert fut1.done() and isinstance(fut1.exception(), TimeoutError)
                assert fut2.done() and isinstance(fut2.exception(), TimeoutError)

                release.set()
                assert await asyncio.to_thread(finished.wait, 3.0)
                await asyncio.gather(t0, return_exceptions=True)

        asyncio.run(_run())
        # Commit order must never be reversed [1, 2, 0] overwriting newer status.
        assert exec_order == ["running"]


def test_e1_async_cache_writer_drain_pending_async_cancel_waits_for_thread_before_closed(
    tmp_path: Path,
) -> None:
    from lokarpg.core import cache as cache_mod
    from lokarpg.core.cache import AsyncCacheWriter, TranslationCache

    with TranslationCache(tmp_path / "drain_cancel.db") as cache:
        cache.create_job(
            "j-drain", tmp_path, "ai", "openai", "gpt-4o-mini", {}, status="queued", total_units=1
        )
        entered = threading.Event()
        release = threading.Event()
        finished = threading.Event()
        orig_exec = cache_mod._execute_write_batch

        def _slow_drain(cache_obj: TranslationCache, batch: list[object]) -> list[object]:
            entered.set()
            release.wait(timeout=3.0)
            try:
                return orig_exec(cache_obj, batch)
            finally:
                finished.set()

        async def _run() -> None:
            writer = AsyncCacheWriter(cache, close_timeout=2.0)
            writer._queue.put_nowait(("update_job_status", ("j-drain", "completed"), False, None))
            with patch.object(cache_mod, "_execute_write_batch", side_effect=_slow_drain):
                close1 = asyncio.create_task(writer.close())
                assert await asyncio.to_thread(entered.wait, 3.0)
                close2 = asyncio.create_task(writer.close())
                await asyncio.sleep(0)
                assert not close2.done()
                threading.Timer(0.15, release.set).start()
                close1.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await close1
                # Thread MUST have finished before close1 exited and marked _close_state="closed".
                assert finished.is_set(), (
                    "close() exited and set closed while _drain_pending_async thread still ran"
                )
                assert writer._close_state == "closed"
                await close2

        asyncio.run(_run())
        job = cache.get_job("j-drain")
        assert job is not None and job.status == "completed"


def test_e1_async_cache_writer_unstarted_active_batch_drains_fifo_on_double_cancel(
    tmp_path: Path,
) -> None:
    from lokarpg.core import cache as cache_mod
    from lokarpg.core.cache import AsyncCacheWriter, TranslationCache

    with TranslationCache(tmp_path / "active_fifo.db") as cache:
        cache.create_job(
            "j-af", tmp_path, "ai", "openai", "gpt-4o-mini", {}, status="queued", total_units=1
        )
        orig_exec = cache_mod._execute_write_batch
        exec_order: list[str] = []

        def _recording_exec(cache_obj: TranslationCache, batch: list[object]) -> list[object]:
            for op, payload, _, _ in batch:  # type: ignore[misc]
                if op == "update_job_status":
                    exec_order.append(str(payload[1]))  # type: ignore[index]
            return orig_exec(cache_obj, batch)

        async def _run() -> None:
            writer = AsyncCacheWriter(cache, max_batch_size=1, close_timeout=1.0)
            loop = asyncio.get_running_loop()
            stall = asyncio.Event()

            async def _stalled_task() -> None:
                await stall.wait()

            writer._task = asyncio.create_task(_stalled_task())
            await asyncio.sleep(0)
            # Simulate an active_batch already popped by _writer_loop whose thread never started.
            fut0: asyncio.Future[object] = loop.create_future()
            writer._active_batch = [("update_job_status", ("j-af", "s0"), False, fut0)]
            writer._queue.put_nowait(("update_job_status", ("j-af", "s1"), False, None))
            writer._queue.put_nowait(("update_job_status", ("j-af", "s2"), False, None))

            with patch.object(cache_mod, "_execute_write_batch", side_effect=_recording_exec):
                close_task = asyncio.create_task(writer.close())
                await asyncio.sleep(0)
                assert writer._close_state == "closing"
                close_task.cancel()
                # Trigger a second cancel during cancellation cleanup as well.
                loop.call_soon(close_task.cancel)
                with pytest.raises(asyncio.CancelledError):
                    await close_task
                assert writer._close_state == "closed"

        asyncio.run(_run())
        assert exec_order == ["s0", "s1", "s2"]
        job = cache.get_job("j-af")
        assert job is not None and job.status == "s2"


def test_e1_async_cache_writer_close_inside_pre_cancelled_task_uses_entry_cancelling(
    tmp_path: Path,
) -> None:
    from lokarpg.core.cache import AsyncCacheWriter, TranslationCache

    with TranslationCache(tmp_path / "entry_cancel.db") as cache:

        async def _outer() -> str:
            writer = AsyncCacheWriter(cache)
            await writer.__aenter__()
            assert writer._task is not None
            cur = asyncio.current_task()
            assert cur is not None
            cur.cancel()
            try:
                await asyncio.sleep(0)
            except asyncio.CancelledError:
                # Deliberately do NOT uncancel() so cur.cancelling() == 1 on entry to close().
                assert cur.cancelling() == 1
                writer._task.cancel()
                await writer.close()
                return "closed_cleanly"
            raise AssertionError("Expected initial cancellation")

        assert asyncio.run(_outer()) == "closed_cleanly"


# ── Tahap 3: Atomic IO (P2-3 AG) ─────────────────────────────────────────────


def _make_minimal_mv_game(root: Path) -> Path:
    import json

    game_dir = root / "mv_game"
    data_dir = game_dir / "data"
    js_dir = game_dir / "js"
    data_dir.mkdir(parents=True, exist_ok=True)
    js_dir.mkdir(parents=True, exist_ok=True)
    (game_dir / "Game.rpgproject").write_text("RPGMV 1.6.2", encoding="utf-8")
    (data_dir / "System.json").write_text(
        json.dumps(
            {
                "gameTitle": "Demo",
                "currencyUnit": "G",
                "terms": {
                    "basic": ["Level"],
                    "commands": ["Fight"],
                    "params": ["HP"],
                    "messages": {},
                },
            }
        ),
        encoding="utf-8",
    )
    (data_dir / "MapInfos.json").write_text(
        json.dumps([None, {"id": 1, "name": "Map001"}]),
        encoding="utf-8",
    )
    (data_dir / "Map001.json").write_text(
        json.dumps(
            {
                "displayName": "Town",
                "events": [
                    None,
                    {
                        "id": 1,
                        "name": "EV001",
                        "pages": [
                            {
                                "list": [
                                    {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                                    {"code": 401, "indent": 0, "parameters": ["Hello world!"]},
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
    (js_dir / "plugins.js").write_text("var $plugins = [];\n", encoding="utf-8")
    return game_dir


def test_e1_atomic_write_builder_and_cli_close_fd_and_preserve_error(tmp_path: Path) -> None:
    import tempfile

    from lokarpg import cli as cli_mod
    from lokarpg.core import builder as builder_mod
    from lokarpg.engines.rm_json.inspector import inspect_project
    from lokarpg.engines.rm_json.parser import extract_project

    game_dir = _make_minimal_mv_game(tmp_path)
    profile = inspect_project(game_dir, source_lang="en")
    parsed = extract_project(profile, source_lang="en")

    def _run_fdopen_fail(label: str, out_dir: Path, fn: object) -> None:
        out_dir.mkdir(parents=True, exist_ok=True)
        opened_fds: list[int] = []
        closed_fds: list[int] = []
        real_mkstemp = tempfile.mkstemp
        real_close = os.close

        def _spy_mkstemp(*args: object, **kwargs: object) -> tuple[int, str]:
            fd, name = real_mkstemp(*args, **kwargs)  # type: ignore[arg-type]
            opened_fds.append(fd)
            return fd, name

        def _spy_close(fd: int) -> None:
            closed_fds.append(fd)
            real_close(fd)

        try:
            with (
                patch.object(tempfile, "mkstemp", side_effect=_spy_mkstemp),
                patch.object(os, "close", side_effect=_spy_close),
                patch.object(os, "fdopen", side_effect=RuntimeError(f"fdopen boom {label}")),
                pytest.raises(RuntimeError, match=f"fdopen boom {label}"),
            ):
                fn()  # type: ignore[operator]
        finally:
            # Clean up any leaked FDs so pytest temp cleanup on Windows does not fail.
            for fd in opened_fds:
                if fd not in closed_fds:
                    try:
                        real_close(fd)
                    except OSError:
                        pass

        assert opened_fds, f"{label}: expected mkstemp to be called"
        for fd in opened_fds:
            assert fd in closed_fds, f"{label}: leaked fd {fd} when os.fdopen failed"
        assert list(out_dir.glob("*.tmp")) == [], f"{label}: orphan .tmp left behind"

    def _run_replace_fail_with_unlink_winerr32(label: str, out_dir: Path, fn: object) -> None:
        out_dir.mkdir(parents=True, exist_ok=True)
        with (
            patch.object(
                builder_mod, "_replace_with_retry", side_effect=OSError(f"replace boom {label}")
            ),
            patch.object(Path, "unlink", side_effect=PermissionError("WinError 32 AV lock")),
            pytest.raises(OSError, match=f"replace boom {label}"),
        ):
            fn()  # type: ignore[operator]

    def _make_export_args(
        *,
        export_glossary_template: str | None = None,
        report: str | None = None,
    ) -> object:
        argv = ["export", str(game_dir), "--source", "en", "--quiet", "--no-color", "--no-progress"]
        if export_glossary_template is not None:
            argv.extend(["--export-glossary-template", export_glossary_template])
        if report is not None:
            argv.extend(["--report", report])
        return cli_mod.build_parser().parse_args(argv)

    # 1. builder._atomic_write_text
    d_text = tmp_path / "out_text"
    _run_fdopen_fail(
        "atomic_text", d_text, lambda: builder_mod._atomic_write_text(d_text / "a.json", "{}")
    )
    _run_replace_fail_with_unlink_winerr32(
        "atomic_text", d_text, lambda: builder_mod._atomic_write_text(d_text / "b.json", "{}")
    )

    # 2. builder.export_review_xlsx
    d_xlsx = tmp_path / "out_xlsx"
    _run_fdopen_fail(
        "xlsx",
        d_xlsx,
        lambda: builder_mod.export_review_xlsx(parsed, {}, d_xlsx / "review.xlsx"),
    )
    _run_replace_fail_with_unlink_winerr32(
        "xlsx",
        d_xlsx,
        lambda: builder_mod.export_review_xlsx(parsed, {}, d_xlsx / "review2.xlsx"),
    )

    # 3. cli.py glossary template atomic write
    d_tpl = tmp_path / "out_tpl"
    _run_fdopen_fail(
        "cli_tpl",
        d_tpl,
        lambda: cli_mod._cmd_export(
            _make_export_args(export_glossary_template=str(d_tpl / "glossary.yaml"))  # type: ignore[arg-type]
        ),
    )
    _run_replace_fail_with_unlink_winerr32(
        "cli_tpl",
        d_tpl,
        lambda: cli_mod._cmd_export(
            _make_export_args(export_glossary_template=str(d_tpl / "glossary2.yaml"))  # type: ignore[arg-type]
        ),
    )

    # 4. cli.py JSON coverage report atomic write
    d_rep = tmp_path / "out_rep"
    _run_fdopen_fail(
        "cli_rep",
        d_rep,
        lambda: cli_mod._cmd_export(
            _make_export_args(report=str(d_rep / "report.json"))  # type: ignore[arg-type]
        ),
    )
    _run_replace_fail_with_unlink_winerr32(
        "cli_rep",
        d_rep,
        lambda: cli_mod._cmd_export(
            _make_export_args(report=str(d_rep / "report2.json"))  # type: ignore[arg-type]
        ),
    )


# ── Tahap 4A: Disambiguasi / vs regex & postfix ++/-- (P1-1 Codex + P1-3 AG) ─


def test_e1_regex_vs_division_after_slash_and_postfix_inc_dec() -> None:
    from lokarpg.core.shield import _ChoiceDirectiveScanner, tokenize_mv_escapes
    from lokarpg.core.validator import validate_translation
    from lokarpg.engines.rm_json.parser import parse_mpp_choice_affixes

    # Mandatory Codex P1-1 reproduction: division '/' immediately followed by regex '/[)]/'.
    s = "if(s[1] && x / /[)]/.test(name)) Take"
    assert parse_mpp_choice_affixes(s) == (
        "if(s[1] && x / /[)]/.test(name))",
        " Take",
        "",
        True,
    )
    assert validate_translation(s, s.replace("name", "nama"), bucket="CHOICE").valid is False
    assert _ChoiceDirectiveScanner(s).match_at(0) == ("if(s[1] && x / /[)]/.test(name))", 32)

    # Postfix ++ / -- before division '/' in choice directives.
    s_inc = "if((x++ / 2) > 0 && y / 2 > 0)Go"
    assert parse_mpp_choice_affixes(s_inc) == ("if((x++ / 2) > 0 && y / 2 > 0)", "Go", "", True)
    s_dec = "if((x-- / 2) > 0 && y / 2 > 0)Go"
    assert parse_mpp_choice_affixes(s_dec) == ("if((x-- / 2) > 0 && y / 2 > 0)", "Go", "", True)

    # Postfix ++ / -- before division '/' in ${...} JS template expressions.
    for expr_str, first_tok in (
        ("${x++ / 2} and ${y / 2}", "${x++ / 2}"),
        ("${x-- / 2} and ${y / 2}", "${x-- / 2}"),
    ):
        toks = tokenize_mv_escapes(expr_str)
        cores = [t.raw for t in toks if t.kind == "ESCAPE_CORE"]
        assert cores == [first_tok, "${y / 2}"], f"Unexpected tokens for {expr_str!r}: {toks}"

    # Review Focus #2: regex without flags followed by division, and triple-plus / spaced unary +.
    s_re_div = "if(/a/ / 2 > 0 && y / 2 > 0)Go"
    assert parse_mpp_choice_affixes(s_re_div) == ("if(/a/ / 2 > 0 && y / 2 > 0)", "Go", "", True)

    s_triple = "if(s[1] && x+++/[)]/.test(name)) Take"
    assert parse_mpp_choice_affixes(s_triple) == (
        "if(s[1] && x+++/[)]/.test(name))",
        " Take",
        "",
        True,
    )

    s_spaced_plus = "if(s[1] && x + +/[)]/.test(name)) Take"
    assert parse_mpp_choice_affixes(s_spaced_plus) == (
        "if(s[1] && x + +/[)]/.test(name))",
        " Take",
        "",
        True,
    )


# ── Tahap 4B: dead_opens, norm_slice 4096, dead_state/quote, template skip ───


def test_e1_js_template_anywidth_dead_opens_no_poison_and_norm_slice_4096() -> None:
    from lokarpg.core.shield import tokenize_mv_escapes

    # Mixed `${a${b｝`: ASCII attempt must not poison inner `${b｝` in dead_opens.
    toks_mixed = tokenize_mv_escapes("${a${b\uff5d")
    assert any(
        t.kind == "ESCAPE_CORE" and t.raw == "${b\uff5d" and t.code_key == "${b}"
        for t in toks_mixed
    ), f"Expected inner ${{b\\uff5d}} to match, got {toks_mixed}"

    # 4096-char norm_slice truncation must not poison trailing `${foo}` beyond slice limit.
    s_4096 = "\uff04\uff5b{x}" + ("a" * 4088) + "${foo}"
    toks_4096 = tokenize_mv_escapes(s_4096)
    assert any(t.kind == "ESCAPE_CORE" and t.raw == "${foo}" for t in toks_4096), (
        f"Expected trailing ${{foo}} to match, got {toks_4096}"
    )


def test_e1_choice_scanner_dead_block_comment_and_quote_only_block_from_fail_pos() -> None:
    from lokarpg.core.shield import _ChoiceDirectiveScanner

    # Later unclosed /* must not poison earlier closed /* ) */ inside a quoted string.
    s_bc = "if('if(s[1] /* ) */ && s[2])' && /* unclosed"
    sc_bc = _ChoiceDirectiveScanner(s_bc)
    assert sc_bc.match_at(0) is None
    assert sc_bc.match_at(4) == ("if(s[1] /* ) */ && s[2])", 28)

    # Later unclosed " must not poison earlier closed "a)" inside a single-quoted string.
    s_q = 'if(\'if(s[1] && "a)" === x)\' && "unclosed'
    sc_q = _ChoiceDirectiveScanner(s_q)
    assert sc_q.match_at(0) is None
    assert sc_q.match_at(4) == ('if(s[1] && "a)" === x)', 26)


def test_e1_choice_scanner_unclosed_outer_backtick_does_not_poison_nested_template_backtick() -> (
    None
):
    from lokarpg.core.shield import _ChoiceDirectiveScanner

    s_bt = "if(`a ${if(`b)` && s[1])}"
    sc = _ChoiceDirectiveScanner(s_bt)
    assert sc.match_at(0) is None
    assert sc.match_at(8) == ("if(`b)` && s[1])", 24)


def test_e1_skip_js_quote_closed_skips_comments_and_regex_inside_template_expr() -> None:
    from lokarpg.core.shield import _ChoiceDirectiveScanner

    for s in (
        "if(`${/* } ` ) */ a}` && s[1])",
        "if(`${/}`)/.test(x)}` && s[1])",
        "if(`${a // } ` )\n}` && s[1])",
    ):
        assert _ChoiceDirectiveScanner(s).match_at(0) == (s, len(s)), f"Failed on {s!r}"


# ── Tahap 4C: Eliminasi 3 jalur O(n²) tersisa (P2-1 Codex + P2-8 AG) ─────────


def test_e1_linear_js_template_complex_unclosed() -> None:
    from lokarpg.core.shield import tokenize_mv_escapes

    for label, payload in (
        ("quote", "${" * 2000 + "'}"),
        ("regex", "${" * 2000 + "/[}"),
        ("block_comment", "${" * 2000 + "/*}"),
        ("line_comment", "${" * 2000 + "//}"),
    ):
        t0 = time.perf_counter()
        toks = tokenize_mv_escapes(payload)
        elapsed = time.perf_counter() - t0
        assert elapsed < 0.5, f"{label} took {elapsed:.3f}s (expected linear <0.5s)"
        assert all(t.kind != "ESCAPE_CORE" for t in toks)


def test_e1_linear_choice_directive_unclosed_regex() -> None:
    from lokarpg.core.shield import _ChoiceDirectiveScanner, tokenize_mv_escapes
    from lokarpg.engines.rm_json.parser import parse_mpp_choice_affixes

    for label, fn in (
        ("if_unclosed_rx_4k", lambda: tokenize_mv_escapes("if(" + "/[" * 4000 + ")")),
        ("if_unclosed_rx_rb_4k", lambda: tokenize_mv_escapes("if(" + "/[" * 4000 + "])")),
        ("affixes_unclosed_rx_4k", lambda: parse_mpp_choice_affixes("if(" + "/[" * 4000 + ")")),
        ("if_rx_10k", lambda: tokenize_mv_escapes("if(/[" * 10000)),
    ):
        t0 = time.perf_counter()
        fn()
        elapsed = time.perf_counter() - t0
        assert elapsed < 0.5, f"{label} took {elapsed:.3f}s (expected linear <0.5s)"

    # Ensure unclosed /[ later on line does not poison valid regex earlier in quoted string.
    s_non_poison = "if('if(/[a])/.test(x) && s[1])' && /[unclosed"
    sc = _ChoiceDirectiveScanner(s_non_poison)
    assert sc.match_at(0) is None
    assert sc.match_at(4) == ("if(/[a])/.test(x) && s[1])", 30)

    # Unclosed /[ followed later by valid /a/ must still allow /a/ to close.
    s_later_valid = "if(/[ && /a)/.test(x) && s[1])"
    assert _ChoiceDirectiveScanner(s_later_valid).match_at(0) == (s_later_valid, len(s_later_valid))


def test_e1_linear_js_string_literals_and_plugins_array_start() -> None:
    from lokarpg.engines.rm_json.inspector import _find_plugins_array_start
    from lokarpg.engines.rm_json.logic_scanner import _strip_js_comments, extract_js_string_literals

    for label, fn in (
        ("extract_literals_4k", lambda: extract_js_string_literals(")/" * 4000)),
        ("extract_tpl_literals_4k", lambda: extract_js_string_literals("`${" + ")/" * 4000)),
        ("strip_comments_4k", lambda: _strip_js_comments(")/" * 4000)),
        ("plugins_array_4k", lambda: _find_plugins_array_start(")/" * 4000)),
    ):
        t0 = time.perf_counter()
        fn()
        elapsed = time.perf_counter() - t0
        assert elapsed < 0.5, f"{label} took {elapsed:.3f}s (expected linear <0.5s)"

    # Functional accuracy after forward-tracking cond parens.
    js_plugins = "if (x) /[/]/.test(s); var $plugins = [1];"
    assert _find_plugins_array_start(js_plugins) == js_plugins.index("[1]")
    assert extract_js_string_literals('if (x) /"/; var s = "ok";') == ["ok"]


# ── Tahap 4D: \uff03->#, _HEXCOLOR_ANGLE_RE, close_cache << vs <, ruby \+\uff52


def _make_preview_measurer() -> tuple[object, object]:
    from lokarpg.core.layout import TextWidthMeasurer
    from lokarpg.core.models import LayoutConfig

    profile = SimpleNamespace(
        engine="mz",
        font=SimpleNamespace(font_path=None),
        plugins=SimpleNamespace(custom_text_macros=()),
        database=SimpleNamespace(actor_names_by_id={}),
        currency_unit="G",
    )
    cfg = LayoutConfig()
    measurer = TextWidthMeasurer(profile, config=cfg, force_fallback=True)  # type: ignore[arg-type]
    return cfg, measurer


def test_e1_fullwidth_hash_escape_trans_and_preview_layout() -> None:
    from lokarpg.core.preview_assets import build_preview_layout
    from lokarpg.core.shield import tokenize_mv_escapes

    toks = tokenize_mv_escapes("\uff3c\uff43\uff3b\uff03ff0000\uff3dRed")
    assert len(toks) == 2
    assert toks[0].kind == "ESCAPE_COLOR"
    assert toks[0].code_key == "\\c[#ff0000]"

    cfg, measurer = _make_preview_measurer()
    lay_c = build_preview_layout(
        "\uff3c\uff43\uff3b\uff03ff0000\uff3dRed",
        cfg,  # type: ignore[arg-type]
        measurer,  # type: ignore[arg-type]
        has_face=False,
    )
    assert lay_c["lines"][0]["tokens"][0]["color_hex"].lower() == "#ff0000"

    lay_h = build_preview_layout(
        "\uff3c\uff48\uff45\uff58\uff43\uff4f\uff4c\uff4f\uff52\uff1c\uff0300ff00\uff1eGreen",
        cfg,  # type: ignore[arg-type]
        measurer,  # type: ignore[arg-type]
        has_face=False,
    )
    assert lay_h["lines"][0]["tokens"][0]["color_hex"].lower() == "#00ff00"


def test_e1_preview_hexcolor_angle_re_rejects_invalid_non_hex() -> None:
    from lokarpg.core.preview_assets import _HEXCOLOR_ANGLE_RE, build_preview_layout

    cfg, measurer = _make_preview_measurer()
    for bad in ("\\hexcolor<not-a-color>", "\\hexcolor<javascript:alert(1)>", "\\hexcolor<#12>"):
        assert _HEXCOLOR_ANGLE_RE.fullmatch(bad) is None
        lay = build_preview_layout(
            f"{bad}Text",
            cfg,  # type: ignore[arg-type]
            measurer,  # type: ignore[arg-type]
            has_face=False,
        )
        assert lay["lines"][0]["tokens"][0]["color_hex"].lower() == "#ffffff"

    for good, expected in (
        ("\\hexcolor<#abc>", "#abc"),
        ("\\hexcolor<#aabbcc>", "#aabbcc"),
        ("\\hexcolor<#aabbccdd>", "#aabbccdd"),
    ):
        lay_ok = build_preview_layout(
            f"{good}Text",
            cfg,  # type: ignore[arg-type]
            measurer,  # type: ignore[arg-type]
            has_face=False,
        )
        assert lay_ok["lines"][0]["tokens"][0]["color_hex"].lower() == expected


def test_e1_fullwidth_close_cache_separates_double_angle_from_single_angle() -> None:
    from lokarpg.core.shield import tokenize_mv_escapes

    # Unclosed fullwidth << must NOT poison a subsequent valid single <...> on the same line.
    s = "\uff3cn\uff1c\uff1cunclosed \uff3cn\uff1cHero\uff1e"
    toks = tokenize_mv_escapes(s)
    assert any(t.kind == "ESCAPE_YANFLY" and t.code_key == "\\n<hero>" for t in toks), (
        f"Expected \\n<hero> token after unclosed <<, got {toks}"
    )


def test_e1_mixed_ascii_backslash_fullwidth_ruby_parity_shield_and_validator() -> None:
    from lokarpg.core.shield import strip_ruby_tags, tokenize_mv_escapes
    from lokarpg.core.validator import validate_translation

    assert strip_ruby_tags("\\\uff52[漢字,かんじ]") == "漢字"
    assert strip_ruby_tags("\\\uff52\uff3b漢字\uff0cかんじ\uff3d") == "漢字"
    assert strip_ruby_tags("\\\uff32[漢字,かんじ]") == "漢字"

    toks = tokenize_mv_escapes("\\\uff52[漢字,かんじ]")
    assert len(toks) == 1
    assert toks[0].kind == "ESCAPE_YANFLY"
    assert toks[0].code_key == "\\r[漢字,かんじ]"

    res_pure = validate_translation("\\\uff52[漢字,かんじ]", "Kanji", source_lang="auto")
    assert res_pure.valid is True, res_pure.issues

    # Review Focus #5: mixed EN + mixed-width JP ruby under source_lang="auto".
    res_mixed = validate_translation(
        "Hello \\\uff52[剣,つるぎ] world", "Halo Pedang dunia", source_lang="auto"
    )
    assert res_mixed.valid is True, res_mixed.issues


# ── Tahap 5: Layout paginate_dialogue_lines (P1-6 & P2-7 AG) ─────────────────


def test_e1_paginate_dialogue_namebox_with_trailing_caret_no_duplication() -> None:
    from lokarpg.core.layout import paginate_dialogue_lines

    _, measurer = _make_preview_measurer()
    for ww in (False, True):
        pages_list = paginate_dialogue_lines(
            ["\\n<Hero>\\^", "L1", "L2", "L3", "L4"],
            max_rows=4,
            word_wrap_mode=ww,
            measurer=measurer,  # type: ignore[arg-type]
            max_width=500.0,
        )
        assert pages_list == (("\\n<Hero>", "L1", "L2", "L3"), ("\\n<Hero>", "L4\\^")), (
            f"word_wrap_mode={ww}: {pages_list}"
        )

        pages_nl = paginate_dialogue_lines(
            ["\\n<Hero>\\^\nL1\nL2\nL3\nL4"],
            max_rows=4,
            word_wrap_mode=ww,
            measurer=measurer,  # type: ignore[arg-type]
            max_width=500.0,
        )
        assert pages_nl == (("\\n<Hero>", "L1", "L2", "L3"), ("\\n<Hero>", "L4\\^")), (
            f"word_wrap_mode={ww} (nl): {pages_nl}"
        )


def test_e1_paginate_dialogue_leading_namebox_resets_and_updates_on_speaker_switch() -> None:
    from lokarpg.core.layout import paginate_dialogue_lines

    _, measurer = _make_preview_measurer()
    for ww in (False, True):
        # Inline speaker -> Standalone speaker switch: Hero must not hijack Villain's pages.
        pages_inline_to_standalone = paginate_dialogue_lines(
            ["\\n<Hero>L1", "L2", "L3", "L4", "\\n<Villain>", "L5", "L6", "L7", "L8"],
            max_rows=4,
            word_wrap_mode=ww,
            measurer=measurer,  # type: ignore[arg-type]
            max_width=500.0,
        )
        assert pages_inline_to_standalone == (
            ("\\n<Hero>L1", "L2", "L3", "L4"),
            ("\\n<Villain>", "L5", "L6", "L7"),
            ("\\n<Villain>", "L8"),
        ), f"word_wrap_mode={ww}: {pages_inline_to_standalone}"

        # Inline speaker -> Inline speaker switch: carry must update to Villain.
        pages_inline_to_inline = paginate_dialogue_lines(
            ["\\n<Hero>L1", "L2", "L3", "\\n<Villain>L4", "L5"],
            max_rows=4,
            word_wrap_mode=ww,
            measurer=measurer,  # type: ignore[arg-type]
            max_width=500.0,
        )
        assert pages_inline_to_inline == (
            ("\\n<Hero>L1", "L2", "L3", "\\n<Villain>L4"),
            ("\\n<Villain>L5",),
        ), f"word_wrap_mode={ww}: {pages_inline_to_inline}"

        # Standalone -> Inline speaker switch across 3 pages: Bob gets full 4 rows & carries Bob.
        pages_standalone_to_inline = paginate_dialogue_lines(
            ["\\n<Alice>", "L1", "L2", "L3", "\\n<Bob>L4", "L5", "L6", "L7", "L8"],
            max_rows=4,
            word_wrap_mode=ww,
            measurer=measurer,  # type: ignore[arg-type]
            max_width=500.0,
        )
        assert pages_standalone_to_inline == (
            ("\\n<Alice>", "L1", "L2", "L3"),
            ("\\n<Bob>L4", "L5", "L6", "L7"),
            ("\\n<Bob>L8",),
        ), f"word_wrap_mode={ww}: {pages_standalone_to_inline}"


def test_e1_paginate_dialogue_word_wrap_mode_does_not_double_subtract_max_rows() -> None:
    from lokarpg.core.layout import paginate_dialogue_lines

    _, measurer = _make_preview_measurer()
    pages = paginate_dialogue_lines(
        ["\\n<Alice>", "L1", "L2", "L3", "\\n<Bob>", "L4", "L5", "L6", "L7", "L8", "L9"],
        max_rows=4,
        word_wrap_mode=True,
        measurer=measurer,  # type: ignore[arg-type]
        max_width=500.0,
    )
    assert pages == (
        ("\\n<Alice>", "L1", "L2", "L3"),
        ("\\n<Bob>", "L4", "L5", "L6"),
        ("\\n<Bob>", "L7", "L8", "L9"),
    ), f"Double subtraction detected: {pages}"
