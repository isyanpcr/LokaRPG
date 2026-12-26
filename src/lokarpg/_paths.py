"""Centralized package resource paths for LokaRPG."""

from __future__ import annotations

import os
import re
import stat
import unicodedata
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent
DATA_DIR = PACKAGE_ROOT / "data"
EN_ID_DATA_DIR = DATA_DIR / "en_id"
JA_ID_DATA_DIR = DATA_DIR / "ja_id"
WEB_STATIC_DIR = PACKAGE_ROOT / "web" / "static"
WEB_TEMPLATES_DIR = PACKAGE_ROOT / "web" / "templates"

WORKSPACE_DIR_NAME = ".lokarpg"
LEGACY_WORKSPACE_DIR_NAME = ".rpgmv_id"
WORKSPACE_DIR_NAMES = (WORKSPACE_DIR_NAME, LEGACY_WORKSPACE_DIR_NAME)
WORKSPACE_DIR_NAMES_CF: frozenset[str] = frozenset(n.casefold() for n in WORKSPACE_DIR_NAMES)
DEFAULT_PATCH_ZIP_NAME = "lokarpg_patch_id.zip"
_PATCH_ZIP_SUFFIX = "_patch_id.zip"
_MAX_PATCH_STEM_LEN = 60
_ILLEGAL_STEM_RE = re.compile(r'[<>:"/\\|?*\s]+')
_GENERIC_TITLE_PLACEHOLDERS_CF: frozenset[str] = frozenset(
    {
        "",
        "rpg maker",
        "rpg maker mv",
        "rpg maker mz",
        "rpg maker mv/mz",
        "proyek rpg maker",
        "proyek rpg maker mv/mz",
        "untitled",
    }
)
WINDOWS_RESERVED_NAMES: frozenset[str] = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        "CONIN$",
        "CONOUT$",
        *(f"COM{i}" for i in range(10)),
        *(f"LPT{i}" for i in range(10)),
    }
)


def is_reparse_or_symlink(path: Path) -> bool:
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


def resolve_game_work_dir(project_root: Path, *, validate: bool = True) -> Path:
    """Resolve `.lokarpg`, falling back to existing legacy `.rpgmv_id` for resume safety."""
    root = project_root.resolve()
    new_dir = root / WORKSPACE_DIR_NAME
    legacy_dir = root / LEGACY_WORKSPACE_DIR_NAME
    # Check symlink/junction before exists() so broken links are still caught by validation.
    if is_reparse_or_symlink(new_dir) or new_dir.exists():
        work_dir = new_dir
    elif is_reparse_or_symlink(legacy_dir) or legacy_dir.exists():
        work_dir = legacy_dir
    else:
        work_dir = new_dir
    if validate:
        from lokarpg.web.security import assert_safe_workspace_path

        assert_safe_workspace_path(work_dir, root, label=work_dir.name)
    return work_dir


def infer_workspace_project_root(path: Path) -> Path | None:
    """Infer game project root from a path containing `.lokarpg` or legacy `.rpgmv_id`."""
    for idx, part in enumerate(path.parts):
        if part.casefold() in WORKSPACE_DIR_NAMES_CF:
            if idx > 0:
                return Path(*path.parts[:idx])
            resolved_parts = path.resolve().parts
            for r_idx, r_part in enumerate(resolved_parts):
                if r_part.casefold() in WORKSPACE_DIR_NAMES_CF and r_idx > 0:
                    return Path(*resolved_parts[:r_idx])
            return None
    return None


def _sanitize_patch_stem(raw: str | None) -> str:
    if not raw or not isinstance(raw, str):
        return ""
    cleaned = unicodedata.normalize("NFKC", raw)
    cleaned = "".join(ch for ch in cleaned if ord(ch) >= 0x20 and ord(ch) != 0x7F)
    cleaned = _ILLEGAL_STEM_RE.sub("_", cleaned)
    cleaned = re.sub(r"_+", "_", cleaned).strip(" ._")
    if not cleaned:
        return ""
    device_stem = cleaned.split(".", 1)[0].rstrip(" ").upper()
    if device_stem in WINDOWS_RESERVED_NAMES:
        return ""
    if len(cleaned) > _MAX_PATCH_STEM_LEN:
        cleaned = cleaned[:_MAX_PATCH_STEM_LEN].rstrip(" ._")
    return cleaned


def build_patch_zip_filename(
    game_title: str | None = None,
    project_root: Path | None = None,
) -> str:
    """Build a safe `<GameName>_patch_id.zip` filename from title, folder name, or fallback."""
    candidates: list[str] = []
    if isinstance(game_title, str):
        stripped = game_title.strip()
        if stripped.casefold() not in _GENERIC_TITLE_PLACEHOLDERS_CF:
            candidates.append(stripped)
    if project_root is not None:
        folder_name = project_root.name.strip()
        if folder_name and folder_name != "." and not folder_name.startswith("mv-id-scan-"):
            candidates.append(folder_name)
    for candidate in candidates:
        stem = _sanitize_patch_stem(candidate)
        if stem:
            return f"{stem}{_PATCH_ZIP_SUFFIX}"
    return DEFAULT_PATCH_ZIP_NAME


def get_data_dir(source_lang: str = "en") -> Path:
    """Return the package data directory for the given source language."""
    if source_lang == "ja":
        return JA_ID_DATA_DIR
    return EN_ID_DATA_DIR
