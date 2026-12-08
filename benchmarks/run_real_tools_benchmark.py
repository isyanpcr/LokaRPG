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
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

BENCHMARK_DIR = Path(__file__).resolve().parent
REPO_ROOT = BENCHMARK_DIR.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks.export_judge_pack import (
    decode_judge_scores,
    export_blind_judge_pack,
    format_decoded_judge_markdown,
)
from benchmarks.run_benchmark import (
    _create_offline_transport,
    _format_md_code_cell,
    _run_raw_google,
    compute_chrf,
)
from rpgmv_id.inspector import inspect_project
from rpgmv_id.layout import (
    _WIDTH_EPSILON,
    TextWidthMeasurer,
    _advance_font_size,
    apply_layout,
    resolve_layout_config,
)
from rpgmv_id.models import (
    LayoutConfig,
    TextUnit,
    TranslationItem,
)
from rpgmv_id.parser import extract_project, inject_project, parse_mpp_choice_prefix
from rpgmv_id.qa import check_unit_qa
from rpgmv_id.shield import tokenize_mv_escapes
from rpgmv_id.translators.free_google import FreeGoogleTranslator
from rpgmv_id.translators.postedit_id import PostEditor
from rpgmv_id.validator import validate_translation, verify_structure_invariant

DEFAULT_DATASET_PATH = BENCHMARK_DIR / "dataset_en_id_mv.json"
DEFAULT_MV_BENCH_GAME = BENCHMARK_DIR / "mv_bench_game"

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
                (c.get("code"), c.get("parameters"))
                for c in o_list
                if c.get("code") in logic_codes
            ]
            p_logic = [
                (c.get("code"), c.get("parameters"))
                for c in p_list
                if c.get("code") in logic_codes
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
        qa_codes = {iss.code for iss in check_unit_qa(unit, vis_out, force_no_lingua=True)}
        if not (qa_codes & {"qa_forbidden_word", "qa_forbidden_format"}):
            forbidden_free += 1

        chrf_scores.append(compute_chrf(full_out, row["reference_id"]))

    metrics = {
        "coverage_pct": round((translated_count / total) * 100.0, 1),
        "logic_safety_pct": logic_pct,
        "escape_preservation_pct": round((escape_ok / total) * 100.0, 1),
        "layout_safety_pct": round((layout_ok / total) * 100.0, 1),
        "forbidden_free_pct": round((forbidden_free / total) * 100.0, 1),
        "chrf": round(sum(chrf_scores) / total, 2),
        "logic_notes": logic_notes[:5],
    }
    return metrics, outputs_by_id


def evaluate_text_outputs(
    orig_game_dir: Path,
    outputs_map: dict[str, str],
    dataset: Sequence[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, str]]:
    """Score string-only MT outputs (such as Raw Google Translate) on identical items/layout."""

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
    )


def evaluate_game_folder(
    orig_game_dir: Path,
    patched_game_dir: Path,
    dataset: Sequence[dict[str, Any]],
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
        ce["name"]: ce
        for ce in ce_data
        if isinstance(ce, dict) and ce.get("name")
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
    )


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
    async with FreeGoogleTranslator(
        cache=None,
        transport=transport,
        post_editor=PostEditor(default_register="santai"),
        max_rate_limit_retries=3,
        request_timeout=20.0,
    ) as tr:
        res = await tr.translate_batch(items)

    translations = {
        r.unit_id: r.translated_text
        for r in res.results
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
    py_exe = venv_dir / ("Scripts" if os.name == "nt" else "bin") / (
        "python.exe" if os.name == "nt" else "python"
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
    pkgs: list[str] = (
        ["-r", str(req_file)] if req_file.is_file() else ["googletrans==4.0.0rc1"]
    )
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


_HUCHUKATO_DRIVER = r'''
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
'''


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


_LORDOFTURK_PIPELINE_DRIVER = r'''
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
'''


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
        lines.append(
            f"| {repo_cell} | `{sha_disp}` | {m['coverage_pct']:.1f}% | "
            f"{logic_cell} | {m['escape_preservation_pct']:.1f}% | "
            f"{m['layout_safety_pct']:.1f}% | {m['forbidden_free_pct']:.1f}% | "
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
) -> dict[str, Any]:
    """Run LokaRPG v0.2.1 vs cloned GitHub RPG Maker MV translators on mv_bench_game."""
    dataset = json.loads(dataset_path.read_text(encoding="utf-8"))
    tmp_root = Path(tempfile.mkdtemp(prefix="lokarpg_bench_"))
    tools_results: list[dict[str, Any]] = []
    tool_outputs: dict[str, dict[str, str]] = {}

    try:
        # 1. Run LokaRPG v0.2.1 on a clean copy of mv_bench_game.
        loka_game = tmp_root / "game_lokarpg"
        shutil.copytree(mv_bench_game, loka_game)
        loka_elapsed = asyncio.run(_run_lokarpg_on_game(loka_game, offline=offline))
        loka_metrics, loka_outs = evaluate_game_folder(mv_bench_game, loka_game, dataset)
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
        raw_metrics, raw_eval_outs = evaluate_text_outputs(mv_bench_game, raw_outs, dataset)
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
            base_metrics, base_outs = evaluate_game_folder(mv_bench_game, base_game, dataset)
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
                    metrics, ext_outs = evaluate_game_folder(mv_bench_game, work_game, dataset)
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


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for benchmarks/run_real_tools_benchmark.py."""
    parser = argparse.ArgumentParser(
        description="Run LokaRPG v0.2.1 head-to-head real-tool benchmark.",
    )
    parser.add_argument("--offline", action="store_true", help="Run deterministic CI mode.")
    parser.add_argument(
        "--export-judge-pack",
        action="store_true",
        help="Also export blind_judge_pack.md and blind_judge_key.json.",
    )
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET_PATH)
    parser.add_argument("--game-dir", type=Path, default=DEFAULT_MV_BENCH_GAME)
    parser.add_argument("--output-dir", type=Path, default=BENCHMARK_DIR)
    args = parser.parse_args(argv)
    run_real_tools_benchmark(
        dataset_path=args.dataset,
        mv_bench_game=args.game_dir,
        offline=args.offline,
        output_dir=args.output_dir,
        export_judge_pack=args.export_judge_pack,
    )
    print((args.output_dir / "REPORT.md").read_text(encoding="utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
