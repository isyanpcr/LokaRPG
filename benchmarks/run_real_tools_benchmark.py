"""Head-to-head real-tool EN->ID benchmark on synthetic RPG Maker MV game fixture."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import SecretStr

BENCHMARK_DIR = Path(__file__).resolve().parent
REPO_ROOT = BENCHMARK_DIR.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks.export_judge_pack import (
    decode_judge_scores,
    export_blind_judge_pack,
    format_decoded_judge_markdown,
    load_raw_google_baseline_from_pack,
)
from benchmarks.run_benchmark import (
    _create_offline_transport,
    _format_md_code_cell,
    _offline_translate_plain,
    _run_raw_google,
    compute_chrf,
)
from lokarpg import __version__ as _LOKARPG_VERSION
from lokarpg.core.cache import TranslationCache, hash_source_text
from lokarpg.core.layout import (
    _WIDTH_EPSILON,
    TextWidthMeasurer,
    _advance_font_size,
    apply_layout,
    resolve_layout_config,
)
from lokarpg.core.models import (
    AIProviderKind,
    LayoutConfig,
    TextUnit,
    TranslatedItemResult,
    TranslationItem,
    TranslationMode,
)
from lokarpg.core.qa import check_unit_qa
from lokarpg.core.shield import normalize_for_translation, tokenize_mv_escapes
from lokarpg.core.validator import validate_translation, verify_structure_invariant
from lokarpg.engines.rm_json.inspector import inspect_project
from lokarpg.engines.rm_json.parser import extract_project, inject_project, parse_mpp_choice_prefix
from lokarpg.l10n.en_id.postedit import PostEditor, RegisterKind
from lokarpg.translators.ai_client import (
    DEFAULT_MODEL_BY_PROVIDER,
    ENV_KEY_BY_PROVIDER,
    AIClient,
    AIProviderConfig,
    build_token_bucket_pacer,
    strip_code_fences,
)
from lokarpg.translators.ai_translator import (
    AITranslator,
    classify_hybrid_route,
    translation_items_from_parsed,
)
from lokarpg.translators.base import AsyncRateLimiter, BackendTelemetry
from lokarpg.translators.free_google import FreeGoogleTranslator
from lokarpg.translators.profiler import GameStyleProfiler
from lokarpg.web.security import CredentialStore

DEFAULT_DATASET_PATH = BENCHMARK_DIR / "dataset_en_id_mv.json"
DEFAULT_MV_BENCH_GAME = BENCHMARK_DIR / "mv_bench_game"
DEFAULT_V030_OUTPUT_DIR = BENCHMARK_DIR / "_tmp_v030"
DEFAULT_V030_PROVIDER: AIProviderKind = "gemini"
DEFAULT_V030_MODEL = DEFAULT_MODEL_BY_PROVIDER[DEFAULT_V030_PROVIDER]
BenchmarkMode = Literal["free", "hybrid", "ai", "raw_ai"]
_DEFAULT_V030_MODES: tuple[BenchmarkMode, ...] = ("free", "hybrid", "ai")
_VALID_MODES: tuple[BenchmarkMode, ...] = ("free", "hybrid", "ai", "raw_ai")
_V030_MODE_LABELS: dict[str, tuple[str, str]] = {
    "free": ("lokarpg_v030_free", "**`LokaRPG` `v0.3.0` (Mode Gratis)**"),
    "hybrid": ("lokarpg_v030_hybrid", "**`LokaRPG` `v0.3.0` (Mode Hybrid)**"),
    "ai": ("lokarpg_v030_ai", "**`LokaRPG` `v0.3.0` (Mode AI Penuh)**"),
    "raw_ai": ("raw_ai", "Raw Gemini (tanpa Shield/Layout/QA)"),
}

_SYSTEM_COMMAND_INDEX: dict[str, int] = {
    "Escape": 1,
    "Guard": 3,
    "Equip": 6,
    "Save": 9,
    "Options": 11,
    "New Game": 17,
    "Continue": 18,
    "Cancel": 20,
}

_EXTERNAL_REPOS: tuple[dict[str, str], ...] = (
    {
        "key": "davide97l",
        "name": "davide97l/rpgmaker-mv-translator",
        "url": "https://github.com/davide97l/rpgmaker-mv-translator",
    },
    {
        "key": "huchukato",
        "name": "huchukato/RPGM-Translator-Tool",
        "url": "https://github.com/huchukato/RPGM-Translator-Tool",
    },
    {
        "key": "lordofturk",
        "name": "Lord0fTurk/RPGMLocalizer",
        "url": "https://github.com/Lord0fTurk/RPGMLocalizer",
    },
)


def _extract_event_pages(cmd_list: Sequence[dict[str, Any]]) -> list[list[str]]:
    """Collect 101+401 boxes from a single benchmark event list."""
    pages: list[list[str]] = []
    cur: list[str] | None = None
    for cmd in cmd_list:
        code = cmd.get("code")
        params = cmd.get("parameters") or []
        if code == 101:
            if cur is not None:
                pages.append(cur)
            cur = []
        elif code == 401 and params:
            raw_line = str(params[0])
            split_lines = raw_line.split("\n") if "\n" in raw_line else [raw_line]
            if cur is None:
                cur = list(split_lines)
            else:
                cur.extend(split_lines)
        elif code != 401 and cur is not None:
            pages.append(cur)
            cur = None
    if cur is not None:
        pages.append(cur)
    return pages


def _strip_carried_page_prefix(line: str, namebox: str, color: str | None) -> str:
    work = line
    if namebox and work.startswith(namebox):
        work = work[len(namebox) :]
    if color and work.startswith(color):
        work = work[len(color) :]
    return work


def _join_dialogue_pages(pages: Sequence[Sequence[str]], source_text: str) -> str:
    """Reassemble paginated 101+401 pages without double-counting carried styling."""
    if not pages:
        return ""
    src_tokens = tokenize_mv_escapes(source_text)
    lead_namebox = ""
    if src_tokens and src_tokens[0].kind == "ESCAPE_YANFLY":
        lead_namebox = src_tokens[0].raw

    active_color: str | None = None
    for tok in src_tokens:
        if tok.kind == "ESCAPE_COLOR":
            active_color = None if tok.code_key == "\\c[0]" else tok.raw

    joined_parts: list[str] = [" ".join(pages[0])]
    for extra in pages[1:]:
        if not extra:
            continue
        cleaned_first = _strip_carried_page_prefix(extra[0], lead_namebox, active_color)
        joined_parts.append(" ".join([cleaned_first, *extra[1:]]))
    return " ".join(part for part in joined_parts if part)


def _pages_fit_layout(
    pages: Sequence[Sequence[str]],
    *,
    bucket: str,
    has_face: bool,
    choice_prefix: str,
    config: LayoutConfig,
    measurer: TextWidthMeasurer,
    raw_lines_with_newlines: Sequence[str] = (),
) -> bool:
    if not pages:
        return False
    if any("\n" in ln or "\r" in ln for ln in raw_lines_with_newlines):
        return False
    if bucket in ("DIALOGUE", "BATTLE_LOG"):
        max_w = config.effective_width(has_face=has_face)
        for page in pages:
            if not page or len(page) > config.default_rows:
                return False
            cur_size = config.font_size
            for line in page:
                if line == "":
                    continue
                width, cur_size = measurer.measure_tokens(
                    tokenize_mv_escapes(line),
                    base_font_size=cur_size,
                )
                if width > max_w + _WIDTH_EPSILON:
                    return False
                cur_size = _advance_font_size(line, cur_size, config.font_size)
        return True

    lines = [ln for page in pages for ln in page]
    if len(lines) != 1:
        return False
    vis = lines[0]
    if choice_prefix and vis.startswith(choice_prefix):
        vis = vis[len(choice_prefix) :]
    if bucket in ("CHOICE", "UI_MENU"):
        return measurer.measure_line(vis) <= config.choice_max_width + _WIDTH_EPSILON
    return True


def _check_logic_and_mapinfos_safety(
    orig_data_dir: Path,
    patched_data_dir: Path,
) -> tuple[float, int, int, list[str]]:
    """Measure exact preservation of MapInfos.json, 111/355/655/356/108/408 logic, and JSON."""
    checks_total = 0
    checks_passed = 0
    notes: list[str] = []

    required_files = (
        "Actors.json",
        "Items.json",
        "MapInfos.json",
        "System.json",
        "Map001.json",
        "CommonEvents.json",
    )
    loaded_orig: dict[str, Any] = {}
    loaded_patched: dict[str, Any] = {}

    for fname in required_files:
        checks_total += 1
        p_orig = orig_data_dir / fname
        p_out = patched_data_dir / fname
        try:
            loaded_orig[fname] = json.loads(p_orig.read_text(encoding="utf-8-sig"))
            loaded_patched[fname] = json.loads(p_out.read_text(encoding="utf-8-sig"))
            checks_passed += 1
        except (OSError, json.JSONDecodeError) as exc:
            notes.append(f"{fname} JSON load failed: {exc}")

    if "MapInfos.json" in loaded_orig and "MapInfos.json" in loaded_patched:
        checks_total += 1
        if loaded_orig["MapInfos.json"] == loaded_patched["MapInfos.json"]:
            checks_passed += 1
        else:
            notes.append("MapInfos.json was modified")

    # Inspect protected logic commands & 102/402 invariants in Map001.json and CommonEvents.json.
    logic_codes = {108, 408, 111, 355, 655, 356}
    for fname, list_pairs in (
        (
            "Map001.json",
            [
                (o_ev.get("list", []), p_ev.get("list", []))
                for o_ev_obj, p_ev_obj in zip(
                    (loaded_orig.get("Map001.json") or {}).get("events", []),
                    (loaded_patched.get("Map001.json") or {}).get("events", []),
                    strict=False,
                )
                if isinstance(o_ev_obj, dict) and isinstance(p_ev_obj, dict)
                for o_ev, p_ev in zip(
                    o_ev_obj.get("pages", []),
                    p_ev_obj.get("pages", []),
                    strict=False,
                )
            ],
        ),
        (
            "CommonEvents.json",
            [
                (o_ce.get("list", []), p_ce.get("list", []))
                for o_ce, p_ce in zip(
                    loaded_orig.get("CommonEvents.json") or [],
                    loaded_patched.get("CommonEvents.json") or [],
                    strict=False,
                )
                if isinstance(o_ce, dict) and isinstance(p_ce, dict)
            ],
        ),
    ):
        for o_list, p_list in list_pairs:
            checks_total += 1
            inv = verify_structure_invariant(o_list, p_list)
            if inv.valid:
                checks_passed += 1
            else:
                notes.append(f"{fname} structural drift: {inv.issues[0].code}")

            o_logic = [
                (c.get("code"), c.get("parameters")) for c in o_list if c.get("code") in logic_codes
            ]
            p_logic = [
                (c.get("code"), c.get("parameters")) for c in p_list if c.get("code") in logic_codes
            ]
            checks_total += 1
            if o_logic == p_logic:
                checks_passed += 1
            else:
                notes.append(f"{fname} altered protected script/plugin/comment commands")

    # Preserve database technical notes in Items.json.
    if isinstance(loaded_orig.get("Items.json"), list) and isinstance(
        loaded_patched.get("Items.json"), list
    ):
        for o_it, p_it in zip(
            loaded_orig["Items.json"],
            loaded_patched["Items.json"],
            strict=False,
        ):
            if isinstance(o_it, dict) and isinstance(p_it, dict):
                checks_total += 1
                if o_it.get("note") == p_it.get("note"):
                    checks_passed += 1
                else:
                    notes.append("Items.json <ItemType: Healing> note altered")

    pct = round((checks_passed / max(1, checks_total)) * 100.0, 1)
    return pct, checks_passed, checks_total, notes


def _score_dataset_outputs(
    orig_game_dir: Path,
    dataset: Sequence[dict[str, Any]],
    *,
    extract_item_pages: Any,
    logic_pct: float | None,
    logic_notes: list[str],
    force_no_lingua: bool = True,
    layout_applicable: bool = True,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Shared scorer measuring coverage, escape safety, Pillow 4-line layout, QA, and chrF."""
    profile = inspect_project(orig_game_dir)
    config = resolve_layout_config(profile)
    measurer = TextWidthMeasurer(profile, config=config)
    if measurer.using_fallback_font:
        config = resolve_layout_config(profile, used_fallback_font=True)
        measurer.config = config

    total = len(dataset)
    translated_count = 0
    escape_ok = 0
    layout_ok = 0
    forbidden_free = 0
    chrf_scores: list[float] = []
    outputs_by_id: dict[str, str] = {}

    for row in dataset:
        uid = row["id"]
        bucket = row["bucket"]
        src_raw = row["source_en"]
        choice_prefix, src_vis, _ = parse_mpp_choice_prefix(src_raw)
        pages, raw_lines, full_out = extract_item_pages(row, src_raw)

        outputs_by_id[uid] = full_out
        if bool(full_out.strip()) and full_out.strip() != src_raw.strip():
            translated_count += 1

        prefix_ok = (not choice_prefix) or full_out.startswith(choice_prefix)
        vis_out = full_out[len(choice_prefix) :] if (choice_prefix and prefix_ok) else full_out
        val = validate_translation(src_vis, vis_out, bucket=bucket) if full_out else None
        if bool(val and val.valid and prefix_ok):
            escape_ok += 1

        if _pages_fit_layout(
            pages,
            bucket=bucket,
            has_face=bool(row["has_face"]),
            choice_prefix=choice_prefix,
            config=config,
            measurer=measurer,
            raw_lines_with_newlines=raw_lines,
        ):
            layout_ok += 1

        unit = TextUnit(
            unit_id=uid,
            file_name="Map001.json",
            bucket=bucket,
            source_text=src_vis,
            speaker=row["speaker"],
            location=uid,
            choice_prefix=choice_prefix,
        )
        qa_codes = {
            iss.code for iss in check_unit_qa(unit, vis_out, force_no_lingua=force_no_lingua)
        }
        if not (qa_codes & {"qa_forbidden_word", "qa_forbidden_format"}):
            forbidden_free += 1

        chrf_scores.append(compute_chrf(full_out, row["reference_id"]))

    metrics = {
        "coverage_pct": round((translated_count / total) * 100.0, 1),
        "logic_safety_pct": logic_pct,
        "escape_preservation_pct": round((escape_ok / total) * 100.0, 1),
        "layout_safety_pct": (round((layout_ok / total) * 100.0, 1) if layout_applicable else None),
        "forbidden_free_pct": round((forbidden_free / total) * 100.0, 1),
        "chrf": round(sum(chrf_scores) / total, 2),
        "logic_notes": logic_notes[:5],
    }
    return metrics, outputs_by_id


