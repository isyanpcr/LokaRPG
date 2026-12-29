"""Read-only RPG Maker MV project inspector and strict JSON I/O utilities."""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
import time
from contextlib import suppress
from pathlib import Path
from typing import Any, NoReturn
from urllib.parse import unquote

from lokarpg.core.models import (
    DatabaseTerms,
    EncryptedOrCorruptDataError,
    FontInfo,
    NotMVProjectError,
    PluginFlags,
    ProjectProfile,
)
from lokarpg.core.shield import expand_conjunction_shield_terms
from lokarpg.engines.base import EngineType, get_engine_spec

ENIGMA_EXE_THRESHOLD_BYTES = 50 * 1024 * 1024
MAX_JSON_FILE_BYTES = 50 * 1024 * 1024
MAX_CSS_FILE_BYTES = 1 * 1024 * 1024
MAX_JSON_NESTING_DEPTH = 128
_JSON_STRING_RE = re.compile(r'"(?:[^"\\]++|\\.)*+"?', re.DOTALL)
_JSON_NON_BRACKET_RE = re.compile(r"[^\[\]{}]++")
_ASCII_KEEP_BRACKETS_TRANS = str.maketrans(
    "",
    "",
    "".join(chr(i) for i in range(128) if chr(i) not in "[]{}"),
)
_MZ_ADVANCED_KEYS: frozenset[str] = frozenset({"uiAreaWidth", "mainFontFilename", "screenWidth"})
_MZ_EXCLUSIVE_SYSTEM_KEYS: frozenset[str] = frozenset(
    {"battleSystem", "optAutosave", "itemCategories", "titleCommandWindow"}
)

DATABASE_TABLES: tuple[str, ...] = (
    "Actors",
    "Items",
    "Skills",
    "Weapons",
    "Armors",
    "Enemies",
    "Classes",
    "States",
    "MapInfos",
)

_KNOWN_PLUGIN_FLAGS: dict[str, str] = {
    "YEP_CoreEngine": "yep_core_engine",
    "YEP_MessageCore": "yep_message_core",
    "GALV_MessageStyles": "galv_message_styles",
    "GALV_MessageBusts": "galv_message_busts",
    "MPP_ChoiceEX": "mpp_choice_ex",
    "MPP_ChoiceEX_Op1": "mpp_choice_ex_op1",
    "MPP_MessageEX": "mpp_message_ex",
    "MPP_MessageEX_Op1": "mpp_message_ex_op1",
    "DarkPlasma_NameWindow": "darkplasma_name_window",
    "DTextPicture": "dtext_picture",
    "TRP_Skit": "trp_skit",
    "TRP_SkitConfig": "trp_skit_config",
    "TRP_SkitMZ": "trp_skit_mz",
    "HIME_LargeChoices": "hime_large_choices",
    "VisuMZ_0_CoreEngine": "visumz_core_engine",
    "VisuMZ_1_MessageCore": "visumz_message_core",
    "GALV_MessageBustsMZ": "galv_message_busts_mz",
    "FOSSIL": "fossil_active",
    "FOSSIL_Post": "fossil_active",
    "DKTools_Localization": "dktools_localization",
    "Hendrix_Localization": "hendrix_localization",
    "CGMZ_MenuCommandWindow": "cgmz_menu_command_window",
}

_CSS_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_CUSTOM_MACRO_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_OPENTYPE_SIZE_PAIR_RE = re.compile(r"['\"]?(\d+)['\"]?\s*:\s*(\d+)")
_FONT_FACE_BLOCK_RE = re.compile(r"@font-face\s*\{([^}]*)\}", re.IGNORECASE | re.DOTALL)
_GAMEFONT_FAMILY_RE = re.compile(
    r"font-family\s*:\s*(?:(['\"])GameFont\1|GameFont)(?=\s*(?:[,;}]|$))",
    re.IGNORECASE,
)
_CSS_URL_RE = re.compile(r"""url\(\s*['"]?([^'")]+?)['"]?\s*\)""", re.IGNORECASE)
_URI_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
_IMG_EXTENSIONS: frozenset[str] = frozenset({".png", ".webp", ".rpgmvp", ".png_"})
_TIER1_UI_DIRS: frozenset[str] = frozenset(
    {"menus", "menu", "system", "titles1", "titles2", "battlecommands", "hud", "ui"}
)
_TIER2_PICTURE_DIRS: frozenset[str] = frozenset({"pictures"})
_IGNORED_IMG_DIRS: frozenset[str] = frozenset(
    {
        "characters",
        "faces",
        "tilesets",
        "enemies",
        "sv_enemies",
        "sv_actors",
        "animations",
        "battlebacks1",
        "battlebacks2",
        "parallaxes",
    }
)
_UI_PREFIX = r"(?:cmd|command|com|btn|button|menu|tab|icon)"
_UI_SUFFIX = (
    r"(?:hover|select(?:ed)?|active|on|off|disabled|press(?:ed)?|over|down|normal|focus|\d+)"
)
_IMAGE_MENU_MOG_PLUGINS_CF: frozenset[str] = frozenset(
    {
        "mog_scenemenu",
        "mog_sceneitem",
        "mog_sceneskill",
        "mog_sceneequip",
        "mog_sceneshop",
        "mog_battlecommands",
        "mog_titlepicturecom",
    }
)


def _reject_non_standard_json_constant(value: str) -> NoReturn:
    raise ValueError(f"Non-standard JSON constant {value!r} is not allowed")


def _check_json_nesting_depth(
    text: str,
    max_depth: int = MAX_JSON_NESTING_DEPTH,
    *,
    path: Path | str = "<json>",
) -> None:
    """Reject deeply nested JSON structures iteratively before calling `json.loads`."""
    if len(text) <= max_depth or (text.count("[") + text.count("{") <= max_depth):
        return

    stripped = _JSON_STRING_RE.sub("", text)
    if stripped.count("[") + stripped.count("{") <= max_depth:
        return

    brackets = (
        stripped.translate(_ASCII_KEEP_BRACKETS_TRANS)
        if stripped.isascii()
        else _JSON_NON_BRACKET_RE.sub("", stripped)
    )
    depth = 0
    for ch in brackets:
        if ch == "[" or ch == "{":
            depth += 1
            if depth > max_depth:
                raise EncryptedOrCorruptDataError(
                    "json_too_deep",
                    f"JSON nesting exceeds {max_depth} levels in {path}",
                )
        elif depth > 0:
            depth -= 1


def decode_mv_json_bytes(raw_bytes: bytes, path: Path | str = "<json>") -> Any:
    """Decode MV/MZ JSON bytes with utf-8-sig, size cap, nesting guard, and strict error mapping."""
    if len(raw_bytes) > MAX_JSON_FILE_BYTES:
        raise EncryptedOrCorruptDataError(
            "json_too_large",
            f"JSON file exceeds {MAX_JSON_FILE_BYTES} bytes limit: {path}",
        )

    try:
        text = raw_bytes.decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError as exc:
        raise EncryptedOrCorruptDataError(
            "non_utf8_json",
            f"JSON file is encrypted or not valid UTF-8: {path}",
        ) from exc

    _check_json_nesting_depth(text, path=path)

    try:
        return json.loads(text, parse_constant=_reject_non_standard_json_constant)
    except RecursionError as exc:
        raise EncryptedOrCorruptDataError(
            "json_too_deep",
            f"JSON nesting exceeds safe recursion depth in {path}",
        ) from exc
    except (json.JSONDecodeError, ValueError) as exc:
        msg = exc.msg if isinstance(exc, json.JSONDecodeError) else str(exc)
        raise EncryptedOrCorruptDataError(
            "invalid_json",
            f"Malformed JSON in {path}: {msg}",
        ) from exc


