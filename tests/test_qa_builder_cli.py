from __future__ import annotations

import json
import logging
import zipfile
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import openpyxl
import pytest

from lokarpg.cli import _resolve_cached_translations
from lokarpg.cli import main as cli_main
from lokarpg.core.builder import (
    OutputBuildError,
    _verify_event_data_invariants,
    _verify_event_file_invariants,
    apply_delta_patch,
    build_coverage_report,
    build_patch_zip,
    export_delta_patch,
    export_mtool_json,
    export_review_xlsx,
    import_mtool_json,
    import_review_xlsx,
    resolve_cached_translations,
)
from lokarpg.core.cache import TranslationCache, build_cache_key, hash_source_text
from lokarpg.core.layout import apply_layout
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
)
from lokarpg.core.qa import audit_hapax_legomena, check_unit_qa, run_qa
from lokarpg.core.validator import verify_structure_invariant
from lokarpg.engines.rm_json.inspector import inspect_project, read_mv_json, write_mv_json
from lokarpg.engines.rm_json.parser import extract_project, inject_project

FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures" / "sample_mv_game"


def _copy_fixture_game(dst_root: Path) -> Path:
    src_data = FIXTURE_ROOT / "www" / "data"
    dst_www = dst_root / "www"
    (dst_www / "data").mkdir(parents=True)
    (dst_www / "js" / "plugins").mkdir(parents=True)
    (dst_www / "fonts").mkdir(parents=True)

    for src_file in src_data.glob("*.json"):
        (dst_www / "data" / src_file.name).write_bytes(src_file.read_bytes())

    for rel in (Path("js") / "plugins.js", Path("fonts") / "gamefont.css"):
        src_p = FIXTURE_ROOT / "www" / rel
        if src_p.is_file():
            (dst_www / rel).write_bytes(src_p.read_bytes())
    return dst_root


def _make_unit(
    uid: str,
    src: str,
    *,
    bucket: str = "DIALOGUE",
    speaker: str = "Aldric",
    file_name: str = "Map001.json",
    location: str = "Map001:ev1:p0.list[1]",
) -> TextUnit:
    return TextUnit(
        unit_id=uid,
        file_name=file_name,
        bucket=bucket,  # type: ignore[arg-type]
        source_text=src,
        speaker=speaker,
        location=location,
    )


def test_qa_five_checks_catch_defects_without_false_positives() -> None:
    profile = GameStyleProfile(
        genre_and_tone="Fantasy RPG",
        glossary={
            "Aldric": GlossaryTerm(target="Aldric", mode="keep", confidence="high"),
            "sword": GlossaryTerm(target="pedang", mode="translate", confidence="high"),
            "attack": GlossaryTerm(target="serang", mode="translate", confidence="high"),
        },
    )

    # 1. Untranslated / still English vs exempt short/loanword items & stopword fallback.
    u_en = _make_unit("u_en", "The ancient knight walks across the burning bridge.")
    flags_en = {i.code for i in check_unit_qa(u_en, u_en.source_text, style_profile=profile)}
    assert "qa_untranslated_exact" in flags_en

    u_still = _make_unit("u_still", "Please tell the village elder about this crisis now.")
    flags_still = {
        i.code
        for i in check_unit_qa(
            u_still,
            "You should tell the village elder about what happened right now.",
            style_profile=profile,
            force_no_lingua=True,
        )
    }
    assert "qa_still_english" in flags_still

    # Real lingua-language-detector check when English leaks with mixed words.
    flags_lingua = {
        i.code
        for i in check_unit_qa(
            u_still,
            "Please inform the captain about everything inside the tower.",
            style_profile=profile,
        )
    }
    assert "qa_still_english" in flags_lingua

    # Short strings (< 3 words) and loanwords / protected terms must NOT false-trigger.
    u_short = _make_unit("u_short", "Save", bucket="UI_MENU")
    assert check_unit_qa(u_short, "Save", style_profile=profile) == []

    u_ok_go = _make_unit("u_go", "Go", bucket="CHOICE")
    assert check_unit_qa(u_ok_go, "Pergi", style_profile=profile) == []

    # 2. Abnormal length ratio (>=25ch vs <25ch).
    u_long = _make_unit("u_long", "Enter the dark cavern and retrieve the sacred amulet quickly.")
    assert {i.code for i in check_unit_qa(u_long, "Masuk cepat.")} & {"qa_length_ratio"}
    assert {
        i.code
        for i in check_unit_qa(
            u_long,
            "Masuklah ke gua gelap itu " + ("dengan sangat hati-hati sekali " * 8),
        )
    } & {"qa_length_ratio"}

    # 3. Lost numbers & emotional punctuation (ignoring MV escape token indices like \N[1], \C[2]).
    u_num = _make_unit("u_num", r"\N[1] took \C[2]500 damage from 2 traps!??")
    assert check_unit_qa(u_num, r"\N[1] menerima \C[2]500 kerusakan dari 2 jebakan!??") == []
    num_flags = {
        i.code for i in check_unit_qa(u_num, r"\N[1] menerima \C[2]banyak kerusakan dari jebakan.")
    }
    assert "qa_lost_number" in num_flags
    assert "qa_punctuation_drift" in num_flags

    # 4. Indonesian affix-aware glossary check (keep + translate prefix/suffixes).
    u_gloss = _make_unit("u_gloss", "Aldric will attack with the iron sword!")
    ok_affix = check_unit_qa(
        u_gloss,
        "Aldric akan menyerang dengan pedangnya yang tajam!",
        style_profile=profile,
    )
    assert ok_affix == []
    bad_gloss = {
        i.code
        for i in check_unit_qa(
            u_gloss,
            "Kesatria itu bertarung menggunakan senjata besi!",
            style_profile=profile,
        )
    }
    assert "qa_glossary_mismatch" in bad_gloss

    # 5. Repetition check catches spam but exempts Indonesian 2x reduplication and laughter.
    u_redup = _make_unit(
        "u_redup",
        "Walk quietly through the dark forest while watching the shadows carefully!",
    )
    assert (
        check_unit_qa(
            u_redup,
            "Berjalanlah pelan-pelan melewati hutan gelap sambil hati-hati melihat bayangan "
            "yang muncul tiba-tiba. Hahahaha!",
        )
        == []
    )
    u_spam = _make_unit(
        "u_spam",
        "Explain what the ancient prophecy says about the fallen hero today.",
    )
    spam_flags = {
        i.code
        for i in check_unit_qa(
            u_spam,
            "ramalan kuno kuno kuno kuno kuno kuno kuno kuno kuno kuno kuno kuno.",
        )
    }
    assert "qa_repetition" in spam_flags


def test_qa_run_qa_aggregates_unit_flags_and_counts() -> None:
    profile = inspect_project(FIXTURE_ROOT)
    parsed = extract_project(profile)
    translations = {u.unit_id: u.source_text for u in parsed.units}
    # Untranslated long sentence will be flagged while short "Yes, take it." might or might not.
    first_dlg = next(u for u in parsed.units if u.bucket == "DIALOGUE")
    translations[first_dlg.unit_id] = first_dlg.source_text

    report = run_qa(parsed, translations)
    assert report.total_checked >= 1
    assert first_dlg.unit_id in report.unit_flags
    assert report.total_flagged == len(report.unit_flags)
    assert sum(report.flag_counts.values()) >= report.total_flagged


def test_build_patch_zip_allowlist_manifest_checksums_and_cara_pasang(tmp_path: Path) -> None:
    game_root = _copy_fixture_game(tmp_path)
    # Place disallowed secret/cache artifacts inside game root to verify allowlist exclusion.
    (game_root / ".env").write_text("GEMINI_API_KEY=secret-do-not-zip", encoding="utf-8")
    (game_root / "translation_cache.db").write_bytes(b"sqlite-junk")

    profile = inspect_project(game_root)
    parsed = extract_project(profile)
    translations = {
        u.unit_id: u.source_text
        for u in parsed.units
        if not u.protected_logic and not u.unsupported
    }
    first_dlg = next(u for u in parsed.units if u.bucket == "DIALOGUE")
    translations[first_dlg.unit_id] = (
        r"\n<Aldric>Berhenti! Apakah kamu membawa \C[2]Red Potion\C[0] "
        r"yang \N[2] minta? Kita hanya punya \V[1]\G tersisa!"
    )

    out_zip = tmp_path / "dist" / "patch-id.zip"
    zip_path, manifest = build_patch_zip(parsed, translations, out_zip)
    assert zip_path.is_file()
    assert manifest["game_title"] == profile.game_title
    assert manifest["data_prefix"] == "www/data"

    with zipfile.ZipFile(zip_path, "r") as zf:
        names = set(zf.namelist())
        assert "manifest.json" in names
        assert "CARA_PASANG.txt" in names
        assert "www/data/Map001.json" in names
        assert "www/data/System.json" in names
        # MapInfos.json (untouched), .env, and .db MUST never be included.
        assert "www/data/MapInfos.json" not in names
        assert ".env" not in names
        assert "translation_cache.db" not in names

        cara = zf.read("CARA_PASANG.txt").decode("utf-8")
        assert "backup" in cara.lower() or "cadangkan" in cara.lower()
        assert "www/data" in cara

        z_manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        file_entries = {e["archive_path"]: e for e in z_manifest["files"]}
        assert "www/data/Map001.json" in file_entries
        assert (
            file_entries["www/data/Map001.json"]["orig_sha256"]
            != (file_entries["www/data/Map001.json"]["patched_sha256"])
        )
        patched_map = json.loads(zf.read("www/data/Map001.json").decode("utf-8"))
        orig_map = read_mv_json(profile.data_dir / "Map001.json")
        assert verify_structure_invariant(
            orig_map["events"][1]["pages"][0]["list"],
            patched_map["events"][1]["pages"][0]["list"],
        ).valid


def test_delta_patch_export_and_reapply_across_shifted_event_index(tmp_path: Path) -> None:
    v1_root = _copy_fixture_game(tmp_path / "v1_game")
    p1 = inspect_project(v1_root)
    parsed1 = extract_project(p1)

    target_unit = next(
        u for u in parsed1.units if u.bucket == "DIALOGUE" and "Thank goodness!" in u.source_text
    )
    delta_path = tmp_path / "patch-delta.json"
    delta = export_delta_patch(
        parsed1,
        {target_unit.unit_id: r"\n<Lyra>Syukurlah!\. T-tunggu...\| AWAS! Ada bahaya!\^"},
        delta_path,
    )
    assert len(delta.entries) == 1

    # Simulate minor v1.1 game update inserting a new command ahead of the dialogue (index shift!).
    v2_root = _copy_fixture_game(tmp_path / "v2_game")
    v2_map_path = v2_root / "www" / "data" / "Map001.json"
    v2_map = read_mv_json(v2_map_path)
    cmd_list = v2_map["events"][1]["pages"][0]["list"]
    cmd_list.insert(0, {"code": 117, "indent": 0, "parameters": [1]})
    write_mv_json(v2_map_path, v2_map)

    out_zip = tmp_path / "v2_patch.zip"
    _, _, matched = apply_delta_patch(v2_root, delta_path, out_zip, force_fallback_font=True)
    assert matched == 1
    with zipfile.ZipFile(out_zip, "r") as zf:
        patched_v2 = json.loads(zf.read("www/data/Map001.json").decode("utf-8"))
        dumped_v2 = json.dumps(patched_v2)
        assert "Syukurlah!" in dumped_v2
        assert "bahaya!" in dumped_v2


def test_xlsx_formula_safety_priority_sort_and_human_edit_cache_roundtrip(tmp_path: Path) -> None:
    game_root = _copy_fixture_game(tmp_path)
    profile = inspect_project(game_root)
    parsed = extract_project(profile)

    u0, u1, u2 = [u for u in parsed.units if not u.protected_logic and not u.unsupported][:3]
    translations = {
        u0.unit_id: "-50 HP",
        u1.unit_id: "=BOSS= +10 ATK",
        u2.unit_id: "Baris aman sekali.",
    }
    qa_report = run_qa(parsed, translations)
    # Mark u1 as flagged/quarantined so priority sort pushes u1 ahead of clean u2.
    xlsx_path = tmp_path / "review.xlsx"
    export_review_xlsx(
        parsed,
        translations,
        xlsx_path,
        qa_report=qa_report,
        quarantined_unit_ids={u1.unit_id},
    )

    wb = openpyxl.load_workbook(xlsx_path, data_only=False)
    assert wb.sheetnames == ["Review", "Quarantined"]
    ws_rev = wb["Review"]
    ws_quar = wb["Quarantined"]

    rev_rows = list(ws_rev.iter_rows(values_only=False))
    assert [c.value for c in rev_rows[0]] == [
        "unit_id",
        "file_name",
        "location",
        "bucket",
        "speaker",
        "source_en",
        "translation_id",
        "qa_flags",
        "status",
        "severity",
    ]
    quar_rows = list(ws_quar.iter_rows(values_only=False))
    assert [c.value for c in quar_rows[0]] == [
        "unit_id",
        "file_name",
        "location",
        "bucket",
        "speaker",
        "source_en",
        "translation_id",
        "qa_flags",
        "status",
        "severity",
        "quarantine_reason",
        "candidate_id",
    ]

    rev_data = rev_rows[1:]
    quar_data = quar_rows[1:]
    by_uid_rev = {r[0].value: r for r in rev_data}
    by_uid_quar = {r[0].value: r for r in quar_data}
    # Exclusive partition: quarantined u1 lives ONLY in Quarantined, non-quarantined ONLY in Review.
    assert u1.unit_id in by_uid_quar
    assert u1.unit_id not in by_uid_rev
    assert u0.unit_id in by_uid_rev and u0.unit_id not in by_uid_quar
    assert u2.unit_id in by_uid_rev and u2.unit_id not in by_uid_quar
    assert not (set(by_uid_rev) & set(by_uid_quar))
    # Formula-like strings stay type 's' across both sheets.
    assert by_uid_rev[u0.unit_id][6].value == "-50 HP"
    assert by_uid_rev[u0.unit_id][6].data_type == "s"
    assert by_uid_quar[u1.unit_id][6].value == "=BOSS= +10 ATK"
    assert by_uid_quar[u1.unit_id][6].data_type == "s"

    # Simulate translator editing u2 in Excel, importing, then overwriting that human edit again.
    by_uid_rev[u2.unit_id][6].value = "Suntingan manusia 1"
    wb.save(xlsx_path)

    db_path = tmp_path / "review.db"
    with TranslationCache(db_path) as cache:
        count1 = import_review_xlsx(xlsx_path, cache, parsed=parsed)
        assert count1 >= 1
        hit1 = cache.lookup_human_tm(hash_source_text(u2.source_text), u2.bucket)
        assert hit1 is not None
        assert hit1.translated_text == "Suntingan manusia 1"

        by_uid_rev[u2.unit_id][6].value = "Suntingan manusia 2"
        wb.save(xlsx_path)
        count2 = import_review_xlsx(xlsx_path, cache, parsed=parsed, allow_overwrite_human=True)
        assert count2 >= 1
        tm_hit = cache.lookup_human_tm(hash_source_text(u2.source_text), u2.bucket)
        assert tm_hit is not None
        assert tm_hit.translated_text == "Suntingan manusia 2"


def test_mtool_json_interop_and_coverage_report(tmp_path: Path) -> None:
    game_root = _copy_fixture_game(tmp_path)
    # Add code 356 plugin command, code 108 comment, and a js/plugins/DummyPlugin.js script.
    map_path = game_root / "www" / "data" / "Map001.json"
    map_data = read_mv_json(map_path)
    map_data["events"][1]["pages"][0]["list"].insert(
        0, {"code": 356, "indent": 0, "parameters": ['QuestLog "Open the Golden Gate"']}
    )
    map_data["events"][1]["pages"][0]["list"].insert(
        1, {"code": 108, "indent": 0, "parameters": ["Guard patrols silver gate here"]}
    )
    write_mv_json(map_path, map_data)
    (game_root / "www" / "js" / "plugins" / "CustomHud.js").write_text(
        'var HUD_LABEL = "Hero Health Status";\n',
        encoding="utf-8",
    )
    plugins_js = game_root / "www" / "js" / "plugins.js"
    plugins_js.write_text(
        "var $plugins = "
        + json.dumps([{"name": "CustomHud", "status": True, "description": "", "parameters": {}}])
        + ";\n",
        encoding="utf-8",
    )

    profile = inspect_project(game_root)
    parsed = extract_project(profile)
    u0 = next(u for u in parsed.units if u.bucket == "DIALOGUE" and "\\" not in u.source_text)
    translations = {u0.unit_id: "Halo pengelana!"}

    mtool_path = tmp_path / "ManualTransFile.json"
    export_mtool_json(parsed, translations, mtool_path)
    mtool_data = json.loads(mtool_path.read_text(encoding="utf-8"))
    assert mtool_data[u0.source_text] == "Halo pengelana!"

    mtool_data[u0.source_text] = "Halo kawan!"
    u_esc = next(u for u in parsed.units if r"\N[2]" in u.source_text)
    mtool_data[u_esc.source_text] = "Terjemahan tanpa kode variabel"
    mtool_path.write_text(json.dumps(mtool_data, ensure_ascii=False), encoding="utf-8")
    imported = import_mtool_json(mtool_path, parsed)
    assert imported[u0.unit_id] == "Halo kawan!"
    assert u_esc.unit_id not in imported

    cov = build_coverage_report(parsed, imported)
    assert cov.mapinfos_untouched is True
    assert cov.untouched_logic_counts.get("script_call", 0) >= 1
    assert cov.untouched_logic_counts.get("plugin_command", 0) >= 1
    assert cov.untouched_logic_counts.get("comment", 0) >= 1
    assert cov.untouched_logic_counts.get("plugin_script", 0) >= 1


