"""Deprecated compatibility shim for ``lokarpg``."""

from __future__ import annotations

import warnings
from typing import Any

import lokarpg
from lokarpg import __version__

warnings.warn("`rpgmv_id` is deprecated; use `lokarpg` instead", DeprecationWarning, stacklevel=2)

__all__ = ["__version__"]


def __getattr__(name: str) -> Any:
    warnings.warn(
        "`rpgmv_id` is deprecated; use `lokarpg` instead",
        DeprecationWarning,
        stacklevel=2,
    )
    try:
        return getattr(lokarpg, name)
    except AttributeError as exc:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from exc