def read_mv_json(path: Path, *, allowed_base: Path | None = None) -> Any:
    """Read an MV/MZ JSON file with utf-8-sig decoding, size cap, and strict error mapping."""
    if allowed_base is not None and (_is_reparse_or_symlink(path) or path.exists()):
        _ensure_within_base(path, allowed_base.resolve(), path.name)
    if not path.is_file():
        raise EncryptedOrCorruptDataError(
            "missing_json_file",
            f"Required JSON file not found: {path}",
        )

    if path.stat().st_size > MAX_JSON_FILE_BYTES:
        raise EncryptedOrCorruptDataError(
            "json_too_large",
            f"JSON file exceeds {MAX_JSON_FILE_BYTES} bytes limit: {path}",
        )

    return decode_mv_json_bytes(path.read_bytes(), path)


def _replace_with_retry(
    src: Path,
    dst: Path,
    *,
    attempts: int = 5,
    base_delay: float = 0.02,
) -> None:
    for attempt in range(attempts):
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            is_retryable = isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in (
                5,
                32,
            )
            if not is_retryable or attempt == attempts - 1:
                raise
            time.sleep(base_delay * (attempt + 1))


def _fsync_parent_dir(dir_path: Path) -> None:
    if os.name == "nt":
        return
    dir_fd = -1
    try:
        dir_fd = os.open(dir_path, os.O_RDONLY)
        os.fsync(dir_fd)
    except OSError:
        return
    finally:
        if dir_fd >= 0:
            with suppress(OSError):
                os.close(dir_fd)


def write_mv_json(path: Path, data: Any, *, fsync: bool = True) -> bytes:
    """Write MV JSON as single-line compact UTF-8 without BOM."""
    serialized = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    payload = serialized.encode("utf-8")
    if payload.startswith(b"\xef\xbb\xbf") or b"\n" in payload:
        raise ValueError(f"MV JSON serialization invariant violated for {path}")

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    fd_owned = False
    try:
        with os.fdopen(fd, "wb") as handle:
            fd_owned = True
            handle.write(payload)
            handle.flush()
            if fsync:
                os.fsync(handle.fileno())
        _replace_with_retry(tmp_path, path)
        if fsync and os.name != "nt":
            _fsync_parent_dir(path.parent)
    except BaseException:
        if not fd_owned:
            with suppress(OSError):
                os.close(fd)
        with suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise
    return payload


def assert_strict_json_equal(a: Any, b: Any, path: str = "$") -> None:
    """Assert exact structural, value, key-order, and scalar-type equality."""
    if type(a) is not type(b):
        raise AssertionError(f"Type mismatch at {path}: {type(a).__name__} != {type(b).__name__}")

    if isinstance(a, dict):
        if list(a.keys()) != list(b.keys()):
            raise AssertionError(f"Key order/set mismatch at {path}")
        for key in a:
            assert_strict_json_equal(a[key], b[key], f"{path}.{key}")
    elif isinstance(a, list):
        if len(a) != len(b):
            raise AssertionError(f"List length mismatch at {path}: {len(a)} != {len(b)}")
        for idx, (left, right) in enumerate(zip(a, b)):
            assert_strict_json_equal(left, right, f"{path}[{idx}]")
    elif a != b:
        raise AssertionError(f"Value mismatch at {path}: {a!r} != {b!r}")


