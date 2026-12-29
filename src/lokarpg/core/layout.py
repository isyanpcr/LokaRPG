"""RPG Maker MV typography normalization, pixel width measurement, wrapping, and pagination."""

from __future__ import annotations

import json
import math
import re
import unicodedata
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from lokarpg.core.models import (
    DialogueBlock,
    EncryptedOrCorruptDataError,
    EscapeToken,
    LayoutConfig,
    LayoutPlan,
    LayoutProfile,
    LayoutReport,
    LayoutWarning,
    ParsedProject,
    ProjectProfile,
    TextUnit,
)
from lokarpg.core.shield import (
    _LEADING_NAMEBOX_RE,
    _STANDALONE_NAMEBOX_RE,
    _split_ruby_top_level,
    tokenize_mv_escapes,
)
from lokarpg.engines.base import get_engine_spec
from lokarpg.engines.rm_json.inspector import (
    _check_json_nesting_depth,
    _reject_non_standard_json_constant,
)

_DEFAULT_SAFETY_MARGIN = 0.94
_CUSTOM_FONT_SAFETY_MARGIN = 0.93
_CONSERVATIVE_SAFETY_MARGIN = 0.82
_JOIPLAY_SAFE_SAFETY_MARGIN = 0.78
_JOIPLAY_SAFE_CHOICE_SCALE = 0.88
_DEFAULT_ROWS = 4
_DEFAULT_CHOICE_MARGIN = 72
_MIN_FONT_SIZE = 12
_MAX_FONT_SIZE = 108
_ICON_WIDTH_PX = 34.0
FACE_WIDTH_PX = 144
FACE_HEIGHT_PX = 144
_WIDTH_EPSILON = 1e-6
_MEASURE_CACHE_MAX_SIZE = 65536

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
        "\ufeff": "",
    }
)

_TYPO_DETECT_RE = re.compile(r"[\u201c\u201d\u2018\u2019\u2014\u2013\u00a0\u200b\u2026\ufeff]")
_ORPHAN_PUNCT_RE = re.compile(r"^[.,!?;:…)\]”’\"']+$")
_WS_CHUNK_RE = re.compile(r"(\s+)")
_EXPR_TOKEN_RE = re.compile(r"\s*([+-]|[A-Za-z_][A-Za-z0-9_.]*|\d+(?:\.\d+)?)\s*")
_POP_CODE_RE = re.compile(r"(?<!\\)(?:\\\\)*\\pop\[", re.IGNORECASE)
_MV_ALIGN_CODE_RE = re.compile(
    r"(?<!\\)(?:\\\\)*(\\TA\[(\d+)\]|\\ALIGN\[([^\]]+)\])",
    re.IGNORECASE,
)
_EAW_AMBIGUOUS_FULLWIDTH: frozenset[str] = frozenset("…—★♪※○")
_KINSOKU_HEAD_FORBID: frozenset[str] = frozenset(
    "。、！？」』）】〉》〕｝.,!?;:…ー～・ぁぃぅぇぉっゃゅょゎァィゥェォッャュョヮ"
)
_KINSOKU_TAIL_FORBID: frozenset[str] = frozenset("「『（【〈《〔｛")


def _apply_ascii_typography(span: str) -> str:
    return span.replace("\u2026", "...").translate(_TYPO_TRANS)


def normalize_typography(text: str) -> str:
    """Normalize typographic punctuation to ASCII on text spans without touching escapes."""
    if not text or _TYPO_DETECT_RE.search(text) is None:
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


def _eval_single_int_param(
    raw: Any,
    symbols: Mapping[str, int],
    min_positive: int | None,
) -> int | None:
    if isinstance(raw, bool):
        return None
    parsed: int | None = None
    if isinstance(raw, (int, float)) and math.isfinite(raw):
        parsed = int(raw)
    elif isinstance(raw, str) and raw.strip():
        parsed = _eval_layout_expr(raw.strip(), symbols)
    if parsed is None:
        return None
    if min_positive is not None and parsed < min_positive:
        return None
    return parsed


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
        parsed = _eval_single_int_param(params[key], sym_map, min_positive)
        if parsed is not None:
            return parsed
    return default


def _parse_single_bool_param(raw: Any) -> bool | None:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return bool(raw)
    if isinstance(raw, str):
        low = raw.strip().lower()
        if low in ("true", "1", "yes", "return true", "return true;"):
            return True
        if low in ("false", "0", "no", "return false", "return false;"):
            return False
    return None


def _parse_bool_param(params: Mapping[str, Any], keys: Sequence[str], default: bool) -> bool:
    for key in keys:
        if key not in params:
            continue
        parsed = _parse_single_bool_param(params[key])
        if parsed is not None:
            return parsed
    return default


def _parse_visumz_struct(raw: Any) -> dict[str, Any]:
    """Safely parse a VisuMZ JSON-encoded plugin struct parameter into a dict."""
    if isinstance(raw, Mapping):
        return dict(raw)
    if not isinstance(raw, str):
        return {}
    stripped = raw.strip()
    if not stripped.startswith("{"):
        return {}
    try:
        _check_json_nesting_depth(stripped, path="plugins.js")
        decoded = json.loads(stripped, parse_constant=_reject_non_standard_json_constant)
    except (
        json.JSONDecodeError,
        TypeError,
        ValueError,
        RecursionError,
        EncryptedOrCorruptDataError,
    ):
        return {}
    return dict(decoded) if isinstance(decoded, dict) else {}


def _collect_visumz_param_sources(
    params: Mapping[str, Any],
    struct_keys: Sequence[str],
) -> list[Mapping[str, Any]]:
    sources: list[Mapping[str, Any]] = []
    for key in struct_keys:
        if key in params:
            parsed = _parse_visumz_struct(params[key])
            if parsed:
                sources.append(parsed)
    sources.append(params)
    return sources


def _parse_int_from_sources(
    sources: Sequence[Mapping[str, Any]],
    keys: Sequence[str],
    default: int,
    *,
    symbols: Mapping[str, int] | None = None,
    min_positive: int | None = None,
) -> int:
    sym_map = symbols or {}
    for src in sources:
        for key in keys:
            if key not in src:
                continue
            parsed = _eval_single_int_param(src[key], sym_map, min_positive)
            if parsed is not None:
                return parsed
    return default


def _parse_bool_from_sources(
    sources: Sequence[Mapping[str, Any]],
    keys: Sequence[str],
    default: bool,
) -> bool:
    for src in sources:
        for key in keys:
            if key not in src:
                continue
            parsed = _parse_single_bool_param(src[key])
            if parsed is not None:
                return parsed
    return default


def _apply_opentype_base_size(
    font_size: int,
    base_size: int | Mapping[int, int] | None,
) -> int:
    """Apply OpenTypePixelFont findOptimalSize() scaling/mapping when configured."""
    if base_size is None:
        return font_size
    if isinstance(base_size, Mapping):
        mapped = base_size.get(font_size)
        return mapped if isinstance(mapped, int) and mapped > 0 else font_size
    if isinstance(base_size, int) and base_size > 0:
        if base_size > 1 and font_size > base_size:
            return math.floor(font_size / base_size + 0.5) * base_size
        if font_size <= base_size:
            return base_size
    return font_size


