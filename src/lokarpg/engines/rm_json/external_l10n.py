"""External localization adapters (e.g. Hendrix_Localization CSV)."""

from __future__ import annotations

import csv
import json
import logging
import os
import re
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from lokarpg.core.models import (
    EncryptedOrCorruptDataError,
    ExternalLocalizationInfo,
    PluginFlags,
    ProjectProfile,
    TextUnit,
)
from lokarpg.core.shield import tokenize_mv_escapes
from lokarpg.engines.rm_json.inspector import _check_json_nesting_depth

if TYPE_CHECKING:
    from lokarpg.core.layout import LayoutConfig

MAX_CSV_FILE_BYTES = 50 * 1024 * 1024
logger = logging.getLogger(__name__)
MAX_STAGED_CSV_FILE_BYTES = 100 * 1024 * 1024  # 2x source cap for EN/JP->ID expansion
_NON_LANG_HEADERS_CF: frozenset[str] = frozenset({"change", "excluded", "original"})
_LANG_ALIASES_CF: dict[str, tuple[str, ...]] = {
    "ja": ("ja", "ja_jp", "ja-jp", "jp"),
    "en": ("en", "en_us", "en-us", "en_gb", "en-gb"),
}
_SENTENCE_PUNCT_RE = re.compile(r"[.!?…。！？]")
_WORDWRAP_TAG_RE = re.compile(r"<wordwrap>", re.IGNORECASE)


@contextmanager
def _csv_field_size_limit(min_limit: int = 10 * 1024 * 1024) -> Iterator[None]:
    """Temporarily raise csv field size limit, restoring the previous value on exit."""
    prev = csv.field_size_limit()
    if prev >= min_limit:
        yield
        return
    target = min_limit
    changed = False
    while target > prev and target > 128 * 1024:
        try:
            csv.field_size_limit(target)
            changed = True
            break
        except OverflowError:
            target //= 2
    try:
        yield
    finally:
        if changed:
            csv.field_size_limit(prev)


def _check_csv_file_size(csv_path: Path) -> None:
    if csv_path.stat().st_size > MAX_CSV_FILE_BYTES:
        raise ValueError(
            f"External localization CSV exceeds {MAX_CSV_FILE_BYTES} bytes limit: {csv_path.name}"
        )


def _resolve_contained_csv_path(project_root: Path, file_rel_path: str) -> Path:
    """Resolve a relative CSV path and reject traversal outside `project_root`."""
    root_resolved = project_root.resolve()
    candidate = (root_resolved / file_rel_path).resolve()
    if not candidate.is_relative_to(root_resolved):
        raise ValueError(f"External localization path escapes project root: {file_rel_path!r}")
    return candidate


def _detect_csv_encoding(csv_path: Path) -> str:
    """Return `'utf-8-sig'`, `'utf-8'`, or `'cp932'`, raising `ValueError` otherwise."""
    with csv_path.open("rb") as handle:
        head = handle.read(4)
    if head.startswith(b"\xef\xbb\xbf"):
        try:
            with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
                while handle.read(65536):
                    pass
            return "utf-8-sig"
        except UnicodeDecodeError as exc:
            raise ValueError(
                f"Invalid UTF-8 BOM CSV encoding for {csv_path.name}: expected valid UTF-8"
            ) from exc
    for candidate in ("utf-8", "cp932"):
        try:
            with csv_path.open("r", encoding=candidate, newline="") as handle:
                while handle.read(65536):
                    pass
            return candidate
        except UnicodeDecodeError:
            continue
    raise ValueError(f"Unsupported CSV encoding for {csv_path.name}: expected UTF-8 or CP932")