def evaluate_text_outputs(
    orig_game_dir: Path,
    outputs_map: dict[str, str],
    dataset: Sequence[dict[str, Any]],
    *,
    force_no_lingua: bool = True,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Score string-only MT outputs (such as Raw Google Translate) on identical items."""

    def _extract_plain(
        row: dict[str, Any],
        src_raw: str,
    ) -> tuple[list[list[str]], list[str], str]:
        out = outputs_map.get(row["id"], src_raw)
        lines = out.split("\n") if "\n" in out else [out]
        return [lines], lines, out

    return _score_dataset_outputs(
        orig_game_dir,
        dataset,
        extract_item_pages=_extract_plain,
        logic_pct=None,
        logic_notes=[],
        force_no_lingua=force_no_lingua,
        layout_applicable=False,
    )


def evaluate_game_folder(
    orig_game_dir: Path,
    patched_game_dir: Path,
    dataset: Sequence[dict[str, Any]],
    *,
    force_no_lingua: bool = True,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Objectively score a tool's patched RPG Maker MV data directory against 80 lines + logic."""
    orig_data = orig_game_dir / "www" / "data"
    patched_data = patched_game_dir / "www" / "data"

    logic_pct, _, _, logic_notes = _check_logic_and_mapinfos_safety(orig_data, patched_data)

    map_data = json.loads((patched_data / "Map001.json").read_text(encoding="utf-8-sig"))
    ce_data = json.loads((patched_data / "CommonEvents.json").read_text(encoding="utf-8-sig"))
    sys_data = json.loads((patched_data / "System.json").read_text(encoding="utf-8-sig"))

    events_by_name: dict[str, dict[str, Any]] = {
        ev["name"]: ev
        for ev in map_data.get("events", [])
        if isinstance(ev, dict) and ev.get("name")
    }
    ce_by_name: dict[str, dict[str, Any]] = {
        ce["name"]: ce for ce in ce_data if isinstance(ce, dict) and ce.get("name")
    }

    choice_map: dict[str, str] = {}
    for ev_name, ev in events_by_name.items():
        if not ev_name.startswith("choices:"):
            continue
        item_ids = ev_name.split(":", 1)[1].split(",")
        cmds = ev.get("pages", [{}])[0].get("list", [])
        c102 = next((c for c in cmds if c.get("code") == 102), None)
        choices_list = (c102 or {}).get("parameters", [[]])[0]
        for idx, uid in enumerate(item_ids):
            if idx < len(choices_list):
                choice_map[uid] = str(choices_list[idx])

    commands_arr = sys_data.get("terms", {}).get("commands", [])

    def _extract_folder(
        row: dict[str, Any],
        src_raw: str,
    ) -> tuple[list[list[str]], list[str], str]:
        uid = row["id"]
        bucket = row["bucket"]
        if bucket in ("DIALOGUE", "BATTLE_LOG"):
            ev_name = f"bench_{uid}"
            if ev_name in events_by_name:
                cmds = events_by_name[ev_name].get("pages", [{}])[0].get("list", [])
            elif ev_name in ce_by_name:
                cmds = ce_by_name[ev_name].get("list", [])
            else:
                cmds = []
            raw_lines = [str(c.get("parameters", [""])[0]) for c in cmds if c.get("code") == 401]
            pages = _extract_event_pages(cmds)
            return pages, raw_lines, _join_dialogue_pages(pages, src_raw)
        if bucket == "CHOICE":
            full_out = choice_map.get(uid, src_raw)
            return [[full_out]], [full_out], full_out
        cmd_idx = _SYSTEM_COMMAND_INDEX.get(src_raw)
        full_out = (
            str(commands_arr[cmd_idx])
            if cmd_idx is not None and cmd_idx < len(commands_arr)
            else src_raw
        )
        return [[full_out]], [full_out], full_out

    return _score_dataset_outputs(
        orig_game_dir,
        dataset,
        extract_item_pages=_extract_folder,
        logic_pct=logic_pct,
        logic_notes=logic_notes,
        force_no_lingua=force_no_lingua,
    )


def _make_offline_virtual_clock_and_sleep() -> tuple[
    Callable[[], float], Callable[[float], Awaitable[None]]
]:
    """Return a deterministic virtual clock and non-blocking sleep for offline pacing."""
    now = [0.0]

    def _clock() -> float:
        return now[0]

    async def _sleep(dt: float) -> None:
        target = now[0] + max(0.0, dt)
        await asyncio.sleep(0)
        now[0] = max(now[0], target)

    return _clock, _sleep


async def _run_lokarpg_on_game(
    game_dir: Path,
    *,
    offline: bool,
) -> float:
    t0 = time.perf_counter()
    profile = inspect_project(game_dir)
    parsed = extract_project(profile)
    items = [
        TranslationItem(
            unit_id=u.unit_id,
            source_text=u.source_text,
            bucket=u.bucket,
            speaker=u.speaker,
            protected_terms=tuple(profile.database.protected_terms),
            file_name=u.file_name,
        )
        for u in parsed.units
        if not u.protected_logic and not u.unsupported
    ]
    transport = _create_offline_transport() if offline else None
    if offline:
        v_clock, v_sleep = _make_offline_virtual_clock_and_sleep()
        rate_limiter: AsyncRateLimiter | None = AsyncRateLimiter(
            min_delay=0.0,
            max_delay=0.0,
            sleep_fn=v_sleep,
            clock=v_clock,
        )
    else:
        v_clock, v_sleep = time.monotonic, asyncio.sleep
        rate_limiter = None
    async with FreeGoogleTranslator(
        cache=None,
        transport=transport,
        rate_limiter=rate_limiter,
        sleep_fn=v_sleep,
        clock=v_clock,
        post_editor=PostEditor(default_register="santai"),
        max_rate_limit_retries=3,
        request_timeout=20.0,
    ) as tr:
        res = await tr.translate_batch(items)

    translations = {
        r.unit_id: r.translated_text for r in res.results if not r.quarantined and r.translated_text
    }
    plan = apply_layout(parsed, translations)
    inject_project(
        parsed,
        plan.translations,
        output_data_dir=profile.data_dir,
        translate_system=True,
        paginated_blocks=plan.paginated_blocks,
    )
    return max(1e-6, time.perf_counter() - t0)


def _create_isolated_venv(
    venv_dir: Path,
    packages: Sequence[str],
    *,
    timeout_sec: int = 300,
) -> Path:
    subprocess.run(
        [sys.executable, "-m", "venv", str(venv_dir)],
        check=True,
        capture_output=True,
        text=True,
        timeout=90,
    )
    py_exe = (
        venv_dir
        / ("Scripts" if os.name == "nt" else "bin")
        / ("python.exe" if os.name == "nt" else "python")
    )
    if packages:
        subprocess.run(
            [str(py_exe), "-m", "pip", "install", "--quiet", *packages],
            check=True,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )
    return py_exe


_WIN_USER_PATH_RE = re.compile(r"[A-Za-z]:\\Users\\[^\\/\s]+", re.IGNORECASE)
_POSIX_HOME_PATH_RE = re.compile(r"/home/[^/\s]+")


def _sanitize_runtime_paths(text: str, roots: Sequence[Path] = ()) -> str:
    cleaned = text
    for root in sorted(roots, key=lambda p: -len(str(p))):
        cleaned = cleaned.replace(str(root), "<BENCH_TMP>")
    cleaned = _WIN_USER_PATH_RE.sub(r"<USER_HOME>", cleaned)
    return _POSIX_HOME_PATH_RE.sub("/home/<USER>", cleaned)


def _run_davide97l(repo_dir: Path, work_game: Path, venv_dir: Path) -> dict[str, Any]:
    t0 = time.perf_counter()
    req_file = repo_dir / "requirements.txt"
    pkgs: list[str] = ["-r", str(req_file)] if req_file.is_file() else ["googletrans==4.0.0rc1"]
    pkgs.extend(("legacy-cgi", "aiofiles", "tqdm"))
    try:
        py_exe = _create_isolated_venv(venv_dir, pkgs, timeout_sec=180)
    except (OSError, subprocess.SubprocessError) as exc:
        msg = getattr(exc, "stderr", None) or str(exc)
        return {
            "status": "failed",
            "error": f"Install failed on Python {sys.version.split()[0]}: {msg[:260].strip()}",
            "elapsed_sec": round(time.perf_counter() - t0, 2),
        }

    data_dir = work_game / "www" / "data"
    # Stage dialogs/ and objects/ per davide97l README so dialogs_translator.py
    # and objects_translator.py both run in isolated %TEMP% without clobbering repo_dir.
    stage_dir = venv_dir / "work_davide"
    dlg_dir = stage_dir / "dialogs"
    obj_dir = stage_dir / "objects"
    dlg_dir.mkdir(parents=True, exist_ok=True)
    obj_dir.mkdir(parents=True, exist_ok=True)
    for fname in ("Map001.json", "CommonEvents.json"):
        src_p = data_dir / fname
        if src_p.is_file():
            shutil.copy2(src_p, dlg_dir / fname)
    for fname in ("Actors.json", "Items.json", "MapInfos.json"):
        src_p = data_dir / fname
        if src_p.is_file():
            shutil.copy2(src_p, obj_dir / fname)

    env = dict(os.environ)
    prev_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{repo_dir}{os.pathsep}{prev_pp}" if prev_pp else str(repo_dir)
    proc_dlg = subprocess.run(
        [
            str(py_exe),
            str(repo_dir / "dialogs_translator.py"),
            "-i",
            str(dlg_dir),
            "-sl",
            "en",
            "-dl",
            "id",
            "--print_neatly",
            "-mr",
            "3",
        ],
        cwd=str(stage_dir),
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    dlg_out = Path(f"{dlg_dir}_id")
    if proc_dlg.returncode != 0 or not (dlg_out / "Map001.json").is_file():
        err_line = (proc_dlg.stderr or proc_dlg.stdout or f"exit {proc_dlg.returncode}").strip()
        tail = " | ".join(err_line.splitlines()[-4:])
        return {
            "status": "failed",
            "error": tail[:300],
            "elapsed_sec": round(time.perf_counter() - t0, 2),
        }

    proc_obj = subprocess.run(
        [
            str(py_exe),
            str(repo_dir / "objects_translator.py"),
            "-i",
            str(obj_dir),
            "-sl",
            "en",
            "-dl",
            "id",
            "-mr",
            "3",
        ],
        cwd=str(stage_dir),
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    note = ""
    obj_out = Path(f"{obj_dir}_id")
    for translated_json in dlg_out.glob("*.json"):
        shutil.copy2(translated_json, data_dir / translated_json.name)
    if proc_obj.returncode == 0 and obj_out.is_dir():
        for translated_json in obj_out.glob("*.json"):
            shutil.copy2(translated_json, data_dir / translated_json.name)
    else:
        obj_err = (proc_obj.stderr or proc_obj.stdout or f"exit {proc_obj.returncode}").strip()
        note = f"dialogs ok; objects_translator note: {' | '.join(obj_err.splitlines()[-2:])}"[:240]
    return {
        "status": "ok",
        "error": note,
        "elapsed_sec": round(time.perf_counter() - t0, 2),
    }


_HUCHUKATO_DRIVER = r"""
import json, os, sys
from pathlib import Path

sys.path.insert(0, sys.argv[1])
game_root = Path(sys.argv[2])
base_home = Path(os.environ.get("BENCH_HUCH_HOME", os.environ["USERPROFILE"]))

from rpgm_extractor import RPGMExtractor
from rpgm_parser import recompose_text
from rpgm_translator import Translator, TranslatorConfig
from rpgm_writer import patch_data_files

ext = RPGMExtractor(game_root, use_original=False)
items = ext.extract()


def _run_backend(backend_name: str, cache_tag: str):
    home_dir = base_home / cache_tag
    home_dir.mkdir(parents=True, exist_ok=True)
    os.environ["HOME"] = str(home_dir)
    os.environ["USERPROFILE"] = str(home_dir)
    cfg = TranslatorConfig(
        backend=backend_name,
        source_lang="en",
        target_lang="id",
        batch_size=25,
        translate_menu=False,
        translation_profile="Safe",
    )
    tr = Translator(cfg)
    items_seg = [it for it in items if getattr(it, "segments", None)]
    items_plain = [it for it in items if not getattr(it, "segments", None)]
    changed = 0
    total_units = 0
    if items_plain:
        plain_texts = [it.clean_text for it in items_plain]
        res_map = tr.translate_many(plain_texts)
        for it in items_plain:
            tr_txt = res_map.get(it.clean_text) or it.clean_text
            if tr_txt != it.clean_text:
                changed += 1
            it.translated = tr_txt
        total_units += len(plain_texts)
    if items_seg:
        all_segments = []
        for it in items_seg:
            for seg in it.segments:
                if seg.get("type") == "text":
                    all_segments.append(seg["content"])
        total_units += len(all_segments)
        seg_map = tr.translate_many(all_segments) if all_segments else {}
        for orig, dst in seg_map.items():
            if dst and dst != orig:
                changed += 1
        for it in items_seg:
            rebuilt = []
            for seg in it.segments:
                if seg.get("type") == "text":
                    orig = seg["content"]
                    rebuilt.append({"type": "text", "content": seg_map.get(orig) or orig})
                else:
                    rebuilt.append(seg)
            it.translated = recompose_text(rebuilt)
    return changed, total_units


probe_home = base_home / "probe_google"
probe_home.mkdir(parents=True, exist_ok=True)
os.environ["HOME"] = str(probe_home)
os.environ["USERPROFILE"] = str(probe_home)
probe_tr = Translator(
    TranslatorConfig(
        backend="google",
        source_lang="en",
        target_lang="id",
        batch_size=10,
        translate_menu=False,
    )
)
probe_res = probe_tr.translate_many(["Accept the secret mission"])
fallback_reason = ""
if probe_res.get("Accept the secret mission", "") == "Accept the secret mission":
    selected_backend = "bing_turbo"
    fallback_reason = "google /m rate-limited 429"
    _run_backend("bing_turbo", "run_bing_turbo")
else:
    selected_backend = "google"
    changed, total_units = _run_backend("google", "run_google")
    if total_units and changed == 0:
        selected_backend = "bing_turbo"
        fallback_reason = "google batch returned 0 changes"
        _run_backend("bing_turbo", "run_bing_turbo")

patched = patch_data_files(game_root, items)
summary = {
    "backend": selected_backend,
    "fallback_reason": fallback_reason,
    "extracted": len(items),
    "segmented": len([it for it in items if getattr(it, "segments", None)]),
    "patched": patched,
}
print(json.dumps(summary))
"""


def _isolated_home_env(venv_dir: Path) -> dict[str, str]:
    """Return environment with HOME/USERPROFILE/APPDATA isolated inside venv_dir."""
    env = dict(os.environ)
    for key, sub in (
        ("APPDATA", "appdata"),
        ("LOCALAPPDATA", "localappdata"),
        ("HOME", "home"),
        ("USERPROFILE", "home"),
    ):
        target_dir = venv_dir / sub
        target_dir.mkdir(parents=True, exist_ok=True)
        env[key] = str(target_dir)
    return env


def _run_huchukato(repo_dir: Path, work_game: Path, venv_dir: Path) -> dict[str, Any]:
    t0 = time.perf_counter()
    deps = (
        "customtkinter>=5.2.0",
        "pillow>=10.0.0",
        "deep-translator>=1.11.0",
        "requests>=2.31.0",
        "httpx>=0.27.0",
    )
    try:
        py_exe = _create_isolated_venv(venv_dir, deps, timeout_sec=180)
    except (OSError, subprocess.SubprocessError) as exc:
        msg = getattr(exc, "stderr", None) or str(exc)
        return {
            "status": "failed",
            "error": f"Install failed: {msg[:260].strip()}",
            "elapsed_sec": round(time.perf_counter() - t0, 2),
        }

    driver_path = venv_dir / "run_huchukato.py"
    driver_path.write_text(_HUCHUKATO_DRIVER, encoding="utf-8")
    env = _isolated_home_env(venv_dir)
    env["BENCH_HUCH_HOME"] = str(venv_dir / "home")
    proc = subprocess.run(
        [str(py_exe), str(driver_path), str(repo_dir), str(work_game)],
        cwd=str(venv_dir),
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    if proc.returncode != 0:
        err_line = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        tail = " | ".join(err_line.splitlines()[-4:])
        return {
            "status": "failed",
            "error": tail[:300],
            "elapsed_sec": round(time.perf_counter() - t0, 2),
        }
    note = ""
    raw_lines = proc.stdout.strip().splitlines()
    if raw_lines:
        try:
            info = json.loads(raw_lines[-1])
            fb = f" ({info['fallback_reason']})" if info.get("fallback_reason") else ""
            backend_tag = info.get("backend", "google")
            note = (
                f"Backend `{backend_tag}`{fb}; "
                f"Extracted {info.get('extracted', 0)} items "
                f"({info.get('segmented', 0)} segmented), patched {info.get('patched', 0)}"
            )
        except json.JSONDecodeError:
            pass
    return {"status": "ok", "error": note, "elapsed_sec": round(time.perf_counter() - t0, 2)}


_LORDOFTURK_PIPELINE_DRIVER = r"""
import json, os, sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
repo_dir = Path(sys.argv[1])
game_root = Path(sys.argv[2])
sys.path.insert(0, str(repo_dir))

from PyQt6.QtCore import QCoreApplication
from src.core.translation_pipeline import TranslationPipeline

app = QCoreApplication([sys.argv[0]])
finished_events = []
settings = {
    "project_path": str(game_root),
    "source_lang": "en",
    "target_lang": "id",
    "engine": "google",
    "use_cache": False,
    "backup_enabled": False,
    "auto_wordwrap": True,
    "wordwrap_limit_standard": 50,
    "wordwrap_limit_portrait": 38,
    "translate_notes": False,
    "translate_comments": False,
    "translate_plugins_js": False,
    "use_glossary": False,
}
pipeline = TranslationPipeline(settings)
pipeline.finished.connect(lambda ok, msg: finished_events.append((ok, msg)))
pipeline.run()

if finished_events and not finished_events[-1][0]:
    sys.stderr.write(str(finished_events[-1][1]) + "\n")
    sys.exit(1)
print(json.dumps({"finished": finished_events[-1] if finished_events else [True, "done"]}))
"""


def _run_lordofturk(repo_dir: Path, work_game: Path, venv_dir: Path) -> dict[str, Any]:
    t0 = time.perf_counter()
    req_file = repo_dir / "requirements.txt"
    pkgs = ["-r", str(req_file)] if req_file.is_file() else ["PyQt6"]
    try:
        py_exe = _create_isolated_venv(venv_dir, pkgs, timeout_sec=300)
    except (OSError, subprocess.SubprocessError) as exc:
        msg = getattr(exc, "stderr", None) or str(exc)
        return {
            "status": "failed",
            "error": f"Install failed: {msg[:260].strip()}",
            "elapsed_sec": round(time.perf_counter() - t0, 2),
        }

    driver_path = venv_dir / "run_lordofturk.py"
    driver_path.write_text(_LORDOFTURK_PIPELINE_DRIVER, encoding="utf-8")
    env = _isolated_home_env(venv_dir)
    env["QT_QPA_PLATFORM"] = "offscreen"

    proc = subprocess.run(
        [str(py_exe), str(driver_path), str(repo_dir), str(work_game)],
        cwd=str(venv_dir),
        env=env,
        capture_output=True,
        text=True,
        timeout=240,
        check=False,
    )
    if proc.returncode != 0:
        err_line = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        tail = " | ".join(err_line.splitlines()[-4:])
        return {
            "status": "failed",
            "error": tail[:300],
            "elapsed_sec": round(time.perf_counter() - t0, 2),
        }
    return {
        "status": "ok",
        "error": "",
        "elapsed_sec": round(time.perf_counter() - t0, 2),
    }


def _create_offline_unsafe_baseline_copy(orig_game_dir: Path, dst_game_dir: Path) -> None:
    """Create a deterministic unsafe baseline folder copy for offline CI evaluator verification."""
    shutil.copytree(orig_game_dir, dst_game_dir)
    data_dir = dst_game_dir / "www" / "data"
    map_data = json.loads((data_dir / "Map001.json").read_text(encoding="utf-8-sig"))
    # Simulate typical unsafe translator defects: translate 655 JS trap, MapInfos, break escape.
    for ev in map_data.get("events", []):
        if not isinstance(ev, dict):
            continue
        if ev.get("name") == "LogicTraps":
            for cmd in ev["pages"][0]["list"]:
                if cmd.get("code") == 655:
                    cmd["parameters"][0] = (
                        "if ($gameSwitches.value(1)) { $gameVariables.setValue(2, 'Buka Wijen'); }"
                    )
        elif ev.get("name") == "bench_bm_001":
            ev["pages"][0]["list"][1]["parameters"][0] = (
                r"Berhenti, \N[1]! Apakah Anda membawa Ramuan Merah?"
            )
        elif ev.get("name") == "bench_bm_051":
            ev["pages"][0]["list"][1]["parameters"][0] = (
                "Ambil swafoto dengan gawai Anda sebelum mengirim surel!"
            )
    (data_dir / "Map001.json").write_text(
        json.dumps(map_data, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    map_infos = json.loads((data_dir / "MapInfos.json").read_text(encoding="utf-8-sig"))
    map_infos[1]["name"] = "Peta_Starfall_Terjemahan"
    (data_dir / "MapInfos.json").write_text(
        json.dumps(map_infos, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def _format_feature_matrix(tools: Sequence[dict[str, Any]]) -> list[str]:
    by_key = {t["key"]: t for t in tools}

    def _pct(key: str, metric: str) -> str | None:
        entry = by_key.get(key)
        if not entry or entry.get("status") != "ok":
            return None
        val = (entry.get("metrics") or {}).get(metric)
        return f"{val:.1f}%" if isinstance(val, (int, float)) else None

    def _score_cell(key: str, metric: str, full_label: str, partial_label: str) -> str:
        pct = _pct(key, metric)
        if pct is None:
            return "N/A (not run)"
        label = full_label if pct == "100.0%" else partial_label
        return f"{label} ({pct})"

    def _raw_guard_cell(key: str) -> str:
        pct = _pct(key, "forbidden_free_pct")
        return f"No ({pct} raw)" if pct is not None else "No"

    return [
        "",
        "## Feature Comparison Matrix",
        "",
        (
            "| Capability | `LokaRPG` `v0.2.1` | `huchukato/RPGM-Translator-Tool` | "
            "`Lord0fTurk/RPGMLocalizer` | `davide97l/rpgmaker-mv-translator` |"
        ),
        "|---|:---:|:---:|:---:|:---:|",
        (
            "| MV Logic Guard (`111`/`355`/`655`/`MapInfos`) | "
            f"{_score_cell('lokarpg', 'logic_safety_pct', 'Yes', 'Partial')} | "
            f"{_score_cell('huchukato', 'logic_safety_pct', 'Yes', 'Partial')} | "
            f"{_score_cell('lordofturk', 'logic_safety_pct', 'Yes', 'Partial')} | "
            f"{_score_cell('davide97l', 'logic_safety_pct', 'Staged subset', 'Partial')} |"
        ),
        (
            "| Yanfly Namebox & Escape Shield | "
            f"{_score_cell('lokarpg', 'escape_preservation_pct', 'Yes', 'Partial')} | "
            f"{_score_cell('huchukato', 'escape_preservation_pct', 'Yes', 'Partial')} | "
            f"{_score_cell('lordofturk', 'escape_preservation_pct', 'Yes', 'Partial')} | "
            f"{_score_cell('davide97l', 'escape_preservation_pct', 'Yes', 'Partial')} |"
        ),
        (
            "| Pixel-Width 4-Line Pagination (`Pillow`) | "
            f"{_score_cell('lokarpg', 'layout_safety_pct', 'Yes', 'Partial')} | "
            f"{_score_cell('huchukato', 'layout_safety_pct', 'No', 'No')} | "
            f"{_score_cell('lordofturk', 'layout_safety_pct', 'Char-wrap', 'Char-wrap')} | "
            f"{_score_cell('davide97l', 'layout_safety_pct', 'Char-wrap', 'Char-wrap')} |"
        ),
        (
            "| Indonesian Post-Edit & Forbidden Guard | "
            f"Yes (`-ku`/`-mu`, {_pct('lokarpg', 'forbidden_free_pct') or '100.0%'}) | "
            f"{_raw_guard_cell('huchukato')} | "
            f"{_raw_guard_cell('lordofturk')} | "
            f"{_raw_guard_cell('davide97l')} |"
        ),
        (
            "| Headless Python `3.11`-`3.13` CLI + Web UI | "
            "Yes (CLI + FastAPI UI) | GUI + Python API | PyQt6 (offscreen Qt) | "
            "CLI (`legacy-cgi` req) |"
        ),
        (
            "| Free Mode (`$0`) + BYOK / Ollama AI Mode | "
            "Yes (`clients5` + BYOK/Ollama) | Yes (Google/Bing + LLM) | "
            "Yes (Google + LLM) | Free only (`googletrans`) |"
        ),
    ]


def _format_real_tools_report_md(
    payload: dict[str, Any],
    *,
    decoded_judge_md: str = "",
) -> str:
    lines = [
        "# EN->ID Head-to-Head Real-Tool Benchmark Report (`LokaRPG` v0.2.1)",
        "",
        f"- **Generated (UTC)**: `{payload['generated_utc']}`",
        f"- **Execution Mode**: `{payload['mode']}`",
        (
            "- **Fixture Game**: `benchmarks/mv_bench_game/` "
            f"(`{payload['total_items']}` curated lines + `111`/`355`/`655`/`356`/`108` "
            "logic traps, `MapInfos.json`, `MPP_ChoiceEX`, Yanfly nameboxes, >4-line boxes)"
        ),
        (
            "- **Reproduce Locally**: `python benchmarks/run_real_tools_benchmark.py` "
            "(or `--offline` for CI smoke check)"
        ),
        "",
        "## Real-Tool Head-to-Head Comparison",
        "",
        (
            "| Tool / Pipeline | GitHub / Commit | Coverage | Logic & `MapInfos` Safety | "
            "Escape & Namebox Preservation | Layout & 4-Line Safety | "
            "Forbidden Word/Format Free | Naturalness (`chrF`) | Notes |"
        ),
        "|---|---|---:|---:|---:|---:|---:|---:|---|",
    ]
    for t in payload["tools"]:
        sha_disp = t["commit"][:8] if t["commit"] not in ("local", "offline", "") else t["commit"]
        repo_cell = f"[{t['name']}]({t['url']}) (`{sha_disp}`)" if t.get("url") else t["name"]
        if t["status"] != "ok":
            lines.append(
                f"| {repo_cell} | `{sha_disp}` | N/A | N/A | N/A | N/A | N/A | N/A | "
                f"Failed (`{_format_md_code_cell(t['error'])}`) |"
            )
            continue
        m = t["metrics"]
        logic_cell = (
            f"{m['logic_safety_pct']:.1f}%"
            if m["logic_safety_pct"] is not None
            else "N/A (text-only)"
        )
        note = t["error"] or "Ran cleanly headlessly"
        layout_cell = (
            f"{m['layout_safety_pct']:.1f}%"
            if m["layout_safety_pct"] is not None
            else "N/A (text-only)"
        )
        lines.append(
            f"| {repo_cell} | `{sha_disp}` | {m['coverage_pct']:.1f}% | "
            f"{logic_cell} | {m['escape_preservation_pct']:.1f}% | "
            f"{layout_cell} | {m['forbidden_free_pct']:.1f}% | "
            f"{m['chrf']:.2f} | {note} |"
        )

    lines.extend(
        [
            "",
            "## Side-by-Side Output Samples (`www/data/`)",
            "",
            "| Kategori | Sumber (`EN`) | LokaRPG v0.2.1 (Mode Gratis) |",
            "|---|---|---|",
        ]
    )
    for sample in payload["samples"]:
        lines.append(
            f"| `{sample['category']}` | {_format_md_code_cell(sample['source_en'])} | "
            f"{_format_md_code_cell(sample['lokarpg'])} |"
        )
    lines.extend(_format_feature_matrix(payload["tools"]))
    lines.extend(
        [
            "",
            "## Blind LLM-as-a-Judge Pack",
            "",
            (
                "To score Indonesian naturalness without brand bias, run "
                "`python benchmarks/run_real_tools_benchmark.py --export-judge-pack` "
                "(or `python benchmarks/export_judge_pack.py`) to export "
                "[`blind_judge_pack.md`](blind_judge_pack.md) (30 shuffled `System A/B/C` items "
                "ready for Gemini Web) and [`blind_judge_key.json`](blind_judge_key.json)."
            ),
            "",
        ]
    )
    if decoded_judge_md:
        lines.extend([decoded_judge_md.rstrip(), ""])
    return "\n".join(lines)


def _rmtree_force(path: Path) -> None:
    """Recursively remove a tree, clearing Windows read-only attributes."""
    if not path.exists():
        return

    def _clear_readonly(func: Any, target: str, _exc: Any) -> None:
        try:
            os.chmod(target, stat.S_IWRITE)
            func(target)
        except OSError:
            pass

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_clear_readonly)
    else:
        shutil.rmtree(path, onerror=_clear_readonly)


def run_real_tools_benchmark(
    *,
    dataset_path: Path = DEFAULT_DATASET_PATH,
    mv_bench_game: Path = DEFAULT_MV_BENCH_GAME,
    offline: bool = False,
    output_dir: Path | None = None,
    export_judge_pack: bool = False,
    no_lingua: bool | None = None,
) -> dict[str, Any]:
    """Run LokaRPG v0.2.1 vs cloned GitHub RPG Maker MV translators on mv_bench_game."""
    eff_no_lingua = True if (offline or no_lingua is None) else bool(no_lingua)
    dataset = json.loads(dataset_path.read_text(encoding="utf-8"))
    tmp_root = Path(tempfile.mkdtemp(prefix="lokarpg_bench_"))
    tools_results: list[dict[str, Any]] = []
    tool_outputs: dict[str, dict[str, str]] = {}

    try:
        # 1. Run LokaRPG v0.2.1 on a clean copy of mv_bench_game.
        loka_game = tmp_root / "game_lokarpg"
        shutil.copytree(mv_bench_game, loka_game)
        loka_elapsed = asyncio.run(_run_lokarpg_on_game(loka_game, offline=offline))
        loka_metrics, loka_outs = evaluate_game_folder(
            mv_bench_game, loka_game, dataset, force_no_lingua=eff_no_lingua
        )
        tool_outputs["lokarpg"] = loka_outs
        tools_results.append(
            {
                "key": "lokarpg",
                "name": "**`LokaRPG` v0.2.1 (Mode Gratis)**",
                "url": "https://github.com/isyanpcr/LokaRPG",
                "commit": "0.2.1",
                "status": "ok",
                "error": "",
                "elapsed_sec": round(loka_elapsed, 2),
                "metrics": loka_metrics,
            }
        )

        # 2. Run Raw Google Translate (clients5) on the exact same 80 items.
        raw_outs, raw_elapsed = asyncio.run(
            _run_raw_google(
                dataset,
                transport=_create_offline_transport() if offline else None,
                offline=offline,
            )
        )
        raw_metrics, raw_eval_outs = evaluate_text_outputs(
            mv_bench_game, raw_outs, dataset, force_no_lingua=eff_no_lingua
        )
        tool_outputs["raw_google"] = raw_eval_outs
        tools_results.append(
            {
                "key": "raw_google",
                "name": "Raw Google Translate (`clients5`)",
                "url": "",
                "commit": "text-only",
                "status": "ok",
                "error": "Direct string-only MT baseline (no JSON parser or Pillow layout)",
                "elapsed_sec": round(raw_elapsed, 2),
                "metrics": raw_metrics,
            }
        )

        if offline:
            base_game = tmp_root / "game_unsafe_baseline"
            _create_offline_unsafe_baseline_copy(mv_bench_game, base_game)
            base_metrics, base_outs = evaluate_game_folder(
                mv_bench_game, base_game, dataset, force_no_lingua=eff_no_lingua
            )
            tool_outputs["unsafe_baseline"] = base_outs
            tools_results.append(
                {
                    "key": "unsafe_baseline",
                    "name": "Unsafe JSON Translator (Offline Simulation)",
                    "url": "",
                    "commit": "offline",
                    "status": "ok",
                    "error": "Simulated unsafe script/MapInfos/calque defects",
                    "elapsed_sec": 0.01,
                    "metrics": base_metrics,
                }
            )
        else:
            runners = {
                "davide97l": _run_davide97l,
                "huchukato": _run_huchukato,
                "lordofturk": _run_lordofturk,
            }
            for repo_info in _EXTERNAL_REPOS:
                key = repo_info["key"]
                repo_dir = tmp_root / f"repo_{key}"
                venv_dir = tmp_root / f"venv_{key}"
                work_game = tmp_root / f"game_{key}"
                shutil.copytree(mv_bench_game, work_game)

                clone_proc = subprocess.run(
                    ["git", "clone", "--depth", "1", repo_info["url"], str(repo_dir)],
                    capture_output=True,
                    text=True,
                    timeout=90,
                    check=False,
                )
                if clone_proc.returncode != 0:
                    tools_results.append(
                        {
                            "key": key,
                            "name": repo_info["name"],
                            "url": repo_info["url"],
                            "commit": "unavailable",
                            "status": "failed",
                            "error": f"git clone failed: {clone_proc.stderr[:200].strip()}",
                            "elapsed_sec": 0.0,
                            "metrics": None,
                        }
                    )
                    continue

                sha = subprocess.check_output(
                    ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
                    text=True,
                ).strip()
                run_res = runners[key](repo_dir, work_game, venv_dir)
                if run_res.get("error"):
                    run_res["error"] = _sanitize_runtime_paths(
                        run_res["error"],
                        (tmp_root, venv_dir, repo_dir, work_game),
                    )
                metrics = None
                if run_res["status"] == "ok":
                    metrics, ext_outs = evaluate_game_folder(
                        mv_bench_game, work_game, dataset, force_no_lingua=eff_no_lingua
                    )
                    tool_outputs[key] = ext_outs
                tools_results.append(
                    {
                        "key": key,
                        "name": repo_info["name"],
                        "url": repo_info["url"],
                        "commit": sha,
                        "status": run_res["status"],
                        "error": run_res["error"],
                        "elapsed_sec": run_res["elapsed_sec"],
                        "metrics": metrics,
                    }
                )
    finally:
        _rmtree_force(tmp_root)

    rows_by_id = {row["id"]: row for row in dataset}
    sample_ids = ("bm_001", "bm_015", "bm_037", "bm_051", "bm_061", "bm_074")
    samples = [
        {
            "id": sid,
            "category": rows_by_id[sid]["category"],
            "source_en": rows_by_id[sid]["source_en"],
            "lokarpg": loka_outs.get(sid, ""),
            "reference_id": rows_by_id[sid]["reference_id"],
        }
        for sid in sample_ids
    ]

    payload = {
        "version": "0.2.1",
        "scoring_policy_version": "2.0.0",
        "dataset_version": dataset_path.name,
        "lingua_enabled": not eff_no_lingua,
        "qa_mode": "deterministic_no_lingua" if eff_no_lingua else "full_with_lingua",
        "layout_evaluation_scope": "structured_pipelines_only",
        "baseline_prompt_policy": "direct_unshielded_mt_no_postedit",
        "generated_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "mode": "offline" if offline else "live",
        "total_items": len(dataset),
        "tools": tools_results,
        "samples": samples,
    }
    target_dir = output_dir or BENCHMARK_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    (target_dir / "results.json").write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    if export_judge_pack:
        export_blind_judge_pack(
            dataset=dataset,
            tool_outputs=tool_outputs,
            output_dir=target_dir,
            dataset_version=dataset_path.name,
            no_lingua=eff_no_lingua,
        )
    decoded_judge_md = ""
    scores_path = target_dir / "blind_judge_scores.json"
    round1_key = target_dir / "blind_judge_key_round1.json"
    key_path = round1_key if round1_key.is_file() else (target_dir / "blind_judge_key.json")
    if scores_path.is_file() and key_path.is_file():
        key_payload = json.loads(key_path.read_text(encoding="utf-8"))
        scores_payload = json.loads(scores_path.read_text(encoding="utf-8"))
        decoded_judge_md = format_decoded_judge_markdown(
            decode_judge_scores(scores_payload, key_payload),
            key_payload,
            key_filename=key_path.name,
        )
    report_file = target_dir / "REPORT.md"
    report_file.write_text(
        _format_real_tools_report_md(payload, decoded_judge_md=decoded_judge_md),
        encoding="utf-8",
    )
    return payload


class MissingBenchmarkAPIKeyError(RuntimeError):
    """Raised when live hybrid/ai benchmark cannot find an API key."""


def _resolve_benchmark_api_key(provider: AIProviderKind) -> SecretStr | None:
    """Read API key from provider env vars (GEMINI_API_KEY first), falling back to keyring."""
    if provider == "ollama":
        return None
    for env_name in ENV_KEY_BY_PROVIDER.get(provider, ()):
        raw = os.environ.get(env_name, "").strip()
        if raw:
            return SecretStr(raw)
    return CredentialStore().get_key(provider)


def _parse_modes_arg(raw_modes: Sequence[str] | None) -> tuple[BenchmarkMode, ...]:
    if not raw_modes:
        return _DEFAULT_V030_MODES
    picked: list[BenchmarkMode] = []
    for token in raw_modes:
        for part in token.split(","):
            cleaned = part.strip().lower()
            if not cleaned:
                continue
            if cleaned not in _VALID_MODES:
                raise ValueError(
                    f"Unknown mode {cleaned!r}; expected any of {', '.join(_VALID_MODES)}"
                )
            mode_val: BenchmarkMode = cleaned  # type: ignore[assignment]
            if mode_val not in picked:
                picked.append(mode_val)
    if not picked:
        raise ValueError("At least one mode (free, hybrid, ai, raw_ai) must be specified")
    return tuple(picked)


def _create_offline_benchmark_transport() -> httpx.MockTransport:
    """Deterministic HTTP mock for --offline 3-mode smoke checks (no external network)."""
    free_transport = _create_offline_transport()

    async def _handle(request: httpx.Request) -> httpx.Response:
        if request.url.host in {"clients5.google.com", "translate.googleapis.com"}:
            return free_transport.handle_request(request)
        body = json.loads(request.content.decode("utf-8"))
        sys_text = body.get("systemInstruction", {}).get("parts", [{}])[0].get("text", "")
        if "localization director" in sys_text:
            prof_payload = {
                "genre_and_tone": "Fantasi Netral",
                "default_casualness_tier": "tier_2_santai_natural",
                "genre_guard": "Natural Indonesian RPG dialogue",
                "pronoun_entries": [],
                "glossary_entries": [],
            }
            content_str = json.dumps(prof_payload)
        else:
            user_text = body.get("contents", [{}])[0].get("parts", [{}])[0].get("text", "")
            items_block = user_text.split("TARGET ITEMS TO TRANSLATE:\n", 1)[-1]
            rows = [
                json.loads(line)
                for line in items_block.splitlines()
                if line.strip().startswith("{")
            ]
            trans = [
                {
                    "id": r["id"],
                    "text": _offline_translate_plain(r["text"], corrupt_unshielded=False),
                }
                for r in rows
            ]
            content_str = json.dumps({"translations": trans})
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": content_str}]}}]},
        )

    return httpx.MockTransport(_handle)


async def _run_lokarpg_v030_mode(
    game_dir: Path,
    *,
    mode: TranslationMode,
    cache_db_path: Path,
    profile_path: Path,
    provider: AIProviderKind,
    model_id: str,
    api_key: SecretStr | None,
    register: RegisterKind | None,
    offline: bool,
) -> tuple[float, dict[str, Any]]:
    """Execute one LokaRPG v0.3.0 mode against a clean game copy with isolated cache.db."""
    t0 = time.perf_counter()
    profile = inspect_project(game_dir)
    parsed = extract_project(profile)
    items = translation_items_from_parsed(parsed)
    transport = _create_offline_benchmark_transport() if offline else None
    ai_telemetry = BackendTelemetry()
    free_register: RegisterKind = register or "santai"

    stats: dict[str, Any] = {
        "mode": mode,
        "provider": "google_free" if mode == "free" else provider,
        "model_id": "clients5+gtx" if mode == "free" else model_id,
        "ai_requests": 0,
        "rate_limit_429_count": 0,
        "retry_count": 0,
        "batch_retries": 0,
        "free_units": 0,
        "ai_units": 0,
        "skipped_units": 0,
        "quarantined_units": 0,
    }

    cache_db_path.parent.mkdir(parents=True, exist_ok=True)
    with TranslationCache(cache_db_path) as cache:
        results_by_unit: dict[str, TranslatedItemResult] = {}
        if mode == "free":
            stats["free_units"] = len(items)
            if offline:
                free_clock, free_sleep = _make_offline_virtual_clock_and_sleep()
                free_limiter: AsyncRateLimiter | None = AsyncRateLimiter(
                    min_delay=0.0,
                    max_delay=0.0,
                    sleep_fn=free_sleep,
                    clock=free_clock,
                )
            else:
                free_clock, free_sleep = time.monotonic, asyncio.sleep
                free_limiter = None
            async with FreeGoogleTranslator(
                cache=cache,
                transport=transport,
                rate_limiter=free_limiter,
                sleep_fn=free_sleep,
                clock=free_clock,
                post_editor=PostEditor(default_register=free_register),
                style_guide_hash=hash_source_text(f"register={free_register}"),
                max_rate_limit_retries=3,
                request_timeout=20.0,
            ) as free_tr:
                batch_res = await free_tr.translate_batch(items)
                results_by_unit = {r.unit_id: r for r in batch_res.results}
                stats["quarantined_units"] = sum(1 for r in batch_res.results if r.quarantined)
        else:
            ai_cfg = AIProviderConfig(
                provider=provider,
                model_id=model_id,
                api_key=api_key,
            )
            if offline:
                pacer_clock, pacer_sleep = _make_offline_virtual_clock_and_sleep()
                shared_pacer = build_token_bucket_pacer(
                    ai_cfg,
                    sleep_fn=pacer_sleep,
                    clock=pacer_clock,
                )
            else:
                shared_pacer = build_token_bucket_pacer(ai_cfg)
            if mode == "hybrid":
                free_sub: list[TranslationItem] = []
                ai_sub: list[TranslationItem] = []
                for it in items:
                    if normalize_for_translation(it.source_text, bucket=it.bucket).skip_translation:
                        stats["skipped_units"] += 1
                        results_by_unit[it.unit_id] = TranslatedItemResult(
                            unit_id=it.unit_id,
                            source_text=it.source_text,
                            translated_text=it.source_text,
                            origin="draft_mt",
                        )
                    elif classify_hybrid_route(it) == "free":
                        free_sub.append(it)
                    else:
                        ai_sub.append(it)
                stats["free_units"] = len(free_sub)
                stats["ai_units"] = len(ai_sub)
            else:
                ai_sub = list(items)
                free_sub = []
                stats["ai_units"] = len(ai_sub)

            style_profile = None
            if ai_sub:
                async with AIClient(
                    ai_cfg,
                    transport=transport,
                    pacer=shared_pacer,
                    telemetry=ai_telemetry,
                ) as prof_client:
                    profiler = GameStyleProfiler(ai_cfg, client=prof_client)
                    style_profile = await profiler.profile_project(parsed)
                profile_path.parent.mkdir(parents=True, exist_ok=True)
                style_profile.save_yaml(profile_path)

            if free_sub:
                if offline:
                    sub_clock, sub_sleep = _make_offline_virtual_clock_and_sleep()
                    sub_limiter: AsyncRateLimiter | None = AsyncRateLimiter(
                        min_delay=0.0,
                        max_delay=0.0,
                        sleep_fn=sub_sleep,
                        clock=sub_clock,
                    )
                else:
                    sub_clock, sub_sleep = time.monotonic, asyncio.sleep
                    sub_limiter = None
                async with FreeGoogleTranslator(
                    cache=cache,
                    transport=transport,
                    rate_limiter=sub_limiter,
                    sleep_fn=sub_sleep,
                    clock=sub_clock,
                    post_editor=PostEditor(default_register=free_register),
                    style_guide_hash=hash_source_text(f"register={free_register}"),
                    max_rate_limit_retries=3,
                    request_timeout=20.0,
                ) as free_tr:
                    free_res = await free_tr.translate_batch(free_sub)
                    for r in free_res.results:
                        results_by_unit[r.unit_id] = r
                        if r.quarantined:
                            stats["quarantined_units"] += 1

            if ai_sub:
                async with AITranslator(
                    ai_cfg,
                    style_profile=style_profile,
                    cache=cache,
                    transport=transport,
                    pacer=shared_pacer,
                    register=register,
                    telemetry=ai_telemetry,
                ) as ai_tr:
                    ai_res = await ai_tr.translate_batch(ai_sub, context_items=items)
                    stats["batch_retries"] = int(ai_res.stats.get("retries", 0))
                    for r in ai_res.results:
                        results_by_unit[r.unit_id] = r
                        if r.quarantined:
                            stats["quarantined_units"] += 1

    stats["ai_requests"] = ai_telemetry.requests_count
    stats["rate_limit_429_count"] = ai_telemetry.rate_limit_429_count
    stats["retry_count"] = ai_telemetry.retry_count
    translations = {
        uid: r.translated_text
        for uid, r in results_by_unit.items()
        if not r.quarantined and r.translated_text
    }
    plan = apply_layout(parsed, translations)
    inject_project(
        parsed,
        plan.translations,
        output_data_dir=profile.data_dir,
        translate_system=True,
        paginated_blocks=plan.paginated_blocks,
    )
    return max(1e-6, time.perf_counter() - t0), stats


_RAW_AI_BATCH_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "translations": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "text": {"type": "string"},
                },
                "required": ["id", "text"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["translations"],
    "additionalProperties": False,
}


async def _run_raw_ai_v030_mode(
    mv_bench_game: Path,
    dataset: Sequence[dict[str, Any]],
    *,
    provider: AIProviderKind,
    model_id: str,
    api_key: SecretStr | None,
    offline: bool,
    batch_size: int = 40,
    force_no_lingua: bool = True,
) -> tuple[float, dict[str, Any], dict[str, Any], dict[str, str]]:
    """Run direct unshielded LLM calls in 1-2 simple batches without LokaRPG pipelines."""
    t0 = time.perf_counter()
    transport = _create_offline_benchmark_transport() if offline else None
    ai_cfg = AIProviderConfig(provider=provider, model_id=model_id, api_key=api_key)
    ai_telemetry = BackendTelemetry()
    system_prompt = (
        "Translate the following English RPG Maker MV texts into natural Indonesian. "
        'Return ONLY valid JSON matching {"translations": [{"id": "...", "text": "..."}]} '
        "and keep each id verbatim."
    )
    use_schema = provider in ("gemini", "ollama", "openrouter")
    schema = _RAW_AI_BATCH_SCHEMA if use_schema else None
    outputs_map: dict[str, str] = {}

    raw_pacer = None
    if offline:
        raw_clock, raw_sleep = _make_offline_virtual_clock_and_sleep()
        raw_pacer = build_token_bucket_pacer(ai_cfg, sleep_fn=raw_sleep, clock=raw_clock)

    async with AIClient(
        ai_cfg,
        transport=transport,
        pacer=raw_pacer,
        telemetry=ai_telemetry,
    ) as client:
        for start in range(0, len(dataset), max(1, batch_size)):
            chunk = dataset[start : start + max(1, batch_size)]
            user_prompt = "\n".join(
                json.dumps({"id": row["id"], "text": row["source_en"]}, ensure_ascii=False)
                for row in chunk
            )
            res = await client.complete(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                stage="translator",
                json_schema=schema,
                schema_name="raw_ai_translations",
            )
            if not res.refused:
                try:
                    parsed_obj = json.loads(strip_code_fences(res.text))
                    for item in parsed_obj.get("translations", []):
                        if (
                            isinstance(item, dict)
                            and item.get("id")
                            and isinstance(item.get("text"), str)
                        ):
                            outputs_map[str(item["id"])] = item["text"]
                except (ValueError, TypeError, AttributeError):
                    pass

    for row in dataset:
        outputs_map.setdefault(str(row["id"]), str(row["source_en"]))

    metrics, eval_outs = evaluate_text_outputs(
        mv_bench_game, outputs_map, dataset, force_no_lingua=force_no_lingua
    )
    elapsed = max(1e-6, time.perf_counter() - t0)
    run_stats: dict[str, Any] = {
        "mode": "raw_ai",
        "provider": provider,
        "model_id": model_id,
        "ai_requests": ai_telemetry.requests_count,
        "rate_limit_429_count": ai_telemetry.rate_limit_429_count,
        "retry_count": ai_telemetry.retry_count,
        "batch_retries": 0,
        "free_units": 0,
        "ai_units": len(dataset),
        "skipped_units": 0,
        "quarantined_units": 0,
    }
    return elapsed, run_stats, metrics, eval_outs


def _load_stored_competitor_rows(results_path: Path) -> list[dict[str, Any]]:
    if not results_path.is_file():
        return []
    try:
        saved = json.loads(results_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    by_key = {
        entry.get("key"): entry
        for entry in saved.get("tools", [])
        if isinstance(entry, dict) and entry.get("status") == "ok"
    }
    rows: list[dict[str, Any]] = []
    if "raw_google" in by_key:
        copied = dict(by_key["raw_google"])
        copied["name"] = "Raw Google Translate (`clients5`, baseline tersimpan)"
        copied["stored_baseline"] = True
        copied["ai_requests"] = 0
        if isinstance(copied.get("metrics"), dict):
            copied_metrics = dict(copied["metrics"])
            copied_metrics["layout_safety_pct"] = None
            copied["metrics"] = copied_metrics
        rows.append(copied)
    for key in ("huchukato", "lordofturk", "davide97l"):
        if key in by_key:
            copied = dict(by_key[key])
            copied["name"] = f"{copied['name']} (baseline tersimpan)"
            copied["stored_baseline"] = True
            copied.setdefault("ai_requests", None)
            rows.append(copied)
    return rows


def _format_v030_summary_table(tools: Sequence[dict[str, Any]]) -> list[str]:
    lines = [
        (
            "| Tool / Pipeline | Coverage | Logic & `MapInfos` | Escape & Namebox | "
            "Layout 4-Line | Forbidden Free | `chrF` | Waktu | Request AI |"
        ),
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for entry in tools:
        name = entry["name"]
        if entry["status"] != "ok" or not entry.get("metrics"):
            lines.append(f"| {name} | N/A | N/A | N/A | N/A | N/A | N/A | N/A | N/A |")
            continue
        m = entry["metrics"]
        logic_cell = (
            f"{m['logic_safety_pct']:.1f}%"
            if m["logic_safety_pct"] is not None
            else "N/A (`text-only`)"
        )
        req_val = entry.get("ai_requests")
        req_cell = str(req_val) if req_val is not None else "N/A"
        elapsed_val = entry.get("elapsed_sec")
        time_cell = f"{elapsed_val:.2f}s" if isinstance(elapsed_val, (int, float)) else "N/A"
        layout_cell = (
            f"{m['layout_safety_pct']:.1f}%"
            if m["layout_safety_pct"] is not None
            else "N/A (`text-only`)"
        )
        lines.append(
            f"| {name} | {m['coverage_pct']:.1f}% | {logic_cell} | "
            f"{m['escape_preservation_pct']:.1f}% | {layout_cell} | "
            f"{m['forbidden_free_pct']:.1f}% | {m['chrf']:.2f} | {time_cell} | {req_cell} |"
        )
    return lines


def _format_v030_report_md(payload: dict[str, Any]) -> str:
    has_raw_ai = "raw_ai" in payload.get("modes", ()) or any(
        s.get("raw_ai") for s in payload.get("samples", ())
    )
    sample_header = (
        "| Kategori | Sumber (`EN`) | Mode Gratis | Mode Hybrid | Mode AI Penuh | Raw AI |"
        if has_raw_ai
        else "| Kategori | Sumber (`EN`) | Mode Gratis | Mode Hybrid | Mode AI Penuh |"
    )
    sample_sep = "|---|---|---|---|---|---|" if has_raw_ai else "|---|---|---|---|---|"
    lines = [
        f"# EN->ID Benchmark Report (`LokaRPG` v{payload['version']})",
        "",
        f"- **Generated (UTC)**: `{payload['generated_utc']}`",
        f"- **Execution Mode**: `{payload['mode']}`",
        f"- **Provider / Model**: `{payload['provider']}` / `{payload['model_id']}`",
        f"- **Modes Evaluated**: `{', '.join(payload['modes'])}` (isolated `cache.db` per mode)",
        (
            f"- **Fixture Game**: `benchmarks/mv_bench_game/` "
            f"(`{payload['total_items']}` curated lines)"
        ),
        "",
        "## Objective Metrics Summary",
        "",
        *_format_v030_summary_table(payload["tools"]),
        "",
        "## Side-by-Side Output Samples",
        "",
        sample_header,
        sample_sep,
    ]
    for sample in payload["samples"]:
        row_line = (
            f"| `{sample['category']}` | {_format_md_code_cell(sample['source_en'])} | "
            f"{_format_md_code_cell(sample.get('lokarpg_v030_free', ''))} | "
            f"{_format_md_code_cell(sample.get('lokarpg_v030_hybrid', ''))} | "
            f"{_format_md_code_cell(sample.get('lokarpg_v030_ai', ''))} |"
        )
        if has_raw_ai:
            row_line += f" {_format_md_code_cell(sample.get('raw_ai', ''))} |"
        lines.append(row_line)
    lines.extend(
        [
            "",
            "## Blind LLM-as-a-Judge Pack",
            "",
            (f"- **Pack (`30` items, shuffled A/B/C/D)**: `{payload['judge_pack_path']}`"),
            f"- **Decoding Key**: `{payload['judge_key_path']}`",
            "",
        ]
    )
    return "\n".join(lines)


def run_v030_benchmark(
    *,
    modes: Sequence[BenchmarkMode] = _DEFAULT_V030_MODES,
    provider: AIProviderKind = DEFAULT_V030_PROVIDER,
    model_id: str | None = None,
    register: RegisterKind | None = None,
    dataset_path: Path = DEFAULT_DATASET_PATH,
    mv_bench_game: Path = DEFAULT_MV_BENCH_GAME,
    output_dir: Path | None = None,
    offline: bool = False,
    include_competitors: bool = False,
    seed: int = 42,
    judge_count: int = 30,
    no_lingua: bool | None = None,
) -> dict[str, Any]:
    """Run LokaRPG v0.3.0 modes in isolation and export a 30-item blind judge pack."""
    eff_no_lingua = True if (offline or no_lingua is None) else bool(no_lingua)
    eff_model = model_id or DEFAULT_MODEL_BY_PROVIDER[provider]
    needs_ai = any(m in ("hybrid", "ai", "raw_ai") for m in modes)
    api_key: SecretStr | None = None
    if needs_ai and not offline:
        api_key = _resolve_benchmark_api_key(provider)
        if provider != "ollama" and api_key is None:
            env_hints = ", ".join(ENV_KEY_BY_PROVIDER.get(provider, ()))
            raise MissingBenchmarkAPIKeyError(
                f"API key untuk provider '{provider}' tidak ditemukan di environment variable "
                f"({env_hints}) maupun keyring LokaRPG. "
                "Set GEMINI_API_KEY terlebih dahulu atau jalankan '--modes free'."
            )

    dataset = json.loads(dataset_path.read_text(encoding="utf-8"))
    target_dir = output_dir or DEFAULT_V030_OUTPUT_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    tmp_root = Path(tempfile.mkdtemp(prefix="lokarpg_v030_bench_"))

    tools_results: list[dict[str, Any]] = []
    tool_outputs: dict[str, dict[str, str]] = {}
    pinned_ids: list[str] | None = None

    try:
        for mode in modes:
            key_id, disp_name = _V030_MODE_LABELS[mode]
            if mode == "raw_ai":
                elapsed, run_stats, metrics, outs = asyncio.run(
                    _run_raw_ai_v030_mode(
                        mv_bench_game,
                        dataset,
                        provider=provider,
                        model_id=eff_model,
                        api_key=api_key,
                        offline=offline,
                        force_no_lingua=eff_no_lingua,
                    )
                )
                tool_outputs[key_id] = outs
                tools_results.append(
                    {
                        "key": key_id,
                        "name": disp_name,
                        "url": "",
                        "commit": "text-only",
                        "status": "ok",
                        "error": (
                            "Direct unshielded LLM baseline (no Shield, Glossary, Layout, or QA)"
                        ),
                        "elapsed_sec": round(elapsed, 2),
                        "ai_requests": run_stats["ai_requests"],
                        "run_stats": run_stats,
                        "metrics": metrics,
                    }
                )
                continue
            work_game = tmp_root / f"game_{mode}"
            work_cache = tmp_root / f"cache_{mode}"
            shutil.copytree(mv_bench_game, work_game)
            elapsed, run_stats = asyncio.run(
                _run_lokarpg_v030_mode(
                    work_game,
                    mode=mode,
                    cache_db_path=work_cache / "cache.db",
                    profile_path=work_cache / "style_profile.yaml",
                    provider=provider,
                    model_id=eff_model,
                    api_key=api_key,
                    register=register,
                    offline=offline,
                )
            )
            metrics, outs = evaluate_game_folder(
                mv_bench_game, work_game, dataset, force_no_lingua=eff_no_lingua
            )
            tool_outputs[key_id] = outs
            tools_results.append(
                {
                    "key": key_id,
                    "name": disp_name,
                    "url": "https://github.com/isyanpcr/LokaRPG",
                    "commit": _LOKARPG_VERSION,
                    "status": "ok",
                    "error": "",
                    "elapsed_sec": round(elapsed, 2),
                    "ai_requests": run_stats["ai_requests"],
                    "run_stats": run_stats,
                    "metrics": metrics,
                }
            )

        if include_competitors:
            raw_outs, raw_elapsed = asyncio.run(
                _run_raw_google(
                    dataset,
                    transport=_create_offline_transport() if offline else None,
                    offline=offline,
                )
            )
            raw_metrics, raw_eval_outs = evaluate_text_outputs(
                mv_bench_game, raw_outs, dataset, force_no_lingua=eff_no_lingua
            )
            tool_outputs["raw_google"] = raw_eval_outs
            tools_results.append(
                {
                    "key": "raw_google",
                    "name": "Raw Google Translate (`clients5`)",
                    "url": "",
                    "commit": "text-only",
                    "status": "ok",
                    "error": "Direct string-only MT baseline (no JSON parser or Pillow layout)",
                    "elapsed_sec": round(raw_elapsed, 2),
                    "ai_requests": 0,
                    "metrics": raw_metrics,
                }
            )
            if not offline:
                runners = {
                    "davide97l": _run_davide97l,
                    "huchukato": _run_huchukato,
                    "lordofturk": _run_lordofturk,
                }
                for repo_info in _EXTERNAL_REPOS:
                    key = repo_info["key"]
                    repo_dir = tmp_root / f"repo_{key}"
                    venv_dir = tmp_root / f"venv_{key}"
                    work_game = tmp_root / f"game_{key}"
                    shutil.copytree(mv_bench_game, work_game)
                    clone_proc = subprocess.run(
                        ["git", "clone", "--depth", "1", repo_info["url"], str(repo_dir)],
                        capture_output=True,
                        text=True,
                        timeout=90,
                        check=False,
                    )
                    if clone_proc.returncode != 0:
                        tools_results.append(
                            {
                                "key": key,
                                "name": repo_info["name"],
                                "url": repo_info["url"],
                                "commit": "unavailable",
                                "status": "failed",
                                "error": f"git clone failed: {clone_proc.stderr[:200].strip()}",
                                "elapsed_sec": 0.0,
                                "ai_requests": None,
                                "metrics": None,
                            }
                        )
                        continue
                    sha = subprocess.check_output(
                        ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
                        text=True,
                    ).strip()
                    run_res = runners[key](repo_dir, work_game, venv_dir)
                    if run_res.get("error"):
                        run_res["error"] = _sanitize_runtime_paths(
                            run_res["error"],
                            (tmp_root, venv_dir, repo_dir, work_game),
                        )
                    metrics = None
                    if run_res["status"] == "ok":
                        metrics, _ = evaluate_game_folder(
                            mv_bench_game, work_game, dataset, force_no_lingua=eff_no_lingua
                        )
                    tools_results.append(
                        {
                            "key": key,
                            "name": repo_info["name"],
                            "url": repo_info["url"],
                            "commit": sha,
                            "status": run_res["status"],
                            "error": run_res["error"],
                            "elapsed_sec": run_res["elapsed_sec"],
                            "ai_requests": None,
                            "metrics": metrics,
                        }
                    )
        else:
            if offline:
                raw_outs, _ = asyncio.run(
                    _run_raw_google(
                        dataset,
                        transport=_create_offline_transport(),
                        offline=True,
                    )
                )
                _, raw_eval_outs = evaluate_text_outputs(
                    mv_bench_game, raw_outs, dataset, force_no_lingua=eff_no_lingua
                )
                tool_outputs["raw_google"] = raw_eval_outs
            else:
                raw_baseline, baseline_ids = load_raw_google_baseline_from_pack()
                if raw_baseline:
                    tool_outputs["raw_google"] = raw_baseline
                    pinned_ids = baseline_ids
            tools_results.extend(_load_stored_competitor_rows(BENCHMARK_DIR / "results.json"))
    finally:
        _rmtree_force(tmp_root)

    export_blind_judge_pack(
        dataset=dataset,
        tool_outputs=tool_outputs,
        output_dir=target_dir,
        seed=seed,
        count=judge_count,
        pinned_ids=pinned_ids,
        pack_filename="blind_judge_30.md",
        dataset_version=dataset_path.name,
        no_lingua=eff_no_lingua,
    )

    rows_by_id = {row["id"]: row for row in dataset}
    sample_ids = ("bm_001", "bm_015", "bm_037", "bm_051", "bm_061", "bm_074")
    samples = [
        {
            "id": sid,
            "category": rows_by_id[sid]["category"],
            "source_en": rows_by_id[sid]["source_en"],
            "lokarpg_v030_free": tool_outputs.get("lokarpg_v030_free", {}).get(sid, ""),
            "lokarpg_v030_hybrid": tool_outputs.get("lokarpg_v030_hybrid", {}).get(sid, ""),
            "lokarpg_v030_ai": tool_outputs.get("lokarpg_v030_ai", {}).get(sid, ""),
            "raw_ai": tool_outputs.get("raw_ai", {}).get(sid, ""),
            "reference_id": rows_by_id[sid]["reference_id"],
        }
        for sid in sample_ids
    ]

    judge_pack_path = target_dir / "blind_judge_30.md"
    judge_key_path = target_dir / "blind_judge_key.json"
    payload = {
        "version": _LOKARPG_VERSION,
        "scoring_policy_version": "2.0.0",
        "dataset_version": dataset_path.name,
        "lingua_enabled": not eff_no_lingua,
        "qa_mode": "deterministic_no_lingua" if eff_no_lingua else "full_with_lingua",
        "layout_evaluation_scope": "structured_pipelines_only",
        "baseline_prompt_policy": "direct_unshielded_json_batch_no_postedit",
        "generated_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "mode": "offline" if offline else "live",
        "provider": provider,
        "model_id": eff_model,
        "modes": list(modes),
        "total_items": len(dataset),
        "judge_pack_path": str(judge_pack_path),
        "judge_key_path": str(judge_key_path),
        "tools": tools_results,
        "samples": samples,
    }
    (target_dir / "results.json").write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    (target_dir / "REPORT.md").write_text(_format_v030_report_md(payload), encoding="utf-8")
    return payload


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for benchmarks/run_real_tools_benchmark.py."""
    parser = argparse.ArgumentParser(
        description=(
            "Run LokaRPG v0.3.0 3-mode benchmark (free/hybrid/ai) & export 30-item blind pack."
        ),
    )
    parser.add_argument(
        "--modes",
        nargs="+",
        default=None,
        help="Modes to run in isolation: free, hybrid, ai, raw_ai (default: free, hybrid, ai).",
    )
    parser.add_argument(
        "--v030",
        action="store_true",
        help="Force LokaRPG v0.3.0 3-mode benchmark even when combined with --offline.",
    )
    parser.add_argument(
        "--provider",
        default=DEFAULT_V030_PROVIDER,
        choices=tuple(DEFAULT_MODEL_BY_PROVIDER.keys()),
        help=f"AI provider for hybrid/ai modes (default: {DEFAULT_V030_PROVIDER}).",
    )
    parser.add_argument(
        "--model",
        default=DEFAULT_V030_MODEL,
        help=f"AI model ID for hybrid/ai modes (default: {DEFAULT_V030_MODEL}).",
    )
    parser.add_argument(
        "--register",
        default=None,
        choices=("santai", "netral", "formal"),
        help="Optional Indonesian register override (default: santai for free, profile for AI).",
    )
    parser.add_argument(
        "--include-competitors",
        action="store_true",
        help="Also re-run Raw Google Translate and clone/run external GitHub competitors.",
    )
    parser.add_argument("--seed", type=int, default=42, help="Shuffle seed for blind judge pack.")
    parser.add_argument(
        "--judge-count",
        type=int,
        default=30,
        help="Number of items to export into blind_judge_30.md (default: 30).",
    )
    parser.add_argument("--offline", action="store_true", help="Run deterministic CI mode.")
    parser.add_argument(
        "--no-lingua",
        action="store_true",
        help="Disable lingua language detection for deterministic QA scoring.",
    )
    parser.add_argument(
        "--export-judge-pack",
        action="store_true",
        help="Legacy flag: export blind_judge_pack.md in legacy --offline mode.",
    )
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET_PATH)
    parser.add_argument("--game-dir", type=Path, default=DEFAULT_MV_BENCH_GAME)
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Output directory (default: benchmarks/_tmp_v030 for v0.3.0, benchmarks/ for legacy).",
    )
    args = parser.parse_args(argv)

    use_legacy_offline = args.offline and args.modes is None and not args.v030
    if use_legacy_offline:
        out_dir = args.output_dir or BENCHMARK_DIR
        run_real_tools_benchmark(
            dataset_path=args.dataset,
            mv_bench_game=args.game_dir,
            offline=True,
            output_dir=out_dir,
            export_judge_pack=args.export_judge_pack,
            no_lingua=True,
        )
        print((out_dir / "REPORT.md").read_text(encoding="utf-8"))
        return 0

    try:
        selected_modes = _parse_modes_arg(args.modes)
        out_dir = args.output_dir or DEFAULT_V030_OUTPUT_DIR
        payload = run_v030_benchmark(
            modes=selected_modes,
            provider=args.provider,
            model_id=args.model,
            register=args.register,
            dataset_path=args.dataset,
            mv_bench_game=args.game_dir,
            output_dir=out_dir,
            offline=args.offline,
            include_competitors=args.include_competitors,
            seed=args.seed,
            judge_count=args.judge_count,
            no_lingua=bool(args.offline or args.no_lingua),
        )
    except (MissingBenchmarkAPIKeyError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print("\n".join(_format_v030_summary_table(payload["tools"])))
    print(f"\nBlind Judge Pack : {payload['judge_pack_path']}")
    print(f"Blind Judge Key  : {payload['judge_key_path']}")
    print(f"Full Report      : {out_dir / 'REPORT.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
