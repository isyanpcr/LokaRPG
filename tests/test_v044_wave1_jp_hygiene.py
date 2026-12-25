"""TDD tests for v0.4.4 Wave 1: JP punctuation hygiene, wave-dash QA, XLSX severity, battle log."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import openpyxl
import pytest

from lokarpg.core.builder import (
    _COLLAPSED_REVIEW_XLSX_HEADERS,
    _QUARANTINED_XLSX_HEADERS,
    _XLSX_HEADERS,
    export_review_xlsx,
    import_review_xlsx,
)
from lokarpg.core.cache import TranslationCache
from lokarpg.core.models import (
    DatabaseTerms,
    FontInfo,
    LogicScanReport,
    ParsedProject,
    PluginFlags,
    ProjectProfile,
    QAReport,
    TextUnit,
)
from lokarpg.core.qa import check_unit_qa
from lokarpg.core.validator import validate_translation
from lokarpg.l10n.en_id.postedit import (
    PostEditor,
    normalize_jp_punctuation_preserving_urls,
)
from lokarpg.translators.free_google import ShortPhraseDict


def _make_unit(
    unit_id: str,
    source_text: str,
    *,
    bucket: str = "DIALOGUE",
    speaker: str = "Hero",
) -> TextUnit:
    return TextUnit(
        unit_id=unit_id,
        file_name="Map001.json",
        location="events[1].list[0].parameters[0]",
        bucket=bucket,  # type: ignore[arg-type]
        speaker=speaker,
        source_text=source_text,
    )


def _make_parsed(tmp_path: Path, units: list[TextUnit]) -> ParsedProject:
    profile = ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path,
        data_dir=tmp_path / "data",
        game_title="TestGame",
        plugins=PluginFlags(),
        font=FontInfo(family="GameFont", has_indonesian_diacritics=True, font_file=None),
        database=DatabaseTerms(),
    )
    return ParsedProject(profile=profile, logic_scan=LogicScanReport(), units=tuple(units))


def test_jp_punctuation_normalizes_lenticular_and_guillemets() -> None:
    assert normalize_jp_punctuation_preserving_urls("【重要】") == "[重要]"
    assert normalize_jp_punctuation_preserving_urls("«Gwooooo!»") == '"Gwooooo!"'

    pe_ja = PostEditor(source_lang="ja")
    assert pe_ja.postedit("【Penting】", source_text="【重要】", source_lang="ja") == "[Penting]"
    assert pe_ja.postedit("«Gwooooo!»", source_text="«Gwooooo!»", source_lang="ja") == '"Gwooooo!"'

    # Normalized target must not trigger qa_script_leak.
    unit = _make_unit("u1", "【重要】")
    normalized_dst = pe_ja.postedit("【Penting】", source_text=unit.source_text, source_lang="ja")
    qa_flags = {i.code for i in check_unit_qa(unit, normalized_dst, source_lang="ja")}
    assert "qa_script_leak" not in qa_flags


def test_en_source_does_not_normalize_lenticular_or_guillemets() -> None:
    pe_en = PostEditor(source_lang="en")
    assert pe_en.postedit("«Gwooooo!»", source_text="«Gwooooo!»", source_lang="en") == "«Gwooooo!»"
    assert pe_en.postedit("【Note】", source_text="【Note】", source_lang="en") == "【Note】"


@pytest.mark.parametrize(
    ("src", "dst"),
    [
        ("そういえば～", "Ngomong-ngomong~"),
        ("そういえば～", "Ngomong-ngomong～"),
        ("またね〜", "Sampai jumpa~"),
        ("またね〜", "Sampai jumpa〜"),
    ],
)
def test_qa_wave_dash_end_punctuation_no_false_positive(src: str, dst: str) -> None:
    unit = _make_unit("u_wave", src)
    codes = {i.code for i in check_unit_qa(unit, dst, source_lang="ja")}
    assert "qa_midword_truncation" not in codes
    assert "qa_end_punctuation_mismatch" not in codes


def test_qa_genuine_midword_truncation_still_flagged() -> None:
    en_unit = _make_unit("u_en_trunc", "He opened the door and saw something.")
    en_codes = {
        i.code
        for i in check_unit_qa(en_unit, "Dia membuka pintu dan melihat ses-", source_lang="en")
    }
    assert "qa_midword_truncation" in en_codes

    jp_unit = _make_unit("u_jp_trunc", "扉を開けて何かを見た。")
    jp_codes = {
        i.code
        for i in check_unit_qa(jp_unit, "Dia membuka pintu dan melihat ses-", source_lang="ja")
    }
    assert "qa_midword_truncation" in jp_codes


def test_export_review_xlsx_includes_severity_and_import_legacy_works(tmp_path: Path) -> None:
    assert _XLSX_HEADERS[-1] == "severity"
    assert "severity" in _QUARANTINED_XLSX_HEADERS
    assert "severity" in _COLLAPSED_REVIEW_XLSX_HEADERS

    units = [
        _make_unit("u_high", "Hello."),
        _make_unit("u_med", "Wait."),
        _make_unit("u_low", "Okay."),
        _make_unit("u_clean", "Good morning."),
        _make_unit("u_q", "Broken \\V[1]."),
    ]
    parsed = _make_parsed(tmp_path, units)
    translations = {
        "u_high": "Halo.",
        "u_med": "Tunggu.",
        "u_low": "Oke.",
        "u_clean": "Selamat pagi.",
        "u_q": "Rusak.",
    }
    qa_report = QAReport(
        unit_flags={
            "u_high": ("qa_script_leak",),
            "u_med": ("qa_end_punctuation_mismatch",),
            "u_low": ("qa_emoji_parity",),
            "u_q": ("qa_script_leak",),
        }
    )

    # Non-collapsed export
    out_xlsx = tmp_path / "review.xlsx"
    export_review_xlsx(
        parsed,
        translations,
        out_xlsx,
        qa_report=qa_report,
        quarantined_unit_ids={"u_q"},
    )
    wb = openpyxl.load_workbook(out_xlsx, read_only=True)
    try:
        review_rows = list(wb["Review"].iter_rows(values_only=True))
        r_hdr = list(review_rows[0])
        assert r_hdr[-1] == "severity"
        r_sev_idx = r_hdr.index("severity")
        r_uid_idx = r_hdr.index("unit_id")
        sev_by_uid = {row[r_uid_idx]: row[r_sev_idx] for row in review_rows[1:]}
        assert sev_by_uid["u_high"] == "high"
        assert sev_by_uid["u_med"] == "medium"
        assert sev_by_uid["u_low"] == "low"
        assert sev_by_uid["u_clean"] in ("", None)

        q_rows = list(wb["Quarantined"].iter_rows(values_only=True))
        q_hdr = list(q_rows[0])
        assert "severity" in q_hdr
        q_sev_idx = q_hdr.index("severity")
        q_uid_idx = q_hdr.index("unit_id")
        q_sev_by_uid = {row[q_uid_idx]: row[q_sev_idx] for row in q_rows[1:]}
        assert q_sev_by_uid["u_q"] == "high"
    finally:
        wb.close()

    # Collapsed export
    out_collapsed = tmp_path / "review_collapsed.xlsx"
    export_review_xlsx(
        parsed,
        translations,
        out_collapsed,
        qa_report=qa_report,
        quarantined_unit_ids={"u_q"},
        collapsed=True,
    )
    wb_c = openpyxl.load_workbook(out_collapsed, read_only=True)
    try:
        c_rows = list(wb_c["Review"].iter_rows(values_only=True))
        c_hdr = list(c_rows[0])
        assert "severity" in c_hdr
        c_sev_idx = c_hdr.index("severity")
        c_uid_idx = c_hdr.index("unit_id")
        c_sev_by_uid = {row[c_uid_idx]: row[c_sev_idx] for row in c_rows[1:]}
        assert c_sev_by_uid["u_high"] == "high"
        assert c_sev_by_uid["u_med"] == "medium"
        assert c_sev_by_uid["u_low"] == "low"
        assert c_sev_by_uid["u_clean"] in ("", None)
    finally:
        wb_c.close()

    # Legacy XLSX without `severity` column must still import cleanly.
    legacy_xlsx = tmp_path / "legacy.xlsx"
    wb_leg = openpyxl.Workbook()
    ws_leg: Any = wb_leg.active
    ws_leg.title = "Review"
    ws_leg.append(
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
    ws_leg.append(
        [
            "u_clean",
            "Map001.json",
            "events[1].list[0].parameters[0]",
            "DIALOGUE",
            "Hero",
            "Good morning.",
            "Selamat pagi sekali.",
            "",
            "translated",
        ]
    )
    wb_leg.save(legacy_xlsx)
    wb_leg.close()

    cache = TranslationCache(tmp_path / "cache.sqlite")
    try:
        imported = import_review_xlsx(legacy_xlsx, cache, parsed=parsed, source_lang="en")
    finally:
        cache.close()
    assert imported == 1


@pytest.mark.parametrize(
    "phrase",
    [
        "は%1を唱えた！",
        "を毒状態にした！",
        "は毒にかかった！",
        "を暗闇に閉ざした！",
        "は暗闇に閉ざされた！",
        "を沈黙させた！",
        "は沈黙した！",
        "を激昂させた！",
        "は激昂した！",
        "を混乱させた！",
        "は混乱した！",
        "を魅了した！",
        "は魅了された！",
        "を眠らせた！",
        "は眠った！",
        "は倒れた！",
        "は逃げ出した！",
    ],
)
def test_ja_battle_log_short_phrases_hit_and_validate(phrase: str) -> None:
    sp = ShortPhraseDict(source_lang="ja")
    hit = sp.lookup(phrase, "BATTLE_LOG")
    assert hit is not None, f"Missing BATTLE_LOG template for {phrase!r}"
    res = validate_translation(phrase, hit, bucket="BATTLE_LOG", source_lang="ja")
    assert res.valid, f"Validation failed for {phrase!r} -> {hit!r}: {res.errors}"


def test_wave1b_cjk_punct_residual_separated_from_script_leak() -> None:
    """Residual CJK punctuation triggers medium qa_cjk_punct_residual, not high qa_script_leak."""
    from lokarpg.core.qa import get_qa_flag_severity

    assert get_qa_flag_severity("qa_cjk_punct_residual") == "medium"
    assert get_qa_flag_severity("qa_script_leak") == "high"

    u = TextUnit(
        unit_id="u_cjk_punct",
        file_name="Map001.json",
        bucket="DIALOGUE",
        source_text="【重要】テスト。",
        location="Map001:ev1:0",
    )
    issues = check_unit_qa(
        u,
        "【Penting】Tes selesai。",
        source_lang="ja",
        force_no_lingua=True,
    )
    codes = {i.code for i in issues}
    assert "qa_cjk_punct_residual" in codes
    assert "qa_script_leak" not in codes

    # Middle dot U+30FB remains excluded from both script leak and CJK punctuation residual.
    u_dot = TextUnit(
        unit_id="u_dot",
        file_name="Map001.json",
        bucket="DIALOGUE",
        source_text="テスト・完了",
        location="Map001:ev1:1",
    )
    dot_issues = check_unit_qa(
        u_dot,
        "Tes・selesai",
        source_lang="ja",
        force_no_lingua=True,
        only_codes=frozenset({"qa_script_leak", "qa_cjk_punct_residual"}),
    )
    assert dot_issues == []


def test_wave1b_unicode_18_ext_j_and_cn_tw_zh_detection_and_qa() -> None:
    """Unicode 18.0.0 Ext J + Radicals/Bopomofo/Kana-Ext are detected, and CN/TW stays zh."""
    from lokarpg.core.script_detect import (
        CJK_SCRIPT_RE,
        detect_project_source_lang,
        evaluate_source_lang_mismatch,
        is_cjk_script_char,
    )

    for ch in (
        "\U000323b0",
        "\U0003347f",
        "\u2e80",
        "\u3105",
        "\u31c0",
        "\U0001aff0",
        "\U0001b001",
    ):
        assert is_cjk_script_char(ch) is True, hex(ord(ch))
        assert CJK_SCRIPT_RE.search(ch) is not None, hex(ord(ch))
    assert is_cjk_script_char("\u30fb") is False
    assert is_cjk_script_char("【") is False

    # Ext J character leaking into translation triggers qa_script_leak without unicodedata.category.
    u_extj = TextUnit(
        unit_id="u_extj",
        file_name="Map001.json",
        bucket="DIALOGUE",
        source_text="古文字\U000323b0",
        location="Map001:ev1:2",
    )
    extj_codes = {
        i.code
        for i in check_unit_qa(
            u_extj,
            "Teks kuno \U000323b0",
            source_lang="ja",
            force_no_lingua=True,
            only_codes=frozenset({"qa_script_leak"}),
        )
    }
    assert "qa_script_leak" in extj_codes

    # Simplified Chinese with 1 stray default-plugin Japanese kana still detects as zh.
    cn_texts = [f"这是第{i}个测试句子，请确认购买装备。" for i in range(25)] + ["アイテム"]
    lang_cn, counts_cn = detect_project_source_lang(cn_texts)
    assert lang_cn == "zh"
    mm_cn = evaluate_source_lang_mismatch("en", lang_cn, counts_cn)
    assert mm_cn["level"] == "unsupported_script"

    # Pure Traditional Chinese (TW/HK, 0 kana, 0 simplified markers, >= 10 Han lines) detects as zh.
    tw_texts = [f"勇者踏上冒險旅途第{i}章，守護王國和平。" for i in range(15)]
    lang_tw, counts_tw = detect_project_source_lang(tw_texts)
    assert lang_tw == "zh"
    assert evaluate_source_lang_mismatch("en", lang_tw, counts_tw)["level"] == "unsupported_script"

    # check_unit_qa in zh mode checks Han passthrough/leak/punct without triggering EN heuristics.
    u_zh = TextUnit(
        unit_id="u_zh",
        file_name="Map001.json",
        bucket="DIALOGUE",
        source_text="勇者拿起长剑出发。",
        location="Map001:ev1:3",
    )
    zh_same = {i.code for i in check_unit_qa(u_zh, "勇者拿起长剑出发。", source_lang="zh")}
    assert "qa_untranslated_exact" in zh_same
    assert "qa_still_english" not in zh_same
    assert "qa_high_english_overlap" not in zh_same

    zh_ok = check_unit_qa(
        u_zh,
        "Pahlawan mengambil pedang panjang lalu berangkat.",
        source_lang="zh",
        force_no_lingua=True,
    )
    assert not any(
        i.code in ("qa_still_english", "qa_high_english_overlap", "qa_untranslated_exact")
        for i in zh_ok
    )
