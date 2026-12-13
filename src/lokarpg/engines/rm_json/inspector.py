"""Read-only RPG Maker MV project inspector and strict JSON I/O utilities."""

from __future__ import annotations

import json
import os
import re
import tempfile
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
from lokarpg.core.shield import is_common_english_term

ENIGMA_EXE_THRESHOLD_BYTES = 50 * 1024 * 1024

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
    "HIME_LargeChoices": "hime_large_choices",
}

_CSS_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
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
    }
)


def _reject_non_standard_json_constant(value: str) -> NoReturn:
    raise ValueError(f"Non-standard JSON constant {value!r} is not allowed")


def read_mv_json(path: Path) -> Any:
    """Read an MV JSON file with utf-8-sig decoding and strict error mapping."""
    if not path.is_file():
        raise EncryptedOrCorruptDataError(
            "missing_json_file",
            f"Required JSON file not found: {path}",
        )

    raw_bytes = path.read_bytes()
    try:
        text = raw_bytes.decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError as exc:
        raise EncryptedOrCorruptDataError(
            "non_utf8_json",
            f"JSON file is encrypted or not valid UTF-8: {path}",
        ) from exc

    try:
        return json.loads(text, parse_constant=_reject_non_standard_json_constant)
    except (json.JSONDecodeError, ValueError) as exc:
        msg = exc.msg if isinstance(exc, json.JSONDecodeError) else str(exc)
        raise EncryptedOrCorruptDataError(
            "invalid_json",
            f"Malformed JSON in {path}: {msg}",
        ) from exc


def write_mv_json(path: Path, data: Any) -> bytes:
    """Write MV JSON as single-line compact UTF-8 without BOM."""
    serialized = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    payload = serialized.encode("utf-8")
    if payload.startswith(b"\xef\xbb\xbf") or b"\n" in payload:
        raise ValueError(f"MV JSON serialization invariant violated for {path}")

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
        os.replace(tmp_path, path)
    except BaseException:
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


def resolve_mv_layout(project_root: Path) -> tuple[Path, Path]:
    """Resolve `(app_root, data_dir)` for MV projects and reject unsupported engines."""
    root = project_root.resolve()
    if not root.is_dir():
        raise NotMVProjectError(
            "invalid_project_root",
            f"Project path does not exist or is not a directory: {project_root}",
        )

    candidates: tuple[tuple[Path, Path], ...] = (
        (root / "www", root / "www" / "data"),
        (root, root / "data"),
        (
            root / "Contents" / "Resources" / "app.nw",
            root / "Contents" / "Resources" / "app.nw" / "data",
        ),
    )

    # Check MZ runtime marker before selecting data/ because MZ also places data/ at root.
    for app_root, _ in candidates:
        mz_core = app_root / "js" / "rmmz_core.js"
        if mz_core.is_file():
            raise NotMVProjectError(
                "mz_detected",
                f"RPG Maker MZ project is not supported (detected {mz_core}).",
            )

    for app_root, data_dir in candidates:
        if data_dir.is_dir():
            return app_root, data_dir

    if (root / "System.json").is_file():
        if root.name.casefold() == "data" and root.parent != root:
            parent = root.parent
            mz_core = parent / "js" / "rmmz_core.js"
            if mz_core.is_file():
                raise NotMVProjectError(
                    "mz_detected",
                    f"RPG Maker MZ project is not supported (detected {mz_core}).",
                )
            has_runtime_sibling = any(
                entry.name.casefold() in {"js", "img", "fonts", "index.html"}
                for entry in parent.iterdir()
            )
            if parent.name.casefold() == "www" or has_runtime_sibling:
                return parent, root
        return root, root

    for exe_path in sorted(root.glob("*.exe")):
        if exe_path.is_file() and exe_path.stat().st_size > ENIGMA_EXE_THRESHOLD_BYTES:
            raise NotMVProjectError(
                "enigma_bundle_detected",
                f"Enigma Virtual Box bundle detected without extracted data/: {exe_path.name}",
            )

    raise NotMVProjectError(
        "missing_data_dir",
        f"No RPG Maker MV data/ directory found under: {root}",
    )


def _is_js_ident_char(ch: str) -> bool:
    return ch.isalnum() or ch in ("_", "$")


def _skip_js_ws_and_comments(text: str, pos: int) -> int:
    length = len(text)
    while pos < length:
        if text[pos].isspace():
            pos += 1
        elif text.startswith("//", pos):
            newline = text.find("\n", pos + 2)
            pos = length if newline == -1 else newline + 1
        elif text.startswith("/*", pos):
            end = text.find("*/", pos + 2)
            pos = length if end == -1 else end + 2
        else:
            break
    return pos


def _skip_js_string(text: str, pos: int) -> int:
    quote = text[pos]
    pos += 1
    length = len(text)
    while pos < length:
        ch = text[pos]
        if ch == "\\":
            pos += 2
        elif ch == quote:
            return pos + 1
        else:
            pos += 1
    return length


def _find_plugins_array_start(text: str) -> int | None:
    pos = 0
    length = len(text)
    target = "$plugins"
    target_len = len(target)

    while pos < length:
        pos = _skip_js_ws_and_comments(text, pos)
        if pos >= length:
            return None

        if text[pos] in ("'", '"', "`"):
            pos = _skip_js_string(text, pos)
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

        pos += 1

    return None