def resolve_layout_config(
    profile: ProjectProfile,
    *,
    used_fallback_font: bool = False,
    layout_profile: LayoutProfile = "default",
    save_safe: bool = False,
) -> LayoutConfig:
    """Derive effective box geometry and plugin flags from active js/plugins.js settings."""
    plugins = profile.plugins
    params_map = plugins.plugin_params
    spec = get_engine_spec(profile.engine)

    box_width = profile.ui_area_width or spec.default_box_width
    ext_font_size = (
        profile.external_localization.font_size
        if profile.external_localization is not None
        else None
    )
    font_size = (
        ext_font_size
        if ext_font_size is not None and ext_font_size > 0
        else (profile.system_font_size or spec.default_font_size)
    )
    default_rows = _DEFAULT_ROWS
    face_indent = spec.default_face_indent
    yep_word_wrap = False
    visumz_word_wrap = False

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

    if plugins.visumz_core_engine:
        visu_core = params_map.get("VisuMZ_0_CoreEngine", {})
        core_sources = _collect_visumz_param_sources(
            visu_core,
            ("Resolution:struct", "Resolution", "Screen:struct", "Screen", "Window:struct"),
        )
        screen_w = _parse_int_from_sources(
            core_sources,
            ("ScreenWidth:num", "ScreenWidth", "Screen Width"),
            box_width,
            symbols={"Graphics.width": box_width},
            min_positive=1,
        )
        box_width = _parse_int_from_sources(
            core_sources,
            (
                "UIAreaWidth:num",
                "UIAreaWidth",
                "uiAreaWidth:num",
                "uiAreaWidth",
                "UI Area Width",
                "BoxWidth:num",
                "BoxWidth",
                "Box Width",
            ),
            box_width,
            symbols={"Graphics.width": screen_w, "Graphics.boxWidth": screen_w},
            min_positive=1,
        )
        font_sources = _collect_visumz_param_sources(
            visu_core,
            ("Font:struct", "Font", "General:struct", "General"),
        )
        font_size = _parse_int_from_sources(
            font_sources,
            ("FontSize:num", "FontSize", "Font Size", "DefaultFontSize:num", "DefaultFontSize"),
            font_size,
            min_positive=1,
        )

    if plugins.visumz_message_core:
        visu_msg = params_map.get("VisuMZ_1_MessageCore", {})
        ww_sources = _collect_visumz_param_sources(
            visu_msg,
            ("WordWrap:struct", "WordWrap", "Word Wrap"),
        )
        visumz_word_wrap = _parse_bool_from_sources(
            ww_sources,
            (
                "MessageWindow:eval",
                "MessageWindow",
                "EnableWordWrap:eval",
                "EnableWordWrap",
                "Enable Word Wrap",
                "WordWrap:eval",
                "Word Wrapping",
                "Enabled:eval",
                "Enabled",
            ),
            visumz_word_wrap,
        )
        msg_sources = _collect_visumz_param_sources(
            visu_msg,
            ("MessageWindow:struct", "MessageWindow", "Window:struct", "Window", "General:struct"),
        )
        box_width = _parse_int_from_sources(
            msg_sources,
            (
                "MessageWidth:num",
                "MessageWidth",
                "Message Width",
                "DefaultWidth:num",
                "DefaultWidth",
                "Default Width",
                "BoxWidth:num",
                "BoxWidth",
            ),
            box_width,
            symbols={"Graphics.boxWidth": box_width, "Graphics.width": box_width},
            min_positive=1,
        )
        default_rows = _parse_int_from_sources(
            msg_sources,
            (
                "MessageRows:num",
                "MessageRows",
                "Message Rows",
                "DefaultRows:num",
                "DefaultRows",
                "Default Rows",
                "VisibleRows:num",
                "VisibleRows",
            ),
            default_rows,
            min_positive=1,
        )
        msg_font_sources = _collect_visumz_param_sources(
            visu_msg,
            ("Font:struct", "Font", "MessageWindow:struct", "MessageWindow"),
        )
        font_size = _parse_int_from_sources(
            msg_font_sources,
            ("FontSize:num", "FontSize", "Font Size", "DefaultFontSize:num", "DefaultFontSize"),
            font_size,
            min_positive=1,
        )

    if plugins.galv_message_busts_mz:
        galv_busts_mz = params_map.get("GALV_MessageBustsMZ", {})
        face_indent = _parse_int_param(
            galv_busts_mz,
            ("Text X Offset", "textXOffset", "TextXOffset"),
            face_indent,
            min_positive=0,
        )

    box_width = max(240, box_width)
    default_rows = max(1, default_rows)
    font_size = _apply_opentype_base_size(font_size, profile.font.base_size)
    font_size = max(_MIN_FONT_SIZE, min(_MAX_FONT_SIZE, font_size))
    face_indent = max(0, face_indent)
    choice_max_width = float(max(120, box_width - _DEFAULT_CHOICE_MARGIN))
    font_label = (
        profile.font.font_filename
        or (profile.font.font_path.name if profile.font.font_path is not None else "")
    ).lower()
    is_custom_non_mplus = bool(font_label) and "mplus" not in font_label
    if used_fallback_font:
        safety_margin = _CONSERVATIVE_SAFETY_MARGIN
    elif is_custom_non_mplus:
        safety_margin = _CUSTOM_FONT_SAFETY_MARGIN
    else:
        safety_margin = _DEFAULT_SAFETY_MARGIN
    if layout_profile == "joiplay-safe":
        safety_margin = min(safety_margin, _JOIPLAY_SAFE_SAFETY_MARGIN)
        choice_max_width = float(max(120, int(choice_max_width * _JOIPLAY_SAFE_CHOICE_SCALE)))

    return LayoutConfig(
        box_width=box_width,
        padding=spec.default_padding,
        safety_margin=safety_margin,
        default_rows=default_rows,
        font_size=font_size,
        line_height=spec.default_line_height,
        face_indent=face_indent,
        choice_max_width=choice_max_width,
        yep_word_wrap=yep_word_wrap,
        visumz_word_wrap=visumz_word_wrap,
        mog_active=bool(plugins.mog_plugins),
        layout_profile=layout_profile,
        save_safe=save_safe,
    )


def has_dynamic_face_code(text: str) -> bool:
    """Return True if text contains Yanfly dynamic face commands `\\af[n]` or `\\pf[n]`."""
    if "\\" not in text:
        return False
    return any(
        tok.kind in ("ESCAPE_YANFLY", "ESCAPE_NESTED")
        and tok.code_key.startswith(("\\af[", "\\pf[", "\\actorface[", "\\partyface["))
        for tok in tokenize_mv_escapes(text)
    )


def has_pixel_positioning(text: str) -> bool:
    """Return True if text contains `\\px[n]`, `\\py[n]`, or GALV `\\pop[n]` positioning."""
    if "\\" not in text:
        return False
    if _POP_CODE_RE.search(text):
        return True
    return any(
        tok.kind in ("ESCAPE_YANFLY", "ESCAPE_NESTED")
        and tok.code_key.startswith(("\\px[", "\\py[", "\\pop["))
        for tok in tokenize_mv_escapes(text)
    )


def has_visumz_alignment_tag(text: str) -> bool:
    """Return True if text contains VisuMZ alignment tags (`<left>`, `<center>`, `<right>`)."""
    if "<" not in text:
        return False
    return any(
        tok.kind == "ESCAPE_YANFLY"
        and tok.code_key in ("<left>", "</left>", "<center>", "</center>", "<right>", "</right>")
        for tok in tokenize_mv_escapes(text)
    )


def has_visumz_layout_control(text: str) -> bool:
    """Return True if text contains VisuMZ window-sizing, positioning, or `<Next Page>` tags."""
    if "<" not in text:
        return False
    return any(
        tok.kind == "ESCAPE_YANFLY"
        and (
            tok.code_key == "<next page>"
            or tok.code_key.startswith(
                ("<auto", "<position:", "<coordinates:", "<dimensions:", "<offset:")
            )
        )
        for tok in tokenize_mv_escapes(text)
    )


def _parse_inline_positive_int(raw_arg: str) -> int | None:
    stripped = raw_arg.strip()
    if not stripped:
        return None
    try:
        val = round(float(stripped))
    except ValueError:
        return None
    return val if val > 0 else None


def _extract_token_box_width(code_key: str) -> int | None:
    if not code_key.endswith(">"):
        return None
    if code_key.startswith("<position:"):
        parts = code_key[len("<position:") : -1].split(",")
        if len(parts) >= 3:
            return _parse_inline_positive_int(parts[2])
        return None
    if code_key.startswith("<dimensions:"):
        parts = code_key[len("<dimensions:") : -1].split(",")
        if parts:
            return _parse_inline_positive_int(parts[0])
        return None
    return None


def _extract_inline_box_width(text: str) -> int | None:
    """Extract explicit box width `w` from `<Position: x, y, w, h>` or `<Dimensions: w, h>`."""
    if "<" not in text:
        return None
    found: int | None = None
    for tok in tokenize_mv_escapes(text):
        if tok.kind == "ESCAPE_YANFLY":
            w = _extract_token_box_width(tok.code_key)
            if w is not None:
                found = w
    return found


def _has_blocking_visumz_layout_control(text: str) -> bool:
    """Return True if VisuMZ layout tags require disabling hard-wrap globally on the block."""
    if "<" not in text:
        return False
    for tok in tokenize_mv_escapes(text):
        if tok.kind != "ESCAPE_YANFLY":
            continue
        ck = tok.code_key
        if ck == "<next page>" or ck.startswith(("<auto", "<coordinates:", "<offset:")):
            return True
        if ck.startswith(("<position:", "<dimensions:")) and _extract_token_box_width(ck) is None:
            return True
    return False


