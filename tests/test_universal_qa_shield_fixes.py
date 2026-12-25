from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from lokarpg.core.models import (
    DatabaseTerms,
    FontInfo,
    GameStyleProfile,
    GlossaryTerm,
    LogicScanReport,
    ParsedProject,
    PluginFlags,
    ProjectProfile,
    TextUnit,
    TranslationItem,
)
from lokarpg.core.qa import (
    _mask_kaomoji,
    audit_hapax_legomena,
    check_unit_qa,
    strip_escapes_to_plain,
)
from lokarpg.core.shield import (
    SHIELD_TERM_TABLES,
    collect_shield_terms,
    is_common_english_term,
    is_expressive_vocalization,
)
from lokarpg.l10n.en_id.postedit import DEFAULT_DEITY_NYA_WHITELIST, PostEditor
from lokarpg.translators.ai_client import AIProviderConfig
from lokarpg.translators.ai_translator import AITranslator, translation_items_from_parsed
from lokarpg.translators.profiler import _parse_profiler_response


def _make_unit(
    unit_id: str,
    source_text: str,
    *,
    bucket: str = "DIALOGUE",
    speaker: str = "NARRATOR",
) -> TextUnit:
    return TextUnit(
        unit_id=unit_id,
        file_name="Map001.json",
        bucket=bucket,  # type: ignore[arg-type]
        source_text=source_text,
        speaker=speaker,
        location="ev1",
    )


def _make_parsed(tmp_path: Path, db: DatabaseTerms, units: tuple[TextUnit, ...]) -> ParsedProject:
    data_dir = tmp_path / "data"
    data_dir.mkdir(exist_ok=True)
    profile = ProjectProfile(
        project_root=tmp_path,
        app_root=tmp_path,
        data_dir=data_dir,
        game_title="Universal Test",
        plugins=PluginFlags(),
        font=FontInfo(),
        database=db,
    )
    return ParsedProject(profile=profile, logic_scan=LogicScanReport(), units=units)


def test_states_and_skills_excluded_from_shield_and_mechanic_terms_common() -> None:
    assert "States" not in SHIELD_TERM_TABLES
    assert "Skills" not in SHIELD_TERM_TABLES

    mechanic_words = (
        "poison",
        "recover",
        "attack",
        "rage",
        "heal",
        "stun",
        "blind",
        "silence",
        "burn",
        "freeze",
        "curse",
        "focus",
        "drain",
        "strike",
        "counter",
        "barrier",
        "revive",
        "charm",
        "fear",
        "bleed",
        "shock",
    )
    for word in mechanic_words:
        assert is_common_english_term(word) is True, word

    db = DatabaseTerms(
        terms_by_table={
            "Actors": ("Aldric",),
            "Items": ("Lunar Crest",),
            "Enemies": ("Gloomstalker",),
            "Classes": ("Paladin",),
            "MapInfos": ("Crystal Cave",),
            "Skills": ("Recover", "Silver Slash"),
            "States": ("Poison", "Blight"),
        },
        protected_terms=frozenset(
            {"Aldric", "Lunar Crest", "Gloomstalker", "Paladin", "Crystal Cave"}
        ),
    )
    shielded = set(collect_shield_terms(db))
    assert shielded == {"Lunar Crest", "Gloomstalker", "Paladin", "Crystal Cave"}
    assert "Poison" not in shielded
    assert "Blight" not in shielded
    assert "Recover" not in shielded
    assert "Silver Slash" not in shielded