def test_cli_mv_id_end_to_end_scan_translate_export_import_delta(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    game_root = _copy_fixture_game(tmp_path / "game")
    db_path = tmp_path / "work.db"
    zip_path = tmp_path / "patch-id.zip"
    delta_path = tmp_path / "patch-delta.json"
    xlsx_path = tmp_path / "review.xlsx"
    report_path = tmp_path / "coverage_report.json"
    mtool_path = tmp_path / "ManualTransFile.json"

    def free_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "clients5.google.com":
            queries = parse_qs(request.content.decode("utf-8"))["q"]
            return httpx.Response(200, json=[f"ID: {q}" for q in queries])
        return httpx.Response(200, json=[[["ID fallback", "x", None, None]], None, "en"])

    assert cli_main(["scan", str(game_root), "--provider", "gemini"]) == 0
    scan_out = capsys.readouterr().out
    assert "Silverbrook" in scan_out

    assert (
        cli_main(
            [
                "translate",
                str(game_root),
                "--mode",
                "free",
                "--register",
                "netral",
                "--db",
                str(db_path),
            ],
            transport=httpx.MockTransport(free_handler),
        )
        == 0
    )

    assert (
        cli_main(
            [
                "export",
                str(game_root),
                "--db",
                str(db_path),
                "--zip",
                str(zip_path),
                "--delta",
                str(delta_path),
                "--xlsx",
                str(xlsx_path),
                "--report",
                str(report_path),
                "--mtool",
                str(mtool_path),
            ]
        )
        == 0
    )
    assert zip_path.is_file()
    assert delta_path.is_file()
    assert xlsx_path.is_file()
    assert report_path.is_file()
    assert mtool_path.is_file()

    # Edit plain prose row in review.xlsx -> import-xlsx -> re-export -> verifies human edit wins.
    wb = openpyxl.load_workbook(xlsx_path)
    ws = wb.active
    assert ws is not None
    target_row = next(
        r
        for r in range(2, ws.max_row + 1)
        if "\\" not in str(ws.cell(row=r, column=6).value or "")
        and "dungeon" in str(ws.cell(row=r, column=6).value or "").lower()
    )
    ws.cell(row=target_row, column=7, value="Teks Revisi Manual")
    wb.save(xlsx_path)
    wb.close()

    assert cli_main(["import-xlsx", str(game_root), str(xlsx_path), "--db", str(db_path)]) == 0
    zip_after = tmp_path / "patch-id-after.zip"
    assert cli_main(["export", str(game_root), "--db", str(db_path), "--zip", str(zip_after)]) == 0
    with zipfile.ZipFile(zip_after, "r") as zf:
        all_text = "".join(
            zf.read(n).decode("utf-8", errors="ignore")
            for n in zf.namelist()
            if n.endswith(".json")
        )
        assert "Teks Revisi Manual" in all_text

    # Also test import-mtool CLI command cleanly.
    mtool_data = json.loads(mtool_path.read_text(encoding="utf-8"))
    mtool_data["Let's go! The dungeon ahead is dangerous."] = "Ayo jalan lewat MTool!"
    mtool_path.write_text(json.dumps(mtool_data, ensure_ascii=False), encoding="utf-8")
    assert cli_main(["import-mtool", str(game_root), str(mtool_path), "--db", str(db_path)]) == 0

    delta_zip = tmp_path / "delta-applied.zip"
    assert cli_main(["apply-delta", str(game_root), str(delta_path), "--out", str(delta_zip)]) == 0
    assert delta_zip.is_file()


def test_qa_regression_protected_phrases_lingua_clitics_and_numbers() -> None:
    profile = GameStyleProfile(
        genre_and_tone="Fantasy RPG",
        glossary={
            "Aldric": GlossaryTerm(target="Aldric", mode="keep", confidence="high"),
            "Red Potion": GlossaryTerm(target="Red Potion", mode="keep", confidence="high"),
            "Attack": GlossaryTerm(target="Attack", mode="keep", confidence="high"),
            "Poison": GlossaryTerm(target="Poison", mode="keep", confidence="high"),
            "sword": GlossaryTerm(target="pedang", mode="translate", confidence="high"),
            "attack": GlossaryTerm(target="serang", mode="translate", confidence="high"),
            "strong": GlossaryTerm(target="kuat", mode="translate", confidence="high"),
        },
    )
    db_terms = ("Potion of Healing", "Iron Sword", "Leather Armor", "Fire Scroll", "Wait and See")

    # Multi-word DB terms must NOT strip 'of'/'and' or confuse lingua on ID equipment lines.
    u_shop = _make_unit("u_shop", "Buy the Iron Sword, Leather Armor, and Fire Scroll here!")
    assert (
        check_unit_qa(
            u_shop,
            "Beli Iron Sword, Leather Armor, Fire Scroll!",
            style_profile=profile,
            protected_terms=db_terms,
        )
        == []
    )
    u_potion = _make_unit("u_pot", "Take the Potion of Healing and wait for my signal now.")
    assert check_unit_qa(
        u_potion,
        "You take the potion of healing and wait for signal.",
        style_profile=profile,
        protected_terms=db_terms,
        force_no_lingua=True,
    )

    # Mixed EN/ID failures must be caught by lingua + expanded stopwords.
    u_mix = _make_unit("u_mix", "Go to the castle and find the secret key right now.")
    assert {
        i.code
        for i in check_unit_qa(
            u_mix,
            "Pergi ke castle and find the secret key.",
            style_profile=profile,
        )
    } & {"qa_still_english"}
    assert {
        i.code
        for i in check_unit_qa(
            _make_unit("u_dl", "You must defeat the Dark Lord inside this fortress now."),
            "Kamu harus defeat the Dark Lord now.",
            style_profile=profile,
        )
    } & {"qa_still_english"}

    # Generic title-case DB nouns don't false-trigger on lowercase English verbs/nouns,
    # while keep-terms allow Indonesian clitics and require plain_dst presence (not escapes).
    u_gen = _make_unit("u_gen", "They might attack us with poison inside the swamp!")
    assert check_unit_qa(u_gen, "Mereka bisa menyerang kita di rawa!", style_profile=profile) == []

    u_shout = _make_unit("u_shout", "DRINK RED POTION! Now!")
    assert check_unit_qa(u_shout, "Minum Red Potion! Sekarang!", style_profile=profile) == []
    u_clitic = _make_unit("u_cl", "Aldric held his sword tightly to stay strong!")
    assert (
        check_unit_qa(
            u_clitic,
            "Aldricmu menggenggam pedangku dengan kekuatan!",
            style_profile=profile,
        )
        == []
    )
    u_hide = _make_unit("u_hide", "Aldric will save the town today.")
    assert {
        i.code
        for i in check_unit_qa(
            u_hide,
            r"\n<Aldric>Kesatria itu akan menyelamatkan kota hari ini.",
            style_profile=profile,
        )
    } & {"qa_glossary_mismatch"}

    # Affixes: -kannya and decimal vs thousands groups.
    u_aff = _make_unit("u_aff", "Aldric will attack 1,000,000 slimes with 0.125 speed.")
    assert (
        check_unit_qa(
            u_aff,
            "Aldric akan menyerangkannya pada 1.000.000 slime berkecepatan 0,125.",
            style_profile=profile,
        )
        == []
    )


def test_import_xlsx_preserves_untouched_drafts_and_speaker_specificity(tmp_path: Path) -> None:
    game_root = _copy_fixture_game(tmp_path / "game")
    profile = inspect_project(game_root)
    parsed = extract_project(profile)
    units = [
        u
        for u in parsed.units
        if not u.protected_logic and not u.unsupported and "\\" not in u.source_text
    ]
    u_edit, u_untouched = units[0], units[1]

    db_path = tmp_path / "work.db"
    xlsx_path = tmp_path / "review.xlsx"

    def free_handler(request: httpx.Request) -> httpx.Response:
        queries = parse_qs(request.content.decode("utf-8"))["q"]
        return httpx.Response(200, json=[f"Draf: {q}" for q in queries])

    assert (
        cli_main(
            ["translate", str(game_root), "--mode", "free", "--db", str(db_path)],
            transport=httpx.MockTransport(free_handler),
        )
        == 0
    )

    with TranslationCache(db_path) as cache:
        latest = cache.get_latest_job_for_project(profile.project_root, prefer_completed=True)
        assert latest is not None
        prog_map = cache.get_unit_progress_map(latest.job_id)
        entries = cache.get_translations_batch([p.cache_key for p in prog_map.values()])
        raw_map = {
            uid: entries[p.cache_key].translated_text
            for uid, p in prog_map.items()
            if p.cache_key in entries
        }

    export_review_xlsx(parsed, raw_map, xlsx_path)
    wb = openpyxl.load_workbook(xlsx_path)
    ws = wb.active
    assert ws is not None
    edited_row = next(
        r for r in range(2, ws.max_row + 1) if ws.cell(row=r, column=1).value == u_edit.unit_id
    )
    ws.cell(row=edited_row, column=7, value="Suntingan khusus editor")
    wb.save(xlsx_path)
    wb.close()

    with TranslationCache(db_path) as cache:
        imported = import_review_xlsx(xlsx_path, cache, parsed=parsed)
        assert imported == 1
        edit_entry = cache.get_translations_batch([prog_map[u_edit.unit_id].cache_key])[
            prog_map[u_edit.unit_id].cache_key
        ]
        untouched_entry = cache.get_translations_batch([prog_map[u_untouched.unit_id].cache_key])[
            prog_map[u_untouched.unit_id].cache_key
        ]
        assert edit_entry.origin == "draft_mt"
        assert untouched_entry.origin == "draft_mt"
        resolved_after, _ = resolve_cached_translations(parsed, cache)
        assert resolved_after[u_edit.unit_id] == "Suntingan khusus editor"

    # Speaker-specific manual XLSX edits must beat speaker-agnostic human_tm.
    sp_db = tmp_path / "speaker_tm.db"
    u_alice = _make_unit("sp_a", "Same battle cry!", speaker="Alice")
    u_bob = _make_unit("sp_b", "Same battle cry!", speaker="Bob")
    synthetic_parsed = parsed.model_copy(update={"units": (u_alice, u_bob)})
    with TranslationCache(sp_db) as sp_cache:
        sp_cache.upsert_translations(
            [
                CacheEntry(
                    cache_key=build_cache_key(
                        mode="human",
                        provider="manual",
                        model_id="xlsx",
                        prompt_ver="v1",
                        glossary_hash="none",
                        pronoun_matrix_hash="none",
                        style_guide_hash="none",
                        speaker_id="Alice",
                        context_bucket="DIALOGUE",
                        normalized_source="Same battle cry!",
                    ),
                    source_hash=hash_source_text("Same battle cry!"),
                    context_bucket="DIALOGUE",
                    speaker_id="Alice",
                    mode="human",
                    provider="manual",
                    model_id="xlsx",
                    source_text="Same battle cry!",
                    translated_text="Teriakan Alice!",
                    origin="human_edit",
                ),
                CacheEntry(
                    cache_key=build_cache_key(
                        mode="human",
                        provider="manual",
                        model_id="xlsx",
                        prompt_ver="v1",
                        glossary_hash="none",
                        pronoun_matrix_hash="none",
                        style_guide_hash="none",
                        speaker_id="Bob",
                        context_bucket="DIALOGUE",
                        normalized_source="Same battle cry!",
                    ),
                    source_hash=hash_source_text("Same battle cry!"),
                    context_bucket="DIALOGUE",
                    speaker_id="Bob",
                    mode="human",
                    provider="manual",
                    model_id="xlsx",
                    source_text="Same battle cry!",
                    translated_text="Teriakan Bob!",
                    origin="human_edit",
                ),
            ]
        )
        resolved, _ = _resolve_cached_translations(synthetic_parsed, sp_cache)
        assert resolved["sp_a"] == "Teriakan Alice!"
        assert resolved["sp_b"] == "Teriakan Bob!"


def test_delta_quarantines_invalid_escapes_and_handles_cross_file_bucket(tmp_path: Path) -> None:
    game_root = _copy_fixture_game(tmp_path / "game")
    p = inspect_project(game_root)
    parsed = extract_project(p)
    u_esc = next(u for u in parsed.units if r"\N[2]" in u.source_text)
    u_plain = next(u for u in parsed.units if u.bucket == "DIALOGUE" and "\\" not in u.source_text)

    delta_file = DeltaPatchFile(
        schema_version=1,
        game_title=p.game_title,
        entries=(
            DeltaPatchEntry(
                file_name=u_esc.file_name,
                unit_id=u_esc.unit_id,
                location=u_esc.location,
                source_hash=hash_source_text(u_esc.source_text),
                translation=r"Kode \N[2] tanpa token lain",
                bucket=u_esc.bucket,
                speaker=u_esc.speaker,
            ),
            DeltaPatchEntry(
                file_name="OtherMap.json",
                unit_id="OtherMap:ev9:p0",
                location="OtherMap:ev9",
                source_hash=hash_source_text(u_plain.source_text),
                translation="Dipindah dari peta lain!",
                bucket="DIALOGUE",
                speaker=u_plain.speaker,
            ),
        ),
    )
    delta_path = tmp_path / "patch-delta.json"
    delta_path.write_text(json.dumps(delta_file.model_dump(mode="json")), encoding="utf-8")

    out_zip = tmp_path / "patched.zip"
    _, _, matched = apply_delta_patch(game_root, delta_path, out_zip, force_fallback_font=True)
    assert matched == 1
    with zipfile.ZipFile(out_zip, "r") as zf:
        common_text = zf.read("www/data/CommonEvents.json").decode("utf-8")
        assert "Dipindah dari peta lain!" in common_text


def test_cli_free_short_phrases_register_ai_mode_and_error_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    game_root = _copy_fixture_game(tmp_path / "game")
    # Inject a short phrase unit ('Wait!') and a noise unit ('...') cleanly into CommonEvents.
    ce_path = game_root / "www" / "data" / "CommonEvents.json"
    ce_data = read_mv_json(ce_path)
    ce_data[1]["list"].insert(0, {"code": 401, "indent": 0, "parameters": ["Wait!"]})
    ce_data[1]["list"].insert(0, {"code": 101, "indent": 0, "parameters": ["Actor1", 0, 0, 2]})
    ce_data[1]["list"].insert(0, {"code": 401, "indent": 0, "parameters": ["..."]})
    ce_data[1]["list"].insert(0, {"code": 101, "indent": 0, "parameters": ["Actor1", 0, 0, 2]})
    write_mv_json(ce_path, ce_data)

    db_free = tmp_path / "free.db"
    call_counter = {"free_calls": 0}

    def free_handler(request: httpx.Request) -> httpx.Response:
        call_counter["free_calls"] += 1
        queries = parse_qs(request.content.decode("utf-8"))["q"]
        return httpx.Response(200, json=[f"ID: {q}" for q in queries])

    assert (
        cli_main(
            [
                "translate",
                str(game_root),
                "--mode",
                "free",
                "--register",
                "santai",
                "--db",
                str(db_free),
            ],
            transport=httpx.MockTransport(free_handler),
        )
        == 0
    )
    first_calls = call_counter["free_calls"]
    assert first_calls >= 1

    # Different --register must bypass cached entries from 'santai'.
    assert (
        cli_main(
            [
                "translate",
                str(game_root),
                "--mode",
                "free",
                "--register",
                "formal",
                "--db",
                str(db_free),
            ],
            transport=httpx.MockTransport(free_handler),
        )
        == 0
    )
    assert call_counter["free_calls"] > first_calls

    report_path = tmp_path / "cov.json"
    zip_path = tmp_path / "out.zip"
    assert (
        cli_main(
            [
                "export",
                str(game_root),
                "--db",
                str(db_free),
                "--zip",
                str(zip_path),
                "--report",
                str(report_path),
            ]
        )
        == 0
    )
    cov_data = json.loads(report_path.read_text(encoding="utf-8"))
    assert cov_data["translated_percent"] == 100.0
    assert cov_data["system_report"] is not None
    with zipfile.ZipFile(zip_path, "r") as zf:
        ce_patched = zf.read("www/data/CommonEvents.json").decode("utf-8")
        assert "Tunggu!" in ce_patched

    # Missing cloud API key fails preflight cleanly without traceback.
    from lokarpg.web.security import CredentialStore as _RealCredentialStore

    monkeypatch.setattr(
        "lokarpg.web.security.CredentialStore",
        lambda *a, **kw: _RealCredentialStore(keyring_backend=None, **kw),
    )
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    assert cli_main(["translate", str(game_root), "--mode", "ai", "--provider", "gemini"]) == 1
    assert "GEMINI_API_KEY" in capsys.readouterr().err

    # AI mode end-to-end saves default style_profile.yaml and never leaks secret key.
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaFakeSecretKey99999")
    db_ai = tmp_path / "ai.db"

    def ai_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sys_text = body.get("systemInstruction", {}).get("parts", [{}])[0].get("text", "")
        if "localization director" in sys_text:
            payload = {
                "genre_and_tone": "Fantasi",
                "pronoun_entries": [],
                "glossary_entries": [],
            }
            return httpx.Response(
                200,
                json={"candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}}]},
            )
        user_text = body["contents"][0]["parts"][0]["text"]
        items_block = user_text.split("TARGET ITEMS TO TRANSLATE:\n", 1)[-1]
        rows = [
            json.loads(line) for line in items_block.splitlines() if line.strip().startswith("{")
        ]
        trans = [{"id": r["id"], "text": f"AI: {r['text']}"} for r in rows]
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {"content": {"parts": [{"text": json.dumps({"translations": trans})}]}}
                ]
            },
        )

    assert (
        cli_main(
            [
                "translate",
                str(game_root),
                "--mode",
                "ai",
                "--provider",
                "gemini",
                "--register",
                "formal",
                "--db",
                str(db_ai),
            ],
            transport=httpx.MockTransport(ai_handler),
        )
        == 0
    )
    default_profile = game_root / ".lokarpg" / "style_profile.yaml"
    assert default_profile.is_file()
    with TranslationCache(db_ai) as ai_cache:
        job = ai_cache.get_latest_job_for_project(game_root, prefer_completed=True)
        assert job is not None
        assert "AIzaFakeSecretKey99999" not in job.config_json
        assert json.loads(job.config_json)["register"] == "formal"


def test_qa_v02_forbidden_words_formats_end_punct_emoji_and_hapax_audit() -> None:
    profile = GameStyleProfile(
        genre_and_tone="Modern Fantasy RPG",
        glossary={
            "Baal": GlossaryTerm(target="Baal", mode="keep", confidence="high"),
            "Aldric": GlossaryTerm(target="Aldric", mode="keep", confidence="high"),
            "MK2": GlossaryTerm(target="MK2", mode="keep", confidence="high"),
        },
    )

    # 1. qa_forbidden_word catches KBBI calques and artifact words, skipping protected terms.
    for bad_phrase in (
        "Dia mengalami kelekatan aneh.",
        "Bau selerang itu menyengat.",
        "Aku tidak bisa tetemu dengannya.",
        "Cek gawai baru aku sekarang.",
        "Ayo ambil swafoto bersama.",
    ):
        u = _make_unit("fw_1", "Check this natural fantasy dialogue line right now.")
        flags = {i.code for i in check_unit_qa(u, bad_phrase, style_profile=profile)}
        assert "qa_forbidden_word" in flags, bad_phrase

    # Lowercase "baal" emits qa_cek_kata_warning; capitalized "Baal" passes without glossary.
    u_baal_warn = _make_unit("fw_baal_low", "My hand feels numb right now.")
    baal_issues = check_unit_qa(u_baal_warn, "Tanganku terasa baal.")
    assert any(i.code == "qa_cek_kata_warning" and i.severity == "warning" for i in baal_issues)
    assert (
        check_unit_qa(
            _make_unit("fw_boss_no_glos", "Baal waits inside the dark altar!"),
            "Baal menunggu di altar gelap!",
        )
        == []
    )

    # Protected boss name "Baal" must NOT false-trigger qa_forbidden_word.
    u_boss = _make_unit("fw_boss", "Baal waits inside the dark altar!")
    assert check_unit_qa(u_boss, "Baal menunggu di altar gelap!", style_profile=profile) == []

    # 2. qa_forbidden_format catches digit-2, decades, and hyphen loanwords (medium);
    # glued escape clitics are split into qa_glued_escape_clitic (high).
    for bad_fmt in (
        "Aku bener2 bingung hari ini.",
        "Lagu tahun 90-an paling seru.",
        "File itu sudah di-save tadi.",
        "Coba tingkatkan skill-nya sekarang.",
        "Kamu memakai make-up yang tebal.",
        "Dia bekerja non-stop sampai pagi.",
    ):
        u_fmt = _make_unit("ff_1", r"\N[1] Please check the message line carefully.")
        flags = {i.code for i in check_unit_qa(u_fmt, bad_fmt, style_profile=profile)}
        assert "qa_forbidden_format" in flags, bad_fmt

    u_glued = _make_unit("ff_glued", r"\N[1] Please check the message line carefully.")
    glued_flags = {
        i.code
        for i in check_unit_qa(u_glued, r"Itu milik \N[1]ku yang hilang.", style_profile=profile)
    }
    assert "qa_glued_escape_clitic" in glued_flags
    assert "qa_forbidden_format" not in glued_flags

    assert (
        check_unit_qa(
            _make_unit("ff_ok", r"That belongs to \N[1] in MK2."),
            r"Itu milik \N[1] ku di dalam MK2.",
            style_profile=profile,
        )
        == []
    )

    # 3. qa_end_punctuation_mismatch ignores trailing MV control codes.
    assert (
        check_unit_qa(
            _make_unit("ep_1", r"Wait...\.\^"),
            r"Tunggu...\.\^\C[0]",
        )
        == []
    )
    assert check_unit_qa(_make_unit("ep_2", r"Why?!\|"), r"Kenapa?!\|") == []
    assert check_unit_qa(_make_unit("ep_3", "Save Game", bucket="UI_MENU"), "Simpan") == []
    assert check_unit_qa(_make_unit("ep_4", "Wait..?"), "Tunggu...?") == []
    assert check_unit_qa(_make_unit("ep_5", "Stop..!"), "Berhenti...!") == []
    assert check_unit_qa(_make_unit("ep_6", "Wait..?"), "Tunggu..?") == []
    assert check_unit_qa(_make_unit("ep_7", "Stop..!"), "Berhenti..!") == []

    for src, dst in (
        ("Wait...", "Tunggu.."),
        ("Wait...", "Tunggu."),
        ("Are you sure?", "Kamu yakin!"),
        ("Stop right there.", "Berhenti di situ"),
        ("Really?!", "Benarkah?"),
    ):
        flags = {i.code for i in check_unit_qa(_make_unit("ep_bad", src), dst)}
        assert "qa_end_punctuation_mismatch" in flags, (src, dst)

    # 4. qa_emoji_parity preserves ZWJ emojis & ASCII emoticons; ignores 10:30 timestamps.
    assert (
        check_unit_qa(
            _make_unit("em_ok", "Good luck 👨‍👩‍👧 :D xD :3 :)!"),
            "Semoga berhasil 👨‍👩‍👧 :D xD :3 :)!",
        )
        == []
    )
    assert (
        check_unit_qa(
            _make_unit("em_time", "Meet at 10:30 sharp with 300 HP."),
            "Temui pukul 10:30 tepat dengan 300 HP.",
        )
        == []
    )
    em_bad = {
        i.code
        for i in check_unit_qa(
            _make_unit("em_bad", "See you soon 👨‍👩‍👧 :D!"),
            "Sampai jumpa nanti!",
        )
    }
    assert "qa_emoji_parity" in em_bad

    # 5. Corpus-level audit_hapax_legomena flags hapax 3+ consonant typos, skips valid ID/repeats.
    corpus_units = [
        _make_unit("h_bad", "Find the secret shield in xtprw dungeon."),
        _make_unit("h_rep1", "The zqwpk rune glows brightly here."),
        _make_unit("h_rep2", "Another zqwpk rune shines nearby."),
        _make_unit("h_good", "Aldricmu mengganggu struktur instruksi kompleks itu."),
        _make_unit("h_affix", "Dia menyerangkannya dengan pedangnya yang tajam."),
    ]
    corpus_trans = {
        "h_bad": "Temukan pelindung di ruang bawah tanah xtprw yang ghty.",
        "h_rep1": "Rune zqwpk bersinar terang di sini.",
        "h_rep2": "Rune zqwpk lain bersinar di dekatmu.",
        "h_good": r"\N[1] Aldricmu mengganggu struktur instruksi kompleks itu.",
        "h_id_real": "Ternyata makhluk itu menghilang saat jaringan sedang offline.",
        "h_affix": "Dia menyerangkannya dengan pedangnya yang tajam.",
    }
    corpus_units.append(
        _make_unit("h_id_real", "Apparently that creature vanished while online was offline.")
    )
    hapax_issues = audit_hapax_legomena(corpus_units, corpus_trans, style_profile=profile)
    hapax_ids = {iss.unit_id for iss in hapax_issues}
    assert "h_bad" in hapax_ids
    assert all(iss.code == "qa_hapax_consonant_anomaly" for iss in hapax_issues)
    assert "h_rep1" not in hapax_ids
    assert "h_good" not in hapax_ids
    assert "h_id_real" not in hapax_ids
    assert "h_affix" not in hapax_ids

    # Trailing emoji after exclamation mark must still compare punctuation before the emoji.
    emoji_punct_flags = {
        iss.code
        for iss in check_unit_qa(
            _make_unit("ep_emo", "Victory feast tonight! 🔥"),
            "Pesta kemenangan malam ini 🔥",
        )
    }
    assert "qa_end_punctuation_mismatch" in emoji_punct_flags


def test_qa_rulebook_expanded_forbidden_words_and_hyphen_formats() -> None:
    """Verify SFW expanded forbidden words/calques and 2-char hyphen loanword QA checks."""
    profile = GameStyleProfile(
        genre_and_tone="Modern RPG",
        glossary={"Baal": GlossaryTerm(target="Baal", mode="keep", confidence="high")},
    )
    for bad_phrase in (
        "Periksa telepon seluler milikmu.",
        "Buka pos-el sekarang juga.",
        "Cek posel masuk hari ini.",
        "Tutup aplikasi percakapan itu.",
        "Tekan tombol di papan tombol.",
        "Buka laman resmi guild sekarang.",
        "Oh tuhanku, itu mengerikan!",
        "Buka browsertku dulu sebentar.",
        "Ayo berangkat selarang juga.",
        "Aku nggak bakal sudi ikut campur.",
        "Jangan jadi orang dungu begitu.",
    ):
        u = _make_unit("fw_rb", "Check this natural RPG dialogue line right now.")
        flags = {i.code for i in check_unit_qa(u, bad_phrase, style_profile=profile)}
        assert "qa_forbidden_word" in flags, bad_phrase

    # Normal words ("halaman") and protected proper noun ("Baal") stay clean.
    assert (
        check_unit_qa(
            _make_unit("fw_ok_page", "Turn the page for Baal."),
            "Balik halaman buku ini untuk Baal.",
            style_profile=profile,
        )
        == []
    )

    for clean_non_strip in (
        "Buka HP mu dulu sekarang.",
        "Lihat HP ku di meja.",
        "Cek HP nya cepat!",
    ):
        u_eyd = _make_unit("ff_ok_nonstrip", "Check your phone message right now.")
        eyd_flags = {i.code for i in check_unit_qa(u_eyd, clean_non_strip, style_profile=profile)}
        assert "qa_forbidden_format" not in eyd_flags, clean_non_strip

    for bad_hyphen_acronym in (
        "Buka HP-mu dulu sekarang.",
        "Lihat HP-ku di meja.",
        "Cek HP-nya cepat!",
    ):
        u_bad_acro = _make_unit("ff_bad_acro", "Check your phone message right now.")
        bad_flags = {
            i.code for i in check_unit_qa(u_bad_acro, bad_hyphen_acronym, style_profile=profile)
        }
        assert "qa_forbidden_format" in bad_flags, bad_hyphen_acronym

    for bad_fmt in (
        "Sudah ku-chat dia barusan.",
        "Ayo chat-an sama dia.",
        "Kita DM-an malam ini.",
    ):
        u_fmt = _make_unit("ff_rb", "Check your phone message right now.")
        flags = {i.code for i in check_unit_qa(u_fmt, bad_fmt, style_profile=profile)}
        assert "qa_forbidden_format" in flags, bad_fmt

    assert (
        check_unit_qa(
            _make_unit("ff_ok_dup", "Walk slowly together with friends."),
            "Jalan pelan-pelan bersama teman-teman kita.",
            style_profile=profile,
        )
        == []
    )


def test_cli_ascii_banner_tty_quiet_json_and_run_bat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import io
    import sys

    import lokarpg
    from lokarpg.cli import build_ascii_banner, build_cli_header

    header_line = build_cli_header()
    assert "\n" not in header_line
    assert len(header_line) <= 76
    assert f"v{lokarpg.__version__}" in header_line

    # Compatibility helper build_ascii_banner() remains pure ASCII and intact.
    banner = build_ascii_banner()
    lines = banner.splitlines()
    assert len(lines) >= 5
    assert all(len(line) <= 72 for line in lines)
    assert all(ch == "\n" or (0x20 <= ord(ch) <= 0x7E) for ch in banner)
    assert f"v{lokarpg.__version__}" in banner

    game_root = _copy_fixture_game(tmp_path / "game")

    class _FakeTTY(io.StringIO):
        def isatty(self) -> bool:
            return True

    # 1. Interactive TTY normal command shows clean single-line header.
    tty_out = _FakeTTY()
    monkeypatch.setattr(sys, "stdout", tty_out)
    assert cli_main(["scan", str(game_root)]) == 0
    assert f"LokaRPG v{lokarpg.__version__}" in tty_out.getvalue()

    # 2. Interactive --help shows single-line header cleanly before parser help exits.
    tty_help = _FakeTTY()
    monkeypatch.setattr(sys, "stdout", tty_help)
    with pytest.raises(SystemExit) as help_exc:
        cli_main(["--help"])
    assert help_exc.value.code == 0
    assert f"LokaRPG v{lokarpg.__version__}" in tty_help.getvalue()

    # 3. --quiet / -q, --no-color, and --json suppress header/ANSI cleanly on TTY.
    tty_quiet = _FakeTTY()
    monkeypatch.setattr(sys, "stdout", tty_quiet)
    assert cli_main(["-q", "scan", str(game_root)]) == 0
    assert f"LokaRPG v{lokarpg.__version__}" not in tty_quiet.getvalue()

    tty_nocolor = _FakeTTY()
    monkeypatch.setattr(sys, "stdout", tty_nocolor)
    assert cli_main(["--no-color", "scan", str(game_root)]) == 0
    assert "\x1b[" not in tty_nocolor.getvalue()

    tty_json = _FakeTTY()
    monkeypatch.setattr(sys, "stdout", tty_json)
    assert cli_main(["scan", str(game_root), "--json"]) == 0
    json_payload = json.loads(tty_json.getvalue())
    assert json_payload["translatable_units"] >= 1

    # 4. Non-TTY piped stdout suppresses header automatically.
    assert cli_main(["scan", str(game_root)]) == 0
    assert f"LokaRPG v{lokarpg.__version__}" not in capsys.readouterr().out

    # 5. LOKARPG_NO_BANNER=1 suppresses header even on interactive TTY.
    tty_env = _FakeTTY()
    monkeypatch.setattr(sys, "stdout", tty_env)
    monkeypatch.setenv("LOKARPG_NO_BANNER", "1")
    assert cli_main(["scan", str(game_root)]) == 0
    assert f"LokaRPG v{lokarpg.__version__}" not in tty_env.getvalue()
    monkeypatch.delenv("LOKARPG_NO_BANNER", raising=False)

    # 6. run.bat stays pure ASCII, avoids giant ASCII art, and sets LOKARPG_NO_BANNER=1.
    repo_root = Path(__file__).resolve().parent.parent
    run_bat = (repo_root / "run.bat").read_text(encoding="utf-8")
    assert all(ord(ch) <= 0x7E or ch in "\r\n" for ch in run_bat)
    assert "LokaRPG - RPG Maker MV ^& MZ (EN/JP -^> ID) Localizer" in run_bat
    assert "LOKARPG_NO_BANNER=1" in run_bat