def extract_mpp_ruby_base(tok: EscapeToken) -> str | None:
    """Extract base text from an MPP `{base|yomi}` / `｛base｜yomi｝` token preserving case."""
    raw = tok.raw
    if len(raw) < 4:
        return None
    if raw[0] in ("\\", "\uff3c", "\uffe5", "\u00a5"):
        raw = raw[1:]
    if len(raw) < 4 or raw[0] not in ("{", "\uff5b") or raw[-1] not in ("}", "\uff5d"):
        return None
    inner = raw[1:-1]
    pipe_idx = inner.find("|")
    fw_pipe_idx = inner.find("\uff5c")
    if pipe_idx < 0:
        sep_idx = fw_pipe_idx
    elif fw_pipe_idx < 0:
        sep_idx = pipe_idx
    else:
        sep_idx = min(pipe_idx, fw_pipe_idx)
    if sep_idx <= 0 or sep_idx >= len(inner) - 1:
        return None
    return inner[:sep_idx]


def _clamp_font_size(size: int) -> int:
    return max(_MIN_FONT_SIZE, min(_MAX_FONT_SIZE, size))


def _step_font_size(tok: EscapeToken, active_size: int, box_base_size: int) -> int:
    if tok.kind == "ESCAPE_SIZE":
        return _clamp_font_size(active_size + (12 if tok.code_key == "\\{" else -12))
    if tok.kind == "ESCAPE_YANFLY":
        if tok.code_key in ("\\fr", "\\resetfont"):
            return _clamp_font_size(box_base_size)
        if tok.code_key.startswith("\\fs[") and tok.code_key.endswith("]"):
            arg = tok.code_key[4:-1]
            if arg.startswith(("+", "-")) and arg[1:].isdigit():
                return _clamp_font_size(active_size + int(arg))
            if arg.isdigit():
                return _clamp_font_size(int(arg))
    return active_size


_FALLBACK_ASCII_CACHE: dict[int, tuple[float, ...]] = {}


def _fallback_char_width(ch: str, font_size: int) -> float:
    if ch in ("\t", "\n", "\r", "\u2028", "\u2029") or unicodedata.category(ch) in (
        "Mn",
        "Me",
        "Cf",
    ):
        return 0.0
    if ch == " ":
        return 0.30 * font_size
    if ch in "ilI1!|.,:;'\"`":
        return 0.34 * font_size
    # Middle dot has East Asian Width 'W' in Unicode but renders narrower than fullwidth kana/kanji.
    if ch == "\u30fb":
        return 0.50 * font_size
    if ch in "MW@#%&":
        return 0.82 * font_size
    if ch in _EAW_AMBIGUOUS_FULLWIDTH or unicodedata.east_asian_width(ch) in ("W", "F"):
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
        self._max_actor_name_cache: dict[int, str] = {}
        self._measure_cache: OrderedDict[tuple[int, str], float] = OrderedDict()
        self._fallback = force_fallback or self._font_path is None
        self._actor_names_by_id = profile.database.actor_names_by_id
        self._currency_unit = profile.currency_unit or "G"
        self._custom_tags: tuple[str, ...] = tuple(profile.plugins.custom_text_macros)
        self._enable_mz_slug_macros: bool = profile.engine != "mv"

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
        cache_key = (size, text)
        cached = self._measure_cache.get(cache_key)
        if cached is not None:
            self._measure_cache.move_to_end(cache_key)
            return cached

        font = None if self._fallback else self._load_font(size)
        if font is not None:
            width = float(font.getlength(text))
        else:
            table = _FALLBACK_ASCII_CACHE.get(size)
            if table is None:
                table = tuple(_fallback_char_width(chr(i), size) for i in range(128))
                _FALLBACK_ASCII_CACHE[size] = table
            if text.isascii():
                width = sum(table[ord(ch)] for ch in text)
            else:
                width = sum(
                    table[ord(ch)] if ord(ch) < 128 else _fallback_char_width(ch, size)
                    for ch in text
                )

        while len(self._measure_cache) >= _MEASURE_CACHE_MAX_SIZE:
            self._measure_cache.popitem(last=False)
        self._measure_cache[cache_key] = width
        return width

    def _actor_placeholder_name(self, tok: EscapeToken, font_size: int) -> str:
        if tok.code_key.startswith("\\n["):
            inner = tok.code_key[3:-1]
            if inner.lstrip("+-").isdigit():
                name = self._actor_names_by_id.get(int(inner))
                if name:
                    return name
        if self._actor_names_by_id:
            cached = self._max_actor_name_cache.get(font_size)
            if cached is None:
                cached = max(
                    self._actor_names_by_id.values(),
                    key=lambda name: self.measure_text(name, font_size=font_size),
                )
                self._max_actor_name_cache[font_size] = cached
            return cached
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
            if (
                next_size != active_size
                or tok.kind == "ESCAPE_SIZE"
                or lower in ("\\fr", "\\resetfont")
            ):
                active_size = next_size
                continue
            if lower.startswith("\\fs["):
                active_size = next_size
                continue

            if lower.startswith(("\\i[", "\\ii[", "\\iw[", "\\ia[", "\\is[", "\\it[")):
                total += _ICON_WIDTH_PX
            elif lower.startswith(
                (
                    "\\itemname[",
                    "\\weaponname[",
                    "\\armorname[",
                    "\\skillname[",
                    "\\statename[",
                    "\\actorname[",
                    "\\classname[",
                    "\\enemyname[",
                )
            ):
                total += self.measure_text("Equipment", font_size=active_size)
            elif lower.startswith(("\\n[", "\\p[")):
                total += self.measure_text(
                    self._actor_placeholder_name(tok, active_size),
                    font_size=active_size,
                )
            elif lower.startswith("\\v["):
                total += self.measure_text("9999", font_size=active_size)
            elif lower == "\\g":
                total += self.measure_text(self._currency_unit, font_size=active_size)
            elif lower.startswith(("\\r[", "\\rb[", "\\ruby[")) and tok.raw.endswith(
                ("]", "\uff3d")
            ):
                bracket_idx = tok.raw.find("[")
                if bracket_idx < 0:
                    bracket_idx = tok.raw.find("\uff3b")
                parts = (
                    _split_ruby_top_level(tok.raw[bracket_idx + 1 : -1])
                    if bracket_idx >= 0
                    else None
                )
                if parts is not None and parts[0]:
                    base_w, active_size = self.measure_tokens(
                        tokenize_mv_escapes(
                            parts[0],
                            custom_tags=self._custom_tags,
                            enable_mz_slug_macros=self._enable_mz_slug_macros,
                        ),
                        base_font_size=active_size,
                    )
                    total += base_w
            elif lower.startswith("{") and lower.endswith("}") and "|" in lower:
                base_text = extract_mpp_ruby_base(tok)
                if base_text:
                    base_w, active_size = self.measure_tokens(
                        tokenize_mv_escapes(
                            base_text,
                            custom_tags=self._custom_tags,
                            enable_mz_slug_macros=self._enable_mz_slug_macros,
                        ),
                        base_font_size=active_size,
                    )
                    total += base_w

        flush_plain()
        return total, active_size

    def measure_line(self, line: str, *, base_font_size: int | None = None) -> float:
        """Measure the visual pixel width of a single formatted MV line."""
        width, _ = self.measure_tokens(
            tokenize_mv_escapes(
                line,
                custom_tags=self._custom_tags,
                enable_mz_slug_macros=self._enable_mz_slug_macros,
            ),
            base_font_size=base_font_size,
        )
        return width


def _is_punct_only_cluster(raw_cluster: str) -> bool:
    if "\\" not in raw_cluster and "<" not in raw_cluster:
        return bool(raw_cluster) and bool(_ORPHAN_PUNCT_RE.fullmatch(raw_cluster))
    plain_parts = [t.raw for t in tokenize_mv_escapes(raw_cluster) if t.kind == "TEXT"]
    joined = "".join(plain_parts)
    return bool(joined) and bool(_ORPHAN_PUNCT_RE.fullmatch(joined))


