"""Phase 5 regression & integration tests for JP -> ID audit hotfixes."""

from __future__ import annotations

import asyncio
import json
import zipfile
from pathlib import Path
from typing import Any

import pytest
import yaml

from lokarpg.cli import main as cli_main
from lokarpg.core.builder import build_patch_zip
from lokarpg.core.cache import TranslationCache, compute_free_rules_fingerprint
from lokarpg.core.custom_rules import parse_custom_qa_rules_text
from lokarpg.core.models import (
    BatchTranslationResult,
    DatabaseTerms,
    FontInfo,
    GameStyleProfile,
    GlossaryTerm,
    LogicScanReport,
    ParsedProject,
    PluginFlags,
    ProjectProfile,
    TextUnit,
    TranslatedItemResult,
    TranslationItem,
    UnitProgressRecord,
)
from lokarpg.core.qa import check_unit_qa, run_qa
from lokarpg.core.shield import shield_text
from lokarpg.core.validator import validate_translation
from lokarpg.engines.rm_json.inspector import inspect_project
from lokarpg.engines.rm_json.logic_scanner import scan_project_logic
from lokarpg.engines.rm_json.parser import extract_project
from lokarpg.translators.ai_client import estimate_translation_cost
from lokarpg.translators.ai_translator import AITranslator
from lokarpg.translators.free_google import FreeGoogleTranslator
from lokarpg.web.job_manager import (
    JobManager,
    _build_progress_updates,
    _count_route_units,
    _JobProgressState,
)


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _make_minimal_jp_project(
    root: Path,
    *,
    engine: str = "mv",
    speaker_name: str = "",
    map_filename: str = "Map001.json",
    dialogue_lines: tuple[str, ...] = ("こんにちは、世界！",),
) -> Path:
    data_dir = root / "data"
    if engine == "mz":
        (root / "js").mkdir(parents=True, exist_ok=True)
        (root / "js" / "rmmz_core.js").write_text("// rmmz", encoding="utf-8")
    else:
        (root / "js").mkdir(parents=True, exist_ok=True)
        (root / "js" / "rpg_core.js").write_text("// rpgmv", encoding="utf-8")

    sys_data: dict[str, Any] = {
        "gameTitle": "テストゲーム",
        "versionId": 1,
        "encryptionKey": "",
        "terms": {
            "basic": ["レベル", "Lv", "ＨＰ", "HP", "ＭＰ", "MP", "ＴＰ", "TP", "経験値", "EXP"],
            "commands": ["戦う", "逃げる", "攻撃", "防御", "アイテム"],
            "params": ["最大ＨＰ", "最大ＭＰ", "攻撃力", "防御力"],
            "messages": {
                "alwaysDash": "常時ダッシュ",
                "commandRemember": "コマンド記憶",
            },
        },
    }
    if engine == "mz":
        sys_data["advanced"] = {"screenWidth": 816, "screenHeight": 624, "fontSize": 26}
    _write_json(data_dir / "System.json", sys_data)
    _write_json(data_dir / "Actors.json", [None, {"id": 1, "name": "勇者", "nickname": ""}])
    _write_json(data_dir / "Classes.json", [None])
    _write_json(data_dir / "Skills.json", [None])
    _write_json(data_dir / "Items.json", [None])
    _write_json(data_dir / "Weapons.json", [None])
    _write_json(data_dir / "Armors.json", [None])
    _write_json(data_dir / "Enemies.json", [None])
    _write_json(data_dir / "States.json", [None])
    _write_json(data_dir / "CommonEvents.json", [None])
    _write_json(data_dir / "Troops.json", [None])
    _write_json(
        data_dir / "MapInfos.json",
        [None, {"id": 1, "name": "村", "parentId": 0, "order": 1}],
    )

    header_params: list[Any] = ["", 0, 0, 2]
    if engine == "mz":
        header_params.append(speaker_name)
    cmds: list[dict[str, Any]] = [{"code": 101, "indent": 0, "parameters": header_params}]
    for line in dialogue_lines:
        cmds.append({"code": 401, "indent": 0, "parameters": [line]})
    cmds.append({"code": 0, "indent": 0, "parameters": []})
    _write_json(
        data_dir / map_filename,
        {
            "displayName": "始まりの村",
            "events": [
                None,
                {
                    "id": 1,
                    "name": "EV001",
                    "pages": [{"list": cmds}],
                },
            ],
        },
    )
    return root


def _make_unit(
    source_text: str,
    *,
    unit_id: str = "u1",
    bucket: str = "DIALOGUE",
    speaker: str = "NARRATOR",
) -> TextUnit:
    return TextUnit(
        unit_id=unit_id,
        file_name="Map001.json",
        bucket=bucket,  # type: ignore[arg-type]
        source_text=source_text,
        speaker=speaker,
        location="event:1",
    )


def _make_project(units: list[TextUnit], protected_terms: tuple[str, ...] = ()) -> ParsedProject:
    profile = ProjectProfile(
        project_root=Path("."),
        app_root=Path("."),
        data_dir=Path("."),
        game_title="JP Phase 5",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(protected_terms=frozenset(protected_terms)),
    )
    return ParsedProject(
        profile=profile,
        logic_scan=LogicScanReport(),
        units=tuple(units),
    )


