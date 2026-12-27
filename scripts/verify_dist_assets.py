"""Verify wheel, sdist, and installed package contain all required LokaRPG assets."""

from __future__ import annotations

import argparse
import glob
import importlib.resources
import pathlib
import sys
import tarfile
import zipfile
from importlib.resources.abc import Traversable

REQUIRED_ASSETS: tuple[str, ...] = (
    "lokarpg/data/en_id/forbidden_words_id.yaml",
    "lokarpg/data/en_id/postedit_rules_id.yaml",
    "lokarpg/data/en_id/short_phrases_id.json",
    "lokarpg/data/en_id/system_messages_id.json",
    "lokarpg/data/ja_id/short_phrases_id.json",
    "lokarpg/data/ja_id/system_messages_id.json",
    "lokarpg/data/plugins/LokaRPG_QAReporter.js",
    "lokarpg/web/static/app.js",
    "lokarpg/web/static/editor.js",
    "lokarpg/web/static/styles.css",
    "lokarpg/web/static/vendor/tanstack-virtual-core.js",
    "lokarpg/web/static/fonts/OFL.txt",
    "lokarpg/web/static/fonts/fraunces-latin-opsz-normal.woff2",
    "lokarpg/web/static/fonts/ibm-plex-mono-latin-400-normal.woff2",
    "lokarpg/web/static/fonts/ibm-plex-mono-latin-500-normal.woff2",
    "lokarpg/web/static/fonts/plus-jakarta-sans-latin-wght-normal.woff2",
    "lokarpg/web/static/img/apple-touch-icon.png",
    "lokarpg/web/static/img/favicon-32x32.png",
    "lokarpg/web/static/img/favicon.ico",
    "lokarpg/web/static/img/lokarpg_horizontal_dark.png",
    "lokarpg/web/static/img/lokarpg_horizontal_light.png",
    "lokarpg/web/templates/index.html",
)


def verify_wheel_assets(wheel_path: str | pathlib.Path) -> list[str]:
    """Return sorted missing asset paths from a wheel archive."""
    with zipfile.ZipFile(wheel_path) as zf:
        names = set(zf.namelist())
    return sorted(set(REQUIRED_ASSETS) - names)


def verify_sdist_assets(sdist_path: str | pathlib.Path) -> list[str]:
    """Return sorted missing asset paths from a source distribution tarball."""
    with tarfile.open(sdist_path, "r:gz") as tf:
        sdist_names = tf.getnames()
    return sorted(
        rel for rel in REQUIRED_ASSETS if not any(n.endswith(f"src/{rel}") for n in sdist_names)
    )


def verify_dist_dir(dist_dir: str | pathlib.Path) -> None:
    """Validate that dist_dir holds exactly one wheel and one sdist with all required assets."""
    dist = pathlib.Path(dist_dir)
    wheels = sorted(glob.glob(str(dist / "*.whl")))
    if len(wheels) != 1:
        raise SystemExit(f"Expected exactly 1 wheel, found: {wheels}")
    sdists = sorted(glob.glob(str(dist / "*.tar.gz")))
    if len(sdists) != 1:
        raise SystemExit(f"Expected exactly 1 sdist (.tar.gz), found: {sdists}")

    with zipfile.ZipFile(wheels[0]) as zf:
        wheel_names = set(zf.namelist())
    wheel_missing = sorted(set(REQUIRED_ASSETS) - wheel_names)
    if wheel_missing:
        raise SystemExit(f"Wheel is missing required package data: {wheel_missing}")
    if not any(n.startswith("lokarpg/web/static/fonts/") for n in wheel_names):
        raise SystemExit("Wheel is missing web/static/fonts/ assets")
    if not any(n.startswith("lokarpg/web/static/img/") for n in wheel_names):
        raise SystemExit("Wheel is missing web/static/img/ assets")
    print(f"Verified {len(REQUIRED_ASSETS)} required assets inside {wheels[0]}")

    sdist_missing = verify_sdist_assets(sdists[0])
    if sdist_missing:
        raise SystemExit(f"Sdist is missing required package data: {sdist_missing}")
    print(f"Verified {len(REQUIRED_ASSETS)} required assets inside {sdists[0]}")


def find_missing_installed_assets(
    package_root: str | pathlib.Path | Traversable | None = None,
) -> list[str]:
    """Return sorted missing asset paths from an installed lokarpg package."""
    root: pathlib.Path | Traversable
    if package_root is None:
        root = importlib.resources.files("lokarpg")
    elif isinstance(package_root, (str, pathlib.Path)):
        root = pathlib.Path(package_root)
    else:
        root = package_root

    missing: list[str] = []
    for asset in REQUIRED_ASSETS:
        rel = asset.removeprefix("lokarpg/")
        node = root
        for part in rel.split("/"):
            node = node.joinpath(part)
        if not node.is_file():
            missing.append(asset)
    return sorted(missing)


def verify_installed_assets(
    package_root: str | pathlib.Path | Traversable | None = None,
) -> None:
    """Validate that an installed lokarpg package contains all required assets."""
    missing = find_missing_installed_assets(package_root)
    if missing:
        raise SystemExit(f"Installed package is missing required package data: {missing}")
    print(f"Verified {len(REQUIRED_ASSETS)} required installed assets")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "dist_dir",
        nargs="?",
        default="dist",
        help="Directory containing built .whl and .tar.gz artifacts (default: dist)",
    )
    parser.add_argument(
        "--installed",
        action="store_true",
        help="Verify required assets inside the installed lokarpg package",
    )
    args = parser.parse_args(argv)
    if args.installed:
        verify_installed_assets()
    else:
        verify_dist_dir(args.dist_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())