def _split_tokens_into_token_clusters(
    tokens: Sequence[EscapeToken],
) -> list[tuple[bool, str, tuple[EscapeToken, ...]]]:
    """Split tokens into `(is_ws, raw_chunk, chunk_tokens)` preserving escapes atomically."""
    raw_chunks: list[tuple[bool, str, tuple[EscapeToken, ...]]] = []
    cur_word: list[str] = []
    cur_toks: list[EscapeToken] = []

    def flush_word() -> None:
        if cur_word:
            raw_chunks.append((False, "".join(cur_word), tuple(cur_toks)))
            cur_word.clear()
            cur_toks.clear()

    for tok in tokens:
        if tok.kind != "TEXT":
            cur_word.append(tok.raw)
            cur_toks.append(tok)
            continue
        for piece in _WS_CHUNK_RE.split(tok.raw):
            if not piece:
                continue
            piece_tok = EscapeToken(kind="TEXT", raw=piece)
            if piece.isspace():
                flush_word()
                raw_chunks.append((True, piece, (piece_tok,)))
            else:
                cur_word.append(piece)
                cur_toks.append(piece_tok)
    flush_word()

    merged: list[tuple[bool, str, tuple[EscapeToken, ...]]] = []
    for is_ws, chunk, c_toks in raw_chunks:
        if (
            not is_ws
            and _is_punct_only_cluster(chunk)
            and len(merged) >= 2
            and merged[-1][0]
            and not merged[-2][0]
        ):
            _, ws_chunk, ws_toks = merged.pop()
            _, prev_word, prev_toks = merged.pop()
            merged.append((False, f"{prev_word}{ws_chunk}{chunk}", prev_toks + ws_toks + c_toks))
        else:
            merged.append((is_ws, chunk, c_toks))
    return merged


def _split_tokens_into_clusters(tokens: Sequence[EscapeToken]) -> list[tuple[bool, str]]:
    """Split tokens into `(is_whitespace, raw_chunk)` preserving escapes atomically."""
    return [(is_ws, chunk) for is_ws, chunk, _ in _split_tokens_into_token_clusters(tokens)]


def _advance_font_size(
    text: str,
    active_size: int,
    box_base_size: int,
    *,
    custom_tags: Sequence[str] = (),
    enable_mz_slug_macros: bool = True,
) -> int:
    size = active_size
    for tok in tokenize_mv_escapes(
        text,
        custom_tags=custom_tags,
        enable_mz_slug_macros=enable_mz_slug_macros,
    ):
        size = _step_font_size(tok, size, box_base_size)
    return size


def _split_plain_oversized_word(
    chunk: str,
    *,
    max_width: float,
    measurer: TextWidthMeasurer,
    font_size: int,
    custom_tags: Sequence[str] | None = None,
) -> list[str]:
    """Break a single oversized cluster while keeping MV escape tokens atomic."""
    tags = measurer._custom_tags if custom_tags is None else custom_tags
    tokens = tokenize_mv_escapes(
        chunk,
        custom_tags=tags,
        enable_mz_slug_macros=measurer._enable_mz_slug_macros,
    )
    if not tokens:
        return [chunk]
    # Keep pixel-positioned clusters intact so hard-wrapping does not break cursor coordinates.
    if any(
        tok.kind in ("ESCAPE_YANFLY", "ESCAPE_NESTED")
        and tok.code_key.startswith(("\\px[", "\\py[", "\\pop["))
        for tok in tokens
    ):
        return [chunk]
    base_size = _clamp_font_size(measurer.config.font_size)
    line_size = _clamp_font_size(font_size)
    out: list[str] = []
    buf: list[str] = []
    buf_toks: list[EscapeToken] = []
    buf_has_visible = False

    def flush() -> None:
        nonlocal line_size, buf_has_visible
        if buf:
            piece = "".join(buf)
            out.append(piece)
            line_size = _advance_font_size(piece, line_size, base_size, custom_tags=tags)
            buf.clear()
            buf_toks.clear()
            buf_has_visible = False

    def _tok_width(tok: EscapeToken) -> float:
        return measurer.measure_tokens((tok,), base_font_size=line_size)[0]

    def _count_visible(toks: Sequence[EscapeToken]) -> int:
        return sum(1 for t in toks if _tok_width(t) > 0)

    for tok in tokens:
        if tok.kind == "TEXT":
            atoms = [(ch, EscapeToken(kind="TEXT", raw=ch)) for ch in tok.raw]
        else:
            atoms = [(tok.raw, tok)]
        for atom_raw, atom_tok in atoms:
            atom_width = _tok_width(atom_tok)
            if buf and buf_has_visible and atom_width > 0:
                cand_toks = [*buf_toks, atom_tok]
                cand_width, _ = measurer.measure_tokens(cand_toks, base_font_size=line_size)
            elif buf and buf_has_visible:
                cand_width = 0.0
            else:
                cand_width = atom_width
            if buf and buf_has_visible and cand_width > max_width:
                carry_raw: list[str] = []
                carry_toks: list[EscapeToken] = []
                vis_count = _count_visible(buf_toks)

                def _pop_trailing_tail_forbid(
                    _buf: list[str] = buf,
                    _buf_toks: list[EscapeToken] = buf_toks,
                    _carry_raw: list[str] = carry_raw,
                    _carry_toks: list[EscapeToken] = carry_toks,
                ) -> None:
                    nonlocal vis_count
                    while vis_count > 1 and _buf_toks:
                        # Peek backwards past zero-width tokens (e.g. \C[1], \>) to find the
                        # last visible token.
                        scan_i = len(_buf_toks) - 1
                        while scan_i >= 0 and _tok_width(_buf_toks[scan_i]) == 0:
                            scan_i -= 1
                        if (
                            scan_i < 0
                            or _buf_toks[scan_i].kind != "TEXT"
                            or _buf[scan_i] not in _KINSOKU_TAIL_FORBID
                        ):
                            break
                        while len(_buf_toks) > scan_i:
                            popped_tok = _buf_toks.pop()
                            _carry_raw.append(_buf.pop())
                            _carry_toks.append(popped_tok)
                            if _tok_width(popped_tok) > 0:
                                vis_count -= 1

                if atom_tok.kind == "TEXT" and atom_raw in _KINSOKU_HEAD_FORBID:
                    if vis_count >= 2:
                        _pop_trailing_tail_forbid()
                        if vis_count >= 2 or not carry_raw:
                            pulled_visible = False
                            while buf_toks and not pulled_visible:
                                popped_tok = buf_toks.pop()
                                carry_raw.append(buf.pop())
                                carry_toks.append(popped_tok)
                                if _tok_width(popped_tok) > 0:
                                    vis_count -= 1
                                    pulled_visible = True
                            _pop_trailing_tail_forbid()
                            last_vis_i = len(buf_toks) - 1
                            while last_vis_i >= 0 and _tok_width(buf_toks[last_vis_i]) == 0:
                                last_vis_i -= 1
                            if (
                                vis_count == 1
                                and last_vis_i >= 0
                                and buf_toks[last_vis_i].kind == "TEXT"
                                and buf[last_vis_i] in _KINSOKU_TAIL_FORBID
                            ):
                                if carry_raw:
                                    buf.extend(reversed(carry_raw))
                                    buf_toks.extend(reversed(carry_toks))
                                buf.append(atom_raw)
                                buf_toks.append(atom_tok)
                                buf_has_visible = True
                                continue
                    else:
                        buf.append(atom_raw)
                        buf_toks.append(atom_tok)
                        buf_has_visible = True
                        continue
                else:
                    _pop_trailing_tail_forbid()
                    last_vis_i = len(buf_toks) - 1
                    while last_vis_i >= 0 and _tok_width(buf_toks[last_vis_i]) == 0:
                        last_vis_i -= 1
                    if (
                        vis_count == 1
                        and last_vis_i >= 0
                        and buf_toks[last_vis_i].kind == "TEXT"
                        and buf[last_vis_i] in _KINSOKU_TAIL_FORBID
                    ):
                        # Avoid stranding a lone opening bracket on its own line; keep cluster.
                        if carry_raw:
                            buf.extend(reversed(carry_raw))
                            buf_toks.extend(reversed(carry_toks))
                        buf.append(atom_raw)
                        buf_toks.append(atom_tok)
                        buf_has_visible = True
                        continue
                flush()
                if carry_raw:
                    carry_raw.reverse()
                    carry_toks.reverse()
                    buf.extend(carry_raw)
                    buf_toks.extend(carry_toks)
                    buf_has_visible = _count_visible(buf_toks) > 0
                buf.append(atom_raw)
                buf_toks.append(atom_tok)
                if atom_width > 0:
                    buf_has_visible = True
            else:
                buf.append(atom_raw)
                buf_toks.append(atom_tok)
                if atom_width > 0:
                    buf_has_visible = True
    if buf:
        out.append("".join(buf))
    return out or [chunk]


