from __future__ import annotations

import asyncio
import dataclasses
import json
import subprocess
import sys
import zipfile
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from lokarpg.core.builder import build_patch_zip
from lokarpg.core.cache import TranslationCache, hash_source_text
from lokarpg.core.models import (
    CacheEntry,
    EscapeToken,
    GameStyleProfile,
    GlossaryTerm,
    TextUnit,
)
from lokarpg.core.qa import _QAContext, check_unit_qa
from lokarpg.core.shield import shield_text
from lokarpg.core.validator import validate_translation
from lokarpg.engines.rm_json import inspector, parser
from lokarpg.l10n.en_id.postedit import PostEditor
from lokarpg.web.security import KEYRING_SERVICE_NAME, CredentialStore
from lokarpg.web.server import create_app


def _make_sample_mv_project(root: Path, *, num_lines: int = 20) -> Path:
    data_dir = root / "www" / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    system = {
        "gameTitle": "Wave3Perf",
        "locale": "en_US",
        "currencyUnit": "G",
        "terms": {"basic": [], "commands": [], "params": [], "messages": {}},
        "switches": [None],
        "variables": [None],
    }
    (data_dir / "System.json").write_text(json.dumps(system), encoding="utf-8")
    (data_dir / "MapInfos.json").write_text(
        json.dumps([None, {"id": 1, "name": "Town"}]),
        encoding="utf-8",
    )
    ev: list[dict[str, object]] = []
    for i in range(num_lines):
        ev.append({"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]})
        ev.append({"code": 401, "indent": 0, "parameters": [f"Hello line {i}"]})
    ev.append({"code": 0, "indent": 0, "parameters": []})
    (data_dir / "Map001.json").write_text(
        json.dumps(
            {"displayName": "", "events": [None, {"id": 1, "name": "EV1", "pages": [{"list": ev}]}]}
        ),
        encoding="utf-8",
    )
    return root


# --- C2: EscapeToken dataclass & validate_translation EN#8 ---


def test_c2_escape_token_is_frozen_slotted_dataclass() -> None:
    assert dataclasses.is_dataclass(EscapeToken)
    assert hasattr(EscapeToken, "__slots__")
    t1 = EscapeToken(kind="ESCAPE_MV", raw=r"\V[1]", code_key="v")
    t2 = EscapeToken(kind="ESCAPE_MV", raw=r"\V[1]", code_key="v")
    assert t1 == t2
    assert hash(t1) == hash(t2)
    assert t1.kind == "ESCAPE_MV"
    assert t1.raw == r"\V[1]"
    assert t1.code_key == "v"
    with pytest.raises((dataclasses.FrozenInstanceError, AttributeError)):
        t1.raw = "x"  # type: ignore[misc]


def test_c2_validator_preserves_en8_after_single_tokenize() -> None:
    en_res = validate_translation(r"Shrug ツ \r[foo,bar] ok", "Angkat bahu ツ ok")
    assert not en_res.valid

    jp_res = validate_translation(r"\N<Hero>こんにちは\r[漢字,かんじ]", r"\N<Hero>Halo")
    assert jp_res.valid


def test_c2_validator_tokenizes_once_per_side() -> None:
    with patch(
        "lokarpg.core.validator.tokenize_mv_escapes",
        wraps=__import__(
            "lokarpg.core.shield", fromlist=["tokenize_mv_escapes"]
        ).tokenize_mv_escapes,
    ) as tok_spy:
        validate_translation(
            r"Hero \C[2]found\C[0] \V[1] gold!",
            r"Pahlawan \C[2]menemukan\C[0] \V[1] emas!",
        )
    assert tok_spy.call_count <= 2


# --- H15 + Minor Wave 2 #1 & #2 ---


def test_h15_shield_and_posteditor_semantics() -> None:
    src = r"Hero \C[2]found\C[0] \V[1] gold near Starwell!"
    for mode in ("free_html", "ai"):
        payload = shield_text(src, mode=mode, protected_terms=("Starwell",))
        assert payload.masked_text
        assert "Starwell" not in payload.masked_text or mode == "ai"

    ed1 = PostEditor(default_register="santai")
    ed2 = PostEditor(default_register="santai")
    assert ed1.postedit("Aku dapat memandu kamu.") == ed2.postedit("Aku dapat memandu kamu.")


def test_wave2_minor1_hp_mu_normalized_across_all_buckets_and_formal() -> None:
    for bucket in ("BATTLE_LOG", "UI_MENU", "SCROLL"):
        ed = PostEditor(default_register="santai")
        assert ed.postedit("HPmu pulih 50!", bucket=bucket) == "HP mu pulih 50!"
        assert ed.postedit("HPnya habis.", bucket=bucket) == "HP nya habis."
    ed_formal = PostEditor(default_register="formal")
    assert ed_formal.postedit("HPmu pulih 50!") == "HP mu pulih 50!"
    assert ed_formal.postedit("HPku penuh.") == "HP ku penuh."
    assert ed_formal.postedit("HP saya penuh.") == "HP saya penuh."


def test_wave2_minor2_qa_base_phrases_respects_source_lang_ja() -> None:
    profile = GameStyleProfile(
        genre_and_tone="Fantasy JP",
        glossary={"Fire": GlossaryTerm(target="Fire", mode="keep", category="Magic")},
    )
    ctx_ja = _QAContext((), profile, source_lang="ja")
    ctx_en = _QAContext((), profile, source_lang="en")
    assert "Fire" in ctx_ja._keep_terms
    assert "Fire" in ctx_ja._ordered_phrases
    assert "Fire" not in ctx_en._keep_terms
    assert "Fire" not in ctx_en._ordered_phrases


# --- H16: SQLite EXPLAIN QUERY PLAN, lookup_human_tm_batch, reduced JSON reads ---


def test_h16_sqlite_query_plans_avoid_full_scan_and_temp_btree(tmp_path: Path) -> None:
    with TranslationCache(tmp_path / "perf.sqlite") as cache:
        p_human = " ".join(
            r[3]
            for r in cache._conn.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM translations "
                "WHERE origin = 'human_edit' ORDER BY updated_at ASC, rowid ASC;"
            ).fetchall()
        )
        p_non = " ".join(
            r[3]
            for r in cache._conn.execute(
                "EXPLAIN QUERY PLAN SELECT source_hash, context_bucket, translated_text "
                "FROM translations WHERE origin != 'human_edit';"
            ).fetchall()
        )
        p_prog = " ".join(
            r[3]
            for r in cache._conn.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM job_unit_progress "
                "WHERE job_id = ? ORDER BY rowid ASC;",
                ("j1",),
            ).fetchall()
        )
    assert "SCAN translations" not in p_human, f"human_edits plan did full scan: {p_human}"
    assert "USE TEMP B-TREE" not in p_human, f"human_edits plan used temp B-tree: {p_human}"
    assert "USING COVERING INDEX" in p_non or "SCAN translations" not in p_non, (
        f"non_human plan did unindexed full table scan: {p_non}"
    )
    assert "USE TEMP B-TREE" not in p_prog, f"list_job_progress plan used temp B-tree: {p_prog}"