def test_build_patch_zip_translates_jp_system_json(tmp_path: Path) -> None:
    game_dir = _make_minimal_jp_project(tmp_path / "game")
    profile = inspect_project(game_dir)
    parsed = extract_project(profile, source_lang="ja")
    zip_out = tmp_path / "patch-id.zip"

    build_patch_zip(parsed, {}, zip_out, source_lang="ja")

    with zipfile.ZipFile(zip_out, "r") as zf:
        sys_patched = json.loads(zf.read("data/System.json").decode("utf-8"))
    assert sys_patched["terms"]["commands"][0] == "Bertarung"
    assert sys_patched["terms"]["commands"][1] == "Kabur"
    assert sys_patched["terms"]["messages"]["alwaysDash"] == "Selalu Lari"


def test_extract_project_mz_jp_speaker_namebox_auto_ja_en(tmp_path: Path) -> None:
    game_dir = _make_minimal_jp_project(
        tmp_path / "mz_game",
        engine="mz",
        speaker_name="村長",
    )
    profile = inspect_project(game_dir)

    parsed_auto = extract_project(profile, source_lang="auto")
    parsed_ja = extract_project(profile, source_lang="ja")
    parsed_en = extract_project(profile, source_lang="en")

    assert any(
        u.source_text == "村長" and u.unit_id.endswith(":speaker") for u in parsed_auto.units
    )
    assert any(u.source_text == "村長" and u.unit_id.endswith(":speaker") for u in parsed_ja.units)
    assert not any(
        u.source_text == "村長" and u.unit_id.endswith(":speaker") for u in parsed_en.units
    )


def test_four_digit_map_file_scanned_and_extracted(tmp_path: Path) -> None:
    game_dir = _make_minimal_jp_project(
        tmp_path / "map1000_game",
        map_filename="Map1000.json",
        dialogue_lines=("千番目の地図だ。",),
    )
    profile = inspect_project(game_dir)
    scan = scan_project_logic(profile)
    parsed = extract_project(profile, source_lang="ja")

    assert any(
        u.file_name == "Map1000.json" and "千番目の地図だ" in u.source_text for u in parsed.units
    )
    assert scan is not None


def test_logic_scanner_scans_four_digit_map_file(tmp_path: Path) -> None:
    game_dir = _make_minimal_jp_project(tmp_path / "map1000_scan", map_filename="Map1000.json")
    map_path = game_dir / "data" / "Map1000.json"
    map_data = json.loads(map_path.read_text(encoding="utf-8"))
    map_data["events"][1]["pages"][0]["list"].insert(
        0,
        {"code": 355, "indent": 0, "parameters": ['var key = "SECRET_FLAG_1000";']},
    )
    _write_json(map_path, map_data)

    profile = inspect_project(game_dir)
    scan = scan_project_logic(profile)
    assert "SECRET_FLAG_1000" in scan.protected_literals


def test_estimate_translation_cost_jp_not_zero() -> None:
    jp_items = [
        TranslationItem(
            unit_id="u1",
            source_text="こんにちは、勇者様。冒険の準備はできましたか？",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="u2",
            source_text="はい",
            bucket="CHOICE",
        ),
    ]
    for mode in ("ai", "free", "hybrid"):
        est = estimate_translation_cost(
            jp_items,
            provider="gemini",
            model_id="gemini-2.5-flash",
            mode=mode,
            source_lang="ja",
        )
        assert est.skipped_units == 0, f"mode={mode} wrongly skipped JP items"
        assert est.ai_units + est.free_units == 2
        if mode == "ai":
            assert est.input_tokens > 0


def test_shield_text_normalize_true_source_lang_ja() -> None:
    payload = shield_text("こんにちは、世界！", normalize=True, source_lang="ja")
    assert payload.skip_translation is False
    assert "こんにちは" in payload.masked_text


def test_validator_strips_ruby_on_mixed_jp_ascii_and_accepts_source_lang() -> None:
    src = r"\N[1]の\RB[魔法,まほう]HP100"
    # Even without explicit source_lang, mixed JP + ASCII should not lose strip_ruby_tags
    res_auto = validate_translation(src, r"\N[1] sihir HP100", bucket="DIALOGUE")
    res_ja = validate_translation(src, r"\N[1] sihir HP100", bucket="DIALOGUE", source_lang="ja")
    # Ruby tags are stripped during normalization, so explicit source_lang="ja" must be accepted
    assert res_auto.valid is res_ja.valid
    # Pure English lines without explicit source_lang must stay on "en" (not strip ruby as "ja")
    import unittest.mock as _mock

    import lokarpg.core.validator as validator_mod

    seen_langs: list[str] = []
    orig_norm = validator_mod.normalize_for_translation

    def _spy_norm(text: str, **kwargs: Any) -> Any:
        seen_langs.append(str(kwargs.get("source_lang")))
        return orig_norm(text, **kwargs)

    with _mock.patch.object(validator_mod, "normalize_for_translation", _spy_norm):
        validate_translation(r"Hello \RB[Hero,hero]", "Halo Hero", bucket="DIALOGUE")
        validate_translation(src, r"\N[1] sihir HP100", bucket="DIALOGUE")
    assert seen_langs == ["en", "ja"]
    # Pure ruby with empty/punct stripped base must not falsely fail empty_translation_body
    res_empty_base = validate_translation(r"\N[1]\RB[勇者,ゆうしゃ]", "", source_lang="ja")
    assert not res_empty_base.valid


