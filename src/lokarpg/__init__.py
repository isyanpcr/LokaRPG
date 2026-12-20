"""RPG Maker MV & MZ EN/JP -> ID Auto-Translator."""

import tomllib
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path


def _resolve_version() -> str:
    if Path(__file__).resolve().parents[1].name == "src":
        pyproject = Path(__file__).resolve().parents[2] / "pyproject.toml"
        if pyproject.is_file():
            try:
                data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
                ver = data.get("project", {}).get("version")
                if isinstance(ver, str) and ver.strip():
                    return ver.strip()
            except (OSError, ValueError):
                pass
    try:
        return version("lokarpg")
    except PackageNotFoundError:
        return "0.0.0"


__version__ = _resolve_version()