def test_profiler_does_not_backfill_states_and_skills_as_keep(tmp_path: Path) -> None:
    db = DatabaseTerms(
        terms_by_table={
            "Actors": ("Aldric",),
            "Items": ("Elixir", "Potion"),
            "Enemies": ("Gloomstalker",),
            "Classes": ("Paladin",),
            "MapInfos": ("Crystal Cave",),
            "Skills": ("Recover", "Silver Slash"),
            "States": ("Poison", "Blight"),
        },
    )
    parsed = _make_parsed(tmp_path, db, (_make_unit("u1", "Hello."),))
    raw_prof = json.dumps(
        {
            "genre_and_tone": "Fantasy RPG",
            "default_casualness_tier": "tier_2_santai_natural",
            "genre_guard": "Natural Indonesian",
            "pronoun_entries": [],
            "glossary_entries": [],
        }
    )
    built = _parse_profiler_response(raw_prof, parsed)
    for excluded in ("Poison", "Blight", "Recover", "Silver Slash", "Potion"):
        assert excluded not in built.glossary
    for kept in ("Aldric", "Elixir", "Gloomstalker", "Paladin", "Crystal Cave"):
        assert built.glossary[kept].mode == "keep"


def test_translation_items_single_word_non_acronym_case_sensitive(tmp_path: Path) -> None:
    db = DatabaseTerms(
        terms_by_table={
            "Actors": ("Aldric",),
            "Items": ("Ember", "Blight", "Fire Sword", "MVP"),
            "Skills": ("Recover", "Silver Slash"),
            "States": ("Poison",),
        },
    )
    units = (
        _make_unit("u_lower", "The glowing ember caused a blight in the grass."),
        _make_unit("u_exact", "Found Ember and Blight inside."),
        _make_unit("u_caps", "USE EMBER AND BLIGHT NOW!"),
        _make_unit("u_multi", "Bring the fire sword to Aldric."),
        _make_unit("u_acro", "She is the MVP and mvp of the guild."),
        _make_unit("u_skill_state", "The poison is strong, I must recover quickly."),
    )
    parsed = _make_parsed(tmp_path, db, units)
    by_id = {it.unit_id: it for it in translation_items_from_parsed(parsed)}

    assert by_id["u_lower"].protected_terms == ()
    assert set(by_id["u_exact"].protected_terms) == {"Ember", "Blight"}
    assert set(by_id["u_caps"].protected_terms) == {"Ember", "Blight"}
    assert set(by_id["u_multi"].protected_terms) == {"Fire Sword", "Aldric"}
    assert by_id["u_acro"].protected_terms == ("MVP",)
    assert by_id["u_skill_state"].protected_terms == ()


def test_translate_batch_passes_bucket_to_normalize_for_translation() -> None:
    captured_user_prompts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_txt = (
            body["candidates"][0]["content"]["parts"][0]["text"]
            if "candidates" in body
            else body["contents"][0]["parts"][0]["text"]
        )
        captured_user_prompts.append(user_txt)
        resp_json = {"translations": [{"id": 0, "text": "Aldric: Buka peti"}]}
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": json.dumps(resp_json)}]}}]},
        )

    async def run() -> str:
        cfg = AIProviderConfig(
            provider="gemini",
            model_id="gemini-3.5-flash-lite",
            api_key=SecretStr("AIzaFakeChoiceBucket12345"),
        )
        async with AITranslator(
            cfg,
            transport=httpx.MockTransport(handler),
        ) as tr:
            res = await tr.translate_batch(
                [
                    TranslationItem(
                        unit_id="ch_1",
                        file_name="Map001.json",
                        bucket="CHOICE",
                        source_text="Aldric: Open chest",
                    )
                ]
            )
            return res.results[0].translated_text

    out = asyncio.run(run())
    assert out == "Aldric: Buka peti"
    assert "Aldric: Open chest" in captured_user_prompts[0]


