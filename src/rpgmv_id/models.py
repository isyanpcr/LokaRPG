"""Pydantic models and preflight exceptions for RPG Maker MV project inspection."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class ProjectInspectionError(Exception):
    """Base error raised when preflight checks or project inspection fail."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class NotMVProjectError(ProjectInspectionError):
    """Raised when the target directory is not a supported unpacked MV project."""


class EncryptedOrCorruptDataError(ProjectInspectionError):
    """Raised when core MV JSON data is missing, non-UTF-8, or malformed."""


class PluginFlags(BaseModel):
    """Active RPG Maker MV plugin flags and parameters from js/plugins.js."""

    model_config = ConfigDict(frozen=True)

    yep_core_engine: bool = False
    yep_message_core: bool = False
    galv_message_styles: bool = False
    galv_message_busts: bool = False
    mpp_choice_ex: bool = False
    hime_large_choices: bool = False
    mog_plugins: tuple[str, ...] = ()
    active_plugins: tuple[str, ...] = ()
    plugin_params: dict[str, dict[str, Any]] = Field(default_factory=dict)


class FontInfo(BaseModel):
    """Font metadata extracted from fonts/gamefont.css."""

    model_config = ConfigDict(frozen=True)

    css_path: Path | None = None
    font_filename: str | None = None
    font_path: Path | None = None


class DatabaseTerms(BaseModel):
    """Actor lookup tables and protected database names from data/*.json."""

    model_config = ConfigDict(frozen=True)

    actor_names_by_id: dict[int, str] = Field(default_factory=dict)
    actor_names_by_face: dict[tuple[str, int], str] = Field(default_factory=dict)
    ambiguous_faces: tuple[tuple[str, int], ...] = ()
    terms_by_table: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    protected_terms: frozenset[str] = Field(default_factory=frozenset)
    loaded_tables: tuple[str, ...] = ()


class ProjectProfile(BaseModel):
    """Complete read-only inspection profile for an RPG Maker MV project."""

    model_config = ConfigDict(frozen=True)

    project_root: Path
    app_root: Path
    data_dir: Path
    game_title: str
    locale: str | None = None
    currency_unit: str | None = None
    plugins: PluginFlags
    font: FontInfo
    database: DatabaseTerms
    data_files: tuple[str, ...] = ()
