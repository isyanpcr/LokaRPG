"""3-Layer RPG Maker js/plugins.js & MZ command 357 safe display-text extractor/patcher."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from lokarpg.core.models import TextUnit
from lokarpg.core.validator import validate_translation
from lokarpg.engines.rm_json.inspector import (
    MAX_JSON_FILE_BYTES,
    _check_json_nesting_depth,
    _find_plugins_array_start,
    _reject_non_standard_json_constant,
)

_MAX_RECURSION_DEPTH = 16

_DISPLAY_KEY_ALLOW_TOKENS: frozenset[str] = frozenset(
    {
        "text",
        "title",
        "label",
        "help",
        "message",
        "description",
        "desc",
        "caption",
        "command",
        "header",
        "footer",
        "subtitle",
        "prompt",
        "tooltip",
        "window",
        "banner",
        "choice",
        "notice",
        "format",
    }
)
_DISPLAY_KEY_DENY_TOKENS: frozenset[str] = frozenset(
    {
        "script",
        "eval",
        "code",
        "js",
        "func",
        "formula",
        "regex",
        "file",
        "image",
        "img",
        "audio",
        "se",
        "bgm",
        "bgs",
        "me",
        "switch",
        "variable",
        "var",
        "id",
        "key",
        "symbol",
        "plugin",
        "color",
        "font",
        "sound",
        "path",
        "url",
        "note",
        "tag",
        "struct",
        "arraystruct",
        "actor",
        "skill",
        "item",
        "weapon",
        "armor",
        "enemy",
        "state",
        "map",
        "animation",
    }
)
_KEY_SPLIT_RE = re.compile(r"[^a-z0-9]+")
_CAMEL_SPLIT_RE = re.compile(r"([a-z0-9])([A-Z])")
_HEX_COLOR_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")
_PURE_NUM_OR_BOOL_RE = re.compile(r"^(?:true|false|null|undefined|-?\d+(?:\.\d+)?)$", re.IGNORECASE)
_ASSET_EXT_RE = re.compile(
    r"\.(?:png|jpg|jpeg|webp|gif|bmp|ogg|m4a|wav|mp3|json|js|css|ttf|otf|woff2?)$",
    re.IGNORECASE,
)
_RM_ESCAPE_STRIP_RE = re.compile(
    r"\\[A-Za-z]+\[[^\]\r\n]*\]|\\[A-Za-z]+<[^>\r\n]*>|\\[!.$^|{}><\\]"
)
_PATH_LIKE_RE = re.compile(
    r"(?:https?://|^[./]|^\\\\|^\.\.\\|[A-Za-z]:\\|"
    r"^(?:img|audio|data|js|css|fonts|movies|icon)[/\\]|"
    r"(?<![A-Za-z0-9_-])[A-Za-z0-9_-]++/[A-Za-z0-9_-]++/[A-Za-z0-9_.-]++|"
    r"(?<![A-Za-z0-9_-])[A-Za-z0-9_-]++\\[A-Za-z0-9_-]++)",
    re.IGNORECASE,
)
_JS_CODE_RE = re.compile(
    r"(?:\bfunction\b|=>|\$game[A-Za-z0-9_]*|\$data[A-Za-z0-9_]*"
    r"|\bthis\.|\b(?:Scene|Audio|Image|Data)Manager\b|\bMath\."
    r"|\b[A-Za-z_]\w*\.[A-Za-z_]\w*\s*\("
    r"|\b[A-Za-z_]\w*\.[A-Za-z_]\w*\s*[+\-*/%=<>!&|]"
    r"|\beval\s*\(|\breturn\s+|;)",
)
_IDENT_CAMEL_SNAKE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_JP_SCRIPT_RE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff]")


def _tokenize_key(key: str) -> set[str]:
    expanded = _CAMEL_SPLIT_RE.sub(r"\1 \2", str(key or "")).lower()
    return {tok for tok in _KEY_SPLIT_RE.split(expanded) if tok}


def is_safe_plugin_display_key(key: str) -> bool:
    """Layer 1: allowlist display/UI keys and strictly deny technical/script/asset keys."""
    if not isinstance(key, str) or not key.strip():
        return False
    full_tokens = _tokenize_key(key)
    if not full_tokens:
        return False
    if full_tokens & _DISPLAY_KEY_DENY_TOKENS:
        return False
    base_tokens = _tokenize_key(key.split(":", 1)[0])
    return bool(base_tokens & _DISPLAY_KEY_ALLOW_TOKENS)


def is_safe_plugin_display_value(
    value: str, protected_literals: frozenset[str] = frozenset()
) -> bool:
    """Layer 3: reject JS code, asset paths, hex colors, primitives, identifiers, and logic refs."""
    if not isinstance(value, str):
        return False
    stripped = value.strip()
    if not stripped:
        return False
    if stripped in protected_literals or value in protected_literals:
        return False
    if _PURE_NUM_OR_BOOL_RE.fullmatch(stripped):
        return False
    if _HEX_COLOR_RE.fullmatch(stripped):
        return False
    if _ASSET_EXT_RE.search(stripped):
        return False
    path_check_str = _RM_ESCAPE_STRIP_RE.sub("", stripped)
    if _PATH_LIKE_RE.search(path_check_str):
        return False
    if _JS_CODE_RE.search(stripped):
        return False
    # Reject single camelCase or snake_case technical identifiers without spaces.
    if (
        " " not in stripped
        and not _JP_SCRIPT_RE.search(stripped)
        and _IDENT_CAMEL_SNAKE_RE.fullmatch(stripped)
        and ("_" in stripped or any(c.isupper() for c in stripped[1:]))
    ):
        return False
    # Do not extract raw JSON containers as plain text (Layer 2 handles them recursively).
    return not (
        (stripped.startswith("{") and stripped.endswith("}"))
        or (stripped.startswith("[") and stripped.endswith("]"))
    )


def _try_parse_json_string(raw: str, *, label: str) -> tuple[bool, Any]:
    stripped = raw.strip()
    if len(stripped) < 2:
        return False, None
    if not (
        (stripped.startswith("{") and stripped.endswith("}"))
        or (stripped.startswith("[") and stripped.endswith("]"))
    ):
        return False, None
    try:
        _check_json_nesting_depth(stripped, path=Path(label))
        decoder = json.JSONDecoder(parse_constant=_reject_non_standard_json_constant)
        obj, end_idx = decoder.raw_decode(stripped)
        if stripped[end_idx:].strip():
            return False, None
        return True, obj
    except Exception:  # noqa: BLE001
        return False, None


def _encode_plugin_key(key: str) -> str:
    return (
        key.replace("%", "%25")
        .replace(".", "%2E")
        .replace("[", "%5B")
        .replace("]", "%5D")
        .replace("$", "%24")
    )


def _extract_from_value(
    value: Any,
    *,
    file_name: str,
    unit_prefix: str,
    loc_prefix: str,
    key_hint: str,
    protected_literals: frozenset[str],
    out: list[TextUnit],
    depth: int,
) -> None:
    if depth > _MAX_RECURSION_DEPTH:
        return
    if isinstance(value, Mapping):
        for k, v in value.items():
            if not isinstance(k, str):
                continue
            enc_k = _encode_plugin_key(k)
            _extract_from_value(
                v,
                file_name=file_name,
                unit_prefix=f"{unit_prefix}.{enc_k}",
                loc_prefix=f"{loc_prefix}.{k}",
                key_hint=k,
                protected_literals=protected_literals,
                out=out,
                depth=depth + 1,
            )
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            _extract_from_value(
                item,
                file_name=file_name,
                unit_prefix=f"{unit_prefix}[{idx}]",
                loc_prefix=f"{loc_prefix}[{idx}]",
                key_hint=key_hint,
                protected_literals=protected_literals,
                out=out,
                depth=depth + 1,
            )
    elif isinstance(value, str):
        parsed_ok, nested = _try_parse_json_string(value, label=file_name)
        if parsed_ok:
            _extract_from_value(
                nested,
                file_name=file_name,
                unit_prefix=f"{unit_prefix}$json",
                loc_prefix=f"{loc_prefix}$json",
                key_hint=key_hint,
                protected_literals=protected_literals,
                out=out,
                depth=depth + 1,
            )
            return
        if is_safe_plugin_display_key(key_hint) and is_safe_plugin_display_value(
            value, protected_literals
        ):
            out.append(
                TextUnit(
                    unit_id=unit_prefix,
                    file_name=file_name,
                    bucket="UI_MENU",
                    source_text=value,
                    speaker="NARRATOR",
                    location=loc_prefix,
                )
            )


def _patch_value(
    value: Any,
    *,
    unit_prefix: str,
    translations: Mapping[str, str],
    key_hint: str,
    depth: int,
    source_lang: str | None = None,
    custom_tags: tuple[str, ...] = (),
    enable_mz_slug_macros: bool = True,
) -> tuple[Any, bool]:
    if depth > _MAX_RECURSION_DEPTH:
        return value, False
    if isinstance(value, dict):
        changed = False
        new_dict = dict(value)
        for k, v in value.items():
            if not isinstance(k, str):
                continue
            enc_k = _encode_plugin_key(k)
            nv, ch = _patch_value(
                v,
                unit_prefix=f"{unit_prefix}.{enc_k}",
                translations=translations,
                key_hint=k,
                depth=depth + 1,
                source_lang=source_lang,
                custom_tags=custom_tags,
                enable_mz_slug_macros=enable_mz_slug_macros,
            )
            if ch:
                new_dict[k] = nv
                changed = True
        return (new_dict if changed else value), changed
    if isinstance(value, list):
        changed = False
        new_list = list(value)
        for idx, item in enumerate(value):
            nv, ch = _patch_value(
                item,
                unit_prefix=f"{unit_prefix}[{idx}]",
                translations=translations,
                key_hint=key_hint,
                depth=depth + 1,
                source_lang=source_lang,
                custom_tags=custom_tags,
                enable_mz_slug_macros=enable_mz_slug_macros,
            )
            if ch:
                new_list[idx] = nv
                changed = True
        return (new_list if changed else value), changed
    if isinstance(value, str):
        parsed_ok, nested = _try_parse_json_string(value, label="plugins.js")
        if parsed_ok:
            nv, ch = _patch_value(
                nested,
                unit_prefix=f"{unit_prefix}$json",
                translations=translations,
                key_hint=key_hint,
                depth=depth + 1,
                source_lang=source_lang,
                custom_tags=custom_tags,
                enable_mz_slug_macros=enable_mz_slug_macros,
            )
            if ch:
                return json.dumps(nv, ensure_ascii=False, separators=(",", ":")), True
            return value, False
        if unit_prefix in translations and is_safe_plugin_display_key(key_hint):
            cand = translations[unit_prefix]
            if (
                isinstance(cand, str)
                and cand.strip()
                and cand != value
                and validate_translation(
                    value,
                    cand,
                    bucket="UI_MENU",
                    source_lang=source_lang,
                    custom_tags=custom_tags,
                    enable_mz_slug_macros=enable_mz_slug_macros,
                ).valid
            ):
                return cand, True
    return value, False


def extract_plugins_js_units(
    plugins_path: Path,
    *,
    protected_literals: frozenset[str] = frozenset(),
    allowed_base: Path | None = None,
) -> list[TextUnit]:
    """Extract safe display TextUnits from active entries (`status: true`) in `js/plugins.js`."""
    from lokarpg.engines.rm_json.inspector import _ensure_within_base, _is_reparse_or_symlink

    if _is_reparse_or_symlink(plugins_path):
        return []
    base_dir = (allowed_base if allowed_base is not None else plugins_path.parent).resolve()
    try:
        _ensure_within_base(plugins_path, base_dir, plugins_path.name)
        if not plugins_path.is_file() or plugins_path.stat().st_size > MAX_JSON_FILE_BYTES:
            return []
        raw_text = plugins_path.read_bytes().decode("utf-8-sig", errors="strict")
        arr_start = _find_plugins_array_start(raw_text)
        if arr_start is None:
            return []
        _check_json_nesting_depth(raw_text[arr_start:], path=plugins_path)
        decoder = json.JSONDecoder(parse_constant=_reject_non_standard_json_constant)
        entries, _ = decoder.raw_decode(raw_text, arr_start)
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return []
    if not isinstance(entries, list):
        return []
    out: list[TextUnit] = []
    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict) or entry.get("status") is not True:
            continue
        params = entry.get("parameters")
        if not isinstance(params, dict):
            continue
        name = str(entry.get("name") or f"plugin_{idx}")
        for k, v in params.items():
            if not isinstance(k, str):
                continue
            enc_k = _encode_plugin_key(k)
            _extract_from_value(
                v,
                file_name="plugins.js",
                unit_prefix=f"plugins.js:{idx}:{name}.{enc_k}",
                loc_prefix=f"plugins[{idx}].parameters.{k}",
                key_hint=k,
                protected_literals=protected_literals,
                out=out,
                depth=1,
            )
    return out


def inject_plugins_js_translations(
    raw_js: str,
    units: Sequence[TextUnit],
    translations: Mapping[str, str],
    *,
    source_lang: str | None = None,
    custom_tags: tuple[str, ...] = (),
    enable_mz_slug_macros: bool = True,
) -> str:
    """Patch safe active plugin parameters inside `var $plugins = [...];` preserving header/tail."""
    if not raw_js or not translations:
        return raw_js
    eligible_ids = {
        u.unit_id
        for u in units
        if u.file_name == "plugins.js"
        and not u.protected_logic
        and not u.unsupported
        and u.unit_id in translations
    }
    if not eligible_ids:
        return raw_js
    filtered_trans = {uid: translations[uid] for uid in eligible_ids}
    arr_start = _find_plugins_array_start(raw_js)
    if arr_start is None:
        return raw_js
    try:
        decoder = json.JSONDecoder(parse_constant=_reject_non_standard_json_constant)
        entries, arr_end = decoder.raw_decode(raw_js, arr_start)
    except (ValueError, RecursionError):
        return raw_js
    if not isinstance(entries, list):
        return raw_js

    changed_any = False
    new_entries = list(entries)
    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict) or entry.get("status") is not True:
            continue
        params = entry.get("parameters")
        if not isinstance(params, dict):
            continue
        name = str(entry.get("name") or f"plugin_{idx}")
        new_params, ch = _patch_value(
            params,
            unit_prefix=f"plugins.js:{idx}:{name}",
            translations=filtered_trans,
            key_hint="",
            depth=0,
            source_lang=source_lang,
            custom_tags=custom_tags,
            enable_mz_slug_macros=enable_mz_slug_macros,
        )
        if ch:
            new_entry = dict(entry)
            new_entry["parameters"] = new_params
            new_entries[idx] = new_entry
            changed_any = True

    if not changed_any:
        return raw_js
    encoded = json.dumps(new_entries, ensure_ascii=False, indent=2)
    arr_slice = raw_js[arr_start:arr_end]
    if "\r\n" in arr_slice or ("\n" not in arr_slice and "\r\n" in raw_js):
        encoded = encoded.replace("\n", "\r\n")
    return raw_js[:arr_start] + encoded + raw_js[arr_end:]


def extract_mz_357_units(
    params: list[Any],
    *,
    file_name: str,
    unit_prefix: str,
    loc_prefix: str,
    protected_literals: frozenset[str],
    out: list[TextUnit],
) -> None:
    """Extract safe display strings from MZ command 357 `params[3]` (nested args supported)."""
    if len(params) < 4 or not isinstance(params[3], Mapping):
        return
    for k, v in params[3].items():
        if not isinstance(k, str):
            continue
        enc_k = _encode_plugin_key(k)
        _extract_from_value(
            v,
            file_name=file_name,
            unit_prefix=f"{unit_prefix}:357.{enc_k}",
            loc_prefix=f"{loc_prefix}.parameters[3].{k}",
            key_hint=k,
            protected_literals=protected_literals,
            out=out,
            depth=1,
        )


def patch_mz_357_args(
    args_dict: dict[str, Any],
    *,
    unit_prefix: str,
    translations: Mapping[str, str],
    source_lang: str | None = None,
    custom_tags: tuple[str, ...] = (),
    enable_mz_slug_macros: bool = True,
) -> tuple[dict[str, Any], bool]:
    """Patch safe display strings back into MZ command 357 `params[3]` (keeps other keys)."""
    return _patch_value(
        args_dict,
        unit_prefix=f"{unit_prefix}:357",
        translations=translations,
        key_hint="",
        depth=0,
        source_lang=source_lang,
        custom_tags=custom_tags,
        enable_mz_slug_macros=enable_mz_slug_macros,
    )
