"""Comprehensive regression tests for LokaRPG v0.2.3 P1 and P2 packages."""

from __future__ import annotations

import asyncio
import json
import re
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest

from lokarpg import __version__
from lokarpg.cli import main as cli_main
from lokarpg.core.builder import build_patch_zip
from lokarpg.core.cache import TranslationCache
from lokarpg.core.models import (
    DatabaseTerms,
    FontInfo,
    GameStyleProfile,
    GlossaryTerm,
    ParsedProject,
    PluginFlags,
    ProjectProfile,
    TextUnit,
    TranslationItem,
)
from lokarpg.core.qa import check_unit_qa
from lokarpg.core.shield import (
    _split_tokens_by_sentence,
    collect_actor_shield_terms,
    collect_shield_terms,
    is_common_english_term,
    shield_text,
    tokenize_mv_escapes,
    unshield_text,
)
from lokarpg.engines.rm_json.inspector import inspect_project, write_mv_json
from lokarpg.engines.rm_json.parser import extract_project
from lokarpg.l10n.en_id.postedit import PostEditor, postedit_indonesian
from lokarpg.translators.ai_client import AIProviderConfig
from lokarpg.translators.ai_translator import AITranslator, translation_items_from_parsed
from lokarpg.translators.free_google import DEFAULT_SHORT_PHRASES_PATH, ShortPhraseDict
from lokarpg.web.security import validate_local_mv_project_path
from lokarpg.web.server import create_app


def _ai_json_resp(translations: list[dict[str, Any]]) -> httpx.Response:
    content = json.dumps({"translations": translations})
    return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})


def _make_ai_config() -> AIProviderConfig:
    return AIProviderConfig(
        provider="openai_compat",
        model_id="test-model",
        base_url="http://127.0.0.1:9999/v1",
        output_format="json_schema",
        max_retries=0,
        concurrency=1,
    )


def test_shield_sentence_split_honorifics_common_terms_and_actors(tmp_path: Path) -> None:
    # 1. _SENTENCE_SPLIT_RE does not split on title abbreviations like Mr. Bright or Dr. Light.
    tokens = tokenize_mv_escapes("Hello Mr. Bright and Dr. Light! How are you...")
    sentences = _split_tokens_by_sentence(tokens)
    assert len(sentences) == 2
    assert "".join(t.raw for t in sentences[0]) == "Hello Mr. Bright and Dr. Light! "
    assert "".join(t.raw for t in sentences[1]) == "How are you..."

    # 2. Honorific + proper noun locking protects surname/name while keeping honorific translatable.
    src = "Mr. Heroism met Mrs. Bright and Sir Alden."
    html_payload = shield_text(src, mode="free_html")
    assert "Mr." in html_payload.masked_text
    assert "Mrs." in html_payload.masked_text
    assert "Sir" in html_payload.masked_text
    assert "Heroism" not in html_payload.masked_text
    assert "Bright" not in html_payload.masked_text
    assert "Alden" not in html_payload.masked_text
    assert set(html_payload.name_map.values()) == {"Heroism", "Bright", "Alden"}

    hero_dummy = next(k for k, v in html_payload.name_map.items() if v == "Heroism")
    bright_dummy = next(k for k, v in html_payload.name_map.items() if v == "Bright")
    alden_dummy = next(k for k, v in html_payload.name_map.items() if v == "Alden")
    mt_html = f"Tuan {hero_dummy} bertemu Nyonya {bright_dummy} dan Tuan {alden_dummy}."
    assert unshield_text(mt_html, html_payload) == (
        "Tuan Heroism bertemu Nyonya Bright dan Tuan Alden."
    )

    plain_payload = shield_text("Dr. Light arrived.", mode="free_plain")
    assert "Dr." in plain_payload.masked_text
    assert "Light" not in plain_payload.masked_text
    assert "Light" in plain_payload.name_map.values()
    assert unshield_text(plain_payload.masked_text, plain_payload) == "Dr. Light arrived."

    # AI mode must NOT run honorific proper noun locking, while ALL-CAPS free mode preserves it.
    ai_payload = shield_text("Mr. Heroism is here.", mode="ai")
    assert "Heroism" in ai_payload.masked_text
    caps_payload = shield_text("MR. HEROISM IS HERE!", mode="free_html")
    assert not caps_payload.inline_map
    assert "Heroism" in caps_payload.name_map.values()
    assert unshield_text(caps_payload.masked_text, caps_payload) == "MR. HEROISM IS HERE!"

    # 3. Expanded COMMON_ENGLISH_TERMS and collect_actor_shield_terms.
    for role_word in ("hero", "guard", "king", "queen", "knight", "witch", "boss", "doctor"):
        assert is_common_english_term(role_word) is True

    db = DatabaseTerms(
        terms_by_table={
            "Actors": ("Hero", "Aldric", "Lyra", "HP"),
            "Items": ("Hero", "Guard", "Lunar Crest"),
        },
        protected_terms=frozenset({"Hero", "Aldric", "Lyra", "Lunar Crest"}),
    )
    assert collect_shield_terms(db) == ("Lunar Crest",)
    assert collect_actor_shield_terms(db) == ("Aldric", "Lyra")

    # 4. translation_items_from_parsed matches Actor names case-sensitively (plus ALL CAPS).
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    profile = ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path,
        data_dir=data_dir,
        game_title="Test",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=db,
    )
    from lokarpg.core.models import LogicScanReport

    parsed = ParsedProject(
        profile=profile,
        logic_scan=LogicScanReport(),
        units=(
            TextUnit(
                unit_id="u1",
                file_name="Map001.json",
                bucket="DIALOGUE",
                source_text="Aldric and Hero met lyra.",
                location="ev1",
            ),
            TextUnit(
                unit_id="u2",
                file_name="Map001.json",
                bucket="DIALOGUE",
                source_text="LOOK OUT, ALDRIC!",
                location="ev1",
            ),
        ),
    )
    items = translation_items_from_parsed(parsed)
    assert items[0].protected_terms == ("Aldric",)
    assert items[1].protected_terms == ("Aldric",)


