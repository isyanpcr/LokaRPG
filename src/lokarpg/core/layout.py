"""RPG Maker MV typography normalization, pixel width measurement, wrapping, and pagination."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from lokarpg.core.models import (
    DialogueBlock,
    EscapeToken,
    LayoutConfig,
    LayoutPlan,
    LayoutReport,
    LayoutWarning,
    ParsedProject,
    ProjectProfile,
    TextUnit,
)
from lokarpg.core.shield import _LEADING_NAMEBOX_RE, tokenize_mv_escapes
from lokarpg.engines.base import get_engine_spec

_DEFAULT_BOX_WIDTH = 816
_DEFAULT_PADDING = 36
_DEFAULT_SAFETY_MARGIN = 0.85
_CONSERVATIVE_SAFETY_MARGIN = 0.82
_DEFAULT_ROWS = 4
_DEFAULT_FONT_SIZE = 28
_DEFAULT_FACE_INDENT = 168
_DEFAULT_CHOICE_MARGIN = 72
_MIN_FONT_SIZE = 12
_MAX_FONT_SIZE = 108
_ICON_WIDTH_PX = 34.0
_WIDTH_EPSILON = 1e-6

_TYPO_TRANS = str.maketrans(
    {
        "\u201c": '"',
        "\u201d": '"',
        "\u2018": "'",
        "\u2019": "'",
        "\u2014": "-",
        "\u2013": "-",
        "\u00a0": " ",
        "\u200b": "",
    }
)

_ORPHAN_PUNCT_RE = re.compile(r"^[.,!?;:…)\]”’\"']+$")
_WS_CHUNK_RE = re.compile(r"(\s+)")
_EXPR_TOKEN_RE = re.compile(r"\s*([+-]|[A-Za-z_][A-Za-z0-9_.]*|\d+(?:\.\d+)?)\s*")


def _apply_ascii_typography(span: str) -> str:
    return span.replace("\u2026", "...").translate(_TYPO_TRANS)


def normalize_typography(text: str) -> str:
    """Normalize typographic punctuation to ASCII on text spans without touching escapes."""
    if not text:
        return text
    tokens = tokenize_mv_escapes(text)
    out: list[str] = []
    for tok in tokens:
        if tok.kind == "TEXT":
            out.append(_apply_ascii_typography(tok.raw))
        elif tok.kind == "ESCAPE_YANFLY" and _LEADING_NAMEBOX_RE.match(tok.raw):
            lt_pos = tok.raw.find("<")
            gt_pos = tok.raw.rfind(">")
            if lt_pos != -1 and gt_pos > lt_pos:
                inner = _apply_ascii_typography(tok.raw[lt_pos + 1 : gt_pos])
                out.append(f"{tok.raw[: lt_pos + 1]}{inner}{tok.raw[gt_pos:]}")
            else:
                out.append(tok.raw)
        else:
            out.append(tok.raw)
    return "".join(out)


def _eval_layout_expr(raw: str, symbols: Mapping[str, int]) -> int | None:
    """Evaluate simple integer and identifier addition/subtraction plugin expressions safely."""
    pos = 0
    length = len(raw)
    total = 0
    sign = 1
    expect_operand = True

    while pos < length:
        if raw[pos].isspace():
            pos += 1
            continue
        match = _EXPR_TOKEN_RE.match(raw, pos)
        if match is None or match.start() != pos:
            return None
        tok = match.group(1)
        pos = match.end()

        if tok in ("+", "-"):
            if expect_operand:
                return None
            sign = 1 if tok == "+" else -1
            expect_operand = True
            continue

        if not expect_operand:
            return None
        if tok in symbols:
            val = symbols[tok]
        else:
            try:
                val = int(float(tok))
            except ValueError:
                return None
        total += sign * val
        expect_operand = False

    return None if expect_operand else total


def _parse_int_param(
    params: Mapping[str, Any],
    keys: Sequence[str],
    default: int,
    *,
    symbols: Mapping[str, int] | None = None,
    min_positive: int | None = None,
) -> int:
    sym_map = symbols or {}
    for key in keys:
        if key not in params:
            continue
        raw = params[key]
        if isinstance(raw, bool):
            continue
        parsed: int | None = None
        if isinstance(raw, (int, float)):
            parsed = int(raw)
        elif isinstance(raw, str) and raw.strip():
            parsed = _eval_layout_expr(raw.strip(), sym_map)
        if parsed is None:
            continue
        if min_positive is not None and parsed < min_positive:
            continue
        return parsed
    return default


def _parse_bool_param(params: Mapping[str, Any], keys: Sequence[str], default: bool) -> bool:
    for key in keys:
        if key not in params:
            continue
        raw = params[key]
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, str):
            low = raw.strip().lower()
            if low == "true":
                return True
            if low == "false":
                return False
    return default


def resolve_layout_config(
    profile: ProjectProfile,
    *,
    used_fallback_font: bool = False,
) -> LayoutConfig:
    """Derive effective box geometry and plugin flags from active js/plugins.js settings."""
    plugins = profile.plugins
    params_map = plugins.plugin_params
    spec = get_engine_spec(profile.engine)

    box_width = profile.ui_area_width or spec.default_box_width
    font_size = profile.system_font_size or spec.default_font_size
    default_rows = _DEFAULT_ROWS
    face_indent = _DEFAULT_FACE_INDENT
    yep_word_wrap = False

    if plugins.yep_core_engine:
        yep_core = params_map.get("YEP_CoreEngine", {})
        screen_w = _parse_int_param(
            yep_core,
            ("Screen Width",),
            box_width,
            symbols={"Graphics.width": box_width},
            min_positive=1,
        )
        box_width = _parse_int_param(
            yep_core,
            ("Box Width",),
            screen_w,
            symbols={"Graphics.width": screen_w, "Graphics.boxWidth": screen_w},
            min_positive=1,
        )
        font_size = _parse_int_param(yep_core, ("Font Size",), font_size, min_positive=1)

    if plugins.yep_message_core:
        yep_msg = params_map.get("YEP_MessageCore", {})
        box_width = _parse_int_param(
            yep_msg,
            ("Default Width",),
            box_width,
            symbols={"Graphics.boxWidth": box_width, "Graphics.width": box_width},
            min_positive=1,
        )
        default_rows = _parse_int_param(yep_msg, ("Default Rows",), default_rows, min_positive=1)
        font_size = _parse_int_param(yep_msg, ("Font Size",), font_size, min_positive=1)
        face_indent = _parse_int_param(
            yep_msg,
            ("Face Indent",),
            face_indent,
            symbols={"Window_Base._faceWidth": 144},
            min_positive=0,
        )
        yep_word_wrap = _parse_bool_param(yep_msg, ("Word Wrapping",), yep_word_wrap)

    if plugins.galv_message_busts:
        galv_busts = params_map.get("GALV_MessageBusts", {})
        face_indent = _parse_int_param(galv_busts, ("Text X Offset",), face_indent, min_positive=0)

    box_width = max(240, box_width)
    default_rows = max(1, default_rows)
    font_size = max(_MIN_FONT_SIZE, min(_MAX_FONT_SIZE, font_size))
    face_indent = max(0, face_indent)
    choice_max_width = float(max(120, box_width - _DEFAULT_CHOICE_MARGIN))
    font_label = (
        profile.font.font_filename
        or (profile.font.font_path.name if profile.font.font_path is not None else "")
    ).lower()
    is_custom_non_mplus = bool(font_label) and "mplus" not in font_label
    safety_margin = (
        _CONSERVATIVE_SAFETY_MARGIN
        if (used_fallback_font or is_custom_non_mplus)
        else _DEFAULT_SAFETY_MARGIN
    )

    return LayoutConfig(
        box_width=box_width,
        padding=_DEFAULT_PADDING,
        safety_margin=safety_margin,
        default_rows=default_rows,
        font_size=font_size,
        face_indent=face_indent,
        choice_max_width=choice_max_width,
        yep_word_wrap=yep_word_wrap,
        mog_active=bool(plugins.mog_plugins),
    )


def has_dynamic_face_code(text: str) -> bool:
    """Return True if text contains Yanfly dynamic face commands `\\af[n]` or `\\pf[n]`."""
    return any(
        tok.kind in ("ESCAPE_YANFLY", "ESCAPE_NESTED")
        and tok.code_key.startswith(("\\af[", "\\pf["))
        for tok in tokenize_mv_escapes(text)
    )


def has_pixel_positioning(text: str) -> bool:
    """Return True if text contains absolute pixel positioning `\\px[n]` or `\\py[n]`."""
    return any(
        tok.kind in ("ESCAPE_YANFLY", "ESCAPE_NESTED")
        and tok.code_key.startswith(("\\px[", "\\py["))
        for tok in tokenize_mv_escapes(text)
    )


def _clamp_font_size(size: int) -> int:
    return max(_MIN_FONT_SIZE, min(_MAX_FONT_SIZE, size))


def _step_font_size(tok: EscapeToken, active_size: int, box_base_size: int) -> int:
    if tok.kind == "ESCAPE_SIZE":
        return _clamp_font_size(active_size + (12 if tok.raw == "\\{" else -12))
    if tok.kind == "ESCAPE_YANFLY":
        if tok.code_key == "\\fr":
            return _clamp_font_size(box_base_size)
        if tok.code_key.startswith("\\fs[") and tok.code_key.endswith("]"):
            arg = tok.code_key[4:-1]
            if arg.lstrip("+-").isdigit():
                return _clamp_font_size(int(arg))
    return active_size


def _fallback_char_width(ch: str, font_size: int) -> float:
    if ch == " ":
        return 0.30 * font_size
    if ch in "ilI1!|.,:;'\"`":
        return 0.34 * font_size
    if ch in "MW@#%&":
        return 0.82 * font_size
    if ord(ch) > 0x2E7F:
        return 1.0 * font_size
    if ch.isupper():
        return 0.66 * font_size
    return 0.54 * font_size


class TextWidthMeasurer:
    """Visual pixel-width measurer using Pillow getlength() with heuristic fallback."""

    def __init__(
        self,
        profile: ProjectProfile,
        *,
        config: LayoutConfig | None = None,
        font_path_override: Path | None = None,
        force_fallback: bool = False,
    ) -> None:
        self.profile = profile
        self.config = config or resolve_layout_config(profile)
        self._font_path = font_path_override or profile.font.font_path
        self._font_cache: dict[int, Any] = {}
        self._fallback = force_fallback or self._font_path is None
        self._actor_names_by_id = profile.database.actor_names_by_id
        self._currency_unit = profile.currency_unit or "G"

        if (
            not self._fallback
            and self._font_path is not None
            and not self._load_font(self.config.font_size)
        ):
            self._fallback = True
        if config is None and self._fallback:
            self.config = resolve_layout_config(profile, used_fallback_font=True)

    @property
    def using_fallback_font(self) -> bool:
        """Return True if Pillow TrueType font loading fell back to char heuristics."""
        return self._fallback

    @property
    def effective_font_path(self) -> Path | None:
        """Return resolved font path used for Pillow TrueType measurement, if any."""
        return self._font_path

    def _load_font(self, font_size: int) -> Any | None:
        clamped = _clamp_font_size(font_size)
        if clamped in self._font_cache:
            return self._font_cache[clamped]
        if self._fallback or self._font_path is None or not self._font_path.is_file():
            return None
        try:
            from PIL import ImageFont

            font = ImageFont.truetype(str(self._font_path), size=clamped)
        except (ImportError, OSError):
            return None
        self._font_cache[clamped] = font
        return font

    def measure_text(self, text: str, *, font_size: int | None = None) -> float:
        """Measure advance width of plain text in pixels via Pillow getlength()."""
        if not text:
            return 0.0
        size = _clamp_font_size(self.config.font_size if font_size is None else font_size)
        font = None if self._fallback else self._load_font(size)
        if font is not None:
            return float(font.getlength(text))
        return sum(_fallback_char_width(ch, size) for ch in text)

    def _actor_placeholder_name(self, tok: EscapeToken, font_size: int) -> str:
        if tok.code_key.startswith("\\n["):
            inner = tok.code_key[3:-1]
            if inner.lstrip("+-").isdigit():
                name = self._actor_names_by_id.get(int(inner))
                if name:
                    return name
        if self._actor_names_by_id:
            return max(
                self._actor_names_by_id.values(),
                key=lambda name: self.measure_text(name, font_size=font_size),
            )
        return "Character"

    def measure_tokens(
        self,
        tokens: Sequence[EscapeToken],
        *,
        base_font_size: int | None = None,
    ) -> tuple[float, int]:
        """Measure pixel width of tokenized text and return `(width_px, ending_font_size)`."""
        box_base = _clamp_font_size(self.config.font_size)
        active_size = _clamp_font_size(box_base if base_font_size is None else base_font_size)
        total = 0.0
        plain_buf: list[str] = []

        def flush_plain() -> None:
            nonlocal total
            if plain_buf:
                total += self.measure_text("".join(plain_buf), font_size=active_size)
                plain_buf.clear()

        for tok in tokens:
            if tok.kind == "TEXT":
                plain_buf.append(tok.raw)
                continue
            if tok.kind == "ESCAPE_LITERAL":
                plain_buf.append("\\")
                continue

            flush_plain()
            lower = tok.code_key
            next_size = _step_font_size(tok, active_size, box_base)
            if next_size != active_size or tok.kind == "ESCAPE_SIZE" or lower == "\\fr":
                active_size = next_size
                continue
            if lower.startswith("\\fs["):
                active_size = next_size
                continue

            if lower.startswith("\\i["):
                total += _ICON_WIDTH_PX
            elif lower.startswith(("\\n[", "\\p[")):
                total += self.measure_text(
                    self._actor_placeholder_name(tok, active_size),
                    font_size=active_size,
                )
            elif lower.startswith("\\v["):
                total += self.measure_text("9999", font_size=active_size)
            elif lower == "\\g":
                total += self.measure_text(self._currency_unit, font_size=active_size)

        flush_plain()
        return total, active_size

    def measure_line(self, line: str, *, base_font_size: int | None = None) -> float:
        """Measure the visual pixel width of a single formatted MV line."""
        width, _ = self.measure_tokens(tokenize_mv_escapes(line), base_font_size=base_font_size)
        return width


def _is_punct_only_cluster(raw_cluster: str) -> bool:
    plain_parts = [t.raw for t in tokenize_mv_escapes(raw_cluster) if t.kind == "TEXT"]
    joined = "".join(plain_parts)
    return bool(joined) and bool(_ORPHAN_PUNCT_RE.fullmatch(joined))


def _split_tokens_into_clusters(tokens: Sequence[EscapeToken]) -> list[tuple[bool, str]]:
    """Split tokens into `(is_whitespace, raw_chunk)` preserving escapes atomically."""
    raw_chunks: list[tuple[bool, str]] = []
    cur_word: list[str] = []

    def flush_word() -> None:
        if cur_word:
            raw_chunks.append((False, "".join(cur_word)))
            cur_word.clear()

    for tok in tokens:
        if tok.kind != "TEXT":
            cur_word.append(tok.raw)
            continue
        for piece in _WS_CHUNK_RE.split(tok.raw):
            if not piece:
                continue
            if piece.isspace():
                flush_word()
                raw_chunks.append((True, piece))
            else:
                cur_word.append(piece)
    flush_word()

    # Bind trailing punctuation clusters (even with inline escapes) onto the preceding word.
    merged: list[tuple[bool, str]] = []
    for is_ws, chunk in raw_chunks:
        if (
            not is_ws
            and _is_punct_only_cluster(chunk)
            and len(merged) >= 2
            and merged[-1][0]
            and not merged[-2][0]
        ):
            ws_chunk = merged.pop()[1]
            prev_word = merged.pop()[1]
            merged.append((False, f"{prev_word}{ws_chunk}{chunk}"))
        else:
            merged.append((is_ws, chunk))
    return merged


def _advance_font_size(text: str, active_size: int, box_base_size: int) -> int:
    size = active_size
    for tok in tokenize_mv_escapes(text):
        size = _step_font_size(tok, size, box_base_size)
    return size


def _split_plain_oversized_word(
    chunk: str,
    *,
    max_width: float,
    measurer: TextWidthMeasurer,
    font_size: int,
) -> list[str]:
    """Break a single oversized plain-text cluster without splitting MV escape codes."""
    tokens = tokenize_mv_escapes(chunk)
    if any(t.kind != "TEXT" for t in tokens):
        return [chunk]
    out: list[str] = []
    buf = ""
    for ch in chunk:
        candidate = f"{buf}{ch}"
        if buf and measurer.measure_line(candidate, base_font_size=font_size) > max_width:
            out.append(buf)
            buf = ch
        else:
            buf = candidate
    if buf:
        out.append(buf)
    return out or [chunk]


def _hard_wrap_text(
    text: str,
    *,
    max_width: float,
    measurer: TextWidthMeasurer,
    initial_font_size: int,
) -> tuple[list[str], int]:
    base_size = _clamp_font_size(measurer.config.font_size)
    clusters = _split_tokens_into_clusters(tokenize_mv_escapes(text))
    lines: list[str] = []
    current_line = ""
    line_base_size = _clamp_font_size(initial_font_size)
    pending_ws = ""

    for is_ws, chunk in clusters:
        if is_ws:
            pending_ws = chunk if current_line else f"{pending_ws}{chunk}"
            continue

        candidate = f"{current_line}{pending_ws}{chunk}" if current_line else f"{pending_ws}{chunk}"
        if measurer.measure_line(candidate, base_font_size=line_base_size) <= max_width:
            current_line = candidate
            pending_ws = ""
            continue

        if current_line:
            lines.append(current_line)
            line_base_size = _advance_font_size(current_line, line_base_size, base_size)
            current_line = ""
            pending_ws = ""

        if measurer.measure_line(chunk, base_font_size=line_base_size) <= max_width:
            current_line = chunk
        else:
            pieces = _split_plain_oversized_word(
                chunk,
                max_width=max_width,
                measurer=measurer,
                font_size=line_base_size,
            )
            for piece in pieces[:-1]:
                lines.append(piece)
                line_base_size = _advance_font_size(piece, line_base_size, base_size)
            current_line = pieces[-1]

    if current_line:
        lines.append(current_line)
        line_base_size = _advance_font_size(current_line, line_base_size, base_size)

    return lines, line_base_size


def wrap_text_to_lines(
    text: str,
    *,
    max_width: float,
    measurer: TextWidthMeasurer,
    word_wrap_mode: bool = False,
    initial_font_size: int | None = None,
) -> tuple[list[str], int]:
    """Wrap one paragraph for Path A (YEP WordWrap) or Path B (Vanilla hard-wrap)."""
    base_size = _clamp_font_size(measurer.config.font_size)
    cur_size = _clamp_font_size(base_size if initial_font_size is None else initial_font_size)
    if not text:
        return [], cur_size

    if word_wrap_mode or "<wordwrap>" in text.lower():
        end_size = _advance_font_size(text, cur_size, base_size)
        return [text], end_size

    return _hard_wrap_text(
        text,
        max_width=max_width,
        measurer=measurer,
        initial_font_size=cur_size,
    )


def _split_by_br_tokens(text: str) -> list[str]:
    """Split a paragraph at `<br>` escape tokens while keeping inline text intact."""
    segments: list[list[str]] = [[]]
    for tok in tokenize_mv_escapes(text):
        if tok.kind == "ESCAPE_YANFLY" and tok.code_key == "<br>":
            segments.append([])
        else:
            segments[-1].append(tok.raw)
    return ["".join(parts) for parts in segments]


def _simulate_wordwrap_visual_lines(
    line: str,
    *,
    max_width: float,
    measurer: TextWidthMeasurer,
    font_size: int,
) -> tuple[list[str], int]:
    """Simulate visual rows of a Path A line (splitting `<br>` then soft-wrapping)."""
    if line == "":
        return [""], font_size

    br_chunks = _split_by_br_tokens(line)
    out_rows: list[str] = []
    cur_size = font_size
    for idx, chunk in enumerate(br_chunks):
        wrapped, cur_size = _hard_wrap_text(
            chunk,
            max_width=max_width,
            measurer=measurer,
            initial_font_size=cur_size,
        )
        if not wrapped:
            wrapped = [""]
        if idx < len(br_chunks) - 1:
            # Mark end of explicit <br> break so joining back restores <br>.
            out_rows.extend(wrapped[:-1])
            out_rows.append(f"{wrapped[-1]}<br>")
        else:
            out_rows.extend(wrapped)
    return out_rows, cur_size


def _estimate_wordwrap_rows(
    line: str,
    *,
    max_width: float,
    measurer: TextWidthMeasurer,
    font_size: int,
) -> int:
    rows, _ = _simulate_wordwrap_visual_lines(
        line,
        max_width=max_width,
        measurer=measurer,
        font_size=font_size,
    )
    return len(rows)


def _join_wordwrap_page_rows(rows: Sequence[str], *, prepend_wordwrap: bool) -> str:
    """Reassemble simulated visual rows belonging to the same paragraph onto one 401 line."""
    parts: list[str] = []
    for idx, row in enumerate(rows):
        if idx == 0 or parts[-1].endswith("<br>"):
            parts.append(row)
        elif row:
            parts.append(f" {row}")
    joined = "".join(parts).removesuffix("<br>")
    if prepend_wordwrap and "<wordwrap>" not in joined.lower():
        joined = f"<WordWrap>{joined}"
    return joined


def _extract_leading_namebox(lines: Sequence[str]) -> str:
    for line in lines:
        if line == "":
            continue
        scan = line.lstrip()
        while True:
            m = _LEADING_NAMEBOX_RE.match(scan)
            if m is not None:
                return m.group(0)
            tokens = tokenize_mv_escapes(scan)
            if tokens and tokens[0].kind == "ESCAPE_COLOR":
                scan = scan[len(tokens[0].raw) :].lstrip()
                continue
            return ""
    return ""


def _strip_caret_tokens(lines: Sequence[str]) -> tuple[list[str], bool]:
    had_caret = False
    cleaned: list[str] = []
    for line in lines:
        tokens = tokenize_mv_escapes(line)
        if any(t.kind == "ESCAPE_CARET" for t in tokens):
            had_caret = True
            cleaned.append("".join(t.raw for t in tokens if t.kind != "ESCAPE_CARET"))
        else:
            cleaned.append(line)
    return cleaned, had_caret


def _strip_boundary_pause(line: str) -> str:
    """Remove trailing `\\!` pause escapes without touching literal `\\\\!`."""
    tokens = list(tokenize_mv_escapes(line))
    trailing_keep: list[EscapeToken] = []
    while tokens:
        last = tokens[-1]
        is_blank_text = last.kind == "TEXT" and not last.raw.strip()
        is_style_tail = last.kind in ("ESCAPE_COLOR", "ESCAPE_SIZE") or (
            last.kind == "ESCAPE_YANFLY" and last.code_key == "\\fr"
        )
        if is_blank_text or is_style_tail:
            trailing_keep.append(tokens.pop())
        else:
            break

    while tokens and tokens[-1].kind == "ESCAPE_YANFLY" and tokens[-1].raw == "\\!":
        tokens.pop()

    tokens.extend(reversed(trailing_keep))
    return "".join(t.raw for t in tokens)


def _format_style_carry(
    active_color: str | None,
    size_steps: int,
    explicit_fs: str | None,
) -> str:
    size_parts: list[str] = []
    if explicit_fs is not None:
        size_parts.append(explicit_fs)
    if size_steps > 0:
        size_parts.append("\\{" * size_steps)
    elif size_steps < 0:
        size_parts.append("\\}" * (-size_steps))
    return f"{active_color or ''}{''.join(size_parts)}"


def _prepend_carry_to_line(line: str, namebox: str, style_carry: str) -> str:
    nb_match = _LEADING_NAMEBOX_RE.match(line)
    if nb_match is not None:
        end = nb_match.end()
        return f"{line[:end]}{style_carry}{line[end:]}"
    return f"{namebox}{style_carry}{line}"


def _build_wordwrap_raw_pages(
    lines: Sequence[str],
    *,
    max_rows: int,
    max_width: float,
    measurer: TextWidthMeasurer,
) -> list[list[str]]:
    """Pack Path A lines into pages respecting visual row count after `<br>` and soft-wrap."""
    para_streams: list[tuple[bool, list[str]]] = []
    cur_size = measurer.config.font_size
    for line in lines:
        if line == "":
            para_streams.append((False, [""]))
            continue
        has_ww = "<wordwrap>" in line.lower()
        vis_rows, cur_size = _simulate_wordwrap_visual_lines(
            line,
            max_width=max_width,
            measurer=measurer,
            font_size=cur_size,
        )
        para_streams.append((has_ww, vis_rows))

    total_vis = sum(len(rows) for _, rows in para_streams)
    if total_vis <= max_rows:
        return [list(lines)]

    pages: list[list[str]] = []
    cur_page: list[str] = []
    cur_vis = 0

    def flush_page() -> None:
        nonlocal cur_vis
        while cur_page and cur_page[-1] == "":
            cur_page.pop()
        if cur_page:
            pages.append(list(cur_page))
            cur_page.clear()
        cur_vis = 0

    for has_ww, rows in para_streams:
        if rows == [""]:
            if cur_page and cur_vis < max_rows:
                cur_page.append("")
                cur_vis += 1
            elif cur_vis >= max_rows:
                flush_page()
            continue

        offset = 0
        while offset < len(rows):
            avail = max_rows - cur_vis
            if avail <= 0:
                flush_page()
                avail = max_rows
            take = min(avail, len(rows) - offset)
            chunk = rows[offset : offset + take]
            prepend_ww = has_ww and offset > 0
            cur_page.append(_join_wordwrap_page_rows(chunk, prepend_wordwrap=prepend_ww))
            cur_vis += len(chunk)
            offset += take
            if cur_vis >= max_rows and offset < len(rows):
                flush_page()

    flush_page()
    return pages


def paginate_dialogue_lines(
    lines: Sequence[str],
    *,
    max_rows: int = 4,
    allow_pagination: bool = True,
    measurer: TextWidthMeasurer | None = None,
    max_width: float | None = None,
    word_wrap_mode: bool = False,
) -> tuple[tuple[str, ...], ...]:
    """Split dialogue lines across `(101, 401+)` boxes while preserving state and carets."""
    if not lines:
        return ()

    if not allow_pagination:
        return (tuple(lines),)

    leading_namebox = _extract_leading_namebox(lines)
    stripped_lines, had_caret = _strip_caret_tokens(lines)

    if word_wrap_mode and measurer is not None and max_width is not None:
        raw_pages = _build_wordwrap_raw_pages(
            stripped_lines,
            max_rows=max_rows,
            max_width=max_width,
            measurer=measurer,
        )
    else:
        if len(lines) <= max_rows:
            return (tuple(lines),)
        raw_pages = []
        cur_page: list[str] = []
        for line in stripped_lines:
            if line == "" and not cur_page:
                continue
            cur_page.append(line)
            if len(cur_page) >= max_rows:
                while cur_page and cur_page[-1] == "":
                    cur_page.pop()
                if cur_page:
                    raw_pages.append(cur_page)
                cur_page = []
        while cur_page and cur_page[-1] == "":
            cur_page.pop()
        if cur_page:
            raw_pages.append(cur_page)

    if len(raw_pages) <= 1:
        if raw_pages and had_caret:
            only = list(raw_pages[0])
            only[-1] = f"{only[-1]}\\^"
            return (tuple(only),)
        return (tuple(raw_pages[0]),) if raw_pages else (tuple(lines),)

    active_color: str | None = None
    size_steps = 0
    explicit_fs: str | None = None
    final_pages: list[tuple[str, ...]] = []

    for page_idx, page_lines in enumerate(raw_pages):
        work_lines = list(page_lines)
        if page_idx > 0:
            style_carry = _format_style_carry(active_color, size_steps, explicit_fs)
            if leading_namebox or style_carry:
                work_lines[0] = _prepend_carry_to_line(
                    work_lines[0],
                    leading_namebox,
                    style_carry,
                )

        is_last_page = page_idx == len(raw_pages) - 1
        if not is_last_page:
            work_lines[-1] = _strip_boundary_pause(work_lines[-1])
        elif had_caret:
            work_lines[-1] = f"{work_lines[-1]}\\^"

        for raw_line in page_lines:
            for tok in tokenize_mv_escapes(raw_line):
                if tok.kind == "ESCAPE_COLOR":
                    active_color = None if tok.code_key == "\\c[0]" else tok.raw
                elif tok.kind == "ESCAPE_SIZE":
                    size_steps += 1 if tok.raw == "\\{" else -1
                elif tok.kind == "ESCAPE_YANFLY":
                    if tok.code_key == "\\fr":
                        active_color = None
                        size_steps = 0
                        explicit_fs = None
                    elif tok.code_key.startswith("\\fs[") and tok.code_key.endswith("]"):
                        explicit_fs = tok.raw
                        size_steps = 0

        final_pages.append(tuple(work_lines))

    return tuple(final_pages)


def _block_scene_key(block: DialogueBlock) -> str:
    if ":cmd" in block.block_id:
        return block.block_id.split(":cmd", 1)[0]
    return block.block_id


def _check_lines_overflow(
    lines: Sequence[str],
    *,
    max_width: float,
    measurer: TextWidthMeasurer,
    unit_id: str,
    file_name: str,
    location: str,
    warnings: list[LayoutWarning],
) -> None:
    cur_size = measurer.config.font_size
    base_size = measurer.config.font_size
    for line in lines:
        if line == "":
            continue
        width, cur_size = measurer.measure_tokens(
            tokenize_mv_escapes(line),
            base_font_size=cur_size,
        )
        if width > max_width + _WIDTH_EPSILON:
            warnings.append(
                LayoutWarning(
                    code="line_overflow",
                    unit_id=unit_id,
                    file_name=file_name,
                    location=location,
                    detail="Wrapped line exceeds safe message box pixel width",
                    measured_px=round(width, 2),
                    max_px=round(max_width, 2),
                )
            )
            return
        cur_size = _advance_font_size(line, cur_size, base_size)


def _is_eligible_unit(unit: TextUnit | None) -> bool:
    return unit is not None and not unit.protected_logic and not unit.unsupported


def apply_layout(
    parsed: ParsedProject,
    translations: Mapping[str, str],
    *,
    font_path_override: Path | None = None,
    force_fallback_font: bool = False,
) -> LayoutPlan:
    """Normalize typography, wrap paragraphs, paginate safe boxes, and flag overflows."""
    initial_fallback = force_fallback_font
    config = resolve_layout_config(parsed.profile, used_fallback_font=initial_fallback)
    measurer = TextWidthMeasurer(
        parsed.profile,
        config=config,
        font_path_override=font_path_override,
        force_fallback=force_fallback_font,
    )
    if measurer.using_fallback_font and not initial_fallback:
        config = resolve_layout_config(parsed.profile, used_fallback_font=True)
        measurer.config = config
    warnings: list[LayoutWarning] = []

    if measurer.using_fallback_font and not force_fallback_font:
        missing_ref = measurer.effective_font_path or parsed.profile.font.font_filename
        if missing_ref is not None:
            ref_name = missing_ref.name if isinstance(missing_ref, Path) else str(missing_ref)
            warnings.append(
                LayoutWarning(
                    code="font_fallback",
                    file_name=ref_name,
                    detail="Pillow failed to load GameFont file; using character width fallback",
                )
            )

    units_by_id: dict[str, TextUnit] = {u.unit_id: u for u in parsed.units}
    normalized: dict[str, str] = {}
    for unit in parsed.units:
        if not _is_eligible_unit(unit) or unit.unit_id not in translations:
            continue
        normalized[unit.unit_id] = normalize_typography(translations[unit.unit_id])

    # Check 102 Choice widths (with optional MOG_ note) without silently truncating.
    for group in parsed.choice_groups:
        for item in group.items:
            unit = units_by_id.get(item.unit_id) if item.unit_id else None
            if item.unsupported or item.unit_id is None or not _is_eligible_unit(unit):
                continue
            cand = normalized.get(item.unit_id, normalize_typography(item.visible_text))
            measured = measurer.measure_line(cand)
            if measured > config.choice_max_width + _WIDTH_EPSILON:
                mog_note = " (MOG active)" if config.mog_active else ""
                warnings.append(
                    LayoutWarning(
                        code="choice_overflow",
                        unit_id=item.unit_id,
                        file_name=group.location.file_name,
                        location=group.group_id,
                        detail=f"Choice label exceeds safe Window_ChoiceList width{mog_note}",
                        measured_px=round(measured, 2),
                        max_px=round(config.choice_max_width, 2),
                    )
                )

    paginated_blocks: dict[str, tuple[tuple[str, ...], ...]] = {}
    paginated_count = 0
    extra_pages_added = 0

    for block in parsed.dialogue_blocks:
        seg_texts: list[str] = []
        for seg in block.segments:
            if seg.is_spacer:
                continue
            unit_obj = units_by_id.get(seg.unit_id) if seg.unit_id else None
            if (
                seg.unit_id is not None
                and _is_eligible_unit(unit_obj)
                and seg.unit_id in normalized
            ):
                seg_texts.append(normalized[seg.unit_id])
            else:
                seg_texts.append(" ".join(seg.original_lines))

        full_text = "\n".join(seg_texts)
        has_face = bool(block.header_parameters and block.header_parameters[0]) or (
            has_dynamic_face_code(full_text)
        )
        max_w = config.effective_width(has_face=has_face)
        word_wrap_active = config.yep_word_wrap or "<wordwrap>" in full_text.lower()

        combined_lines: list[str] = []
        active_font = config.font_size
        block_has_translated_seg = False
        for seg in block.segments:
            if seg.is_spacer:
                combined_lines.append("")
                continue
            unit_obj = units_by_id.get(seg.unit_id) if seg.unit_id else None
            if (
                seg.unit_id is None
                or not _is_eligible_unit(unit_obj)
                or seg.unit_id not in normalized
            ):
                combined_lines.extend(seg.original_lines)
                continue

            block_has_translated_seg = True
            wrapped, active_font = wrap_text_to_lines(
                normalized[seg.unit_id],
                max_width=max_w,
                measurer=measurer,
                word_wrap_mode=word_wrap_active,
                initial_font_size=active_font,
            )
            normalized[seg.unit_id] = "\n".join(wrapped)
            combined_lines.extend(wrapped)

        if not block_has_translated_seg:
            continue

        scene_key = _block_scene_key(block)
        disabled_reason: str | None = None
        if has_pixel_positioning(full_text):
            disabled_reason = "absolute pixel positioning (\\px/\\py)"
        elif scene_key in parsed.logic_scan.index_sensitive_locations:
            disabled_reason = "script call references this._index"

        pages = paginate_dialogue_lines(
            combined_lines,
            max_rows=config.default_rows,
            allow_pagination=(disabled_reason is None),
            measurer=measurer,
            max_width=max_w,
            word_wrap_mode=word_wrap_active,
        )

        if word_wrap_active:
            sim_rows = sum(
                1
                if line == ""
                else _estimate_wordwrap_rows(
                    line,
                    max_width=max_w,
                    measurer=measurer,
                    font_size=config.font_size,
                )
                for line in combined_lines
            )
        else:
            sim_rows = len(combined_lines)
            _check_lines_overflow(
                combined_lines,
                max_width=max_w,
                measurer=measurer,
                unit_id=block.unit_ids[0] if block.unit_ids else block.block_id,
                file_name=block.location.file_name,
                location=block.block_id,
                warnings=warnings,
            )

        if disabled_reason is not None and sim_rows > config.default_rows:
            warnings.append(
                LayoutWarning(
                    code="pagination_disabled",
                    unit_id=block.unit_ids[0] if block.unit_ids else block.block_id,
                    file_name=block.location.file_name,
                    location=block.block_id,
                    detail=f"Auto-pagination disabled: {disabled_reason}",
                )
            )
        elif len(pages) > 1:
            paginated_blocks[block.block_id] = pages
            paginated_count += 1
            extra_pages_added += len(pages) - 1

    # ScrollBlocks (105+405) always wrap at full width without auto-pagination.
    scroll_width = config.effective_width(has_face=False)
    for scroll in parsed.scroll_blocks:
        scroll_lines: list[str] = []
        active_font = config.font_size
        scroll_has_translated = False
        for seg in scroll.segments:
            if seg.is_spacer:
                scroll_lines.append("")
                continue
            unit_obj = units_by_id.get(seg.unit_id) if seg.unit_id else None
            if (
                seg.unit_id is None
                or not _is_eligible_unit(unit_obj)
                or seg.unit_id not in normalized
            ):
                scroll_lines.extend(seg.original_lines)
                continue
            scroll_has_translated = True
            wrapped, active_font = wrap_text_to_lines(
                normalized[seg.unit_id],
                max_width=scroll_width,
                measurer=measurer,
                word_wrap_mode=False,
                initial_font_size=active_font,
            )
            normalized[seg.unit_id] = "\n".join(wrapped)
            scroll_lines.extend(wrapped)

        if not scroll_has_translated:
            continue

        first_uid = next((s.unit_id for s in scroll.segments if s.unit_id), scroll.block_id)
        _check_lines_overflow(
            scroll_lines,
            max_width=scroll_width,
            measurer=measurer,
            unit_id=first_uid,
            file_name=scroll.location.file_name,
            location=scroll.block_id,
            warnings=warnings,
        )
        if len(scroll_lines) > config.default_rows:
            warnings.append(
                LayoutWarning(
                    code="pagination_disabled",
                    unit_id=first_uid,
                    file_name=scroll.location.file_name,
                    location=scroll.block_id,
                    detail="Auto-pagination disabled on scrolling text (105+405)",
                )
            )

    report = LayoutReport(
        total_units=len(parsed.units),
        paginated_blocks_count=paginated_count,
        extra_pages_added=extra_pages_added,
        used_fallback_font=measurer.using_fallback_font,
        warnings=tuple(warnings),
    )
    return LayoutPlan(
        config=config,
        translations=normalized,
        paginated_blocks=paginated_blocks,
        report=report,
    )
