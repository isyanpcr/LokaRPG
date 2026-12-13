"""Structural sanity tests for the refactored ``lokarpg`` package and shim."""

from __future__ import annotations

import sys

import pytest

import lokarpg
import lokarpg._paths as lokarpg_paths
import lokarpg.cli as lokarpg_cli
from lokarpg.web.security import KEYRING_SERVICE_NAME


def test_package_paths_exist() -> None:
    """Verify all bundled data and Web UI asset directories and files exist."""
    assert lokarpg_paths.PACKAGE_ROOT.is_dir()
    assert lokarpg_paths.DATA_DIR.is_dir()
    assert lokarpg_paths.EN_ID_DATA_DIR.is_dir()
    assert lokarpg_paths.WEB_STATIC_DIR.is_dir()
    assert lokarpg_paths.WEB_TEMPLATES_DIR.is_dir()

    for fname in (
        "forbidden_words_id.yaml",
        "postedit_rules_id.yaml",
        "short_phrases_id.json",
        "system_messages_id.json",
    ):
        assert (lokarpg_paths.EN_ID_DATA_DIR / fname).is_file()

    assert (lokarpg_paths.WEB_STATIC_DIR / "app.js").is_file()
    assert (lokarpg_paths.WEB_STATIC_DIR / "styles.css").is_file()
    assert (lokarpg_paths.WEB_TEMPLATES_DIR / "index.html").is_file()


def test_rpgmv_id_shim_deprecation_and_forwarding(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify legacy ``rpgmv_id`` shim warns on import/attribute access and preserves version."""
    monkeypatch.delitem(sys.modules, "rpgmv_id", raising=False)
    monkeypatch.delitem(sys.modules, "rpgmv_id.cli", raising=False)

    with pytest.warns(DeprecationWarning, match="lokarpg"):
        import rpgmv_id

    assert rpgmv_id.__version__ == lokarpg.__version__

    with pytest.warns(DeprecationWarning, match="lokarpg"):
        assert rpgmv_id._paths is lokarpg_paths

    with pytest.warns(DeprecationWarning, match="lokarpg"), pytest.raises(AttributeError):
        _ = rpgmv_id._nonexistent_attr_for_test

    with pytest.warns(DeprecationWarning, match="lokarpg"):
        from rpgmv_id.cli import main as shim_main

    assert shim_main is lokarpg_cli.main


def test_keyring_service_name_preserved() -> None:
    """Verify OS Keyring service name remains unchanged for existing user credentials."""
    assert KEYRING_SERVICE_NAME == "rpgmv-id-translator"
