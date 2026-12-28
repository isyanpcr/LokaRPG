from __future__ import annotations

import asyncio
import csv
import io
import json
import sys
import time
import zipfile
from pathlib import Path

import pytest

from lokarpg.core.builder import (
    _build_unit_manual_xlsx_key,
    apply_delta_patch,
    import_mtool_json,
)
from lokarpg.core.cache import (
    AsyncCacheWriter,
    TranslationCache,
    build_cache_key,
    hash_source_text,
)
from lokarpg.core.models import (
    CacheEntry,
    DatabaseTerms,
    DeltaPatchEntry,
    DeltaPatchFile,
    FontInfo,
    GameStyleProfile,
    GlossaryTerm,
    LogicScanReport,
    ParsedProject,
    PluginFlags,
    ProjectProfile,
    TextUnit,
    UnitProgressRecord,
)
from lokarpg.core.qa import _DIGIT_2_EXEMPT_TERMS, _sub_ascii_bounded, check_unit_qa
from lokarpg.core.shield import shield_text, tokenize_mv_escapes
from lokarpg.core.validator import validate_translation
from lokarpg.engines.rm_json.external_l10n import (
    _detect_csv_delimiter,
    extract_hendrix_csv,
)
from lokarpg.engines.rm_json.parser import _resolve_line_replacement
from lokarpg.l10n.en_id.postedit import (
    PostEditor,
    _normalize_cross_letter_stutters,
)


def _make_unit(
    uid: str,
    source_text: str,
    *,
    bucket: str = "DIALOGUE",
    speaker: str = "Hero",
    file_name: str = "Map001.json",
) -> TextUnit:
    return TextUnit(
        unit_id=uid,
        file_name=file_name,
        location="events[1].pages[0].list[0]",
        json_path=("events", 1, "pages", 0, "list", 0, "parameters", 0),
        bucket=bucket,  # type: ignore[arg-type]
        speaker=speaker,
        source_text=source_text,
    )


def _make_profile(
    project_root: Path,
    *,
    plugins: PluginFlags | None = None,
    external_localization: object = None,
) -> ProjectProfile:
    return ProjectProfile(
        project_root=project_root,
        app_root=project_root / "www",
        data_dir=project_root / "www" / "data",
        game_title="Wave2Test",
        plugins=plugins or PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(),
        external_localization=external_localization,  # type: ignore[arg-type]
    )