def _knuth_plass_wrap_lines(
    clusters: Sequence[tuple[bool, str, list[EscapeToken]]],
    *,
    max_width: float,
    measurer: TextWidthMeasurer,
    initial_font_size: int,
    base_size: int,
    custom_tags: Sequence[str],
) -> tuple[list[str], int] | None:
    """Balance wrapped lines via Knuth-Plass DP optimizing (line_count, sum(slack^3))."""
    words: list[tuple[str, list[EscapeToken]]] = []
    seps: list[tuple[str, list[EscapeToken]]] = []
    pending_sep_raw = ""
    pending_sep_toks: list[EscapeToken] = []
    line_size = _clamp_font_size(initial_font_size)
    size_changed_from_base = line_size != base_size
    for is_ws, chunk, chunk_toks in clusters:
        if is_ws:
            if words:
                pending_sep_raw = chunk
                pending_sep_toks = list(chunk_toks)
            continue
        if any(
            t.kind in ("ESCAPE_YANFLY", "ESCAPE_NESTED")
            and t.code_key.startswith(("\\px[", "\\py[", "\\pop["))
            for t in chunk_toks
        ):
            return None
        if any(
            t.kind == "ESCAPE_SIZE"
            or (t.kind == "ESCAPE_YANFLY" and t.code_key.startswith("\\fs["))
            or (
                size_changed_from_base
                and t.kind == "ESCAPE_YANFLY"
                and t.code_key in ("\\fr", "\\resetfont")
            )
            for t in chunk_toks
        ):
            return None
        if words:
            seps.append(
                (pending_sep_raw or " ", pending_sep_toks or [EscapeToken(kind="TEXT", raw=" ")])
            )
        words.append((chunk, list(chunk_toks)))
        pending_sep_raw = ""
        pending_sep_toks = []

    n = len(words)
    if n < 2 or n > 120:
        return None
    word_widths: list[float] = []
    for _, w_toks in words:
        w, _ = measurer.measure_tokens(w_toks, base_font_size=line_size)
        if w > max_width:
            return None
        word_widths.append(w)

    sep_widths: list[float] = [
        measurer.measure_tokens(s_toks, base_font_size=line_size)[0] for _, s_toks in seps
    ]

    inf_score = (n + 1, float("inf"))
    dp: list[tuple[int, float]] = [inf_score] * (n + 1)
    nxt: list[int] = [n] * (n + 1)
    dp[n] = (0, 0.0)

    for i in range(n - 1, -1, -1):
        cand_toks: list[EscapeToken] = []
        width = 0.0
        for j in range(i, n):
            if j > i:
                cand_toks.extend(seps[j - 1][1])
                width += sep_widths[j - 1]
            cand_toks.extend(words[j][1])
            width += word_widths[j]
            if j > i and width > max_width:
                break
            # Measure exact tokens so kerning/font shaping stays faithful to TextWidthMeasurer.
            exact_w = (
                word_widths[i]
                if j == i
                else measurer.measure_tokens(cand_toks, base_font_size=line_size)[0]
            )
            if j > i and exact_w > max_width:
                break
            is_last = j == n - 1
            if is_last:
                cost = 0.0
            else:
                slack = max(0.0, max_width - exact_w)
                # Penalize single-word widow lines gently without increasing line count.
                widow_penalty = 5000.0 if j == i else 0.0
                cost = (slack**3) + widow_penalty
            sub_lines, sub_cost = dp[j + 1]
            cand_score = (1 + sub_lines, cost + sub_cost)
            if cand_score < dp[i]:
                dp[i] = cand_score
                nxt[i] = j + 1

    if dp[0][0] >= n + 1:
        return None
    out_lines: list[str] = []
    idx = 0
    cur_size = line_size
    while idx < n:
        end = nxt[idx]
        parts: list[str] = []
        for k in range(idx, end):
            if k > idx:
                parts.append(seps[k - 1][0])
            parts.append(words[k][0])
        line_str = "".join(parts)
        out_lines.append(line_str)
        cur_size = _advance_font_size(line_str, cur_size, base_size, custom_tags=custom_tags)
        idx = end
    return out_lines, cur_size


def _hard_wrap_text(
    text: str,
    *,
    max_width: float,
    measurer: TextWidthMeasurer,
    initial_font_size: int,
    custom_tags: Sequence[str] | None = None,
    use_knuth_plass: bool = True,
) -> tuple[list[str], int]:
    if "\n" in text:
        all_lines: list[str] = []
        cur_size = _clamp_font_size(initial_font_size)
        for para in text.split("\n"):
            if not para:
                all_lines.append("")
                continue
            wrapped_para, cur_size = _hard_wrap_text(
                para,
                max_width=max_width,
                measurer=measurer,
                initial_font_size=cur_size,
                custom_tags=custom_tags,
                use_knuth_plass=use_knuth_plass,
            )
            all_lines.extend(wrapped_para)
        return all_lines, cur_size
    tags = measurer._custom_tags if custom_tags is None else custom_tags
    base_size = _clamp_font_size(measurer.config.font_size)
    tokens = tokenize_mv_escapes(
        text,
        custom_tags=tags,
        enable_mz_slug_macros=measurer._enable_mz_slug_macros,
    )
    line_base_size = _clamp_font_size(initial_font_size)
    if text and not text[-1].isspace():
        full_width, end_size = measurer.measure_tokens(tokens, base_font_size=line_base_size)
        if full_width <= max_width:
            return [text], end_size
    clusters = _split_tokens_into_token_clusters(tokens)
    lines: list[str] = []
    current_line = ""
    current_tokens: list[EscapeToken] = []
    current_end_size = line_base_size
    pending_ws = ""
    pending_ws_tokens: list[EscapeToken] = []

    for is_ws, chunk, chunk_toks in clusters:
        if is_ws:
            if current_line:
                pending_ws = chunk
                pending_ws_tokens = list(chunk_toks)
            else:
                pending_ws = f"{pending_ws}{chunk}"
                pending_ws_tokens.extend(chunk_toks)
            continue

        candidate = f"{current_line}{pending_ws}{chunk}" if current_line else f"{pending_ws}{chunk}"
        cand_tokens = (
            [*current_tokens, *pending_ws_tokens, *chunk_toks]
            if current_tokens
            else [*pending_ws_tokens, *chunk_toks]
        )
        cand_width, cand_end_size = measurer.measure_tokens(
            cand_tokens,
            base_font_size=line_base_size,
        )
        if cand_width <= max_width:
            current_line = candidate
            current_tokens = cand_tokens
            current_end_size = cand_end_size
            pending_ws = ""
            pending_ws_tokens = []
            continue

        if current_line:
            lines.append(current_line)
            line_base_size = current_end_size
            current_line = ""
            current_tokens = []
            current_end_size = line_base_size
            pending_ws = ""
            pending_ws_tokens = []

        chunk_width, chunk_end_size = measurer.measure_tokens(
            chunk_toks,
            base_font_size=line_base_size,
        )
        if chunk_width <= max_width:
            current_line = chunk
            current_tokens = list(chunk_toks)
            current_end_size = chunk_end_size
        else:
            pieces = _split_plain_oversized_word(
                chunk,
                max_width=max_width,
                measurer=measurer,
                font_size=line_base_size,
                custom_tags=tags,
            )
            for piece in pieces[:-1]:
                lines.append(piece)
                line_base_size = _advance_font_size(
                    piece,
                    line_base_size,
                    base_size,
                    custom_tags=tags,
                )
            current_line = pieces[-1]
            current_tokens = list(
                tokenize_mv_escapes(
                    current_line,
                    custom_tags=tags,
                    enable_mz_slug_macros=measurer._enable_mz_slug_macros,
                )
            )
            _, current_end_size = measurer.measure_tokens(
                current_tokens,
                base_font_size=line_base_size,
            )

    if current_line:
        lines.append(current_line)
        line_base_size = current_end_size

    if use_knuth_plass and len(lines) >= 2 and not (text and text[0].isspace()):
        kp = _knuth_plass_wrap_lines(
            clusters,
            max_width=max_width,
            measurer=measurer,
            initial_font_size=_clamp_font_size(initial_font_size),
            base_size=base_size,
            custom_tags=tags,
        )
        if kp is not None and kp[0] and len(kp[0]) <= len(lines):
            return kp

    return lines, line_base_size