def test_export_review_xlsx_sanitizes_illegal_xml_control_chars(tmp_path: Path) -> None:
    """export_review_xlsx strips XML-illegal control chars (\\x0c/\\x08/\\x00) without crash."""
    import openpyxl

    game_root = _copy_fixture_game(tmp_path / "game")
    parsed = extract_project(inspect_project(game_root))
    target_unit = next(u for u in parsed.units if not u.protected_logic and not u.unsupported)

    out_xlsx = tmp_path / "review.xlsx"
    dirty_text = "Bisikan \x0ciLina\x0cb! \x08Teks\x00 bersih\x0b."
    written = export_review_xlsx(parsed, {target_unit.unit_id: dirty_text}, out_xlsx)
    assert written.is_file()

    wb = openpyxl.load_workbook(written, data_only=False)
    try:
        ws = wb["Review"]
        cells = [ws.cell(row=r, column=7).value for r in range(2, ws.max_row + 1)]
        matched = next(v for v in cells if isinstance(v, str) and "Bisikan" in v)
        assert "\x0c" not in matched
        assert "\x08" not in matched
        assert "\x00" not in matched
        assert "\x0b" not in matched
    finally:
        wb.close()


def test_qa_extract_prose_numbers_ignores_leetspeak_preserves_game_numbers() -> None:
    from lokarpg.core.qa import _extract_prose_numbers

    # Digits embedded strictly between letters (leetspeak) are ignored.
    assert _extract_prose_numbers("The h3ro found a sw0rd and p1rate map.") == []
    assert _extract_prose_numbers("A t3st word with c0de inside.") == []

    # Standalone numbers and prefix/suffix alphanumeric game tokens MUST be preserved.
    assert _extract_prose_numbers("Restore 50HP, pay 100G at Lv5 (x2) on v1.2.") == [
        "50",
        "100",
        "5",
        "2",
        "1.2",
    ]
    assert _extract_prose_numbers("Deal 100 damage with 3.5 multiplier.") == ["100", "3.5"]

    # End-to-end check_unit_qa: leetspeak in source translated cleanly -> no qa_lost_number.
    u_leet = _make_unit("num_leet", "The h3ro forged a legendary sw0rd today!")
    flags = {
        i.code for i in check_unit_qa(u_leet, "Pahlawan itu menempa pedang legendaris hari ini!")
    }
    assert "qa_lost_number" not in flags

    # Real game numbers like 50HP / 100G / Lv5 / x2 / v1.2 still trigger qa_lost_number if dropped.
    u_real = _make_unit("num_real", "Gain 50HP and 100G at Lv5 with x2 bonus in v1.2!")
    assert (
        check_unit_qa(
            u_real,
            "Dapatkan 50HP dan 100G di Lv5 dengan bonus x2 pada v1.2!",
        )
        == []
    )
    dropped = {
        i.code
        for i in check_unit_qa(
            u_real,
            "Dapatkan banyak nyawa dan emas dengan bonus ganda di versi baru!",
        )
    }
    assert "qa_lost_number" in dropped


def test_qa_choice_condition_leak_detects_translated_and_altered_directives() -> None:
    from lokarpg.core.qa import _check_choice_condition_leak

    # Translated MPP_ChoiceEX leaks caught case-insensitively on raw translated_text.
    u_choice = _make_unit("ch_1", "Open the vault if(s[12])", bucket="CHOICE")
    for leaked in (
        "Buka brankas jika(s[12])",
        "Buka brankas JIKA(v[4] >= 10)",
        "Buka brankas apabila(v[3] == 1)",
        "Buka brankas apabila(s[7])",
        "Buka brankas kalau(s[2])",
        "Buka brankas kalau(v[9] > 0)",
        "Buka brankas aktifkan(s[5])",
        "Buka brankas jika($gameSwitches.value(1))",
        "Buka brankas apabila($gameParty.gold() >= 50)",
    ):
        assert _check_choice_condition_leak(u_choice, leaked) is not None, leaked
        flags = {i.code for i in check_unit_qa(u_choice, leaked)}
        assert "qa_choice_condition_leak" in flags, leaked

    # Missing or altered balanced if(...)/en(...) on CHOICE bucket is flagged.
    u_en = _make_unit(
        "ch_2",
        "Unlock secret gate en($gameParty.hasItem($dataItems[3]))",
        bucket="CHOICE",
    )
    assert (
        check_unit_qa(
            u_en,
            "Buka gerbang rahasia en($gameParty.hasItem($dataItems[3]))",
        )
        == []
    )
    missing_flags = {i.code for i in check_unit_qa(u_en, "Buka gerbang rahasia")}
    assert "qa_choice_condition_leak" in missing_flags

    altered_flags = {
        i.code
        for i in check_unit_qa(
            u_en,
            "Buka gerbang rahasia en($gameParty.hasItem($dataItems[9]))",
        )
    }
    assert "qa_choice_condition_leak" in altered_flags

    # Preserved if(s[12]) on CHOICE bucket stays clean.
    assert check_unit_qa(u_choice, "Buka brankas if(s[12])") == []

    # Glued choice conditions and glued translated leaks are caught too.
    u_glued_ch = _make_unit("ch_glued", "Staffif(s[483])", bucket="CHOICE")
    assert check_unit_qa(u_glued_ch, "Stafif(s[483])") == []
    glued_leak_flags = {i.code for i in check_unit_qa(u_glued_ch, "Stafjika(s[483])")}
    assert "qa_choice_condition_leak" in glued_leak_flags
    glued_drop_flags = {i.code for i in check_unit_qa(u_glued_ch, "Staf")}
    assert "qa_choice_condition_leak" in glued_drop_flags
    glued_mut_flags = {i.code for i in check_unit_qa(u_glued_ch, "Stafif(s[999])")}
    assert "qa_choice_condition_leak" in glued_mut_flags
    assert _check_choice_condition_leak(u_glued_ch, "Stafapabila(a[1])") is not None

    # Natural prose without JS signals inside parens does not false-trigger.
    u_natural = _make_unit("ch_nat", "Ask if(someone) is inside.", bucket="CHOICE")
    assert _check_choice_condition_leak(u_natural, "Tanyakan apakah ada orang di dalam.") is None


def test_qa_glued_entity_and_broken_camelcase_merges() -> None:
    from lokarpg.core.qa import _find_glued_entities, _QAContext

    profile = GameStyleProfile(
        genre_and_tone="Fantasy RPG",
        glossary={
            "Metcalfe": GlossaryTerm(target="Metcalfe", mode="keep", confidence="high"),
            "Aldric": GlossaryTerm(target="Aldric", mode="keep", confidence="high"),
            "PlayStation": GlossaryTerm(target="PlayStation", mode="keep", confidence="high"),
        },
    )
    qa_ctx = _QAContext(("Metcalfe", "Aldric", "PlayStation", "Sam"), profile)

    # Glued non-clitic suffix on protected entities is flagged (with & without _QAContext).
    assert _find_glued_entities(
        "Metcalfe reached out his hand.",
        "Metcalfetangan itu menggapai.",
        ("Metcalfe",),
        None,
    ) == ["Metcalfetangan"]
    assert _find_glued_entities(
        "Aldric dropped his sword.",
        "Aldricpedang itu terjatuh.",
        (),
        qa_ctx,
    ) == ["Aldricpedang"]

    u_glue = _make_unit("gl_1", "Aldric lifted his heavy sword quickly!")
    glue_flags = {
        i.code
        for i in check_unit_qa(
            u_glue,
            "Aldricpedang yang berat itu diangkat cepat!",
            style_profile=profile,
            protected_terms=("Aldric",),
        )
    }
    assert "qa_glued_entity" in glue_flags

    # Valid Indonesian clitics (-ku/-mu/-nya/-lah/-kah/-pun) are NOT flagged.
    for clitic_line in (
        "Aldricku menunggu di gerbang.",
        "Aldricmu sudah datang tadi.",
        "Aldricnya pergi ke menara.",
        "Aldriclah yang menemukan peta.",
        "Aldrickah yang membuka pintu?",
        "Aldricpun ikut tersenyum lebar.",
    ):
        assert _find_glued_entities("Aldric waited at the gate.", clitic_line, (), qa_ctx) == [], (
            clitic_line
        )

    # Short 3-letter actor name "Sam" must NOT false-trigger on Indonesian words like "Sampai".
    assert _find_glued_entities("See you soon, Sam!", "Sampai jumpa, Sam!", (), qa_ctx) == []

    # Broken CamelCase merges not in source/protected are flagged; known brands in src/terms ok.
    assert _find_glued_entities(
        "The guard held Metcalfe's lantern.",
        "Penjaga memegang lenteraMetcalfe itu.",
        (),
        qa_ctx,
    ) == ["lenteraMetcalfe"]
    assert (
        _find_glued_entities(
            "Build JavaScript demos for YouTube and McDonald.",
            "Buat demo JavaScript untuk YouTube dan McDonald di PlayStation.",
            (),
            qa_ctx,
        )
        == []
    )
    # Lowercase prefix glued to capitalized entity is still flagged; standalone PascalCase is not.
    assert _find_glued_entities(
        "The hero walked outside the city.",
        "Pahlawan berjalan di luarKota itu.",
        (),
        None,
    ) == ["luarKota"]
    assert (
        _find_glued_entities(
            "Testing a standalone console name.",
            "Menguji nama konsol PlayStation di sini.",
            (),
            None,
        )
        == []
    )
    assert _find_glued_entities(
        "Watch out, Rina!",
        "Awas, RinaRina!",
        (),
        None,
    ) == ["RinaRina"]


def test_qa_digit_2_reduplication_normalizes_fullwidth_source_digits() -> None:
    """Fullwidth source digits exempt matching ASCII-2 labels without blanket-allowing targets."""
    u_stage = _make_unit("fw_stage", "STAGE２", bucket="UI_MENU")
    stage_same = check_unit_qa(
        u_stage,
        "STAGE2",
        source_lang="ja",
        only_codes=frozenset({"qa_forbidden_format"}),
    )
    assert stage_same == []

    stage_translated = check_unit_qa(
        u_stage,
        "TAHAP2",
        source_lang="ja",
        only_codes=frozenset({"qa_forbidden_format"}),
    )
    assert [i.code for i in stage_translated] == ["qa_forbidden_format"]

    u_plain = _make_unit("fw_plain", "The children are playing.", bucket="DIALOGUE")
    anak2_issues = check_unit_qa(
        u_plain,
        "anak2 sedang bermain.",
        only_codes=frozenset({"qa_forbidden_format"}),
    )
    assert [i.code for i in anak2_issues] == ["qa_forbidden_format"]

    u_non_label = _make_unit("fw_nonlabel", "Do not do that.", bucket="DIALOGUE")
    upper2_issues = check_unit_qa(
        u_non_label,
        "JANGAN2 itu jebakan.",
        only_codes=frozenset({"qa_forbidden_format"}),
    )
    assert [i.code for i in upper2_issues] == ["qa_forbidden_format"]


def test_qa_lowercase_pronoun_boundary_flags_sentence_and_speaker_allows_ellipsis() -> None:
    from lokarpg.core.qa import _find_lowercase_pronoun_boundary

    # Sentence-ending ., !, ? followed by lowercase aku/kamu -> flagged.
    assert _find_lowercase_pronoun_boundary("Baiklah. aku akan berangkat.") == [". aku"]
    assert _find_lowercase_pronoun_boundary("Tunggu! kamu mau ke mana?") == ["! kamu"]
    assert _find_lowercase_pronoun_boundary("Benarkah? aku tidak yakin.") == ["? aku"]
    assert _find_lowercase_pronoun_boundary("Aldric: aku sudah siap.") == ["Aldric: aku"]
    assert _find_lowercase_pronoun_boundary("Sir Aldric: kamu jaga pintu.") == ["Sir Aldric: kamu"]

    # Ellipsis (... or …), capitalized pronouns, commas, and non-speaker clauses are allowed.
    assert _find_lowercase_pronoun_boundary("... aku masih ragu.") == []
    assert _find_lowercase_pronoun_boundary("Tunggu... kamu jangan pergi.") == []
    assert _find_lowercase_pronoun_boundary("Tunggu… aku ikut juga.") == []
    assert _find_lowercase_pronoun_boundary("Baiklah. Aku siap. Kamu juga!") == []
    assert _find_lowercase_pronoun_boundary("Aldric: Aku sudah siap.") == []
    assert _find_lowercase_pronoun_boundary("Baiklah, aku akan ikut.") == []
    assert _find_lowercase_pronoun_boundary("Satu hal yang pasti: aku tidak takut.") == []

    # Integrated into check_unit_qa.
    u_pron = _make_unit("pr_1", "Wait! You forgot your shield.")
    flags = {i.code for i in check_unit_qa(u_pron, "Tunggu! kamu melupakan perisaimu.")}
    assert "qa_lowercase_pronoun_boundary" in flags

    u_ell = _make_unit("pr_2", "Wait... I am coming too.")
    assert check_unit_qa(u_ell, "Tunggu... aku ikut juga.") == []


def test_qa_nonverbal_interjections_exempted_in_unit_and_hapax_checks() -> None:
    from lokarpg.core.qa import _is_nonverbal_interjection

    # Pure non-verbal vocalizations without vowels are recognized.
    for vocal in (
        "Ngh♥!",
        "Nngg♥!",
        "Nnh...",
        "Nrgh...",
        "Hngh...",
        "Mmph!",
        "Ghhk!",
        "Hmph!",
        "Pfft...",
        "Brrr!",
        "Shhh!",
        "Ngh... Nnh... Mmph!",
    ):
        assert _is_nonverbal_interjection(vocal) is True, vocal

    # Real words with 'y', acronyms, titles, and gibberish consonant typos are NOT interjections.
    for non_vocal in (
        "Why?",
        "Cry!",
        "Try",
        "Shy...",
        "By",
        "My",
        "HP",
        "SP",
        "MP",
        "TP",
        "No",
        "Mr",
        "Dr",
        "NPC",
        "xtprw",
        "zqwpk",
        "50HP",
        "...",
    ):
        assert _is_nonverbal_interjection(non_vocal) is False, non_vocal

    # Exempt in check_unit_qa: no false qa_untranslated_exact / qa_still_english / qa_length_ratio.
    u_multi_nv = _make_unit("nv_1", "Ngh... Nnh... Mmph!")
    assert check_unit_qa(u_multi_nv, "Ngh... Nnh... Mmph!") == []

    # Inline speaker prefix before nonverbal vocalizations is also exempted.
    u_sp_nv = _make_unit("nv_sp", "Aldric: Ngh... Nnh... Mmph!")
    assert check_unit_qa(u_sp_nv, "Aldric: Ngh... Nnh... Mmph!") == []

    u_stretch = _make_unit("nv_2", "Ngh!")
    assert check_unit_qa(u_stretch, "Nngghhhhhhhh!") == []

    # Emoji/punctuation parity still applies to nonverbal interjections.
    u_heart = _make_unit("nv_3", "Ngh♥!")
    assert check_unit_qa(u_heart, "Ngh♥!") == []
    lost_heart = {i.code for i in check_unit_qa(u_heart, "Ngh!")}
    assert "qa_emoji_parity" in lost_heart

    # Exempt in audit_hapax_legomena while real gibberish typos remain flagged.
    units = [
        _make_unit("nv_h1", "Nngg♥!"),
        _make_unit("nv_h2", "Nrgh... step back!"),
        _make_unit("nv_h3", "Hngh... it is heavy."),
        _make_unit("nv_h4", "Mmph! Let go!"),
        _make_unit("nv_typo", "Inspect the ancient rune."),
    ]
    trans = {
        "nv_h1": "Nngg♥!",
        "nv_h2": "Nrgh... mundur sekarang!",
        "nv_h3": "Hngh... ini terlalu berat.",
        "nv_h4": "Mmph! Lepaskan tanganku!",
        "nv_typo": "Periksa simbol kuno xtprw itu.",
    }
    hapax_ids = {iss.unit_id for iss in audit_hapax_legomena(units, trans)}
    assert "nv_h1" not in hapax_ids
    assert "nv_h2" not in hapax_ids
    assert "nv_h3" not in hapax_ids
    assert "nv_h4" not in hapax_ids
    assert "nv_typo" in hapax_ids


def test_qa_deity_nya_whitelist_exempt_and_sp_loanword() -> None:
    # Exclusive deity -Nya and context-gated ambiguous stems stay clean; ungrounded -Nya flags.
    u_deity = _make_unit("deity_ok", "May His mercy and word guide your path.")
    assert check_unit_qa(u_deity, "Semoga rahmat-Nya dan firman-Nya membimbing langkahmu.") == []
    assert (
        check_unit_qa(
            _make_unit("deity_ctx_ok", "May God bless your path."),
            r"Tuhan \C[1]memberkati jalan-Nya\C[0].",
        )
        == []
    )
    ambig_no_ctx_flags = {
        i.code
        for i in check_unit_qa(
            _make_unit("deity_ambig_bad", "By his own will alone."),
            "Sesuai kehendak-Nya sendiri.",
        )
    }
    assert "qa_forbidden_format" in ambig_no_ctx_flags

    u_bad_nya = _make_unit("deity_bad", "She longed for his warm embrace tonight.")
    bad_nya_flags = {
        i.code for i in check_unit_qa(u_bad_nya, "Dia merindukan pelukan-Nya malam ini.")
    }
    assert "qa_forbidden_format" in bad_nya_flags

    u_vibes = _make_unit("deity_vibes", "The tavern atmosphere feels quite cozy.")
    vibes_flags = {i.code for i in check_unit_qa(u_vibes, "Suasana dan vibes-nya terasa hangat.")}
    assert "qa_forbidden_format" in vibes_flags

    # Whitelisted deity -Nya alongside a real hyphen loanword must still flag the loanword.
    u_mixed = _make_unit("deity_mix", "By His will, upgrade your combat skill now.")
    mixed_flags = {
        i.code
        for i in check_unit_qa(u_mixed, "Dengan kehendak-Nya, tingkatkan skill-nya sekarang.")
    }
    assert "qa_forbidden_format" in mixed_flags

    # SP is treated as a standard RPG stat loanword alongside HP/MP/TP.
    u_sp = _make_unit("sp_loan", "Restore 20 SP and 30 HP now.")
    assert check_unit_qa(u_sp, "Pulihkan 20 SP dan 30 HP sekarang.") == []


def test_qa_empty_speaker_stripping_and_sentence_level_still_english() -> None:
    """QA strips speaker prefix on DIALOGUE, catches empty body, and detects partial-EN."""
    # 1. Empty body after speaker prefix or punctuation-only output.
    u_logan = _make_unit("q_emp1", "Logan: Wait a minute.", speaker="Logan")
    flags_logan = {i.code for i in check_unit_qa(u_logan, "Logan: ...")}
    assert "qa_empty_translation" in flags_logan

    u_carter = _make_unit("q_emp2", "Legislator Carter: Hello there.", speaker="Legislator Carter")
    flags_carter = {i.code for i in check_unit_qa(u_carter, "Legislator Carter: ")}
    assert "qa_empty_translation" in flags_carter

    u_dots = _make_unit("q_emp3", "Wait a minute.")
    assert "qa_empty_translation" in {i.code for i in check_unit_qa(u_dots, "...")}

    # Source with no alphabetic body after speaker prefix should not false-trigger.
    u_src_dots = _make_unit("q_emp4", "Logan: ...", speaker="Logan")
    assert check_unit_qa(u_src_dots, "Logan: ...") == []

    # 2. Suffixed inline speaker prefix stripped before english/overlap/ratio checks.
    for uid, src, dst in (
        ("sp_a", "Guard A: I am going now.", "Guard A: Aku pergi sekarang."),
        (
            "sp_b",
            "Bathing Customer A: The water feels great.",
            "Bathing Customer A: Airnya terasa hangat.",
        ),
        ("sp_c", "Customer 1: I want a room.", "Customer 1: Aku ingin pesan kamar."),
    ):
        u_sp = _make_unit(uid, src, speaker="NARRATOR")
        assert check_unit_qa(u_sp, dst) == [], (uid, check_unit_qa(u_sp, dst))

    # 3. Multi-sentence partial-EN detection (identical sentence OR Lingua EN >= 0.85 + stop).
    u_partial_ident = _make_unit(
        "part_ident",
        "First sentence stays in English here. Second sentence translates fine.",
    )
    ident_flags = {
        i.code
        for i in check_unit_qa(
            u_partial_ident,
            "First sentence stays in English here. Kalimat kedua sudah diterjemahkan.",
            force_no_lingua=True,
        )
    }
    assert "qa_still_english" in ident_flags

    u_partial_lingua = _make_unit(
        "part_lingua",
        "Leave the chamber immediately. We should head back to town now.",
    )
    lingua_flags = {
        i.code
        for i in check_unit_qa(
            u_partial_lingua,
            "You must leave this room right away. Kita harus segera kembali ke kota sekarang.",
        )
    }
    assert "qa_still_english" in lingua_flags

    # Mixed EN/ID clause where en_stops > id_stops even if Lingua top_lang is ID.
    u_mix_stop = _make_unit(
        "mix_stop",
        "Please bring the lantern with you now. Let us hurry.",
    )
    mix_flags = {
        i.code
        for i in check_unit_qa(
            u_mix_stop,
            "You should bring the lantern with you from there, ayo cepat.",
        )
    }
    assert "qa_still_english" in mix_flags

    # 4. Zero false positives for pure Indonesian using 1-2 RPG loanwords.
    u_loan = _make_unit("loan_ok", "Use this skill to defeat the boss at level 5.")
    assert check_unit_qa(u_loan, "Gunakan Skill ini untuk mengalahkan Boss di Level 5.") == []


def test_mpp_choice_ex_excel_roundtrip_and_double_directive_rejection(tmp_path: Path) -> None:
    """End-to-end XLSX round-trip for prefix, spaced suffix, and glued MPP_ChoiceEX choices."""
    from lokarpg.core.builder import resolve_cached_translations

    game_dir = tmp_path / "mpp_game"
    data_dir = game_dir / "www" / "data"
    js_dir = game_dir / "www" / "js"
    data_dir.mkdir(parents=True)
    js_dir.mkdir(parents=True)
    (js_dir / "plugins.js").write_text(
        json.dumps(
            [{"name": "MPP_ChoiceEX", "status": True, "description": "", "parameters": {}}]
        ).join(["var $plugins = ", ";\n"]),
        encoding="utf-8",
    )
    write_mv_json(
        data_dir / "System.json",
        {
            "gameTitle": "MPP Roundtrip",
            "locale": "en_US",
            "currencyUnit": "G",
            "switches": ["", "FlagA", "FlagB"],
            "variables": ["", "VarA", "VarB", "VarC"],
            "terms": {
                "basic": ["Level", "Lv", "HP", "HP"],
                "params": ["Max HP"],
                "commands": ["Fight"],
                "messages": {},
            },
        },
    )
    write_mv_json(data_dir / "Actors.json", [None, {"id": 1, "name": "Aldric"}])
    write_mv_json(data_dir / "MapInfos.json", [None, {"id": 1, "name": "Map001"}])

    raw_choices = [
        r"\i[84]Speak with Museum Staffif(s[483])",
        "Enter en(s[1])",
        "if(s[1])Check Vault if(s[2])en(v[3]>0)",
    ]
    orig_cmd_list = [
        {"code": 102, "indent": 0, "parameters": [raw_choices, 1, 0, 2, 0]},
        {"code": 402, "indent": 0, "parameters": [0, raw_choices[0]]},
        {"code": 0, "indent": 1, "parameters": []},
        {"code": 402, "indent": 0, "parameters": [1, raw_choices[1]]},
        {"code": 0, "indent": 1, "parameters": []},
        {"code": 402, "indent": 0, "parameters": [2, raw_choices[2]]},
        {"code": 0, "indent": 1, "parameters": []},
        {"code": 404, "indent": 0, "parameters": []},
        {"code": 0, "indent": 0, "parameters": []},
    ]
    write_mv_json(
        data_dir / "Map001.json",
        {
            "displayName": "",
            "events": [None, {"id": 1, "name": "Ev", "pages": [{"list": orig_cmd_list}]}],
        },
    )

    parsed = extract_project(inspect_project(game_dir))
    assert parsed.profile.plugins.mpp_choice_ex is True
    choice_units = [u for u in parsed.units if u.bucket == "CHOICE"]
    assert [(u.choice_prefix, u.source_text, u.choice_suffix) for u in choice_units] == [
        ("", r"\i[84]Speak with Museum Staff", "if(s[483])"),
        ("", "Enter", " en(s[1])"),
        ("if(s[1])", "Check Vault", " if(s[2])en(v[3]>0)"),
    ]

    db_path = tmp_path / "mpp_cache.db"
    initial_drafts = {
        choice_units[0].unit_id: r"\i[84]Bicara dengan Staf Museum",
        choice_units[1].unit_id: "Masuk",
        choice_units[2].unit_id: "Periksa Brankas",
    }

    # 1. Export review.xlsx, verify accidental double if(...) is rejected by import_review_xlsx.
    bad_xlsx = tmp_path / "bad_review.xlsx"
    export_review_xlsx(parsed, initial_drafts, bad_xlsx)
    wb = openpyxl.load_workbook(bad_xlsx)
    try:
        ws = wb.active
        assert ws is not None
        headers = [cell.value for cell in ws[1]]
        uid_col = headers.index("unit_id") + 1
        dst_col = headers.index("translation_id") + 1
        for row_idx in range(2, ws.max_row + 1):
            uid = ws.cell(row=row_idx, column=uid_col).value
            if uid == choice_units[0].unit_id:
                ws.cell(
                    row=row_idx,
                    column=dst_col,
                    value=r"\i[84]Bicara dengan Staf Museumif(s[483])",
                )
            elif uid == choice_units[1].unit_id:
                ws.cell(row=row_idx, column=dst_col, value="Masuk en(s[1])")
            elif uid == choice_units[2].unit_id:
                ws.cell(row=row_idx, column=dst_col, value="if(s[1])Periksa Brankas")
        wb.save(bad_xlsx)
    finally:
        wb.close()

    with TranslationCache(db_path) as cache:
        rejected_imported = import_review_xlsx(bad_xlsx, cache, parsed=parsed)
    assert rejected_imported == 0

    # 2. Valid human edits in review.xlsx -> import -> resolve -> inject + patch ZIP.
    good_xlsx = tmp_path / "good_review.xlsx"
    export_review_xlsx(parsed, {}, good_xlsx)
    edited_map = {
        choice_units[0].unit_id: r"\i[84]Bicara dengan Staf Museum (Sunting)",
        choice_units[1].unit_id: "Masuk Sekarang",
        choice_units[2].unit_id: "Cek Brankas",
    }
    wb = openpyxl.load_workbook(good_xlsx)
    try:
        ws = wb.active
        assert ws is not None
        headers = [cell.value for cell in ws[1]]
        uid_col = headers.index("unit_id") + 1
        dst_col = headers.index("translation_id") + 1
        for row_idx in range(2, ws.max_row + 1):
            uid = ws.cell(row=row_idx, column=uid_col).value
            if uid in edited_map:
                ws.cell(row=row_idx, column=dst_col, value=edited_map[str(uid)])
        wb.save(good_xlsx)
    finally:
        wb.close()

    with TranslationCache(db_path) as cache:
        assert import_review_xlsx(good_xlsx, cache, parsed=parsed) == 3
        resolved, quarantined = resolve_cached_translations(parsed, cache)
    assert quarantined == []
    assert resolved == edited_map

    zip_path = tmp_path / "patch-id.zip"
    _, manifest = build_patch_zip(parsed, resolved, zip_path, translate_system=False)
    assert any(rec["file_name"] == "Map001.json" for rec in manifest["files"])

    with zipfile.ZipFile(zip_path, "r") as zf:
        patched_map = json.loads(zf.read("www/data/Map001.json").decode("utf-8"))

    patched_list = patched_map["events"][1]["pages"][0]["list"]
    expected_final = [
        r"\i[84]Bicara dengan Staf Museum (Sunting)if(s[483])",
        "Masuk Sekarang en(s[1])",
        "if(s[1])Cek Brankas if(s[2])en(v[3]>0)",
    ]
    assert patched_list[0]["parameters"][0] == expected_final
    assert patched_list[1]["parameters"][1] == expected_final[0]
    assert patched_list[3]["parameters"][1] == expected_final[1]
    assert patched_list[5]["parameters"][1] == expected_final[2]
    assert verify_structure_invariant(orig_cmd_list, patched_list).valid is True


