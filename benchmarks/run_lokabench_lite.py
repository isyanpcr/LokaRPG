"""LokaBench-ID Lite runner scoring EN/JA -> ID predictions with sacrebleu chrF++ and QA."""

from __future__ import annotations

import argparse
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal, cast

from lokarpg.core.models import TextUnit, UnitBucket
from lokarpg.core.qa import check_unit_qa
from lokarpg.core.validator import validate_translation

BENCHMARK_DIR = Path(__file__).resolve().parent
DEFAULT_DATASET_PATH = BENCHMARK_DIR / "lokabench_id_lite.json"
RegisterParam = Literal["santai", "netral", "formal"]


def _compute_chrf_pp(hypotheses: Sequence[str], references: Sequence[str]) -> float:
    from sacrebleu.metrics import CHRF

    if not hypotheses:
        return 0.0
    metric = CHRF(word_order=2)
    score = metric.corpus_score(list(hypotheses), [list(references)]).score
    return round(float(score), 2)


def _evaluate_group(
    rows: Sequence[Mapping[str, Any]],
    predictions: Mapping[str, str],
    *,
    force_no_lingua: bool = True,
) -> dict[str, Any]:
    hyps: list[str] = []
    refs: list[str] = []
    passed = 0
    flagged = 0

    for row in rows:
        uid = str(row["id"])
        src = str(row["source_text"])
        ref = str(row["reference_id"])
        hyp = str(predictions.get(uid, ""))
        lang = str(row["source_lang"])
        bucket = cast(UnitBucket, str(row["bucket"]))
        speaker = str(row["speaker"])
        raw_reg = str(row.get("register", "netral"))
        register = cast(
            RegisterParam, raw_reg if raw_reg in {"santai", "netral", "formal"} else "netral"
        )

        hyps.append(hyp)
        refs.append(ref)

        val = validate_translation(src, hyp, bucket=bucket, source_lang=lang)
        unit = TextUnit(
            unit_id=uid,
            file_name="lokabench_id_lite.json",
            bucket=bucket,
            source_text=src,
            speaker=speaker,
            location=uid,
        )
        qa_issues = check_unit_qa(
            unit,
            hyp,
            source_lang=lang,
            register=register,
            force_no_lingua=force_no_lingua,
        )
        if val.valid and not qa_issues:
            passed += 1
        else:
            flagged += 1

    total = len(rows)
    return {
        "total_items": total,
        "chrf_pp": _compute_chrf_pp(hyps, refs),
        "qa_pass_rate": round((passed / total) * 100.0, 2) if total else 0.0,
        "qa_flagged_count": flagged,
    }


def evaluate_lokabench_lite(
    dataset_path: str | Path,
    predictions: Mapping[str, str],
    *,
    no_lingua: bool = True,
) -> dict[str, Any]:
    """Score EN/JA -> ID predictions against LokaBench-ID Lite using chrF++ and QA checks."""
    path = Path(dataset_path)
    dataset = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(dataset, list):
        raise TypeError(f"Expected list dataset in {path}")

    overall = _evaluate_group(dataset, predictions, force_no_lingua=no_lingua)
    by_lang: dict[str, dict[str, Any]] = {}
    for lang in sorted({str(row["source_lang"]) for row in dataset}):
        lang_rows = [row for row in dataset if str(row["source_lang"]) == lang]
        by_lang[lang] = _evaluate_group(lang_rows, predictions, force_no_lingua=no_lingua)

    by_category: dict[str, dict[str, Any]] = {}
    for cat in sorted({str(row["category"]) for row in dataset}):
        cat_rows = [row for row in dataset if str(row["category"]) == cat]
        by_category[cat] = _evaluate_group(cat_rows, predictions, force_no_lingua=no_lingua)

    return {
        "dataset": path.name,
        "dataset_version": path.name,
        "scoring_policy_version": "2.0.0",
        "lingua_enabled": not no_lingua,
        "qa_mode": "deterministic_no_lingua" if no_lingua else "full_with_lingua",
        "metric": "chrF++ (sacrebleu word_order=2)",
        **overall,
        "by_lang": by_lang,
        "by_category": by_category,
    }


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for scoring a JSON mapping `{id: translated_text}` on LokaBench-ID Lite."""
    parser = argparse.ArgumentParser(description="Score predictions on LokaBench-ID Lite (chrF++).")
    parser.add_argument(
        "--dataset",
        type=Path,
        default=DEFAULT_DATASET_PATH,
        help="Path to lokabench_id_lite.json.",
    )
    parser.add_argument(
        "--predictions",
        type=Path,
        required=True,
        help="Path to JSON file mapping item id -> translated Indonesian text.",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Optional output path to write JSON evaluation report.",
    )
    parser.add_argument(
        "--no-lingua",
        action="store_true",
        help="Disable lingua language detection for deterministic QA scoring.",
    )
    args = parser.parse_args(argv)
    preds = json.loads(args.predictions.read_text(encoding="utf-8"))
    if not isinstance(preds, dict):
        raise TypeError("Predictions JSON must be an object mapping id -> translation.")
    report = evaluate_lokabench_lite(args.dataset, preds, no_lingua=bool(args.no_lingua))
    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
