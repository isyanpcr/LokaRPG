"""Wave 1 v0.4.5 tests: LF-normalized hashes for postedit rules and cache fingerprints."""

from __future__ import annotations

from pathlib import Path

from lokarpg.core.cache import compute_free_rules_fingerprint
from lokarpg.l10n.en_id.postedit import PostEditor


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