def test_deity_nya_whitelist_and_ai_output_fixes_misused_nya() -> None:
    expected_terms = {"tuhan", "allah", "hamba", "umat", "sabda", "firman", "rahmat", "surga"}
    assert expected_terms <= DEFAULT_DEITY_NYA_WHITELIST

    editor = PostEditor()
    for term in expected_terms:
        sample = f"Semoga {term.capitalize()}-Nya memberkati kita."
        assert editor.postedit(sample, bucket="DIALOGUE") == sample
        assert check_unit_qa(_make_unit(f"deity_{term}", "May God bless us."), sample) == []

    def handler(request: httpx.Request) -> httpx.Response:
        resp_json = {
            "translations": [
                {
                    "id": 0,
                    "text": (
                        "Hero-Nya mengisi HP-ku dan HP-mu atas izin Tuhan-Nya "
                        "dan Allah-Nya dengan <C1><T0><C2>."
                    ),
                }
            ]
        }
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": json.dumps(resp_json)}]}}]},
        )

    profile = GameStyleProfile(
        game_title="Test",
        genre_and_tone="Fantasy",
        glossary={"Lunar Crest": GlossaryTerm(target="Lunar Crest", mode="keep")},
    )

    async def run() -> str:
        cfg = AIProviderConfig(
            provider="gemini",
            model_id="gemini-3.5-flash-lite",
            api_key=SecretStr("AIzaFakeDeityNya12345"),
        )
        async with AITranslator(
            cfg,
            style_profile=profile,
            transport=httpx.MockTransport(handler),
        ) as tr:
            res = await tr.translate_batch(
                [
                    TranslationItem(
                        unit_id="u_deity",
                        file_name="Map001.json",
                        bucket="DIALOGUE",
                        source_text=(
                            r"Hero refilled my HP and your HP by God's will "
                            r"with \C[2]Lunar Crest\C[0]."
                        ),
                        protected_terms=("Lunar Crest",),
                    )
                ]
            )
            return res.results[0].translated_text

    out = asyncio.run(run())
    assert "Heronya" in out
    assert "Hero-Nya" not in out
    assert "Tuhan-Nya" in out
    assert "Allah-Nya" in out
    assert "HP ku" in out
    assert "HP mu" in out
    assert "HP-ku" not in out
    assert "HP-mu" not in out
    assert r"\C[2]Lunar Crest\C[0]" in out


def test_asterisk_sfx_nonverbal_and_untranslated_exact_guard() -> None:
    assert is_expressive_vocalization("*Squish*") is True
    assert is_expressive_vocalization("*Squish* *Splurt* *Splish*") is True
    assert is_expressive_vocalization("*Tap tap*") is True
    assert is_expressive_vocalization("*This is an italic sentence*") is False
    assert is_expressive_vocalization("*Wait, stop right now!*") is False

    u_sfx_only = _make_unit("sfx1", "*Squish* *Splurt* *Splish*")
    assert check_unit_qa(u_sfx_only, "*Squish* *Splurt* *Splish*") == []

    u_sfx_short = _make_unit("sfx2", "*Squish* *Splurt* Stop!")
    flags_short = {i.code for i in check_unit_qa(u_sfx_short, "*Squish* *Splurt* Stop!")}
    assert "qa_untranslated_exact" not in flags_short

    u_sfx_long = _make_unit("sfx3", "*Squish* Please run away now!")
    flags_long = {i.code for i in check_unit_qa(u_sfx_long, "*Squish* Please run away now!")}
    assert "qa_untranslated_exact" in flags_long


def test_hapax_consonant_anomaly_ignores_stretched_sfx_keeps_typos() -> None:
    units = [
        _make_unit("h1", "Rahhhhhhh!!"),
        _make_unit("h2", "Ugagahgagahhhhh!!"),
        _make_unit("h3", "Nngghhhhhhhh!"),
        _make_unit("h4", "Inspect the ancient rune."),
    ]
    translations = {
        "h1": "Rahhhhhhh!!",
        "h2": "Ugagahgagahhhhh!!",
        "h3": "Nngghhhhhhhh!",
        "h4": "Periksa simbol kuno xtprw itu.",
    }
    issues = audit_hapax_legomena(units, translations)
    flagged_ids = {iss.unit_id for iss in issues}
    assert "h1" not in flagged_ids
    assert "h2" not in flagged_ids
    assert "h3" not in flagged_ids
    assert "h4" in flagged_ids