def test_compute_free_rules_fingerprint_jp_independent_of_en() -> None:
    fp_default = compute_free_rules_fingerprint()
    fp_en = compute_free_rules_fingerprint(source_lang="en")
    fp_ja = compute_free_rules_fingerprint(source_lang="ja")
    assert fp_default == fp_en
    assert fp_ja != fp_en


def test_custom_rules_optional_branch_limit() -> None:
    ok_yaml = yaml.safe_dump(
        {
            "replacements": [
                {"pattern": r"(?:sang )?raja", "replacement": "raja"},
                {"pattern": r"(?:di|ke)?sana", "replacement": "sana"},
            ]
        },
        allow_unicode=True,
    )
    rules = parse_custom_qa_rules_text(ok_yaml)
    assert len(rules.replacements) == 2

    bad_yaml = yaml.safe_dump(
        {
            "replacements": [
                {"pattern": r"(?:a|a)?(?:a|a)?(?:a|a)?(?:a|a)?", "replacement": "x", "regex": True},
            ]
        },
        allow_unicode=True,
    )
    with pytest.raises(ValueError, match="optional"):
        parse_custom_qa_rules_text(bad_yaml)

    nested_bypass_yaml = yaml.safe_dump(
        {
            "replacements": [
                {
                    "pattern": r"((?:a|aa)(?:b|bb)(?:c|cc)(?:d|dd))?",
                    "replacement": "x",
                    "regex": True,
                },
            ]
        },
        allow_unicode=True,
    )
    with pytest.raises(ValueError, match="optional"):
        parse_custom_qa_rules_text(nested_bypass_yaml)


def test_game_style_profile_from_yaml_rejects_alias_bomb() -> None:
    bomb = """
genre_and_tone: &tone "Fantasy"
pronoun_rules:
  default_player: *tone
glossary: {}
"""
    with pytest.raises(yaml.YAMLError):
        GameStyleProfile.from_yaml(bomb)


def test_check_unit_qa_without_context_matches_run_qa_jp() -> None:
    unit = _make_unit("冒険者ギルドのHP回復薬を使った。")
    profile = GameStyleProfile(
        genre_and_tone="Fantasy RPG",
        glossary={
            "冒険者ギルド": GlossaryTerm(
                source="冒険者ギルド",
                target="冒険者ギルド",
                mode="keep",
                category="Locations",
            ),
            "HP": GlossaryTerm(
                source="HP",
                target="HP",
                mode="keep",
                category="Stats",
            ),
        },
    )
    dst = "Menggunakan ramuan pemulih HP milik 冒険者ギルド."
    parsed = _make_project([unit])
    direct = check_unit_qa(
        unit,
        dst,
        style_profile=profile,
        source_lang="ja",
        force_no_lingua=True,
    )
    report = run_qa(
        parsed,
        {unit.unit_id: dst},
        style_profile=profile,
        source_lang="ja",
        force_no_lingua=True,
    )
    assert {i.code for i in direct} == {i.code for i in report.issues}


def test_web_count_route_units_and_build_progress_updates_jp() -> None:
    items = [
        TranslationItem(unit_id="u1", source_text="こんにちは、世界！", bucket="DIALOGUE"),
        TranslationItem(unit_id="u2", source_text="はい", bucket="CHOICE"),
    ]
    ai_units, free_units = _count_route_units(items, "hybrid", source_lang="ja")
    assert ai_units + free_units == 2

    merged = {
        "u1": TranslatedItemResult(
            unit_id="u1",
            source_text="こんにちは、世界！",
            translated_text="Halo, dunia!",
            origin="draft_mt",
        ),
        "u2": TranslatedItemResult(
            unit_id="u2",
            source_text="はい",
            translated_text="Ya",
            origin="draft_mt",
        ),
    }
    updates, d_tr, d_qa, d_sk = _build_progress_updates(
        "job-jp",
        items,
        merged,
        {"u1": "k1", "u2": "k2"},
        source_lang="ja",
    )
    assert d_sk == 0
    assert d_qa == 0
    assert d_tr == 2
    assert {u.status for u in updates} == {"translated"}

    sample_unit = _make_unit("こんにちは、世界！")
    assert JobManager._manual_key_for_unit(
        sample_unit, source_lang="ja"
    ) != JobManager._manual_key_for_unit(sample_unit, source_lang="en")


