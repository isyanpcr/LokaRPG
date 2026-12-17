"""External localization adapters (e.g. Hendrix_Localization CSV)."""

from __future__ import annotations

import csv
import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from lokarpg.core.models import (
    ExternalLocalizationInfo,
    PluginFlags,
    ProjectProfile,
    TextUnit,
)
from lokarpg.core.shield import tokenize_mv_escapes

if TYPE_CHECKING:
    from lokarpg.core.layout import LayoutConfig

_NON_LANG_HEADERS_CF: frozenset[str] = frozenset({"change", "excluded", "original"})
_SENTENCE_PUNCT_RE = re.compile(r"[.!?…]")


def _detect_csv_delimiter(csv_path: Path) -> str:
    """Detect whether the CSV header uses comma or semicolon."""
    with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
        first_line = handle.readline()
    if first_line.count(";") > first_line.count(","):
        return ";"
    return ","


def _has_non_empty_column_value(rows: list[list[str]], col_idx: int) -> bool:
    return any(col_idx < len(row) and row[col_idx].strip() != "" for row in rows[1:])


def _parse_hendrix_language_font_size(params: Mapping[str, Any], lang_symbol: str) -> int | None:
    """Return configured positive FontSize for `lang_symbol` in Hendrix `Languages`, if any."""
    target_cf = lang_symbol.strip().casefold()
    if not target_cf:
        return None
    raw_langs = params.get("Languages")
    if isinstance(raw_langs, str):
        try:
            raw_langs = json.loads(raw_langs)
        except (json.JSONDecodeError, TypeError, ValueError):
            return None
    if not isinstance(raw_langs, list):
        return None

    for entry in raw_langs:
        if isinstance(entry, str):
            try:
                entry = json.loads(entry)
            except (json.JSONDecodeError, TypeError, ValueError):
                continue
        if not isinstance(entry, Mapping):
            continue
        symbol = entry.get("Symbol")
        if not isinstance(symbol, str) or symbol.strip().casefold() != target_cf:
            continue
        raw_fs = entry.get("FontSize")
        if isinstance(raw_fs, int) and not isinstance(raw_fs, bool) and raw_fs > 0:
            return raw_fs
        if isinstance(raw_fs, str) and raw_fs.strip().isdigit():
            parsed = int(raw_fs.strip())
            return parsed if parsed > 0 else None
        return None
    return None


def detect_hendrix_localization(
    project_root: Path,
    app_root: Path,
    plugins: PluginFlags,
    preferred_source_lang: str = "en",
) -> ExternalLocalizationInfo | None:
    """Detect active Hendrix_Localization plugin + game_messages.csv metadata."""
    if not plugins.hendrix_localization:
        return None

    csv_path = app_root / "game_messages.csv"
    if not csv_path.is_file():
        return None

    delimiter = _detect_csv_delimiter(csv_path)
    with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.reader(handle, delimiter=delimiter))
    if not rows:
        return None

    headers = [cell.strip() for cell in rows[0]]
    available_languages = tuple(
        col for col in headers if col and col.casefold() not in _NON_LANG_HEADERS_CF
    )

    params = plugins.plugin_params.get("Hendrix_Localization", {})
    raw_default = params.get("Default Language", "")
    default_language = raw_default.strip().lower() if isinstance(raw_default, str) else ""

    selected_source_language = ""
    pref_cf = preferred_source_lang.strip().casefold()
    if pref_cf:
        for idx, col in enumerate(headers):
            if col.casefold() == pref_cf and _has_non_empty_column_value(rows, idx):
                selected_source_language = col
                break

    try:
        file_rel_path = csv_path.resolve().relative_to(project_root.resolve()).as_posix()
    except ValueError:
        file_rel_path = csv_path.name

    font_size = _parse_hendrix_language_font_size(params, selected_source_language)

    return ExternalLocalizationInfo(
        plugin_name="Hendrix_Localization",
        adapter_kind="hendrix_csv",
        file_rel_path=file_rel_path,
        available_languages=available_languages,
        default_language=default_language,
        selected_source_language=selected_source_language,
        delimiter=delimiter,
        font_size=font_size,
    )


def _classify_csv_bucket(text: str) -> str:
    stripped = text.strip()
    if (
        "\n" not in stripped
        and len(stripped) <= 24
        and len(stripped.split()) <= 3
        and _SENTENCE_PUNCT_RE.search(stripped) is None
    ):
        return "UI_MENU"
    return "DIALOGUE"


def extract_hendrix_csv(profile: ProjectProfile) -> tuple[list[TextUnit], tuple[int, ...]]:
    """Extract translatable TextUnits from Hendrix_Localization game_messages.csv."""
    info = profile.external_localization
    if info is None or not info.selected_source_language:
        return [], ()

    csv_path = profile.project_root / info.file_rel_path
    with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.reader(handle, delimiter=info.delimiter))
    if not rows:
        return [], ()

    headers = [cell.strip() for cell in rows[0]]
    target_cf = info.selected_source_language.casefold()
    col_idx = next((i for i, col in enumerate(headers) if col.casefold() == target_cf), -1)
    if col_idx == -1:
        return [], ()

    file_name = Path(info.file_rel_path).name
    units: list[TextUnit] = []
    row_indices: list[int] = []

    for row_idx, row in enumerate(rows[1:], start=2):
        if col_idx >= len(row):
            continue
        raw_text = row[col_idx]
        if not raw_text.strip():
            continue
        if (
            raw_text.startswith("\n[")
            and raw_text.endswith("]\n")
            and "\n" not in raw_text.strip("\n")
        ):
            continue
        bucket = _classify_csv_bucket(raw_text)
        units.append(
            TextUnit(
                unit_id=f"ext_csv:{file_name}:r{row_idx}",
                file_name=file_name,
                bucket=bucket,  # type: ignore[arg-type]
                source_text=raw_text,
                speaker="NARRATOR",
                location=f"{info.file_rel_path}:row{row_idx}:{info.selected_source_language}",
            )
        )
        row_indices.append(row_idx)

    return units, tuple(row_indices)


