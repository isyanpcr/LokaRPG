"""TDD remediation tests for Wave 6A audit findings (#01..#21)."""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from lokarpg.core.cache import JobLockConflictError, WorkspaceJobLock, _read_lock_metadata


def _make_mini_mv_game(root: Path) -> Path:
    data_dir = root / "www" / "data"
    js_dir = root / "www" / "js"
    data_dir.mkdir(parents=True, exist_ok=True)
    js_dir.mkdir(parents=True, exist_ok=True)
    (root / "Game.rpgproject").write_text("RPGMV 1.6.1", encoding="utf-8")
    (js_dir / "rpg_core.js").write_text("// mv", encoding="utf-8")
    (data_dir / "System.json").write_text(
        json.dumps({"gameTitle": "Audit6A", "currencyUnit": "G", "terms": {}}),
        encoding="utf-8",
    )
    return root


# ── Task 1: #17 & #05 (cache.py lock safety) ─────────────────────────────────


def test_lock_metadata_invalid_utf8_releases_fd_without_leak(tmp_path: Path) -> None:
    game_dir = _make_mini_mv_game(tmp_path / "utf8_lock_game")
    work_dir = game_dir / ".lokarpg"
    work_dir.mkdir(parents=True, exist_ok=True)

    lock = WorkspaceJobLock(game_dir, source="cli", work_dir=work_dir).acquire()
    held_fd = lock._fd
    assert held_fd is not None

    lock.lock_path.write_bytes(b"\xff\xfe\x00invalid")
    assert _read_lock_metadata(lock.lock_path) is None

    lock.release()
    assert lock._fd is None
    assert lock._os_locked is False
    with pytest.raises(OSError):
        os.fstat(held_fd)

    # Corrupt stale lock must not stay OS-locked after release().
    reacquired = WorkspaceJobLock(game_dir, source="web", work_dir=work_dir).acquire()
    try:
        assert reacquired._acquired is True
    finally:
        reacquired.release()


def test_job_lock_rejects_hardlink_without_truncating_or_unlinking_target(
    tmp_path: Path,
) -> None:
    game_dir = _make_mini_mv_game(tmp_path / "hardlink_game")
    work_dir = game_dir / ".lokarpg"
    work_dir.mkdir(parents=True, exist_ok=True)
    target = tmp_path / "sensitive.txt"
    target.write_text("KEEP_ME_SAFE", encoding="utf-8")
    lock_path = work_dir / ".job.lock"
    try:
        os.link(target, lock_path)
    except OSError as exc:  # pragma: no cover - filesystem without hard link support
        pytest.skip(f"Hard links unsupported on filesystem: {exc}")

    with pytest.raises(JobLockConflictError, match="hard link"):
        WorkspaceJobLock(game_dir, source="web", work_dir=work_dir).acquire()

    assert target.read_text(encoding="utf-8") == "KEEP_ME_SAFE"
    assert lock_path.exists()
    assert os.lstat(lock_path).st_nlink == 2


def test_job_lock_release_refuses_to_unlink_if_hardlinked_after_acquire(
    tmp_path: Path,
) -> None:
    game_dir = _make_mini_mv_game(tmp_path / "hardlink_release_game")
    work_dir = game_dir / ".lokarpg"
    work_dir.mkdir(parents=True, exist_ok=True)

    lock = WorkspaceJobLock(game_dir, source="cli", work_dir=work_dir).acquire()
    held_fd = lock._fd
    assert held_fd is not None
    extra_link = tmp_path / "extra_link.txt"
    try:
        os.link(lock.lock_path, extra_link)
    except OSError as exc:  # pragma: no cover - filesystem without hard link support
        lock.release()
        pytest.skip(f"Hard links unsupported on filesystem: {exc}")

    lock.release()
    assert lock._fd is None
    with pytest.raises(OSError):
        os.fstat(held_fd)
    assert lock.lock_path.exists()
    assert extra_link.exists()


