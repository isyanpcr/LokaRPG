"""Wave 1 v0.4.5 tests: release workflow trigger, LF-normalized hashes, dist asset script."""

from __future__ import annotations

import importlib.util
import io
import tarfile
import zipfile
from pathlib import Path

import pytest
import yaml

from lokarpg.core.cache import compute_free_rules_fingerprint
from lokarpg.l10n.en_id.postedit import PostEditor

ROOT = Path(__file__).resolve().parent.parent
VERIFY_SCRIPT = ROOT / "scripts" / "verify_dist_assets.py"


def _load_verify_script():
    spec = importlib.util.spec_from_file_location("verify_dist_assets", VERIFY_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_postedit_and_cache_hashes_are_line_ending_independent(tmp_path: Path) -> None:
    rules_lf = b"default_register: santai\nregisters:\n  santai: []\n"
    fw_lf = b"replacements:\n  - pattern: gawai\n    replacement: HP\n"
    phrases_lf = b'{\n  "yes": "ya"\n}\n'

    variants = {
        "lf": (rules_lf, fw_lf, phrases_lf),
        "crlf": (
            rules_lf.replace(b"\n", b"\r\n"),
            fw_lf.replace(b"\n", b"\r\n"),
            phrases_lf.replace(b"\n", b"\r\n"),
        ),
        "cr": (
            rules_lf.replace(b"\n", b"\r"),
            fw_lf.replace(b"\n", b"\r"),
            phrases_lf.replace(b"\n", b"\r"),
        ),
    }

    postedit_hashes: dict[str, tuple[str, str]] = {}
    cache_fingerprints: dict[str, str] = {}
    for name, (r_bytes, f_bytes, p_bytes) in variants.items():
        d = tmp_path / name
        d.mkdir()
        r_path = d / "postedit_rules_id.yaml"
        f_path = d / "forbidden_words_id.yaml"
        p_path = d / "short_phrases_id.json"
        r_path.write_bytes(r_bytes)
        f_path.write_bytes(f_bytes)
        p_path.write_bytes(p_bytes)

        editor = PostEditor(rules_path=r_path, forbidden_words_path=f_path)
        postedit_hashes[name] = (editor.rules_hash, editor.forbidden_words_hash)
        cache_fingerprints[name] = compute_free_rules_fingerprint(
            rules_path=r_path,
            phrases_path=p_path,
            forbidden_words_path=f_path,
        )

    assert postedit_hashes["crlf"] == postedit_hashes["lf"]
    assert postedit_hashes["cr"] == postedit_hashes["lf"]
    assert cache_fingerprints["crlf"] == cache_fingerprints["lf"]
    assert cache_fingerprints["cr"] == cache_fingerprints["lf"]

    # ShortPhraseDict.phrases_hash and FreeGoogleTranslator.prompt_ver are also EOL-independent.
    from lokarpg.translators.free_google import FreeGoogleTranslator, ShortPhraseDict

    phrase_hashes: dict[str, str] = {}
    prompt_vers: dict[str, str] = {}
    for name in variants:
        d = tmp_path / name
        r_path = d / "postedit_rules_id.yaml"
        f_path = d / "forbidden_words_id.yaml"
        p_path = d / "short_phrases_id.json"
        sp = ShortPhraseDict(p_path)
        phrase_hashes[name] = sp.phrases_hash
        tr = FreeGoogleTranslator(
            post_editor=PostEditor(rules_path=r_path, forbidden_words_path=f_path),
            short_phrases_path=p_path,
        )
        prompt_vers[name] = tr.prompt_ver
    assert phrase_hashes["crlf"] == phrase_hashes["lf"]
    assert phrase_hashes["cr"] == phrase_hashes["lf"]
    assert prompt_vers["crlf"] == prompt_vers["lf"]
    assert prompt_vers["cr"] == prompt_vers["lf"]


def test_publish_workflow_uses_tag_name_input_not_workflow_call_event() -> None:
    pub_text = (ROOT / ".github" / "workflows" / "publish.yml").read_text(encoding="utf-8")
    assert "github.event_name == 'workflow_call'" not in pub_text
    assert 'event_name == "workflow_call"' not in pub_text

    pub = yaml.safe_load(pub_text)
    checkout_ref = pub["jobs"]["build"]["steps"][0]["with"]["ref"]
    assert "inputs.tag_name != ''" in checkout_ref

    verify_if = pub["jobs"]["build"]["steps"][2]["if"]
    assert "inputs.tag_name != ''" in verify_if
    assert "github.event_name == 'release'" in verify_if
    assert "startsWith(github.ref, 'refs/tags/')" in verify_if

    pypi_if = pub["jobs"]["pypi-publish"]["if"]
    assert (
        "(inputs.tag_name != '' && startsWith(inputs.tag_name, 'v') "
        "&& !contains(inputs.tag_name, '-'))"
    ) in pypi_if
    assert "github.event_name == 'release' && !github.event.release.prerelease" in pypi_if
    assert "github.event_name == 'workflow_dispatch'" in pypi_if

    rp = yaml.safe_load(
        (ROOT / ".github" / "workflows" / "release-please.yml").read_text(encoding="utf-8")
    )
    assert (
        rp["jobs"]["publish"]["with"]["tag_name"] == "${{ needs.release-please.outputs.tag_name }}"
    )

    autofix_text = (ROOT / ".github" / "workflows" / "autofix.yml").read_text(encoding="utf-8")
    assert "pip install ruff==0.17.1" in autofix_text


def _build_fake_dist(dist_dir: Path, assets: tuple[str, ...]) -> None:
    dist_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dist_dir / "lokarpg-0.4.5-py3-none-any.whl", "w") as zf:
        for asset in assets:
            zf.writestr(asset, b"ok")
    with tarfile.open(dist_dir / "lokarpg-0.4.5.tar.gz", "w:gz") as tf:
        for asset in assets:
            data = b"ok"
            info = tarfile.TarInfo(name=f"lokarpg-0.4.5/src/{asset}")
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))


def test_verify_dist_assets_accepts_complete_and_rejects_missing(tmp_path: Path) -> None:
    mod = _load_verify_script()
    assert len(mod.REQUIRED_ASSETS) == 20

    good_dir = tmp_path / "good"
    _build_fake_dist(good_dir, mod.REQUIRED_ASSETS)
    assert mod.main([str(good_dir)]) == 0

    bad_dir = tmp_path / "bad"
    _build_fake_dist(bad_dir, mod.REQUIRED_ASSETS[:-1])
    with pytest.raises(SystemExit, match="Wheel is missing required package data"):
        mod.verify_dist_dir(bad_dir)
