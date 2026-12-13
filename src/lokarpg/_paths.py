"""Centralized package resource paths for LokaRPG."""

from __future__ import annotations

from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent
DATA_DIR = PACKAGE_ROOT / "data"
EN_ID_DATA_DIR = DATA_DIR / "en_id"
WEB_STATIC_DIR = PACKAGE_ROOT / "web" / "static"
WEB_TEMPLATES_DIR = PACKAGE_ROOT / "web" / "templates"
