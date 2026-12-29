"""Export an anonymized, per-item shuffled Blind LLM-as-a-Judge evaluation pack."""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import re
import sys
from collections import defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

BENCHMARK_DIR = Path(__file__).resolve().parent
REPO_ROOT = BENCHMARK_DIR.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks.run_benchmark import (
    _build_benchmark_project,
    _create_offline_transport,
    _run_lokarpg,
    _run_raw_google,
)
from lokarpg import __version__ as _LOKARPG_VERSION

DEFAULT_DATASET_PATH = BENCHMARK_DIR / "dataset_en_id_mv.json"

_CATEGORY_QUOTAS: tuple[tuple[str, int], ...] = (
    ("escape_codes", 5),
    ("mpp_choice_ex", 3),
    ("layout_long_wrapping", 4),
    ("indonesian_possessives_casual", 6),
    ("loanword_tech_traps", 5),
    ("punctuation_emoji_parity", 4),
    ("rpg_short_ui", 3),
)

_SYSTEM_LABELS: tuple[str, ...] = (
    "System A",
    "System B",
    "System C",
    "System D",
    "System E",
    "System F",
    "System G",
    "System H",
)

_TOOL_DISPLAY_NAMES: dict[str, str] = {
    "lokarpg": f"LokaRPG v{_LOKARPG_VERSION} (Mode Gratis)",
    "lokarpg_v030_free": f"LokaRPG v{_LOKARPG_VERSION} (Mode Gratis)",
    "lokarpg_v030_hybrid": f"LokaRPG v{_LOKARPG_VERSION} (Mode Hybrid)",
    "lokarpg_v030_ai": f"LokaRPG v{_LOKARPG_VERSION} (Mode AI Penuh)",
    "raw_ai": "Raw Gemini (tanpa LokaRPG)",
    "raw_google": "Raw Google Translate (clients5)",
    "davide97l": "davide97l/rpgmaker-mv-translator",
    "huchukato": "huchukato/RPGM-Translator-Tool",
    "lordofturk": "Lord0fTurk/RPGMLocalizer",
}

_JUDGE_HEADER_RE = re.compile(r"^### \[\d+/\d+\] `([^`]+)`[^\n]*\n", re.MULTILINE)
_JUDGE_CANDIDATE_RE = re.compile(
    r"\*\*((?:System\s+)?[A-E])\*\*:\s*\n(`{3,4})text\n(.*?)\n\2",
    re.DOTALL,
)


def load_raw_google_baseline_from_pack(
    pack_path: Path | None = None,
    key_path: Path | None = None,
) -> tuple[dict[str, str], list[str]]:
    """Extract existing 30-item Raw Google Translate baseline from checked-in judge pack."""
    resolved_pack = pack_path or (BENCHMARK_DIR / "blind_judge_pack.md")
    resolved_key = key_path or (BENCHMARK_DIR / "blind_judge_key.json")
    if not resolved_pack.is_file() or not resolved_key.is_file():
        return {}, []

    key_data = json.loads(resolved_key.read_text(encoding="utf-8"))
    pack_md = resolved_pack.read_text(encoding="utf-8")
    blocks = _JUDGE_HEADER_RE.split(pack_md)
    parsed_blocks: dict[str, dict[str, str]] = {}
    for uid, body in zip(blocks[1::2], blocks[2::2], strict=False):
        parsed_blocks[uid] = {lbl: txt for lbl, _, txt in _JUDGE_CANDIDATE_RE.findall(body)}

    raw_outs: dict[str, str] = {}
    ordered_ids: list[str] = []
    for item in key_data.get("items", []):
        uid = str(item.get("id", ""))
        mapping = item.get("mapping", {})
        raw_lbl = next((lbl for lbl, tk in mapping.items() if tk == "raw_google"), None)
        if raw_lbl and uid in parsed_blocks and raw_lbl in parsed_blocks[uid]:
            raw_outs[uid] = parsed_blocks[uid][raw_lbl]
            ordered_ids.append(uid)
    return raw_outs, ordered_ids


