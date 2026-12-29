"""In-memory RPG Maker MV/MZ image decryption, Window palette, face cropping & preview layout."""

from __future__ import annotations

import io
import json
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from PIL import Image

from lokarpg.core.layout import (
    _ICON_WIDTH_PX,
    FACE_HEIGHT_PX,
    FACE_WIDTH_PX,
    TextWidthMeasurer,
    _step_font_size,
    extract_mpp_ruby_base,
)
from lokarpg.core.models import LayoutConfig
from lokarpg.core.shield import _split_ruby_top_level, tokenize_mv_escapes
from lokarpg.engines.rm_json.inspector import find_child_ci


def _assert_safe_workspace_path(
    target_path: Path,
    workspace_root: Path,
    *,
    max_bytes: int,
    label: str,
) -> Path:
    from lokarpg.web.security import assert_safe_workspace_path

    return assert_safe_workspace_path(
        target_path,
        workspace_root,
        max_bytes=max_bytes,
        label=label,
    )


_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_RM_HEADER_LEN = 16
_RM_XOR_LEN = 16
_HEX_KEY_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_SAFE_IMG_EXTS: tuple[str, ...] = (".png", ".rpgmvp", ".png_")

DEFAULT_MV_PALETTE: tuple[str, ...] = (
    "#ffffff",
    "#20a0d6",
    "#ff784c",
    "#66cc40",
    "#99ccff",
    "#ccc0ff",
    "#ffffa0",
    "#808080",
    "#c0c0c0",
    "#2080cc",
    "#ff3810",
    "#00a010",
    "#3e9ade",
    "#a098ff",
    "#ffcc20",
    "#000000",
    "#84aaff",
    "#ffff40",
    "#ff2020",
    "#202040",
    "#e08040",
    "#f0c040",
    "#4080c0",
    "#40c0f0",
    "#80ff80",
    "#c08080",
    "#8080ff",
    "#ff80ff",
    "#00a040",
    "#00e060",
    "#a060e0",
    "#c080ff",
)

_COLOR_CODE_RE = re.compile(r"^\\c\[(\d+)\]$", re.IGNORECASE)
_HEX_OR_RGB_COLOR_RE = re.compile(
    r"^\\c\[(#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})"
    r"|rgba?\([^\]\r\n]+\))\]$",
    re.IGNORECASE,
)
_HEXCOLOR_ANGLE_RE = re.compile(
    r"^\\hexcolor<\s*(#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8}))\s*>$",
    re.IGNORECASE,
)
_ICON_CODE_RE = re.compile(r"^\\(?:i|ii|iw|ia|is|it)\[(\d+)\]$", re.IGNORECASE)


def decrypt_rm_image_bytes(raw_bytes: bytes, encryption_key: str) -> bytes:
    """Decrypt RPG Maker MV (.rpgmvp) or MZ (.png_) image bytes purely in memory."""
    if not isinstance(raw_bytes, (bytes, bytearray)):
        raise TypeError("Encrypted image payload must be bytes")
    if len(raw_bytes) < _RM_HEADER_LEN + _RM_XOR_LEN:
        raise ValueError("Encrypted RPG Maker image payload is too short")
    key_clean = str(encryption_key or "").strip()
    if not _HEX_KEY_RE.fullmatch(key_clean):
        raise ValueError("Invalid encryptionKey: expected 32 hexadecimal characters")
    key_bytes = bytes.fromhex(key_clean)
    body = raw_bytes[_RM_HEADER_LEN:]
    first16 = bytes(b ^ k for b, k in zip(body[:_RM_XOR_LEN], key_bytes, strict=True))
    out = first16 + bytes(body[_RM_XOR_LEN:])
    if not out.startswith(_PNG_MAGIC):
        raise ValueError("Decrypted image does not have a valid PNG signature")
    return out


def _resolve_app_root_and_data_dir(project_root: Path) -> tuple[Path, Path | None]:
    www_dir = find_child_ci(project_root, "www", want_dir=True)
    if www_dir is not None:
        www_data = find_child_ci(www_dir, "data", want_dir=True)
        if www_data is not None or find_child_ci(www_dir, "img", want_dir=True) is not None:
            return www_dir, www_data
    direct_data = find_child_ci(project_root, "data", want_dir=True)
    return project_root, direct_data