def test_web_hybrid_loop_routes_pure_jp_items(tmp_path: Path) -> None:
    game_dir = _make_minimal_jp_project(
        tmp_path / "web_hybrid_game",
        dialogue_lines=("こんにちは、冒険者よ！今日はいい天気ですね。",),
    )
    seen_free: list[str] = []
    seen_ai: list[str] = []

    class _FakeFree:
        circuit_breaker = type("_CB", (), {"state": "closed"})()
        provider_name = "fake_free"
        model_id = "fake"

        async def translate_batch(
            self, chunk: list[TranslationItem], **_kwargs: Any
        ) -> BatchTranslationResult:
            seen_free.extend(it.unit_id for it in chunk)
            return BatchTranslationResult(
                results=tuple(
                    TranslatedItemResult(
                        unit_id=it.unit_id,
                        source_text=it.source_text,
                        translated_text="Halo!",
                        origin="draft_mt",
                    )
                    for it in chunk
                ),
                stats={},
            )

    class _FakeAI:
        config = type(
            "_Cfg",
            (),
            {"provider": "gemini", "model_id": "gemini-2.5-flash", "billing_tier": "free"},
        )()

        async def translate_batch(
            self, chunk: list[TranslationItem], **_kwargs: Any
        ) -> BatchTranslationResult:
            seen_ai.extend(it.unit_id for it in chunk)
            return BatchTranslationResult(
                results=tuple(
                    TranslatedItemResult(
                        unit_id=it.unit_id,
                        source_text=it.source_text,
                        translated_text="Halo, petualang!",
                        origin="ai_cerdas",
                    )
                    for it in chunk
                ),
                stats={},
            )

    async def _run() -> None:
        jm = JobManager()
        summary = await jm.register_scan(project_path=game_dir)
        ws = jm._workspaces[summary.scan_id]
        items = [
            TranslationItem(
                unit_id="u_jp_1",
                source_text="こんにちは、冒険者よ！今日はいい天気ですね。",
                bucket="DIALOGUE",
            ),
            TranslationItem(
                unit_id="u_jp_2",
                source_text="はい",
                bucket="CHOICE",
            ),
        ]
        from lokarpg.core.models import JobSnapshot
        from lokarpg.web.job_manager import _ManagedJob

        snap = JobSnapshot(
            job_id="job-hybrid-jp",
            scan_id=summary.scan_id,
            mode="hybrid",
            free_engine="google_free",
            provider="gemini",
            model_id="gemini-2.5-flash",
            status="running",
            total_units=len(items),
        )
        managed = _ManagedJob(
            workspace=ws,
            snapshot=snap,
            mode="hybrid",
            free_engine="google_free",
            provider="gemini",
            model_id="gemini-2.5-flash",
            billing_tier="free",
            register=None,
            base_url=None,
            style_profile=None,
            artifact_dir=tmp_path / "artifacts",
            source_lang="ja",
            resolved_source_lang="ja",
        )
        managed.pause_event.set()
        key_for_item = {it.unit_id: f"key-{it.unit_id}" for it in items}
        with TranslationCache(tmp_path / "web_cache.db") as cache:
            cache.create_job(
                "job-hybrid-jp",
                ws.project_root,
                mode="hybrid",
                provider="gemini",
                model_id="gemini-2.5-flash",
                config={"mode": "hybrid", "source_lang": "ja"},
                total_units=len(items),
            )
            cache.register_job_units(
                "job-hybrid-jp",
                [
                    UnitProgressRecord(
                        job_id="job-hybrid-jp",
                        unit_id=it.unit_id,
                        file_name=it.file_name,
                        cache_key=key_for_item[it.unit_id],
                        status="pending",
                    )
                    for it in items
                ],
            )
            state = _JobProgressState(pending_units=list(items))

            async def _noop_pause(_exc: BaseException, _reason: Any) -> bool:
                return False

            outcome = await jm._run_hybrid_loop(
                managed,
                cache,
                items,
                state,
                key_for_item,
                _FakeFree(),  # type: ignore[arg-type]
                _FakeAI(),  # type: ignore[arg-type]
                _noop_pause,
            )
            assert outcome == "done"
            assert state.skipped == 0
            assert set(seen_free) | set(seen_ai) == {"u_jp_1", "u_jp_2"}

    asyncio.run(_run())