def _detect_csv_format(csv_path: Path) -> tuple[str, str]:
    """Return `(encoding, lineterminator)` matching the original CSV file."""
    encoding = _detect_csv_encoding(csv_path)
    in_quotes = False
    prev_cr = False
    first_chunk = True
    with csv_path.open("rb") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            if first_chunk:
                first_chunk = False
                if chunk.startswith(b"\xef\xbb\xbf"):
                    chunk = chunk[3:]
            # Ignore embedded newlines inside quoted fields so multi-KB fields
            # do not mask the true record terminator.
            for byte in chunk:
                if byte == 0x22:  # '"'
                    in_quotes = not in_quotes
                    prev_cr = False
                elif byte == 0x0A:  # '\n'
                    if not in_quotes:
                        return encoding, "\r\n" if prev_cr else "\n"
                    prev_cr = False
                elif byte == 0x0D:  # '\r'
                    prev_cr = True
                else:
                    prev_cr = False
    return encoding, "\n"


def _detect_csv_delimiter(csv_path: Path, encoding: str | None = None) -> str:
    """Detect whether the CSV header uses comma or semicolon outside quoted fields."""
    enc = encoding or _detect_csv_encoding(csv_path)
    commas = 0
    semicolons = 0
    in_quotes = False
    max_scan = 65536
    scanned = 0
    with csv_path.open("r", encoding=enc, newline="") as handle:
        while scanned < max_scan:
            chunk = handle.read(4096)
            if not chunk:
                break
            idx = 0
            length = len(chunk)
            while idx < length:
                ch = chunk[idx]
                if ch == '"':
                    if in_quotes and idx + 1 < length and chunk[idx + 1] == '"':
                        idx += 2
                        continue
                    in_quotes = not in_quotes
                elif not in_quotes:
                    if ch in ("\n", "\r"):
                        return ";" if semicolons > commas else ","
                    if ch == ",":
                        commas += 1
                    elif ch == ";":
                        semicolons += 1
                idx += 1
            scanned += length
    if semicolons > commas:
        return ";"
    return ","


def _is_hendrix_section_marker(text: str) -> bool:
    norm = text.replace("\r\n", "\n").replace("\r", "\n")
    return norm.startswith("\n[") and norm.endswith("]\n") and "\n" not in norm.strip("\n")


def _has_non_empty_column_value(rows: list[list[str]], col_idx: int) -> bool:
    return any(
        col_idx < len(row)
        and row[col_idx].strip() != ""
        and not _is_hendrix_section_marker(row[col_idx])
        for row in rows[1:]
    )


def _find_source_language_col(
    rows: list[list[str]],
    headers: list[str],
    target_cf: str,
) -> int:
    """Pick the first non-empty column matching `target_cf`, falling back to first match."""
    first_match = -1
    for idx, col in enumerate(headers):
        if col.casefold() != target_cf:
            continue
        if first_match == -1:
            first_match = idx
        if _has_non_empty_column_value(rows, idx):
            return idx
    return first_match


_SPEAKER_TAG_RE = re.compile(r"^\\(?:n|nc|nr|nw)<[^>\r\n]+>\s*", re.IGNORECASE)


def has_csv_formula_prefix(text: str) -> bool:
    """Return True if a CSV cell starts with a spreadsheet formula trigger (`=`, `+`, `-`, `@`)."""
    stripped_lead = text.lstrip(" \t\r\n")
    return stripped_lead.startswith(("=", "+", "-", "@"))


def _is_protected_csv_text(text: str, protected_literals: frozenset[str]) -> bool:
    stripped = text.strip()
    if not stripped or not protected_literals:
        return False
    if stripped in protected_literals:
        return True
    without_tag = _SPEAKER_TAG_RE.sub("", stripped, count=1).strip()
    return bool(without_tag and without_tag in protected_literals)


