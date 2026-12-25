"""Collect anonymized real-game benchmark runs and render Markdown tables."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

BENCHMARK_DIR = Path(__file__).resolve().parent
REPO_ROOT = BENCHMARK_DIR.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

DEFAULT_OUTPUT_PATH = BENCHMARK_DIR / "real_games_results.json"

_TIMING_KEYS: tuple[str, ...] = (
    "requests_ai",
    "requests_free",
    "rate_limit_429_count",
    "retry_count",
    "api_network_seconds",
    "pacer_wait_seconds",
    "retry_backoff_seconds",
    "local_cpu_db_seconds",
    "effective_rpm",
)


def _fallback_lokarpg_version() -> str:
    try:
        from lokarpg import __version__

        return str(__version__)
    except (ImportError, OSError, ValueError):
        return ""


def compute_corpus_fingerprint(
    engine: str,
    total_units: int,
    map_count: int,
    untouched_logic_total: int,
) -> str:
    """Compute a deterministic SHA-256 fingerprint from strictly non-text corpus counts."""
    canonical = json.dumps(
        [engine, int(total_units), int(map_count), int(untouched_logic_total)],
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _sanitize_int_map(raw: Any) -> dict[str, int]:
    if not isinstance(raw, Mapping):
        return {}
    return {str(k): int(v) for k, v in raw.items() if isinstance(v, int | float)}


def _sanitize_system_report(raw: Any) -> dict[str, int] | None:
    if not isinstance(raw, Mapping):
        return None
    return _sanitize_int_map(raw)


def _sanitize_layout_summary(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, Mapping):
        return None
    warnings = raw.get("warnings")
    warning_count = (
        len(warnings)
        if isinstance(warnings, Sequence) and not isinstance(warnings, str | bytes)
        else int(raw.get("warning_count") or 0)
    )
    return {
        "total_units": int(raw.get("total_units") or 0),
        "paginated_blocks_count": int(raw.get("paginated_blocks_count") or 0),
        "extra_pages_added": int(raw.get("extra_pages_added") or 0),
        "used_fallback_font": bool(raw.get("used_fallback_font", False)),
        "warning_count": warning_count,
    }


def _sanitize_timing_breakdown(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, Mapping):
        return None
    return {key: raw.get(key) for key in _TIMING_KEYS}


def _sanitize_phase_steps(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return []
    sanitized: list[dict[str, Any]] = []
    for step in raw:
        if not isinstance(step, Mapping):
            continue
        sanitized.append(
            {
                "id": str(step.get("id") or ""),
                "status": str(step.get("status") or ""),
                "elapsed_seconds": float(step.get("elapsed_seconds") or 0.0),
            }
        )
    return sanitized


def build_anonymized_entry(
    coverage: Mapping[str, Any],
    telemetry: Mapping[str, Any] | None,
    *,
    profile_id: str,
    profile_label: str = "",
    map_count: int = 0,
    cache_state: str = "cold",
    cost_usd: float | None = None,
    peak_ram_gb: float | None = None,
    notes: str = "",
) -> dict[str, Any]:
    """Build a strictly anonymized aggregate benchmark record from run outputs."""
    engine = str(coverage.get("engine") or "mv")
    engine_display = str(coverage.get("engine_display_name") or f"RPG Maker {engine.upper()}")
    total_units = int(coverage.get("total_units") or 0)
    translated_units = int(coverage.get("translated_units") or 0)
    translated_percent = float(coverage.get("translated_percent") or 0.0)
    quarantined_count = int(coverage.get("quarantined_count") or 0)
    qa_flagged_count = int(coverage.get("qa_flagged_count") or 0)
    mapinfos_untouched = bool(coverage.get("mapinfos_untouched", True))
    untouched_logic_total = int(coverage.get("untouched_logic_total") or 0)

    tel = telemetry if isinstance(telemetry, Mapping) else {}
    has_tel = bool(tel)
    mode = str(tel.get("mode") or ("cli_export" if not has_tel else ""))
    free_engine = str(tel.get("free_engine") or "")
    provider = str(tel.get("provider") or "")
    model_id = str(tel.get("model_id") or "")
    billing_tier = str(tel.get("billing_tier") or "")

    return {
        "profile_id": profile_id,
        "profile_label": profile_label,
        "map_count": int(map_count),
        "cache_state": cache_state,
        "corpus_fingerprint": compute_corpus_fingerprint(
            engine, total_units, int(map_count), untouched_logic_total
        ),
        "lokarpg_version": str(tel.get("lokarpg_version") or _fallback_lokarpg_version()),
        "timestamp_utc": str(tel.get("timestamp_utc") or datetime.now(UTC).isoformat()),
        "engine": engine,
        "engine_display_name": engine_display,
        "mode": mode,
        "free_engine": free_engine,
        "provider": provider,
        "model_id": model_id,
        "billing_tier": billing_tier,
        "total_units": total_units,
        "translated_units": translated_units,
        "translated_percent": translated_percent,
        "quarantined_count": quarantined_count,
        "qa_flagged_count": qa_flagged_count,
        "qa_flag_counts": _sanitize_int_map(coverage.get("qa_flag_counts")),
        "mapinfos_untouched": mapinfos_untouched,
        "untouched_logic_total": untouched_logic_total,
        "untouched_logic_counts": _sanitize_int_map(coverage.get("untouched_logic_counts")),
        "system_report": _sanitize_system_report(coverage.get("system_report")),
        "layout_summary": _sanitize_layout_summary(coverage.get("layout_report")),
        "cache_hits": int(tel["cache_hits"]) if "cache_hits" in tel else None,
        "elapsed_seconds": float(tel["elapsed_seconds"]) if "elapsed_seconds" in tel else None,
        "paused_seconds": float(tel["paused_seconds"]) if "paused_seconds" in tel else None,
        "units_per_minute": (
            float(tel["units_per_minute"]) if tel.get("units_per_minute") is not None else None
        ),
        "ai_units": int(tel["ai_units"]) if "ai_units" in tel else None,
        "free_units": int(tel["free_units"]) if "free_units" in tel else None,
        "timing_breakdown": _sanitize_timing_breakdown(tel.get("timing_breakdown")),
        "phase_steps": _sanitize_phase_steps(tel.get("phase_steps")),
        "cost_usd": float(cost_usd) if cost_usd is not None else None,
        "peak_ram_gb": float(peak_ram_gb) if peak_ram_gb is not None else None,
        "notes": notes,
    }


def run_key(entry: Mapping[str, Any]) -> tuple[str, str, str, str, str, str]:
    """Return the deduplication key for a benchmark run entry."""
    return (
        str(entry.get("profile_id") or ""),
        str(entry.get("mode") or ""),
        str(entry.get("free_engine") or ""),
        str(entry.get("provider") or ""),
        str(entry.get("model_id") or ""),
        str(entry.get("cache_state") or "cold"),
    )


def load_entries(json_path: Path) -> list[dict[str, Any]]:
    """Load collected benchmark entries from a JSON store file."""
    if not json_path.is_file():
        return []
    raw = json.loads(json_path.read_text(encoding="utf-8"))
    if isinstance(raw, list):
        return [dict(item) for item in raw if isinstance(item, Mapping)]
    if isinstance(raw, Mapping):
        items = raw.get("entries")
        if isinstance(items, list):
            return [dict(item) for item in items if isinstance(item, Mapping)]
    raise ValueError(f"Format JSON benchmark tidak valid: {json_path}")


def _write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".real_bench.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(encoded)
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)


def upsert_benchmark_entry(store_path: Path, entry: dict[str, Any]) -> dict[str, Any]:
    """Insert or replace a benchmark entry matching `run_key` and write atomically."""
    entries = load_entries(store_path)
    target_key = run_key(entry)
    replaced = False
    for idx, existing in enumerate(entries):
        if run_key(existing) == target_key:
            entries[idx] = entry
            replaced = True
            break
    if not replaced:
        entries.append(entry)

    store = {
        "schema_version": 1,
        "updated_at_utc": datetime.now(UTC).isoformat(),
        "entries": entries,
    }
    _write_json_atomic(store_path, store)
    return store


def _md_cell(value: str) -> str:
    return value.replace("|", "\\|").replace("\r", " ").replace("\n", " ").strip()


def render_markdown_table(entries: Sequence[Mapping[str, Any]]) -> str:
    """Render collected anonymous benchmark entries as a Markdown comparison table."""
    header = (
        "| Profil | Engine | Mode | Provider / Model | Cache | Unit | Coverage "
        "| MapInfos & Logic | QA Flag | Waktu | Kecepatan | Req AI / Free "
        "| Biaya / RAM | Catatan |"
    )
    lines = [
        header,
        "|---|---|---|---|---|---:|---:|---|---:|---:|---:|---:|---|---|",
    ]
    for e in entries:
        pid = str(e.get("profile_id") or "-")
        label = str(e.get("profile_label") or "")
        profil = f"`{pid}` ({label})" if label else f"`{pid}`"
        engine = str(e.get("engine_display_name") or e.get("engine") or "-")
        mode = str(e.get("mode") or "-")
        free_eng = str(e.get("free_engine") or "")
        if mode == "free" and free_eng:
            mode_str = f"{mode} ({free_eng})"
        else:
            mode_str = mode

        provider = str(e.get("provider") or "")
        model_id = str(e.get("model_id") or "")
        if provider and model_id:
            model_str = f"`{provider}/{model_id}`"
        elif model_id or provider:
            model_str = f"`{provider or model_id}`"
        else:
            model_str = "-"

        cache_state = str(e.get("cache_state") or "cold")
        total_u = int(e.get("total_units") or 0)
        trans_u = int(e.get("translated_units") or 0)
        quar_u = int(e.get("quarantined_count") or 0)
        unit_str = f"{trans_u:,}/{total_u:,}"
        if quar_u > 0:
            unit_str += f" ({quar_u} karantina)"

        cov_pct = float(e.get("translated_percent") or 0.0)
        cov_str = f"{cov_pct:.2f}%"

        map_ok = "Aman" if e.get("mapinfos_untouched", True) else "Tersentuh"
        logic_tot = int(e.get("untouched_logic_total") or 0)
        logic_str = f"{map_ok} ({logic_tot:,} dilindungi)"

        qa_cnt = int(e.get("qa_flagged_count") or 0)
        elapsed = e.get("elapsed_seconds")
        elapsed_str = f"{float(elapsed):.2f}s" if isinstance(elapsed, int | float) else "N/A"
        upm = e.get("units_per_minute")
        upm_str = f"{float(upm):.1f} u/m" if isinstance(upm, int | float) else "N/A"

        tb = e.get("timing_breakdown")
        if isinstance(tb, Mapping):
            req_str = f"{int(tb.get('requests_ai') or 0)} / {int(tb.get('requests_free') or 0)}"
        else:
            req_str = "N/A"

        cost = e.get("cost_usd")
        ram = e.get("peak_ram_gb")
        parts: list[str] = []
        if isinstance(cost, int | float):
            parts.append(f"${float(cost):.4f}")
        if isinstance(ram, int | float):
            parts.append(f"{float(ram):.2f} GB")
        cost_ram_str = " / ".join(parts) if parts else "-"

        notes = str(e.get("notes") or "") or "-"
        row = [
            _md_cell(profil),
            _md_cell(engine),
            _md_cell(mode_str),
            _md_cell(model_str),
            _md_cell(cache_state),
            _md_cell(unit_str),
            _md_cell(cov_str),
            _md_cell(logic_str),
            str(qa_cnt),
            _md_cell(elapsed_str),
            _md_cell(upm_str),
            _md_cell(req_str),
            _md_cell(cost_ram_str),
            _md_cell(notes),
        ]
        lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines) + "\n"


def _resolve_export_artifact(export_dir: Path, key: str, legacy_name: str) -> Path:
    """Resolve artifact via `artifacts_current.json` -> `.prev.json` -> legacy static name."""
    root = export_dir.resolve()
    for pointer_name in ("artifacts_current.json", "artifacts_current.prev.json"):
        ptr_path = root / pointer_name
        if not ptr_path.is_file():
            continue
        try:
            payload = json.loads(ptr_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict):
            continue
        files = payload.get("files")
        if not isinstance(files, dict):
            continue
        rel = files.get(key)
        if not isinstance(rel, str) or not rel:
            continue
        candidate = (root / rel).resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            continue
        if candidate.is_file():
            return candidate
    return root / legacy_name


def collect_real_benchmark(
    export_dir: Path,
    *,
    profile_id: str,
    profile_label: str = "",
    map_count: int = 0,
    cache_state: str = "cold",
    cost_usd: float | None = None,
    peak_ram_gb: float | None = None,
    notes: str = "",
    out_path: Path = DEFAULT_OUTPUT_PATH,
) -> tuple[dict[str, Any], str]:
    """Read an export dir, upsert an anonymized record, and return `(store, markdown)`."""
    cov_path = _resolve_export_artifact(export_dir, "report", "coverage_report.json")
    if not cov_path.is_file():
        raise FileNotFoundError(f"coverage_report.json tidak ditemukan di: {export_dir}")
    coverage = json.loads(cov_path.read_text(encoding="utf-8"))

    tel_path = _resolve_export_artifact(export_dir, "telemetry", "benchmark_telemetry.json")
    telemetry = json.loads(tel_path.read_text(encoding="utf-8")) if tel_path.is_file() else None

    entry = build_anonymized_entry(
        coverage,
        telemetry,
        profile_id=profile_id,
        profile_label=profile_label,
        map_count=map_count,
        cache_state=cache_state,
        cost_usd=cost_usd,
        peak_ram_gb=peak_ram_gb,
        notes=notes,
    )
    store = upsert_benchmark_entry(out_path, entry)
    markdown = render_markdown_table(store["entries"])
    return store, markdown


def build_parser() -> argparse.ArgumentParser:
    """Create CLI argument parser for real-game benchmark collection."""
    parser = argparse.ArgumentParser(
        description="Kumpulkan metrik benchmark game nyata secara anonim dan render tabel Markdown."
    )
    parser.add_argument(
        "--export-dir",
        type=Path,
        help="Path ke folder export (.rpgmv_id/web_exports/<job_id>).",
    )
    parser.add_argument("--profile-id", help="ID profil anonim (mis. Game-A).")
    parser.add_argument(
        "--profile-label",
        default="",
        help="Label deskriptif anonim (mis. 'RPG Maker MZ · 54 map · VisuMZ').",
    )
    parser.add_argument(
        "--map-count",
        type=int,
        default=0,
        help="Jumlah file map pada proyek uji untuk fingerprint korpus.",
    )
    parser.add_argument(
        "--cache-state",
        choices=("cold", "warm"),
        default="cold",
        help="Status cache saat pengujian (default: cold).",
    )
    parser.add_argument("--cost-usd", type=float, default=None, help="Biaya API aktual (USD).")
    parser.add_argument("--peak-ram-gb", type=float, default=None, help="Puncak RAM terukur (GB).")
    parser.add_argument("--notes", default="", help="Catatan singkat tambahan.")
    parser.add_argument(
        "--out",
        type=Path,
        default=DEFAULT_OUTPUT_PATH,
        help="Path file JSON hasil kolektor (default: benchmarks/real_games_results.json).",
    )
    parser.add_argument(
        "--render-markdown",
        type=Path,
        default=None,
        help="Render ulang tabel Markdown dari file JSON yang ada tanpa menambah entri baru.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for `collect_real_benchmark.py`."""
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.render_markdown is not None:
        entries = load_entries(args.render_markdown)
        sys.stdout.write(render_markdown_table(entries))
        return 0

    if args.export_dir is None or not args.profile_id:
        parser.error("--export-dir dan --profile-id wajib diisi kecuali memakai --render-markdown.")

    _, markdown = collect_real_benchmark(
        args.export_dir,
        profile_id=args.profile_id,
        profile_label=args.profile_label,
        map_count=args.map_count,
        cache_state=args.cache_state,
        cost_usd=args.cost_usd,
        peak_ram_gb=args.peak_ram_gb,
        notes=args.notes,
        out_path=args.out,
    )
    sys.stdout.write(markdown)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