def test_h16_lookup_human_tm_batch_matches_single_lookup(tmp_path: Path) -> None:
    with TranslationCache(tmp_path / "tm.sqlite") as cache:
        h1 = hash_source_text("Hello")
        h2 = hash_source_text("Goodbye")
        h3 = hash_source_text("Missing")
        cache.upsert_translations(
            [
                CacheEntry(
                    cache_key="k1",
                    source_hash=h1,
                    context_bucket="DIALOGUE",
                    speaker_id="Hero",
                    mode="human",
                    provider="manual",
                    model_id="xlsx",
                    source_text="Hello",
                    translated_text="Halo",
                    origin="human_edit",
                ),
                CacheEntry(
                    cache_key="k2",
                    source_hash=h2,
                    context_bucket="UI_MENU",
                    speaker_id="NARRATOR",
                    mode="free",
                    provider="google",
                    model_id="gtx",
                    source_text="Goodbye",
                    translated_text="Sampai jumpa",
                    origin="draft_mt",
                ),
            ]
        )
        keys = [(h1, "DIALOGUE"), (h2, "UI_MENU"), (h3, "DIALOGUE")]
        batch = cache.lookup_human_tm_batch(keys)
        for key in keys:
            single = cache.lookup_human_tm(*key)
            if single is None:
                assert key not in batch or batch[key] is None
            else:
                assert batch[key] == single