@pytest.mark.parametrize(
    ("src", "dst"),
    [
        ("Meet at 10 AM.", "Temui pukul 10.00."),
        ("Meet at 3 PM.", "Temui pukul 15.00."),
        ("Meet at 3 PM.", "Temui pukul 03.00."),
        ("Meet at 9:30 AM.", "Temui pukul 09.30."),
        ("Meet at 3:30 PM.", "Temui pukul 15.30."),
        ("Meet at 01:00PM.", "Temui pukul 13:00."),
        ("Meet at 2:30 PM.", "Temui pukul 14:30."),
        ("Meet at 12:00AM.", "Temui pukul 00:00."),
        ("Meet at 12:30PM.", "Temui pukul 12:30."),
        ("You got a Detective Point!", "Kamu mendapat 1 Poin Detektif!"),
        ("Wait one second.", "Tunggu 1 detik."),
        ("Find a single key.", "Temukan 1 kunci."),
    ],
)
def test_qa_lost_number_allows_clock_conversion_and_singular_article(src: str, dst: str) -> None:
    flags = {i.code for i in check_unit_qa(_make_unit("num_ok", src), dst)}
    assert "qa_lost_number" not in flags


def test_qa_lost_number_still_flags_wrong_hour_or_dropped_or_extra_numbers() -> None:
    wrong_hour = {
        i.code for i in check_unit_qa(_make_unit("nh", "Meet at 10 AM."), "Temui pukul 11.00.")
    }
    assert "qa_lost_number" in wrong_hour

    wrong_colon_hour = {
        i.code for i in check_unit_qa(_make_unit("nhc", "Meet at 01:00PM."), "Temui pukul 15:00.")
    }
    assert "qa_lost_number" in wrong_colon_hour

    no_article = {
        i.code
        for i in check_unit_qa(_make_unit("na", "You got 2 keys!"), "Kamu mendapat 2 1 kunci!")
    }
    assert "qa_lost_number" in no_article

    lost_two = {
        i.code
        for i in check_unit_qa(
            _make_unit("nl", "You got a Detective Point and 2 coins!"),
            "Kamu mendapat 1 Poin Detektif dan banyak koin!",
        )
    }
    assert "qa_lost_number" in lost_two


def test_eyd_v_hyphenated_acronyms_allowed_by_postedit_and_qa() -> None:
    editor = PostEditor()
    assert editor.postedit("Cek HP-ku, HP-mu, dan HP-nya!", bucket="DIALOGUE") == (
        "Cek HP ku, HP mu, dan HP nya!"
    )

    u_clean = _make_unit("eyd_ok", "Check your HP, my MP, and his EXP!")
    assert check_unit_qa(u_clean, "Cek HP mu, MPku, dan EXPnya!") == []

    for bad_hyphen in ("Cek HP-mu!", "Lihat vibes-nya!"):
        u_bad = _make_unit("eyd_bad", "Check your HP now!")
        bad_flags = {i.code for i in check_unit_qa(u_bad, bad_hyphen)}
        assert "qa_forbidden_format" in bad_flags, bad_hyphen


def test_asterisk_sfx_expanded_symbols_and_english_monologue_guard() -> None:
    """Repeated/punctuated SFX pass while English clause monologues stay non-SFX."""
    assert is_expressive_vocalization("*Squish♥, squish♥, squish♥!*") is True
    assert is_expressive_vocalization("*sigh!*") is True
    assert is_expressive_vocalization("*huff, huff...*") is True
    assert is_expressive_vocalization("*I need to leave now.*") is False
    assert is_expressive_vocalization("*She runs!*") is False
    assert is_expressive_vocalization("*In silence*") is False
    for non_sfx in (
        "*Run!*",
        "*Help!*",
        "*Wait...*",
        "*Stop!*",
        "*Impossible!*",
        "*Silence.*",
        "*I need to leave now.*",
    ):
        assert is_expressive_vocalization(non_sfx) is False, non_sfx

    u_sfx = _make_unit("sfx_heart", "*Squish♥, squish♥, squish♥!*")
    assert check_unit_qa(u_sfx, "*Squish♥, squish♥, squish♥!*") == []

    u_mono = _make_unit("sfx_mono", "*I need to leave now.*")
    mono_flags = {i.code for i in check_unit_qa(u_mono, "*I need to leave now.*")}
    assert "qa_untranslated_exact" in mono_flags