def wrap_text_to_lines(
    text: str,
    *,
    max_width: float,
    measurer: TextWidthMeasurer,
    word_wrap_mode: bool = False,
    disable_hard_wrap: bool = False,
    initial_font_size: int | None = None,
) -> tuple[list[str], int]:
    """Wrap one paragraph for Path A (WordWrap) or Path B (Vanilla hard-wrap)."""
    base_size = _clamp_font_size(measurer.config.font_size)
    cur_size = _clamp_font_size(base_size if initial_font_size is None else initial_font_size)
    if not text:
        return [], cur_size

    text_lower = text.lower()
    if "<nowordwrap>" in text_lower:
        if disable_hard_wrap:
            end_size = _advance_font_size(
                text,
                cur_size,
                base_size,
                custom_tags=measurer._custom_tags,
            )
            return [text], end_size
        return _hard_wrap_text(
            text,
            max_width=max_width,
            measurer=measurer,
            initial_font_size=cur_size,
        )
    if disable_hard_wrap or word_wrap_mode or "<wordwrap>" in text_lower:
        end_size = _advance_font_size(
            text,
            cur_size,
            base_size,
            custom_tags=measurer._custom_tags,
        )
        return [text], end_size

    return _hard_wrap_text(
        text,
        max_width=max_width,
        measurer=measurer,
        initial_font_size=cur_size,
    )


_BR_CODE_KEY_RE = re.compile(r"(?:<br\s*/?>|<line\s+break>)", re.IGNORECASE)
_TRAILING_BR_SEP_RE = re.compile(r"(?:<br\s*/?>|<line\s+break>)\Z", re.IGNORECASE)


def _is_br_code_key(code_key: str) -> bool:
    return _BR_CODE_KEY_RE.fullmatch(code_key) is not None


def _split_by_br_tokens_with_seps(
    text: str,
    *,
    custom_tags: Sequence[str] = (),
) -> tuple[list[str], list[str]]:
    """Split a paragraph at `<br>` or `<line break>` tokens, returning `(chunks, seps)`."""
    segments: list[list[str]] = [[]]
    seps: list[str] = []
    for tok in tokenize_mv_escapes(text, custom_tags=custom_tags):
        if tok.kind == "ESCAPE_YANFLY" and _is_br_code_key(tok.code_key):
            segments.append([])
            seps.append(tok.raw)
        else:
            segments[-1].append(tok.raw)
    return ["".join(parts) for parts in segments], seps


def _split_by_br_tokens(text: str) -> list[str]:
    """Split a paragraph at `<br>` or `<line break>` escape tokens cleanly."""
    chunks, _ = _split_by_br_tokens_with_seps(text)
    return chunks


def _simulate_wordwrap_visual_lines(
    line: str,
    *,
    max_width: float,
    measurer: TextWidthMeasurer,
    font_size: int,
    custom_tags: Sequence[str] | None = None,
) -> tuple[list[str], int]:
    """Simulate visual rows of a Path A line (splitting `<br>`/`<line break>` then soft-wrap)."""
    if line == "":
        return [""], font_size

    tags = measurer._custom_tags if custom_tags is None else custom_tags
    br_chunks, seps = _split_by_br_tokens_with_seps(line, custom_tags=tags)
    out_rows: list[str] = []
    cur_size = font_size
    for idx, chunk in enumerate(br_chunks):
        wrapped, cur_size = _hard_wrap_text(
            chunk,
            max_width=max_width,
            measurer=measurer,
            initial_font_size=cur_size,
            custom_tags=tags,
        )
        if not wrapped:
            wrapped = [""]
        if idx < len(br_chunks) - 1:
            # Mark end of explicit <br>/<line break> so joining back restores the exact tag.
            out_rows.extend(wrapped[:-1])
            out_rows.append(f"{wrapped[-1]}{seps[idx]}")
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


def _strip_trailing_line_break_sep(text: str) -> str:
    return _TRAILING_BR_SEP_RE.sub("", text)


def _is_cjk_or_fullwidth(ch: str) -> bool:
    code = ord(ch)
    return (
        0x3000 <= code <= 0x30FF
        or 0x3400 <= code <= 0x9FFF
        or 0xF900 <= code <= 0xFAFF
        or 0xFF00 <= code <= 0xFFEF
    )


def _visible_edge_char(text: str, *, from_end: bool) -> str:
    """Return the first or last non-escape visible character in `text`, or ''."""
    if not text:
        return ""
    if "\\" not in text and "<" not in text and "[" not in text:
        return text[-1] if from_end else text[0]
    tokens = tokenize_mv_escapes(text)
    seq = reversed(tokens) if from_end else tokens
    for tok in seq:
        if tok.kind == "TEXT" and tok.raw:
            return tok.raw[-1] if from_end else tok.raw[0]
        if tok.kind == "ESCAPE_LITERAL":
            return "\\"
    return ""