def test_postedit_caps_non_printing_escapes_quotes_ellipsis_and_short_phrases() -> None:
    editor = PostEditor()

    assert (
        editor.postedit("SAYA memang tahu.", speaker="Hero", source_text="I do know.")
        == "Aku memang tahu."
    )
    assert editor.postedit("SAYA!", speaker="Hero", source_text="I!") == "Aku!"
    assert editor.postedit("HEY! ANDA!", speaker="Hero", source_text="HEY! YOU!") == "HEI! KAMU!"
    assert editor.postedit("Ya! aku datang.", speaker="Hero") == "Ya! Aku datang."
    assert editor.postedit(r"\{Anda yakin?\}", speaker="Hero") == r"\{Kamu yakin?\}"
    assert editor.postedit("“Anda benar.”", speaker="Hero") == '"Kamu benar."'
    assert editor.postedit("Tunggu...Anda di sini?", speaker="Hero") == "Tunggu... Kamu di sini?"
    assert (
        editor.postedit("Ini milik saya dan diri saya.", speaker="Hero")
        == "Ini milikku dan diriku."
    )
    assert (
        postedit_indonesian("SAYA memang tahu.", speaker="Hero", source_text="I do know.")
        == "Aku memang tahu."
    )

    phrases = ShortPhraseDict()
    assert phrases.lookup("You haven't.", "DIALOGUE") == "Kamu belum."
    assert phrases.lookup("I can't.", "DIALOGUE") == "Aku tidak bisa."
    assert phrases.lookup("I didn't!", "DIALOGUE") == "Aku tidak melakukannya!"
    assert phrases.lookup("You didn't.", "DIALOGUE") == "Kamu tidak melakukannya."
    raw_phrases = json.loads(DEFAULT_SHORT_PHRASES_PATH.read_text(encoding="utf-8"))
    assert not any(key.endswith("...") for key in raw_phrases["shared"])


def test_qa_and_style_profile_ignore_common_non_actor_keep_terms() -> None:
    yaml_text = (
        "genre_and_tone: Slice of life RPG\n"
        "glossary:\n"
        "  Candy:\n"
        "    mode: keep\n"
        "    category: Items\n"
        "    target: ''\n"
        "  Aldric:\n"
        "    mode: keep\n"
        "    category: Actors\n"
        "    target: ''\n"
    )
    loaded = GameStyleProfile.from_yaml(yaml_text)
    assert "Candy" not in loaded.glossary
    assert "Aldric" in loaded.glossary

    # Even if an un-filtered in-memory profile holds Candy: keep (Items), QA must not flag it.
    unfiltered_profile = GameStyleProfile(
        genre_and_tone="Slice of life RPG",
        glossary={
            "Candy": GlossaryTerm(mode="keep", category="Items", target=""),
            "Aldric": GlossaryTerm(mode="keep", category="Actors", target=""),
        },
    )
    unit = TextUnit(
        unit_id="m1",
        file_name="Map001.json",
        bucket="DIALOGUE",
        source_text="Aldric gave me Candy.",
        location="ev1",
    )
    ok_issues = check_unit_qa(
        unit,
        "Aldric memberiku Permen.",
        style_profile=unfiltered_profile,
        force_no_lingua=True,
    )
    assert not any(iss.code == "qa_glossary_mismatch" for iss in ok_issues)

    missing_actor_issues = check_unit_qa(
        unit,
        "Dia memberiku Permen.",
        style_profile=unfiltered_profile,
        force_no_lingua=True,
    )
    assert any(iss.code == "qa_glossary_mismatch" for iss in missing_actor_issues)


