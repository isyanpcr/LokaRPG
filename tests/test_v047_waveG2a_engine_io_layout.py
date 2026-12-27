"""Wave G2a v0.4.7 TDD tests: ZIP/XLSX I/O, fullwidth JP ruby/escape, layout, scanner, repair."""

from __future__ import annotations

import asyncio
import io
import logging
import struct
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock

import openpyxl
import pytest

from lokarpg.core.builder import import_review_xlsx
from lokarpg.core.cache import (
    CacheEntry,
    TranslationCache,
    UnitProgressRecord,
    UnitRepairRecord,
    WorkspaceJobLock,
    hash_source_text,
)
from lokarpg.core.layout import TextWidthMeasurer, paginate_dialogue_lines
from lokarpg.core.models import (
    DatabaseTerms,
    FontInfo,
    LayoutConfig,
    LogicScanReport,
    ParsedProject,
    PluginFlags,
    ProjectProfile,
    TextUnit,
)
from lokarpg.core.qa import QAReport
from lokarpg.core.shield import strip_ruby_tags, tokenize_mv_escapes
from lokarpg.engines.rm_json.inspector import _can_start_js_regex
from lokarpg.translators.ai_client import AIProviderConfig
from lokarpg.translators.ai_translator import AITranslator
from lokarpg.translators.auto_repair import AutoRepairConfig, select_repair_candidates
from lokarpg.translators.base import TranslationItem
from lokarpg.web.security import UnsafeArchiveError, _validate_zip_member_path, safe_extract_zip


def _make_minimal_parsed(
    tmp_path: Path, units: list[TextUnit], *, engine: str = "mz"
) -> ParsedProject:
    data_dir = tmp_path / ("www/data" if engine == "mv" else "data")
    data_dir.mkdir(parents=True, exist_ok=True)
    profile = ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path / "www" if engine == "mv" else tmp_path,
        data_dir=data_dir,
        engine=engine,  # type: ignore[arg-type]
        game_title="TestGame",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=DatabaseTerms(),
    )
    return ParsedProject(profile=profile, logic_scan=LogicScanReport(), units=tuple(units))


def _build_cp932_zip_bytes(member_name: str, payload: bytes) -> bytes:
    """Build a valid single-file ZIP with CP932-encoded filename and UTF-8 flag (0x800) cleared."""
    name_bytes = member_name.encode("cp932")
    crc = zipfile.crc32(payload) & 0xFFFFFFFF
    size = len(payload)
    # Local file header (flag_bits=0, method=0 stored).
    local_hdr = struct.pack(
        "<IHHHHHIIIHH",
        0x04034B50,
        20,  # version needed
        0,  # flags (no UTF-8 bit 0x800)
        0,  # compression: store
        0,
        0,
        crc,
        size,
        size,
        len(name_bytes),
        0,
    )
    cd_offset = len(local_hdr) + len(name_bytes) + size
    cd_hdr = struct.pack(
        "<IHHHHHHIIIHHHHHII",
        0x02014B50,
        20,
        20,
        0,  # flags (no UTF-8 bit 0x800)
        0,
        0,
        0,
        crc,
        size,
        size,
        len(name_bytes),
        0,
        0,
        0,
        0,
        0,
        0,
    )
    eocd = struct.pack(
        "<IHHHHIIH",
        0x06054B50,
        0,
        0,
        1,
        1,
        len(cd_hdr) + len(name_bytes),
        cd_offset,
        0,
    )
    return local_hdr + name_bytes + payload + cd_hdr + name_bytes + eocd


# --- 0. Minor 1c micro-fix: WorkspaceJobLock.release preserves unreadable metadata ---


def test_workspace_job_lock_release_preserves_corrupt_metadata_file(tmp_path: Path) -> None:
    lock = WorkspaceJobLock(tmp_path, source="cli")
    lock.acquire()
    assert lock.lock_path.is_file()
    lock.lock_path.write_text("{corrupt-json", encoding="utf-8")
    lock.release()
    assert lock.lock_path.is_file()


# --- 1. F-01 & F-22: ZIP CP932 fallback and Windows illegal filename chars ---


def test_f01_zip_cp932_fallback_decodes_jp_filename_without_utf8_flag(tmp_path: Path) -> None:
    archive_bytes = _build_cp932_zip_bytes("data/テスト.txt", b"hello")
    dest = tmp_path / "extracted"
    safe_extract_zip(archive_bytes, dest)
    assert (dest / "data" / "テスト.txt").is_file()
    assert (dest / "data" / "テスト.txt").read_bytes() == b"hello"


