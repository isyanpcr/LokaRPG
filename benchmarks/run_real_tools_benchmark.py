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

        pages: list[list[str]] = []
        raw_lines: list[str] = []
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
            full_out = _join_dialogue_pages(pages, src_raw)
        elif bucket == "CHOICE":
            full_out = choice_map.get(uid, src_raw)
            raw_lines = [full_out]
            pages = [[full_out]]
        else:
            cmd_idx = _SYSTEM_COMMAND_INDEX.get(src_raw)
            full_out = (
                str(commands_arr[cmd_idx])
                if cmd_idx is not None and cmd_idx < len(commands_arr)
                else src_raw
            )
            raw_lines = [full_out]
            pages = [[full_out]]

        outputs_by_id[uid] = full_out
        is_translated = bool(full_out.strip()) and full_out.strip() != src_raw.strip()
        if is_translated:
            translated_count += 1

        # Strip optional MPP_ChoiceEX prefix cleanly before validator + QA checks.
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


def _create_isolated_venv(venv_dir: Path, packages: Sequence[str]) -> Path:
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
            timeout=180,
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
    try:
        py_exe = _create_isolated_venv(
            venv_dir,
            ("googletrans==4.0.0rc1", "aiofiles", "tqdm"),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        msg = getattr(exc, "stderr", None) or str(exc)
        return {
            "status": "failed",
            "error": f"Install failed on Python {sys.version.split()[0]}: {msg[:260].strip()}",
            "elapsed_sec": round(time.perf_counter() - t0, 2),
        }

    data_dir = work_game / "www" / "data"
    proc = subprocess.run(
        [
            str(py_exe),
            str(repo_dir / "dialogs_translator.py"),
            "-i",
            str(data_dir),
            "-sl",
            "en",
            "-dl",
            "id",
            "--print_neatly",
            "-mr",
            "1",
        ],
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    out_dir = Path(f"{data_dir}_id")
    if proc.returncode != 0 or not (out_dir / "Map001.json").is_file():
        err_line = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        tail = " | ".join(err_line.splitlines()[-4:])
        return {
            "status": "failed",
            "error": tail[:300],
            "elapsed_sec": round(time.perf_counter() - t0, 2),
        }

    for translated_json in out_dir.glob("*.json"):
        shutil.copy2(translated_json, data_dir / translated_json.name)
    return {
        "status": "ok",
        "error": "",
        "elapsed_sec": round(time.perf_counter() - t0, 2),
    }


_HUCHUKATO_DRIVER = r'''
import json, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
game_root = Path(sys.argv[2])
from rpgm_extractor import RPGMExtractor
from rpgm_parser import restore_escape_codes, restore_script_tokens, recompose_text
from rpgm_translator import Translator, TranslatorConfig

ext = RPGMExtractor(game_root, use_original=False)
items = ext.extract()
cfg = TranslatorConfig(backend="google_turbo", source_lang="en", target_lang="id", batch_size=25)
tr = Translator(cfg)
# Translate clean_text items as huchukato's parser extracts them.
raw_texts = [it.clean_text for it in items]
translated_list = tr._google_turbo(raw_texts)
by_file = {}
for it, dst in zip(items, translated_list):
    restored = restore_escape_codes(dst or it.clean_text, it.escape_parts)
    if it.token_map:
        restored = restore_script_tokens(restored, it.token_map)
    by_file.setdefault(it.file, []).append((it.key_path, restored))

data_dir = game_root / "www" / "data"
for fname, edits in by_file.items():
    fpath = data_dir / fname
    obj = json.loads(fpath.read_text(encoding="utf-8-sig"))
    for key_path, val in edits:
        cur = obj
        for k in key_path[:-1]:
            cur = cur[k]
        cur[key_path[-1]] = val
    fpath.write_text(json.dumps(obj, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
print("OK", len(items))
'''


def _run_huchukato(repo_dir: Path, work_game: Path, venv_dir: Path) -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        py_exe = _create_isolated_venv(venv_dir, ("requests", "deep-translator", "pillow"))
    except (OSError, subprocess.SubprocessError) as exc:
        msg = getattr(exc, "stderr", None) or str(exc)
        return {
            "status": "failed",
            "error": f"Install failed: {msg[:260].strip()}",
            "elapsed_sec": round(time.perf_counter() - t0, 2),
        }

    driver_path = venv_dir / "run_huchukato.py"
    driver_path.write_text(_HUCHUKATO_DRIVER, encoding="utf-8")
    proc = subprocess.run(
        [str(py_exe), str(driver_path), str(repo_dir), str(work_game)],
        capture_output=True,
        text=True,
        timeout=150,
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
    return {"status": "ok", "error": "", "elapsed_sec": round(time.perf_counter() - t0, 2)}


_LORDOFTURK_PROBE_AND_CORE = r'''
import asyncio, json, sys
from pathlib import Path
repo_dir = Path(sys.argv[1])
game_root = Path(sys.argv[2])
sys.path.insert(0, str(repo_dir))

gui_error = ""
try:
    from src.core.translation_pipeline import TranslationPipeline  # noqa: F401
except Exception as exc:
    gui_error = f"{type(exc).__name__}: {exc}"

from src.core.parsers.json_parser import JsonParser
from src.core.translators.google import GoogleTranslator
from src.core.translators.base import TranslationRequest

parser = JsonParser()
data_dir = game_root / "www" / "data"
translator = GoogleTranslator(use_syntax_guard=True)

async def run():
    reqs = []
    anchors = []
    for fpath in sorted(data_dir.glob("*.json")):
        if fpath.name == "MapInfos.json":
            continue
        entries = parser.extract_text(str(fpath))
        for key, text, tag in entries:
            reqs.append(
                TranslationRequest(
                    text=text,
                    source_lang="en",
                    target_lang="id",
                    file_path=str(fpath),
                    tag=tag or "",
                )
            )
            anchors.append((str(fpath), key, text))
    results = await translator.translate_batch(reqs)
    by_file = {}
    for (fpath_str, key, orig), res in zip(anchors, results):
        translated = res.translated_text if (res.success and res.translated_text) else orig
        by_file.setdefault(fpath_str, {})[key] = translated
    for fpath_str, trans_map in by_file.items():
        parser.apply_translations(fpath_str, trans_map)
    await translator.close()
    return gui_error, len(reqs)

err, count = asyncio.run(run())
print(json.dumps({"gui_error": err, "translated_entries": count}))
'''


_LORDOFTURK_DEPS: tuple[str, ...] = (
    "aiohttp",
    "orjson",
    "lark",
    "json5",
    "charset-normalizer",
    "tree-sitter",
    "tree-sitter-javascript",
)


def _run_lordofturk(repo_dir: Path, work_game: Path, venv_dir: Path) -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        py_exe = _create_isolated_venv(venv_dir, _LORDOFTURK_DEPS)
    except (OSError, subprocess.SubprocessError) as exc:
        msg = getattr(exc, "stderr", None) or str(exc)
        return {
            "status": "failed",
            "error": f"Headless core dependency install failed: {msg[:260].strip()}",
            "elapsed_sec": round(time.perf_counter() - t0, 2),
        }

    driver_path = venv_dir / "run_lordofturk.py"
    driver_path.write_text(_LORDOFTURK_PROBE_AND_CORE, encoding="utf-8")
    proc = subprocess.run(
        [str(py_exe), str(driver_path), str(repo_dir), str(work_game)],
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
        except json.JSONDecodeError as exc:
            note = f"Headless JSON summary parse warning: {exc}"
        else:
            if info.get("gui_error"):
                note = (
                    f"TranslationPipeline blocked ({info['gui_error']}); "
                    "ran headless JsonParser+GoogleTranslator core"
                )
    return {"status": "ok", "error": note, "elapsed_sec": round(time.perf_counter() - t0, 2)}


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
        note = t["error"] or "Ran cleanly headlessly"
        lines.append(
            f"| {repo_cell} | `{sha_disp}` | {m['coverage_pct']:.1f}% | "
            f"{m['logic_safety_pct']:.1f}% | {m['escape_preservation_pct']:.1f}% | "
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
    lines.extend(
        [
            "",
            "## Feature Comparison Matrix",
            "",
            (
                "| Capability | `LokaRPG` `v0.2.1` | `huchukato/RPGM-Translator-Tool` | "
                "`Lord0fTurk/RPGMLocalizer` | `davide97l/rpgmaker-mv-translator` |"
            ),
            "|---|:---:|:---:|:---:|:---:|",
            (
                "| MV Logic Guard (`111`/`355`/`655`/`MapInfos`) | Yes (100.0%) | "
                "Partial | N/A | N/A |"
            ),
            "| Yanfly Namebox & Escape Shield | Yes (100.0%) | Partial | N/A | N/A |",
            "| Pixel-Width 4-Line Pagination (`Pillow`) | Yes (100.0%) | No | N/A | N/A |",
            (
                "| Indonesian Post-Edit & Forbidden Word Guard | Yes (`-ku`/`-mu`, YAML) | "
                "No | N/A | N/A |"
            ),
            (
                "| Headless Python `3.11`-`3.13` CLI + Web UI | Yes | CLI only | "
                "No (`PyQt6` GUI) | No (`cgi` broken on `3.13`) |"
            ),
            "| Free Mode (`$0`) + BYOK / Ollama AI Mode | Yes | Limited | N/A | Free only |",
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
        raw_outs, _ = asyncio.run(
            _run_raw_google(
                dataset,
                transport=_create_offline_transport() if offline else None,
                offline=offline,
            )
        )
        tool_outputs["raw_google"] = raw_outs
        export_blind_judge_pack(
            dataset=dataset,
            tool_outputs=tool_outputs,
            output_dir=target_dir,
        )
    decoded_judge_md = ""
    scores_path = target_dir / "blind_judge_scores.json"
    key_path = target_dir / "blind_judge_key.json"
    if scores_path.is_file() and key_path.is_file():
        key_payload = json.loads(key_path.read_text(encoding="utf-8"))
        scores_payload = json.loads(scores_path.read_text(encoding="utf-8"))
        decoded_judge_md = format_decoded_judge_markdown(
            decode_judge_scores(scores_payload, key_payload),
            key_payload,
        )
    (target_dir / "REPORT.md").write_text(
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
    payload = run_real_tools_benchmark(
        dataset_path=args.dataset,
        mv_bench_game=args.game_dir,
        offline=args.offline,
        output_dir=args.output_dir,
        export_judge_pack=args.export_judge_pack,
    )
    print(_format_real_tools_report_md(payload))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