def test_strip_escapes_formatting_vs_printing_and_glued_escape_clitic() -> None:
    """Zero-width formatting escapes do not split words or trigger glued_escape_clitic."""
    assert strip_escapes_to_plain(r"\C[2]Ramuan\C[0]mu") == "Ramuanmu"
    assert strip_escapes_to_plain(r"\fs[24]Ramuan\frmu") == "Ramuanmu"
    assert strip_escapes_to_plain(r"\fiKata\fbnya") == "Katanya"
    assert strip_escapes_to_plain(r"Ka\.ta\|dan\!mu\^") == "Katadanmu"
    assert strip_escapes_to_plain(r"\>Kata\<mu") == "Katamu"
    assert strip_escapes_to_plain(r"<b>Kata</b>mu <i>itu</i>") == "Katamu itu"
    assert strip_escapes_to_plain(r"Milik\N[1]ku") == "Milik ku"
    assert strip_escapes_to_plain(r"Harga\Gnya") == "Harga nya"
    assert strip_escapes_to_plain(r"Skor\V[1]ku") == "Skor ku"
    assert strip_escapes_to_plain(r"Pesan%1nya") == "Pesan nya"
    assert strip_escapes_to_plain(r"A\N[\V[1]]B") == "A B"

    # Formatting escapes with attached clitics are allowed.
    u_fmt_ok = _make_unit("fmt_ok", r"Use \C[2]Potion\C[0] now!")
    assert check_unit_qa(u_fmt_ok, r"Pakai \C[2]Ramuan\C[0]mu sekarang!") == []

    u_fs_ok = _make_unit("fs_ok", r"Use \fs[24]Potion\fr now!")
    assert check_unit_qa(u_fs_ok, r"Pakai \fs[24]mu sekarang!") == []

    # Text-printing escapes with glued clitics now flag qa_glued_escape_clitic (high).
    for bad_text in (
        r"Itu milik \N[1]mu sekarang.",
        r"Itu milik \P[1]ku sekarang.",
        r"Skor \V[1]nya tinggi.",
        r"Milik \N[\V[1]]mu dulu.",
        r"Milik \C[2]\N[1]\C[0]nya dulu.",
        r"Skor %1mu dulu.",
        r"Harga \Gnya mahal.",
    ):
        u_bad = _make_unit("prt_bad", "Check your item status right now.")
        flags = {i.code for i in check_unit_qa(u_bad, bad_text)}
        assert "qa_glued_escape_clitic" in flags, bad_text
        assert "qa_forbidden_format" not in flags, bad_text


def test_kaomoji_mask_prevents_qa_false_positives() -> None:
    """Common kaomoji must be masked before language/word/hapax/punctuation QA checks."""
    cases = [
        ("Wait... (>_<)", "Tunggu... (>_<)"),
        ("Sorry (T_T)", "Maaf (T_T)"),
        ("Yay! (^▽^)", "Hore! (^▽^)"),
        ("Huh? (・_・;)", "Hah? (・_・;)"),
        ("Oh o_O", "Oh o_O"),
        ("Oops >.<", "Aduh >.<"),
        ("Wait! (>_<)", "Tunggu (>_<)!"),
        ("(T_T)", "(T_T)"),
    ]
    for src, dst in cases:
        assert check_unit_qa(_make_unit("kao_ok", src), dst) == [], (src, dst)

    hapax = audit_hapax_legomena(
        [_make_unit("kao_hapax", "Feeling sad (QwQ)")],
        {"kao_hapax": "Merasa sedih (QwQ)"},
    )
    assert hapax == []

    # Normal RPG parentheticals must NOT be masked as kaomoji.
    for normal_paren in (
        "(HP: 50/100)",
        "(Lv. 5)",
        "(+10 ATK)",
        "(1/3)",
        "(???)",
        "(!)",
        "(...)",
        "(*item*)",
    ):
        assert _mask_kaomoji(f"Status {normal_paren} aktif") == f"Status {normal_paren} aktif"