@pytest.mark.parametrize(
    "bad_name",
    [
        "data/bad<name.json",
        "data/bad>name.json",
        'data/bad"name.json',
        "data/bad|name.json",
        "data/bad?name.json",
        "data/bad*name.json",
    ],
)
def test_f22_zip_member_path_rejects_windows_illegal_chars(bad_name: str) -> None:
    with pytest.raises(UnsafeArchiveError):
        _validate_zip_member_path(bad_name)


# --- 2. F-02 & F-23: canonical source hash & formula handling in import_review_xlsx ---


def test_f02_import_review_xlsx_uses_canonical_source_hash_from_parsed_units(
    tmp_path: Path,
) -> None:
    canonical_src = "Hello\r\nWorld\x0b!"
    xlsx_src = "Hello\nWorld!"
    unit = TextUnit(
        unit_id="Map001:cmd0",
        file_name="Map001.json",
        location="Map001:ev1:0",
        bucket="DIALOGUE",
        speaker="Hero",
        source_text=canonical_src,
    )
    parsed = _make_minimal_parsed(tmp_path, [unit])
    db_path = tmp_path / "cache.sqlite"
    xlsx_path = tmp_path / "review.xlsx"

    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Review"
    ws.append(["unit_id", "bucket", "speaker", "source_en", "translation_id"])
    ws.append([unit.unit_id, unit.bucket, unit.speaker, xlsx_src, "Halo Dunia Baru!"])
    wb.save(xlsx_path)

    with TranslationCache(db_path) as cache:
        cache.create_job(
            "job-f02",
            project_root=tmp_path,
            mode="ai",
            provider="gemini",
            model_id="test",
            total_units=1,
        )
        cache.register_job_units(
            "job-f02",
            [
                UnitProgressRecord(
                    job_id="job-f02",
                    unit_id=unit.unit_id,
                    file_name=unit.file_name,
                    cache_key="k-job-f02",
                    status="translated",
                )
            ],
        )
        # Accepted repair keyed by canonical source hash (contains \r\n and \x0b).
        canon_hash = hash_source_text(canonical_src)
        cache.upsert_unit_repairs(
            [
                UnitRepairRecord(
                    job_id="job-f02",
                    unit_id=unit.unit_id,
                    source_lang="en",
                    source_hash=canon_hash,
                    status="accepted",
                    origin_tier="mt",
                    original_text="Draft lama!",
                    repaired_text="Halo Dunia Baru!",
                    qa_flags_before=("qa_test",),
                    qa_flags_after=(),
                    provider="gemini",
                    model="test",
                    prompt_version="v1",
                    attempts=1,
                )
            ]
        )
        imported = import_review_xlsx(
            xlsx_path,
            cache,
            parsed=parsed,
            job_id="job-f02",
        )
        assert imported == 0


def _inject_cached_formula_value(xlsx_path: Path, cell_ref: str, value: str) -> None:
    """Inject a cached `<v>` string into an XLSX formula cell without running Excel."""
    buf = io.BytesIO()
    with zipfile.ZipFile(xlsx_path, "r") as zin, zipfile.ZipFile(buf, "w") as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                xml = data.decode("utf-8")
                target = f'<c r="{cell_ref}"'
                idx = xml.find(target)
                assert idx != -1
                end_idx = xml.find("</c>", idx)
                assert end_idx != -1
                cell_xml = xml[idx : end_idx + 4]
                if "<v />" in cell_xml:
                    updated_cell = cell_xml.replace("<v />", f"<v>{value}</v>", 1).replace(
                        f'<c r="{cell_ref}"', f'<c r="{cell_ref}" t="str"', 1
                    )
                elif "<v></v>" in cell_xml:
                    updated_cell = cell_xml.replace("<v></v>", f"<v>{value}</v>", 1).replace(
                        f'<c r="{cell_ref}"', f'<c r="{cell_ref}" t="str"', 1
                    )
                elif "<v>" in cell_xml:
                    updated_cell = cell_xml
                else:
                    updated_cell = cell_xml.replace("</c>", f"<v>{value}</v></c>").replace(
                        f'<c r="{cell_ref}"', f'<c r="{cell_ref}" t="str"', 1
                    )
                xml = xml[:idx] + updated_cell + xml[end_idx + 4 :]
                data = xml.encode("utf-8")
            zout.writestr(item, data)
    xlsx_path.write_bytes(buf.getvalue())