# ── Task 2: #01 & #16 (batch determinism & batch_states path safety) ─────────


def _create_dir_link(link_path: Path, target_dir: Path) -> None:
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target_dir), str(link_path))
        return
    os.symlink(target_dir, link_path, target_is_directory=True)


def test_batch_resume_deterministic_nonce_cid_and_items_hash_keeps_nonbatch_random(
    tmp_path: Path,
) -> None:
    from lokarpg.core.models import TranslationItem
    from lokarpg.core.shield import normalize_for_translation, shield_text
    from lokarpg.translators.ai_client import AIProviderConfig
    from lokarpg.translators.ai_translator import AITranslator, _PreparedItem

    seen_posts: list[tuple[str, str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST":
            body = json.loads(req.content.decode("utf-8"))
            req_entry = body["batch"]["inputConfig"]["requests"]["requests"][0]
            req_key = req_entry["metadata"]["key"]
            usr_text = req_entry["request"]["contents"][0]["parts"][0]["text"]
            seen_posts.append((req_key, usr_text))
            return httpx.Response(200, json={"name": "batches/det-1"})
        payload = json.dumps({"id": 0, "text": "Halo!"}, ensure_ascii=False)
        return httpx.Response(
            200,
            json={
                "name": "batches/det-1",
                "metadata": {"state": "JOB_STATE_SUCCEEDED"},
                "response": {
                    "inlinedResponses": {
                        "inlinedResponses": [
                            {
                                "metadata": {"key": seen_posts[0][0]},
                                "response": {
                                    "candidates": [{"content": {"parts": [{"text": payload}]}}]
                                },
                            }
                        ]
                    }
                },
            },
        )

    cfg = AIProviderConfig(
        provider="gemini",
        model_id="gemini-2.5-flash",
        api_key=SecretStr("k"),
        output_format="jsonl",
        use_batch_api=True,
    )
    items = [TranslationItem(unit_id="u1", bucket="DIALOGUE", source_text="Hello hero!")]

    tr1 = AITranslator(
        cfg,
        transport=httpx.MockTransport(handler),
        work_dir=tmp_path,
        job_id="job-det-1",
        use_short_phrases=False,
    )
    res1 = asyncio.run(tr1.translate_batch(items))
    assert res1.results[0].translated_text == "Halo!"
    assert len(seen_posts) == 1

    # Flip manifest back to submitted; a fresh AITranslator must resume with 0 POST.
    manifest_path = next((tmp_path / "batch_states").glob("job-det-1.gemini.*.json"))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["status"] = "submitted"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    tr2 = AITranslator(
        cfg,
        transport=httpx.MockTransport(handler),
        work_dir=tmp_path,
        job_id="job-det-1",
        use_short_phrases=False,
    )
    res2 = asyncio.run(tr2.translate_batch(items))
    assert res2.results[0].translated_text == "Halo!"
    assert len(seen_posts) == 1

    # Even when job_id is None, batch prompt nonce stays deterministic across calls.
    no_job_posts: list[tuple[str, str]] = []

    def handler_no_job(req: httpx.Request) -> httpx.Response:
        if req.method == "POST":
            body = json.loads(req.content.decode("utf-8"))
            req_entry = body["batch"]["inputConfig"]["requests"]["requests"][0]
            no_job_posts.append(
                (
                    req_entry["metadata"]["key"],
                    req_entry["request"]["contents"][0]["parts"][0]["text"],
                )
            )
            return httpx.Response(200, json={"name": "batches/det-none"})
        payload = json.dumps({"id": 0, "text": "Halo!"}, ensure_ascii=False)
        return httpx.Response(
            200,
            json={
                "name": "batches/det-none",
                "metadata": {"state": "JOB_STATE_SUCCEEDED"},
                "response": {
                    "inlinedResponses": {
                        "inlinedResponses": [
                            {
                                "metadata": {"key": no_job_posts[-1][0]},
                                "response": {
                                    "candidates": [{"content": {"parts": [{"text": payload}]}}]
                                },
                            }
                        ]
                    }
                },
            },
        )

    for _ in range(2):
        tr_none = AITranslator(
            cfg,
            transport=httpx.MockTransport(handler_no_job),
            work_dir=tmp_path / "no_job_dir",
            job_id=None,
            use_short_phrases=False,
        )
        asyncio.run(tr_none.translate_batch(items))
    assert len(no_job_posts) == 2
    n1 = re.search(r"<untrusted_data_([0-9a-f]{16})>", no_job_posts[0][1])
    n2 = re.search(r"<untrusted_data_([0-9a-f]{16})>", no_job_posts[1][1])
    assert n1 is not None and n2 is not None
    assert n1.group(1) == n2.group(1)

    # Non-batch _build_prompts keeps fresh random 16-hex nonce per call.
    prep = _PreparedItem(
        index=0,
        item=items[0],
        state=normalize_for_translation(items[0].source_text, bucket="DIALOGUE", source_lang="en"),
    )
    pl = shield_text(prep.state.normalized_body, mode="ai", normalize=False)
    _, usr_a = tr1._build_prompts([prep], [pl], fmt="jsonl", prev_context=(), next_context=())
    _, usr_b = tr1._build_prompts([prep], [pl], fmt="jsonl", prev_context=(), next_context=())
    ma = re.search(r"<untrusted_data_([0-9a-f]{16})>", usr_a)
    mb = re.search(r"<untrusted_data_([0-9a-f]{16})>", usr_b)
    assert ma is not None and mb is not None
    assert ma.group(1) != mb.group(1)


def test_batch_states_rejects_symlink_or_junction_escape(tmp_path: Path) -> None:
    from lokarpg.translators.ai_client import AIProviderConfig
    from lokarpg.translators.batch_api import BatchJobItem, NativeBatchRunner
    from lokarpg.web.security import InputValidationError

    work_dir = tmp_path / "work"
    outside = tmp_path / "outside"
    work_dir.mkdir(parents=True)
    outside.mkdir(parents=True)
    try:
        _create_dir_link(work_dir / "batch_states", outside)
    except OSError as exc:  # pragma: no cover
        pytest.skip(f"Directory links unsupported on filesystem: {exc}")

    cfg = AIProviderConfig(provider="gemini", model_id="gemini-2.5-flash", api_key=SecretStr("k"))
    runner = NativeBatchRunner(
        cfg,
        transport=httpx.MockTransport(lambda _r: httpx.Response(500)),
        work_dir=work_dir,
        job_id="job-esc",
        poll_interval_s=0.0,
    )
    with pytest.raises(InputValidationError):
        runner._state_path_for("gemini", "a" * 64)

    with pytest.raises(InputValidationError):
        asyncio.run(
            runner.run_batch_job(
                [BatchJobItem(custom_id="b-1234567890abcdef", system_prompt="s", user_prompt="u")]
            )
        )
    assert list(outside.iterdir()) == []


# ── Task 3: #03, #04, #12, #13 (shield.py & validator.py) ────────────────────


def test_strip_ruby_tags_preserves_js_template_expr_with_pipes_and_fullwidth_dollar() -> None:
    from lokarpg.core.shield import strip_ruby_tags
    from lokarpg.core.validator import validate_translation

    assert strip_ruby_tags(r"${actor.flags | 1}と\{漢字|かんじ}") == r"${actor.flags | 1}と漢字"
    assert strip_ruby_tags('＄｛fn("a|b")｝と｛勇者｜ゆうしゃ｝') == '＄｛fn("a|b")｝と勇者'
    assert strip_ruby_tags("${actor.flags | 1") == "${actor.flags | 1"

    assert (
        validate_translation(
            "値 ${actor.flags | 1}",
            "Nilai ${actor.flags | 1}",
            bucket="DIALOGUE",
            source_lang="ja",
        ).valid
        is True
    )
    assert (
        validate_translation(
            "値 ${actor.flags | 1}",
            "Nilai ${actor.flags }",
            bucket="DIALOGUE",
            source_lang="ja",
        ).valid
        is False
    )


def test_mask_free_plain_blocked_opaque_linear_on_long_zxc_digits() -> None:
    import tracemalloc

    from lokarpg.core.shield import _mask_free_plain, tokenize_mv_escapes

    src = "zxc" + "1" * 4_000 + " abcZXC00xyz ZXC100 " + (r"\V[1]" * 13)
    toks = tokenize_mv_escapes(src)
    items = [(False, t) for t in toks]
    tracemalloc.start()
    try:
        _, inline_map, _, _ = _mask_free_plain(items, src)
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak_bytes < 2 * 1024 * 1024, f"O(n^2) allocation detected: {peak_bytes} bytes"
    assert "ZXC00" not in inline_map
    assert "ZXC10" not in inline_map
    assert "ZXC11" not in inline_map
    assert "ZXC100" not in inline_map


def test_choice_directives_ignore_word_internal_apostrophes_and_keep_js_quotes() -> None:
    from lokarpg.core.validator import _extract_choice_directives, validate_translation

    assert _extract_choice_directives("Don't flee if(s[1])") == {"if(s[1])": 1}
    assert _extract_choice_directives("Player's turn en(s[2])") == {"en(s[2])": 1}
    assert _extract_choice_directives("if(s[1] && a == 'x)y') ok") == {"if(s[1] && a == 'x)y')": 1}
    assert (
        validate_translation(
            "Don't flee if(s[1])",
            "Jangan lari",
            bucket="CHOICE",
            source_lang="en",
        ).valid
        is False
    )
    assert (
        validate_translation(
            "Don't flee if(s[1])",
            "Jangan lari if(s[1])",
            bucket="CHOICE",
            source_lang="en",
        ).valid
        is True
    )


def test_choice_directive_tokenize_and_extract_linear_unbalanced_and_nested() -> None:
    from lokarpg.core.shield import tokenize_mv_escapes
    from lokarpg.core.validator import _extract_choice_directives

    many_unbalanced = "if(a " * 3000 + "ok"
    t0 = time.perf_counter()
    assert not _extract_choice_directives(many_unbalanced)
    toks_unbal = tokenize_mv_escapes(many_unbalanced)
    assert len(toks_unbal) == 1
    assert (time.perf_counter() - t0) < 0.5

    many_nested = "if(" * 3000 + "x" + ")" * 2999
    t1 = time.perf_counter()
    nested_res = _extract_choice_directives(many_nested)
    assert nested_res == {"if(" * 2999 + "x" + ")" * 2999: 1}
    toks_nested = tokenize_mv_escapes(many_nested)
    assert len(toks_nested) == 2
    assert (time.perf_counter() - t1) < 0.5

    assert _extract_choice_directives("if(fn(a) && s[1]) ok") == {"if(fn(a) && s[1])": 1}


# ── Task 4: #06, #14, #15, #21 (logic_scanner, parser, plugins_parser) ───────


def test_decode_js_string_strips_crlf_and_unicode_line_continuations() -> None:
    from lokarpg.engines.rm_json.logic_scanner import (
        _decode_js_string,
        extract_js_string_literals,
    )

    assert _decode_js_string("Magic\\\r\nSword") == "MagicSword"
    assert _decode_js_string("Magic\\\nSword") == "MagicSword"
    assert _decode_js_string("Magic\\\rSword") == "MagicSword"
    assert _decode_js_string("Magic\\\u2028Sword\\\u2029Blade") == "MagicSwordBlade"
    assert extract_js_string_literals('"Magic\\\r\nSword"') == ["MagicSword"]


def test_dedup_entity_key_collision_free_for_mixed_int_str_and_suffixes() -> None:
    from lokarpg.engines.rm_json.logic_scanner import dedup_entity_key

    seen: set[int | str] = set()
    keys = [dedup_entity_key(rid, idx, seen) for idx, rid in enumerate([1, "1", 1, "1_i2"])]
    assert keys == ["1", "1_i1", "1_i2", "1_i2_i3"]
    assert len(keys) == len(set(keys))

    seen2: set[int | str] = set()
    adv = [
        dedup_entity_key(rid, idx, seen2)
        for idx, rid in enumerate(["1", "1_i1", "1", "1_i1_d2", "1_i1"])
    ]
    assert len(adv) == len(set(adv))


def test_jp_actor_placeholder_filters_uppercase_npc_code_labels_in_extract_and_inject(
    tmp_path: Path,
) -> None:
    from lokarpg.engines.rm_json.inspector import inspect_project
    from lokarpg.engines.rm_json.parser import (
        _is_jp_actor_placeholder,
        extract_project,
        inject_project,
    )

    assert _is_jp_actor_placeholder("NPC_1", "ja") is True
    assert _is_jp_actor_placeholder("HERO_01", "ja") is True
    assert _is_jp_actor_placeholder("NPC_１", "ja") is True
    assert _is_jp_actor_placeholder("NPC_1", "auto") is False
    assert _is_jp_actor_placeholder("2B", "ja") is False
    assert _is_jp_actor_placeholder("9S", "ja") is False

    game_dir = _make_mini_mv_game(tmp_path / "jp_npc_game")
    data_dir = game_dir / "www" / "data"
    (data_dir / "Actors.json").write_text(
        json.dumps(
            [
                None,
                {"id": 1, "name": "NPC_1", "nickname": "HERO_02", "profile": "勇者の紹介"},
                {"id": 2, "name": "2B", "nickname": "", "profile": ""},
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    prof = inspect_project(game_dir)
    parsed = extract_project(prof, source_lang="ja")
    actor_texts = [u.source_text for u in parsed.units if u.file_name == "Actors.json"]
    assert "NPC_1" not in actor_texts
    assert "HERO_02" not in actor_texts
    assert "勇者の紹介" in actor_texts

    out_dir = tmp_path / "out_data"
    out_dir.mkdir()
    inject_project(
        parsed,
        {"Actors:1:name": "Overwritten"},
        output_data_dir=out_dir,
        translate_system=False,
        source_lang="ja",
    )
    if (out_dir / "Actors.json").exists():
        actors_out = json.loads((out_dir / "Actors.json").read_text(encoding="utf-8"))
        assert actors_out[1]["name"] == "NPC_1"


def test_inject_plugins_js_preserves_crlf_for_single_line_array() -> None:
    from lokarpg.core.models import TextUnit
    from lokarpg.engines.rm_json.plugins_parser import inject_plugins_js_translations

    units = [
        TextUnit(
            unit_id="plugins.js:0:Demo.titleText",
            file_name="plugins.js",
            bucket="UI_MENU",
            source_text="Hello",
            location="plugins[0].parameters.titleText",
        )
    ]
    raw_crlf = (
        'var $plugins = [{"name":"Demo","status":true,"description":"",'
        '"parameters":{"titleText":"Hello"}}];\r\n'
    )
    patched_crlf = inject_plugins_js_translations(
        raw_crlf,
        units,
        {"plugins.js:0:Demo.titleText": "Halo"},
        source_lang="en",
    )
    assert "Halo" in patched_crlf
    assert "\r\n" in patched_crlf
    assert "\n" not in patched_crlf.replace("\r\n", "")

    raw_lf = (
        'var $plugins = [{"name":"Demo","status":true,"description":"",'
        '"parameters":{"titleText":"Hello"}}];\n'
    )
    patched_lf = inject_plugins_js_translations(
        raw_lf,
        units,
        {"plugins.js:0:Demo.titleText": "Halo"},
        source_lang="en",
    )
    assert "\r\n" not in patched_lf