def _find_image_file(
    project_root: Path,
    category: str,
    stem: str,
) -> Path | None:
    app_root, _ = _resolve_app_root_and_data_dir(project_root)
    img_dir = find_child_ci(app_root, "img", want_dir=True)
    if img_dir is None:
        return None
    cat_dir = find_child_ci(img_dir, category, want_dir=True)
    if cat_dir is None:
        return None
    for ext in _SAFE_IMG_EXTS:
        cand = find_child_ci(cat_dir, f"{stem}{ext}", want_dir=False)
        if cand is not None:
            return _assert_safe_workspace_path(
                cand,
                project_root,
                max_bytes=20 * 1024 * 1024,
                label=f"img/{category}/{stem}{ext}",
            )
    return None


def _read_image_bytes(path: Path, encryption_key: str) -> bytes:
    raw = path.read_bytes()
    suffix = path.suffix.lower()
    if suffix in (".rpgmvp", ".png_"):
        return decrypt_rm_image_bytes(raw, encryption_key)
    return raw


def read_system_preview_meta(project_root: Path) -> dict[str, Any]:
    """Read System.json metadata needed for WYSIWYG rendering and in-memory decryption."""
    _, data_dir = _resolve_app_root_and_data_dir(project_root)
    if data_dir is None:
        return {
            "encryption_key": "",
            "has_encrypted_images": False,
            "game_title": "",
            "ui_area_width": None,
            "font_size": None,
        }
    sys_path = find_child_ci(data_dir, "System.json", want_dir=False)
    if sys_path is None:
        return {
            "encryption_key": "",
            "has_encrypted_images": False,
            "game_title": "",
            "ui_area_width": None,
            "font_size": None,
        }
    safe_sys = _assert_safe_workspace_path(
        sys_path,
        project_root,
        max_bytes=8 * 1024 * 1024,
        label="System.json",
    )
    try:
        data = json.loads(safe_sys.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {
            "encryption_key": "",
            "has_encrypted_images": False,
            "game_title": "",
            "ui_area_width": None,
            "font_size": None,
        }
    if not isinstance(data, dict):
        return {
            "encryption_key": "",
            "has_encrypted_images": False,
            "game_title": "",
            "ui_area_width": None,
            "font_size": None,
        }
    adv = data.get("advanced") if isinstance(data.get("advanced"), dict) else {}
    raw_fs = adv.get("fontSize")
    raw_ui = adv.get("uiAreaWidth")
    enc_key = data.get("encryptionKey")
    return {
        "encryption_key": enc_key.strip() if isinstance(enc_key, str) else "",
        "has_encrypted_images": bool(data.get("hasEncryptedImages")),
        "game_title": str(data.get("gameTitle") or ""),
        "ui_area_width": raw_ui if type(raw_ui) is int and raw_ui > 0 else None,
        "font_size": raw_fs if type(raw_fs) is int and raw_fs > 0 else None,
    }


def extract_window_palette(project_root: Path, encryption_key: str = "") -> list[str]:
    """Extract the 32 \\C[n] text color swatches from img/system/Window.{png,rpgmvp,png_}."""
    win_path = _find_image_file(project_root, "system", "Window")
    if win_path is None:
        return list(DEFAULT_MV_PALETTE)
    try:
        png_bytes = _read_image_bytes(win_path, encryption_key)
        with Image.open(io.BytesIO(png_bytes)) as img:
            rgba = img.convert("RGBA")
            w, h = rgba.size
            if w < 16 or h < 16:
                return list(DEFAULT_MV_PALETTE)
            scale_x = w / 192.0
            scale_y = h / 192.0
            palette: list[str] = []
            for n in range(32):
                sx = min(w - 1, max(0, round((96 + (n % 8) * 12 + 6) * scale_x)))
                sy = min(h - 1, max(0, round((144 + (n // 8) * 12 + 6) * scale_y)))
                r, g, b, a = rgba.getpixel((sx, sy))
                if a == 0:
                    palette.append(DEFAULT_MV_PALETTE[n])
                else:
                    palette.append(f"#{r:02x}{g:02x}{b:02x}")
            return palette
    except (OSError, ValueError, Image.DecompressionBombError):
        return list(DEFAULT_MV_PALETTE)


def validate_face_name(face_name: str) -> str:
    """Validate face portrait stem strictly against path traversal and separators."""
    if not isinstance(face_name, str):
        raise TypeError("Face name must be a string")
    if "\x00" in face_name:
        raise ValueError("Face name contains NUL byte")
    cleaned = face_name.strip()
    if not cleaned:
        raise ValueError("Face name must not be empty")
    if (
        "/" in cleaned
        or "\\" in cleaned
        or ":" in cleaned
        or ".." in cleaned
        or cleaned.startswith(".")
    ):
        raise ValueError("Face name contains forbidden path characters")
    return cleaned


def load_face_portrait_png(
    project_root: Path,
    face_name: str,
    face_index: int,
    encryption_key: str = "",
) -> bytes | None:
    """Load, decrypt in-memory, crop 4x2 grid cell, and resize a face portrait to 144x144 PNG."""
    safe_name = validate_face_name(face_name)
    if type(face_index) is not int or not (0 <= face_index <= 7):
        raise ValueError("Face index must be an integer between 0 and 7")
    face_path = _find_image_file(project_root, "faces", safe_name)
    if face_path is None:
        return None
    try:
        png_bytes = _read_image_bytes(face_path, encryption_key)
        with Image.open(io.BytesIO(png_bytes)) as img:
            rgba = img.convert("RGBA")
            w, h = rgba.size
            cell_w = w / 4.0
            cell_h = h / 2.0
            col = face_index % 4
            row = face_index // 4
            left = round(col * cell_w)
            top = round(row * cell_h)
            right = round((col + 1) * cell_w)
            bottom = round((row + 1) * cell_h)
            if right <= left or bottom <= top:
                return None
            cropped = rgba.crop((left, top, right, bottom))
            if cropped.size != (FACE_WIDTH_PX, FACE_HEIGHT_PX):
                cropped = cropped.resize(
                    (FACE_WIDTH_PX, FACE_HEIGHT_PX),
                    Image.Resampling.LANCZOS,
                )
            out = io.BytesIO()
            cropped.save(out, format="PNG")
            return out.getvalue()
    except (OSError, ValueError, Image.DecompressionBombError):
        return None


def build_preview_layout(
    text: str,
    layout_cfg: LayoutConfig,
    measurer: TextWidthMeasurer,
    *,
    has_face: bool,
    palette: Sequence[str] | None = None,
    max_lines: int = 4,
) -> dict[str, Any]:
    """Tokenize and measure textbox lines with exact layout.py metric parity."""
    eff_palette = (
        list(palette) if palette is not None and len(palette) >= 32 else list(DEFAULT_MV_PALETTE)
    )
    max_width_px = float(layout_cfg.effective_width(has_face=has_face))
    box_base = int(layout_cfg.font_size)
    active_size = box_base
    active_color_idx = 0
    active_color_hex_override: str | None = None

    raw_lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    lines_out: list[dict[str, Any]] = []
    max_measured_px = 0.0
    overflow_px = 0.0

    _item_name_prefixes = (
        "\\itemname[",
        "\\weaponname[",
        "\\armorname[",
        "\\skillname[",
        "\\statename[",
        "\\actorname[",
        "\\classname[",
        "\\enemyname[",
    )
    enable_mz_slug = bool(getattr(measurer, "_enable_mz_slug_macros", False))

    for line in raw_lines:
        line_tokens: list[dict[str, Any]] = []
        line_width = 0.0

        def _append_text(piece: str, out_tokens: list[dict[str, Any]]) -> None:
            nonlocal line_width
            if not piece:
                return
            w = float(measurer.measure_text(piece, font_size=active_size))
            line_width += w
            out_tokens.append(
                {
                    "kind": "text",
                    "text": piece,
                    "color_index": active_color_idx,
                    "color_hex": active_color_hex_override or eff_palette[active_color_idx],
                    "font_size": active_size,
                    "width_px": round(w, 2),
                }
            )

        def _emit_tokens(toks: Sequence[Any], out_tokens: list[dict[str, Any]]) -> None:
            nonlocal active_color_idx, active_color_hex_override, active_size, line_width
            for tok in toks:
                if tok.kind == "TEXT":
                    _append_text(tok.raw, out_tokens)
                    continue
                if tok.kind == "ESCAPE_LITERAL":
                    _append_text("\\", out_tokens)
                    continue

                lower = tok.code_key
                norm_lower = lower.replace("\uff03", "#")
                color_match = _COLOR_CODE_RE.fullmatch(lower)
                if color_match is not None:
                    idx = int(color_match.group(1))
                    active_color_idx = idx if 0 <= idx < len(eff_palette) else 0
                    active_color_hex_override = None
                    continue
                hex_rgb_match = _HEX_OR_RGB_COLOR_RE.fullmatch(
                    tok.raw
                ) or _HEX_OR_RGB_COLOR_RE.fullmatch(norm_lower)
                if hex_rgb_match is not None:
                    active_color_hex_override = hex_rgb_match.group(1).strip()
                    continue
                hex_angle_match = _HEXCOLOR_ANGLE_RE.fullmatch(
                    tok.raw
                ) or _HEXCOLOR_ANGLE_RE.fullmatch(norm_lower)
                if hex_angle_match is not None:
                    active_color_hex_override = hex_angle_match.group(1).strip()
                    continue
                if lower in ("\\resetcolor", "\\c"):
                    active_color_idx = 0
                    active_color_hex_override = None
                    continue

                icon_match = _ICON_CODE_RE.fullmatch(lower)
                if icon_match is not None:
                    line_width += _ICON_WIDTH_PX
                    out_tokens.append(
                        {
                            "kind": "icon",
                            "text": f"#{icon_match.group(1)}",
                            "icon_index": int(icon_match.group(1)),
                            "color_index": active_color_idx,
                            "color_hex": (
                                active_color_hex_override or eff_palette[active_color_idx]
                            ),
                            "font_size": active_size,
                            "width_px": round(_ICON_WIDTH_PX, 2),
                        }
                    )
                    continue

                if lower == "\\fr":
                    active_size = box_base
                    active_color_idx = 0
                    active_color_hex_override = None
                    continue
                if lower == "\\resetfont":
                    active_size = box_base
                    continue
                next_size = _step_font_size(tok, active_size, box_base)
                if next_size != active_size or tok.kind == "ESCAPE_SIZE":
                    active_size = next_size
                    continue
                if lower.startswith("\\fs["):
                    active_size = next_size
                    continue

                if lower.startswith(_item_name_prefixes):
                    _append_text("Equipment", out_tokens)
                elif lower.startswith(("\\n[", "\\p[")):
                    _append_text(measurer._actor_placeholder_name(tok, active_size), out_tokens)
                elif lower.startswith("\\v["):
                    _append_text("9999", out_tokens)
                elif lower == "\\g":
                    _append_text(measurer._currency_unit, out_tokens)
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
                        _emit_tokens(
                            tokenize_mv_escapes(
                                parts[0],
                                custom_tags=measurer._custom_tags,
                                enable_mz_slug_macros=enable_mz_slug,
                            ),
                            out_tokens,
                        )
                elif lower.startswith("{") and lower.endswith("}") and "|" in lower:
                    base_text = extract_mpp_ruby_base(tok)
                    if base_text:
                        _emit_tokens(
                            tokenize_mv_escapes(
                                base_text,
                                custom_tags=measurer._custom_tags,
                                enable_mz_slug_macros=enable_mz_slug,
                            ),
                            out_tokens,
                        )

        _emit_tokens(
            tokenize_mv_escapes(
                line,
                custom_tags=measurer._custom_tags,
                enable_mz_slug_macros=enable_mz_slug,
            ),
            line_tokens,
        )

        max_measured_px = max(max_measured_px, line_width)
        line_overflow_px = max(0.0, line_width - max_width_px)
        overflow_px = max(overflow_px, line_overflow_px)

        lines_out.append(
            {
                "tokens": line_tokens,
                "width_px": round(line_width, 2),
                "overflow_px": round(line_overflow_px, 2),
            }
        )

    eff_max_lines = max(1, int(max_lines))
    return {
        "lines": lines_out,
        "line_count": len(lines_out),
        "max_lines": eff_max_lines,
        "max_width_px": round(max_width_px, 2),
        "max_measured_px": round(max_measured_px, 2),
        "overflow_px": round(overflow_px, 2),
        "overflow_row": len(lines_out) > eff_max_lines,
        "box_width": int(layout_cfg.box_width),
        "padding": int(layout_cfg.padding),
        "face_indent": int(layout_cfg.face_indent),
        "font_size": int(layout_cfg.font_size),
        "line_height": int(layout_cfg.line_height),
        "has_face": bool(has_face),
    }