def test_digit_2_reduplication_exempts_common_game_and_tech_terms() -> None:
    """Common -2 terms (PS2, Stage2, etc.) pass without glossary while jalan2 still flags."""
    for term in (
        "PS2",
        "ps2",
        "MK2",
        "MP2",
        "CO2",
        "Stage2",
        "stage2",
        "Boss2",
        "Area2",
        "Room2",
        "Chapter2",
        "Act2",
        "Part2",
        "Level2",
        "Floor2",
        "Tier2",
        "Phase2",
    ):
        u_ok = _make_unit("d2_ok", f"Enter {term} carefully.")
        flags = {
            i.code
            for i in check_unit_qa(u_ok, f"Masuk {term} dengan hati-hati.", force_no_lingua=True)
        }
        assert "qa_forbidden_format" not in flags, term

    for slang in ("jalan2", "teman2", "tiba2"):
        u_bad = _make_unit("d2_bad", "Let us walk together with friends.")
        flags = {i.code for i in check_unit_qa(u_bad, f"Ayo {slang} dulu.", force_no_lingua=True)}
        assert "qa_forbidden_format" in flags, slang

    u_mix = _make_unit("d2_mix", "Defeat Boss2 with friends.")
    mix_flags = {
        i.code for i in check_unit_qa(u_mix, "Kalahkan Boss2 bersama teman2.", force_no_lingua=True)
    }
    assert "qa_forbidden_format" in mix_flags

    u_stage_monster = _make_unit("d2_stage_m", "There are many monsters in Stage2.")
    stage_m_flags = {
        i.code
        for i in check_unit_qa(
            u_stage_monster,
            "Di Stage2 ada banyak monster2.",
            force_no_lingua=True,
        )
    }
    assert "qa_forbidden_format" in stage_m_flags

    u_src_echo = _make_unit("d2_src_echo", "Enter LV2, Map2, and DLC2 now!")
    assert (
        check_unit_qa(
            u_src_echo,
            "Masuk lv2, map2, dan dlc2 sekarang!",
            force_no_lingua=True,
        )
        == []
    )


def test_extract_inline_speaker_prefix_denylist_non_speaker() -> None:
    from lokarpg.core.shield import extract_inline_speaker_prefix

    assert extract_inline_speaker_prefix("WARNING: Save now") == ("", "")
    assert extract_inline_speaker_prefix("NOTE: Check your equipment") == ("", "")
    assert extract_inline_speaker_prefix("TIP: Visit the inn") == ("", "")
    assert extract_inline_speaker_prefix("HINT: Look behind the statue") == ("", "")
    assert extract_inline_speaker_prefix("Controls: Use arrow keys to move") == ("", "")
    assert extract_inline_speaker_prefix("Left / Right: Move") == ("", "")
    assert extract_inline_speaker_prefix("Points needed to learn: 5") == ("", "")
    assert extract_inline_speaker_prefix("Rollins: Hello there!") == ("Rollins: ", "Rollins")


def test_wave_c_qa_lost_number_reconciles_spelled_english_numbers() -> None:
    for src, dst in (
        ("He's twenty-five.", "Umurnya kan udah 25 tahun."),
        ("He's twenty-five.", "Umurnya kan udah dua puluh lima tahun."),
        ("Wait five minutes.", "Tunggu 5 menit."),
        ("She found zero clues.", "Dia menemukan 0 petunjuk."),
    ):
        flags = {
            i.code
            for i in check_unit_qa(
                _make_unit("sp_ok", src),
                dst,
                force_no_lingua=True,
                only_codes={"qa_lost_number"},
            )
        }
        assert "qa_lost_number" not in flags, (src, dst)

    for src, dst in (
        ("He's twenty-five.", "Umurnya 25 25 tahun."),
        ("He's twenty-five.", "Umurnya 30 tahun."),
        ("No one saw it.", "2 orang melihatnya."),
        ("Someone arrived.", "10 orang datang."),
    ):
        flags = {
            i.code
            for i in check_unit_qa(
                _make_unit("sp_bad", src),
                dst,
                force_no_lingua=True,
                only_codes={"qa_lost_number"},
            )
        }
        assert "qa_lost_number" in flags, (src, dst)