def _is_reparse_or_symlink(path: Path) -> bool:
    """Return True if `path` is a symlink or Windows junction/reparse point (Py 3.11+)."""
    try:
        if path.is_symlink():
            return True
    except OSError:
        pass
    isjunction = getattr(os.path, "isjunction", None)
    if callable(isjunction):
        try:
            if isjunction(path):
                return True
        except OSError:
            pass
    try:
        st = os.lstat(path)
    except OSError:
        return False
    attrs = getattr(st, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(attrs & reparse_flag)


def find_child_ci(
    parent: Path,
    target_name: str,
    *,
    want_dir: bool | None = None,
) -> Path | None:
    """Resolve a direct child of `parent` case-insensitively with exact-name priority."""
    if not parent.is_dir():
        return None
    target_cf = target_name.casefold()
    try:
        entries = [parent / name for name in os.listdir(parent)]
    except OSError:
        return None
    matches: list[Path] = []
    for entry in entries:
        if entry.name.casefold() != target_cf:
            continue
        if _is_reparse_or_symlink(entry):
            matches.append(entry)
            continue
        if want_dir is True and not entry.is_dir():
            continue
        if want_dir is False and not entry.is_file():
            continue
        matches.append(entry)
    if not matches:
        return None
    matches.sort(key=lambda p: (p.name != target_name, p.name))
    return matches[0]


def iter_json_files_ci(data_dir: Path) -> list[Path]:
    """Return direct `.json` children of `data_dir` case-insensitively in sorted order."""
    if not data_dir.is_dir():
        return []
    try:
        entries = [data_dir / name for name in os.listdir(data_dir)]
    except OSError:
        return []
    return sorted(
        (p for p in entries if p.suffix.casefold() == ".json"),
        key=lambda p: p.name,
    )


def _ensure_within_base(path: Path, allowed_base: Path, label: str) -> Path:
    resolved = path.resolve()
    if not resolved.is_relative_to(allowed_base):
        raise NotMVProjectError(
            "symlink_escape",
            f"{label} escapes allowed project directory via symlink: {path}",
        )
    if _is_reparse_or_symlink(path) and not resolved.is_relative_to(allowed_base):
        raise NotMVProjectError(
            "symlink_escape",
            f"{label} escapes allowed project directory via junction: {path}",
        )
    return resolved


def _detect_js_engine(app_root: Path, allowed_base: Path) -> EngineType | None:
    js_dir = find_child_ci(app_root, "js", want_dir=True)
    if js_dir is None:
        return None
    if _is_reparse_or_symlink(js_dir) or js_dir.exists():
        resolved_js = _ensure_within_base(js_dir, allowed_base, "js")
    else:
        return None

    mz_core = find_child_ci(resolved_js, "rmmz_core.js", want_dir=False)
    mv_core = find_child_ci(resolved_js, "rpg_core.js", want_dir=False)
    has_mz = False
    has_mv = False

    if mz_core is not None and (_is_reparse_or_symlink(mz_core) or mz_core.exists()):
        resolved_mz = _ensure_within_base(mz_core, allowed_base, "rmmz_core.js")
        has_mz = resolved_mz.is_file()
    if mv_core is not None and (_is_reparse_or_symlink(mv_core) or mv_core.exists()):
        resolved_mv = _ensure_within_base(mv_core, allowed_base, "rpg_core.js")
        has_mv = resolved_mv.is_file()

    if has_mz and has_mv:
        raise NotMVProjectError(
            "ambiguous_layout",
            f"Both MV and MZ JS cores found under {app_root}",
        )
    if has_mz:
        return "mz"
    if has_mv:
        return "mv"
    return None


def _is_mz_system_data(system_data: Any) -> bool:
    if not isinstance(system_data, dict):
        return False
    advanced = system_data.get("advanced")
    if isinstance(advanced, dict) and any(key in advanced for key in _MZ_ADVANCED_KEYS):
        return True
    return any(key in system_data for key in _MZ_EXCLUSIVE_SYSTEM_KEYS)


def _detect_engine_from_system_json(system_path: Path) -> EngineType:
    if not system_path.is_file():
        return "mv"
    try:
        data = read_mv_json(system_path)
    except EncryptedOrCorruptDataError:
        return "mv"
    return "mz" if _is_mz_system_data(data) else "mv"


def resolve_project_layout(project_root: Path) -> tuple[EngineType, Path, Path]:
    """Resolve `(engine, app_root, data_dir)` deterministically for MV and MZ projects."""
    root = project_root.resolve()
    if not root.is_dir():
        raise NotMVProjectError(
            "invalid_project_root",
            f"Project path does not exist or is not a directory: {project_root}",
        )

    www_app = find_child_ci(root, "www", want_dir=True) or (root / "www")
    www_data = (
        (find_child_ci(www_app, "data", want_dir=True) or (www_app / "data"))
        if www_app.is_dir()
        else (www_app / "data")
    )
    direct_app = root
    direct_data = find_child_ci(root, "data", want_dir=True) or (root / "data")
    contents_dir = find_child_ci(root, "Contents", want_dir=True) or (root / "Contents")
    resources_dir = (
        (find_child_ci(contents_dir, "Resources", want_dir=True) or (contents_dir / "Resources"))
        if contents_dir.is_dir()
        else (contents_dir / "Resources")
    )
    mac_app = (
        (find_child_ci(resources_dir, "app.nw", want_dir=True) or (resources_dir / "app.nw"))
        if resources_dir.is_dir()
        else (resources_dir / "app.nw")
    )
    mac_data = (
        (find_child_ci(mac_app, "data", want_dir=True) or (mac_app / "data"))
        if mac_app.is_dir()
        else (mac_app / "data")
    )
    candidates: tuple[tuple[Path, Path], ...] = (
        (www_app, www_data),
        (direct_app, direct_data),
        (mac_app, mac_data),
    )

    for cand_app, cand_data in candidates:
        if _is_reparse_or_symlink(cand_app):
            _ensure_within_base(cand_app, root, "app_root")
        if _is_reparse_or_symlink(cand_data):
            _ensure_within_base(cand_data, root, "data_dir")
        sys_cand = find_child_ci(cand_data, "System.json", want_dir=False)
        if sys_cand is not None and _is_reparse_or_symlink(sys_cand):
            _ensure_within_base(sys_cand, root, "System.json")

    www_sys = find_child_ci(www_data, "System.json", want_dir=False)
    direct_sys = find_child_ci(direct_data, "System.json", want_dir=False)
    www_has_sys = www_sys is not None and www_sys.is_file()
    direct_has_sys = direct_sys is not None and direct_sys.is_file()
    if www_has_sys and direct_has_sys:
        assert www_sys is not None and direct_sys is not None
        resolved_www_app = _ensure_within_base(www_app, root, "app_root")
        resolved_www_data = _ensure_within_base(www_data, root, "data_dir")
        resolved_direct_app = _ensure_within_base(direct_app, root, "app_root")
        resolved_direct_data = _ensure_within_base(direct_data, root, "data_dir")
        _ensure_within_base(www_sys, root, "System.json")
        _ensure_within_base(direct_sys, root, "System.json")

        www_js = _detect_js_engine(resolved_www_app, root)
        direct_js = _detect_js_engine(resolved_direct_app, root)
        if (www_js is None and direct_js is None) or (www_js is not None and direct_js is not None):
            raise NotMVProjectError(
                "ambiguous_layout",
                f"Ambiguous RPG Maker layout in {root}: both www/data and data contain "
                "System.json without disambiguating JS marker.",
            )
        if direct_js is not None:
            return direct_js, resolved_direct_app, resolved_direct_data
        assert www_js is not None
        return www_js, resolved_www_app, resolved_www_data

    chosen_pair: tuple[Path, Path] | None = None
    for cand_app, cand_data in candidates:
        cand_sys = find_child_ci(cand_data, "System.json", want_dir=False)
        if cand_sys is not None and cand_sys.is_file():
            chosen_pair = (cand_app, cand_data)
            break
    if chosen_pair is None:
        for cand_app, cand_data in candidates:
            if cand_data.is_dir():
                chosen_pair = (cand_app, cand_data)
                break

    if chosen_pair is not None:
        cand_app, cand_data = chosen_pair
        resolved_app = _ensure_within_base(cand_app, root, "app_root")
        resolved_data = _ensure_within_base(cand_data, root, "data_dir")
        sys_file = find_child_ci(resolved_data, "System.json", want_dir=False) or (
            resolved_data / "System.json"
        )
        if _is_reparse_or_symlink(sys_file) or sys_file.exists():
            _ensure_within_base(sys_file, root, "System.json")
        js_engine = _detect_js_engine(resolved_app, root)
        engine = js_engine or _detect_engine_from_system_json(sys_file)
        return engine, resolved_app, resolved_data

    root_sys = find_child_ci(root, "System.json", want_dir=False)
    if root_sys is not None and (_is_reparse_or_symlink(root_sys) or root_sys.is_file()):
        _ensure_within_base(root_sys, root, "System.json")
        if root.name.casefold() == "data" and root.parent != root:
            parent_resolved = root.parent.resolve()
            if root.is_relative_to(parent_resolved):
                js_engine = _detect_js_engine(parent_resolved, parent_resolved)
                if js_engine is not None:
                    return js_engine, parent_resolved, root
                parent_data = find_child_ci(parent_resolved, "data", want_dir=True)
                is_valid_www = (
                    root.parent.name.casefold() == "www"
                    and parent_data is not None
                    and parent_data.resolve() == root
                )
                if is_valid_www:
                    return _detect_engine_from_system_json(root_sys), parent_resolved, root
        return _detect_engine_from_system_json(root_sys), root, root

    exe_candidates = sorted(
        (p for p in root.iterdir() if p.suffix.casefold() == ".exe"),
        key=lambda p: p.name,
    )
    for exe_path in exe_candidates:
        if exe_path.is_file() and exe_path.stat().st_size > ENIGMA_EXE_THRESHOLD_BYTES:
            raise NotMVProjectError(
                "enigma_bundle_detected",
                f"Enigma Virtual Box bundle detected without extracted data/: {exe_path.name}",
            )

    raise NotMVProjectError(
        "missing_data_dir",
        f"No RPG Maker MV/MZ data/ directory found under: {root}",
    )


def resolve_mv_layout(project_root: Path) -> tuple[Path, Path]:
    """Resolve `(app_root, data_dir)` for MV/MZ projects (backward-compatible wrapper)."""
    _, app_root, data_dir = resolve_project_layout(project_root)
    return app_root, data_dir


def _is_js_ident_char(ch: str) -> bool:
    return ch.isalnum() or ch in ("_", "$")


def _find_js_line_end(text: str, start: int) -> int:
    """Return index of the next JS line terminator (`\\n`, `\\r`, `\\u2028`, `\\u2029`) or EOF."""
    length = len(text)
    pos = start
    while pos < length:
        if text[pos] in ("\n", "\r", "\u2028", "\u2029"):
            return pos
        pos += 1
    return length


def _skip_js_ws_and_comments(text: str, pos: int) -> int:
    length = len(text)
    while pos < length:
        if text[pos].isspace():
            pos += 1
        elif text.startswith("//", pos):
            nl = _find_js_line_end(text, pos + 2)
            if nl >= length:
                pos = length
            elif text.startswith("\r\n", nl):
                pos = nl + 2
            else:
                pos = nl + 1
        elif text.startswith("/*", pos):
            end = text.find("*/", pos + 2)
            pos = length if end == -1 else end + 2
        else:
            break
    return pos


def _skip_js_string(
    text: str,
    pos: int,
    *,
    dead_bt_starts: set[int] | None = None,
) -> int:
    quote = text[pos]
    length = len(text)
    if quote in ("'", '"'):
        pos += 1
        while pos < length:
            ch = text[pos]
            if ch == "\\":
                pos += 3 if text.startswith("\r\n", pos + 1) else 2
            elif ch in ("\r", "\n", "\u2028", "\u2029"):
                return pos
            elif ch == quote:
                return pos + 1
            else:
                pos += 1
        return length

    if dead_bt_starts is not None and pos in dead_bt_starts:
        return length

    bt_stack: list[int] = [pos]
    expr_stack: list[list[Any]] = []
    cur = pos + 1
    while bt_stack and cur < length:
        if len(expr_stack) < len(bt_stack):
            ch = text[cur]
            if ch == "\\":
                cur += 3 if text.startswith("\r\n", cur + 1) else 2
                continue
            if ch == "$" and cur + 1 < length and text[cur + 1] == "{":
                expr_stack.append([cur + 2, -1, -1, 1, [], -1])
                cur += 2
                continue
            if ch == "`":
                bt_stack.pop()
                cur += 1
                if not bt_stack:
                    return cur
                expr_stack[-1][1] = cur - 1
                continue
            cur += 1
            continue

        es = expr_stack[-1]
        ich = text[cur]
        if text.startswith("//", cur):
            nl = _find_js_line_end(text, cur + 2)
            if nl >= length:
                cur = length
            elif text.startswith("\r\n", nl):
                cur = nl + 2
            else:
                cur = nl + 1
            continue
        if text.startswith("/*", cur):
            end_c = text.find("*/", cur + 2)
            cur = length if end_c == -1 else end_c + 2
            continue
        if ich == "/" and _can_start_js_regex(
            text,
            cur,
            after_cond_paren=(es[1] >= 0 and es[1] == es[5]),
            eff_prev_idx=es[1],
            prev_was_regex=(es[1] >= 0 and es[1] == es[2]),
        ):
            end_rx = _skip_js_regex(text, cur)
            es[1] = end_rx - 1
            es[2] = end_rx - 1
            cur = end_rx
            continue
        if ich in ("'", '"'):
            q_end = _skip_js_string(text, cur)
            es[1] = q_end - 1 if q_end > cur else cur
            cur = q_end
            continue
        if ich == "`":
            if dead_bt_starts is not None and cur in dead_bt_starts:
                return length
            bt_stack.append(cur)
            cur += 1
            continue
        if ich == "(":
            es[4].append(_is_preceded_by_cond_kw(text, cur, es[1]))
            es[1] = cur
        elif ich == ")":
            if es[4] and es[4].pop():
                es[5] = cur
            es[1] = cur
        elif ich == "{":
            es[3] += 1
            es[1] = cur
        elif ich == "}":
            es[3] -= 1
            if es[3] == 0:
                expr_stack.pop()
                cur += 1
                continue
            es[1] = cur
        elif not ich.isspace():
            es[1] = cur
        cur += 1

    if bt_stack and dead_bt_starts is not None:
        dead_bt_starts.update(bt_stack)
    return length


_JS_REGEX_PREFIX_KEYWORDS: frozenset[str] = frozenset(
    {
        "return",
        "case",
        "throw",
        "typeof",
        "void",
        "delete",
        "in",
        "instanceof",
        "new",
        "yield",
        "await",
        "else",
        "do",
    }
)


def _is_member_access_dot(text: str, floor: int, dot_idx: int) -> bool:
    """Return True when `text[dot_idx]` is a property-access `.` (not `...` spread)."""
    if dot_idx < floor or text[dot_idx] != ".":
        return False
    return not (dot_idx - 2 >= floor and text[dot_idx - 1] == "." and text[dot_idx - 2] == ".")


def _prev_js_line_start(text: str, floor: int, idx: int) -> int:
    nl_n = text.rfind("\n", floor, idx + 1)
    nl_r = text.rfind("\r", floor, idx + 1)
    start = max(floor, nl_n + 1, nl_r + 1)
    if not text.isascii():
        nl_ls = text.rfind("\u2028", start, idx + 1)
        nl_ps = text.rfind("\u2029", start, idx + 1)
        start = max(start, nl_ls + 1, nl_ps + 1)
    return start


def _find_js_block_comment_open(text: str, floor: int, close_star_idx: int) -> int:
    """Find the outermost `/*` matching `*/` at `close_star_idx` linearly."""
    last_open = text.rfind("/*", floor, close_star_idx)
    if last_open == -1:
        return -1
    prev_close = text.rfind("*/", floor, last_open)
    if prev_close != -1:
        if prev_close > floor and text[prev_close - 1] == "/":
            prev_prev_close = text.rfind("*/", floor, prev_close - 1)
            earlier_from = floor if prev_prev_close == -1 else prev_prev_close + 2
            bound = (
                prev_close - 1
                if text.find("/*", earlier_from, prev_close - 1) == -1
                else prev_close + 2
            )
        else:
            bound = prev_close + 2
    else:
        bound = floor

    search_pos = bound
    while True:
        cand = text.find("/*", search_pos, last_open)
        if cand == -1:
            return last_open
        line_start = _prev_js_line_start(text, floor, cand)
        q: str | None = None
        in_lc = False
        k = line_start
        while k < cand:
            c = text[k]
            if q is not None:
                if c == "\\" and k + 1 < cand:
                    k += 2
                    continue
                if c == q:
                    q = None
                k += 1
                continue
            if c == "/" and k + 1 < cand and text[k + 1] == "/":
                in_lc = True
                break
            if c in ("'", '"', "`"):
                q = c
            k += 1
        if not in_lc and q is None:
            return cand
        if in_lc:
            nl_n = text.find("\n", cand + 2, last_open)
            nl_r = text.find("\r", cand + 2, last_open)
            if nl_n != -1 and nl_r != -1:
                search_pos = min(nl_n, nl_r) + 1
            elif nl_n != -1 or nl_r != -1:
                search_pos = (nl_n if nl_n != -1 else nl_r) + 1
            else:
                return last_open
        else:
            j = cand + 2
            while j < last_open:
                cj = text[j]
                if cj in ("\n", "\r"):
                    j += 1
                    break
                if cj == "\\" and j + 1 < last_open:
                    j += 2
                    continue
                if cj == q:
                    j += 1
                    break
                j += 1
            search_pos = j


def _strip_js_line_comment_on_line(text: str, floor: int, idx: int) -> int | None:
    """If `idx` lies inside a trailing `// ...` comment on its line, return index before `//`."""
    line_start = _prev_js_line_start(text, floor, idx)
    line_end = idx + 1
    if text.find("//", line_start, line_end) == -1:
        return None
    k = line_start
    first_close = text.find("*/", line_start, line_end)
    if first_close != -1:
        open_before = _find_js_block_comment_open(text, floor, first_close)
        if open_before != -1 and open_before < line_start:
            k = first_close + 2
    q: str | None = None
    in_bc = False
    while k < line_end:
        c = text[k]
        if in_bc:
            if c == "*" and k + 1 < line_end and text[k + 1] == "/":
                in_bc = False
                k += 2
                continue
            k += 1
            continue
        if q is not None:
            if c == "\\" and k + 1 < line_end:
                k += 2
                continue
            if c == q:
                q = None
            k += 1
            continue
        if c == "/" and k + 1 < line_end:
            nxt = text[k + 1]
            if nxt == "/":
                return k - 1
            if nxt == "*":
                in_bc = True
                k += 2
                continue
        elif c in ("'", '"', "`"):
            q = c
        k += 1
    return None


def _skip_ws_and_block_comments_back(text: str, floor: int, idx: int) -> int:
    while idx >= floor:
        crossed_nl = False
        while idx >= floor and text[idx].isspace():
            if text[idx] in ("\n", "\r", "\u2028", "\u2029"):
                crossed_nl = True
            idx -= 1
        if idx < floor:
            break
        if crossed_nl:
            lc_before = _strip_js_line_comment_on_line(text, floor, idx)
            if lc_before is not None:
                idx = lc_before
                continue
        if idx - 1 >= floor and text[idx] == "/" and text[idx - 1] == "*":
            open_c = _find_js_block_comment_open(text, floor, idx - 1)
            if open_c == -1:
                break
            idx = open_c - 1
            continue
        break
    return idx


def _is_preceded_by_cond_kw(
    text: str, open_paren_pos: int, eff_prev_idx: int | None = None
) -> bool:
    if eff_prev_idx is not None:
        scan = eff_prev_idx
    else:
        scan = open_paren_pos - 1
        if scan >= 0 and (text[scan] == "/" or text[scan].isspace()):
            scan = _skip_ws_and_block_comments_back(text, 0, scan)
    if scan < 0 or not _is_js_ident_char(text[scan]):
        return False
    kw_end = scan + 1
    kw_start = scan
    while kw_start >= 0 and _is_js_ident_char(text[kw_start]):
        kw_start -= 1
    if text[kw_start + 1 : kw_end] not in ("if", "while", "for", "with"):
        return False
    p = kw_start
    if p >= 0 and (text[p] == "/" or text[p].isspace()):
        p = _skip_ws_and_block_comments_back(text, 0, p)
    return not _is_member_access_dot(text, 0, p)


def _can_start_js_regex(
    text: str,
    slash_pos: int,
    *,
    after_cond_paren: bool | None = None,
    eff_prev_idx: int | None = None,
    prev_was_regex: bool = False,
) -> bool:
    if eff_prev_idx is not None:
        prev = eff_prev_idx
    else:
        prev = slash_pos - 1
        if prev >= 0 and (text[prev] == "/" or text[prev].isspace()):
            prev = _skip_ws_and_block_comments_back(text, 0, prev)
    if prev < 0:
        return True
    ch = text[prev]
    if ch == "/":
        return not prev_was_regex
    if ch in ("+", "-"):
        k = prev
        while k >= 0 and text[k] == ch:
            k -= 1
        return ((prev - k) % 2) == 1
    if ch in "=(,[!?:;{}&|^~+-%*/<>":
        return True
    if ch == ")":
        if after_cond_paren is not None:
            return after_cond_paren
        depth = 1
        scan = prev - 1
        while scan >= 0 and depth > 0:
            sc = text[scan]
            if sc == ")":
                depth += 1
            elif sc == "(":
                depth -= 1
            scan -= 1
        if depth == 0:
            return _is_preceded_by_cond_kw(text, scan + 1)
        return False
    if _is_js_ident_char(ch):
        end = prev + 1
        start = prev
        while start >= 0 and _is_js_ident_char(text[start]):
            start -= 1
        if text[start + 1 : end] not in _JS_REGEX_PREFIX_KEYWORDS:
            return False
        p = start
        if p >= 0 and (text[p] == "/" or text[p].isspace()):
            p = _skip_ws_and_block_comments_back(text, 0, p)
        return not _is_member_access_dot(text, 0, p)
    return False


def _skip_js_regex(text: str, pos: int) -> int:
    length = len(text)
    pos += 1
    in_class = False
    while pos < length:
        ch = text[pos]
        if ch == "\\":
            pos += 2
            continue
        if ch == "\n" or ch == "\r":
            return pos
        if ch == "[":
            in_class = True
        elif ch == "]":
            in_class = False
        elif ch == "/" and not in_class:
            pos += 1
            while pos < length and text[pos].isalpha():
                pos += 1
            return pos
        pos += 1
    return length


def _find_plugins_array_start(text: str) -> int | None:
    pos = 0
    length = len(text)
    target = "$plugins"
    target_len = len(target)
    cond_paren_stack: list[bool] = []
    last_closed_cond_paren_end = -1
    eff_prev_idx = -1
    last_regex_end_idx = -1
    dead_bt_starts: set[int] = set()

    while pos < length:
        pos = _skip_js_ws_and_comments(text, pos)
        if pos >= length:
            return None

        ch = text[pos]
        if ch in ("'", '"', "`"):
            end_pos = _skip_js_string(text, pos, dead_bt_starts=dead_bt_starts)
            eff_prev_idx = end_pos - 1
            pos = end_pos
            continue

        if ch == "/" and _can_start_js_regex(
            text,
            pos,
            after_cond_paren=(eff_prev_idx >= 0 and eff_prev_idx == last_closed_cond_paren_end),
            eff_prev_idx=eff_prev_idx,
            prev_was_regex=(eff_prev_idx >= 0 and eff_prev_idx == last_regex_end_idx),
        ):
            end_pos = _skip_js_regex(text, pos)
            eff_prev_idx = end_pos - 1
            last_regex_end_idx = end_pos - 1
            pos = end_pos
            continue

        if text.startswith(target, pos):
            left_ok = pos == 0 or not _is_js_ident_char(text[pos - 1])
            right_idx = pos + target_len
            right_ok = right_idx == length or not _is_js_ident_char(text[right_idx])
            if left_ok and right_ok:
                eq_pos = _skip_js_ws_and_comments(text, right_idx)
                if eq_pos < length and text[eq_pos] == "=" and not text.startswith("==", eq_pos):
                    arr_pos = _skip_js_ws_and_comments(text, eq_pos + 1)
                    if arr_pos < length and text[arr_pos] == "[":
                        return arr_pos
                    return None

        if ch == "(":
            cond_paren_stack.append(_is_preceded_by_cond_kw(text, pos, eff_prev_idx))
        elif ch == ")" and cond_paren_stack and cond_paren_stack.pop():
            last_closed_cond_paren_end = pos
        eff_prev_idx = pos
        pos += 1

    return None


def _extract_visumz_custom_text_macros(params: dict[str, Any]) -> tuple[str, ...]:
    """Extract short tag macro names from VisuMZ_1_MessageCore TextMacros:arraystruct."""
    raw = params.get("TextMacros:arraystruct")
    if raw is None:
        raw = params.get("TextMacros")
    entries: Any = None
    if isinstance(raw, list):
        entries = raw
    elif isinstance(raw, str) and raw.strip():
        stripped = raw.strip()
        try:
            _check_json_nesting_depth(stripped, path="plugins.js")
            entries = json.loads(stripped, parse_constant=_reject_non_standard_json_constant)
        except (
            json.JSONDecodeError,
            TypeError,
            ValueError,
            RecursionError,
            EncryptedOrCorruptDataError,
        ):
            return ()
    if not isinstance(entries, list):
        return ()

    macros: list[str] = []
    seen: set[str] = set()
    for item in entries:
        obj: Any = None
        if isinstance(item, dict):
            obj = item
        elif isinstance(item, str) and item.strip():
            try:
                _check_json_nesting_depth(item, path="plugins.js")
                obj = json.loads(item, parse_constant=_reject_non_standard_json_constant)
            except (
                json.JSONDecodeError,
                TypeError,
                ValueError,
                RecursionError,
                EncryptedOrCorruptDataError,
            ):
                continue
        if not isinstance(obj, dict):
            continue
        raw_match = obj.get("Match:str") if "Match:str" in obj else obj.get("Match")
        raw_text = obj.get("TextStr:str") if "TextStr:str" in obj else obj.get("TextStr")
        if not isinstance(raw_match, str) or not isinstance(raw_text, str):
            continue
        name = raw_match.strip()
        if not _CUSTOM_MACRO_NAME_RE.fullmatch(name):
            continue
        if not any(ch in raw_text for ch in ("\\", "<", ">")):
            continue
        lowered = name.lower()
        if lowered not in seen:
            seen.add(lowered)
            macros.append(lowered)
    return tuple(macros)


def parse_plugins_js(app_root: Path, *, allowed_base: Path | None = None) -> PluginFlags:
    """Parse active plugin flags (`status === true` only) from `js/plugins.js`."""
    base_dir = (allowed_base or app_root).resolve()
    js_dir = find_child_ci(app_root, "js", want_dir=True)
    if js_dir is None:
        return PluginFlags()
    if _is_reparse_or_symlink(js_dir) or js_dir.exists():
        resolved_js = _ensure_within_base(js_dir, base_dir, "js")
    else:
        return PluginFlags()
    plugins_path = find_child_ci(resolved_js, "plugins.js", want_dir=False)
    if plugins_path is None:
        return PluginFlags()
    if _is_reparse_or_symlink(plugins_path) or plugins_path.exists():
        _ensure_within_base(plugins_path, base_dir, "plugins.js")
    if not plugins_path.is_file():
        return PluginFlags()

    if plugins_path.stat().st_size > MAX_JSON_FILE_BYTES:
        raise EncryptedOrCorruptDataError(
            "plugins_js_too_large",
            f"Plugin config exceeds {MAX_JSON_FILE_BYTES} bytes limit: {plugins_path}",
        )

    try:
        text = plugins_path.read_bytes().decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError as exc:
        raise EncryptedOrCorruptDataError(
            "non_utf8_plugins_js",
            f"Plugin config is encrypted or not valid UTF-8: {plugins_path}",
        ) from exc

    array_start = _find_plugins_array_start(text)
    if array_start is None:
        raise EncryptedOrCorruptDataError(
            "invalid_plugins_js",
            f"Could not find `$plugins = [...]` assignment in {plugins_path}",
        )

    _check_json_nesting_depth(text[array_start:], path=plugins_path)

    try:
        decoder = json.JSONDecoder(parse_constant=_reject_non_standard_json_constant)
        entries, _ = decoder.raw_decode(text, array_start)
    except RecursionError as exc:
        raise EncryptedOrCorruptDataError(
            "json_too_deep",
            f"Plugin config nesting exceeds safe recursion depth in {plugins_path}",
        ) from exc
    except (json.JSONDecodeError, ValueError) as exc:
        msg = exc.msg if isinstance(exc, json.JSONDecodeError) else str(exc)
        raise EncryptedOrCorruptDataError(
            "invalid_plugins_js",
            f"Malformed JSON array in {plugins_path}: {msg}",
        ) from exc

    if not isinstance(entries, list):
        raise EncryptedOrCorruptDataError(
            "invalid_plugins_js",
            f"$plugins did not decode to a list in {plugins_path}",
        )

    bool_flags: dict[str, bool] = {}
    mog_plugins: list[str] = []
    seen_mog: set[str] = set()
    active_plugins: list[str] = []
    seen_active: set[str] = set()
    plugin_params: dict[str, dict[str, Any]] = {}
    custom_text_macros: list[str] = []

    for entry in entries:
        if not isinstance(entry, dict) or entry.get("status") is not True:
            continue
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            continue

        if name not in seen_active:
            seen_active.add(name)
            active_plugins.append(name)
        if name in _KNOWN_PLUGIN_FLAGS:
            bool_flags[_KNOWN_PLUGIN_FLAGS[name]] = True
        if name.startswith("MOG_") and name not in seen_mog:
            seen_mog.add(name)
            mog_plugins.append(name)

        params = entry.get("parameters")
        parsed_params = dict(params) if isinstance(params, dict) else {}
        plugin_params[name] = parsed_params
        if name == "VisuMZ_1_MessageCore":
            for macro in _extract_visumz_custom_text_macros(parsed_params):
                if macro not in custom_text_macros:
                    custom_text_macros.append(macro)

    return PluginFlags(
        **bool_flags,
        mog_plugins=tuple(mog_plugins),
        active_plugins=tuple(active_plugins),
        plugin_params=plugin_params,
        custom_text_macros=tuple(custom_text_macros),
    )


def parse_gamefont_css(app_root: Path) -> FontInfo:
    """Extract the GameFont filename and optional on-disk path from `fonts/gamefont.css`."""
    resolved_app_root = app_root.resolve()
    fonts_dir = find_child_ci(app_root, "fonts", want_dir=True)
    if fonts_dir is None:
        return FontInfo()
    resolved_fonts = fonts_dir.resolve()
    if not resolved_fonts.is_relative_to(resolved_app_root):
        return FontInfo()
    raw_css_path = find_child_ci(resolved_fonts, "gamefont.css", want_dir=False)
    if raw_css_path is None:
        return FontInfo()
    css_path = raw_css_path.resolve()
    if not css_path.is_relative_to(resolved_app_root) or not css_path.is_file():
        return FontInfo()

    if css_path.stat().st_size > MAX_CSS_FILE_BYTES:
        raise EncryptedOrCorruptDataError(
            "gamefont_css_too_large",
            f"Font CSS exceeds {MAX_CSS_FILE_BYTES} bytes limit: {css_path}",
        )

    try:
        raw_css = css_path.read_bytes().decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError as exc:
        raise EncryptedOrCorruptDataError(
            "non_utf8_gamefont_css",
            f"Font CSS is not valid UTF-8: {css_path}",
        ) from exc

    stripped_css = _CSS_COMMENT_RE.sub("", raw_css)
    blocks = _FONT_FACE_BLOCK_RE.findall(stripped_css)
    if not blocks:
        return FontInfo(css_path=css_path)

    selected_block = next(
        (block for block in blocks if _GAMEFONT_FAMILY_RE.search(block)),
        blocks[0],
    )
    url_match = _CSS_URL_RE.search(selected_block)
    if url_match is None:
        return FontInfo(css_path=css_path)

    clean_ref = url_match.group(1).split("?", 1)[0].split("#", 1)[0].strip()
    if not clean_ref or _URI_SCHEME_RE.match(clean_ref) or clean_ref.startswith(("/", "\\")):
        return FontInfo(css_path=css_path)

    candidate_path = (css_path.parent / clean_ref).resolve()
    if not candidate_path.is_relative_to(resolved_app_root):
        return FontInfo(css_path=css_path)

    font_filename = Path(clean_ref).name or None
    font_path = candidate_path if candidate_path.is_file() else None
    return FontInfo(
        css_path=css_path,
        font_filename=font_filename,
        font_path=font_path,
    )


def resolve_mz_font(app_root: Path, system_data: dict[str, Any]) -> FontInfo:
    """Resolve sanitized MZ `advanced.mainFontFilename` or fall back to `gamefont.css`."""
    advanced = system_data.get("advanced")
    raw_name = advanced.get("mainFontFilename") if isinstance(advanced, dict) else None
    if isinstance(raw_name, str) and raw_name.strip():
        cleaned = raw_name.strip()
        if (
            "\x00" not in cleaned
            and ".." not in cleaned
            and "/" not in cleaned
            and "\\" not in cleaned
            and ":" not in cleaned
        ):
            safe_name = Path(cleaned).name
            if safe_name == cleaned and safe_name not in (".", "..", ""):
                resolved_app_root = app_root.resolve()
                fonts_dir = find_child_ci(app_root, "fonts", want_dir=True)
                if fonts_dir is not None:
                    resolved_fonts_dir = fonts_dir.resolve()
                    if resolved_fonts_dir.is_relative_to(resolved_app_root):
                        found_font = find_child_ci(resolved_fonts_dir, safe_name, want_dir=False)
                        candidate = (found_font or (resolved_fonts_dir / safe_name)).resolve()
                        if candidate.is_relative_to(resolved_fonts_dir):
                            found_css = find_child_ci(
                                resolved_fonts_dir, "gamefont.css", want_dir=False
                            )
                            css_candidate = found_css.resolve() if found_css is not None else None
                            css_path = (
                                css_candidate
                                if css_candidate is not None
                                and css_candidate.is_file()
                                and css_candidate.is_relative_to(resolved_fonts_dir)
                                else None
                            )
                            return FontInfo(
                                css_path=css_path,
                                font_filename=safe_name,
                                font_path=candidate if candidate.is_file() else None,
                            )
    return parse_gamefont_css(app_root)


def _parse_opentype_base_size(raw: Any) -> int | dict[int, int] | None:
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw if raw > 0 else None
    if isinstance(raw, dict):
        out: dict[int, int] = {}
        for k, v in raw.items():
            try:
                ki, vi = int(k), int(v)
            except (TypeError, ValueError):
                continue
            if ki > 0 and vi > 0:
                out[ki] = vi
        return out or None
    if not isinstance(raw, str):
        return None
    stripped = raw.strip()
    if not stripped:
        return None
    if stripped.isdigit():
        val = int(stripped)
        return val if val > 0 else None
    if stripped.startswith("{") and stripped.endswith("}"):
        pairs = _OPENTYPE_SIZE_PAIR_RE.findall(stripped)
        out_map: dict[int, int] = {}
        for k_s, v_s in pairs:
            ki, vi = int(k_s), int(v_s)
            if ki > 0 and vi > 0:
                out_map[ki] = vi
        return out_map or None
    return None


def resolve_opentype_pixel_font(
    app_root: Path,
    plugins: PluginFlags,
    base_font: FontInfo,
) -> FontInfo:
    """Apply active OpenTypePixelFont fontList entry for rmmz-mainfont or GameFont."""
    ot_params = plugins.plugin_params.get("OpenTypePixelFont")
    if not isinstance(ot_params, dict):
        return base_font

    raw_list = ot_params.get("fontList")
    entries: Any = None
    if isinstance(raw_list, list):
        entries = raw_list
    elif isinstance(raw_list, str) and raw_list.strip():
        try:
            _check_json_nesting_depth(raw_list.strip(), path="plugins.js")
            entries = json.loads(
                raw_list.strip(), parse_constant=_reject_non_standard_json_constant
            )
        except (
            json.JSONDecodeError,
            TypeError,
            ValueError,
            RecursionError,
            EncryptedOrCorruptDataError,
        ):
            return base_font
    if not isinstance(entries, list):
        return base_font

    parsed_entries: list[dict[str, Any]] = []
    for item in entries:
        if isinstance(item, dict):
            parsed_entries.append(item)
        elif isinstance(item, str) and item.strip():
            try:
                _check_json_nesting_depth(item, path="plugins.js")
                obj = json.loads(item, parse_constant=_reject_non_standard_json_constant)
            except (
                json.JSONDecodeError,
                TypeError,
                ValueError,
                RecursionError,
                EncryptedOrCorruptDataError,
            ):
                continue
            if isinstance(obj, dict):
                parsed_entries.append(obj)

    chosen: dict[str, Any] | None = None
    for target_family in ("rmmz-mainfont", "gamefont"):
        for obj in parsed_entries:
            fam = obj.get("family")
            if isinstance(fam, str) and fam.strip().casefold() == target_family:
                chosen = obj
                break
        if chosen is not None:
            break
    if chosen is None:
        return base_font

    raw_file = chosen.get("file")
    resolved_app_root = app_root.resolve()
    fonts_dir_ci = find_child_ci(app_root, "fonts", want_dir=True)
    resolved_fonts_dir = (
        fonts_dir_ci.resolve() if fonts_dir_ci is not None else (app_root / "fonts").resolve()
    )
    new_filename = base_font.font_filename
    new_path = base_font.font_path
    if isinstance(raw_file, str) and raw_file.strip():
        cleaned = raw_file.strip()
        if (
            "\x00" not in cleaned
            and ".." not in cleaned
            and "/" not in cleaned
            and "\\" not in cleaned
            and ":" not in cleaned
        ):
            safe_name = Path(cleaned).name
            if (
                safe_name == cleaned
                and safe_name not in (".", "..", "")
                and resolved_fonts_dir.is_relative_to(resolved_app_root)
            ):
                found_ot = find_child_ci(resolved_fonts_dir, safe_name, want_dir=False)
                candidate = (found_ot or (resolved_fonts_dir / safe_name)).resolve()
                if candidate.is_relative_to(resolved_fonts_dir) and candidate.is_file():
                    new_filename = safe_name
                    new_path = candidate

    base_size = _parse_opentype_base_size(chosen.get("baseSize"))
    return FontInfo(
        css_path=base_font.css_path,
        font_filename=new_filename,
        font_path=new_path,
        base_size=base_size if base_size is not None else base_font.base_size,
    )


def _record_actor_entry(
    entry: dict[str, Any],
    name: str,
    actor_names_by_id: dict[int, str],
    face_candidates: dict[tuple[str, int], set[str]],
) -> None:
    actor_id = entry.get("id")
    if type(actor_id) is int and name:
        actor_names_by_id[actor_id] = name

    face_name = entry.get("faceName")
    face_index = entry.get("faceIndex")
    if isinstance(face_name, str) and face_name != "" and type(face_index) is int and name:
        face_candidates.setdefault((face_name, face_index), set()).add(name)


def load_database_terms(data_dir: Path) -> DatabaseTerms:
    """Load actor speaker maps and protected database names from existing MV tables."""
    resolved_data_dir = data_dir.resolve()
    actor_names_by_id: dict[int, str] = {}
    face_candidates: dict[tuple[str, int], set[str]] = {}
    terms_by_table: dict[str, tuple[str, ...]] = {}
    all_terms: set[str] = set()
    loaded_tables: list[str] = []

    for table in DATABASE_TABLES:
        table_path = find_child_ci(data_dir, f"{table}.json", want_dir=False)
        if table_path is None:
            continue
        if _is_reparse_or_symlink(table_path) or table_path.exists():
            _ensure_within_base(table_path, resolved_data_dir, table_path.name)
        if not table_path.is_file():
            continue

        rows = read_mv_json(table_path, allowed_base=resolved_data_dir)
        if not isinstance(rows, list):
            raise EncryptedOrCorruptDataError(
                "invalid_database_table",
                f"Expected JSON array in {table_path}",
            )

        loaded_tables.append(table)
        table_names: list[str] = []

        for entry in rows:
            if not isinstance(entry, dict):
                continue

            raw_name = entry.get("name")
            name = raw_name.strip() if isinstance(raw_name, str) else ""
            if (
                table == "Actors"
                and name
                and (
                    name == "未使用"
                    or re.search(r"_\d+$", name) is not None
                    or re.search(r"(?:まで使用|使用可能|未使用|テスト用|予備|ダミー)", name)
                    is not None
                    or (len(name) >= 8 and re.search(r"(?:できる|可能|禁止)$", name) is not None)
                )
            ):
                continue
            if name:
                table_names.append(name)
                for expanded in expand_conjunction_shield_terms(
                    name, allow_common=(table == "Actors")
                ):
                    all_terms.add(expanded)

            if table == "Actors":
                _record_actor_entry(entry, name, actor_names_by_id, face_candidates)

        terms_by_table[table] = tuple(table_names)

    actor_names_by_face: dict[tuple[str, int], str] = {}
    ambiguous_faces: list[tuple[str, int]] = []
    for face_key, names in face_candidates.items():
        if len(names) == 1:
            actor_names_by_face[face_key] = next(iter(names))
        else:
            ambiguous_faces.append(face_key)

    return DatabaseTerms(
        actor_names_by_id=actor_names_by_id,
        actor_names_by_face=actor_names_by_face,
        ambiguous_faces=tuple(sorted(ambiguous_faces)),
        terms_by_table=terms_by_table,
        protected_terms=frozenset(all_terms),
        loaded_tables=tuple(loaded_tables),
    )


def scan_img_assets(
    app_root: Path,
    *,
    engine: EngineType = "mv",
) -> tuple[bool, frozenset[str], frozenset[str], int]:
    """Scan img/ subdirectories with symlink guards and count encrypted image assets."""
    resolved_app_root = app_root.resolve()
    img_dir: Path | None = None
    if app_root.is_dir():
        candidates = sorted(
            (e for e in app_root.iterdir() if e.is_dir() and e.name.casefold() == "img"),
            key=lambda p: (p.name != "img", p.name),
        )
        if candidates:
            img_dir = candidates[0]
    if img_dir is None:
        return False, frozenset(), frozenset(), 0

    resolved_img_dir = img_dir.resolve()
    if not resolved_img_dir.is_relative_to(resolved_app_root):
        return False, frozenset(), frozenset(), 0

    encrypted_exts = frozenset(get_engine_spec(engine).encrypted_img_exts)
    encrypted_count = 0
    ui_stems: set[str] = set()
    picture_stems: set[str] = set()

    for entry in img_dir.iterdir():
        resolved_entry = entry.resolve()
        if not resolved_entry.is_relative_to(resolved_img_dir):
            continue
        if entry.is_file():
            if entry.suffix.casefold() in encrypted_exts:
                encrypted_count += 1
            continue
        if not entry.is_dir():
            continue

        dir_key = entry.name.casefold()
        target: set[str] | None = None
        if dir_key not in _IGNORED_IMG_DIRS:
            if dir_key in _TIER1_UI_DIRS:
                target = ui_stems
            elif dir_key in _TIER2_PICTURE_DIRS:
                target = picture_stems

        for asset_path in entry.rglob("*"):
            if not asset_path.is_file():
                continue
            if not asset_path.resolve().is_relative_to(resolved_img_dir):
                continue
            ext = asset_path.suffix.casefold()
            if ext in encrypted_exts:
                encrypted_count += 1
            if target is not None and ext in _IMG_EXTENSIONS:
                stem = unquote(asset_path.stem).strip().casefold()
                if stem:
                    target.add(stem)

    return True, frozenset(ui_stems), frozenset(picture_stems), encrypted_count


def scan_img_asset_stems(app_root: Path) -> tuple[bool, frozenset[str], frozenset[str]]:
    """Scan MV/MZ img/ subdirectories into Tier-1 UI stems and Tier-2 picture stems."""
    has_img, ui_stems, picture_stems, _ = scan_img_assets(app_root)
    return has_img, ui_stems, picture_stems


def is_asset_bound_command(
    command: str,
    ui_stems: frozenset[str],
    picture_stems: frozenset[str],
) -> bool:
    """Return True if a System command matches an exact asset stem or strict UI affix."""
    cmd = command.strip().casefold()
    if not cmd:
        return False
    if cmd in ui_stems or cmd in picture_stems:
        return True
    if not ui_stems:
        return False
    pattern = re.compile(
        rf"^(?:{_UI_PREFIX}[_\- ])?{re.escape(cmd)}(?:[_\- ]{_UI_SUFFIX})?$",
        re.IGNORECASE,
    )
    return any(pattern.match(stem) is not None for stem in ui_stems)


def _value_refs_img_menus(value: Any) -> bool:
    if isinstance(value, str):
        return "img/menus" in value.replace("\\", "/").casefold()
    if isinstance(value, dict):
        return any(_value_refs_img_menus(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(_value_refs_img_menus(item) for item in value)
    return False


def has_image_menu_plugin(plugins: PluginFlags) -> bool:
    """Return True when active plugins indicate image-based custom menus."""
    if any(name.casefold() in _IMAGE_MENU_MOG_PLUGINS_CF for name in plugins.mog_plugins):
        return True
    return _value_refs_img_menus(plugins.plugin_params)


def inspect_project(project_root: Path, *, source_lang: str | None = None) -> ProjectProfile:
    """Run preflight validation and build a read-only RPG Maker MV/MZ project profile."""
    engine, app_root, data_dir = resolve_project_layout(project_root)
    spec = get_engine_spec(engine)
    effective_root = project_root.resolve()
    if effective_root == data_dir and app_root != data_dir:
        effective_root = (
            app_root.parent
            if app_root.name.casefold() == "www" and app_root.parent != app_root
            else app_root
        )

    resolved_data_dir = data_dir.resolve()
    json_files = iter_json_files_ci(data_dir)
    for json_cand in json_files:
        if _is_reparse_or_symlink(json_cand) or json_cand.exists():
            _ensure_within_base(json_cand, resolved_data_dir, json_cand.name)

    sys_json_path = find_child_ci(data_dir, "System.json", want_dir=False) or (
        data_dir / "System.json"
    )
    system_data = read_mv_json(sys_json_path, allowed_base=resolved_data_dir)
    if not isinstance(system_data, dict):
        raise EncryptedOrCorruptDataError(
            "invalid_system_json",
            f"Expected JSON object in {sys_json_path}",
        )

    raw_title = system_data.get("gameTitle")
    raw_locale = system_data.get("locale")
    raw_currency = system_data.get("currencyUnit")
    has_img_dir, ui_stems, picture_stems, encrypted_asset_count = scan_img_assets(
        app_root,
        engine=engine,
    )

    plugins = parse_plugins_js(app_root, allowed_base=effective_root)

    system_font_size: int | None = None
    ui_area_width: int | None = None
    if engine == "mz":
        advanced = system_data.get("advanced")
        if isinstance(advanced, dict):
            raw_fs = advanced.get("fontSize")
            if type(raw_fs) is int and raw_fs > 0:
                system_font_size = raw_fs
            raw_ui = advanced.get("uiAreaWidth")
            if type(raw_ui) is int and raw_ui > 0:
                ui_area_width = raw_ui
        font_info = resolve_mz_font(app_root, system_data)
    else:
        font_info = parse_gamefont_css(app_root)

    font_info = resolve_opentype_pixel_font(app_root, plugins, font_info)
    from lokarpg.engines.rm_json.external_l10n import detect_hendrix_localization

    hendrix_params = plugins.plugin_params.get("Hendrix_Localization", {})
    raw_default_lang = hendrix_params.get("Default Language", "")
    default_lang_cf = (
        raw_default_lang.strip().casefold() if isinstance(raw_default_lang, str) else ""
    )
    jp_aliases = ("ja", "ja_jp", "ja-jp", "jp")
    cleaned_source_lang = source_lang.strip().casefold() if isinstance(source_lang, str) else ""
    if cleaned_source_lang and cleaned_source_lang != "auto":
        preferred_source_lang = source_lang.strip()  # type: ignore[union-attr]
    elif default_lang_cf in jp_aliases or (
        not default_lang_cf
        and isinstance(raw_locale, str)
        and raw_locale.casefold().startswith("ja")
    ):
        preferred_source_lang = "ja"
    else:
        preferred_source_lang = "en"

    ext_l10n = detect_hendrix_localization(
        effective_root,
        app_root,
        plugins,
        preferred_source_lang=preferred_source_lang,
    )

    return ProjectProfile(
        project_root=effective_root,
        app_root=app_root,
        data_dir=data_dir,
        game_title=raw_title if isinstance(raw_title, str) else "",
        locale=raw_locale if isinstance(raw_locale, str) and raw_locale != "" else None,
        currency_unit=(
            raw_currency if isinstance(raw_currency, str) and raw_currency != "" else None
        ),
        plugins=plugins,
        font=font_info,
        database=load_database_terms(data_dir),
        data_files=tuple(p.name for p in json_files if p.is_file()),
        asset_bound_ui_stems=ui_stems,
        asset_bound_picture_stems=picture_stems,
        has_img_dir=has_img_dir,
        engine=engine,
        engine_display_name=spec.display_name,
        encrypted_asset_count=encrypted_asset_count,
        system_font_size=system_font_size,
        ui_area_width=ui_area_width,
        external_localization=ext_l10n,
    )