def test_ai_translator_short_phrases_dedup_retry_feedback_and_qa_retry(tmp_path: Path) -> None:
    cfg = _make_ai_config()

    # 1. ShortPhraseDict bypasses UI_MENU/CHOICE/BATTLE_LOG, not DIALOGUE ("Follow me.").
    api_requests: list[dict[str, Any]] = []

    def handler_dedup(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        api_requests.append(body)
        user_txt = body["messages"][1]["content"]
        rows = [
            json.loads(line)
            for line in user_txt.split("TARGET ITEMS TO TRANSLATE:\n", 1)[1].splitlines()
            if line.strip()
        ]
        translations = []
        for row in rows:
            if row["text"] == "Follow me.":
                if row.get("addressee") == "King":
                    translations.append({"id": row["id"], "text": "Ikuti hamba, Baginda."})
                else:
                    translations.append({"id": row["id"], "text": "Ikuti aku."})
            else:
                translations.append({"id": row["id"], "text": "Halo dunia."})
        return _ai_json_resp(translations)

    db_path = tmp_path / "ai_p1.db"
    items = [
        TranslationItem(unit_id="ui1", source_text="Cancel", bucket="UI_MENU"),
        TranslationItem(unit_id="ch1", source_text="Yes", bucket="CHOICE"),
        TranslationItem(unit_id="bt1", source_text="Victory!", bucket="BATTLE_LOG"),
        TranslationItem(
            unit_id="d1",
            source_text="Hello world.",
            bucket="DIALOGUE",
            speaker="Lyra",
            file_name="Map001.json",
            event_id="ev1",
        ),
        TranslationItem(
            unit_id="d2",
            source_text="Hello world.",
            bucket="DIALOGUE",
            speaker="Lyra",
            file_name="Map002.json",
            event_id="ev2",
        ),
        TranslationItem(
            unit_id="f1",
            source_text="Follow me.",
            bucket="DIALOGUE",
            speaker="Aldric",
            addressee=None,
            file_name="Map003.json",
            event_id="ev1",
        ),
        TranslationItem(
            unit_id="f2",
            source_text="Follow me.",
            bucket="DIALOGUE",
            speaker="Aldric",
            addressee="King",
            file_name="Map004.json",
            event_id="ev1",
        ),
    ]

    async def run_dedup() -> Any:
        with TranslationCache(db_path) as cache:
            async with AITranslator(
                cfg,
                cache=cache,
                transport=httpx.MockTransport(handler_dedup),
            ) as tr:
                first = await tr.translate_batch(items)
                second = await tr.translate_batch(items)
                return first, second

    first_res, second_res = asyncio.run(run_dedup())
    assert first_res.stats["short_phrase_hits"] == 3
    assert first_res.stats["dedup_hits"] == 1
    # Micro-maps pack together: d1 (d2 deduped), f1, and f2 (different addressee) in 1 batch.
    assert len(api_requests) == 1
    assert first_res.stats["api_calls"] == 1
    by_id = {r.unit_id: r for r in first_res.results}
    assert by_id["ui1"].translated_text == "Batal"
    assert by_id["ch1"].translated_text == "Ya"
    assert by_id["bt1"].translated_text == "Menang!"
    assert by_id["d2"].translated_text == "Halo dunia."
    assert by_id["f1"].translated_text == "Ikuti aku."
    assert by_id["f2"].translated_text == "Ikuti hamba, Baginda."
    assert all(r.from_cache for r in second_res.results)

    # 2. Singleton retry sends diagnostic <retry_feedback> with ValidationIssue code.
    retry_prompts: list[str] = []

    def handler_val_retry(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_txt = body["messages"][1]["content"]
        retry_prompts.append(user_txt)
        if len(retry_prompts) == 1:
            text = "Halo tanpa tag!"
        else:
            text = "Halo <N1>!"
        return _ai_json_resp([{"id": 0, "text": text}])

    async def run_val_retry() -> Any:
        async with AITranslator(
            cfg,
            transport=httpx.MockTransport(handler_val_retry),
            use_short_phrases=False,
        ) as tr:
            return await tr.translate_batch(
                [TranslationItem(unit_id="v1", source_text=r"Hello \N[1]!", bucket="DIALOGUE")]
            )

    val_res = asyncio.run(run_val_retry())
    assert len(retry_prompts) == 2
    assert "<retry_feedback>" in retry_prompts[1]
    assert "[layer1_token_mismatch]" in retry_prompts[1]
    assert val_res.results[0].translated_text == r"Halo \N[1]!"
    assert val_res.results[0].quarantined is False

    # 3a. QA-triggered selective retry improves untranslated output on 1 retry.
    qa_prompts_ok: list[str] = []

    def handler_qa_ok(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_txt = body["messages"][1]["content"]
        qa_prompts_ok.append(user_txt)
        text = (
            "Please wait outside the gate."
            if len(qa_prompts_ok) == 1
            else "Tolong tunggu di luar gerbang."
        )
        return _ai_json_resp([{"id": 0, "text": text}])

    async def run_qa_ok() -> Any:
        async with AITranslator(
            cfg,
            transport=httpx.MockTransport(handler_qa_ok),
            qa_retry_enabled=True,
        ) as tr:
            return await tr.translate_batch(
                [
                    TranslationItem(
                        unit_id="q1",
                        source_text="Please wait outside the gate.",
                        bucket="DIALOGUE",
                    )
                ]
            )

    qa_ok_res = asyncio.run(run_qa_ok())
    assert len(qa_prompts_ok) == 2
    assert "<retry_feedback>" in qa_prompts_ok[1]
    assert "[qa_untranslated_exact]" in qa_prompts_ok[1]
    assert qa_ok_res.results[0].translated_text == "Tolong tunggu di luar gerbang."
    assert qa_ok_res.results[0].quarantined is False
    assert qa_ok_res.stats["retries"] == 1

    # 3b. If QA retry fails validation/refusal, preserve initial valid translation (no quarantine).
    qa_prompts_fail: list[str] = []

    def handler_qa_fail(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        qa_prompts_fail.append(body["messages"][1]["content"])
        if len(qa_prompts_fail) == 1:
            text = "Please wait <N1> at the gate."
        else:
            text = "Tolong tunggu tanpa token di gerbang."  # drops <N1> -> validation fail
        return _ai_json_resp([{"id": 0, "text": text}])

    async def run_qa_fail() -> Any:
        async with AITranslator(
            cfg,
            transport=httpx.MockTransport(handler_qa_fail),
            qa_retry_enabled=True,
        ) as tr:
            return await tr.translate_batch(
                [
                    TranslationItem(
                        unit_id="q2",
                        source_text=r"Please wait \N[1] at the gate.",
                        bucket="DIALOGUE",
                    )
                ]
            )

    qa_fail_res = asyncio.run(run_qa_fail())
    assert len(qa_prompts_fail) == 2
    assert qa_fail_res.results[0].quarantined is False
    assert qa_fail_res.results[0].translated_text == r"Please wait \N[1] at the gate."
    assert qa_fail_res.stats["quarantined"] == 0


@pytest.mark.anyio
async def test_web_ui_step4_step5_polish_preserves_csp_and_no_innerhtml() -> None:
    app = create_app(port=18470, session_token="p2-tok-456")
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18470") as client:
        root = await client.get("/")
        assert root.status_code == 200
        csp = root.headers.get("content-security-policy", "")
        assert "default-src 'self'" in csp
        assert "'unsafe-inline'" not in csp

        html = root.text
        assert 'id="live-stage-title"' in html
        assert 'id="live-stage-desc"' in html
        assert 'id="cov-asset-note"' in html
        assert not re.search(r"\son[a-z]+\s*=", html, re.IGNORECASE)
        assert not re.search(r"<[a-z][^>]*\sstyle\s*=", html, re.IGNORECASE)

        js_resp = await client.get("/static/app.js")
        assert js_resp.status_code == 200
        js_text = js_resp.text
        assert "innerHTML" not in js_text
        assert not re.search(r"https?://", js_text, re.IGNORECASE)
        assert "live-stage-title" in js_text
        assert "live-stage-desc" in js_text
        assert "cov-asset-note" in js_text
        assert "commands_skipped_asset_bound" in js_text
        assert "Terjemahan Selesai" in js_text


def test_layout_resolution_supports_three_folder_levels_and_loose_data_dir(tmp_path: Path) -> None:
    game_root = tmp_path / "mv_project"
    www_dir = game_root / "www"
    data_dir = www_dir / "data"
    data_dir.mkdir(parents=True)
    (www_dir / "js").mkdir()
    (www_dir / "img" / "menus").mkdir(parents=True)
    (www_dir / "img" / "menus" / "Item.png").write_bytes(b"PNG")
    (www_dir / "js" / "plugins.js").write_text(
        'var $plugins = [{"name": "MOG_SceneMenu", "status": true, "parameters": {}}];\n',
        encoding="utf-8",
    )

    sys_payload = {
        "gameTitle": "Three Level Quest",
        "locale": "en_US",
        "currencyUnit": "G",
        "terms": {
            "basic": ["Level"],
            "params": ["Max HP"],
            "commands": ["Fight", "Item"],
            "messages": {"alwaysDash": "Always Dash"},
        },
    }
    map_payload = {
        "displayName": "Town",
        "events": [
            None,
            {
                "id": 1,
                "name": "NPC",
                "pages": [
                    {
                        "list": [
                            {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
                            {"code": 401, "indent": 0, "parameters": ["Hello traveler."]},
                            {"code": 0, "indent": 0, "parameters": []},
                        ]
                    }
                ],
            },
        ],
    }
    write_mv_json(data_dir / "System.json", sys_payload)
    write_mv_json(data_dir / "Map001.json", map_payload)

    for candidate in (game_root, www_dir, data_dir):
        assert validate_local_mv_project_path(str(candidate)) == candidate.resolve()
        prof = inspect_project(candidate)
        assert prof.app_root == www_dir.resolve()
        assert prof.data_dir == data_dir.resolve()

    data_prof = inspect_project(data_dir)
    assert data_prof.project_root == game_root.resolve()
    assert data_prof.has_img_dir is True
    assert "item" in data_prof.asset_bound_ui_stems
    assert "MOG_SceneMenu" in data_prof.plugins.mog_plugins

    parsed_from_data = extract_project(data_prof)
    dlg_uid_www = next(u.unit_id for u in parsed_from_data.units if u.bucket == "DIALOGUE")
    zip_www, manifest_www = build_patch_zip(
        parsed_from_data,
        {dlg_uid_www: "Halo pelancong."},
        tmp_path / "www_patch.zip",
    )
    assert manifest_www["data_prefix"] == "www/data"
    with zipfile.ZipFile(zip_www, "r") as zf:
        names = set(zf.namelist())
        assert "www/data/Map001.json" in names
        assert not any(name.startswith("./") for name in names)

    # Detect MZ when rmmz_core.js exists while scanning www/data directly.
    mz_marker = www_dir / "js" / "rmmz_core.js"
    mz_marker.write_text("// mz", encoding="utf-8")
    mz_prof = inspect_project(data_dir)
    assert mz_prof.engine == "mz"
    assert mz_prof.engine_display_name == "RPG Maker MZ"
    assert mz_prof.app_root == www_dir.resolve()

    # Loose data directory containing System.json + Map001.json directly.
    loose_dir = tmp_path / "loose_data_bundle"
    loose_dir.mkdir()
    write_mv_json(loose_dir / "System.json", sys_payload)
    write_mv_json(loose_dir / "Map001.json", map_payload)

    assert validate_local_mv_project_path(str(loose_dir)) == loose_dir.resolve()
    loose_prof = inspect_project(loose_dir)
    assert loose_prof.project_root == loose_dir.resolve()
    assert loose_prof.app_root == loose_dir.resolve()
    assert loose_prof.data_dir == loose_dir.resolve()
    assert loose_prof.has_img_dir is False

    loose_parsed = extract_project(loose_prof)
    dlg_uid_loose = next(u.unit_id for u in loose_parsed.units if u.bucket == "DIALOGUE")
    zip_loose, manifest_loose = build_patch_zip(
        loose_parsed,
        {dlg_uid_loose: "Halo pelancong."},
        tmp_path / "loose_patch.zip",
    )
    assert manifest_loose["data_prefix"] == "data"
    with zipfile.ZipFile(zip_loose, "r") as zf:
        names = set(zf.namelist())
        assert "data/Map001.json" in names
        assert not any(name.startswith("./") for name in names)


def test_cli_version_flag_prints_package_version_and_exits_zero(
    capsys: pytest.CaptureFixture[str],
) -> None:
    for flag in ("--version", "-V"):
        with pytest.raises(SystemExit) as exc_info:
            cli_main([flag])
        assert exc_info.value.code == 0
        captured = capsys.readouterr()
        assert captured.out.strip() == f"LokaRPG {__version__}"
