"""Tests for Wave 1 CLI UI foundation, Windows compatibility, onboarding, and error hygiene."""

from __future__ import annotations

import io
import json
import runpy
import sys
from pathlib import Path
from typing import Any

import pytest

import lokarpg
from lokarpg.cli import build_parser
from lokarpg.cli import main as cli_main

FIXTURE_MV = Path(__file__).resolve().parent / "fixtures" / "sample_mv_game"


class _FakeTTY(io.StringIO):
    def __init__(self, initial: str = "", *, encoding: str = "utf-8") -> None:
        super().__init__(initial)
        self._encoding = encoding

    @property
    def encoding(self) -> str:
        return self._encoding

    def isatty(self) -> bool:
        return True


def test_cli_ui_terminal_capabilities_and_ascii_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lokarpg.cli_ui import detect_terminal_capabilities, get_glyphs, safe_configure_stdio

    # Non-TTY stream disables color by default.
    non_tty = io.StringIO()
    caps_pipe = detect_terminal_capabilities(non_tty, environ={})
    assert caps_pipe.is_tty is False
    assert caps_pipe.use_color is False

    # TTY enables color unless NO_COLOR, --no-color, or TERM=dumb.
    tty = _FakeTTY()
    assert detect_terminal_capabilities(tty, environ={}).use_color is True
    assert detect_terminal_capabilities(tty, environ={"NO_COLOR": "1"}).use_color is False
    assert detect_terminal_capabilities(tty, environ={"TERM": "dumb"}).use_color is False
    assert detect_terminal_capabilities(tty, no_color=True, environ={}).use_color is False

    # FORCE_COLOR enables color even on non-TTY, unless --no-color is explicit.
    assert detect_terminal_capabilities(non_tty, environ={"FORCE_COLOR": "1"}).use_color is True
    assert (
        detect_terminal_capabilities(non_tty, no_color=True, environ={"FORCE_COLOR": "1"}).use_color
        is False
    )

    # cp1252 / cp437 streams fall back to ASCII glyphs without UnicodeEncodeError.
    for enc in ("cp1252", "cp437"):
        buf = io.BytesIO()
        wrapper = io.TextIOWrapper(buf, encoding=enc)
        caps = detect_terminal_capabilities(wrapper, environ={})
        assert caps.use_unicode is False
        glyphs = get_glyphs(caps.use_unicode)
        assert glyphs.ok == "[OK]"
        assert glyphs.warn == "[!]"
        assert glyphs.err == "[X]"
        assert glyphs.arrow == "->"
        wrapper.write(f"{glyphs.ok} {glyphs.warn} {glyphs.err} {glyphs.arrow}\n")
        wrapper.flush()
        decoded = buf.getvalue().decode(enc)
        assert "[OK]" in decoded and "->" in decoded

    # safe_configure_stdio never raises on io.StringIO / pytest capsys streams.
    s_out = io.StringIO()
    s_err = io.StringIO()
    safe_configure_stdio([s_out, s_err])


def test_global_flags_work_before_and_after_subcommand() -> None:
    parser = build_parser()

    for argv in (
        ["--no-color", "--no-progress", "-q", "-v", "scan", "game"],
        ["scan", "game", "--no-color", "--no-progress", "-q", "-v"],
        ["--no-color", "scan", "game", "--quiet"],
    ):
        ns = parser.parse_args(argv)
        assert ns.no_color is True
        assert ns.quiet is True
        if "-v" in argv:
            assert ns.verbose is True
        if "--no-progress" in argv:
            assert ns.no_progress is True