def test_f23_import_review_xlsx_formula_uses_cached_value_or_skips_with_warning(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    u_cached = TextUnit(
        unit_id="u-cached",
        file_name="Map001.json",
        location="Map001:ev1:0",
        bucket="DIALOGUE",
        speaker="Hero",
        source_text="Hello world",
    )
    u_empty = TextUnit(
        unit_id="u-empty",
        file_name="Map001.json",
        location="Map001:ev1:1",
        bucket="DIALOGUE",
        speaker="Hero",
        source_text="Goodbye world",
    )
    parsed = _make_minimal_parsed(tmp_path, [u_cached, u_empty])
    xlsx_path = tmp_path / "formula.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Review"
    ws.append(["unit_id", "bucket", "speaker", "source_en", "translation_id"])
    ws.append([u_cached.unit_id, "DIALOGUE", "Hero", u_cached.source_text, '="Halo dunia"'])
    ws.append(
        [u_empty.unit_id, "DIALOGUE", "Hero", u_empty.source_text, "=VLOOKUP(A3,B:C,2,FALSE)"]
    )
    wb.save(xlsx_path)
    _inject_cached_formula_value(xlsx_path, "E2", "Halo dunia")

    db_path = tmp_path / "cache.sqlite"
    with caplog.at_level(logging.WARNING), TranslationCache(db_path) as cache:
        imported = import_review_xlsx(xlsx_path, cache, parsed=parsed)
        assert imported == 1
        stored = {
            row[0] for row in cache._conn.execute("SELECT translated_text FROM translations;")
        }
        assert stored == {"Halo dunia"}
    assert any("formula" in rec.message.lower() for rec in caplog.records)


# --- 3. F-03, F-04, F-15: fullwidth JP ruby & escape normalization ---


def test_f03_f04_f15_fullwidth_jp_ruby_and_escape_normalization(tmp_path: Path) -> None:
    assert strip_ruby_tags("＼｛漢字｜かんじ｝") == "漢字"
    assert strip_ruby_tags("｛漢字｜かんじ｝") == "漢字"
    assert strip_ruby_tags("￥｛魔法｜まほう｝") == "魔法"

    profile = _make_minimal_parsed(tmp_path, []).profile
    measurer = TextWidthMeasurer(profile, config=LayoutConfig())
    assert measurer.measure_line("＼｛漢字｜かんじ｝") == pytest.approx(
        measurer.measure_line("漢字"), abs=0.5
    )

    toks_brace = tokenize_mv_escapes("＼｛あ")
    assert toks_brace[0].raw == "＼｛"
    assert toks_brace[0].code_key == "\\{"
    assert toks_brace[1].raw == "あ"

    toks_wait = tokenize_mv_escapes("＼！あ")
    assert toks_wait[0].raw == "＼！"
    assert toks_wait[0].code_key == "\\!"
    assert toks_wait[1].raw == "あ"

    w_fw, end_fw = measurer.measure_tokens(tokenize_mv_escapes("＼｛A"))
    w_asc, end_asc = measurer.measure_tokens(tokenize_mv_escapes(r"\{A"))
    assert end_fw == end_asc
    assert end_fw > measurer.config.font_size
    assert w_fw == pytest.approx(w_asc, abs=0.5)


# --- 4. F-05 & F-16: plugin escape width & <WordWrap> ordering ---


def test_f05_f16_plugin_escape_width_and_wordwrap_order(tmp_path: Path) -> None:
    profile = _make_minimal_parsed(tmp_path, []).profile
    measurer = TextWidthMeasurer(profile, config=LayoutConfig())
    for esc in (
        r"\ii[1]",
        r"\iw[1]",
        r"\ia[1]",
        r"\ItemName[1]",
        r"\WeaponName[1]",
        r"\SkillName[1]",
    ):
        assert measurer.measure_line(esc) > 0.0

    long_para = "<WordWrap>\\C[1]<center>" + ("kata " * 40) + "<br>" + ("lanjut " * 40)
    pages = paginate_dialogue_lines(
        [long_para],
        measurer=measurer,
        max_width=400.0,
        word_wrap_mode=True,
    )
    assert len(pages) >= 2
    for page in pages:
        first_line = page[0]
        if "<wordwrap>" in first_line.lower():
            assert first_line.startswith("<WordWrap>")


# --- 5. F-12: timeout bisection for local openai_compat ---


def test_f12_local_openai_compat_bisects_on_timeout() -> None:
    from lokarpg.translators.ai_client import AIChatResult
    from lokarpg.translators.base import TranslationBackendError

    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="local-model",
        base_url="http://127.0.0.1:8080/v1",
        api_key="lm-studio",
        batch_size=4,
    )
    translator = AITranslator(cfg, max_batch_tokens=2000)

    items = [
        TranslationItem(
            unit_id=f"u{i}",
            bucket="DIALOGUE",
            speaker="Hero",
            source_text=f"Line {i}",
        )
        for i in range(4)
    ]

    async def _run() -> None:
        seen_sizes: list[int] = []

        async def _fake_complete(**kw):
            prompt = kw.get("user_prompt", "")
            count = prompt.count('"id"')
            seen_sizes.append(count)
            if count > 1:
                raise TranslationBackendError("ReadTimeout", status_code=None)
            import re

            m = re.search(r'"id"\s*:\s*(\d+)', prompt)
            rid = int(m.group(1)) if m else 0
            return AIChatResult(
                text=f'{{"id":{rid},"text":"Baris {rid}"}}',
                prompt_tokens=10,
                completion_tokens=10,
            )

        translator._client.complete = AsyncMock(side_effect=_fake_complete)
        results = await translator.translate_batch(items)
        assert len(results.results) == 4
        assert any(sz > 1 for sz in seen_sizes)
        assert any(sz == 1 for sz in seen_sizes)

    asyncio.run(_run())