def parse_plugins_js(app_root: Path) -> PluginFlags:
    """Parse active plugin flags (`status === true` only) from `js/plugins.js`."""
    plugins_path = app_root / "js" / "plugins.js"
    if not plugins_path.is_file():
        return PluginFlags()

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

    try:
        entries, _ = json.JSONDecoder().raw_decode(text, array_start)
    except json.JSONDecodeError as exc:
        raise EncryptedOrCorruptDataError(
            "invalid_plugins_js",
            f"Malformed JSON array in {plugins_path}: {exc.msg}",
        ) from exc

    if not isinstance(entries, list):
        raise EncryptedOrCorruptDataError(
            "invalid_plugins_js",
            f"$plugins did not decode to a list in {plugins_path}",
        )

    bool_flags: dict[str, bool] = {}
    mog_plugins: list[str] = []
    active_plugins: list[str] = []
    plugin_params: dict[str, dict[str, Any]] = {}

    for entry in entries:
        if not isinstance(entry, dict) or entry.get("status") is not True:
            continue
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            continue

        active_plugins.append(name)
        if name in _KNOWN_PLUGIN_FLAGS:
            bool_flags[_KNOWN_PLUGIN_FLAGS[name]] = True
        if name.startswith("MOG_"):
            mog_plugins.append(name)

        params = entry.get("parameters")
        plugin_params[name] = dict(params) if isinstance(params, dict) else {}

    return PluginFlags(
        **bool_flags,
        mog_plugins=tuple(mog_plugins),
        active_plugins=tuple(active_plugins),
        plugin_params=plugin_params,
    )


def parse_gamefont_css(app_root: Path) -> FontInfo:
    """Extract the GameFont filename and optional on-disk path from `fonts/gamefont.css`."""
    css_path = (app_root / "fonts" / "gamefont.css").resolve()
    if not css_path.is_file():
        return FontInfo()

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

    resolved_app_root = app_root.resolve()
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
    actor_names_by_id: dict[int, str] = {}
    face_candidates: dict[tuple[str, int], set[str]] = {}
    terms_by_table: dict[str, tuple[str, ...]] = {}
    all_terms: set[str] = set()
    loaded_tables: list[str] = []

    for table in DATABASE_TABLES:
        table_path = data_dir / f"{table}.json"
        if not table_path.is_file():
            continue

        rows = read_mv_json(table_path)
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
            if name:
                table_names.append(name)
                if table == "Actors" or not is_common_english_term(name):
                    all_terms.add(name)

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


def scan_img_asset_stems(app_root: Path) -> tuple[bool, frozenset[str], frozenset[str]]:
    """Scan MV img/ subdirectories into Tier-1 UI stems and Tier-2 picture stems."""
    img_dir: Path | None = None
    if app_root.is_dir():
        candidates = sorted(
            (e for e in app_root.iterdir() if e.is_dir() and e.name.casefold() == "img"),
            key=lambda p: (p.name != "img", p.name),
        )
        if candidates:
            img_dir = candidates[0]
    if img_dir is None:
        return False, frozenset(), frozenset()

    ui_stems: set[str] = set()
    picture_stems: set[str] = set()
    for subdir in img_dir.iterdir():
        if not subdir.is_dir():
            continue
        dir_key = subdir.name.casefold()
        if dir_key in _IGNORED_IMG_DIRS:
            continue
        if dir_key in _TIER1_UI_DIRS:
            target = ui_stems
        elif dir_key in _TIER2_PICTURE_DIRS:
            target = picture_stems
        else:
            continue

        for asset_path in subdir.rglob("*"):
            if not asset_path.is_file():
                continue
            if asset_path.suffix.casefold() not in _IMG_EXTENSIONS:
                continue
            stem = unquote(asset_path.stem).strip().casefold()
            if stem:
                target.add(stem)

    return True, frozenset(ui_stems), frozenset(picture_stems)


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


def inspect_project(project_root: Path) -> ProjectProfile:
    """Run preflight validation and build a read-only RPG Maker MV project profile."""
    app_root, data_dir = resolve_mv_layout(project_root)
    effective_root = project_root.resolve()
    if effective_root == data_dir and app_root != data_dir:
        effective_root = (
            app_root.parent
            if app_root.name.casefold() == "www" and app_root.parent != app_root
            else app_root
        )

    system_data = read_mv_json(data_dir / "System.json")
    if not isinstance(system_data, dict):
        raise EncryptedOrCorruptDataError(
            "invalid_system_json",
            f"Expected JSON object in {data_dir / 'System.json'}",
        )

    raw_title = system_data.get("gameTitle")
    raw_locale = system_data.get("locale")
    raw_currency = system_data.get("currencyUnit")
    has_img_dir, ui_stems, picture_stems = scan_img_asset_stems(app_root)

    return ProjectProfile(
        project_root=effective_root,
        app_root=app_root,
        data_dir=data_dir,
        game_title=raw_title if isinstance(raw_title, str) else "",
        locale=raw_locale if isinstance(raw_locale, str) and raw_locale != "" else None,
        currency_unit=(
            raw_currency if isinstance(raw_currency, str) and raw_currency != "" else None
        ),
        plugins=parse_plugins_js(app_root),
        font=parse_gamefont_css(app_root),
        database=load_database_terms(data_dir),
        data_files=tuple(sorted(p.name for p in data_dir.glob("*.json") if p.is_file())),
        asset_bound_ui_stems=ui_stems,
        asset_bound_picture_stems=picture_stems,
        has_img_dir=has_img_dir,
    )