def test_import_review_xlsx_explicit_job_id_targets_exact_job(tmp_path: Path) -> None:
    from lokarpg.core.builder import resolve_cached_translations
    from lokarpg.core.models import UnitProgressRecord

    game_root = _copy_fixture_game(tmp_path / "xlsx_job_game")
    parsed = extract_project(inspect_project(game_root))
    target_unit = next(
        u for u in parsed.units if u.bucket == "DIALOGUE" and "\\" not in u.source_text
    )

    db_path = tmp_path / "multi_job.db"
    key_a = build_cache_key(
        mode="ai_cerdas",
        provider="gemini",
        model_id="gemini-3.5-flash-lite",
        prompt_ver="v1",
        glossary_hash="ga",
        pronoun_matrix_hash="pa",
        style_guide_hash="sa",
        speaker_id=target_unit.speaker,
        context_bucket=target_unit.bucket,
        normalized_source=target_unit.source_text,
    )
    key_b = build_cache_key(
        mode="free_html",
        provider="google_free",
        model_id="clients5+gtx",
        prompt_ver="v1",
        glossary_hash="none",
        pronoun_matrix_hash="none",
        style_guide_hash="sb",
        speaker_id=target_unit.speaker,
        context_bucket=target_unit.bucket,
        normalized_source=target_unit.source_text,
    )
    with TranslationCache(db_path) as cache:
        cache.create_job(
            job_id="job-a",
            project_root=parsed.profile.project_root,
            mode="ai_cerdas",
            provider="gemini",
            model_id="gemini-3.5-flash-lite",
            config={"mode": "ai"},
            status="completed",
            total_units=1,
        )
        cache.register_job_units(
            "job-a",
            [
                UnitProgressRecord(
                    job_id="job-a",
                    unit_id=target_unit.unit_id,
                    file_name=target_unit.file_name,
                    cache_key=key_a,
                    status="translated",
                )
            ],
        )
        cache.upsert_translations(
            [
                CacheEntry(
                    cache_key=key_a,
                    source_hash=hash_source_text(target_unit.source_text),
                    context_bucket=target_unit.bucket,
                    speaker_id=target_unit.speaker,
                    mode="ai_cerdas",
                    provider="gemini",
                    model_id="gemini-3.5-flash-lite",
                    source_text=target_unit.source_text,
                    translated_text="Draf AI awal",
                    origin="ai_cerdas",
                )
            ]
        )
        # Job B is created after Job A so get_latest_job_for_project returns Job B.
        cache.create_job(
            job_id="job-b",
            project_root=parsed.profile.project_root,
            mode="free_html",
            provider="google_free",
            model_id="clients5+gtx",
            config={"mode": "free"},
            status="completed",
            total_units=1,
        )
        cache.register_job_units(
            "job-b",
            [
                UnitProgressRecord(
                    job_id="job-b",
                    unit_id=target_unit.unit_id,
                    file_name=target_unit.file_name,
                    cache_key=key_b,
                    status="translated",
                )
            ],
        )
        cache.upsert_translations(
            [
                CacheEntry(
                    cache_key=key_b,
                    source_hash=hash_source_text(target_unit.source_text),
                    context_bucket=target_unit.bucket,
                    speaker_id=target_unit.speaker,
                    mode="free_html",
                    provider="google_free",
                    model_id="clients5+gtx",
                    source_text=target_unit.source_text,
                    translated_text="Draf Gratis",
                    origin="draft_mt",
                )
            ]
        )

    xlsx_path = tmp_path / "review.xlsx"
    export_review_xlsx(parsed, {target_unit.unit_id: "Draf AI awal"}, xlsx_path)
    wb = openpyxl.load_workbook(xlsx_path)
    try:
        ws = wb.active
        assert ws is not None
        headers = [cell.value for cell in ws[1]]
        uid_col = headers.index("unit_id") + 1
        dst_col = headers.index("translation_id") + 1
        for row_idx in range(2, ws.max_row + 1):
            if ws.cell(row=row_idx, column=uid_col).value == target_unit.unit_id:
                ws.cell(row=row_idx, column=dst_col, value="Suntingan Job A")
        wb.save(xlsx_path)
    finally:
        wb.close()

    with TranslationCache(db_path) as cache:
        imported = import_review_xlsx(xlsx_path, cache, parsed=parsed, job_id="job-a")
        assert imported == 1
        entry_a = cache.get_translation(key_a)
        assert entry_a is not None
        assert entry_a.origin != "human_edit"
        assert entry_a.translated_text == "Draf AI awal"
        resolved_a, _ = resolve_cached_translations(parsed, cache, job_id="job-a")
        assert resolved_a[target_unit.unit_id] == "Suntingan Job A"