def test_h16_extract_and_build_avoid_redundant_map_json_reads(tmp_path: Path) -> None:
    root = _make_sample_mv_project(tmp_path / "game")
    profile = inspector.inspect_project(root)

    real_read_mv = parser.read_mv_json
    map_reads: list[str] = []

    def spy_read_mv(path: Path) -> object:
        if path.name == "Map001.json":
            map_reads.append(str(path))
        return real_read_mv(path)

    with patch("lokarpg.engines.rm_json.parser.read_mv_json", side_effect=spy_read_mv):
        parsed = parser.extract_project(profile)
    assert len(map_reads) == 1, f"Map001.json read {len(map_reads)}x during extract_project"

    out_zip = tmp_path / "patch.zip"
    build_reads: list[str] = []

    def spy_builder_read(path: Path) -> object:
        if path.name == "Map001.json":
            build_reads.append(str(path))
        return real_read_mv(path)

    with patch("lokarpg.core.builder.read_mv_json", side_effect=spy_builder_read):
        build_patch_zip(
            parsed,
            {u.unit_id: f"Baris {i}" for i, u in enumerate(parsed.units)},
            out_zip,
            force_fallback_font=True,
        )
    assert len(build_reads) <= 1, f"Map001.json read {len(build_reads)}x during build_patch_zip"
    with zipfile.ZipFile(out_zip, "r") as zf:
        assert "www/data/Map001.json" in zf.namelist()


# --- M9 & M10: Lazy openpyxl, async /api/custom-rules/validate, keyring cache ---


def test_m10_import_web_server_does_not_load_openpyxl() -> None:
    out = subprocess.check_output(
        [
            sys.executable,
            "-c",
            "import sys, lokarpg.web.server; print('openpyxl' in sys.modules)",
        ],
        text=True,
        encoding="utf-8",
    ).strip()
    assert out == "False", "Importing lokarpg.web.server eagerly imported openpyxl"


def test_m9_custom_rules_validate_uses_to_thread() -> None:
    store = CredentialStore(keyring_backend=None, environ={})
    app = create_app(session_token="tok-w3", credential_store=store)
    called_in_thread = False

    async def _run() -> httpx.Response:
        nonlocal called_in_thread
        real_to_thread = asyncio.to_thread

        async def spy_to_thread(func, /, *args, **kwargs):
            nonlocal called_in_thread
            if getattr(func, "__name__", "") in (
                "parse_custom_glossary_text",
                "parse_custom_qa_rules_text",
            ):
                called_in_thread = True
            return await real_to_thread(func, *args, **kwargs)

        with patch("lokarpg.web.server.asyncio.to_thread", side_effect=spy_to_thread):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://127.0.0.1:18470",
                headers={"X-Local-Token": "tok-w3", "Origin": "http://127.0.0.1:18470"},
            ) as client:
                return await client.post(
                    "/api/custom-rules/validate",
                    json={"kind": "glossary", "content": "Hero:\n  mode: keep\n"},
                )

    resp = asyncio.run(_run())
    assert resp.status_code == 200
    assert resp.json()["valid"] is True
    assert called_in_thread


def test_m9_keyring_cache_invalidates_on_write_and_delete() -> None:
    class CountingKeyring:
        def __init__(self) -> None:
            self.data: dict[tuple[str, str], str] = {
                (KEYRING_SERVICE_NAME, "gemini"): "AIzaSyInitial1234567890"
            }
            self.reads = 0

        def get_password(self, service: str, username: str) -> str | None:
            self.reads += 1
            return self.data.get((service, username))

        def set_password(self, service: str, username: str, password: str) -> None:
            self.data[(service, username)] = password

        def delete_password(self, service: str, username: str) -> None:
            self.data.pop((service, username), None)

    kr = CountingKeyring()
    store = CredentialStore(keyring_backend=kr, environ={})
    k1 = store.get_key("gemini")
    k2 = store.get_key("gemini")
    assert k1 is not None and k2 is not None
    assert k1.get_secret_value() == "AIzaSyInitial1234567890"
    assert kr.reads == 1, f"Expected cached keyring read (1), got {kr.reads}"

    store.set_key("gemini", "AIzaSyUpdated9876543210", persist=True)
    k3 = store.get_key("gemini")
    assert k3 is not None and k3.get_secret_value() == "AIzaSyUpdated9876543210"

    store.delete_key("gemini")
    assert store.get_key("gemini") is None


def test_m10_qa_context_accepted_by_check_unit_qa() -> None:
    profile = GameStyleProfile(
        genre_and_tone="Fantasy",
        glossary={"Hero": GlossaryTerm(target="Hero", mode="keep", category="Actors")},
    )
    unit = TextUnit(
        unit_id="u1",
        file_name="Map001.json",
        location="events[1].pages[0].list[0]",
        json_path=("events", 1, "pages", 0, "list", 0, "parameters", 0),
        bucket="DIALOGUE",
        speaker="Hero",
        source_text="Hero attacks!",
    )
    ctx = _QAContext(("Hero",), profile, source_lang="en")
    issues = check_unit_qa(unit, "Hero menyerang!", style_profile=profile, _qa_context=ctx)
    assert isinstance(issues, list)