def _parse_hendrix_language_font_size(params: Mapping[str, Any], lang_symbol: str) -> int | None:
    """Return configured positive FontSize for `lang_symbol` in Hendrix `Languages`, if any."""
    target_cf = lang_symbol.strip().casefold()
    if not target_cf:
        return None
    raw_langs = params.get("Languages")
    if isinstance(raw_langs, str):
        try:
            _check_json_nesting_depth(raw_langs, path="Hendrix_Localization.Languages")
            raw_langs = json.loads(raw_langs)
        except (
            json.JSONDecodeError,
            TypeError,
            ValueError,
            RecursionError,
            EncryptedOrCorruptDataError,
        ):
            return None
    if not isinstance(raw_langs, list):
        return None

    for entry in raw_langs:
        if isinstance(entry, str):
            try:
                _check_json_nesting_depth(entry, path="Hendrix_Localization.Languages")
                entry = json.loads(entry)
            except (
                json.JSONDecodeError,
                TypeError,
                ValueError,
                RecursionError,
                EncryptedOrCorruptDataError,
            ):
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

    root_resolved = project_root.resolve()
    csv_resolved = (app_root / "game_messages.csv").resolve()
    if not csv_resolved.is_relative_to(root_resolved) or not csv_resolved.is_file():
        return None

    _check_csv_file_size(csv_resolved)
    with _csv_field_size_limit():
        encoding = _detect_csv_encoding(csv_resolved)
        delimiter = _detect_csv_delimiter(csv_resolved, encoding=encoding)
        with csv_resolved.open("r", encoding=encoding, newline="") as handle:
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
        candidates: list[str] = [pref_cf]
        for alias in _LANG_ALIASES_CF.get(pref_cf, ()):
            if alias not in candidates:
                candidates.append(alias)
        for cand in candidates:
            for idx, col in enumerate(headers):
                if col.casefold() == cand and _has_non_empty_column_value(rows, idx):
                    selected_source_language = col
                    break
            if selected_source_language:
                break

    file_rel_path = csv_resolved.relative_to(root_resolved).as_posix()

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


def extract_hendrix_csv(
    profile: ProjectProfile,
    *,
    protected_literals: frozenset[str] = frozenset(),
) -> tuple[list[TextUnit], tuple[int, ...]]:
    """Extract translatable TextUnits from Hendrix_Localization game_messages.csv."""
    info = profile.external_localization
    if info is None or not info.selected_source_language:
        return [], ()

    csv_path = _resolve_contained_csv_path(profile.project_root, info.file_rel_path)
    _check_csv_file_size(csv_path)
    with _csv_field_size_limit():
        encoding = _detect_csv_encoding(csv_path)
        with csv_path.open("r", encoding=encoding, newline="") as handle:
            rows = list(csv.reader(handle, delimiter=info.delimiter))
    if not rows:
        return [], ()

    headers = [cell.strip() for cell in rows[0]]
    target_cf = info.selected_source_language.casefold()
    col_idx = _find_source_language_col(rows, headers, target_cf)
    if col_idx == -1:
        return [], ()

    file_name = Path(info.file_rel_path).name
    units: list[TextUnit] = []
    row_indices: list[int] = []

    for row_idx, row in enumerate(rows[1:], start=2):
        if col_idx >= len(row):
            continue
        raw_text = row[col_idx]
        if not raw_text.strip() or _is_hendrix_section_marker(raw_text):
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
                protected_logic=_is_protected_csv_text(raw_text, protected_literals),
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