def _is_translated(
    tool_outputs: Mapping[str, Mapping[str, str]],
    key: str,
    row: dict[str, Any],
) -> bool:
    uid = str(row["id"])
    src = str(row["source_en"]).strip()
    candidate = str(tool_outputs.get(key, {}).get(uid, "")).strip()
    return bool(candidate) and candidate != src


def select_diverse_judge_items(
    dataset: Sequence[dict[str, Any]],
    tool_outputs: Mapping[str, Mapping[str, str]],
    *,
    count: int = 30,
    pinned_ids: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Select balanced benchmark lines covering all categories & translated external lines."""
    if pinned_ids:
        pinned_set = set(pinned_ids)
        pinned_rows = [row for row in dataset if str(row["id"]) in pinned_set]
        if len(pinned_rows) >= count:
            return pinned_rows[:count]

    by_category: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in dataset:
        by_category[str(row["category"])].append(row)

    selected: list[dict[str, Any]] = []
    selected_ids: set[str] = set()

    for category, quota in _CATEGORY_QUOTAS:
        pool = list(by_category.get(category, ()))
        huch_first = [row for row in pool if _is_translated(tool_outputs, "huchukato", row)]
        rest = [row for row in pool if not _is_translated(tool_outputs, "huchukato", row)]
        need_rest = max(0, quota - len(huch_first))
        if need_rest >= len(rest):
            picked_rest = rest
        elif need_rest == 1:
            picked_rest = [rest[len(rest) // 2]]
        elif need_rest > 1:
            picked_rest = [
                rest[int(i * (len(rest) - 1) / (need_rest - 1))] for i in range(need_rest)
            ]
        else:
            picked_rest = []

        for row in [*huch_first[:quota], *picked_rest]:
            if len(selected) >= count:
                break
            uid = str(row["id"])
            if uid not in selected_ids:
                selected.append(row)
                selected_ids.add(uid)

    if len(selected) < count:
        for row in dataset:
            if len(selected) >= count:
                break
            uid = str(row["id"])
            if uid not in selected_ids:
                selected.append(row)
                selected_ids.add(uid)

    order_index = {str(row["id"]): idx for idx, row in enumerate(dataset)}
    selected.sort(key=lambda row: order_index.get(str(row["id"]), 0))
    return selected


def _safe_code_fence(text: str) -> str:
    """Wrap arbitrary text in a fence that avoids backtick collisions & HTML stripping."""
    ticks = "````" if "```" in text else "```"
    return f"{ticks}text\n{text}\n{ticks}"


def build_blind_judge_pack(
    *,
    dataset: Sequence[dict[str, Any]],
    tool_outputs: Mapping[str, Mapping[str, str]],
    seed: int = 42,
    count: int = 30,
    pinned_ids: Sequence[str] | None = None,
    system_labels: Sequence[str] = _SYSTEM_LABELS,
    dataset_version: str = DEFAULT_DATASET_PATH.name,
    no_lingua: bool = True,
) -> tuple[str, dict[str, Any]]:
    """Build anonymized Markdown prompt/items pack and its reverse decoding key."""
    chosen = select_diverse_judge_items(
        dataset,
        tool_outputs,
        count=count,
        pinned_ids=pinned_ids,
    )
    extra_keys = [
        k
        for k in sorted(tool_outputs.keys())
        if k not in ("lokarpg", "raw_google", "unsafe_baseline")
    ]
    tool_order = ["raw_google", *extra_keys, "lokarpg"]
    active_count = sum(1 for k in tool_order if tool_outputs.get(k))
    label_hint = ", ".join(f"`{lbl}`" for lbl in system_labels[: max(2, active_count)])

    key_items: list[dict[str, Any]] = []
    md_lines: list[str] = [
        "# Blind EN->ID RPG Localization Evaluation Pack",
        "",
        "Paste this entire document into an external LLM judge (e.g., Gemini Web) to score",
        "anonymous EN->ID game localization outputs without knowing which system produced each.",
        "",
        "## Instructions for the Judge",
        "",
        f"Evaluate all **{len(chosen)}** items below strictly and independently.",
        f"System labels ({label_hint}) are **shuffled per item** — do NOT",
        f"assume `{system_labels[0]}` is the same tool across different items.",
        "",
        "Score each listed system per item from **1 to 10** (integers) on three criteria:",
        "1. **Naturalness (`1-10`)**: Sounds like real spoken Indonesian / natural RPG prose",
        (
            "   (clitics `-ku`/`-mu`, particles `kok`/`sih`, no textbook calques like "
            "`gawai`/`surel`)."
        ),
        "2. **Accuracy (`1-10`)**: Preserves exact EN meaning, speaker intent, and numbers.",
        (
            "3. **Tone & Technical (`1-10`)**: Fits RPG bucket/register "
            "(`DIALOGUE`, `CHOICE`, `UI_MENU`),"
        ),
        (
            "   keeps MV codes intact (`\\N[1]`, `\\C[2]`, `\\n<Name>`), and matches end "
            "punctuation/emojis."
        ),
        "",
        "### Required Output Format",
        "",
        "1. First output a single strict `json` code block matching this schema:",
        "```json",
        "{",
        '  "items": [',
        "    {",
        '      "id": "bm_001",',
        '      "scores": {',
        f'        "{system_labels[0]}": {{"naturalness": 9, "accuracy": 9, "tone_register": 9}}',
        "      },",
        f'      "winner": "{system_labels[0]}",',
        '      "note": "Brief 1-sentence reason"',
        "    }",
        "  ]",
        "}",
        "```",
        (
            "2. Then provide a brief Markdown summary noting recurring translationese "
            "or escape defects."
        ),
        "",
        "---",
        "",
        "## Evaluation Items",
        "",
    ]

    for idx, row in enumerate(chosen, start=1):
        uid = str(row["id"])
        src = str(row["source_en"])
        candidates: list[tuple[str, str]] = []
        for tkey in tool_order:
            tmap = tool_outputs.get(tkey)
            if not tmap:
                continue
            val = str(tmap.get(uid, "")).strip()
            if not val:
                continue
            if (
                tkey not in ("raw_google", "raw_ai")
                and not tkey.startswith("lokarpg")
                and val == src.strip()
            ):
                continue
            candidates.append((tkey, val))

        if not candidates:
            continue

        rng = random.Random(f"{seed}:{uid}")
        rng.shuffle(candidates)
        mapping: dict[str, str] = {}

        md_lines.extend(
            [
                (
                    f"### [{idx:02d}/{len(chosen):02d}] `{uid}` | Category: `{row['category']}` | "
                    f"Bucket: `{row['bucket']}` | Speaker: `{row['speaker']}`"
                ),
                "",
                "**Source (`EN`)**:",
                _safe_code_fence(src),
                "",
            ]
        )
        for slot_idx, (tkey, out_text) in enumerate(candidates):
            label = system_labels[slot_idx]
            mapping[label] = tkey
            md_lines.extend(
                [
                    f"**{label}**:",
                    _safe_code_fence(out_text),
                    "",
                ]
            )

        key_items.append(
            {
                "id": uid,
                "category": row["category"],
                "bucket": row["bucket"],
                "speaker": row["speaker"],
                "source_en": src,
                "mapping": mapping,
            }
        )

    key_payload: dict[str, Any] = {
        "scoring_policy_version": "2.0.0",
        "dataset_version": dataset_version,
        "lingua_enabled": not no_lingua,
        "qa_mode": "deterministic_no_lingua" if no_lingua else "full_with_lingua",
        "seed": seed,
        "total_items": len(key_items),
        "tool_names": {
            k: _TOOL_DISPLAY_NAMES.get(k, k)
            for k in sorted({t for item in key_items for t in item["mapping"].values()})
        },
        "items": key_items,
    }
    return "\n".join(md_lines).rstrip() + "\n", key_payload


def export_blind_judge_pack(
    *,
    dataset: Sequence[dict[str, Any]],
    tool_outputs: Mapping[str, Mapping[str, str]],
    output_dir: Path = BENCHMARK_DIR,
    seed: int = 42,
    count: int = 30,
    pinned_ids: Sequence[str] | None = None,
    pack_filename: str = "blind_judge_pack.md",
    system_labels: Sequence[str] = _SYSTEM_LABELS,
    dataset_version: str = DEFAULT_DATASET_PATH.name,
    no_lingua: bool = True,
) -> tuple[str, dict[str, Any]]:
    """Write blind judge Markdown pack and blind_judge_key.json into output_dir."""
    pack_md, key_payload = build_blind_judge_pack(
        dataset=dataset,
        tool_outputs=tool_outputs,
        seed=seed,
        count=count,
        pinned_ids=pinned_ids,
        system_labels=system_labels,
        dataset_version=dataset_version,
        no_lingua=no_lingua,
    )
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / pack_filename).write_text(pack_md, encoding="utf-8")
    (output_dir / "blind_judge_key.json").write_text(
        json.dumps(key_payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return pack_md, key_payload


_SYSTEM_LABEL_RE = re.compile(r"(?:System\s+[A-Z]|\b[A-Z]\b)")


def _parse_winner_labels(winner_val: Any, present_labels: Sequence[str]) -> tuple[set[str], bool]:
    raw = str(winner_val or "").strip()
    if not raw:
        return set(), False
    present_set = set(present_labels)
    matched = set(_SYSTEM_LABEL_RE.findall(raw)) & present_set
    if raw.lower().startswith("tie"):
        return (matched if matched else present_set), True
    if raw in present_set:
        return {raw}, False
    if len(matched) == 1:
        return matched, False
    return set(), False


def decode_judge_scores(
    judge_payload: Mapping[str, Any],
    key_payload: Mapping[str, Any],
) -> dict[str, dict[str, float | int]]:
    """Aggregate external LLM judge JSON scores back to real tool names."""
    key_by_id = {str(item["id"]): item for item in key_payload.get("items", [])}
    totals: dict[str, dict[str, float]] = defaultdict(
        lambda: {
            "count": 0.0,
            "naturalness": 0.0,
            "accuracy": 0.0,
            "tone_register": 0.0,
            "overall": 0.0,
            "wins": 0.0,
            "ties": 0.0,
            "losses": 0.0,
        }
    )
    for row in judge_payload.get("items", []):
        uid = str(row.get("id", ""))
        item_key = key_by_id.get(uid)
        if not item_key:
            continue
        mapping = item_key.get("mapping", {})
        scores_map = row.get("scores") or {}
        present_labels = [
            lbl for lbl in scores_map if lbl in mapping and isinstance(scores_map[lbl], Mapping)
        ]
        win_labels, is_tie = _parse_winner_labels(row.get("winner"), present_labels)
        for label in present_labels:
            score_obj = scores_map[label]
            real_tool = mapping[label]
            nat = float(score_obj.get("naturalness", 0))
            acc = float(score_obj.get("accuracy", 0))
            tone = float(score_obj.get("tone_register", 0))
            totals[real_tool]["count"] += 1
            totals[real_tool]["naturalness"] += nat
            totals[real_tool]["accuracy"] += acc
            totals[real_tool]["tone_register"] += tone
            totals[real_tool]["overall"] += (nat + acc + tone) / 3.0
            if win_labels:
                if label in win_labels:
                    if is_tie:
                        totals[real_tool]["ties"] += 1
                    else:
                        totals[real_tool]["wins"] += 1
                else:
                    totals[real_tool]["losses"] += 1

    summary: dict[str, dict[str, float | int]] = {}
    for tool_key, agg in totals.items():
        cnt = int(agg["count"])
        if cnt <= 0:
            continue
        summary[tool_key] = {
            "count": cnt,
            "wins": int(agg["wins"]),
            "ties": int(agg["ties"]),
            "losses": int(agg["losses"]),
            "naturalness_avg": round(agg["naturalness"] / cnt, 2),
            "accuracy_avg": round(agg["accuracy"] / cnt, 2),
            "tone_register_avg": round(agg["tone_register"] / cnt, 2),
            "overall_avg": round(agg["overall"] / cnt, 2),
        }
    return summary


def format_decoded_judge_markdown(
    summary: Mapping[str, Mapping[str, float | int]],
    key_payload: Mapping[str, Any],
    *,
    key_filename: str = "blind_judge_key.json",
) -> str:
    """Format decoded Blind LLM-as-a-Judge results into Markdown."""
    tool_names = key_payload.get("tool_names") or _TOOL_DISPLAY_NAMES
    preferred = (
        "lokarpg_v030_ai",
        "lokarpg_v030_hybrid",
        "lokarpg_v030_free",
        "lokarpg",
        "raw_ai",
        "raw_google",
        "lordofturk",
        "davide97l",
        "huchukato",
    )
    ordered_keys = [k for k in preferred if k in summary] + [
        k for k in sorted(summary) if k not in preferred
    ]
    total_items = int(key_payload.get("total_items", 30))
    seed_val = int(key_payload.get("seed", 42))
    lines = [
        (
            "## Blind LLM-as-a-Judge Naturalness Evaluation "
            f"(Gemini Web, {total_items} Shuffled Items)"
        ),
        "",
        (
            "All candidate outputs (`System A`/`B`/`C`/`D`) were anonymized and randomly shuffled "
            f"per item (`seed={seed_val}`), scored independently, "
            f"and decoded via [`{key_filename}`]({key_filename}) using "
            "`decode_judge_scores()`."
        ),
        "",
        (
            "| System | Items Scored | Naturalness (`/10`) | Accuracy (`/10`) | "
            "RPG Tone (`/10`) | Overall (`/10`) | Wins / Ties / Losses |"
        ),
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for k in ordered_keys:
        st = summary[k]
        disp = tool_names.get(k, k)
        w_t_l = f"{st['wins']} / {st['ties']} / {st['losses']}"
        lines.append(
            f"| **{disp}** | {st['count']} | {st['naturalness_avg']:.2f} | "
            f"{st['accuracy_avg']:.2f} | {st['tone_register_avg']:.2f} | "
            f"{st['overall_avg']:.2f} | {w_t_l} |"
        )
    lines.append("")
    return "\n".join(lines)


async def _run_standalone(dataset_path: Path, *, offline: bool) -> dict[str, dict[str, str]]:
    dataset = json.loads(dataset_path.read_text(encoding="utf-8"))
    parsed = _build_benchmark_project(dataset)
    transport = _create_offline_transport() if offline else None
    raw_outs, _ = await _run_raw_google(dataset, transport=transport, offline=offline)
    loka_outs, _, _, _ = await _run_lokarpg(dataset, parsed, transport=transport, offline=offline)
    return {"raw_google": raw_outs, "lokarpg": loka_outs}


def main(argv: Sequence[str] | None = None) -> int:
    """Standalone CLI for generating a 30-item blind judge pack."""
    parser = argparse.ArgumentParser(description="Export Blind LLM-as-a-Judge EN->ID pack.")
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Use deterministic offline MT stubs.",
    )
    parser.add_argument(
        "--no-lingua",
        action="store_true",
        help="Disable lingua language detection for deterministic QA metadata.",
    )
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET_PATH)
    parser.add_argument("--output-dir", type=Path, default=BENCHMARK_DIR)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--count", type=int, default=30)
    parser.add_argument(
        "--decode",
        action="store_true",
        help="Decode blind_judge_scores.json against blind_judge_key.json and print summary.",
    )
    args = parser.parse_args(argv)

    if args.decode:
        scores_path = args.output_dir / "blind_judge_scores.json"
        key_path = args.output_dir / "blind_judge_key.json"
        scores_payload = json.loads(scores_path.read_text(encoding="utf-8"))
        key_payload = json.loads(key_path.read_text(encoding="utf-8"))
        summary = decode_judge_scores(scores_payload, key_payload)
        print(json.dumps(summary, indent=2))
        print()
        print(format_decoded_judge_markdown(summary, key_payload))
        return 0

    dataset = json.loads(args.dataset.read_text(encoding="utf-8"))
    tool_outputs = asyncio.run(_run_standalone(args.dataset, offline=args.offline))
    _, key_data = export_blind_judge_pack(
        dataset=dataset,
        tool_outputs=tool_outputs,
        output_dir=args.output_dir,
        seed=args.seed,
        count=args.count,
        dataset_version=args.dataset.name,
        no_lingua=bool(args.offline or args.no_lingua),
    )
    print(f"Exported {key_data['total_items']} anonymized judge items to {args.output_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