# --- 6. F-13: _can_start_js_regex after control-flow parens ---


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("if (x) /abc/.test(s)", True),
        ("while (a) /re/.exec(b)", True),
        ("for (;;) /re/.test(s)", True),
        ("with (o) /re/.test(s)", True),
        ("(a + b) / 2", False),
        ("fn() / 2", False),
        ("if (x) return (a) / 2", False),
    ],
)
def test_f13_can_start_js_regex_after_control_parens(code: str, expected: bool) -> None:
    slash_idx = code.index("/")
    assert _can_start_js_regex(code, slash_idx) is expected


# --- 7. F-18: Stage-3 budget counts unique dedup_key ---


def test_f18_stage3_budget_counts_unique_dedup_keys(tmp_path: Path) -> None:
    units = [
        TextUnit(
            unit_id=f"dup-{i}",
            file_name="Map001.json",
            location=f"Map001:ev1:{i}",
            bucket="DIALOGUE",
            speaker="Hero",
            source_text="Attack!",
        )
        for i in range(3)
    ] + [
        TextUnit(
            unit_id="uniq-1",
            file_name="Map001.json",
            location="Map001:ev1:3",
            bucket="DIALOGUE",
            speaker="Hero",
            source_text="Defend!",
        )
    ]
    parsed = _make_minimal_parsed(tmp_path, units)
    db_path = tmp_path / "cache.sqlite"
    with TranslationCache(db_path) as cache:
        cache.create_job(
            "job-f18",
            project_root=tmp_path,
            mode="ai",
            provider="gemini",
            model_id="test",
            total_units=len(units),
        )
        prog_rows: list[UnitProgressRecord] = []
        cache_rows: list[CacheEntry] = []
        for idx, u in enumerate(units):
            ck = f"k-{idx}"
            draft = "Draft serang" if u.source_text == "Attack!" else "Draft tahan"
            prog_rows.append(
                UnitProgressRecord(
                    job_id="job-f18",
                    unit_id=u.unit_id,
                    file_name=u.file_name,
                    cache_key=ck,
                    status="translated",
                )
            )
            cache_rows.append(
                CacheEntry(
                    cache_key=ck,
                    source_hash=hash_source_text(u.source_text),
                    source_text=u.source_text,
                    translated_text=draft,
                    mode="ai",
                    provider="gemini",
                    model_id="test",
                    context_bucket=u.bucket,
                    speaker_id=u.speaker,
                    origin="ai_cerdas",
                    source_lang="en",
                )
            )
        cache.upsert_translations(cache_rows)
        cache.register_job_units("job-f18", prog_rows)

        qa_report = QAReport(unit_flags={u.unit_id: ("qa_script_leak",) for u in units})
        winner_tiers = {u.unit_id: "mt" for u in units}
        cfg = AutoRepairConfig(enabled=True, budget_ratio=1.0, budget_cap=2)
        cands = select_repair_candidates(
            parsed,
            cache,
            job_id="job-f18",
            source_lang="en",
            qa_report=qa_report,
            winner_tiers=winner_tiers,
            config=cfg,
        )
        selected_ids = {c.unit.unit_id for c in cands}
        assert selected_ids == {"dup-0", "dup-1", "dup-2", "uniq-1"}