def _make_minimal_mv_game(root: Path, lines: list[str]) -> Path:
    data_dir = root / "www" / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    system = {
        "gameTitle": "DeltaBench",
        "locale": "en_US",
        "currencyUnit": "G",
        "terms": {
            "basic": [],
            "commands": [],
            "params": [],
            "messages": {},
        },
        "switches": [None],
        "variables": [None],
    }
    (data_dir / "System.json").write_text(json.dumps(system), encoding="utf-8")
    (data_dir / "MapInfos.json").write_text(
        json.dumps([None, {"id": 1, "name": "Town"}]),
        encoding="utf-8",
    )
    event_list: list[dict[str, object]] = []
    for line in lines:
        event_list.append({"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]})
        event_list.append({"code": 401, "indent": 0, "parameters": [line]})
    event_list.append({"code": 0, "indent": 0, "parameters": []})
    map1 = {
        "displayName": "",
        "events": [
            None,
            {
                "id": 1,
                "name": "EV001",
                "pages": [{"list": event_list}],
            },
        ],
    }
    (data_dir / "Map001.json").write_text(json.dumps(map1), encoding="utf-8")
    return root


# --- EN#1: _sub_ascii_bounded with U+0130 ---


def test_en1_sub_ascii_bounded_handles_turkish_dotted_i() -> None:
    text = "\u0130" * 5 + " ab"
    res = _sub_ascii_bounded(
        text,
        "ab",
        ignore_case=True,
        ascii_boundary_only=True,
    )
    assert res is None


def test_en1_check_unit_qa_with_turkish_dotted_i_no_crash() -> None:
    unit = _make_unit("u_en1", "Say ab")
    issues = check_unit_qa(
        unit,
        "\u0130" * 5 + " ab",
        protected_terms=("ab",),
        force_no_lingua=True,
    )
    assert isinstance(issues, list)


# --- EN#5: is_exempt_keep_category ---


@pytest.mark.parametrize(
    ("category", "expected"),
    [
        ("Actors", True),
        ("actors", True),
        (" Custom ", True),
        ("custom", True),
        ("Items", False),
        ("", False),
        (None, False),
    ],
)
def test_en5_is_exempt_keep_category(category: str | None, expected: bool) -> None:
    from lokarpg.core.models import is_exempt_keep_category

    assert is_exempt_keep_category(category) is expected


def test_en5_qa_keeps_common_word_for_custom_category() -> None:
    profile = GameStyleProfile(
        genre_and_tone="Fantasy",
        glossary={
            "Gold": GlossaryTerm(target="Gold", mode="keep", category="custom"),
            "Luna": GlossaryTerm(target="Luna", mode="keep", category="actors"),
        },
    )
    unit = _make_unit("u_en5", "Give Gold to Luna.")
    issues = check_unit_qa(
        unit,
        "Berikan Gold kepada Luna.",
        style_profile=profile,
        protected_terms=("Gold", "Luna"),
        force_no_lingua=True,
    )
    assert not any(iss.code == "qa_glossary_drift" for iss in issues)


# --- EN#6a/b/c + "HP mu" + Wave 1 #7 ---


def test_en6a_dapat_only_becomes_bisa_in_modal_context() -> None:
    santai = PostEditor(default_register="santai")
    netral = PostEditor(default_register="netral")
    assert santai.postedit("Aku dapat pedang!") == "Aku dapat pedang!"
    assert santai.postedit("Aku dapat berlian!") == "Aku dapat berlian!"
    assert santai.postedit("Dia dapat medali!") == "Dia dapat medali!"
    assert netral.postedit("Kamu dapat 100 G!") == "Kamu dapat 100 G!"
    assert "bisa memandu" in santai.postedit("aku dapat memandu").lower()


@pytest.mark.parametrize(
    "sample",
    [
        "B-Day party!",
        "S-Mode active",
        "T-pose now",
        "X-Mark here",
        "E-Bike shop",
        "M-Size shirt",
    ],
)
def test_en6b_stutter_rewriter_preserves_compounds(sample: str) -> None:
    assert _normalize_cross_letter_stutters(sample) == sample


def test_hp_mu_user_policy_spaced_clitic() -> None:
    editor = PostEditor(default_register="santai")
    res1 = editor.postedit("HP kamu tinggal sedikit.")
    res2 = editor.postedit("Cek HP-mu!")
    res3 = editor.postedit("Cek HP-Mu dan HP-Ku!")
    assert "HPmu" not in res1 and "HP-mu" not in res1
    assert "HP mu" in res1
    assert "HPmu" not in res2 and "HP-mu" not in res2
    assert "HP mu" in res2
    assert "HP mu" in res3 and "HP ku" in res3

    unit = _make_unit("u_hp_mu", "Your HP is low.")
    issues = check_unit_qa(
        unit,
        "HP mu tinggal sedikit.",
        protected_terms=("HP",),
        force_no_lingua=True,
    )
    assert not any("hp" in iss.code.lower() or "possessive" in iss.code.lower() for iss in issues)


def test_wave1_7_optional_replace_group_unmatched_no_crash() -> None:
    editor = PostEditor(
        extra_replacements=(
            {
                "pattern": r"a(b)?c",
                "replacement": "X",
                "regex": True,
                "replace_group": 1,
                "preserve_initial_case": True,
            },
        )
    )
    assert editor.postedit("ac") == "ac"
    assert editor.postedit("abc") == "axc"


# --- EN#7d: _DIGIT_2_EXEMPT_TERMS ---


@pytest.mark.parametrize("term", ["slot2", "vol2", "ver2", "lv2"])
def test_en7d_digit2_exempt_terms(term: str) -> None:
    assert term in _DIGIT_2_EXEMPT_TERMS


# --- EN#8: validator.py single katakana shrug ---


def test_en8_validator_shrug_kana_stays_english_and_catches_missing_escape() -> None:
    res = validate_translation(
        "Shrug ツ \\r[foo,bar] ok",
        "Angkat bahu ツ ok",
    )
    assert not res.valid

    # Escape tags holding ASCII names must not prevent JP auto-detection.
    jp_res = validate_translation(
        "\\N<Hero>こんにちは\\r[漢字,かんじ]",
        "\\N<Hero>Halo",
    )
    assert jp_res.valid


# --- EN#9: shield.py <br/> and \set[foo] / \str[bar] ---


@pytest.mark.parametrize("tag", ["<br/>", "<br />"])
def test_en9_shield_br_variants(tag: str) -> None:
    tokens = tokenize_mv_escapes(f"Hello{tag}World")
    assert any(tok.kind == "ESCAPE_YANFLY" and tok.raw == tag for tok in tokens)


@pytest.mark.parametrize("code", [r"\set[foo]", r"\str[bar]"])
def test_en9_shield_set_and_str_brackets_intact(code: str) -> None:
    shielded = shield_text(f"Value {code} done")
    assert code not in shielded.masked_text
    assert any(val == code for val in shielded.inline_map.values())


# --- M5: parser.py CRLF ---


def test_m5_resolve_line_replacement_strips_cr() -> None:
    assert _resolve_line_replacement("Halo\r\nDunia") == ["Halo", "Dunia"]


# --- H11: AsyncCacheWriter.close() drains queue on cancel ---


def test_h11_async_cache_writer_drains_on_cancel(tmp_path: Path) -> None:
    with TranslationCache(tmp_path / "cache.sqlite") as cache:
        entries = [
            CacheEntry(
                cache_key=f"k-{i}",
                source_hash=hash_source_text(f"src-{i}"),
                context_bucket="DIALOGUE",
                speaker_id="Hero",
                mode="free",
                provider="google",
                model_id="gtx",
                source_text=f"src-{i}",
                translated_text=f"dst-{i}",
                origin="draft_mt",
            )
            for i in range(5)
        ]

        async def _run() -> None:
            writer = AsyncCacheWriter(cache, max_batch_size=1)
            await writer.__aenter__()
            for entry in entries:
                writer._queue.put_nowait(("upsert_translations", [entry], False, None))
            close_task = asyncio.create_task(writer.close())
            close_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await close_task

        asyncio.run(_run())
        saved = cache.get_translations_batch([f"k-{i}" for i in range(5)])
        assert len(saved) == 5


def test_h11_async_cache_writer_drains_when_close_cancelled_after_start(tmp_path: Path) -> None:
    with TranslationCache(tmp_path / "cache_mid_close.sqlite") as cache:
        entries = [
            CacheEntry(
                cache_key=f"k-{i}",
                source_hash=hash_source_text(f"src-{i}"),
                context_bucket="DIALOGUE",
                speaker_id="Hero",
                mode="free",
                provider="google",
                model_id="gtx",
                source_text=f"src-{i}",
                translated_text=f"dst-{i}",
                origin="draft_mt",
            )
            for i in range(5)
        ]

        async def _run() -> None:
            writer = AsyncCacheWriter(cache, max_batch_size=1)
            await writer.__aenter__()
            for entry in entries:
                writer._queue.put_nowait(("upsert_translations", [entry], False, None))
            close_task = asyncio.create_task(writer.close())
            await asyncio.sleep(0)
            assert writer._closed is True
            close_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await close_task

        asyncio.run(_run())
        saved = cache.get_translations_batch([f"k-{i}" for i in range(5)])
        assert len(saved) == 5


def test_h11_async_cache_writer_preserves_unstarted_executor_batch_on_cancel(
    tmp_path: Path,
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    with TranslationCache(tmp_path / "cache_unstarted.sqlite") as cache:
        entries = [
            CacheEntry(
                cache_key=f"k-{i}",
                source_hash=hash_source_text(f"src-{i}"),
                context_bucket="DIALOGUE",
                speaker_id="Hero",
                mode="free",
                provider="google",
                model_id="gtx",
                source_text=f"src-{i}",
                translated_text=f"dst-{i}",
                origin="draft_mt",
            )
            for i in range(5)
        ]

        async def _run() -> float:
            executor = ThreadPoolExecutor(max_workers=1)
            asyncio.get_running_loop().set_default_executor(executor)
            # Occupy the lone worker briefly so the first queued batch stays pending in executor.
            executor.submit(time.sleep, 0.1)
            writer = AsyncCacheWriter(cache, max_batch_size=1)
            await writer.__aenter__()
            for entry in entries:
                writer._queue.put_nowait(("upsert_translations", [entry], False, None))
            t0 = time.monotonic()
            close_task = asyncio.create_task(writer.close())
            await asyncio.sleep(0)
            close_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await close_task
            return time.monotonic() - t0

        elapsed = asyncio.run(_run())
        saved = cache.get_translations_batch([f"k-{i}" for i in range(5)])
        missing = sorted({f"k-{i}" for i in range(5)} - set(saved))
        assert len(saved) == 5, f"Missing keys: {missing}"
        assert elapsed < 2.0, f"Writer close stalled for {elapsed:.2f}s"


# --- H12: apply_delta_patch BOM + O(1) speed, import_mtool_json rescue, external_l10n ---


def test_h12_apply_delta_patch_bom_and_fast_identical_units(tmp_path: Path) -> None:
    game_dir = _make_minimal_mv_game(tmp_path / "game", ["Yes"] * 4000)
    src_hash = hash_source_text("Yes")
    entries = [
        DeltaPatchEntry(
            file_name="Map001.json",
            unit_id=f"Map001.json::events[1].pages[0].list[{i * 2 + 1}].parameters[0]",
            location=f"events[1].pages[0].list[{i * 2 + 1}]",
            source_hash=src_hash,
            source_text="Yes",
            translation="Ya",
            origin="draft_mt",
        )
        for i in range(4000)
    ]
    delta = DeltaPatchFile(
        engine="mv",
        source_lang="en",
        game_title="DeltaBench",
        entries=entries,
    )
    delta_path = tmp_path / "patch-delta.json"
    delta_path.write_bytes(b"\xef\xbb\xbf" + delta.model_dump_json().encode("utf-8"))
    out_zip = tmp_path / "patch.zip"

    t0 = time.monotonic()
    apply_delta_patch(game_dir, delta_path, out_zip, force_fallback_font=True)
    elapsed = time.monotonic() - t0
    assert out_zip.is_file()
    with zipfile.ZipFile(out_zip, "r") as zf:
        assert "www/data/Map001.json" in zf.namelist()
    # Full pipeline (inspect + extract + validate + layout + zip) on 4,000 units;
    # O(1) matching is ~4ms.
    assert elapsed < 8.0, f"apply_delta_patch took {elapsed:.3f}s (expected < 8.0s)"


def test_h12_import_mtool_json_rescues_quarantined_unit(tmp_path: Path) -> None:
    unit = _make_unit("u_mt_q", "Close the door.")
    parsed = ParsedProject(
        profile=_make_profile(tmp_path),
        units=[unit],
        logic_scan=LogicScanReport(),
    )
    src_hash = hash_source_text(unit.source_text)
    draft_key = build_cache_key(
        mode="free",
        provider="google",
        model_id="gtx",
        prompt_ver="v1",
        glossary_hash="none",
        pronoun_matrix_hash="none",
        style_guide_hash="none",
        speaker_id=unit.speaker,
        context_bucket=unit.bucket,
        normalized_source=unit.source_text,
        source_lang="en",
    )
    mtool_path = tmp_path / "mtool.json"
    mtool_path.write_text(
        json.dumps({unit.source_text: "Tutup pintunya."}),
        encoding="utf-8",
    )

    with TranslationCache(tmp_path / "cache.sqlite") as cache:
        cache.create_job(
            job_id="job-mt-q",
            project_root=str(tmp_path),
            mode="free",
            provider="google",
            model_id="gtx",
            config={"source_lang": "en"},
            total_units=1,
        )
        cache.upsert_translations(
            [
                CacheEntry(
                    cache_key=draft_key,
                    source_hash=src_hash,
                    context_bucket=unit.bucket,
                    speaker_id=unit.speaker,
                    mode="free",
                    provider="google",
                    model_id="gtx",
                    source_text=unit.source_text,
                    translated_text="Tutup pintunya.",
                    origin="draft_mt",
                )
            ]
        )
        cache.mark_unit_progress(
            [
                UnitProgressRecord(
                    job_id="job-mt-q",
                    unit_id=unit.unit_id,
                    file_name=unit.file_name,
                    cache_key=draft_key,
                    status="quarantined",
                    error_detail="placeholder",
                )
            ]
        )
        import_mtool_json(mtool_path, parsed, cache)
        unit_key = _build_unit_manual_xlsx_key(
            unit.unit_id,
            unit.speaker,
            unit.bucket,
            unit.source_text,
            source_lang="en",
        )
        saved = cache.get_translations_batch([unit_key]).get(unit_key)
        assert saved is not None
        assert saved.origin == "human_edit"


def test_h12_external_l10n_rejects_path_traversal(tmp_path: Path) -> None:
    from lokarpg.core.models import ExternalLocalizationInfo

    project_root = tmp_path / "game"
    project_root.mkdir()
    outside = tmp_path / "outside.csv"
    outside.write_text("en,id\nHello,Halo\n", encoding="utf-8")

    info = ExternalLocalizationInfo(
        plugin_name="Hendrix_Localization",
        adapter_kind="hendrix_csv",
        file_rel_path="../outside.csv",
        available_languages=("en", "id"),
        default_language="en",
        selected_source_language="en",
        delimiter=",",
    )
    profile = _make_profile(project_root, external_localization=info)
    with pytest.raises(ValueError):
        extract_hendrix_csv(profile)


def test_h12_external_l10n_quoted_semicolons_and_large_cell(tmp_path: Path) -> None:
    from lokarpg.core.models import ExternalLocalizationInfo

    csv_path = tmp_path / "game_messages.csv"
    csv_path.write_text('"en","notes;a;b;c"\n"Hello","x;y"\n', encoding="utf-8")
    assert _detect_csv_delimiter(csv_path) == ","

    big_text = "A" * (140 * 1024)
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=",")
    writer.writerow(["en", "id"])
    writer.writerow([big_text, ""])
    csv_path.write_text(buf.getvalue(), encoding="utf-8")

    info = ExternalLocalizationInfo(
        plugin_name="Hendrix_Localization",
        adapter_kind="hendrix_csv",
        file_rel_path="game_messages.csv",
        available_languages=("en", "id"),
        default_language="en",
        selected_source_language="en",
        delimiter=",",
    )
    profile = _make_profile(tmp_path, external_localization=info)
    units, _ = extract_hendrix_csv(profile)
    assert len(units) == 1
    assert len(units[0].source_text) == len(big_text)


# --- H13 & EN#3: Windows case-insensitive job lookup & CLI resume register ---


def test_h13_get_latest_job_case_insensitive_on_windows(tmp_path: Path) -> None:
    upper = tmp_path / "GameDir"
    upper.mkdir()
    lower = tmp_path / "gamedir"
    with TranslationCache(tmp_path / "cache.sqlite") as cache:
        cache.create_job(
            job_id="job-case-1",
            project_root=str(upper),
            mode="free",
            provider="google",
            model_id="gtx",
            config={"source_lang": "en"},
            total_units=1,
        )
        found = cache.get_latest_job_for_project(lower)
        if sys.platform == "win32":
            assert found is not None
            assert found.job_id == "job-case-1"


def test_en3_cli_resume_free_reads_register_fallback() -> None:
    cli_source = (Path(__file__).resolve().parents[1] / "src" / "lokarpg" / "cli.py").read_text(
        encoding="utf-8"
    )
    assert 'prev_cfg.get("register") or prev_cfg.get("free_register")' in cli_source or (
        'prev_cfg.get("free_register") or prev_cfg.get("register")' in cli_source
    )