def test_cli_free_hybrid_and_resume_propagate_source_lang_ja(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    game_dir = _make_minimal_jp_project(tmp_path / "cli_game")
    db_path = tmp_path / "cli_cache.db"
    captured_free_langs: list[str] = []
    captured_ai_langs: list[str] = []

    orig_free_init = FreeGoogleTranslator.__init__

    def _spy_free_init(self: FreeGoogleTranslator, *args: Any, **kwargs: Any) -> None:
        captured_free_langs.append(kwargs.get("source_lang", "MISSING"))
        orig_free_init(self, *args, **kwargs)

    orig_ai_init = AITranslator.__init__

    def _spy_ai_init(self: AITranslator, *args: Any, **kwargs: Any) -> None:
        captured_ai_langs.append(kwargs.get("source_lang", "MISSING"))
        orig_ai_init(self, *args, **kwargs)

    async def _fake_free_batch(
        self: FreeGoogleTranslator, items: list[TranslationItem], **_kwargs: Any
    ) -> BatchTranslationResult:
        return BatchTranslationResult(
            results=tuple(
                TranslatedItemResult(
                    unit_id=it.unit_id,
                    source_text=it.source_text,
                    translated_text="Halo, dunia!",
                    origin="draft_mt",
                )
                for it in items
            ),
            stats={},
        )

    monkeypatch.setattr(FreeGoogleTranslator, "__init__", _spy_free_init)
    monkeypatch.setattr(AITranslator, "__init__", _spy_ai_init)
    monkeypatch.setattr(FreeGoogleTranslator, "translate_batch", _fake_free_batch)

    rc = cli_main(
        [
            "translate",
            str(game_dir),
            "--mode",
            "free",
            "--source",
            "ja",
            "--db",
            str(db_path),
            "--no-progress",
        ]
    )
    assert rc == 0
    assert captured_free_langs == ["ja"]

    with TranslationCache(db_path) as cache:
        job = cache.get_latest_job_for_project(game_dir)
        assert job is not None
        saved_cfg = json.loads(job.config_json)
        assert saved_cfg.get("source_lang") == "ja"
        prog = cache.get_unit_progress_map(job.job_id)
        jp_prog = [rec for uid, rec in prog.items() if "Map001:ev1" in uid]
        assert jp_prog and all(rec.status == "translated" for rec in jp_prog)


def test_cli_hybrid_propagates_source_lang_ja_and_keeps_jp_dialogue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import lokarpg.core.shield as shield_mod
    import lokarpg.translators.ai_translator as ai_mod

    game_dir = _make_minimal_jp_project(
        tmp_path / "cli_hybrid_game",
        dialogue_lines=("こんにちは、冒険者よ！今日はいい天気ですね。",),
    )
    db_path = tmp_path / "cli_hybrid_cache.db"
    profile_path = tmp_path / "style_profile.yaml"
    GameStyleProfile(genre_and_tone="Fantasy RPG").save_yaml(profile_path)

    captured_free_langs: list[Any] = []
    captured_ai_langs: list[Any] = []
    captured_norm_langs: list[Any] = []
    captured_route_langs: list[Any] = []
    routed_free_ids: list[str] = []
    routed_ai_ids: list[str] = []

    orig_free_init = FreeGoogleTranslator.__init__
    orig_ai_init = AITranslator.__init__
    orig_norm = shield_mod.normalize_for_translation
    orig_route = ai_mod.classify_hybrid_route

    def _spy_free_init(self: FreeGoogleTranslator, *args: Any, **kwargs: Any) -> None:
        captured_free_langs.append(kwargs.get("source_lang", "MISSING"))
        orig_free_init(self, *args, **kwargs)

    def _spy_ai_init(self: AITranslator, *args: Any, **kwargs: Any) -> None:
        captured_ai_langs.append(kwargs.get("source_lang", "MISSING"))
        orig_ai_init(self, *args, **kwargs)

    def _spy_norm(text: str, **kwargs: Any) -> Any:
        captured_norm_langs.append(kwargs.get("source_lang", "MISSING"))
        return orig_norm(text, **kwargs)

    def _spy_route(item: TranslationItem, *args: Any, **kwargs: Any) -> Any:
        captured_route_langs.append(kwargs.get("source_lang", "MISSING"))
        return orig_route(item, *args, **kwargs)

    async def _fake_free_batch(
        self: FreeGoogleTranslator, items: list[TranslationItem], **_kwargs: Any
    ) -> BatchTranslationResult:
        routed_free_ids.extend(it.unit_id for it in items)
        return BatchTranslationResult(
            results=tuple(
                TranslatedItemResult(
                    unit_id=it.unit_id,
                    source_text=it.source_text,
                    translated_text="Desa",
                    origin="draft_mt",
                )
                for it in items
            ),
            stats={},
        )

    async def _fake_ai_batch(
        self: AITranslator, items: list[TranslationItem], **_kwargs: Any
    ) -> BatchTranslationResult:
        routed_ai_ids.extend(it.unit_id for it in items)
        return BatchTranslationResult(
            results=tuple(
                TranslatedItemResult(
                    unit_id=it.unit_id,
                    source_text=it.source_text,
                    translated_text="Halo, petualang!",
                    origin="ai_cerdas",
                )
                for it in items
            ),
            stats={},
        )

    monkeypatch.setattr(FreeGoogleTranslator, "__init__", _spy_free_init)
    monkeypatch.setattr(AITranslator, "__init__", _spy_ai_init)
    monkeypatch.setattr(shield_mod, "normalize_for_translation", _spy_norm)
    monkeypatch.setattr(ai_mod, "classify_hybrid_route", _spy_route)
    monkeypatch.setattr(FreeGoogleTranslator, "translate_batch", _fake_free_batch)
    monkeypatch.setattr(AITranslator, "translate_batch", _fake_ai_batch)

    rc = cli_main(
        [
            "translate",
            str(game_dir),
            "--mode",
            "hybrid",
            "--provider",
            "ollama",
            "--source",
            "ja",
            "--profile",
            str(profile_path),
            "--db",
            str(db_path),
            "--no-progress",
        ]
    )
    assert rc == 0
    assert captured_free_langs == ["ja"]
    assert captured_ai_langs == ["ja"]
    assert captured_norm_langs and set(captured_norm_langs) == {"ja"}
    assert captured_route_langs and set(captured_route_langs) == {"ja"}
    assert routed_free_ids
    assert any("Map001:ev1" in uid for uid in routed_ai_ids)

    with TranslationCache(db_path) as cache:
        job = cache.get_latest_job_for_project(game_dir)
        assert job is not None
        assert json.loads(job.config_json).get("source_lang") == "ja"
        prog = cache.get_unit_progress_map(job.job_id)
        jp_prog = [rec for uid, rec in prog.items() if "Map001:ev1" in uid]
        assert jp_prog and all(rec.status == "translated" for rec in jp_prog)


def test_cli_resume_restores_source_lang_ja_without_source_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import lokarpg.core.shield as shield_mod
    from lokarpg.core.script_detect import detect_project_source_lang

    # Pure ASCII map/dialogue so auto-detect resolves "en" if resume ignores config_json.
    game_dir = _make_minimal_jp_project(
        tmp_path / "cli_resume_game",
        dialogue_lines=(
            "Welcome to the quiet village square.",
            "The blacksmith opens at sunrise every morning.",
        ),
    )
    map_path = game_dir / "data" / "Map001.json"
    map_data = json.loads(map_path.read_text(encoding="utf-8"))
    map_data["displayName"] = "Starting Village"
    _write_json(map_path, map_data)

    db_path = tmp_path / "cli_resume_cache.db"
    profile = inspect_project(game_dir)
    parsed = extract_project(profile, source_lang="auto")
    assert detect_project_source_lang(u.source_text for u in parsed.units)[0] == "en"

    job_id = "job-resume-ja"
    with TranslationCache(db_path) as cache:
        cache.create_job(
            job_id,
            profile.project_root,
            mode="free_html",
            provider="google_free",
            model_id="clients5+gtx",
            config={"mode": "free", "register": "santai", "source_lang": "ja"},
            status="paused",
            total_units=len(parsed.units),
        )
        cache.register_job_units(
            job_id,
            [
                UnitProgressRecord(
                    job_id=job_id,
                    unit_id=u.unit_id,
                    file_name=u.file_name,
                    cache_key=f"pending-{idx}",
                    status="pending",
                )
                for idx, u in enumerate(parsed.units)
            ],
        )

    captured_free_langs: list[Any] = []
    captured_norm_langs: list[Any] = []
    orig_free_init = FreeGoogleTranslator.__init__
    orig_norm = shield_mod.normalize_for_translation

    def _spy_free_init(self: FreeGoogleTranslator, *args: Any, **kwargs: Any) -> None:
        captured_free_langs.append(kwargs.get("source_lang", "MISSING"))
        orig_free_init(self, *args, **kwargs)

    def _spy_norm(text: str, **kwargs: Any) -> Any:
        captured_norm_langs.append(kwargs.get("source_lang", "MISSING"))
        return orig_norm(text, **kwargs)

    async def _fake_free_batch(
        self: FreeGoogleTranslator, items: list[TranslationItem], **_kwargs: Any
    ) -> BatchTranslationResult:
        return BatchTranslationResult(
            results=tuple(
                TranslatedItemResult(
                    unit_id=it.unit_id,
                    source_text=it.source_text,
                    translated_text="Terjemahan",
                    origin="draft_mt",
                )
                for it in items
            ),
            stats={},
        )

    monkeypatch.setattr(FreeGoogleTranslator, "__init__", _spy_free_init)
    monkeypatch.setattr(shield_mod, "normalize_for_translation", _spy_norm)
    monkeypatch.setattr(FreeGoogleTranslator, "translate_batch", _fake_free_batch)

    rc = cli_main(
        [
            "translate",
            str(game_dir),
            "--resume",
            job_id,
            "--db",
            str(db_path),
            "--no-progress",
        ]
    )
    assert rc == 0
    assert captured_free_langs == ["ja"]
    assert captured_norm_langs and set(captured_norm_langs) == {"ja"}

    with TranslationCache(db_path) as cache:
        job = cache.get_job(job_id)
        assert job is not None
        assert job.status == "completed"
        assert json.loads(job.config_json).get("source_lang") == "ja"


def test_cli_export_respects_global_source_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import lokarpg.cli as cli_mod
    import lokarpg.core.builder as builder_mod
    import lokarpg.core.qa as qa_mod

    jp_game = _make_minimal_jp_project(tmp_path / "export_jp_game")
    en_game = _make_minimal_jp_project(
        tmp_path / "export_en_game",
        dialogue_lines=(
            "Welcome to the quiet village square.",
            "The blacksmith opens at sunrise every morning.",
        ),
    )
    en_map_path = en_game / "data" / "Map001.json"
    en_map = json.loads(en_map_path.read_text(encoding="utf-8"))
    en_map["displayName"] = "Starting Village"
    _write_json(en_map_path, en_map)

    seen_calls: list[tuple[str, Any]] = []
    orig_resolve = cli_mod._resolve_cached_translations
    orig_qa = qa_mod.run_qa
    orig_build = builder_mod.build_patch_zip

    def _spy_resolve(*args: Any, **kwargs: Any) -> Any:
        seen_calls.append(("resolve", kwargs.get("source_lang", "MISSING")))
        return orig_resolve(*args, **kwargs)

    def _spy_qa(*args: Any, **kwargs: Any) -> Any:
        seen_calls.append(("qa", kwargs.get("source_lang", "MISSING")))
        return orig_qa(*args, **kwargs)

    def _spy_build(*args: Any, **kwargs: Any) -> Any:
        seen_calls.append(("build", kwargs.get("source_lang", "MISSING")))
        return orig_build(*args, **kwargs)

    monkeypatch.setattr(cli_mod, "_resolve_cached_translations", _spy_resolve)
    monkeypatch.setattr(qa_mod, "run_qa", _spy_qa)
    monkeypatch.setattr(builder_mod, "build_patch_zip", _spy_build)

    cases = [
        ("ja", en_game, "ja", "Bertarung"),
        ("auto", jp_game, "ja", "Bertarung"),
        ("auto", en_game, "en", "戦う"),
    ]
    for idx, (source_flag, game_dir, expected_lang, expected_cmd0) in enumerate(cases):
        seen_calls.clear()
        out_dir = tmp_path / f"out_{idx}"
        zip_path = out_dir / "patch-id.zip"
        report_path = out_dir / "report.json"
        db_path = out_dir / "cache.db"

        rc = cli_main(
            [
                "--source",
                source_flag,
                "export",
                str(game_dir),
                "--db",
                str(db_path),
                "--zip",
                str(zip_path),
                "--report",
                str(report_path),
                "--no-progress",
            ]
        )
        assert rc == 0
        assert seen_calls == [
            ("resolve", expected_lang),
            ("qa", expected_lang),
            ("build", expected_lang),
        ]
        with zipfile.ZipFile(zip_path, "r") as zf:
            sys_patched = json.loads(zf.read("data/System.json").decode("utf-8"))
        assert sys_patched["terms"]["commands"][0] == expected_cmd0


def test_estimate_translation_cost_hybrid_passes_source_lang_to_short_phrases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import lokarpg.translators.free_google as free_mod

    seen_langs: list[str] = []
    orig_init = free_mod.ShortPhraseDict.__init__

    def _spy_init(self: Any, *args: Any, **kwargs: Any) -> None:
        seen_langs.append(str(kwargs.get("source_lang", "MISSING")))
        orig_init(self, *args, **kwargs)

    monkeypatch.setattr(free_mod.ShortPhraseDict, "__init__", _spy_init)
    estimate_translation_cost(
        [TranslationItem(unit_id="u1", source_text="はい", bucket="CHOICE")],
        provider="gemini",
        model_id="gemini-2.5-flash",
        mode="hybrid",
        source_lang="ja",
    )
    assert seen_langs == ["ja"]


def test_web_api_estimate_forwards_source_lang(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx

    import lokarpg.web.job_manager as jm_mod
    from lokarpg.web.server import create_app

    game_dir = _make_minimal_jp_project(
        tmp_path / "web_est_jp",
        dialogue_lines=("こんにちは、世界。",),
    )
    seen_source_langs: list[str] = []
    orig_estimate = jm_mod.estimate_translation_cost

    def _spy_estimate(*args: Any, **kwargs: Any) -> Any:
        seen_source_langs.append(str(kwargs.get("source_lang", "MISSING")))
        return orig_estimate(*args, **kwargs)

    monkeypatch.setattr(jm_mod, "estimate_translation_cost", _spy_estimate)

    async def _run() -> None:
        token = "test-token-est-jp"
        app = create_app(port=18470, session_token=token)
        headers = {"X-Local-Token": token, "Origin": "http://127.0.0.1:18470"}
        transport = httpx.ASGITransport(app=app)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18470") as cl,
        ):
            scan_resp = await cl.post(
                "/api/scan",
                headers=headers,
                json={"project_path": str(game_dir), "provider": "ollama"},
            )
            assert scan_resp.status_code == 200
            scan_id = scan_resp.json()["scan_id"]
            seen_source_langs.clear()

            resp_ja = await cl.post(
                "/api/estimate",
                headers=headers,
                json={
                    "scan_id": scan_id,
                    "mode": "hybrid",
                    "provider": "ollama",
                    "source_lang": "ja",
                },
            )
            assert resp_ja.status_code == 200
            assert resp_ja.json()["skipped_units"] == 0

            resp_en = await cl.post(
                "/api/estimate",
                headers=headers,
                json={
                    "scan_id": scan_id,
                    "mode": "hybrid",
                    "provider": "ollama",
                    "source_lang": "en",
                },
            )
            assert resp_en.status_code == 200

    asyncio.run(_run())
    assert seen_source_langs == ["ja", "en"]


def test_cli_pause_before_job_creation_persists_source_lang_ja(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import lokarpg.translators.profiler as profiler_mod
    from lokarpg.translators.base import PauseableBackendError

    game_dir = _make_minimal_jp_project(
        tmp_path / "pause_pre_job",
        dialogue_lines=("Hello adventurer.",),
    )
    db_path = tmp_path / "cache.db"

    class _PausingProfiler:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def profile_project(self, *args: Any, **kwargs: Any) -> Any:
            raise PauseableBackendError("quota exceeded during profiling")

    monkeypatch.setattr(profiler_mod, "GameStyleProfiler", _PausingProfiler)
    rc = cli_main(
        [
            "--source",
            "ja",
            "translate",
            str(game_dir),
            "--mode",
            "ai",
            "--provider",
            "ollama",
            "--db",
            str(db_path),
            "--no-progress",
        ]
    )
    assert rc != 0
    cache = TranslationCache(db_path)
    try:
        job = cache.get_latest_job_for_project(str(game_dir.resolve()))
        assert job is not None
        assert job.status == "paused"
        assert json.loads(job.config_json).get("source_lang") == "ja"
    finally:
        cache.close()


def test_job_manager_validates_detected_source_lang_and_populates_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import lokarpg.web.job_manager as jm_mod

    jp_game = _make_minimal_jp_project(
        tmp_path / "jm_jp",
        dialogue_lines=("こんにちは、世界。",),
    )
    seen_estimate_langs: list[str] = []
    orig_estimate = jm_mod.estimate_translation_cost

    def _spy_estimate(*args: Any, **kwargs: Any) -> Any:
        seen_estimate_langs.append(str(kwargs.get("source_lang", "MISSING")))
        return orig_estimate(*args, **kwargs)

    monkeypatch.setattr(jm_mod, "estimate_translation_cost", _spy_estimate)

    async def _run() -> None:
        jm = JobManager()
        try:
            summary = await jm.register_scan(project_path=jp_game, provider="ollama")
            assert summary.detected_source_lang == "ja"
            assert summary.source_lang_counts

            # Valid JP scan populates JobSnapshot fields.
            snap_jp = await jm.start_job(scan_id=summary.scan_id, mode="free", source_lang="auto")
            assert snap_jp.detected_source_lang == "ja"
            assert snap_jp.source_lang_counts == summary.source_lang_counts
            jm.cancel_job(snap_jp.job_id)

            # Invalid detected_source_lang falls back to "en" in estimate, start, and resume.
            ws = jm._get_workspace(summary.scan_id)
            assert ws.summary is not None
            ws.summary = ws.summary.model_copy(update={"detected_source_lang": "zh"})
            seen_estimate_langs.clear()
            await jm.estimate_cost(scan_id=summary.scan_id, mode="hybrid", provider="ollama")
            assert seen_estimate_langs == ["en"]

            snap_fallback = await jm.start_job(
                scan_id=summary.scan_id, mode="free", source_lang="auto"
            )
            assert snap_fallback.detected_source_lang == "en"
            job = jm._jobs[snap_fallback.job_id]
            assert job.resolved_source_lang == "en"
            job.snapshot = job.snapshot.model_copy(update={"status": "paused"})
            jm.resume_job(snap_fallback.job_id, source_lang="auto")
            assert job.resolved_source_lang == "en"
            jm.cancel_job(snap_fallback.job_id)
        finally:
            await jm.shutdown()

    asyncio.run(_run())


def test_ai_translator_resolved_qa_context_uses_source_lang_ja(tmp_path: Path) -> None:
    from lokarpg.translators.ai_client import AIProviderConfig

    profile = GameStyleProfile(
        game_title="JP QA Context",
        genre_and_tone="Fantasy",
        glossary={
            "Potion": GlossaryTerm(
                target="Potion",
                mode="keep",
                confidence="high",
                category="Items",
            )
        },
    )
    cfg = AIProviderConfig(provider="ollama", model_id="gemma4:12b")
    with TranslationCache(tmp_path / "cache.db") as cache:
        tr = AITranslator(cfg, cache=cache, style_profile=profile, source_lang="ja")
        ctx_ja = tr._resolved_qa_context()
        assert ctx_ja is not None
        assert ctx_ja.source_lang == "ja"
        assert "Potion" in ctx_ja.candidate_keep_terms("Potionを使う")
        assert tr._resolved_qa_context() is ctx_ja

        issues_ja = check_unit_qa(
            _make_unit("Potionを使う"),
            "Gunakan ramuan.",
            style_profile=profile,
            source_lang="ja",
        )
        assert any(i.code == "qa_glossary_mismatch" for i in issues_ja)

        tr.source_lang = "en"
        ctx_en = tr._resolved_qa_context()
        assert ctx_en is not None
        assert ctx_en is not ctx_ja
        assert ctx_en.source_lang == "en"
        assert "Potion" not in ctx_en.candidate_keep_terms("Potionを使う")


def test_job_manager_resume_auto_preserves_explicit_source_lang(tmp_path: Path) -> None:
    jp_game = _make_minimal_jp_project(
        tmp_path / "jm_resume_explicit",
        dialogue_lines=("こんにちは、世界。",),
    )

    async def _run() -> None:
        jm = JobManager()
        try:
            summary = await jm.register_scan(project_path=jp_game, provider="ollama")
            assert summary.detected_source_lang == "ja"

            snap = await jm.start_job(scan_id=summary.scan_id, mode="free", source_lang="en")
            job = jm._jobs[snap.job_id]
            assert job.source_lang == "en"
            assert job.resolved_source_lang == "en"

            job.snapshot = job.snapshot.model_copy(update={"status": "paused"})
            jm.resume_job(snap.job_id, source_lang="auto")
            assert job.source_lang == "auto"
            assert job.resolved_source_lang == "ja"
            assert job.source_lang_reset_pending is True

            job.snapshot = job.snapshot.model_copy(update={"status": "paused"})
            jm.resume_job(snap.job_id, source_lang="ja")
            assert job.source_lang == "ja"
            assert job.resolved_source_lang == "ja"
            jm.cancel_job(snap.job_id)
        finally:
            await jm.shutdown()

    asyncio.run(_run())