def test_no_args_quickstart_tty_vs_non_tty(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Interactive TTY recommends `lokarpg web` and returns 0.
    tty_in = _FakeTTY()
    tty_out = _FakeTTY()
    with monkeypatch.context() as m:
        m.setattr(sys, "stdin", tty_in)
        m.setattr(sys, "stdout", tty_out)
        rc_tty = cli_main([])
    assert rc_tty == 0
    out_text = tty_out.getvalue()
    assert "lokarpg web" in out_text
    assert "--help" in out_text

    # Non-TTY prints concise help to stderr and exits with 2 without hanging.
    rc_pipe = cli_main([])
    assert rc_pipe == 2
    captured = capsys.readouterr()
    assert "lokarpg web" in captured.err


def test_two_part_friendly_error_and_secret_redaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    missing_dir = tmp_path / "bukan_game"
    missing_dir.mkdir()
    rc = cli_main(["scan", str(missing_dir)])
    assert rc == 1
    err = capsys.readouterr().err
    assert "Penyebab" in err
    assert "Solusi" in err
    assert "Traceback (most recent call last)" not in err

    # Unexpected exception hides raw traceback by default and redacts secrets.
    def boom(_args: Any) -> int:
        raise RuntimeError("Gagal akses token AIzaSuperSecretKey123456789")

    monkeypatch.setattr("lokarpg.cli._cmd_scan", boom)
    rc_boom = cli_main(["scan", str(FIXTURE_MV)])
    assert rc_boom == 1
    err_boom = capsys.readouterr().err
    assert "Penyebab" in err_boom
    assert "Solusi" in err_boom
    assert "Traceback (most recent call last)" not in err_boom
    assert "AIzaSuperSecretKey123456789" not in err_boom


def test_keyboard_interrupt_exit_codes_non_web_and_web(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def raise_kb_scan(_args: Any) -> int:
        raise KeyboardInterrupt()

    monkeypatch.setattr("lokarpg.cli._cmd_scan", raise_kb_scan)
    rc_scan = cli_main(["scan", str(FIXTURE_MV)])
    assert rc_scan == 130
    assert "dihentikan" in capsys.readouterr().err.lower()

    def raise_kb_uvicorn(_app: Any, *, host: str, port: int, log_config: Any = None) -> None:
        raise KeyboardInterrupt()

    monkeypatch.setattr("uvicorn.run", raise_kb_uvicorn)
    rc_web = cli_main(["web", "--host", "127.0.0.1", "--port", "0", "--no-browser"])
    assert rc_web == 0
    web_out = capsys.readouterr().out.lower()
    assert "ditutup" in web_out or "dihentikan" in web_out


def test_web_clean_output_log_levels_and_secret_redactor(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    captured_calls: list[dict[str, Any]] = []

    def fake_uvicorn(app: Any, *, host: str, port: int, log_config: Any = None) -> None:
        captured_calls.append({"app": app, "host": host, "port": port, "log_config": log_config})

    monkeypatch.setattr("uvicorn.run", fake_uvicorn)
    rc = cli_main(["web", "--host", "127.0.0.1", "--port", "0", "--no-browser"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "http://127.0.0.1:" in out
    assert "Ctrl+C" in out

    log_cfg = captured_calls[-1]["log_config"]
    assert "secret_redactor" in log_cfg.get("filters", {})
    assert log_cfg["loggers"]["uvicorn"]["level"] == "WARNING"
    assert log_cfg["loggers"]["uvicorn.access"]["level"] == "WARNING"

    # Verbose mode restores INFO uvicorn logging.
    rc_v = cli_main(["web", "--host", "127.0.0.1", "--port", "0", "--no-browser", "-v"])
    assert rc_v == 0
    log_cfg_v = captured_calls[-1]["log_config"]
    assert log_cfg_v["loggers"]["uvicorn"]["level"] == "INFO"


def test_python_m_lokarpg_entrypoint_and_json_clean(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "argv", ["lokarpg", "--version"])
    with pytest.raises(SystemExit) as exc:
        runpy.run_module("lokarpg", run_name="__main__")
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == f"LokaRPG {lokarpg.__version__}"

    # --json output stays valid JSON even on interactive TTY.
    tty_json = _FakeTTY()
    monkeypatch.setattr(sys, "stdout", tty_json)
    assert cli_main(["scan", str(FIXTURE_MV), "--json"]) == 0
    parsed = json.loads(tty_json.getvalue())
    assert parsed["translatable_units"] >= 1


def test_translate_keyboard_interrupt_marks_paused_and_exits_130(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import shutil

    from lokarpg.core.cache import TranslationCache

    game_root = tmp_path / "mv_kb"
    shutil.copytree(FIXTURE_MV, game_root)
    db_path = tmp_path / "kb.db"

    async def fake_translate_batch(self: Any, items: Any, **_kwargs: Any) -> Any:
        raise KeyboardInterrupt()

    monkeypatch.setattr(
        "lokarpg.translators.free_google.FreeGoogleTranslator.translate_batch",
        fake_translate_batch,
    )
    rc = cli_main(["translate", str(game_root), "--mode", "free", "--db", str(db_path)])
    assert rc == 130
    err = capsys.readouterr().err
    assert "--resume" in err

    with TranslationCache(db_path) as cache:
        job = cache.get_latest_job_for_project(game_root)
        assert job is not None
        assert job.status == "paused"
        assert f"--resume {job.job_id}" in err


def test_cli_module_import_stays_lazy_without_heavy_web_or_xlsx_modules() -> None:
    import subprocess

    probe = (
        "import sys, lokarpg.cli; "
        "heavy = [m for m in ('fastapi', 'uvicorn', 'openpyxl', 'httpx') if m in sys.modules]; "
        "assert not heavy, heavy"
    )
    res = subprocess.run(
        [sys.executable, "-c", probe],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert res.returncode == 0, res.stderr


def test_categorized_help_and_examples_for_root_translate_and_export(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Root --help lists beginner-first commands and "Contoh Penggunaan".
    with pytest.raises(SystemExit) as root_exc:
        cli_main(["--help"])
    assert root_exc.value.code == 0
    root_help = capsys.readouterr().out
    assert "Contoh Penggunaan" in root_help
    assert root_help.index("web") < root_help.index("apply-delta")

    # translate --help uses 4 Indonesian categories.
    with pytest.raises(SystemExit) as tr_exc:
        cli_main(["translate", "--help"])
    assert tr_exc.value.code == 0
    tr_help = capsys.readouterr().out
    for section in (
        "Dasar & Wajib",
        "Mode & Penyedia AI",
        "Kamus & Kualitas",
        "Tampilan & Lanjutan",
    ):
        assert section in tr_help
    assert "Gratis Otomatis" in tr_help
    assert "Campuran Pintar" in tr_help
    assert "AI Penuh" in tr_help

    # export --help uses categorized groups as well.
    with pytest.raises(SystemExit) as exp_exc:
        cli_main(["export", "--help"])
    assert exp_exc.value.code == 0
    exp_help = capsys.readouterr().out
    for section in ("Dasar & Wajib", "Kamus & Kualitas", "Tampilan & Lanjutan"):
        assert section in exp_help


def test_cli_progress_single_line_80col_events_and_non_tty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lokarpg.cli_ui import CliConsole, CliProgress

    monkeypatch.setenv("COLUMNS", "80")

    tty_err = _FakeTTY()
    console_tty = CliConsole(stdout=_FakeTTY(), stderr=tty_err, no_color=True)
    with CliProgress(console_tty, total=500, min_interval=0.0) as prog:
        prog.start_stage(3, "Terjemah")
        prog.update(
            completed=310,
            cache_hits=85,
            current_file="maps/dungeon_of_eternal_shadows_floor_99_boss_cutscene.json",
        )
        prog.notify("Kuota gemini habis, beralih ke groq...", kind="warn")
        prog.update(completed=500, cache_hits=85, current_file="System.json", force=True)

    raw_err = tty_err.getvalue()
    assert "\x1b[1A" not in raw_err
    assert "[!] Kuota gemini habis, beralih ke groq..." in raw_err
    assert "\r" in raw_err
    for chunk in raw_err.replace("\n", "\r").split("\r"):
        if chunk.strip():
            assert len(chunk) <= 79, f"Exceeded 79 cols ({len(chunk)}): {chunk!r}"

    # Non-TTY and --no-progress never emit carriage-return animations.
    pipe_err = io.StringIO()
    console_pipe = CliConsole(stdout=io.StringIO(), stderr=pipe_err, no_color=True)
    with CliProgress(console_pipe, total=10, min_interval=0.0) as prog_pipe:
        prog_pipe.start_stage(1, "Pindai Game")
        prog_pipe.update(completed=5, current_file="Map001.json")
    assert "\r" not in pipe_err.getvalue()
    assert "[1/5] Pindai Game" in pipe_err.getvalue()

    tty_noprog_err = _FakeTTY()
    console_noprog = CliConsole(
        stdout=_FakeTTY(), stderr=tty_noprog_err, no_color=True, no_progress=True
    )
    with CliProgress(console_noprog, total=10, min_interval=0.0) as prog_np:
        prog_np.start_stage(3, "Terjemah")
        prog_np.update(completed=10, current_file="Map001.json")
    assert "\r" not in tty_noprog_err.getvalue()
    assert "[3/5] Terjemah" in tty_noprog_err.getvalue()


def test_qa_dedup_grouping_and_gamer_friendly_labels() -> None:
    from lokarpg.cli_ui import group_qa_flagged_rows, humanize_qa_flag

    assert humanize_qa_flag("qa_stiff_dialogue_formal_words_warning") == (
        "Dialog terasa agak formal/kaku"
    )
    assert "sekali" in humanize_qa_flag("qa_adj_sekali_warning")
    assert "typo" in humanize_qa_flag("qa_hapax_consonant_anomaly").lower()
    fallback_lbl = humanize_qa_flag("qa_custom_style_check_warning")
    assert "_" not in fallback_lbl

    dup_items = [
        {
            "file_name": "Map001.json",
            "location": f"Map001:ev7:p0.list[{idx}]",
            "flags": ("qa_stiff_dialogue_formal_words_warning",),
            "translation_id": "Saya akan pergi ke sana.",
        }
        for idx in (6, 20, 34, 48)
    ]
    groups = group_qa_flagged_rows([], dup_items)
    assert len(groups) == 1
    grp = groups[0]
    assert grp.count == 4
    assert grp.badge == "x4"
    assert grp.location_summary == "Map001:ev7:p0.list[6, 20, 34, 48]"
    assert grp.reason_summary == "Dialog terasa agak formal/kaku"

    # Severity ordering: high groups precede medium, which precede low regardless of count.
    mixed_items = [
        {
            "file_name": "Map001.json",
            "location": "Map001:ev1:0",
            "flags": ("qa_adj_sekali_warning",),
            "translation_id": "Kecil sekali.",
        },
        {
            "file_name": "Map001.json",
            "location": "Map001:ev1:1",
            "flags": ("qa_adj_sekali_warning",),
            "translation_id": "Kecil sekali.",
        },
        {
            "file_name": "Map001.json",
            "location": "Map001:ev1:2",
            "flags": ("qa_glossary_mismatch",),
            "translation_id": "Pedang besi.",
        },
        {
            "file_name": "Map001.json",
            "location": "Map001:ev1:3",
            "flags": ("qa_glued_escape_clitic",),
            "translation_id": r"Milik \N[1]ku.",
        },
    ]
    ordered = group_qa_flagged_rows([], mixed_items)
    assert [g.flags for g in ordered] == [
        ("qa_glued_escape_clitic",),
        ("qa_glossary_mismatch",),
        ("qa_adj_sekali_warning",),
    ]


def test_export_summary_mv_vs_mz_and_cp1252_no_color_safety(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import shutil

    from lokarpg.core.cache import TranslationCache

    fixture_mz = Path(__file__).resolve().parent / "fixtures" / "sample_mz_game"
    mv_dir = tmp_path / "mv_game"
    mz_dir = tmp_path / "mz_game"
    shutil.copytree(FIXTURE_MV, mv_dir)
    shutil.copytree(fixture_mz, mz_dir)

    mv_db = tmp_path / "mv.db"
    mz_db = tmp_path / "mz.db"
    with TranslationCache(mv_db), TranslationCache(mz_db):
        pass

    monkeypatch.setenv("NO_COLOR", "1")

    # Export MV on cp1252 TextIOWrapper stream without UnicodeEncodeError.
    mv_buf = io.BytesIO()
    mv_out = io.TextIOWrapper(mv_buf, encoding="cp1252")
    with monkeypatch.context() as m:
        m.setattr(sys, "stdout", mv_out)
        rc_mv = cli_main(
            ["export", str(mv_dir), "--db", str(mv_db), "--zip", str(tmp_path / "mv.zip")]
        )
    mv_out.flush()
    assert rc_mv == 0
    mv_text = mv_buf.getvalue().decode("cp1252")
    assert "\x1b[" not in mv_text
    assert "www/data/" in mv_text
    assert "Langkah Berikutnya" in mv_text

    # Export MZ highlights `data/` folder instead of `www/data/`.
    mz_buf = io.BytesIO()
    mz_out = io.TextIOWrapper(mz_buf, encoding="cp1252")
    with monkeypatch.context() as m:
        m.setattr(sys, "stdout", mz_out)
        rc_mz = cli_main(
            ["export", str(mz_dir), "--db", str(mz_db), "--zip", str(tmp_path / "mz.zip")]
        )
    mz_out.flush()
    assert rc_mz == 0
    mz_text = mz_buf.getvalue().decode("cp1252")
    assert "data/" in mz_text

    # Export with QA-flagged translation shows Tinggi / Sedang / Rendah breakdown.
    from lokarpg.core.cache import hash_source_text
    from lokarpg.core.models import CacheEntry
    from lokarpg.engines.rm_json.inspector import inspect_project
    from lokarpg.engines.rm_json.parser import extract_project

    mz_parsed = extract_project(inspect_project(mz_dir))
    first_unit = next(u for u in mz_parsed.units if not u.protected_logic and not u.unsupported)
    with TranslationCache(mz_db) as cache:
        cache.upsert_translations(
            [
                CacheEntry(
                    cache_key="human-qa-key-1",
                    source_hash=hash_source_text(first_unit.source_text),
                    context_bucket=first_unit.bucket,
                    speaker_id=first_unit.speaker,
                    mode="human",
                    provider="human",
                    model_id="human",
                    source_text=first_unit.source_text,
                    translated_text=r"Milik \N[1]ku sekarang.",
                    origin="human_edit",
                    source_lang="en",
                )
            ]
        )
    qa_buf = io.BytesIO()
    qa_out = io.TextIOWrapper(qa_buf, encoding="cp1252")
    with monkeypatch.context() as m:
        m.setattr(sys, "stdout", qa_out)
        rc_qa = cli_main(
            ["export", str(mz_dir), "--db", str(mz_db), "--zip", str(tmp_path / "mz_qa.zip")]
        )
    qa_out.flush()
    assert rc_qa == 0
    qa_text = qa_buf.getvalue().decode("cp1252")
    assert "Tinggi:" in qa_text
    assert "Sedang:" in qa_text
    assert "Rendah:" in qa_text
    assert "\x1b[" not in mz_text
    assert "data/" in mz_text
    assert "www/data/" not in mz_text
    assert "Langkah Berikutnya" in mz_text