def _should_insert_csv_page_pauses(
    raw_src: str,
    core: str,
    *,
    source_lang: str,
) -> bool:
    if _classify_csv_bucket(raw_src) != "DIALOGUE":
        return False
    if "\\!" in core or "\\^" in core:
        return False
    if (source_lang or "").strip().casefold() not in _LANG_ALIASES_CF["ja"]:
        stripped = raw_src.strip()
        if "\n" not in stripped and len(stripped) <= 24 and len(stripped.split()) <= 3:
            return False
    return True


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
    *,
    font_path_override: Path | None = None,
    force_fallback: bool = False,
) -> Path:
    """Inject translations into the target language column of game_messages.csv."""
    info = profile.external_localization
    if info is None or not info.selected_source_language:
        raise ValueError("Project does not have an active external localization source")

    src_path = _resolve_contained_csv_path(profile.project_root, info.file_rel_path)
    _check_csv_file_size(src_path)
    with _csv_field_size_limit():
        encoding, lineterminator = _detect_csv_format(src_path)
        with src_path.open("r", encoding=encoding, newline="") as handle:
            src_rows = list(csv.reader(handle, delimiter=info.delimiter))
    if not src_rows:
        raise ValueError(f"Empty CSV source file: {src_path}")

    headers = [cell.strip() for cell in src_rows[0]]
    target_cf = info.selected_source_language.casefold()
    target_idx = _find_source_language_col(src_rows, headers, target_cf)
    if target_idx == -1:
        raise ValueError(f"Target column {info.selected_source_language!r} missing in {src_path}")
    orig_idx = next((i for i, col in enumerate(headers) if col.casefold() == "original"), -1)

    measurer = None
    eff_width_no_face = 0.0
    eff_width_face = 0.0
    if layout_config is not None:
        from lokarpg.core.layout import TextWidthMeasurer, has_dynamic_face_code

        measurer = TextWidthMeasurer(
            profile,
            config=layout_config,
            font_path_override=font_path_override,
            force_fallback=force_fallback,
        )
        eff_width_no_face = layout_config.effective_width(has_face=False)
        eff_width_face = layout_config.effective_width(has_face=True)

    file_name = Path(info.file_rel_path).name
    out_rows: list[list[str]] = [list(src_rows[0])]
    for row_idx, row in enumerate(src_rows[1:], start=2):
        new_row = list(row)
        unit_id = f"ext_csv:{file_name}:r{row_idx}"
        if unit_id in translations and target_idx < len(new_row):
            raw_src = new_row[target_idx].replace("\r\n", "\n").replace("\r", "\n")
            tr_text = translations[unit_id].replace("\r\n", "\n").replace("\r", "\n")
            lead_len = len(raw_src) - len(raw_src.lstrip("\n"))
            trail_len = len(raw_src) - len(raw_src.rstrip("\n"))
            core = tr_text.strip("\n") if (lead_len > 0 or trail_len > 0) else tr_text
            has_wordwrap = (
                _WORDWRAP_TAG_RE.search(core) is not None
                or _WORDWRAP_TAG_RE.search(raw_src) is not None
            )
            if measurer is not None and not has_wordwrap:
                from lokarpg.core.layout import wrap_text_to_lines

                row_has_face = has_dynamic_face_code(raw_src) or has_dynamic_face_code(core)
                row_eff_width = eff_width_face if row_has_face else eff_width_no_face
                wrapped_lines: list[str] = []
                for subline in core.split("\n"):
                    if subline and measurer.measure_line(subline) > row_eff_width:
                        sub_wrapped, _ = wrap_text_to_lines(
                            subline,
                            max_width=row_eff_width,
                            measurer=measurer,
                        )
                        wrapped_lines.extend(sub_wrapped)
                    else:
                        wrapped_lines.append(subline)
                if layout_config is not None and _should_insert_csv_page_pauses(
                    raw_src,
                    core,
                    source_lang=info.selected_source_language,
                ):
                    wrapped_lines = _insert_page_boundary_pauses(
                        wrapped_lines,
                        layout_config.default_rows,
                    )
                core = "\n".join(wrapped_lines)
            new_row[target_idx] = _preserve_edge_newlines(raw_src, core)
        out_rows.append(new_row)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{output_path.name}.",
        suffix=".tmp",
        dir=output_path.parent,
    )
    tmp_path = Path(tmp_name)
    write_encoding = encoding
    try:
        try:
            with os.fdopen(fd, "w", encoding=write_encoding, newline="") as handle:
                writer = csv.writer(handle, delimiter=info.delimiter, lineterminator=lineterminator)
                writer.writerows(out_rows)
                handle.flush()
                os.fsync(handle.fileno())
        except UnicodeEncodeError:
            if write_encoding != "cp932":
                raise
            write_encoding = "utf-8-sig"
            logger.warning(
                "Hendrix CSV %s contains characters outside CP932; falling back to utf-8-sig",
                output_path.name,
            )
            with tmp_path.open("w", encoding=write_encoding, newline="") as handle:
                writer = csv.writer(handle, delimiter=info.delimiter, lineterminator=lineterminator)
                writer.writerows(out_rows)
                handle.flush()
                os.fsync(handle.fileno())

        with (
            _csv_field_size_limit(),
            tmp_path.open("r", encoding=write_encoding, newline="") as handle,
        ):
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

        os.replace(tmp_path, output_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise

    return output_path