def test_cli_hybrid_mode_routing_and_pause_resume_cross_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import asyncio

    from lokarpg.translators.free_google import FreeGoogleTranslator

    game_root = _copy_fixture_game(tmp_path / "cli_hybrid_game")
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaCliHybridSecret12345")
    db_path = tmp_path / "hybrid_cli.db"
    stats_seen = {"free_calls": 0, "ai_calls": 0, "profiler_calls": 0}
    free_lane_done = asyncio.Event()
    orig_free_translate_batch = FreeGoogleTranslator.translate_batch

    async def _tracked_free_translate_batch(
        self: FreeGoogleTranslator, *args: object, **kwargs: object
    ) -> object:
        try:
            return await orig_free_translate_batch(self, *args, **kwargs)
        finally:
            free_lane_done.set()

    async def hybrid_pause_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host in {"clients5.google.com", "translate.googleapis.com"}:
            stats_seen["free_calls"] += 1
            queries = parse_qs(request.content.decode("utf-8"))["q"]
            return httpx.Response(200, json=[f"Gratis: {q}" for q in queries])
        body = json.loads(request.content.decode("utf-8"))
        sys_text = body.get("systemInstruction", {}).get("parts", [{}])[0].get("text", "")
        if "localization director" in sys_text:
            stats_seen["profiler_calls"] += 1
            payload = {
                "genre_and_tone": "Fantasi Netral",
                "pronoun_entries": [],
                "glossary_entries": [],
            }
            return httpx.Response(
                200,
                json={"candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}}]},
            )
        await asyncio.wait_for(free_lane_done.wait(), timeout=10.0)
        stats_seen["ai_calls"] += 1
        return httpx.Response(402, json={"error": {"message": "Payment required"}})

    with monkeypatch.context() as mp:
        mp.setattr(FreeGoogleTranslator, "translate_batch", _tracked_free_translate_batch)
        rc_pause = cli_main(
            [
                "translate",
                str(game_root),
                "--mode",
                "hybrid",
                "--provider",
                "gemini",
                "--register",
                "santai",
                "--db",
                str(db_path),
            ],
            transport=httpx.MockTransport(hybrid_pause_handler),
        )
    assert rc_pause == 1
    captured = capsys.readouterr()
    combined_out = captured.out + captured.err
    assert "--resume" in combined_out
    assert "--mode free" in combined_out
    assert stats_seen["free_calls"] >= 1
    assert stats_seen["profiler_calls"] == 1
    assert stats_seen["ai_calls"] >= 1

    with TranslationCache(db_path) as cache:
        job = cache.get_latest_job_for_project(game_root)
        assert job is not None
        assert job.status == "paused"
        assert job.mode == "hybrid"
        prog = cache.list_job_progress(job.job_id)
        translated_rows = [r for r in prog if r.status == "translated"]
        pending_rows = [r for r in prog if r.status == "pending"]
        assert translated_rows
        assert pending_rows
        free_keys_before = {r.unit_id: r.cache_key for r in translated_rows}
        paused_job_id = job.job_id

    # Cross-mode resume from CLI to free mode must translate ONLY pending units.
    resumed_free_queries: list[str] = []

    def resume_free_handler(request: httpx.Request) -> httpx.Response:
        queries = parse_qs(request.content.decode("utf-8"))["q"]
        resumed_free_queries.extend(queries)
        return httpx.Response(200, json=[f"Lanjut: {q}" for q in queries])

    rc_resume = cli_main(
        [
            "translate",
            str(game_root),
            "--resume",
            paused_job_id,
            "--mode",
            "free",
            "--register",
            "santai",
            "--db",
            str(db_path),
        ],
        transport=httpx.MockTransport(resume_free_handler),
    )
    assert rc_resume == 0
    assert len(resumed_free_queries) >= 1
    assert len(resumed_free_queries) < len(prog)

    with TranslationCache(db_path) as cache:
        resumed_job = cache.get_job(paused_job_id)
        assert resumed_job is not None
        assert resumed_job.status == "completed"
        assert cache.get_resumable_units(paused_job_id) == ()
        prog_after = cache.get_unit_progress_map(paused_job_id)
        for uid, old_key in free_keys_before.items():
            assert prog_after[uid].cache_key == old_key


def _create_multi_event_game(game_root: Path) -> Path:
    _copy_fixture_game(game_root)
    data_dir = game_root / "www" / "data"

    map2 = {
        "displayName": "North Gate",
        "events": [
            None,
            {
                "id": 1,
                "name": "Guard",
                "pages": [
                    {
                        "list": [
                            {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                            {"code": 401, "indent": 0, "parameters": ["Halt, traveler!"]},
                            {"code": 102, "indent": 0, "parameters": [["Enter", "Leave"], 1]},
                            {"code": 402, "indent": 0, "parameters": [0, "Enter"]},
                            {"code": 0, "indent": 0, "parameters": []},
                            {"code": 402, "indent": 0, "parameters": [1, "Leave"]},
                            {"code": 0, "indent": 0, "parameters": []},
                            {"code": 404, "indent": 0, "parameters": []},
                            {"code": 0, "indent": 0, "parameters": []},
                        ]
                    }
                ],
            },
        ],
    }
    write_mv_json(data_dir / "Map002.json", map2)

    common_events = [
        None,
        {
            "id": 1,
            "name": "Camp",
            "list": [
                {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                {"code": 401, "indent": 0, "parameters": ["Resting at the camp."]},
                {"code": 0, "indent": 0, "parameters": []},
            ],
        },
    ]
    write_mv_json(data_dir / "CommonEvents.json", common_events)

    troops = [
        None,
        {
            "id": 1,
            "name": "SlimePack",
            "pages": [
                {
                    "list": [
                        {"code": 105, "indent": 0, "parameters": [2, False]},
                        {"code": 405, "indent": 0, "parameters": ["A wild slime appears!"]},
                        {"code": 0, "indent": 0, "parameters": []},
                    ]
                }
            ],
        },
    ]
    write_mv_json(data_dir / "Troops.json", troops)
    return game_root


def test_build_patch_zip_reads_each_modified_event_file_once_and_matches_checksums(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import lokarpg.core.builder as builder_mod
    import lokarpg.engines.rm_json.parser as parser_mod

    game_root = _create_multi_event_game(tmp_path / "multi_game")
    profile = inspect_project(game_root)
    parsed = extract_project(profile)

    translations: dict[str, str] = {}
    for unit in parsed.units:
        if unit.protected_logic or unit.unsupported:
            continue
        if unit.bucket == "DISPLAY_NAME":
            translations[unit.unit_id] = f"Gerbang {unit.source_text}"
        elif unit.bucket == "CHOICE":
            translations[unit.unit_id] = f"Pilih {unit.source_text}"
        else:
            translations[unit.unit_id] = f"Terjemahan: {unit.source_text}"

    # Build reference disk output independently before spying on read_mv_json.
    ref_dir = tmp_path / "ref_data"
    ref_dir.mkdir(parents=True)
    plan = apply_layout(parsed, translations, force_fallback_font=True)
    inject_project(
        parsed,
        plan.translations,
        output_data_dir=ref_dir,
        translate_system=True,
        paginated_blocks=plan.paginated_blocks,
    )

    read_counts: dict[str, int] = {}
    real_read_mv_json = read_mv_json

    def spy_read_mv_json(path: Path, **kwargs: object) -> object:
        name = Path(path).name
        read_counts[name] = read_counts.get(name, 0) + 1
        return real_read_mv_json(path, **kwargs)

    monkeypatch.setattr(parser_mod, "read_mv_json", spy_read_mv_json)
    monkeypatch.setattr(builder_mod, "read_mv_json", spy_read_mv_json)

    out_zip = tmp_path / "dist" / "patch-id.zip"
    zip_path, manifest = build_patch_zip(
        parsed,
        translations,
        out_zip,
        force_fallback_font=True,
    )

    for modified_event_file in ("Map001.json", "Map002.json", "CommonEvents.json", "Troops.json"):
        assert read_counts.get(modified_event_file, 0) <= 1

    file_names = [entry["file_name"] for entry in manifest["files"]]
    assert file_names == sorted(file_names)
    assert set(file_names) >= {
        "CommonEvents.json",
        "Map001.json",
        "Map002.json",
        "System.json",
        "Troops.json",
    }

    with zipfile.ZipFile(zip_path, "r") as zf:
        z_manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        assert z_manifest["files"] == manifest["files"]
        for entry in manifest["files"]:
            fname = entry["file_name"]
            ref_bytes = (ref_dir / fname).read_bytes()
            zip_bytes = zf.read(entry["archive_path"])
            assert zip_bytes == ref_bytes
            assert entry["bytes_size"] == len(ref_bytes)
            assert entry["patched_sha256"] == builder_mod._sha256_bytes(ref_bytes)


def test_build_patch_zip_in_memory_invariant_catches_tampering_identically(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import lokarpg.core.builder as builder_mod
    import lokarpg.engines.rm_json.parser as parser_mod

    game_root = _create_multi_event_game(tmp_path / "tamper_game")
    profile = inspect_project(game_root)
    parsed = extract_project(profile)
    translations = {
        u.unit_id: f"Terjemahan: {u.source_text}"
        for u in parsed.units
        if not u.protected_logic and not u.unsupported
    }

    # 1. End-to-end build_patch_zip detects structural mismatch in memory when lines vanish.
    monkeypatch.setattr(parser_mod, "_resolve_line_replacement", lambda _t: [])
    with pytest.raises(OutputBuildError, match="Structure check failed"):
        build_patch_zip(
            parsed,
            translations,
            tmp_path / "bad_patch.zip",
            force_fallback_font=True,
        )
    monkeypatch.undo()

    # 2. End-to-end build_patch_zip detects in-place 102/402 choice desync on captured data.
    real_inject = builder_mod.inject_project

    def desync_inject(*args: object, **kwargs: object) -> object:
        res = real_inject(*args, **kwargs)  # type: ignore[arg-type]
        captured = kwargs.get("capture_injected")
        if isinstance(captured, dict) and "Map002.json" in captured:
            captured["Map002.json"].patched_data["events"][1]["pages"][0]["list"][2]["parameters"][
                0
            ][0] = "DESYNCED_CHOICE"
        return res

    monkeypatch.setattr(builder_mod, "inject_project", desync_inject)
    with pytest.raises(OutputBuildError, match="choice_402_label_desync"):
        build_patch_zip(
            parsed,
            translations,
            tmp_path / "desync_patch.zip",
            force_fallback_font=True,
        )
    monkeypatch.undo()

    # 3. Direct _verify_event_data_invariants matches _verify_event_file_invariants identically.
    data_dir = game_root / "www" / "data"
    for fname, tamper_fn in (
        ("Map002.json", lambda d: d["events"].append(None)),
        ("Map002.json", lambda d: d["events"][1]["pages"].append({"list": []})),
        (
            "Map002.json",
            lambda d: (
                d["events"][1]["pages"][0]["list"][2]["parameters"][0].__setitem__(0, "X") or None
            ),
        ),
        ("CommonEvents.json", lambda d: d.append(None)),
        (
            "CommonEvents.json",
            lambda d: d[1]["list"].insert(0, {"code": 117, "indent": 0, "parameters": [1]}),
        ),
        ("Troops.json", lambda d: d.append(None)),
        ("Troops.json", lambda d: d[1]["pages"].append({"list": []})),
    ):
        orig_path = data_dir / fname
        orig_data = read_mv_json(orig_path)
        bad_data = json.loads(json.dumps(orig_data))
        tamper_fn(bad_data)
        bad_path = tmp_path / f"bad_{fname}"
        write_mv_json(bad_path, bad_data)

        with pytest.raises(OutputBuildError) as file_exc:
            _verify_event_file_invariants(orig_path, bad_path, fname)
        with pytest.raises(OutputBuildError) as mem_exc:
            _verify_event_data_invariants(orig_data, bad_data, fname)
        assert str(mem_exc.value) == str(file_exc.value)


def test_build_patch_zip_handles_orig_102_402_desync_and_anomalies(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import lokarpg.core.builder as builder_mod

    # Case 1: orig 102/402 desync healed when choice is translated.
    game_heal = _create_multi_event_game(tmp_path / "heal_game")
    ce_path_heal = game_heal / "www" / "data" / "CommonEvents.json"
    ce_heal = [
        None,
        {
            "id": 1,
            "name": "DoorChoice",
            "list": [
                {"code": 102, "indent": 0, "parameters": [["Open Door", "Leave"], 1, 0, 2, 0]},
                {"code": 402, "indent": 0, "parameters": [0, "Old Door Label"]},
                {"code": 0, "indent": 1, "parameters": []},
                {"code": 402, "indent": 0, "parameters": [1, "Leave"]},
                {"code": 0, "indent": 1, "parameters": []},
                {"code": 404, "indent": 0, "parameters": []},
                {"code": 0, "indent": 0, "parameters": []},
            ],
        },
    ]
    write_mv_json(ce_path_heal, ce_heal)
    parsed_heal = extract_project(inspect_project(game_heal))
    translations_heal = {
        u.unit_id: (
            "Buka Pintu"
            if u.source_text == "Open Door"
            else ("Pergi" if u.source_text == "Leave" else f"ID: {u.source_text}")
        )
        for u in parsed_heal.units
        if not u.protected_logic and not u.unsupported
    }
    zip_heal = tmp_path / "heal.zip"
    with caplog.at_level("WARNING"):
        build_patch_zip(
            parsed_heal,
            translations_heal,
            zip_heal,
            force_fallback_font=True,
        )
    assert "choice_402_label_desync" in caplog.text
    with zipfile.ZipFile(zip_heal, "r") as zf:
        patched_ce = json.loads(zf.read("www/data/CommonEvents.json").decode("utf-8"))
    assert patched_ce[1]["list"][0]["parameters"][0] == ["Buka Pintu", "Pergi"]
    assert patched_ce[1]["list"][1]["parameters"][1] == "Buka Pintu"

    # Case 2: CommonEvents[1] translated + CommonEvents[2] untouched orig desync -> ZIP/XLSX ok.
    game_untouched = _create_multi_event_game(tmp_path / "untouched_game")
    ce_path_untouched = game_untouched / "www" / "data" / "CommonEvents.json"
    ce_untouched = [
        None,
        {
            "id": 1,
            "name": "Camp",
            "list": [
                {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                {"code": 401, "indent": 0, "parameters": ["Resting at the camp."]},
                {"code": 0, "indent": 0, "parameters": []},
            ],
        },
        {
            "id": 2,
            "name": "LegacyChoice",
            "list": [
                {"code": 102, "indent": 0, "parameters": [["Open Door", "Leave"], 1, 0, 2, 0]},
                {"code": 402, "indent": 0, "parameters": [0, "Old Door Label"]},
                {"code": 0, "indent": 1, "parameters": []},
                {"code": 402, "indent": 0, "parameters": [1, "Leave"]},
                {"code": 0, "indent": 1, "parameters": []},
                {"code": 404, "indent": 0, "parameters": []},
                {"code": 0, "indent": 0, "parameters": []},
            ],
        },
    ]
    write_mv_json(ce_path_untouched, ce_untouched)
    parsed_untouched = extract_project(inspect_project(game_untouched))
    translations_untouched = {
        u.unit_id: f"Terjemahan: {u.source_text}"
        for u in parsed_untouched.units
        if not u.protected_logic and not u.unsupported and "ce2" not in u.unit_id
    }
    zip_untouched = tmp_path / "untouched.zip"
    xlsx_untouched = tmp_path / "review.xlsx"
    build_patch_zip(
        parsed_untouched,
        translations_untouched,
        zip_untouched,
        force_fallback_font=True,
    )
    export_review_xlsx(parsed_untouched, translations_untouched, xlsx_untouched)
    assert zip_untouched.is_file()
    assert xlsx_untouched.is_file()

    # Case 3: pagination shifts command indices before untouched orig desynced 102/402.
    game_shift = _create_multi_event_game(tmp_path / "shift_game")
    ce_path_shift = game_shift / "www" / "data" / "CommonEvents.json"
    ce_shift = [
        None,
        {
            "id": 1,
            "name": "PaginatedThenUntouchedChoice",
            "list": [
                {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                {
                    "code": 401,
                    "indent": 0,
                    "parameters": [
                        (
                            "This long sentence wraps across more than four lines inside the RPG "
                            "Maker message box so pagination adds a second page header and shifts "
                            "all command indices below it cleanly during build."
                        )
                    ],
                },
                {"code": 102, "indent": 0, "parameters": [["Open Door", "Leave"], 1, 0, 2, 0]},
                {"code": 402, "indent": 0, "parameters": [0, "Old Door Label"]},
                {"code": 0, "indent": 1, "parameters": []},
                {"code": 402, "indent": 0, "parameters": [1, "Leave"]},
                {"code": 0, "indent": 1, "parameters": []},
                {"code": 404, "indent": 0, "parameters": []},
                {"code": 0, "indent": 0, "parameters": []},
            ],
        },
    ]
    write_mv_json(ce_path_shift, ce_shift)
    parsed_shift = extract_project(inspect_project(game_shift))
    translations_shift = {
        u.unit_id: (
            "Kalimat panjang ini sengaja dibuat lebih dari empat baris agar sistem paginasi "
            "membuat halaman dialog kedua dan menggeser seluruh indeks perintah di bawahnya "
            "secara otomatis saat proses build patch berjalan. Tambahan baris kelima agar "
            "pasti terpecah menjadi dua kotak dialog RPG Maker MV."
        )
        for u in parsed_shift.units
        if not u.protected_logic
        and not u.unsupported
        and u.file_name == "CommonEvents.json"
        and u.bucket == "DIALOGUE"
    }
    zip_shift = tmp_path / "shift.zip"
    build_patch_zip(
        parsed_shift,
        translations_shift,
        zip_shift,
        force_fallback_font=True,
    )
    assert zip_shift.is_file()
    with zipfile.ZipFile(zip_shift, "r") as zf:
        shifted_ce = json.loads(zf.read("www/data/CommonEvents.json").decode("utf-8"))
    cmd_codes = [c["code"] for c in shifted_ce[1]["list"]]
    assert cmd_codes.count(101) >= 2
    assert cmd_codes.index(102) > 2

    # Case 4: other untouched [orig] anomalies in CommonEvents.json do not fail build_patch_zip.
    game_other = _create_multi_event_game(tmp_path / "other_anom_game")
    ce_path_other = game_other / "www" / "data" / "CommonEvents.json"
    ce_other = [
        None,
        {
            "id": 1,
            "name": "CleanTranslated",
            "list": [
                {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                {"code": 401, "indent": 0, "parameters": ["Hello village."]},
                {"code": 0, "indent": 0, "parameters": []},
            ],
        },
        {
            "id": 2,
            "name": "UntouchedAnomalies",
            "list": [
                {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                {"code": 401, "indent": 1, "parameters": ["Drifted indent line."]},
                {"code": 102, "indent": 0, "parameters": [["Yes"], 0]},
                {"code": 402, "indent": 0, "parameters": [0]},
                {"code": 404, "indent": 0, "parameters": []},
                {"code": 105, "indent": 0, "parameters": [2, False]},
                {"code": 405, "indent": 0, "parameters": [999]},
                {"code": 0, "indent": 0, "parameters": []},
            ],
        },
    ]
    write_mv_json(ce_path_other, ce_other)
    parsed_other = extract_project(inspect_project(game_other))
    translations_other = {
        u.unit_id: f"Terjemahan: {u.source_text}"
        for u in parsed_other.units
        if not u.protected_logic and not u.unsupported and "ce2" not in u.unit_id
    }
    zip_other = tmp_path / "other.zip"
    build_patch_zip(
        parsed_other,
        translations_other,
        zip_other,
        force_fallback_font=True,
    )
    assert zip_other.is_file()

    # Case 5: orig desynced, then patched changes 102 without updating 402 -> must fail.
    real_inject = builder_mod.inject_project

    def broken_choice_inject(*args: object, **kwargs: object) -> object:
        res = real_inject(*args, **kwargs)  # type: ignore[arg-type]
        captured = kwargs.get("capture_injected")
        if isinstance(captured, dict) and "CommonEvents.json" in captured:
            ce_patched = captured["CommonEvents.json"].patched_data
            ce_patched[1]["list"][1]["parameters"][1] = "Old Door Label"
        return res

    monkeypatch.setattr(builder_mod, "inject_project", broken_choice_inject)
    with pytest.raises(OutputBuildError, match="choice_402_label_desync"):
        build_patch_zip(
            parsed_heal,
            translations_heal,
            tmp_path / "must_fail.zip",
            force_fallback_font=True,
        )


def test_verify_event_invariants_aggregates_non_fatal_warnings_per_file(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    game_root = _create_multi_event_game(tmp_path / "many_anom_game")
    ce_path = game_root / "www" / "data" / "CommonEvents.json"
    ce_data = [
        None,
        {
            "id": 1,
            "name": "TranslatedEvent",
            "list": [
                {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                {"code": 401, "indent": 0, "parameters": ["Welcome to the guild."]},
                {"code": 0, "indent": 0, "parameters": []},
            ],
        },
    ]
    for ev_id in (2, 3, 4):
        ce_data.append(
            {
                "id": ev_id,
                "name": f"LegacyChoice{ev_id}",
                "list": [
                    {"code": 102, "indent": 0, "parameters": [["Open", "Close"], 1, 0, 2, 0]},
                    {"code": 402, "indent": 0, "parameters": [0, f"OldLabel{ev_id}"]},
                    {"code": 0, "indent": 1, "parameters": []},
                    {"code": 402, "indent": 0, "parameters": [1, "Close"]},
                    {"code": 0, "indent": 1, "parameters": []},
                    {"code": 404, "indent": 0, "parameters": []},
                    {"code": 0, "indent": 0, "parameters": []},
                ],
            }
        )
    write_mv_json(ce_path, ce_data)

    parsed = extract_project(inspect_project(game_root))
    translations = {
        u.unit_id: f"Terjemahan: {u.source_text}"
        for u in parsed.units
        if not u.protected_logic
        and not u.unsupported
        and u.file_name == "CommonEvents.json"
        and "ce1" in u.unit_id
    }

    zip_out = tmp_path / "many_anom.zip"
    with caplog.at_level(logging.DEBUG, logger="lokarpg.core.builder"):
        build_patch_zip(
            parsed,
            translations,
            zip_out,
            force_fallback_font=True,
        )
    assert zip_out.is_file()

    builder_warnings = [
        r
        for r in caplog.records
        if r.name == "lokarpg.core.builder" and r.levelno == logging.WARNING
    ]
    builder_debugs = [
        r
        for r in caplog.records
        if r.name == "lokarpg.core.builder"
        and r.levelno == logging.DEBUG
        and "choice_402_label_desync" in r.getMessage()
    ]
    assert len(builder_warnings) == 1
    summary_msg = builder_warnings[0].getMessage()
    assert "CommonEvents.json" in summary_msg
    assert "3" in summary_msg
    assert "commonEvents[2]" in summary_msg
    assert "choice_402_label_desync" in summary_msg
    assert len(builder_debugs) == 3
    debug_text = "\n".join(r.getMessage() for r in builder_debugs)
    for idx in (2, 3, 4):
        assert f"commonEvents[{idx}]" in debug_text

    # Direct file-based check must behave identically.
    patched_path = tmp_path / "patched_ce.json"
    patched_ce = json.loads(json.dumps(ce_data))
    patched_ce[1]["list"][1]["parameters"][0] = "Selamat datang di guild."
    write_mv_json(patched_path, patched_ce)
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="lokarpg.core.builder"):
        _verify_event_file_invariants(ce_path, patched_path, "CommonEvents.json")

    file_warnings = [
        r
        for r in caplog.records
        if r.name == "lokarpg.core.builder" and r.levelno == logging.WARNING
    ]
    file_debugs = [
        r
        for r in caplog.records
        if r.name == "lokarpg.core.builder"
        and r.levelno == logging.DEBUG
        and "choice_402_label_desync" in r.getMessage()
    ]
    assert len(file_warnings) == 1
    assert "3" in file_warnings[0].getMessage()
    assert len(file_debugs) == 3


def _make_synthetic_parsed(units: tuple[TextUnit, ...]) -> ParsedProject:
    profile = ProjectProfile(
        project_root=Path("."),
        app_root=Path("."),
        data_dir=Path("."),
        game_title="Synthetic Quest",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(),
    )
    return ParsedProject(
        profile=profile,
        logic_scan=LogicScanReport(),
        units=units,
    )


def test_qa_tag_leak_flags_leaked_and_allows_legitimate_escapes_and_math() -> None:
    """QA emits qa_tag_leak on leaked/unexpected tags even for skipped/short units."""
    leak_cases = (
        ("tl_1", "Visit the guild hall.", "Kunjungi <T0>.", "DIALOGUE", "NARRATOR"),
        (
            "tl_2",
            "Inspector Bramwell: Follow me.",
            "<T0:Inspector Bramwell>: Ikuti aku.",
            "DIALOGUE",
            "Inspector Bramwell",
        ),
        ("tl_3", "Visit the Sun Gallery.", "Kunjungi <T*Sun Gallery>.", "DIALOGUE", "NARRATOR"),
        (
            "tl_4",
            "Use Iron Gauntlet now!",
            "Gunakan <T*>Iron Gauntlet</T*> sekarang!",
            "DIALOGUE",
            "NARRATOR",
        ),
        ("tl_5", "Hello traveler.", "Halo <N1>.", "DIALOGUE", "NARRATOR"),
        ("tl_6", "Watch out!", "<C2>Awas!", "DIALOGUE", "NARRATOR"),
        ("tl_7", "Talk to the guard.", "Bicara pada <T0", "DIALOGUE", "NARRATOR"),
        ("tl_8", "Visit the gallery.", "Kunjungi <T*Art", "DIALOGUE", "NARRATOR"),
        ("tl_9", "Talk to the hero.", "Bicara pada <em>pahlawan</em>.", "DIALOGUE", "NARRATOR"),
        ("tl_skip_dots", "...", "...<T0>", "DIALOGUE", "NARRATOR"),
        ("tl_skip_esc", r"\N[1]!!!", r"\N[1]!!! <N1>", "DIALOGUE", "NARRATOR"),
        ("tl_skip_sp", "Logan: ...", "Logan: ... <note>", "DIALOGUE", "Logan"),
        ("tl_short", "Go", "<T0> Pergi", "CHOICE", "NARRATOR"),
    )
    for uid, src, dst, bucket, speaker in leak_cases:
        unit = _make_unit(uid, src, bucket=bucket, speaker=speaker)
        flags = {i.code for i in check_unit_qa(unit, dst, force_no_lingua=True)}
        assert "qa_tag_leak" in flags, (uid, src, dst, flags)

    clean_cases = (
        (
            "ok_1",
            "<b>Caution!</b> <WordWrap>Line one<br>Line two</WordWrap>",
            "<b>Hati-hati!</b> <WordWrap>Baris satu<br>Baris dua</WordWrap>",
        ),
        ("ok_2", "Ensure x < 5 and y > 3.", "Pastikan x < 5 dan y > 3."),
        ("ok_3", "I <3 this village!", "Aku <3 desa ini!"),
        ("ok_4", "Press <Action> to continue.", "Tekan <Action> untuk lanjut."),
    )
    for uid, src, dst in clean_cases:
        unit = _make_unit(uid, src)
        assert check_unit_qa(unit, dst, force_no_lingua=True) == [], (uid, src, dst)

    u_run = _make_unit("run_leak", "Go", bucket="CHOICE")
    report = run_qa(
        _make_synthetic_parsed((u_run,)),
        {"run_leak": "<T0> Pergi"},
        force_no_lingua=True,
    )
    assert "qa_tag_leak" in report.unit_flags.get("run_leak", ())
    assert report.flag_counts.get("qa_tag_leak") == 1


def test_qa_glossary_ignores_locked_speaker_prefix_but_enforces_body() -> None:
    """Glossary QA inspects dialogue body instead of locked English Speaker: prefix."""
    profile = GameStyleProfile(
        genre_and_tone="Mystery RPG",
        glossary={
            "Inspector": GlossaryTerm(target="Inspektur", mode="translate", confidence="high"),
            "Bramwell": GlossaryTerm(target="Bramwell", mode="keep", confidence="high"),
            "sword": GlossaryTerm(target="pedang", mode="translate", confidence="high"),
        },
    )

    u_narr = _make_unit("sp_narr", "Inspector Bramwell: Follow me.", speaker="NARRATOR")
    u_named = _make_unit("sp_named", "Inspector Bramwell: Follow me.", speaker="Inspector Bramwell")
    u_body_ok = _make_unit(
        "sp_body_ok",
        "Inspector Bramwell: Tell the inspector about the sword.",
        speaker="Inspector Bramwell",
    )
    u_body_bad = _make_unit(
        "sp_body_bad",
        "Inspector Bramwell: Tell the inspector about the sword.",
        speaker="Inspector Bramwell",
    )
    u_keep_drop = _make_unit(
        "sp_keep_drop",
        "Bramwell: Ask Bramwell later.",
        speaker="Bramwell",
    )
    u_keep_ok = _make_unit(
        "sp_keep_ok",
        "Bramwell: Ask Bramwell later.",
        speaker="Bramwell",
    )
    u_caps_body = _make_unit(
        "sp_caps",
        "Bramwell: DRAW THE SWORD!",
        speaker="Bramwell",
    )

    # Fallback style_profile path (without _qa_context).
    assert (
        check_unit_qa(
            u_narr,
            "Inspector Bramwell: Ikuti aku.",
            style_profile=profile,
            force_no_lingua=True,
        )
        == []
    )
    assert (
        check_unit_qa(
            u_named,
            "Inspector Bramwell: Ikuti aku.",
            style_profile=profile,
            force_no_lingua=True,
        )
        == []
    )
    assert (
        check_unit_qa(
            u_body_ok,
            "Inspector Bramwell: Beri tahu inspektur tentang pedang itu.",
            style_profile=profile,
            force_no_lingua=True,
        )
        == []
    )
    assert "qa_glossary_mismatch" in {
        i.code
        for i in check_unit_qa(
            u_body_bad,
            "Inspector Bramwell: Beri tahu petugas tentang senjata itu.",
            style_profile=profile,
            force_no_lingua=True,
        )
    }
    assert "qa_glossary_mismatch" in {
        i.code
        for i in check_unit_qa(
            u_keep_drop,
            "Bramwell: Tanya dia nanti.",
            style_profile=profile,
            force_no_lingua=True,
        )
    }
    assert (
        check_unit_qa(
            u_keep_ok,
            "Bramwell: Tanya Bramwell nanti.",
            style_profile=profile,
            force_no_lingua=True,
        )
        == []
    )
    assert (
        check_unit_qa(
            u_caps_body,
            "Bramwell: CABUT PEDANG ITU!",
            style_profile=profile,
            force_no_lingua=True,
        )
        == []
    )

    # _qa_context path via run_qa.
    parsed = _make_synthetic_parsed(
        (u_narr, u_named, u_body_ok, u_body_bad, u_keep_drop, u_keep_ok, u_caps_body)
    )
    report = run_qa(
        parsed,
        {
            "sp_narr": "Inspector Bramwell: Ikuti aku.",
            "sp_named": "Inspector Bramwell: Ikuti aku.",
            "sp_body_ok": "Inspector Bramwell: Beri tahu inspektur tentang pedang itu.",
            "sp_body_bad": "Inspector Bramwell: Beri tahu petugas tentang senjata itu.",
            "sp_keep_drop": "Bramwell: Tanya dia nanti.",
            "sp_keep_ok": "Bramwell: Tanya Bramwell nanti.",
            "sp_caps": "Bramwell: CABUT PEDANG ITU!",
        },
        style_profile=profile,
        force_no_lingua=True,
    )
    assert "sp_narr" not in report.unit_flags
    assert "sp_named" not in report.unit_flags
    assert "sp_body_ok" not in report.unit_flags
    assert "sp_keep_ok" not in report.unit_flags
    assert "sp_caps" not in report.unit_flags
    assert "qa_glossary_mismatch" in report.unit_flags.get("sp_body_bad", ())
    assert "qa_glossary_mismatch" in report.unit_flags.get("sp_keep_drop", ())


def test_qa_expressive_vocalizations_and_repetition_guards() -> None:
    """Expressive vocalizations avoid false English/repetition flags while catching leaks/spam."""
    clean_cases = (
        (
            "voc_1",
            "Haah, haah, haah, haah... Phew......",
            "Haah, haah, haah, haah... Huft......",
            "NARRATOR",
        ),
        (
            "voc_2",
            "Haa... haa... haah......",
            "Haa... haa... haah......",
            "NARRATOR",
        ),
        (
            "voc_3",
            "Aldric: H-haah... Phew......",
            "Aldric: H-haah... Huft......",
            "Aldric",
        ),
        (
            "voc_4",
            "Haah, haah, haah, haah, haah...",
            "Haah, haah, haah, haah, haah...",
            "NARRATOR",
        ),
    )
    for uid, src, dst, speaker in clean_cases:
        unit = _make_unit(uid, src, speaker=speaker)
        assert check_unit_qa(unit, dst) == [], (uid, src, dst)

    u_spam = _make_unit("voc_rep", "Ugh...")
    spam_flags = {i.code for i in check_unit_qa(u_spam, "Ugh ugh ugh ugh ugh ugh...")}
    assert "qa_repetition" in spam_flags

    u_leak = _make_unit("voc_leak", "Ugh...")
    leak_flags = {i.code for i in check_unit_qa(u_leak, "Ugh... <T0>")}
    assert "qa_tag_leak" in leak_flags

    units = tuple(_make_unit(uid, src, speaker=sp) for uid, src, _, sp in clean_cases) + (
        u_spam,
        u_leak,
    )
    translations = {uid: dst for uid, _, dst, _ in clean_cases}
    translations["voc_rep"] = "Ugh ugh ugh ugh ugh ugh..."
    translations["voc_leak"] = "Ugh... <T0>"
    report = run_qa(_make_synthetic_parsed(units), translations)
    for uid, _, _, _ in clean_cases:
        assert uid not in report.unit_flags
    assert "qa_repetition" in report.unit_flags.get("voc_rep", ())
    assert "qa_tag_leak" in report.unit_flags.get("voc_leak", ())


def test_qa_v032_sfw_forbidden_words_contextual_warnings_and_register_guards() -> None:
    """Verify 7 new SFW forbidden words, severity=warning rules, and contextual CEK-KATA."""
    from lokarpg.l10n.en_id.postedit import PostEditor
    from lokarpg.translators.ai_translator import _QA_RETRY_CODES

    for warn_code in (
        "qa_adj_sekali_warning",
        "qa_stiff_dialogue_formal_words_warning",
        "qa_cek_kata_warning",
    ):
        assert warn_code not in _QA_RETRY_CODES

    # 1. 7 new SFW forbidden words + bakal sudi flag qa_forbidden_word; terdungu passes.
    for bad_sfw in (
        "Membahas ihwal masalah itu.",
        "Kami semua sudah mafhum.",
        "Hasil latihan itu paripurna.",
        "Dia senantiasa menjaga kota.",
        "Berlatih agar supaya kuat.",
        "Dia sangat amat lelah.",
        "Apakah kamu okay sekarang?",
        "Aku tidak bakal sudi mundur.",
    ):
        u_err = _make_unit("sfw_err", "Check this natural RPG dialogue line right now.")
        issues = check_unit_qa(u_err, bad_sfw, force_no_lingua=True)
        assert any(i.code == "qa_forbidden_word" and i.severity == "error" for i in issues), bad_sfw

    assert (
        check_unit_qa(
            _make_unit("sfw_terdungu", "What a foolish thing to say."),
            "Ucapan terdungu hari ini.",
            force_no_lingua=True,
        )
        == []
    )

    # 2. Contextual CEK-KATA warnings (baal, bujur, daring, standalone tuhanku).
    assert (
        check_unit_qa(_make_unit("ck_baal_cap", "Baal waits ahead."), "Baal menunggu di depan.")
        == []
    )
    baal_low = check_unit_qa(_make_unit("ck_baal_low", "Hand feels numb."), "Tanganku baal.")
    assert [(i.code, i.severity) for i in baal_low] == [("qa_cek_kata_warning", "warning")]

    for bujur_src, bujur_ok in (
        ("The east longitude line is clear.", "Garis bujur timur terlihat jelas."),
        ("The room forms a square shape.", "Ruangan berbentuk bujur sangkar."),
        ("Longitude 120 degrees north latitude.", "Koordinat bujur 120 derajat lintang utara."),
    ):
        assert check_unit_qa(_make_unit("ck_bujur_ok", bujur_src), bujur_ok) == []
    bujur_warn = check_unit_qa(_make_unit("ck_bujur_bad", "Hit him now!"), "Pukul bujur dia!")
    assert [(i.code, i.severity) for i in bujur_warn] == [("qa_cek_kata_warning", "warning")]

    daring_warn = check_unit_qa(_make_unit("ck_daring", "Class starts now."), "Kelas daring mulai.")
    assert [(i.code, i.severity) for i in daring_warn] == [("qa_cek_kata_warning", "warning")]
    assert PostEditor().postedit("Kelas daring mulai.", bucket="DIALOGUE") == "Kelas daring mulai."

    assert (
        check_unit_qa(
            _make_unit("ck_tuhan_pray", "I pray to my God."),
            "Aku berdoa kepada Tuhanku di gereja.",
        )
        == []
    )
    tuhan_warn = check_unit_qa(
        _make_unit("ck_tuhan_stand", "Why did this happen?"),
        "Tuhanku, kenapa begini?",
    )
    assert [(i.code, i.severity) for i in tuhan_warn] == [("qa_cek_kata_warning", "warning")]
    ya_tuhan_err = check_unit_qa(
        _make_unit("ck_ya_tuhan", "My goodness!"),
        "Ya tuhanku, kenapa begini!",
    )
    assert any(i.code == "qa_forbidden_word" for i in ya_tuhan_err)
    assert all(i.code != "qa_cek_kata_warning" for i in ya_tuhan_err)

    # 3. Adjective + sekali and stiff formal dialogue warnings respect bucket and register.
    u_dlg = _make_unit("warn_dlg", "That castle looks very big today.")
    adj_issues = check_unit_qa(u_dlg, "Kastil itu besar sekali hari ini.", register="santai")
    assert [(i.code, i.severity) for i in adj_issues] == [("qa_adj_sekali_warning", "warning")]

    stiff_issues = check_unit_qa(
        _make_unit("warn_stiff", "However, that blade is sharp."),
        "Namun pedang tersebut tajam.",
        register="netral",
    )
    assert [(i.code, i.severity) for i in stiff_issues] == [
        ("qa_stiff_dialogue_formal_words_warning", "warning")
    ]

    # Formal register / formal speaker / UI_MENU must not trigger casual-dialogue warnings.
    assert (
        check_unit_qa(
            _make_unit("warn_formal_reg", "However, that castle is very big."),
            "Namun kastil tersebut besar sekali.",
            register="formal",
        )
        == []
    )
    assert (
        check_unit_qa(
            _make_unit("warn_formal_sp", "However, that castle is very big.", speaker="King"),
            "Namun kastil tersebut besar sekali.",
        )
        == []
    )
    assert (
        check_unit_qa(
            _make_unit("warn_ui", "However, very big.", bucket="UI_MENU"),
            "Namun besar sekali.",
        )
        == []
    )


def test_qa_script_leak_uts39_and_source_exemptions() -> None:
    """Detect foreign non-Latin & mixed-script Cyrillic leaks while sparing source chars."""
    leaks = (
        ("He arrived at the town.", "Dia पहुँचा ke kota."),
        ("I was shocked today.", "Aku 쌌 sekali hari ini."),
        ("Hello my friend.", "Halo привет temanku."),
        ("He dragged it away.", "Dia menyer\u0441\u0438etnya pergi."),
        ("He saw a shadow.", "Dia melihat \u0a95\u0acd\u0ab7 bayangan."),
        ("Hello my friend.", "Halo te\u0a95\u0acd\u0ab7man."),
    )
    for src, dst in leaks:
        issues = check_unit_qa(_make_unit("sl_bad", src), dst, force_no_lingua=True)
        assert any(i.code == "qa_script_leak" and i.severity == "error" for i in issues), dst

    # Source-present Japanese/CJK, symbols (♥, ♪, ★, …, —), and kaomoji must pass cleanly.
    safe_cases = (
        ("Her name is 桜 ♥ ♪ ★.", "Namanya adalah 桜 ♥ ♪ ★."),
        ("Wait… — (・_・;) (^▽^)", "Tunggu… — (・_・;) (^▽^)"),
        (r"Use \C[2]桜\C[0] now!", r"Pakai \C[2]桜\C[0] sekarang!"),
    )
    for src, dst in safe_cases:
        issues = check_unit_qa(_make_unit("sl_ok", src), dst, force_no_lingua=True)
        assert all(i.code != "qa_script_leak" for i in issues), (src, dst)


def test_qa_pronoun_mix_hard_collisions_vs_quotes_and_saya_kamu() -> None:
    """Flag aku+Anda and Anda+-mu/kamu; spare quoted speech, base -mu words, and saya+kamu."""
    bad_cases = (
        ("I will help you now.", "Aku akan membantu Anda sekarang."),
        ("You forgot your bag.", "Anda lupa membawa tasmu."),
        ("You should come with me.", "Anda dan kamu harus ikut."),
    )
    for src, dst in bad_cases:
        issues = check_unit_qa(_make_unit("pm_bad", src), dst, force_no_lingua=True)
        assert any(i.code == "qa_pronoun_mix" and i.severity == "error" for i in issues), dst

    safe_cases = (
        ("I will help you now.", "Saya akan membantumu sekarang."),
        ("I want to talk to you.", "Saya mau bicara sama kamu."),
        ('I said, "You must leave."', 'Aku bilang, "Anda harus pergi."'),
        ("You met that guest.", "Anda bertemu dengan tamu itu."),
    )
    for src, dst in safe_cases:
        issues = check_unit_qa(_make_unit("pm_ok", src), dst, force_no_lingua=True)
        assert all(i.code != "qa_pronoun_mix" for i in issues), dst


def test_review_xlsx_two_sheet_export_and_quarantined_reimport(tmp_path: Path) -> None:
    """Export partitions Review vs Quarantined with reason/candidate and re-imports edits."""
    from lokarpg.core.models import CoverageQuarantinedItem

    game_root = _copy_fixture_game(tmp_path / "two_sheet")
    profile = inspect_project(game_root)
    parsed = extract_project(profile)
    plain_eligible = [
        u
        for u in parsed.units
        if not u.protected_logic and not u.unsupported and "\\" not in u.source_text
    ]
    u_ok, u_q = plain_eligible[0], plain_eligible[1]

    xlsx_path = tmp_path / "review_two_sheet.xlsx"
    q_item = CoverageQuarantinedItem(
        unit_id=u_q.unit_id,
        file_name=u_q.file_name,
        location=u_q.location,
        reason="escape_mismatch",
    )
    export_review_xlsx(
        parsed,
        {u_ok.unit_id: "Halo dari Review."},
        xlsx_path,
        quarantined_unit_ids={u_q.unit_id},
        quarantined_items=[q_item],
        quarantine_candidates={u_q.unit_id: "Kandidat gagal"},
    )

    wb = openpyxl.load_workbook(xlsx_path, data_only=False)
    try:
        assert wb.sheetnames == ["Review", "Quarantined"]
        ws_q = wb["Quarantined"]
        q_headers = [cell.value for cell in ws_q[1]]
        assert q_headers[-2:] == ["quarantine_reason", "candidate_id"]
        q_rows = list(ws_q.iter_rows(min_row=2, values_only=False))
        assert len(q_rows) == 1
        assert q_rows[0][0].value == u_q.unit_id
        assert q_rows[0][9].value in ("", None)
        assert q_rows[0][10].value == "escape_mismatch"
        assert q_rows[0][11].value == "Kandidat gagal"

        # User fills in a valid translation on the Quarantined sheet.
        q_rows[0][6].value = "Perbaikan manual karantina."
        wb.save(xlsx_path)
    finally:
        wb.close()

    db_path = tmp_path / "two_sheet.db"
    with TranslationCache(db_path) as cache:
        imported = import_review_xlsx(xlsx_path, cache, parsed=parsed)
        assert imported >= 1
        resolved, remaining_q = resolve_cached_translations(parsed, cache)
        assert resolved[u_q.unit_id] == "Perbaikan manual karantina."
        assert resolved[u_ok.unit_id] == "Halo dari Review."
        assert all(q.unit_id != u_q.unit_id for q in remaining_q)


def test_import_review_xlsx_v031_single_sheet_backwards_compat(tmp_path: Path) -> None:
    """Legacy single-sheet review.xlsx from v0.3.1 (active sheet only) imports cleanly."""
    game_root = _copy_fixture_game(tmp_path / "legacy_xlsx")
    profile = inspect_project(game_root)
    parsed = extract_project(profile)
    u0 = next(u for u in parsed.units if not u.protected_logic and not u.unsupported)

    xlsx_path = tmp_path / "legacy_v031.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Sheet"
    ws.append(
        [
            "unit_id",
            "file_name",
            "location",
            "bucket",
            "speaker",
            "source_en",
            "translation_id",
            "qa_flags",
            "status",
        ]
    )
    ws.append(
        [
            u0.unit_id,
            u0.file_name,
            u0.location,
            u0.bucket,
            u0.speaker,
            u0.source_text,
            "Terjemahan format lama v0.3.1.",
            "",
            "translated",
        ]
    )
    wb.save(xlsx_path)
    wb.close()

    db_path = tmp_path / "legacy.db"
    with TranslationCache(db_path) as cache:
        imported = import_review_xlsx(xlsx_path, cache, parsed=parsed)
        assert imported == 1
        resolved, _ = resolve_cached_translations(parsed, cache)
        assert resolved[u0.unit_id] == "Terjemahan format lama v0.3.1."


def test_import_review_xlsx_cross_sheet_unit_id_conflict_detection(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Conflicting translation_id for the same unit_id across Review & Quarantined is skipped."""
    game_root = _copy_fixture_game(tmp_path / "conflict_xlsx")
    profile = inspect_project(game_root)
    parsed = extract_project(profile)
    plain_eligible = [
        u
        for u in parsed.units
        if not u.protected_logic and not u.unsupported and "\\" not in u.source_text
    ]
    u_conflict, u_filled_one = plain_eligible[0], plain_eligible[1]

    xlsx_path = tmp_path / "conflict.xlsx"
    wb = openpyxl.Workbook()
    ws_rev = wb.active
    assert ws_rev is not None
    ws_rev.title = "Review"
    headers = [
        "unit_id",
        "file_name",
        "location",
        "bucket",
        "speaker",
        "source_en",
        "translation_id",
        "qa_flags",
        "status",
    ]
    ws_rev.append(headers)
    ws_rev.append(
        [
            u_conflict.unit_id,
            u_conflict.file_name,
            u_conflict.location,
            u_conflict.bucket,
            u_conflict.speaker,
            u_conflict.source_text,
            "Versi Review",
            "",
            "translated",
        ]
    )
    ws_rev.append(
        [
            u_filled_one.unit_id,
            u_filled_one.file_name,
            u_filled_one.location,
            u_filled_one.bucket,
            u_filled_one.speaker,
            u_filled_one.source_text,
            "",
            "",
            "pending",
        ]
    )
    ws_q = wb.create_sheet(title="Quarantined")
    ws_q.append([*headers, "quarantine_reason", "candidate_id"])
    ws_q.append(
        [
            u_conflict.unit_id,
            u_conflict.file_name,
            u_conflict.location,
            u_conflict.bucket,
            u_conflict.speaker,
            u_conflict.source_text,
            "Versi Karantina Berbeda",
            "",
            "quarantined",
            "refusal",
            "",
        ]
    )
    ws_q.append(
        [
            u_filled_one.unit_id,
            u_filled_one.file_name,
            u_filled_one.location,
            u_filled_one.bucket,
            u_filled_one.speaker,
            u_filled_one.source_text,
            "Hanya diisi di Karantina",
            "",
            "quarantined",
            "refusal",
            "",
        ]
    )
    wb.save(xlsx_path)
    wb.close()

    db_path = tmp_path / "conflict.db"
    with caplog.at_level("WARNING"), TranslationCache(db_path) as cache:
        imported = import_review_xlsx(xlsx_path, cache, parsed=parsed)
        assert imported == 1
        assert any(u_conflict.unit_id in rec.message for rec in caplog.records)
        resolved, _ = resolve_cached_translations(parsed, cache)
        assert u_conflict.unit_id not in resolved
        assert resolved[u_filled_one.unit_id] == "Hanya diisi di Karantina"


def test_import_review_xlsx_unit_manual_key_isolates_identical_source_units(
    tmp_path: Path,
) -> None:
    """Two distinct unit_ids with identical (speaker, bucket, source_en) keep separate edits."""
    game_root = _copy_fixture_game(tmp_path / "dup_source")
    profile = inspect_project(game_root)
    parsed = extract_project(profile)

    dup_a = TextUnit(
        unit_id="Map001.json:ev1:p0:0",
        file_name="Map001.json",
        location="events[1].pages[0].list[0]",
        bucket="DIALOGUE",
        speaker="Hero",
        source_text="I see.",
    )
    dup_b = TextUnit(
        unit_id="Map001.json:ev2:p0:0",
        file_name="Map001.json",
        location="events[2].pages[0].list[0]",
        bucket="DIALOGUE",
        speaker="Hero",
        source_text="I see.",
    )
    custom_parsed = parsed.model_copy(update={"units": (dup_a, dup_b)})

    xlsx_path = tmp_path / "dup_review.xlsx"
    export_review_xlsx(
        custom_parsed,
        {dup_a.unit_id: "Oh begitu.", dup_b.unit_id: "Aku mengerti."},
        xlsx_path,
    )

    db_path = tmp_path / "dup_source.db"
    with TranslationCache(db_path) as cache:
        imported = import_review_xlsx(xlsx_path, cache, parsed=custom_parsed)
        assert imported == 2
        resolved, _ = resolve_cached_translations(custom_parsed, cache)
        assert resolved[dup_a.unit_id] == "Oh begitu."
        assert resolved[dup_b.unit_id] == "Aku mengerti."

        # Re-importing the exact same XLSX is idempotent (0 new writes).
        assert import_review_xlsx(xlsx_path, cache, parsed=custom_parsed) == 0


def test_custom_glossary_and_qa_rules_loaders_postedit_qa_and_cli(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from lokarpg.cli import build_parser
    from lokarpg.cli import main as cli_main
    from lokarpg.core.custom_rules import load_custom_glossary, load_custom_qa_rules
    from lokarpg.l10n.en_id.postedit import PostEditor

    # 1. JSON list format for glossary + YAML format for QA rules (100% SFW).
    gloss_json = tmp_path / "glossary.json"
    gloss_json.write_text(
        json.dumps([{"source": "potion", "target": "ramuan"}]),
        encoding="utf-8",
    )
    loaded_gloss = load_custom_glossary(gloss_json)
    assert loaded_gloss["potion"].target == "ramuan"
    assert loaded_gloss["potion"].mode == "translate"

    qa_yaml = tmp_path / "qa_rules.yaml"
    qa_yaml.write_text(
        "prompt_avoid_words:\n"
        "  - bahwasanya\n"
        "replacements:\n"
        "  - pattern: 'bahwasanya'\n"
        "    replacement: 'bahwa'\n"
        "qa_forbidden_words:\n"
        r"  - '\bbahwasanya\b'"
        "\n",
        encoding="utf-8",
    )
    rules = load_custom_qa_rules(qa_yaml)
    assert rules.prompt_avoid_words == ("bahwasanya",)
    assert len(rules.replacements) == 1
    assert len(rules.qa_forbidden_words) == 1

    # 2. Deterministic 0-RPD replacement in PostEditor.
    editor = PostEditor(extra_replacements=rules.replacements)
    edited = editor.postedit("Dia bilang bahwasanya ramuan itu manjur.", bucket="DIALOGUE")
    assert "bahwasanya" not in edited.lower()
    assert "bahwa" in edited.lower()

    # 3. Extra forbidden words detected in check_unit_qa().
    unit = TextUnit(
        unit_id="Map001:ev1:0",
        file_name="Map001.json",
        bucket="DIALOGUE",
        source_text="He said that the potion works well.",
        speaker="Hero",
        location="ev1",
    )
    issues_default = check_unit_qa(
        unit,
        "Dia bilang bahwasanya ramuan itu manjur.",
        force_no_lingua=True,
    )
    assert not any(i.code == "qa_forbidden_word" for i in issues_default)
    issues_custom = check_unit_qa(
        unit,
        "Dia bilang bahwasanya ramuan itu manjur.",
        force_no_lingua=True,
        extra_forbidden_words=rules.qa_forbidden_words,
    )
    assert any(i.code == "qa_forbidden_word" for i in issues_custom)

    # 4. Missing / invalid file produces clear errors.
    with pytest.raises(FileNotFoundError):
        load_custom_glossary(tmp_path / "does_not_exist.yaml")
    bad_yaml = tmp_path / "bad.yaml"
    bad_yaml.write_text("prompt_avoid_words: [unclosed", encoding="utf-8")
    with pytest.raises(ValueError):
        load_custom_qa_rules(bad_yaml)

    # 5. CLI parser accepts --glossary and --qa-rules and rejects missing files cleanly.
    parser = build_parser()
    parsed_tr = parser.parse_args(
        [
            "translate",
            str(FIXTURE_ROOT),
            "--glossary",
            str(gloss_json),
            "--qa-rules",
            str(qa_yaml),
        ]
    )
    assert parsed_tr.glossary == str(gloss_json)
    assert parsed_tr.qa_rules == str(qa_yaml)

    parsed_exp = parser.parse_args(["export", str(FIXTURE_ROOT), "--qa-rules", str(qa_yaml)])
    assert parsed_exp.qa_rules == str(qa_yaml)

    rc = cli_main(
        [
            "translate",
            str(FIXTURE_ROOT),
            "--mode",
            "free",
            "--glossary",
            str(tmp_path / "missing_glossary.yaml"),
        ]
    )
    assert rc != 0
    err = capsys.readouterr().err
    assert "missing_glossary.yaml" in err


def test_hotfix_d2_qa_bodo_amat_popstar_hapax_unique_counts_and_narrator_slang() -> None:
    """Hotfix D2: Bodo amat exempt, Popstar hapax exempt, unique_flag_counts, narrator slang."""
    from lokarpg.core.models import (
        GameStyleProfile,
        LogicScanReport,
        ParsedProject,
        PronounRule,
    )
    from lokarpg.core.qa import audit_hapax_legomena, run_qa

    # 1. "Bodo amat" / "bodoh amat" must NOT trigger qa_stiff_dialogue_formal_words_warning.
    u_bodo = TextUnit(
        unit_id="u_bodo",
        file_name="Map001.json",
        bucket="DIALOGUE",
        source_text="Whatever, I don't care.",
        speaker="Hero",
        location="ev1",
    )
    assert (
        check_unit_qa(
            u_bodo,
            "Bodo amat, aku nggak peduli.",
            force_no_lingua=True,
            only_codes={"qa_stiff_dialogue_formal_words_warning"},
        )
        == []
    )
    assert (
        check_unit_qa(
            u_bodo,
            "Bodoh amat, aku nggak peduli.",
            force_no_lingua=True,
            only_codes={"qa_stiff_dialogue_formal_words_warning"},
        )
        == []
    )
    # Standalone stiff "amat" still warns.
    stiff_amat = check_unit_qa(
        u_bodo,
        "Tempat ini amat gelap.",
        force_no_lingua=True,
        only_codes={"qa_stiff_dialogue_formal_words_warning"},
    )
    assert len(stiff_amat) == 1

    # 2. Source word "Popstar" / "Popstarnya" exempted from hapax consonant anomaly.
    u_pop = TextUnit(
        unit_id="u_pop",
        file_name="Map001.json",
        bucket="DIALOGUE",
        source_text="Welcome to Planet Popstar!",
        speaker="Hero",
        location="ev1",
    )
    assert audit_hapax_legomena([u_pop], {"u_pop": "Selamat datang di Popstarnya!"}) == []

    # 3. Duplicate units: run_qa deduplicates unique_flag_counts and hapax catches dup anomaly.
    u_dup1 = TextUnit(
        unit_id="u_dup1",
        file_name="Map001.json",
        bucket="DIALOGUE",
        source_text="Look at the strange stone.",
        speaker="Hero",
        location="ev1",
    )
    u_dup2 = TextUnit(
        unit_id="u_dup2",
        file_name="Map002.json",
        bucket="DIALOGUE",
        source_text="Look at the strange stone.",
        speaker="Hero",
        location="ev2",
    )
    parsed = ParsedProject(
        profile=inspect_project(FIXTURE_ROOT),
        logic_scan=LogicScanReport(),
        units=(u_dup1, u_dup2),
    )
    report = run_qa(
        parsed,
        {
            "u_dup1": "Lihat batu xzqtrp itu.",
            "u_dup2": "Lihat batu xzqtrp itu.",
        },
        force_no_lingua=True,
    )
    assert report.flag_counts.get("qa_hapax_consonant_anomaly") == 2
    assert report.unique_flag_counts.get("qa_hapax_consonant_anomaly") == 1

    # 4. qa_narrator_slang_warning flags NARRATOR slang, exempts quotes and tier_3 NARRATOR.
    u_narr = TextUnit(
        unit_id="u_narr",
        file_name="Map001.json",
        bucket="DIALOGUE",
        source_text="The room was very quiet.",
        speaker="NARRATOR",
        location="ev1",
    )
    narr_warn = check_unit_qa(
        u_narr,
        "Ruangan itu sepi banget nih.",
        force_no_lingua=True,
        only_codes={"qa_narrator_slang_warning"},
    )
    assert len(narr_warn) == 1
    assert narr_warn[0].code == "qa_narrator_slang_warning"
    assert narr_warn[0].severity == "warning"

    # Quoted dialogue inside narration is exempt.
    assert (
        check_unit_qa(
            u_narr,
            'Dia berbisik, "Nggak usah takut banget deh."',
            force_no_lingua=True,
            only_codes={"qa_narrator_slang_warning"},
        )
        == []
    )

    # NARRATOR profiled as tier_3_sangat_gaul is exempt.
    gaul_profile = GameStyleProfile(
        genre_and_tone="Comedy",
        pronoun_matrix={
            "NARRATOR": PronounRule(
                self_pronoun="gue",
                other_pronoun="lu",
                casualness_tier="tier_3_sangat_gaul",
            )
        },
    )
    assert (
        check_unit_qa(
            u_narr,
            "Ruangan itu sepi banget nih.",
            style_profile=gaul_profile,
            force_no_lingua=True,
            only_codes={"qa_narrator_slang_warning"},
        )
        == []
    )


def test_colliding_job_key_xlsx_isolation_and_qa_safety_regressions(tmp_path: Path) -> None:
    """Colliding job_key keeps unit XLSX edits isolated; protected -mu and custom regexes safe."""
    from lokarpg.core.custom_rules import load_custom_qa_rules
    from lokarpg.core.models import UnitProgressRecord
    from lokarpg.l10n.en_id.postedit import PostEditor

    # 1. Colliding units sharing a job_key must still resolve to their own unit_manual_key.
    game_root = _copy_fixture_game(tmp_path / "colliding_job")
    parsed = extract_project(inspect_project(game_root))
    dup_a = TextUnit(
        unit_id="Map001.json:ev10:p0:0",
        file_name="Map001.json",
        location="events[10].pages[0].list[0]",
        bucket="DIALOGUE",
        speaker="Hero",
        source_text="Wait here.",
    )
    dup_b = TextUnit(
        unit_id="Map001.json:ev11:p0:0",
        file_name="Map001.json",
        location="events[11].pages[0].list[0]",
        bucket="DIALOGUE",
        speaker="Hero",
        source_text="Wait here.",
    )
    custom_parsed = parsed.model_copy(update={"units": (dup_a, dup_b)})
    xlsx_path = tmp_path / "colliding.xlsx"
    export_review_xlsx(
        custom_parsed,
        {dup_a.unit_id: "Tunggu di sini dulu.", dup_b.unit_id: "Tetaplah di sini."},
        xlsx_path,
    )
    with TranslationCache(tmp_path / "colliding.db") as cache:
        cache.create_job(
            "job-col",
            custom_parsed.profile.project_root,
            mode="ai_cerdas",
            provider="gemini",
            model_id="m1",
            total_units=2,
        )
        shared_job_key = "shared-job-key-wait-here"
        cache.register_job_units(
            "job-col",
            [
                UnitProgressRecord(
                    job_id="job-col",
                    unit_id=dup_a.unit_id,
                    file_name=dup_a.file_name,
                    cache_key=shared_job_key,
                    status="translated",
                ),
                UnitProgressRecord(
                    job_id="job-col",
                    unit_id=dup_b.unit_id,
                    file_name=dup_b.file_name,
                    cache_key=shared_job_key,
                    status="translated",
                ),
            ],
        )
        assert import_review_xlsx(xlsx_path, cache, parsed=custom_parsed, job_id="job-col") == 2
        resolved, _ = resolve_cached_translations(custom_parsed, cache, job_id="job-col")
        assert resolved[dup_a.unit_id] == "Tunggu di sini dulu."
        assert resolved[dup_b.unit_id] == "Tetaplah di sini."

    # 2. Protected -mu names do not trigger qa_pronoun_mix; sangat amat is not rewritten.
    osamu_unit = _make_unit("u_osamu", "You met Osamu.", speaker="Butler")
    assert (
        check_unit_qa(
            osamu_unit,
            "Anda bertemu Osamu.",
            protected_terms=("Osamu",),
            only_codes={"qa_pronoun_mix"},
        )
        == []
    )
    editor = PostEditor(default_register="santai")
    assert editor.postedit("Dia sangat amat lelah.", bucket="DIALOGUE") == "Dia sangat amat lelah."

    # 3. load_custom_qa_rules validates invalid regexes and non-string prompt_avoid_words.
    bad_regex_yaml = tmp_path / "bad_regex.yaml"
    bad_regex_yaml.write_text("qa_forbidden_words:\n  - '[unclosed'\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid regex"):
        load_custom_qa_rules(bad_regex_yaml)

    bad_avoid_yaml = tmp_path / "bad_avoid.yaml"
    bad_avoid_yaml.write_text("prompt_avoid_words:\n  - 123\n", encoding="utf-8")
    with pytest.raises(TypeError, match="must be a string"):
        load_custom_qa_rules(bad_avoid_yaml)


def test_verify_database_messages_invariants_and_battle_log_newline(tmp_path: Path) -> None:
    import copy

    from lokarpg.core.builder import OutputBuildError, _verify_database_messages_invariants
    from lokarpg.core.validator import validate_translation

    skills_path = tmp_path / "Skills.json"
    orig_skills = [
        None,
        {
            "id": 1,
            "name": "Fireball",
            "description": "Fire spell.",
            "message1": " casts %1!",
            "message2": "",
            "note": "<Tag>",
        },
    ]
    skills_path.write_text(json.dumps(orig_skills), encoding="utf-8")

    # Valid edit passes.
    valid_patched = [
        None,
        {
            "id": 1,
            "name": "Fireball",
            "description": "Fire spell.",
            "message1": " merapal %1!",
            "message2": "",
            "note": "<Tag>",
        },
    ]
    _verify_database_messages_invariants(
        skills_path,
        valid_patched,
        "Skills.json",
        ("message1", "message2"),
    )

    # Rejects modified non-message field (name / note / description).
    bad_name = copy.deepcopy(valid_patched)
    assert isinstance(bad_name[1], dict)
    bad_name[1]["name"] = "Bola Api"
    with pytest.raises(OutputBuildError, match="Non-message field"):
        _verify_database_messages_invariants(
            skills_path,
            bad_name,
            "Skills.json",
            ("message1", "message2"),
        )

    # Rejects overwritten null slot.
    bad_null = copy.deepcopy(valid_patched)
    bad_null[0] = {"id": 0}
    with pytest.raises(OutputBuildError, match="null slot"):
        _verify_database_messages_invariants(
            skills_path,
            bad_null,
            "Skills.json",
            ("message1", "message2"),
        )

    # Rejects missing %1 placeholder.
    bad_ph = copy.deepcopy(valid_patched)
    assert isinstance(bad_ph[1], dict)
    bad_ph[1]["message1"] = " merapal sihir!"
    with pytest.raises(OutputBuildError, match="Placeholder mismatch"):
        _verify_database_messages_invariants(
            skills_path,
            bad_ph,
            "Skills.json",
            ("message1", "message2"),
        )

    # Validator rejects raw newline in BATTLE_LOG.
    val_res = validate_translation(" attacks!", " menyerang\nlawan!", bucket="BATTLE_LOG")
    assert not val_res.valid
    assert any(iss.code == "raw_newline_forbidden" for iss in val_res.issues)


def test_qa_embedded_title_masking_and_frame_guards() -> None:
    # 1. Indonesian outer frame + embedded EN quoted/colored titles pass qa_still_english.
    u_quoted = _make_unit("qt1", 'Play "Invaders From Space"?')
    assert (
        check_unit_qa(
            u_quoted,
            'Mainkan "Invaders From Space"?',
            only_codes={"qa_still_english", "qa_high_english_overlap"},
        )
        == []
    )
    u_colored = _make_unit("cl1", r"See \c[2]Summer Night\c[0]?")
    assert (
        check_unit_qa(
            u_colored,
            r"Lihat \c[2]Summer Night\c[0]?",
            only_codes={"qa_still_english", "qa_high_english_overlap"},
        )
        == []
    )

    # 2. Untranslated English frame + embedded title MUST still trigger QA.
    u_quoted_long = _make_unit("qt2", 'Do you want to play "Invaders From Space"?')
    issues_q = check_unit_qa(
        u_quoted_long,
        'Play "Invaders From Space"?',
        only_codes={"qa_still_english"},
    )
    assert any(iss.code == "qa_still_english" for iss in issues_q)

    u_colored_long = _make_unit("cl2", r"Will you see \c[2]Summer Night\c[0]?")
    issues_c = check_unit_qa(
        u_colored_long,
        r"See \c[2]Summer Night\c[0]?",
        only_codes={"qa_still_english"},
    )
    assert any(iss.code == "qa_still_english" for iss in issues_c)

    # Exact untranslated match still caught by qa_untranslated_exact.
    assert any(
        iss.code == "qa_untranslated_exact"
        for iss in check_unit_qa(u_quoted, 'Play "Invaders From Space"?')
    )

    # 3. Lowercase quoted sentence must NOT be masked and still triggers qa_still_english.
    u_lower_quote = _make_unit("lq1", 'I said "I don\'t know what to do" back then.')
    issues_lq = check_unit_qa(
        u_lower_quote,
        'Aku bilang "I don\'t know what to do" waktu itu.',
        only_codes={"qa_still_english"},
    )
    assert any(iss.code == "qa_still_english" for iss in issues_lq)


def test_qa_polysemous_rpg_stats_and_custom_glossary_buckets(tmp_path: Path) -> None:
    from lokarpg.core.custom_rules import load_custom_glossary

    stat_profile = GameStyleProfile(
        genre_and_tone="Dark Mystery RPG",
        glossary={
            "Reason": GlossaryTerm(target="Kewarasan", mode="translate"),
            "Will": GlossaryTerm(target="Tekad", mode="translate"),
        },
    )

    # Ordinary lowercase prose in DIALOGUE is NOT flagged as qa_glossary_mismatch.
    assert (
        check_unit_qa(
            _make_unit("p_reason", "What's the reason?", bucket="DIALOGUE"),
            "Apa alasannya?",
            style_profile=stat_profile,
            only_codes={"qa_glossary_mismatch"},
        )
        == []
    )
    assert (
        check_unit_qa(
            _make_unit("p_will", "I will help you.", bucket="DIALOGUE"),
            "Aku akan membantumu.",
            style_profile=stat_profile,
            only_codes={"qa_glossary_mismatch"},
        )
        == []
    )

    # Stat/mechanic context in DIALOGUE ("Reason +10") and UI_MENU ("Reason") ARE flagged.
    dlg_stat_issues = check_unit_qa(
        _make_unit("s_reason_dlg", "Reason +10 gained!", bucket="DIALOGUE"),
        "Akal +10 diperoleh!",
        style_profile=stat_profile,
        only_codes={"qa_glossary_mismatch"},
    )
    assert any(iss.code == "qa_glossary_mismatch" for iss in dlg_stat_issues)

    ui_stat_issues = check_unit_qa(
        _make_unit("s_reason_ui", "Reason", bucket="UI_MENU"),
        "Akal",
        style_profile=stat_profile,
        only_codes={"qa_glossary_mismatch"},
    )
    assert any(iss.code == "qa_glossary_mismatch" for iss in ui_stat_issues)

    # load_custom_glossary() parses buckets on list/mapping formats and rejects invalid buckets.
    yaml_path = tmp_path / "glossary_buckets.yaml"
    yaml_path.write_text(
        "Reason:\n"
        "  target: Kewarasan\n"
        "  buckets: [UI_MENU, BATTLE_LOG]\n"
        "Guard:\n"
        "  target: Pertahanan\n",
        encoding="utf-8",
    )
    loaded = load_custom_glossary(yaml_path)
    assert loaded["Reason"].buckets == ("UI_MENU", "BATTLE_LOG")
    assert loaded["Guard"].buckets == ()

    # Explicit buckets skip DIALOGUE even for "Reason +10" when DIALOGUE is not in buckets.
    scoped_profile = GameStyleProfile(genre_and_tone="RPG", glossary=loaded)
    assert (
        check_unit_qa(
            _make_unit("s_scoped_dlg", "Reason +10", bucket="DIALOGUE"),
            "Akal +10",
            style_profile=scoped_profile,
            only_codes={"qa_glossary_mismatch"},
        )
        == []
    )
    assert (
        len(
            check_unit_qa(
                _make_unit("s_scoped_ui", "Reason", bucket="UI_MENU"),
                "Akal",
                style_profile=scoped_profile,
                only_codes={"qa_glossary_mismatch"},
            )
        )
        == 1
    )

    bad_bucket_yaml = tmp_path / "bad_bucket_glossary.yaml"
    bad_bucket_yaml.write_text(
        "- source: Reason\n  target: Kewarasan\n  buckets: [INVALID_BUCKET]\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="bucket"):
        load_custom_glossary(bad_bucket_yaml)


def test_collapsed_review_export_fanout_import_and_quarantine_untouched(tmp_path: Path) -> None:
    from lokarpg.core.builder import _build_unit_manual_xlsx_key
    from lokarpg.core.models import QAReport

    data_dir = tmp_path / "www" / "data"
    data_dir.mkdir(parents=True)
    profile = ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path,
        data_dir=data_dir,
        game_title="CollapsedTest",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(),
    )
    units = (
        _make_unit(
            "u_same_1", "Hello there!", speaker="Villager", location="Map001:ev1:p0.list[1]"
        ),
        _make_unit(
            "u_same_2", "Hello there!", speaker="Villager", location="Map001:ev2:p0.list[1]"
        ),
        _make_unit(
            "u_same_3", "Hello there!", speaker="Villager", location="Map001:ev3:p0.list[1]"
        ),
        _make_unit(
            "u_diff_tr", "Hello there!", speaker="Villager", location="Map001:ev4:p0.list[1]"
        ),
        _make_unit("u_quar_1", "Hold on!", speaker="Guard", location="Map001:ev5:p0.list[1]"),
        _make_unit("u_quar_2", "Hold on!", speaker="Guard", location="Map001:ev6:p0.list[1]"),
    )
    parsed = ParsedProject(profile=profile, logic_scan=LogicScanReport(), units=units)
    translations = {
        "u_same_1": "Halo di sana!",
        "u_same_2": "Halo di sana!",
        "u_same_3": "Halo di sana!",
        "u_diff_tr": "Permisi!",
        "u_quar_1": "Tahan sebentar!",
        "u_quar_2": "Tahan sebentar!",
    }
    qa_report = QAReport(
        total_checked=6,
        total_flagged=1,
        flag_counts={"qa_punctuation_drift": 1},
        unit_flags={"u_same_2": ("qa_punctuation_drift",)},
        issues=(),
    )
    xlsx_path = tmp_path / "review_collapsed.xlsx"
    export_review_xlsx(
        parsed,
        translations,
        xlsx_path,
        qa_report=qa_report,
        quarantined_unit_ids={"u_quar_1", "u_quar_2"},
        collapsed=True,
    )

    wb = openpyxl.load_workbook(xlsx_path)
    try:
        ws_rev = wb["Review"]
        rev_rows = list(ws_rev.iter_rows(values_only=True))
        assert rev_rows[0] == (
            "unit_id",
            "file_name",
            "location",
            "bucket",
            "speaker",
            "source_en",
            "translation_id",
            "qa_flags",
            "status",
            "severity",
            "occurrence_count",
            "unit_ids",
        )
        # 2 Review rows: u_same_1..3 collapsed together, u_diff_tr separate due to override.
        assert len(rev_rows) == 3
        col = {name: idx for idx, name in enumerate(rev_rows[0])}
        assert rev_rows[1][col["unit_id"]] == "u_same_1"
        assert rev_rows[1][col["occurrence_count"]] == "3"
        assert rev_rows[1][col["unit_ids"]] == "u_same_1;u_same_2;u_same_3"
        assert rev_rows[1][col["qa_flags"]] == "qa_punctuation_drift"
        assert rev_rows[1][col["status"]] == "flagged"
        assert rev_rows[2][col["unit_id"]] == "u_diff_tr"
        assert rev_rows[2][col["occurrence_count"]] == "1"
        assert rev_rows[2][col["unit_ids"]] == "u_diff_tr"
        assert rev_rows[2][col["translation_id"]] == "Permisi!"

        # Sheet Quarantined MUST NOT be collapsed.
        ws_quar = wb["Quarantined"]
        quar_rows = list(ws_quar.iter_rows(values_only=True))
        assert len(quar_rows) == 3
        assert [r[0] for r in quar_rows[1:]] == ["u_quar_1", "u_quar_2"]

        # Edit collapsed row in place and import; verify fan-out overwrites old unit_manual_key.
        ws_rev.cell(row=2, column=col["translation_id"] + 1, value="Halo semuanya!")
        wb.save(xlsx_path)
    finally:
        wb.close()

    db_path = tmp_path / "cache.db"
    with TranslationCache(db_path) as cache:
        stale_u2_key = _build_unit_manual_xlsx_key(
            "u_same_2", "Villager", "DIALOGUE", "Hello there!"
        )
        cache.upsert_translations(
            [
                CacheEntry(
                    cache_key=stale_u2_key,
                    source_hash=hash_source_text("Hello there!"),
                    context_bucket="DIALOGUE",
                    speaker_id="Villager",
                    mode="human",
                    provider="manual",
                    model_id="xlsx",
                    source_text="Hello there!",
                    translated_text="Override Lama!",
                    origin="human_edit",
                )
            ]
        )
        imported = import_review_xlsx(xlsx_path, cache, parsed=parsed)
        assert imported == 6  # u_same_1..3 + u_diff_tr (Review) + u_quar_1..2 (Quarantined)
        resolved, _ = resolve_cached_translations(parsed, cache)
        assert resolved["u_same_1"] == "Halo semuanya!"
        assert resolved["u_same_2"] == "Halo semuanya!"
        assert resolved["u_same_3"] == "Halo semuanya!"
        assert resolved["u_diff_tr"] == "Permisi!"
        assert resolved["u_quar_1"] == "Tahan sebentar!"
        assert resolved["u_quar_2"] == "Tahan sebentar!"


def test_collapsed_review_chunking_and_cross_chunk_collision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import lokarpg.core.builder as builder_mod

    monkeypatch.setattr(builder_mod, "_MAX_COLLAPSED_UNIT_IDS_CHARS", 35)
    data_dir = tmp_path / "www" / "data"
    data_dir.mkdir(parents=True)
    profile = ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path,
        data_dir=data_dir,
        game_title="ChunkTest",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(),
    )
    units = tuple(
        _make_unit(f"unit_chunk_{i:02d}", "Open the gate!", speaker="Guard") for i in range(6)
    )
    parsed = ParsedProject(profile=profile, logic_scan=LogicScanReport(), units=units)
    translations = {u.unit_id: "Buka gerbangnya!" for u in units}
    xlsx_path = tmp_path / "chunked.xlsx"

    export_review_xlsx(parsed, translations, xlsx_path, collapsed=True)

    wb = openpyxl.load_workbook(xlsx_path)
    try:
        ws_rev = wb["Review"]
        rows = list(ws_rev.iter_rows(values_only=True))
        col = {name: idx for idx, name in enumerate(rows[0])}
        data_rows = rows[1:]
        assert len(data_rows) >= 2
        collected_uids: list[str] = []
        for r in data_rows:
            uid_cell = str(r[col["unit_ids"]])
            assert len(uid_cell) <= 35
            collected_uids.extend(uid_cell.split(";"))
        assert collected_uids == [u.unit_id for u in units]

        # Edit chunk 1 and chunk 2 differently -> triggers is_shared_collision.
        ws_rev.cell(row=2, column=col["translation_id"] + 1, value="Buka gerbang timur!")
        ws_rev.cell(row=3, column=col["translation_id"] + 1, value="Buka gerbang barat!")
        wb.save(xlsx_path)
    finally:
        wb.close()

    with TranslationCache(tmp_path / "chunk_cache.db") as cache:
        import_review_xlsx(xlsx_path, cache, parsed=parsed)
        shared_manual_key = build_cache_key(
            mode="human",
            provider="manual",
            model_id="xlsx",
            prompt_ver="v1",
            glossary_hash="none",
            pronoun_matrix_hash="none",
            style_guide_hash="none",
            speaker_id="Guard",
            context_bucket="DIALOGUE",
            normalized_source="Open the gate!",
        )
        assert cache.get_translation(shared_manual_key) is None
        resolved, _ = resolve_cached_translations(parsed, cache)
        chunk1_uids = str(data_rows[0][col["unit_ids"]]).split(";")
        chunk2_uids = str(data_rows[1][col["unit_ids"]]).split(";")
        for uid in chunk1_uids:
            assert resolved[uid] == "Buka gerbang timur!"
        for uid in chunk2_uids:
            assert resolved[uid] == "Buka gerbang barat!"


def test_collapsed_review_cross_sheet_conflict_and_cli_flag(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # 1. Cross-sheet conflict between collapsed Review unit_ids and Quarantined skips
    # conflicted uid.
    conflict_xlsx = tmp_path / "conflict.xlsx"
    wb = openpyxl.Workbook()
    ws_rev = wb.active
    assert ws_rev is not None
    ws_rev.title = "Review"
    ws_rev.append(
        [
            "unit_id",
            "file_name",
            "location",
            "bucket",
            "speaker",
            "source_en",
            "translation_id",
            "qa_flags",
            "status",
            "occurrence_count",
            "unit_ids",
        ]
    )
    ws_rev.append(
        [
            "u_c1",
            "Map001.json",
            "loc1",
            "DIALOGUE",
            "Aldric",
            "Stay sharp!",
            "Tetap waspada!",
            "",
            "translated",
            "2",
            "u_c1;u_c2",
        ]
    )
    ws_quar = wb.create_sheet(title="Quarantined")
    ws_quar.append(
        [
            "unit_id",
            "file_name",
            "location",
            "bucket",
            "speaker",
            "source_en",
            "translation_id",
            "qa_flags",
            "status",
            "quarantine_reason",
            "candidate_id",
        ]
    )
    ws_quar.append(
        [
            "u_c2",
            "Map001.json",
            "loc2",
            "DIALOGUE",
            "Aldric",
            "Stay sharp!",
            "Tetap siaga!",
            "",
            "quarantined",
            "test",
            "",
        ]
    )
    wb.save(conflict_xlsx)
    wb.close()

    with (
        caplog.at_level("WARNING"),
        TranslationCache(tmp_path / "conflict.db") as cache,
    ):
        imported = import_review_xlsx(conflict_xlsx, cache)
        assert imported == 1  # u_c1 imported, u_c2 skipped due to cross-sheet conflict
        assert any(
            "Conflicting translations for unit_id u_c2" in rec.message for rec in caplog.records
        )

    # 2. CLI export --xlsx --collapsed-review produces collapsed headers.
    game_copy = _copy_fixture_game(tmp_path / "cli_game")
    db_path = tmp_path / "cli.db"
    xlsx_out = tmp_path / "cli_collapsed.xlsx"
    rc = cli_main(
        [
            "export",
            str(game_copy),
            "--db",
            str(db_path),
            "--xlsx",
            str(xlsx_out),
            "--collapsed-review",
        ]
    )
    assert rc == 0
    wb_cli = openpyxl.load_workbook(xlsx_out)
    try:
        headers = next(wb_cli["Review"].iter_rows(values_only=True))
        assert headers[-2:] == ("occurrence_count", "unit_ids")
    finally:
        wb_cli.close()


def test_review_fixes_comma_quote_stat_context_and_delimiter_only_unit_ids(
    tmp_path: Path,
) -> None:
    """Comma-introduced quote speech avoids false stat positives and ';;;' falls back."""
    from lokarpg.core.models import GameStyleProfile, GlossaryTerm
    from lokarpg.core.qa import check_unit_qa

    profile = GameStyleProfile(
        genre_and_tone="Drama RPG",
        glossary={"Will": GlossaryTerm(target="Tekad", mode="translate")},
    )
    quote_unit = _make_unit("u_quote", 'He said, "Will you help me?"')
    assert not [
        q
        for q in check_unit_qa(
            quote_unit, 'Dia berkata, "Maukah kamu menolongku?"', style_profile=profile
        )
        if q.code == "qa_glossary_mismatch"
    ]
    stat_list_unit = _make_unit("u_list", "Strength, Will, Focus")
    assert [
        q
        for q in check_unit_qa(stat_list_unit, "Kekuatan, Kemauan, Fokus", style_profile=profile)
        if q.code == "qa_glossary_mismatch"
    ]

    delim_xlsx = tmp_path / "delim_only.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Review"
    ws.append(
        [
            "unit_id",
            "file_name",
            "location",
            "bucket",
            "speaker",
            "source_en",
            "translation_id",
            "qa_flags",
            "status",
            "occurrence_count",
            "unit_ids",
        ]
    )
    ws.append(
        [
            "u_fallback",
            "Map001.json",
            "loc1",
            "DIALOGUE",
            "Aldric",
            "Stay calm.",
            "Tetap tenang.",
            "",
            "translated",
            "1",
            ";;;",
        ]
    )
    wb.save(delim_xlsx)
    wb.close()

    with TranslationCache(tmp_path / "delim.db") as cache:
        imported = import_review_xlsx(delim_xlsx, cache)
        assert imported == 1


def test_qa_narrator_exempt_from_stiff_dialogue_and_adj_sekali_warnings() -> None:
    """Standard NARRATOR lines must not trigger casual-dialogue stiff/sekali warnings."""
    from lokarpg.core.models import PronounRule

    narr_codes = {"qa_stiff_dialogue_formal_words_warning", "qa_adj_sekali_warning"}
    sample_src = "However, that castle looked very big."
    sample_dst = "Namun kastil tersebut tampak besar sekali."

    # 1. Default style_profile=None and non-tier_3 NARRATOR profiles must NOT warn
    # (DIALOGUE/CHOICE).
    non_gaul_profiles: tuple[GameStyleProfile | None, ...] = (
        None,
        GameStyleProfile(
            genre_and_tone="Fantasy RPG",
            pronoun_matrix={
                "NARRATOR": PronounRule(
                    self_pronoun="none",
                    other_pronoun="kamu",
                    casualness_tier="tier_1_sopan_santai",
                )
            },
        ),
        GameStyleProfile(
            genre_and_tone="Slice of Life",
            pronoun_matrix={
                "NARRATOR": PronounRule(
                    self_pronoun="aku",
                    other_pronoun="kamu",
                    casualness_tier="tier_2_santai_natural",
                )
            },
        ),
    )
    for bucket in ("DIALOGUE", "CHOICE"):
        u_narr = _make_unit(f"narr_{bucket}", sample_src, bucket=bucket, speaker="NARRATOR")
        for profile in non_gaul_profiles:
            assert (
                check_unit_qa(
                    u_narr,
                    sample_dst,
                    style_profile=profile,
                    force_no_lingua=True,
                    only_codes=narr_codes,
                )
                == []
            )

    # 2. Explicit tier_3_sangat_gaul NARRATOR still triggers both warnings.
    gaul_profile = GameStyleProfile(
        genre_and_tone="Comedy",
        pronoun_matrix={
            "NARRATOR": PronounRule(
                self_pronoun="gue",
                other_pronoun="lu",
                casualness_tier="tier_3_sangat_gaul",
            )
        },
    )
    u_narr_dlg = _make_unit("narr_t3", sample_src, bucket="DIALOGUE", speaker="NARRATOR")
    gaul_issues = check_unit_qa(
        u_narr_dlg,
        sample_dst,
        style_profile=gaul_profile,
        force_no_lingua=True,
        only_codes=narr_codes,
    )
    assert {i.code for i in gaul_issues} == narr_codes

    # 3. Regular character dialogue still triggers both warnings.
    for char_speaker in ("Aldric", "Hero"):
        u_char = _make_unit(
            f"char_{char_speaker}", sample_src, bucket="DIALOGUE", speaker=char_speaker
        )
        char_issues = check_unit_qa(
            u_char,
            sample_dst,
            force_no_lingua=True,
            only_codes=narr_codes,
        )
        assert {i.code for i in char_issues} == narr_codes


def test_cli_translate_multi_provider_fallback_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lokarpg.cli import build_parser
    from lokarpg.translators.ai_client import DEFAULT_RATE_LIMITS_BY_PROVIDER

    parser = build_parser()
    parsed_args = parser.parse_args(
        [
            "translate",
            "game",
            "--mode",
            "ai",
            "--provider",
            "gemini",
            "--fallback",
            "groq:openai/gpt-oss-20b",
            "--fallback",
            "deepseek",
        ]
    )
    assert parsed_args.fallback == ["groq:openai/gpt-oss-20b", "deepseek"]

    monkeypatch.setitem(DEFAULT_RATE_LIMITS_BY_PROVIDER, "gemini", (60000, None))
    monkeypatch.setitem(DEFAULT_RATE_LIMITS_BY_PROVIDER, "groq", (60000, None))
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaCliPrimary111111")
    monkeypatch.setenv("GROQ_API_KEY", "gsk_CliFallback222222")

    game_copy = _copy_fixture_game(tmp_path / "cli_fb_game")
    db_path = tmp_path / "cli_fb.db"

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if request.url.host == "generativelanguage.googleapis.com":
            sys_txt = body.get("systemInstruction", {}).get("parts", [{}])[0].get("text", "")
            if "localization director" in sys_txt:
                prof = {"genre_and_tone": "Fantasi", "pronoun_entries": [], "glossary_entries": []}
                return httpx.Response(
                    200,
                    json={"candidates": [{"content": {"parts": [{"text": json.dumps(prof)}]}}]},
                )
            return httpx.Response(429, json={"error": {"message": "Requests per day exceeded"}})

        user_txt = body["messages"][-1]["content"]
        items_block = user_txt.split("TARGET ITEMS TO TRANSLATE:\n", 1)[-1]
        rows = [
            json.loads(line) for line in items_block.splitlines() if line.strip().startswith("{")
        ]
        lines = "\n".join(json.dumps({"id": r["id"], "text": f"Groq: {r['text']}"}) for r in rows)
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": lines}}]},
        )

    rc = cli_main(
        [
            "translate",
            str(game_copy),
            "--mode",
            "ai",
            "--provider",
            "gemini",
            "--fallback",
            "groq:openai/gpt-oss-20b",
            "--db",
            str(db_path),
        ],
        transport=httpx.MockTransport(handler),
    )
    assert rc == 0
    assert (game_copy / ".lokarpg" / "style_profile.yaml").is_file()

    with TranslationCache(db_path) as cache:
        job = cache.get_latest_job_for_project(game_copy)
        assert job is not None
        assert job.status == "completed"
        assert job.provider == "groq"
        prof = inspect_project(game_copy)
        prs = extract_project(prof)
        resolved, quar = resolve_cached_translations(prs, cache, job_id=job.job_id)
        assert not quar
        assert resolved


def test_qa_en_id_sync_forbidden_decades_contextual_sekali_cek_kata_and_clitics() -> None:
    """Verify EN->ID sync: haram mutlak, decade guard, adj+sekali, CEK-KATA, and escape clitics."""
    # 1. Haram mutlak additions (SFW): kedunguan, senantiasa, KBBI tech calques, stiff phrases.
    for bad_word in (
        "Itu hanya kedunguan belaka.",
        "Dia senantiasa berjaga di gerbang.",
        "Buka peramban sekarang juga.",
        "Ambil tangkapan layar layar ini.",
        "Tambahkan tagar di pesan itu.",
        "Ayo main gim baru ini.",
        "Cek jejaring sosial milikmu.",
        "Cari lewat mesin pencari itu.",
        "Perbarui basis data guild.",
        "Pasang perangkat lunak terbaru.",
        "Periksa perangkat keras komputer.",
        "Berlatih agar supaya menang.",
        "Dia sangat amat kelelahan.",
        "Apa kamu okay sekarang?",
        "Aku nggak bakal sudi datang.",
        "Aku enggak bakal sudi mundur.",
        "Aku gak bakal sudi ikut.",
        "Ya tuhanku, kenapa begini!",
        "Oh tuhanku, bahaya sekali!",
    ):
        u_bad = _make_unit("sync_fw", "Check this RPG dialogue line carefully.")
        flags = {i.code for i in check_unit_qa(u_bad, bad_word, force_no_lingua=True)}
        assert "qa_forbidden_word" in flags, bad_word

    # 2. Hyphenated loanword format bans including download/upload/screenshot.
    for bad_hyphen in (
        "File sudah di-download tadi.",
        "Aku lagi nge-download pembaruan.",
        "Foto itu sudah di-upload kemarin.",
        "Dia sedang nge-upload video.",
        "Layar itu sudah di-screenshot barusan.",
    ):
        u_h = _make_unit("sync_hy", "Check this RPG dialogue line carefully.")
        flags = {i.code for i in check_unit_qa(u_h, bad_hyphen, force_no_lingua=True)}
        assert "qa_forbidden_format" in flags, bad_hyphen

    # 3. Decades: explicit hyphenated decades fail; age/price/level/count pass; standalone warns.
    for bad_decade in (
        "Lagu tahun 1980-an sangat populer.",
        "Musik era 1990-an memang keren.",
        "Game tahun 2000-an masih seru.",
        "Tren 1980-an kembali lagi.",
        "Budaya 1990-an mulai bangkit.",
        "Kenangan 2000-an tak terlupakan.",
        "Film tahun 80-an itu klasik.",
        "Lagu tahun 90-an paling seru.",
        "Gaya era 80-an terasa retro.",
        "Musik era 90-an masih asyik.",
    ):
        u_dec = _make_unit("sync_dec_bad", "That song from the nineties is great.")
        flags = {i.code for i in check_unit_qa(u_dec, bad_decade, force_no_lingua=True)}
        assert "qa_forbidden_format" in flags, bad_decade

    for src_range, ok_range in (
        ("He is in his 20s now.", "Dia masih umur 20-an tahun."),
        ("She is in her 20s now.", "Dia berumur 20-an tahun."),
        ("He looks in his 30s now.", "Usianya sekitar 30-an sekarang."),
        ("It costs around 50k gold.", "Harganya cuma 50-an ribu."),
        ("This item costs 50k gold.", "Item ini harga 50-an ribu di toko."),
        ("Level 80 enemies are tough.", "Musuh di level 80-an sangat kuat."),
        ("Just pay 50 coins now.", "Bayar Rp 50-an saja cukup."),
        ("About 80 people gathered.", "Ada 80-an orang di alun-alun."),
        ("We waited 20 long years.", "Sudah 20-an tahun kami menunggu."),
    ):
        u_ok_dec = _make_unit("sync_dec_ok", src_range)
        issues = check_unit_qa(u_ok_dec, ok_range, force_no_lingua=True)
        assert issues == [], (ok_range, issues)

    standalone_issues = check_unit_qa(
        _make_unit("sync_dec_standalone", "That eighties style looks cool."),
        "Gaya 80-an dan 90-an terlihat keren.",
        force_no_lingua=True,
    )
    assert all(i.code != "qa_forbidden_format" for i in standalone_issues)
    assert any(
        i.code == "qa_cek_kata_warning" and i.severity == "warning" for i in standalone_issues
    )

    # 4. [adj] + sekali moved from qa_forbidden_word to contextual qa_adj_sekali_warning.
    for adj_sekali_line in (
        "Rencana itu bodoh sekali tau.",
        "Ruangan ini kecil sekali ya.",
        "Waktu tunggunya lama sekali deh.",
        "Dia berlari cepat sekali tadi.",
    ):
        u_casual = _make_unit("sync_adj_dlg", "That plan sounds really foolish today.")
        issues = check_unit_qa(u_casual, adj_sekali_line, register="santai", force_no_lingua=True)
        assert all(i.code != "qa_forbidden_word" for i in issues), adj_sekali_line
        assert any(i.code == "qa_adj_sekali_warning" and i.severity == "warning" for i in issues), (
            adj_sekali_line
        )

        for ok_bucket, ok_speaker, ok_reg in (
            ("SCROLL", "NARRATOR", None),
            ("UI_MENU", "NARRATOR", None),
            ("DIALOGUE", "King", None),
            ("DIALOGUE", "NARRATOR", None),
            ("DIALOGUE", "Hero", "formal"),
        ):
            u_ok = _make_unit(
                "sync_adj_ctx_ok",
                "This artifact is really tiny in the lore.",
                bucket=ok_bucket,  # type: ignore[arg-type]
                speaker=ok_speaker,
            )
            assert check_unit_qa(u_ok, adj_sekali_line, register=ok_reg, force_no_lingua=True) == []

    # Must NOT false-trigger on 'sekali lagi' or 'sekali pakai' meanings.
    for one_time_ok in (
        "Coba sekali lagi dengan penuh semangat!",
        "Ini ramuan murah sekali pakai untuk petualang.",
        "Serangan cepat sekali lagi tidak akan mempan!",
        "Ramuan ini hanya sekali pakai saja.",
    ):
        u_one = _make_unit("sync_one_time", "Try this single-use potion one more time!")
        issues = check_unit_qa(u_one, one_time_ok, register="santai", force_no_lingua=True)
        assert all(i.code != "qa_adj_sekali_warning" for i in issues), (one_time_ok, issues)

    # Contextual romantic terms must NOT trigger qa_forbidden_word.
    for romantic_ok in (
        "Selamat malam, sayangku.",
        "Kau selalu di hatiku, kekasihku.",
        "Wahai pujaan hati dalam syair lama.",
        "Dialah belahan jiwa dalam kisah kuno itu.",
    ):
        u_rom = _make_unit("sync_rom", "Good evening, my dear spouse.")
        issues = check_unit_qa(u_rom, romantic_ok, force_no_lingua=True)
        assert all(i.code != "qa_forbidden_word" for i in issues), (romantic_ok, issues)

    # 5. Contextual CEK-KATA & stat anti-false-positives (bujur timur, Daring Strike, HP).
    assert (
        check_unit_qa(
            _make_unit("sync_bujur_east", "Move toward East Longitude."),
            "Menuju arah bujur timur sekarang.",
            force_no_lingua=True,
        )
        == []
    )
    assert (
        check_unit_qa(
            _make_unit("sync_daring_en", "Use Daring Strike on the boss!"),
            "Pakai Daring Strike ke arah bos!",
            force_no_lingua=True,
        )
        == []
    )
    assert (
        check_unit_qa(
            _make_unit("sync_hp_ok", "Restores 50 HP immediately."),
            "Memulihkan 50 HP seketika.",
            force_no_lingua=True,
        )
        == []
    )

    # 6. RPG Maker text-printing code clitics (glued & hyphenated, including \str[...]).
    for bad_clitic in (
        r"Itu milik \N[1]ku sekarang.",
        r"Itu milik \N[1]-ku sekarang.",
        r"Ini tas \N[1]mu yang tertinggal.",
        r"Ini tas \N[1]-mu yang tertinggal.",
        r"Pedang \N[1]nya sangat tajam.",
        r"Pedang \N[1]-nya sangat tajam.",
        r"Milik \P[1]-ku yang hilang.",
        r"Skor \V[1]-nya tinggi.",
        r"Barang \str[1]ku sudah siap.",
        r"Barang \str[1]-nya sudah siap.",
        r"Milik \C[2]\str[1]\C[0]mu ini.",
        r"Milik \C[2]\str[1]\fi\C[0]ku ini.",
    ):
        u_cl = _make_unit("sync_cl_bad", r"That item belongs to \N[1] right now.")
        flags = {i.code for i in check_unit_qa(u_cl, bad_clitic, force_no_lingua=True)}
        assert "qa_glued_escape_clitic" in flags, bad_clitic
        assert "qa_forbidden_format" not in flags, bad_clitic

    for src_cl_ok, ok_clitic in (
        (r"That belongs to \N[1] right now.", r"Itu milik \N[1] ku sekarang."),
        (r"That item belongs to \N[1] now.", r"Barang itu milik \N[1] sekarang."),
        (r"Item \str[1] is ready right now.", r"Barang \str[1] ku sudah siap."),
        (r"Use \C[2]Potion\C[0] for \N[1] now!", r"Pakai \C[2]Ramuan\C[0]mu sekarang!"),
    ):
        u_cl_ok = _make_unit("sync_cl_ok", src_cl_ok)
        assert check_unit_qa(u_cl_ok, ok_clitic, force_no_lingua=True) == [], ok_clitic


def test_qa_end_punctuation_recognizes_cutoff_dashes_consistently() -> None:
    """Cutoff dashes (-, --, em-dash) pass when preserved and flag mismatch vs ellipsis."""
    from lokarpg.core.qa import _extract_end_punctuation

    assert _extract_end_punctuation("I thought you said-") == "-"
    assert _extract_end_punctuation(r"Wait--\.") == "--"
    assert _extract_end_punctuation("Wait—") == "—"

    for src, dst in (
        ("I thought you said-", "Kukira kamu bilang-"),
        (r"Wait--\.", r"Tunggu--\."),
        ("Wait—", "Tunggu—"),
        ("Wait...", "Tunggu..."),
    ):
        assert check_unit_qa(_make_unit("dash_ok", src), dst, force_no_lingua=True) == [], (
            src,
            dst,
        )

    for src, dst in (
        ("I thought you said-", "Kukira kamu bilang..."),
        ("I thought you said-", "Kukira kamu bilang"),
        ("Wait—", "Tunggu..."),
        ("Wait—", "Tunggu"),
        ("Wait--", "Tunggu..."),
        ("Wait...", "Tunggu-"),
    ):
        flags = {
            i.code for i in check_unit_qa(_make_unit("dash_bad", src), dst, force_no_lingua=True)
        }
        assert "qa_end_punctuation_mismatch" in flags, (src, dst)


def test_hapax_consonant_whitelist_accepts_indonesian_clusters_keeps_typos() -> None:
    """Standard Indonesian/loanword consonant clusters pass while real typos stay flagged."""
    from lokarpg.core.qa import audit_hapax_legomena

    valid_words = (
        "mengklik",
        "mengklaim",
        "transportasi",
        "inspirasi",
        "mengkhawatirkannya",
        "eksklusif",
        "mainstream",
        "anggrek",
        "mensyukuri",
        "abstrak",
        "sinkron",
    )
    typo_words = ("browsertku", "xtprw", "zqwpk", "ghty")

    units = [
        _make_unit(f"ok_{idx}", f"Inspect item {idx} carefully.") for idx in range(len(valid_words))
    ] + [_make_unit(f"bad_{idx}", f"Check line {idx} right now.") for idx in range(len(typo_words))]
    translations = {
        **{f"ok_{idx}": f"Periksa kata {word} ini." for idx, word in enumerate(valid_words)},
        **{f"bad_{idx}": f"Cek kata {word} sekarang." for idx, word in enumerate(typo_words)},
    }

    issues = audit_hapax_legomena(units, translations)
    flagged_ids = {iss.unit_id for iss in issues}
    for idx, word in enumerate(valid_words):
        assert f"ok_{idx}" not in flagged_ids, word
    for idx, word in enumerate(typo_words):
        assert f"bad_{idx}" in flagged_ids, word
    assert all(iss.code == "qa_hapax_consonant_anomaly" for iss in issues)


def test_wave_b_hapax_ngm_allowed_while_browsertku_flagged_and_still_english_proper_nouns() -> None:
    """Allow pandangmu (ngm), keep browsertku flagged, and avoid Oakridge still-English FP."""
    hapax_units = [
        _make_unit("h_ok", "From your point of view, right?"),
        _make_unit("h_bad", "Open your browser for a second."),
    ]
    hapax_dst = {
        "h_ok": "Dari sudut pandangmu, ya?",
        "h_bad": "Buka browsertku dulu sebentar.",
    }
    hapax_issues = audit_hapax_legomena(hapax_units, hapax_dst)
    hapax_ids = {iss.unit_id for iss in hapax_issues}
    assert "h_ok" not in hapax_ids
    assert "h_bad" in hapax_ids

    u_oak_short = _make_unit("oak_short", "Oakridge's office.")
    assert (
        check_unit_qa(
            u_oak_short,
            "Kantor Oakridge.",
            only_codes={"qa_still_english"},
        )
        == []
    )

    u_oak_long = _make_unit("oak_long", "Please check Oakridge's office right now.")
    long_issues = check_unit_qa(
        u_oak_long,
        "Oakridge's office is closed right now.",
        only_codes={"qa_still_english"},
    )
    assert any(iss.code == "qa_still_english" for iss in long_issues)


def test_wave_c_end_punctuation_strips_trailing_closing_quotes() -> None:
    """Allow EN inside-quote vs ID outside-quote punctuation while flagging real mismatch."""
    for src, dst in (
        (
            'The hint for the computer\'s password is "TWO."',
            'Petunjuk kata sandi komputer adalah "DUA".',
        ),
        (
            'Have you heard the term "any publicity is good publicity?"',
            'Pernahkah kamu mendengar istilah "publisitas apa pun adalah publisitas yang baik"?',
        ),
        ("He whispered, 'Wait...'", "Dia berbisik, 'Tunggu...'"),
    ):
        assert (
            check_unit_qa(
                _make_unit("q_ok", src),
                dst,
                force_no_lingua=True,
                only_codes={"qa_end_punctuation_mismatch"},
            )
            == []
        ), (src, dst)

    bad_flags = {
        i.code
        for i in check_unit_qa(
            _make_unit("q_bad", 'The hint is "TWO."'),
            'Petunjuknya "DUA"?',
            force_no_lingua=True,
            only_codes={"qa_end_punctuation_mismatch"},
        )
    }
    assert "qa_end_punctuation_mismatch" in bad_flags


def test_qa_ignores_bom_in_source_text_without_mutating_unit() -> None:
    """Ignore BOM (\\ufeff) in source_text during QA checks and keep unit.source_text intact."""
    from lokarpg.core.qa import _extract_end_punctuation

    assert _extract_end_punctuation("[ ELENA ] \\c[5]- Tekan X - \ufeff") == "-"
    assert _extract_end_punctuation("Hello.\ufeff") == "."

    cases = (
        ("[ ELENA ] \\c[5]- Tekan X - \ufeff", "[ ELENA ] \\c[5]- Tekan X -"),
        ("\ufeff[ ELENA ] Wait-\ufeff", "[ ELENA ] Tunggu-"),
        ("Hello.\ufeff", "Halo."),
        ("\ufeffElena: Hello!", "Elena: Halo!"),
    )
    for src, dst in cases:
        unit = _make_unit("bom_src", src)
        issues = check_unit_qa(unit, dst, force_no_lingua=True)
        codes = {i.code for i in issues}
        assert "qa_end_punctuation_mismatch" not in codes, (src, dst, issues)
        assert "qa_midword_truncation" not in codes, (src, dst, issues)
        assert unit.source_text == src


def test_qa_wave21_loanwords_and_seksi_sekali_rule() -> None:
    """New loanwords pass hapax QA; 'seksi sekali' is flagged and normalized for santai."""
    from lokarpg.core.qa import _CASUAL_ADJ_SEKALI_STEMS
    from lokarpg.l10n.en_id.postedit import PostEditor

    added_loanwords = (
        "stretching",
        "korsleting",
        "castle",
        "flame",
        "witch",
        "match",
        "catch",
        "watch",
        "sketch",
        "scratch",
        "switch",
        "patch",
        "glitch",
        "kitchen",
        "whistle",
        "wrestle",
    )
    units = [_make_unit(f"lw_{i}", f"Check word {i}.") for i in range(len(added_loanwords))]
    trans = {f"lw_{i}": f"Lihat kata {w} ini." for i, w in enumerate(added_loanwords)}
    assert audit_hapax_legomena(units, trans) == []

    assert "seksi" in _CASUAL_ADJ_SEKALI_STEMS
    u_seksi = _make_unit("seksi_santai", "You look so sexy today!", bucket="DIALOGUE")
    flags = {
        i.code
        for i in check_unit_qa(
            u_seksi,
            "Kamu kelihatan seksi sekali hari ini!",
            register="santai",
            force_no_lingua=True,
        )
    }
    assert "qa_adj_sekali_warning" in flags

    pe = PostEditor(default_register="santai")
    assert pe.postedit("Kamu seksi sekali!", bucket="DIALOGUE", speaker="Hero") == (
        "Kamu seksi banget!"
    )
    assert pe.postedit("Kamu seksi sekali!", bucket="NARRATION", speaker="Hero") == (
        "Kamu seksi sekali!"
    )

    # Confirm 'daring' remains contextual (EN "Daring Strike" stays clean).
    assert (
        check_unit_qa(
            _make_unit("daring_guard", "Use Daring Strike on the boss!"),
            "Pakai Daring Strike ke arah bos!",
            force_no_lingua=True,
        )
        == []
    )


def test_cli_keyring_multi_key_and_export_glossary_template(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lokarpg.cli import _resolve_api_keys
    from lokarpg.cli import main as cli_main
    from lokarpg.core.custom_rules import parse_custom_glossary_text
    from lokarpg.core.models import GameStyleProfile, GlossaryTerm
    from lokarpg.web.security import CredentialStore

    class _FakeKeyring:
        def __init__(self, data: dict[tuple[str, str], str]) -> None:
            self._data = dict(data)

        def get_password(self, service: str, username: str) -> str | None:
            return self._data.get((service, username))

        def set_password(self, service: str, username: str, password: str) -> None:
            self._data[(service, username)] = password

        def delete_password(self, service: str, username: str) -> None:
            self._data.pop((service, username), None)

    kr = _FakeKeyring({("rpgmv-id-translator", "gemini"): "kr-key-1"})
    monkeypatch.setenv("GEMINI_API_KEY", "kr-key-1, env-key-2, env-key-2, env-key-3")
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)

    store = CredentialStore(keyring_backend=kr)
    store.set_key("gemini", "sess-key-0", persist="session")
    keys = _resolve_api_keys("gemini", store=store)
    assert [k.get_secret_value() for k in keys] == [
        "sess-key-0",
        "kr-key-1",
        "env-key-2",
        "env-key-3",
    ]

    # Verify CLI translate forwards full deduplicated api_keys tuple to AIProviderConfig.
    game_root = tmp_path / "mv_keys"
    data_dir = game_root / "www" / "data"
    data_dir.mkdir(parents=True)
    (game_root / "www" / "index.html").write_text("<html></html>", encoding="utf-8")
    (data_dir / "System.json").write_text(
        json.dumps({"gameTitle": "Keys", "terms": {}}), encoding="utf-8"
    )
    (data_dir / "MapInfos.json").write_text("[]", encoding="utf-8")
    (data_dir / "CommonEvents.json").write_text(
        json.dumps([None, {"id": 1, "list": [{"code": 401, "indent": 0, "parameters": ["Hi"]}]}]),
        encoding="utf-8",
    )

    captured_cfgs: list[object] = []

    def _capture_store(*a: object, **kw: object) -> CredentialStore:
        return CredentialStore(keyring_backend=kr, **kw)

    import lokarpg.translators.ai_client as ai_client_mod

    real_cfg_cls = ai_client_mod.AIProviderConfig

    def _spy_cfg(*args: object, **kwargs: object) -> object:
        cfg = real_cfg_cls(*args, **kwargs)  # type: ignore[arg-type]
        captured_cfgs.append(cfg)
        return cfg

    monkeypatch.setattr("lokarpg.web.security.CredentialStore", _capture_store)
    monkeypatch.setattr(ai_client_mod, "AIProviderConfig", _spy_cfg)

    def _mock_ai(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sys_text = body.get("systemInstruction", {}).get("parts", [{}])[0].get("text", "")
        if "localization director" in sys_text:
            payload = {
                "genre_and_tone": "Fantasi",
                "pronoun_entries": [],
                "glossary_entries": [],
            }
            return httpx.Response(
                200,
                json={"candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}}]},
            )
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"text": json.dumps({"translations": [{"id": "0", "text": "Hai"}]})}
                            ]
                        }
                    }
                ]
            },
        )

    assert (
        cli_main(
            [
                "translate",
                str(game_root),
                "--mode",
                "ai",
                "--provider",
                "gemini",
                "--db",
                str(tmp_path / "keys.db"),
            ],
            transport=httpx.MockTransport(_mock_ai),
        )
        == 0
    )
    assert captured_cfgs
    assert [k.get_secret_value() for k in captured_cfgs[0].api_keys] == [  # type: ignore[attr-defined]
        "kr-key-1",
        "env-key-2",
        "env-key-3",
    ]

    # --export-glossary-template works without cache.db and comments out low-confidence entries.
    profile_path = tmp_path / "style_profile.yaml"
    profile = GameStyleProfile(
        game_title="Test JP",
        genre_and_tone="Fantasi",
        glossary={
            "蒼井海斗": GlossaryTerm(
                source="蒼井海斗",
                target="Aoi Kaito",
                category="Actors",
                confidence="high",
            ),
            "古文書": GlossaryTerm(
                source="古文書",
                target="Naskah Kuno",
                category="Items",
                confidence="low",
            ),
        },
    )
    profile.save_yaml(profile_path)
    tpl_out = tmp_path / "nested" / "glossary_template.yaml"
    assert (
        cli_main(
            [
                "export",
                str(game_root),
                "--profile",
                str(profile_path),
                "--export-glossary-template",
                str(tpl_out),
            ]
        )
        == 0
    )
    rendered = tpl_out.read_text(encoding="utf-8")
    assert "蒼井海斗:" in rendered
    assert "# 古文書:" in rendered
    parsed_glossary = parse_custom_glossary_text(rendered, label=tpl_out.name)
    assert "蒼井海斗" in parsed_glossary
    assert "古文書" not in parsed_glossary


def test_w4a1_export_glossary_template_source_auto(tmp_path: Path) -> None:
    en_game = _copy_fixture_game(tmp_path / "en_game")
    en_tpl = tmp_path / "en_tpl.yaml"
    assert cli_main(["export", str(en_game), "--export-glossary-template", str(en_tpl)]) == 0
    assert "(EN -> ID)" in en_tpl.read_text(encoding="utf-8")

    # Minimal JP MV game fixture.
    jp_game = _copy_fixture_game(tmp_path / "jp_game")
    map_path = jp_game / "www" / "data" / "Map001.json"
    if not map_path.is_file():
        map_path = jp_game / "data" / "Map001.json"
    map_data = json.loads(map_path.read_text(encoding="utf-8"))
    for ev in map_data.get("events", []):
        if not ev:
            continue
        for page in ev.get("pages", []):
            for cmd in page.get("list", []):
                if cmd.get("code") == 401 and cmd.get("parameters"):
                    cmd["parameters"][0] = "こんにちは世界、勇者よ冒険を始めよう！"
    map_path.write_text(json.dumps(map_data, ensure_ascii=False), encoding="utf-8")
    jp_tpl = tmp_path / "jp_tpl.yaml"
    assert cli_main(["export", str(jp_game), "--export-glossary-template", str(jp_tpl)]) == 0
    assert "(JA -> ID)" in jp_tpl.read_text(encoding="utf-8")

    # Invalid / empty folder safely falls back to EN header.
    dummy_dir = tmp_path / "empty_dummy"
    dummy_dir.mkdir()
    dummy_tpl = tmp_path / "dummy_tpl.yaml"
    assert cli_main(["export", str(dummy_dir), "--export-glossary-template", str(dummy_tpl)]) == 0
    assert "(EN -> ID)" in dummy_tpl.read_text(encoding="utf-8")


def test_wave2d_cli_free_mode_chunks_over_160_and_persists_progress_midrun(
    tmp_path: Path,
) -> None:
    """CLI free mode chunks >160 items and commits job_unit_progress after chunk 1."""
    import asyncio

    from lokarpg.core.cache import TranslationCache

    game = _copy_fixture_game(tmp_path / "big_mv")
    map_path = game / "www" / "data" / "Map001.json"
    if not map_path.is_file():
        map_path = game / "data" / "Map001.json"
    events = [None]
    for ev_i in range(1, 181):
        events.append(
            {
                "id": ev_i,
                "name": f"EV{ev_i:03d}",
                "note": "",
                "pages": [
                    {
                        "conditions": {},
                        "directionFix": False,
                        "image": {},
                        "list": [
                            {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                            {
                                "code": 401,
                                "indent": 0,
                                "parameters": [f"Hero visits unique house number {ev_i} today."],
                            },
                            {"code": 0, "indent": 0, "parameters": []},
                        ],
                        "moveFrequency": 3,
                        "moveRoute": {
                            "list": [{"code": 0, "parameters": []}],
                            "repeat": True,
                            "skippable": False,
                            "wait": False,
                        },
                        "moveSpeed": 3,
                        "moveType": 0,
                        "priorityType": 1,
                        "stepAnime": False,
                        "through": False,
                        "trigger": 0,
                        "walkAnime": True,
                    }
                ],
                "x": 0,
                "y": 0,
            }
        )
    map_path.write_text(json.dumps({"events": events}, ensure_ascii=False), encoding="utf-8")

    db_path = tmp_path / "big_free.db"
    batches = {"seen": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        import urllib.parse

        parsed = urllib.parse.parse_qs(request.content.decode("utf-8"))
        qs = parsed.get("q", [])
        if not qs:
            return httpx.Response(200, json=[])
        batches["seen"] += sum(1 for q in qs if "unique house" in q)
        if batches["seen"] > 160:
            raise KeyboardInterrupt("simulated Ctrl+C after chunk 1")
        return httpx.Response(
            200,
            json=[q.replace("Hero visits", "Pahlawan mengunjungi") for q in qs],
        )

    transport = httpx.MockTransport(handler)
    from lokarpg.cli import _run_translate_async, build_parser

    parser = build_parser()
    args = parser.parse_args(
        ["translate", str(game), "--mode", "free", "--db", str(db_path), "--yes"]
    )
    with pytest.raises(KeyboardInterrupt):
        asyncio.run(_run_translate_async(args, transport=transport))

    with TranslationCache(db_path) as cache:
        job = cache.get_latest_job_for_project(game)
        assert job is not None
        assert job.completed_units >= 160
        assert job.completed_units < job.total_units


def test_wave2c_export_review_xlsx_writes_custom_doc_props_roundtrip(tmp_path: Path) -> None:
    """export_review_xlsx writes 6 auto-repair custom_doc_props readable via read_only=True."""
    import openpyxl

    game = _copy_fixture_game(tmp_path / "xlsx_props_game")
    parsed = extract_project(inspect_project(game))
    out_xlsx = tmp_path / "review_props.xlsx"
    summary = {
        "attempted": 12,
        "accepted": 7,
        "rejected": 3,
        "failed": 2,
        "skipped": 4,
        "aborted_reason": "",
    }
    export_review_xlsx(parsed, {}, out_xlsx, repair_summary=summary)

    wb = openpyxl.load_workbook(out_xlsx, read_only=True)
    try:
        props = {p.name: p.value for p in wb.custom_doc_props.props}
    finally:
        wb.close()

    assert props["lokarpg_repair_attempted"] == 12
    assert props["lokarpg_repair_accepted"] == 7
    assert props["lokarpg_repair_rejected"] == 3
    assert props["lokarpg_repair_failed"] == 2
    assert props["lokarpg_repair_skipped"] == 4
    assert props["lokarpg_repair_aborted_reason"] == "none"

    # Non-empty aborted_reason round-trips verbatim.
    out_xlsx_abort = tmp_path / "review_props_abort.xlsx"
    export_review_xlsx(
        parsed,
        {},
        out_xlsx_abort,
        repair_summary={**summary, "aborted_reason": "transient_breaker_open"},
    )
    wb2 = openpyxl.load_workbook(out_xlsx_abort, read_only=True)
    try:
        props2 = {p.name: p.value for p in wb2.custom_doc_props.props}
    finally:
        wb2.close()
    assert props2["lokarpg_repair_aborted_reason"] == "transient_breaker_open"