def _join_wordwrap_page_rows(rows: Sequence[str], *, prepend_wordwrap: bool) -> str:
    """Reassemble simulated visual rows belonging to the same paragraph onto one 401 line."""
    parts: list[str] = []
    for idx, row in enumerate(rows):
        if idx == 0 or _TRAILING_BR_SEP_RE.search(parts[-1]) is not None:
            parts.append(row)
        elif row:
            prev = parts[-1]
            if not prev:
                parts.append(row)
                continue
            prev_ch = _visible_edge_char(prev, from_end=True) or prev[-1]
            row_ch = _visible_edge_char(row, from_end=False) or row[0]
            if (
                prev[-1].isspace()
                or row[0].isspace()
                or _is_cjk_or_fullwidth(prev_ch)
                or _is_cjk_or_fullwidth(row_ch)
            ):
                parts.append(row)
            else:
                parts.append(f" {row}")
    joined = _strip_trailing_line_break_sep("".join(parts))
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
            if tokens and (
                tokens[0].kind == "ESCAPE_COLOR"
                or (
                    tokens[0].kind == "ESCAPE_YANFLY"
                    and (
                        tokens[0].code_key.startswith("\\hexcolor<")
                        or tokens[0].code_key
                        in ("<left>", "<center>", "<right>", "<wordwrap>", "<nowordwrap>")
                    )
                )
            ):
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
            last.kind == "ESCAPE_YANFLY"
            and (
                last.code_key in ("\\fr", "\\resetfont", "\\resetcolor")
                or last.code_key.startswith("\\hexcolor<")
            )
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
    custom_tags: Sequence[str] | None = None,
    track_standalone_namebox: bool = False,
) -> list[list[str]]:
    """Pack Path A lines into pages respecting visual row count after `\\n`, `<br>`, soft-wrap."""
    tags = measurer._custom_tags if custom_tags is None else custom_tags
    expanded_lines: list[str] = []
    para_streams: list[tuple[bool, list[str], bool, bool]] = []
    cur_size = measurer.config.font_size
    for line in lines:
        norm_line = line.replace("\r\n", "\n").replace("\r", "\n")
        sub_lines = norm_line.split("\n")
        line_lower = norm_line.lower()
        line_has_ww = "<wordwrap>" in line_lower and "<nowordwrap>" not in line_lower
        for sub_line in sub_lines:
            expanded_lines.append(sub_line)
            if sub_line == "":
                para_streams.append((False, [""], False, False))
                continue
            is_nb = _STANDALONE_NAMEBOX_RE.match(sub_line) is not None
            is_inline_nb = (not is_nb) and bool(_extract_leading_namebox((sub_line,)))
            has_ww = line_has_ww and "<nowordwrap>" not in sub_line.lower()
            vis_rows, cur_size = _simulate_wordwrap_visual_lines(
                sub_line,
                max_width=max_width,
                measurer=measurer,
                font_size=cur_size,
                custom_tags=tags,
            )
            para_streams.append((has_ww, vis_rows, is_nb, is_inline_nb))

    total_vis = sum(len(rows) for _, rows, _, _ in para_streams)
    if total_vis <= max_rows:
        return [expanded_lines]

    pages: list[list[str]] = []
    cur_page: list[str] = []
    cur_vis = 0
    has_active_namebox = False
    cur_page_has_namebox = False
    cur_page_needs_standalone_carry = False

    def current_limit() -> int:
        if (
            track_standalone_namebox
            and pages
            and not cur_page_has_namebox
            and (has_active_namebox or cur_page_needs_standalone_carry)
        ):
            return max(1, max_rows - 1)
        return max_rows

    def flush_page() -> None:
        nonlocal cur_vis, cur_page_has_namebox, cur_page_needs_standalone_carry
        while cur_page and cur_page[-1] == "":
            cur_page.pop()
        if cur_page:
            pages.append(list(cur_page))
            cur_page.clear()
        cur_vis = 0
        cur_page_has_namebox = False
        cur_page_needs_standalone_carry = False

    for has_ww, rows, is_nb, is_inline_nb in para_streams:
        if rows == [""]:
            limit = current_limit()
            if (cur_page or not pages) and cur_vis < limit:
                cur_page.append("")
                cur_vis += 1
            elif cur_vis >= limit:
                flush_page()
            continue

        if track_standalone_namebox and is_nb:
            limit = current_limit()
            if cur_page and cur_vis >= limit - 1:
                flush_page()
            if not cur_page:
                cur_page_has_namebox = True
            cur_page.append(_join_wordwrap_page_rows(rows, prepend_wordwrap=False))
            cur_vis += len(rows)
            has_active_namebox = True
            if cur_vis >= current_limit():
                flush_page()
            continue

        if track_standalone_namebox and is_inline_nb:
            if has_active_namebox and pages and not cur_page_has_namebox and cur_page:
                cur_page_needs_standalone_carry = True
            has_active_namebox = False
        elif track_standalone_namebox and has_active_namebox and pages and not cur_page_has_namebox:
            cur_page_needs_standalone_carry = True

        offset = 0
        while offset < len(rows):
            limit = current_limit()
            avail = limit - cur_vis
            if avail <= 0:
                flush_page()
                limit = current_limit()
                avail = limit
            take = min(avail, len(rows) - offset)
            chunk = rows[offset : offset + take]
            prepend_ww = has_ww and (offset > 0 or bool(pages))
            cur_page.append(_join_wordwrap_page_rows(chunk, prepend_wordwrap=prepend_ww))
            cur_vis += len(chunk)
            offset += take
            if cur_vis >= limit and offset < len(rows):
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
    base_font_size: int | None = None,
) -> tuple[tuple[str, ...], ...]:
    """Split dialogue lines across `(101, 401+)` boxes while preserving state and carets."""
    if not lines:
        return ()

    if not allow_pagination:
        return (tuple(lines),)

    stripped_lines, had_caret = _strip_caret_tokens(lines)
    if stripped_lines and ("\n" in stripped_lines[0] or "\r" in stripped_lines[0]):
        first_norm = stripped_lines[0].replace("\r\n", "\n").replace("\r", "\n")
        first_sub, first_rest = first_norm.split("\n", 1)
        if _STANDALONE_NAMEBOX_RE.match(first_sub) is not None:
            stripped_lines = [first_sub, first_rest, *stripped_lines[1:]]

    standalone_namebox = (
        stripped_lines[0]
        if stripped_lines and _STANDALONE_NAMEBOX_RE.match(stripped_lines[0]) is not None
        else ""
    )
    leading_namebox = "" if standalone_namebox else _extract_leading_namebox(stripped_lines)

    if word_wrap_mode and measurer is not None and max_width is not None:
        raw_pages = _build_wordwrap_raw_pages(
            stripped_lines,
            max_rows=max_rows,
            max_width=max_width,
            measurer=measurer,
            track_standalone_namebox=True,
        )
    else:
        if any("\n" in line or "\r" in line for line in lines):
            expanded_raw: list[str] = []
            for line in lines:
                expanded_raw.extend(line.replace("\r\n", "\n").replace("\r", "\n").split("\n"))
            lines = expanded_raw
            stripped_lines, had_caret = _strip_caret_tokens(lines)
            standalone_namebox = (
                stripped_lines[0]
                if stripped_lines and _STANDALONE_NAMEBOX_RE.match(stripped_lines[0]) is not None
                else ""
            )
            leading_namebox = "" if standalone_namebox else _extract_leading_namebox(stripped_lines)
        if len(lines) <= max_rows:
            return (tuple(lines),)
        raw_pages = []
        cur_page: list[str] = []
        content_lines = stripped_lines[1:] if standalone_namebox else stripped_lines
        has_active_namebox = bool(standalone_namebox)
        cur_page_has_namebox = bool(standalone_namebox)
        cur_page_needs_standalone_carry = False
        if standalone_namebox:
            cur_page.append(standalone_namebox)
        for line in content_lines:
            if line == "" and not cur_page and raw_pages:
                continue
            is_standalone = _STANDALONE_NAMEBOX_RE.match(line) is not None
            is_inline = (not is_standalone) and bool(_extract_leading_namebox((line,)))
            if is_inline:
                if has_active_namebox and raw_pages and not cur_page_has_namebox and cur_page:
                    cur_page_needs_standalone_carry = True
                has_active_namebox = False
            elif (
                not is_standalone and has_active_namebox and raw_pages and not cur_page_has_namebox
            ):
                cur_page_needs_standalone_carry = True
            page_limit = (
                max(1, max_rows - 1)
                if (
                    raw_pages
                    and not cur_page_has_namebox
                    and (has_active_namebox or cur_page_needs_standalone_carry)
                )
                else max_rows
            )
            if is_standalone and cur_page and len(cur_page) >= page_limit - 1:
                while len(cur_page) > 1 and cur_page[-1] == "":
                    cur_page.pop()
                if cur_page:
                    raw_pages.append(cur_page)
                cur_page = [line]
                has_active_namebox = True
                cur_page_has_namebox = True
                cur_page_needs_standalone_carry = False
                continue
            if is_standalone:
                if not cur_page:
                    cur_page_has_namebox = True
                has_active_namebox = True
            cur_page.append(line)
            if len(cur_page) >= page_limit:
                while len(cur_page) > 1 and cur_page[-1] == "":
                    cur_page.pop()
                if cur_page == [""] and raw_pages:
                    cur_page.clear()
                if cur_page:
                    raw_pages.append(cur_page)
                cur_page = []
                cur_page_has_namebox = False
                cur_page_needs_standalone_carry = False
        while len(cur_page) > 1 and cur_page[-1] == "":
            cur_page.pop()
        if cur_page == [""] and raw_pages:
            cur_page.clear()
        if cur_page:
            raw_pages.append(cur_page)

    if len(raw_pages) <= 1:
        if raw_pages and had_caret:
            only = list(raw_pages[0])
            only[-1] = f"{only[-1]}\\^"
            return (tuple(only),)
        return (tuple(raw_pages[0]),) if raw_pages else (tuple(lines),)

    eff_base_size = _clamp_font_size(
        base_font_size
        if base_font_size is not None
        else (measurer.config.font_size if measurer is not None else 28)
    )
    active_color: str | None = None
    active_font_size = eff_base_size
    size_steps = 0
    explicit_fs: str | None = None
    fs_prefix = "\\FS["
    active_align: str | None = None
    enable_mz_slug = measurer._enable_mz_slug_macros if measurer is not None else True
    final_pages: list[tuple[str, ...]] = []

    active_standalone_namebox = standalone_namebox
    active_leading_namebox = leading_namebox
    pending_pages: list[list[str]] = [list(p) for p in raw_pages]
    page_idx = 0
    while page_idx < len(pending_pages):
        page_lines = pending_pages[page_idx]
        if not page_lines:
            page_idx += 1
            continue
        work_lines = list(page_lines)
        content_idx = 0
        if page_idx > 0:
            starts_with_standalone = _STANDALONE_NAMEBOX_RE.match(work_lines[0]) is not None
            starts_with_inline = (not starts_with_standalone) and bool(
                _extract_leading_namebox((work_lines[0],))
            )
            if active_standalone_namebox and not starts_with_standalone and not starts_with_inline:
                if len(work_lines) >= max_rows:
                    keep = max(1, max_rows - 1)
                    if len(page_lines) > keep:
                        pending_pages.insert(page_idx + 1, page_lines[keep:])
                        page_lines = page_lines[:keep]
                        work_lines = list(page_lines)
                work_lines.insert(0, active_standalone_namebox)
                content_idx = 1 if len(work_lines) > 1 else 0
            elif starts_with_standalone and len(work_lines) > 1:
                content_idx = 1
            style_carry = _format_style_carry(active_color, size_steps, explicit_fs)
            ww_prefix = ""
            if work_lines[content_idx].lower().startswith("<wordwrap>"):
                ww_prefix = work_lines[content_idx][:10]
                work_lines[content_idx] = work_lines[content_idx][10:]
            carry_nb = (
                ""
                if (
                    starts_with_standalone
                    or bool(_extract_leading_namebox((work_lines[content_idx],)))
                )
                else active_leading_namebox
            )
            if carry_nb or style_carry:
                work_lines[content_idx] = _prepend_carry_to_line(
                    work_lines[content_idx],
                    carry_nb,
                    style_carry,
                )
            if (
                active_align is not None
                and not has_visumz_alignment_tag(work_lines[content_idx])
                and not _MV_ALIGN_CODE_RE.search(work_lines[content_idx])
            ):
                work_lines[content_idx] = f"{active_align}{work_lines[content_idx]}"
            if ww_prefix:
                work_lines[content_idx] = f"{ww_prefix}{work_lines[content_idx]}"
        for raw_line in page_lines:
            if _STANDALONE_NAMEBOX_RE.match(raw_line) is not None:
                active_standalone_namebox = raw_line
                active_leading_namebox = ""
            else:
                inline_nb = _extract_leading_namebox((raw_line,))
                if inline_nb:
                    active_standalone_namebox = ""
                    active_leading_namebox = inline_nb

        is_last_page = page_idx == len(pending_pages) - 1
        if not is_last_page:
            work_lines[-1] = _strip_boundary_pause(work_lines[-1])
        elif had_caret:
            work_lines[-1] = f"{work_lines[-1]}\\^"

        for raw_line in page_lines:
            for tok in tokenize_mv_escapes(raw_line, enable_mz_slug_macros=enable_mz_slug):
                if tok.kind == "ESCAPE_COLOR":
                    active_color = None if tok.code_key in ("\\c[0]", "\\c") else tok.raw
                elif tok.kind == "ESCAPE_SIZE":
                    active_font_size = _step_font_size(tok, active_font_size, eff_base_size)
                    size_steps += 1 if tok.code_key == "\\{" else -1
                elif tok.kind == "ESCAPE_YANFLY":
                    if tok.code_key == "\\fr":
                        active_color = None
                        active_font_size = eff_base_size
                        size_steps = 0
                        explicit_fs = None
                    elif tok.code_key == "\\resetfont":
                        active_font_size = eff_base_size
                        size_steps = 0
                        explicit_fs = None
                    elif tok.code_key == "\\resetcolor":
                        active_color = None
                    elif tok.code_key.startswith("\\hexcolor<"):
                        active_color = tok.raw
                    elif tok.code_key.startswith("\\fs[") and tok.code_key.endswith("]"):
                        fs_prefix = tok.raw[:4]
                        active_font_size = _step_font_size(tok, active_font_size, eff_base_size)
                        explicit_fs = (
                            f"{fs_prefix}{active_font_size}]"
                            if active_font_size != eff_base_size
                            else None
                        )
                        size_steps = 0
                    elif tok.code_key in ("<left>", "<center>", "<right>"):
                        active_align = tok.raw
                    elif tok.code_key in ("</left>", "</center>", "</right>"):
                        active_align = None
            for align_m in _MV_ALIGN_CODE_RE.finditer(raw_line):
                raw_tag, ta_arg, align_arg = (
                    align_m.group(1),
                    align_m.group(2),
                    align_m.group(3),
                )
                if ta_arg is not None:
                    active_align = None if ta_arg == "0" else raw_tag
                elif align_arg is not None:
                    active_align = None if align_arg.strip().lower() == "left" else raw_tag

        final_pages.append(tuple(work_lines))
        page_idx += 1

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
    for line in lines:
        if line == "":
            continue
        width, cur_size = measurer.measure_tokens(
            tokenize_mv_escapes(
                line,
                custom_tags=measurer._custom_tags,
                enable_mz_slug_macros=measurer._enable_mz_slug_macros,
            ),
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


def _is_eligible_unit(unit: TextUnit | None) -> bool:
    return unit is not None and not unit.protected_logic and not unit.unsupported


def apply_layout(
    parsed: ParsedProject,
    translations: Mapping[str, str],
    *,
    font_path_override: Path | None = None,
    force_fallback_font: bool = False,
    layout_profile: LayoutProfile = "default",
    save_safe: bool = False,
) -> LayoutPlan:
    """Normalize typography, wrap paragraphs, paginate safe boxes, and flag overflows."""
    initial_fallback = force_fallback_font
    config = resolve_layout_config(
        parsed.profile,
        used_fallback_font=initial_fallback,
        layout_profile=layout_profile,
        save_safe=save_safe,
    )
    measurer = TextWidthMeasurer(
        parsed.profile,
        config=config,
        font_path_override=font_path_override,
        force_fallback=force_fallback_font,
    )
    if measurer.using_fallback_font and not initial_fallback:
        config = resolve_layout_config(
            parsed.profile,
            used_fallback_font=True,
            layout_profile=layout_profile,
            save_safe=save_safe,
        )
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
        eff_box_width = block.layout_width if block.layout_width is not None else config.box_width
        eff_rows = block.layout_rows if block.layout_rows is not None else config.default_rows
        eff_word_wrap = (
            block.layout_word_wrap if block.layout_word_wrap is not None else config.auto_word_wrap
        )
        full_lower = full_text.lower()
        inline_box_width = _extract_inline_box_width(full_text)
        if inline_box_width is not None:
            eff_box_width = inline_box_width
            eff_word_wrap = False
        if "<nowordwrap>" in full_lower:
            eff_word_wrap = False
        elif "<wordwrap>" in full_lower:
            eff_word_wrap = True

        block_config = config.model_copy(
            update={
                "box_width": max(120, eff_box_width),
                "default_rows": max(1, eff_rows),
            }
        )
        max_w = block_config.effective_width(has_face=has_face)
        word_wrap_active = eff_word_wrap
        has_layout_ctrl = has_visumz_layout_control(full_text)
        has_blocking_layout_ctrl = _has_blocking_visumz_layout_control(full_text)

        combined_lines: list[str] = []
        active_font = block_config.font_size
        block_has_translated_seg = False
        for seg in block.segments:
            if seg.is_spacer:
                combined_lines.extend(seg.original_lines or ("",))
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
            seg_text = normalized[seg.unit_id]
            seg_has_alignment = parsed.profile.engine == "mz" and has_visumz_alignment_tag(seg_text)
            wrapped, active_font = wrap_text_to_lines(
                seg_text,
                max_width=max_w,
                measurer=measurer,
                word_wrap_mode=word_wrap_active,
                disable_hard_wrap=(has_blocking_layout_ctrl or seg_has_alignment),
                initial_font_size=active_font,
            )
            normalized[seg.unit_id] = "\n".join(wrapped)
            if word_wrap_active:
                combined_lines.extend(wrapped)
            else:
                for wrapped_line in wrapped:
                    combined_lines.extend(wrapped_line.split("\n"))

        if not block_has_translated_seg:
            continue

        scene_key = _block_scene_key(block)
        disabled_reason: str | None = None
        if save_safe:
            disabled_reason = "save-safe mode (401 slot lock)"
        elif has_pixel_positioning(full_text):
            disabled_reason = "absolute pixel positioning (\\px/\\py)"
        elif has_layout_ctrl:
            disabled_reason = "VisuMZ layout/page control tag"
        elif scene_key in parsed.logic_scan.index_sensitive_locations:
            disabled_reason = "script call references this._index"

        pages = paginate_dialogue_lines(
            combined_lines,
            max_rows=block_config.default_rows,
            allow_pagination=(disabled_reason is None),
            measurer=measurer,
            max_width=max_w,
            word_wrap_mode=word_wrap_active,
            base_font_size=block_config.font_size,
        )

        if word_wrap_active:
            sim_rows = 0
            if disabled_reason is not None:
                sim_font_size = block_config.font_size
                for line in combined_lines:
                    if line == "":
                        sim_rows += 1
                        continue
                    for sub_line in line.split("\n"):
                        if sub_line == "":
                            sim_rows += 1
                            continue
                        vis_rows, sim_font_size = _simulate_wordwrap_visual_lines(
                            sub_line,
                            max_width=max_w,
                            measurer=measurer,
                            font_size=sim_font_size,
                        )
                        sim_rows += len(vis_rows)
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

        if disabled_reason is not None and sim_rows > block_config.default_rows:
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
            seg_text = normalized[seg.unit_id]
            wrapped, active_font = wrap_text_to_lines(
                seg_text,
                max_width=scroll_width,
                measurer=measurer,
                word_wrap_mode=False,
                disable_hard_wrap=(
                    has_visumz_layout_control(seg_text)
                    or (parsed.profile.engine == "mz" and has_visumz_alignment_tag(seg_text))
                ),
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