def _preserve_edge_newlines(source_text: str, core: str) -> str:
    lead_len = len(source_text) - len(source_text.lstrip("\n"))
    trail_len = len(source_text) - len(source_text.rstrip("\n"))
    if lead_len == 0 and trail_len == 0:
        return core
    lead_nl = "\n" * lead_len
    trail_nl = "\n" * trail_len
    inner = core.strip("\n")
    return f"{lead_nl}{inner}{trail_nl}"


def _has_edge_pause(line: str, *, at_end: bool) -> bool:
    """Return True if `line` has a trailing (or leading) `\\!` wait escape."""
    tokens = list(tokenize_mv_escapes(line))
    idx = len(tokens) - 1 if at_end else 0
    step = -1 if at_end else 1
    while 0 <= idx < len(tokens):
        tok = tokens[idx]
        if tok.kind == "TEXT" and not tok.raw.strip():
            idx += step
            continue
        return tok.kind == "ESCAPE_YANFLY" and tok.raw == "\\!"
    return False


def _insert_page_boundary_pauses(lines: list[str], default_rows: int) -> list[str]:
    """Append `\\!` at page boundaries when wrapped Hendrix lines exceed `default_rows`."""
    if default_rows <= 0 or len(lines) <= default_rows:
        return lines
    out = list(lines)
    for idx in range(default_rows - 1, len(out) - 1, default_rows):
        if not _has_edge_pause(out[idx], at_end=True) and not _has_edge_pause(
            out[idx + 1], at_end=False
        ):
            out[idx] = f"{out[idx]}\\!"
    return out


def inject_hendrix_csv(
    profile: ProjectProfile,
    translations: Mapping[str, str],
    output_path: Path,
    layout_config: LayoutConfig | None = None,
) -> Path:
    """Inject translations into the target language column of game_messages.csv."""
    info = profile.external_localization
    if info is None or not info.selected_source_language:
        raise ValueError("Project does not have an active external localization source")

    src_path = profile.project_root / info.file_rel_path
    with src_path.open("r", encoding="utf-8-sig", newline="") as handle:
        src_rows = list(csv.reader(handle, delimiter=info.delimiter))
    if not src_rows:
        raise ValueError(f"Empty CSV source file: {src_path}")

    headers = [cell.strip() for cell in src_rows[0]]
    target_cf = info.selected_source_language.casefold()
    target_idx = next((i for i, col in enumerate(headers) if col.casefold() == target_cf), -1)
    if target_idx == -1:
        raise ValueError(f"Target column {info.selected_source_language!r} missing in {src_path}")
    orig_idx = next((i for i, col in enumerate(headers) if col.casefold() == "original"), -1)

    measurer = None
    eff_width = 0.0
    if layout_config is not None:
        from lokarpg.core.layout import TextWidthMeasurer

        measurer = TextWidthMeasurer(profile, config=layout_config)
        eff_width = layout_config.effective_width(has_face=False)

    file_name = Path(info.file_rel_path).name
    out_rows: list[list[str]] = [list(src_rows[0])]
    for row_idx, row in enumerate(src_rows[1:], start=2):
        new_row = list(row)
        unit_id = f"ext_csv:{file_name}:r{row_idx}"
        if unit_id in translations and target_idx < len(new_row):
            raw_src = new_row[target_idx]
            tr_text = translations[unit_id]
            lead_len = len(raw_src) - len(raw_src.lstrip("\n"))
            trail_len = len(raw_src) - len(raw_src.rstrip("\n"))
            core = tr_text.strip("\n") if (lead_len > 0 or trail_len > 0) else tr_text
            if measurer is not None:
                from lokarpg.core.layout import wrap_text_to_lines

                wrapped_lines: list[str] = []
                for subline in core.split("\n"):
                    if subline and measurer.measure_line(subline) > eff_width:
                        sub_wrapped, _ = wrap_text_to_lines(
                            subline,
                            max_width=eff_width,
                            measurer=measurer,
                        )
                        wrapped_lines.extend(sub_wrapped)
                    else:
                        wrapped_lines.append(subline)
                if layout_config is not None and _classify_csv_bucket(raw_src) == "DIALOGUE":
                    wrapped_lines = _insert_page_boundary_pauses(
                        wrapped_lines,
                        layout_config.default_rows,
                    )
                core = "\n".join(wrapped_lines)
            new_row[target_idx] = _preserve_edge_newlines(raw_src, core)
        out_rows.append(new_row)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle, delimiter=info.delimiter, lineterminator="\r\n")
        writer.writerows(out_rows)

    with output_path.open("r", encoding="utf-8-sig", newline="") as handle:
        verify_rows = list(csv.reader(handle, delimiter=info.delimiter))

    if len(verify_rows) != len(src_rows):
        raise ValueError(
            f"Hendrix CSV row count mismatch: expected {len(src_rows)}, got {len(verify_rows)}"
        )
    if verify_rows[0] != src_rows[0]:
        raise ValueError("Hendrix CSV header mismatch after injection")
    if orig_idx != -1:
        src_orig = [r[orig_idx] if orig_idx < len(r) else "" for r in src_rows[1:]]
        out_orig = [r[orig_idx] if orig_idx < len(r) else "" for r in verify_rows[1:]]
        if out_orig != src_orig:
            raise ValueError("Hendrix CSV Original column modified during injection")

    return output_path
