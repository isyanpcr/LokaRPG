"""Dedicated SFW unit tests for Cluster 3 (PostEditor/YAML) and Cluster 4 (Lexicon/Calques)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from lokarpg.core.models import BatchTranslationResult, TextUnit, TranslationItem
from lokarpg.core.qa import check_unit_qa
from lokarpg.l10n.en_id.postedit import (
    DEFAULT_DEITY_NYA_WHITELIST,
    PostEditor,
    strip_trailing_ellipsis_punct_garbage,
)
from lokarpg.translators.free_google import FreeGoogleTranslator, ShortPhraseDict


def _instant_clock_and_sleep() -> tuple[object, object]:
    now = [100.0]

    def clock() -> float:
        return now[0]

    async def sleep_fn(delay: float) -> None:
        now[0] += delay

    return clock, sleep_fn


def _make_unit(uid: str, src: str, *, bucket: str = "DIALOGUE") -> TextUnit:
    return TextUnit(
        unit_id=uid,
        file_name="Map001.json",
        bucket=bucket,  # type: ignore[arg-type]
        source_text=src,
        speaker="Aldric",
        location="Map001:ev1:p0.list[1]",
    )


def test_cluster3_santai_pronouns_restricted_to_dialogue_choice_scroll() -> None:
    editor = PostEditor()

    for bucket in ("DIALOGUE", "CHOICE", "SCROLL"):
        assert (
            editor.postedit(
                "Saya melihat Anda di sini.",
                bucket=bucket,
                speaker="Hero",  # type: ignore[arg-type]
            )
            == "Aku melihat kamu di sini."
        )

    # Non-dialogue buckets must leave Saya and Anda untouched.
    for bucket in ("UI_MENU", "BATTLE_LOG", "ITEM_DESC", "NAME"):
        assert (
            editor.postedit("Saya siap membantu Anda.", bucket=bucket)  # type: ignore[arg-type]
            == "Saya siap membantu Anda."
        )

    # Formal and netral registers keep Saya and Anda even in DIALOGUE/SCROLL.
    assert (
        editor.postedit("Saya menunggu Anda.", bucket="SCROLL", speaker="King")
        == "Saya menunggu Anda."
    )
    assert (
        editor.postedit("Saya menunggu Anda.", bucket="DIALOGUE", speaker_style="netral")
        == "Saya menunggu Anda."
    )


def test_cluster3_stutter_pronoun_sync_in_santai() -> None:
    editor = PostEditor()

    # Sentence-start and mid-sentence stutter sync across DIALOGUE, CHOICE, SCROLL.
    for bucket in ("DIALOGUE", "CHOICE", "SCROLL"):
        assert (
            editor.postedit(
                "S-saya tidak tahu.",
                bucket=bucket,
                speaker="Hero",  # type: ignore[arg-type]
            )
            == "A-aku tidak tahu."
        )
        assert (
            editor.postedit(
                "A-anda yakin?",
                bucket=bucket,
                speaker="Hero",  # type: ignore[arg-type]
            )
            == "K-kamu yakin?"
        )

    assert editor.postedit("s-saya siap.", bucket="DIALOGUE", speaker="Hero") == "A-aku siap."
    assert (
        editor.postedit("a-anda di sini?", bucket="DIALOGUE", speaker="Hero") == "K-kamu di sini?"
    )
    assert editor.postedit("Tapi S-saya tidak tahu.", bucket="DIALOGUE", speaker="Hero") == (
        "Tapi a-aku tidak tahu."
    )
    assert editor.postedit("Apakah A-anda yakin?", bucket="DIALOGUE", speaker="Hero") == (
        "Apakah k-kamu yakin?"
    )
    assert editor.postedit("Alden: s-saya takut...", bucket="DIALOGUE", speaker="Alden") == (
        "Alden: A-aku takut..."
    )
    assert editor.postedit("Tunggu...s-saya datang!", bucket="DIALOGUE", speaker="Hero") == (
        "Tunggu... A-aku datang!"
    )
    assert editor.postedit("—s-saya mengerti.", bucket="DIALOGUE", speaker="Hero") == (
        "—A-aku mengerti."
    )

    # ALL-CAPS shout preserves uppercase stutter.
    assert (
        editor.postedit(
            "HEY! A-ANDA!", bucket="DIALOGUE", speaker="Hero", source_text="HEY! Y-YOU!"
        )
        == "HEI! K-KAMU!"
    )
    assert (
        editor.postedit("S-SAYA!", bucket="DIALOGUE", speaker="Hero", source_text="I-I!")
        == "A-AKU!"
    )

    # Non-dialogue buckets and formal/netral registers stay untouched.
    assert editor.postedit("S-saya dan A-anda.", bucket="UI_MENU") == "S-saya dan A-anda."
    assert editor.postedit("S-saya dan A-anda.", bucket="BATTLE_LOG") == "S-saya dan A-anda."
    assert (
        editor.postedit("S-saya dan A-anda.", bucket="DIALOGUE", speaker="King")
        == "S-saya dan A-anda."
    )
    assert (
        editor.postedit("S-saya dan A-anda.", bucket="DIALOGUE", speaker_style="netral")
        == "S-saya dan A-anda."
    )

    # Regular non-pronoun stutter stays intact.
    assert editor.postedit("T-tunggu sebentar!", bucket="DIALOGUE") == "T-tunggu sebentar!"


def test_cluster3_sentence_start_capitalization_colon_ellipsis_openers() -> None:
    editor = PostEditor()

    # Colon speaker prefix capitalizes aku/kamu/Saya/Anda (including across escape token).
    assert editor.postedit("Alden: aku siap.", bucket="DIALOGUE") == "Alden: Aku siap."
    assert editor.postedit("Alden: kamu benar.", bucket="DIALOGUE") == "Alden: Kamu benar."
    assert (
        editor.postedit("Alden: saya siap.", bucket="DIALOGUE", speaker="Alden")
        == "Alden: Aku siap."
    )
    assert editor.postedit(r"Alden:\C[1]aku siap.", bucket="DIALOGUE") == r"Alden:\C[1]Aku siap."

    # ASCII emoticon ":)" must NOT trigger false sentence-start capitalization.
    assert editor.postedit("Aman :) aku senang.", bucket="DIALOGUE") == "Aman :) aku senang."

    # Optional spacing after sentence-end punctuation + dialogue openers.
    assert editor.postedit("Tunggu...aku di sini.", bucket="DIALOGUE") == "Tunggu... Aku di sini."
    assert editor.postedit('Tunggu..."aku di sini."', bucket="DIALOGUE") == (
        'Tunggu..."Aku di sini."'
    )
    assert editor.postedit("Apa?!—kamu yakin?", bucket="DIALOGUE") == "Apa?!—Kamu yakin?"
    assert editor.postedit("Apa?! — aku yakin.", bucket="DIALOGUE") == "Apa?! — Aku yakin."
    assert editor.postedit("Selesai!«aku pulang»", bucket="DIALOGUE") == "Selesai!«Aku pulang»"

    # Leading dialogue openers: em-dash, en-dash, hyphen, tilde, note, guillemet.
    assert editor.postedit("—aku mengerti.", bucket="DIALOGUE") == "—Aku mengerti."
    assert editor.postedit("–kamu datang juga.", bucket="DIALOGUE") == "–Kamu datang juga."
    assert editor.postedit("- aku di sini.", bucket="DIALOGUE") == "- Aku di sini."
    assert editor.postedit("~aku suka ini.", bucket="DIALOGUE") == "~Aku suka ini."
    assert editor.postedit("♪ aku bernyanyi.", bucket="DIALOGUE") == "♪ Aku bernyanyi."
    assert editor.postedit("«kamu siap?»", bucket="DIALOGUE") == "«Kamu siap?»"

    # Mid-sentence comma + dash does NOT capitalize.
    assert editor.postedit("Halo, —aku tahu.", bucket="DIALOGUE") == "Halo, —aku tahu."


def test_cluster3_source_aware_tag_question_right_kanan() -> None:
    editor = PostEditor()

    assert (
        editor.postedit(
            "Kamu yakin, kanan?",
            bucket="DIALOGUE",
            speaker="Lyra",
            source_text="You are sure, right?",
        )
        == "Kamu yakin, kan?"
    )
    assert (
        editor.postedit(
            "Dia temanmu, kanan?",
            bucket="CHOICE",
            speaker="Lyra",
            source_text="He is your friend, right?",
        )
        == "Dia temanmu, kan?"
    )
    assert (
        editor.postedit(
            "Anda siap, kanan?",
            bucket="DIALOGUE",
            speaker_style="netral",
            source_text="You are ready, right?",
        )
        == "Anda siap, kan?"
    )
    assert (
        editor.postedit(
            "Anda setuju, kanan?",
            bucket="DIALOGUE",
            speaker="King",
            source_text="You agree, right?",
        )
        == "Anda setuju, bukan?"
    )
    assert (
        editor.postedit(
            "Kamu tahu , kanan ?",
            bucket="DIALOGUE",
            speaker="Lyra",
            source_text="You know, right?",
        )
        == "Kamu tahu, kan?"
    )
    assert (
        editor.postedit(
            "KAMU YAKIN, KANAN?",
            bucket="DIALOGUE",
            speaker="Lyra",
            source_text="YOU ARE SURE, RIGHT?",
        )
        == "KAMU YAKIN, KAN?"
    )
    assert (
        editor.postedit(
            r"\n<Lyra>Aman, kanan?\^",
            bucket="DIALOGUE",
            speaker="Lyra",
            source_text=r"\n<Lyra>Safe, right?\^",
        )
        == r"\n<Lyra>Aman, kan?\^"
    )

    # Guard: directional "left, right?" must stay untouched.
    assert (
        editor.postedit(
            "Belok kiri, kanan?",
            bucket="DIALOGUE",
            source_text="Turn left, right?",
        )
        == "Belok kiri, kanan?"
    )
    assert (
        editor.postedit(
            "Kiri, kanan?",
            bucket="DIALOGUE",
            source_text="Left, right?",
        )
        == "Kiri, kanan?"
    )

    # Guard: UI_MENU / BATTLE_LOG and missing source_text must stay untouched.
    assert (
        editor.postedit(
            "Pilih arah, kanan?",
            bucket="UI_MENU",
            source_text="Pick direction, right?",
        )
        == "Pilih arah, kanan?"
    )
    assert editor.postedit("Kamu yakin, kanan?", bucket="DIALOGUE") == "Kamu yakin, kanan?"


def test_cluster4_leetspeak_p3nis_and_v4gina_postedit_and_qa() -> None:
    editor = PostEditor()

    # Synthetic clinical anatomy text for p3nis and v4gina leetspeak stems.
    assert editor.postedit("Pemeriksaan anatomi p3nis tercatat normal.", bucket="DIALOGUE") == (
        "Pemeriksaan anatomi penis tercatat normal."
    )
    assert editor.postedit(
        "Kondisi p3nisnya, p3nis-nya, p3nisku, dan p3nismu.", bucket="DIALOGUE"
    ) == ("Kondisi penisnya, penisnya, penisku, dan penismu.")
    assert editor.postedit("P3nis dan P3NISNYA serta p3nis-Nya.", bucket="DIALOGUE") == (
        "Penis dan PENISNYA serta penisnya."
    )
    assert editor.postedit("Pemeriksaan v4gina dan v4ginanya tetap normal.", bucket="DIALOGUE") == (
        "Pemeriksaan vagina dan vaginanya tetap normal."
    )

    # Technical identifiers must stay untouched.
    tech = r"Protokol p3 dan p3.1 bersama v4.0 di Map003 bernilai \V[3]."
    assert editor.postedit(tech, bucket="DIALOGUE") == tech

    # QA catches p3nis/v4gina leetspeak variants as qa_forbidden_word.
    for bad in (
        "Catatan klinis p3nis tercatat.",
        "Catatan klinis p3nisnya tercatat.",
        "Catatan klinis p3nisku tercatat.",
        "Catatan klinis p3nismu tercatat.",
        "Catatan klinis v4gina tercatat.",
        "Catatan klinis v4ginanya tercatat.",
        "Catatan klinis v4ginaku tercatat.",
        "Catatan klinis v4ginamu tercatat.",
        "Catatan klinis v4ginal tercatat.",
    ):
        u = _make_unit("qa_leet", "Clinical anatomy report logged clearly.")
        flags = {i.code for i in check_unit_qa(u, bad, force_no_lingua=True)}
        assert "qa_forbidden_word" in flags, bad

    # QA catches hyphenated -Nya / -nya / -ku / -mu as qa_forbidden_format.
    for bad_fmt in (
        "Lihat tangan-Nya di peta.",
        "Buka pelukan-Nya sekarang.",
        "Tingkatkan skill-Nya dulu.",
        "Tingkatkan skill-nya dulu.",
    ):
        u = _make_unit("qa_nya_fmt", "Check the map details carefully right now.")
        flags = {i.code for i in check_unit_qa(u, bad_fmt, force_no_lingua=True)}
        assert "qa_forbidden_format" in flags, bad_fmt


def test_cluster4_short_phrases_dictionary_entries() -> None:
    phrases = ShortPhraseDict()

    assert phrases.lookup("Not enough SP!", "BATTLE_LOG") == "Tidak cukup SP!"
    assert phrases.lookup("Not enough SP!", "DIALOGUE") == "Tidak cukup SP!"
    assert phrases.lookup("Not enough MP!", "BATTLE_LOG") == "Tidak cukup MP!"
    assert phrases.lookup("Not enough MP!", "DIALOGUE") == "Tidak cukup MP!"
    assert phrases.lookup("Not enough TP!", "BATTLE_LOG") == "Tidak cukup TP!"
    assert phrases.lookup("Not enough TP!", "DIALOGUE") == "Tidak cukup TP!"
    assert phrases.lookup("Not enough HP!", "BATTLE_LOG") == "Tidak cukup HP!"
    assert phrases.lookup("Not enough HP!", "DIALOGUE") == "Tidak cukup HP!"

    assert phrases.lookup("Pick Lock", "CHOICE") == "Bobol Kunci"
    assert phrases.lookup("Pick Lock", "UI_MENU") == "Bobol Kunci"
    assert phrases.lookup("Pick Lock", "DIALOGUE") == "Bobol Kunci"
    assert phrases.lookup("Lockpicking", "UI_MENU") == "Membobol Kunci"
    assert phrases.lookup("Lockpicking", "DIALOGUE") == "Membobol Kunci"

    assert phrases.lookup("Lose", "CHOICE") == "Kalah"
    assert phrases.lookup("Lose", "BATTLE_LOG") == "Kalah"
    assert phrases.lookup("Lose", "DIALOGUE") is None

    assert phrases.lookup("Tail them", "CHOICE") == "Buntuti mereka"
    assert phrases.lookup("Tail them", "DIALOGUE") == "Buntuti mereka"

    assert phrases.lookup("Lemme go", "DIALOGUE") == "Lepaskan aku"
    assert phrases.lookup("Lemme go!", "DIALOGUE") == "Lepaskan aku!"
    assert phrases.lookup("lemme go!", "DIALOGUE") == "Lepaskan aku!"

    # Verify FreeGoogleTranslator resolves these with zero HTTP calls.
    calls = 0

    def fail_if_called(_req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(500)

    items = [
        TranslationItem(unit_id="p1", source_text="Not enough SP!", bucket="BATTLE_LOG"),
        TranslationItem(unit_id="p2", source_text="Pick Lock", bucket="CHOICE"),
        TranslationItem(unit_id="p3", source_text="Lockpicking", bucket="UI_MENU"),
        TranslationItem(unit_id="p4", source_text="Lose", bucket="CHOICE"),
        TranslationItem(unit_id="p5", source_text="Tail them", bucket="CHOICE"),
        TranslationItem(unit_id="p6", source_text="Lemme go!", bucket="DIALOGUE"),
        TranslationItem(unit_id="p7", source_text="lemme go!", bucket="DIALOGUE"),
        TranslationItem(unit_id="p8", source_text="LEMME GO!", bucket="DIALOGUE"),
    ]

    async def run() -> BatchTranslationResult:
        clock, sleep_fn = _instant_clock_and_sleep()
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(fail_if_called),
            sleep_fn=sleep_fn,  # type: ignore[arg-type]
            clock=clock,  # type: ignore[arg-type]
        ) as tr:
            return await tr.translate_batch(items)

    res = asyncio.run(run())
    assert calls == 0
    assert [r.translated_text for r in res.results] == [
        "Tidak cukup SP!",
        "Bobol Kunci",
        "Membobol Kunci",
        "Kalah",
        "Buntuti mereka",
        "Lepaskan aku!",
        "Lepaskan aku!",
        "LEPASKAN AKU!",
    ]


def test_cluster4_calques_sp_khawatir_lemme_go_and_terentang() -> None:
    editor = PostEditor()

    # Stat "Xnya / X-nya tidak cukup" -> "Tidak cukup X".
    for stat in ("SP", "MP", "TP", "HP"):
        assert editor.postedit(f"{stat}nya tidak cukup!", bucket="BATTLE_LOG") == (
            f"Tidak cukup {stat}!"
        )
        assert editor.postedit(f"{stat}-nya tidak cukup!", bucket="DIALOGUE") == (
            f"Tidak cukup {stat}!"
        )
    assert editor.postedit("Maaf, SP-nya tidak cukup.", bucket="DIALOGUE") == (
        "Maaf, tidak cukup SP."
    )
    assert editor.postedit("SPNYA TIDAK CUKUP!", bucket="BATTLE_LOG") == "TIDAK CUKUP SP!"

    # "khawatir tentang dia/kamu/aku" + register integration.
    assert editor.postedit("Aku khawatir tentang dia.", bucket="DIALOGUE") == (
        "Aku khawatir tentangnya."
    )
    assert editor.postedit("Dia khawatir tentang kamu.", bucket="DIALOGUE") == (
        "Dia khawatir tentangmu."
    )
    assert editor.postedit("Dia khawatir tentang aku.", bucket="DIALOGUE") == (
        "Dia khawatir tentangku."
    )
    assert editor.postedit("Aku khawatir tentang Anda.", bucket="DIALOGUE", speaker="Hero") == (
        "Aku khawatir tentangmu."
    )
    assert editor.postedit("Dia khawatir tentang saya.", bucket="DIALOGUE", speaker="Hero") == (
        "Dia khawatir tentangku."
    )
    assert (
        editor.postedit("Saya khawatir tentang Anda.", bucket="DIALOGUE", speaker="King")
        == "Saya khawatir tentang Anda."
    )
    assert (
        editor.postedit("Saya khawatir tentang dia.", bucket="DIALOGUE", speaker="King")
        == "Saya khawatir tentangnya."
    )

    # "lemme go" calque with initial case preservation.
    assert editor.postedit("Hei, lemme go sekarang!", bucket="DIALOGUE") == (
        "Hei, lepaskan aku sekarang!"
    )
    assert editor.postedit("Lemme go sekarang!", bucket="DIALOGUE") == ("Lepaskan aku sekarang!")
    assert editor.postedit("LEMME GO!", bucket="DIALOGUE") == "LEPASKAN AKU!"

    # Targeted terentang collocations -> meregang, while neutral phrases stay untouched.
    assert editor.postedit("Kain yang terentang itu kuat.", bucket="DIALOGUE") == (
        "Kain yang meregang itu kuat."
    )
    assert editor.postedit("Ototnya terasa terentang setelah lari.", bucket="DIALOGUE") == (
        "Ototnya terasa meregang setelah lari."
    )
    assert editor.postedit("Pita elastis itu terentang lebar.", bucket="DIALOGUE") == (
        "Pita elastis itu meregang lebar."
    )
    assert editor.postedit("Terentang lebar di depan mata.", bucket="DIALOGUE") == (
        "Meregang lebar di depan mata."
    )
    assert editor.postedit("Bahan karet mulai terentang.", bucket="DIALOGUE") == (
        "Bahan karet mulai meregang."
    )
    assert editor.postedit("Kabel itu terentang sampai ke ujung.", bucket="DIALOGUE") == (
        "Kabel itu meregang sampai ke ujung."
    )
    assert editor.postedit("Jembatan terentang di atas sungai.", bucket="DIALOGUE") == (
        "Jembatan terentang di atas sungai."
    )
    assert editor.postedit("Tangannya terentang menyambut kami.", bucket="DIALOGUE") == (
        "Tangannya terentang menyambut kami."
    )


@pytest.mark.parametrize(
    "word",
    sorted(DEFAULT_DEITY_NYA_WHITELIST),
)
def test_cluster4_deity_nya_whitelist_preserved(word: str) -> None:
    editor = PostEditor()
    sample = f"Kita memohon {word}-Nya hari ini."
    assert editor.postedit(sample, bucket="DIALOGUE") == sample
    cap_sample = f"{word.capitalize()}-Nya selalu ada."
    assert editor.postedit(cap_sample, bucket="DIALOGUE") == cap_sample


def test_cluster4_misused_deity_nya_and_double_nya_collapse(tmp_path: Path) -> None:
    editor = PostEditor()

    # Non-deity misused -Nya collapses to normal -nya.
    assert editor.postedit("Dia berada dalam pelukan-Nya.", bucket="DIALOGUE") == (
        "Dia berada dalam pelukannya."
    )
    assert editor.postedit("Lihat tangan-Nya dan Tangan-Nya.", bucket="DIALOGUE") == (
        "Lihat tangannya dan Tangannya."
    )

    # Custom YAML deity_nya_whitelist overrides defaults cleanly.
    custom_rules = tmp_path / "custom_deity.yaml"
    custom_rules.write_text(
        (
            "default_register: santai\n"
            "formal_speakers: []\n"
            "formal_face_names: []\n"
            "deity_nya_whitelist:\n"
            "  - sabda\n"
            "registers:\n"
            "  santai: []\n"
            "  netral: []\n"
            "  formal: []\n"
            "calques:\n"
            "  global: []\n"
            "  by_bucket: {}\n"
            "interjections_and_honorifics: []\n"
        ),
        encoding="utf-8",
    )
    custom_editor = PostEditor(rules_path=custom_rules)
    assert custom_editor.postedit("Dengar sabda-Nya dan tangan-Nya.", bucket="DIALOGUE") == (
        "Dengar sabda-Nya dan tangannya."
    )

    # Accidental double -nyanya collapses to single -nya.
    assert editor.postedit("Dalam pelukannyanya yang hangat.", bucket="DIALOGUE") == (
        "Dalam pelukannya yang hangat."
    )
    assert editor.postedit("Tangannyanya dan sebenarnyanya.", bucket="DIALOGUE") == (
        "Tangannya dan sebenarnya."
    )
    assert editor.postedit("PELUKANNYANYA!", bucket="DIALOGUE") == "PELUKANNYA!"
    assert editor.postedit("Dalam pelukannya-Nya.", bucket="DIALOGUE") == ("Dalam pelukannya.")

    # Valid Indonesian words ending in -nya + -nya MUST stay intact!
    for valid_word in (
        "tanyanya",
        "Tanyanya",
        "ditanyanya",
        "menanyanya",
        "punyanya",
        "empunyanya",
        "hanyanya",
        "nyonyanya",
    ):
        assert editor.postedit(f"Kata {valid_word} jelas.", bucket="DIALOGUE") == (
            f"Kata {valid_word} jelas."
        )

    # Triple nya on tanya still collapses safely to tanyanya.
    assert editor.postedit("Begitu tanyanyanya tadi.", bucket="DIALOGUE") == (
        "Begitu tanyanya tadi."
    )


def test_postedit_capitalizes_after_icon_escape_at_sentence_start_only() -> None:
    r"""Icon tags (\i[n], \ii[n], ...) must not suppress sentence-start capitalization."""
    editor = PostEditor()

    assert editor.postedit(r"\i[84]aku punya waktu", bucket="DIALOGUE") == (
        r"\i[84]Aku punya waktu"
    )
    assert editor.postedit(r"\i[84]Saya punya waktu", bucket="DIALOGUE", speaker="Hero") == (
        r"\i[84]Aku punya waktu"
    )
    assert (
        editor.postedit(r"\c[1]\i[84]Saya punya waktu", bucket="DIALOGUE", speaker="Hero")
        == r"\c[1]\i[84]Aku punya waktu"
    )
    assert editor.postedit(r'\i[84]"aku punya waktu."', bucket="DIALOGUE") == (
        r'\i[84]"Aku punya waktu."'
    )
    for icon_tag in (r"\ii[5]", r"\iw[6]", r"\ia[7]", r"\is[8]", r"\it[9]"):
        assert editor.postedit(f"{icon_tag}aku siap.", bucket="DIALOGUE") == f"{icon_tag}Aku siap."

    # Mid-sentence icon tags and non-icon printing escapes (\v, \n) must stay untouched.
    assert editor.postedit(r"Beri \i[84]aku waktu.", bucket="DIALOGUE") == (
        r"Beri \i[84]aku waktu."
    )
    assert editor.postedit(r"Ambil \i[84]pedang itu.", bucket="DIALOGUE") == (
        r"Ambil \i[84]pedang itu."
    )
    assert editor.postedit(r"\v[1] aku punya waktu", bucket="DIALOGUE") == (
        r"\v[1] aku punya waktu"
    )
    assert editor.postedit(r"\n[1] aku tahu", bucket="DIALOGUE") == r"\n[1] aku tahu"


def test_postedit_capitalizes_unit_start_matching_uppercase_source() -> None:
    """Capitalize lowercase MT starts when source body starts uppercase, with guards."""
    editor = PostEditor()

    assert (
        editor.postedit("perbaiki perisai", bucket="CHOICE", source_text="Repair Shield")
        == "Perbaiki perisai"
    )
    assert (
        editor.postedit("Guard C: huh!", bucket="DIALOGUE", source_text="Guard C: Huh!")
        == "Guard C: Huh!"
    )
    # Also works when normalize_for_translation already stripped the speaker prefix from text.
    assert editor.postedit("huh!", bucket="DIALOGUE", source_text="Guard C: Huh!") == "Huh!"
    assert editor.postedit("elena!", bucket="DIALOGUE", source_text="Elena!") == "Elena!"
    assert editor.postedit("ehem.", bucket="DIALOGUE", source_text="Ahem.") == "Ehem."
    assert (
        editor.postedit(r'\i[84]"tunggu!"', bucket="DIALOGUE", source_text=r'\i[84]"Wait!"')
        == r'\i[84]"Tunggu!"'
    )
    assert (
        editor.postedit(
            r"\c[1]Guard C:\c[0] huh!",
            bucket="DIALOGUE",
            source_text=r"\c[1]Guard C:\c[0] Huh!",
        )
        == r"\c[1]Guard C:\c[0] Huh!"
    )

    # Lowercase sources, quantity prefixes, URLs, and printing escapes must stay lowercase.
    assert (
        editor.postedit(
            "...dan kemudian kita pergi.",
            bucket="DIALOGUE",
            source_text="...and then we left.",
        )
        == "... dan kemudian kita pergi."
    )
    assert editor.postedit("x3 ramuan", bucket="CHOICE", source_text="x3 Potion") == "x3 ramuan"
    assert editor.postedit("x3 ramuan", bucket="CHOICE", source_text="X3 Potion") == "x3 ramuan"
    assert (
        editor.postedit(
            "https://example.com/path",
            bucket="DIALOGUE",
            source_text="https://example.com/path",
        )
        == "https://example.com/path"
    )
    assert (
        editor.postedit(r"\n[1] tahu", bucket="DIALOGUE", source_text=r"\n[1] knows")
        == r"\n[1] tahu"
    )
    assert (
        editor.postedit(
            r"\n<Logan>Guard C: ...dan kemudian.",
            bucket="DIALOGUE",
            source_text=r"\n<Logan>Guard C: ...and then.",
        )
        == r"\n<Logan>Guard C: ... dan kemudian."
    )
    assert (
        editor.postedit(
            r"\n<Logan>Guard C: huh!",
            bucket="DIALOGUE",
            source_text=r"\n<Logan>Guard C: Huh!",
        )
        == r"\n<Logan>Guard C: Huh!"
    )


def test_postedit_replaces_lockpicking_calque_preserving_case() -> None:
    """Generic RPG calque 'keterampilan mengunci' maps to 'keterampilan membobol kunci'."""
    editor = PostEditor()

    assert (
        editor.postedit(
            "Keterampilan mengunci meningkat ke level 3!",
            bucket="DIALOGUE",
            source_text="Lockpicking skill increased to level 3!",
        )
        == "Keterampilan membobol kunci meningkat ke level 3!"
    )
    assert (
        editor.postedit(
            "Tingkatkan keterampilan mengunci dulu.",
            bucket="DIALOGUE",
            source_text="Improve lockpicking skill first.",
        )
        == "Tingkatkan keterampilan membobol kunci dulu."
    )
    assert (
        editor.postedit(
            "KETERAMPILAN MENGUNCI!",
            bucket="DIALOGUE",
            source_text="LOCKPICKING SKILL!",
        )
        == "KETERAMPILAN MEMBOBOL KUNCI!"
    )


def test_postedit_source_aware_trailing_ellipsis_normalization() -> None:
    """Collapse 4+ trailing dots to ... only when source_text ends with exact 3 dots."""
    editor = PostEditor()

    # Exact 3-dot sources collapse over-dotted MT endings across quotes and escapes.
    assert editor.postedit("Tunggu......", source_text="Wait...") == "Tunggu..."
    assert editor.postedit("Tunggu....", source_text="Wait...") == "Tunggu..."
    assert editor.postedit('"Tunggu......"', source_text='"Wait..."') == '"Tunggu..."'
    assert editor.postedit("(Tunggu......)", source_text="(Wait...)") == "(Tunggu...)"
    assert editor.postedit("[Tunggu......]", source_text="[Wait...]") == "[Tunggu...]"
    assert editor.postedit(r"Tunggu......\^", source_text=r"Wait...\^  ") == r"Tunggu...\^"
    assert (
        editor.postedit(r"\c[1]Tunggu......\c[0]", source_text=r"\c[1]Wait...\c[0] ")
        == r"\c[1]Tunggu...\c[0]"
    )
    assert (
        editor.postedit("Tunggu...... Aku datang......", source_text="Wait... I'm coming...")
        == "Tunggu... Aku datang..."
    )

    # None, 1-dot, 4+-dot, or printing-escape-ending sources leave 4+ dots untouched.
    assert editor.postedit("Tunggu......", source_text=None) == "Tunggu......"
    assert editor.postedit("Tunggu......", source_text="Wait....") == "Tunggu......"
    assert editor.postedit("Tunggu......", source_text="Wait......") == "Tunggu......"
    assert editor.postedit("Tunggu......", source_text="Wait.") == "Tunggu......"
    assert editor.postedit("Tunggu....", source_text="Wait.") == "Tunggu...."
    assert editor.postedit("Tunggu......", source_text="Wait…") == "Tunggu......"
    assert editor.postedit("Tunggu......", source_text=r"Wait...\N[1]") == "Tunggu......"
    assert editor.postedit("......Aku datang.", source_text="Wait...") == "...... Aku datang."
    assert editor.postedit("...... Aku datang.", source_text="Wait...") == "...... Aku datang."


def test_postedit_clitic_hyphen_normalization_with_guards() -> None:
    """Attach -ku/-mu/-nya clitics while sparing reduplication, prefixes, deity, and acronyms."""
    editor = PostEditor()

    assert editor.postedit("Lihat pertunjukan-ku!", bucket="DIALOGUE") == "Lihat pertunjukanku!"
    assert editor.postedit("Mana partner-mu?", bucket="DIALOGUE") == "Mana partnermu?"
    assert editor.postedit("Bukan kamu-nya.", bucket="DIALOGUE") == "Bukan kamunya."
    assert editor.postedit("Pertunjukan-ku siap.", bucket="DIALOGUE") == "Pertunjukanku siap."
    assert editor.postedit("PARTNER-MU!", bucket="DIALOGUE") == "PARTNERMU!"
    assert editor.postedit("Teman-teman-ku datang.", bucket="DIALOGUE") == "Teman-temanku datang."

    # Reduplication, stutters, se-prefixes, and exclusive deity -Nya stay intact.
    for intact in (
        "Hati-hati di jalan.",
        "Berjalan pelan-pelan saja.",
        "Jangan ku-ku di sini.",
        "Itu k-ku sendiri.",
        "Terkenal se-Indonesia.",
        "Semua atas firman-Nya.",
        "Semua atas kehendak-Nya, Tuhan.",
    ):
        assert editor.postedit(intact, bucket="DIALOGUE") == intact

    # User policy keeps HP clitics spaced (HP-ku/HP-mu/HP-nya -> HP ku/HP mu/HP nya).
    assert editor.postedit("Cek HP-ku, HP-mu, dan HP-nya!", bucket="DIALOGUE") == (
        "Cek HP ku, HP mu, dan HP nya!"
    )
    assert editor.postedit("Tunjukkan KTP-mu sekarang.", bucket="DIALOGUE") == (
        "Tunjukkan KTPmu sekarang."
    )
    assert editor.postedit("Bawa SIM-ku dan ATM-nya.", bucket="DIALOGUE") == (
        "Bawa SIMku dan ATMnya."
    )
    assert editor.postedit("HP-nya tidak cukup!", bucket="BATTLE_LOG") == "Tidak cukup HP!"
    assert editor.postedit("Lihat pertunjukan-Nya.", bucket="DIALOGUE") == "Lihat pertunjukannya."

    # Title-case common nouns and ALL-CAPS acronyms attach -ku/-mu/-Nya uniformly.
    assert editor.postedit("Tanya Mentor-ku dan Puzzle-ku dulu.", bucket="DIALOGUE") == (
        "Tanya Mentorku dan Puzzleku dulu."
    )
    assert editor.postedit("Ikuti saran Mentor-mu sekarang.", bucket="DIALOGUE") == (
        "Ikuti saran Mentormu sekarang."
    )
    assert editor.postedit("Cek KTP-Nya dan HP-Nya dulu.", bucket="DIALOGUE") == (
        "Cek KTPnya dan HP nya dulu."
    )


def test_postedit_lowercase_aku_capitalized_across_color_wait_and_opening_quotes() -> None:
    """Sentence-start aku is capitalized after \\C[n], \\., and opening quotes."""
    editor = PostEditor()

    assert editor.postedit(r'"\C[1]aku siap.\C[0]"', bucket="DIALOGUE") == r'"\C[1]Aku siap.\C[0]"'
    assert editor.postedit(r'"\.aku siap."', bucket="DIALOGUE") == r'"\.Aku siap."'
    assert editor.postedit(r'Dia berkata. "\C[1]aku siap.\C[0]"', bucket="DIALOGUE") == (
        r'Dia berkata. "\C[1]Aku siap.\C[0]"'
    )
    assert editor.postedit(r'Dia berkata: "\C[1]aku siap.\C[0]"', bucket="DIALOGUE") == (
        r'Dia berkata: "\C[1]Aku siap.\C[0]"'
    )
    assert editor.postedit(r'Alden: "\C[1]aku siap.\C[0]"', bucket="DIALOGUE") == (
        r'Alden: "\C[1]Aku siap.\C[0]"'
    )
    assert editor.postedit(r"Halo.\. aku siap.", bucket="DIALOGUE") == r"Halo.\. Aku siap."
    # Mid-sentence quote after comma must remain lowercase.
    assert editor.postedit(r'Dia bilang, "\C[1]aku siap.\C[0]"', bucket="DIALOGUE") == (
        r'Dia bilang, "\C[1]aku siap.\C[0]"'
    )


def test_short_phrases_exit_casing_and_choice_hard_vs_dialogue() -> None:
    """Exit preserves source casing in CHOICE/UI_MENU; Hard->Sulit stays scoped to menus."""
    phrases = ShortPhraseDict()
    assert phrases.lookup("Exit", "CHOICE") == "Keluar"
    assert phrases.lookup("Exit", "UI_MENU") == "Keluar"
    assert phrases.lookup("Hard", "CHOICE") == "Sulit"
    assert phrases.lookup("Hard", "UI_MENU") == "Sulit"
    assert phrases.lookup("Hard", "DIALOGUE") is None

    calls = 0

    def fail_if_called(_req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(500)

    items = [
        TranslationItem(unit_id="c1", source_text="Exit", bucket="CHOICE"),
        TranslationItem(unit_id="c2", source_text="EXIT", bucket="CHOICE"),
        TranslationItem(unit_id="c3", source_text="Hard", bucket="CHOICE"),
        TranslationItem(unit_id="u1", source_text="Exit", bucket="UI_MENU"),
    ]

    async def run() -> BatchTranslationResult:
        clock, sleep_fn = _instant_clock_and_sleep()
        async with FreeGoogleTranslator(
            transport=httpx.MockTransport(fail_if_called),
            sleep_fn=sleep_fn,  # type: ignore[arg-type]
            clock=clock,  # type: ignore[arg-type]
        ) as tr:
            return await tr.translate_batch(items)

    res = asyncio.run(run())
    assert calls == 0
    assert [r.translated_text for r in res.results] == ["Keluar", "KELUAR", "Sulit", "Keluar"]


def test_postedit_v032_sp_prefix_interrobang_negation_and_double_clitics() -> None:
    """Verify sp_prefix single space, interrobang, dup negation, and 2-pass double clitics."""
    editor = PostEditor()

    # 1. sp_prefix spacing normalization without breaking non-speaker leading indent.
    assert editor.postedit("Rollins:  Halo semua!", bucket="DIALOGUE") == "Rollins: Halo semua!"
    assert editor.postedit("Rollins:   Halo semua!", bucket="DIALOGUE") == "Rollins: Halo semua!"
    assert editor.postedit("  Baris indentasi tetap.", bucket="DIALOGUE") == (
        "  Baris indentasi tetap."
    )

    # 2. Interrobang normalization.
    assert editor.postedit("Kenapa‽", bucket="DIALOGUE") == "Kenapa?!"
    assert editor.postedit("Apa ‽", bucket="DIALOGUE") == "Apa?!"

    # 3. Cross-case and non-idiomatic negation duplication, protecting idioms/punct/stutter.
    assert editor.postedit("Jangan JANGAN pergi!", bucket="DIALOGUE") == "JANGAN pergi!"
    assert editor.postedit("Tidak TIDAK mungkin!", bucket="DIALOGUE") == "TIDAK mungkin!"
    assert editor.postedit("Aku tidak tidak tahu.", bucket="DIALOGUE") == "Aku tidak tahu."
    assert editor.postedit("Dia nggak nggak mau.", bucket="DIALOGUE", speaker="Hero") == (
        "Dia nggak mau."
    )
    assert editor.postedit("Ini bukan bukan salahku.", bucket="DIALOGUE") == "Ini bukan salahku."
    for intact_neg in (
        "Jangan-jangan dia pelakunya.",
        "Jangan jangan dia pelakunya.",
        "Jangan! Jangan!",
        "Aku j-jangan...",
        "Aku j-jangan jangan pergi.",
    ):
        assert editor.postedit(intact_neg, bucket="DIALOGUE") == intact_neg

    # 4. Double clitic 2-pass collapse while sparing ID base words ending in ku/mu/nya.
    assert editor.postedit("Cek HP-nya-nya dan tas-ku-ku!", bucket="DIALOGUE") == (
        "Cek HP nya dan tasku!"
    )
    assert editor.postedit("Beraninya-nya dia bilang begitu!", bucket="DIALOGUE") == (
        "Beraninya dia bilang begitu!"
    )
    assert editor.postedit("Itu milikmu-mu dan diriku-ku.", bucket="DIALOGUE") == (
        "Itu milikmu dan diriku."
    )
    assert editor.postedit("Bawa buku-ku, tamu-mu, dan ilmu-mu.", bucket="DIALOGUE") == (
        "Bawa bukuku, tamumu, dan ilmumu."
    )
    for intact_guard in (
        "Jangan ku-ku di sini.",
        "Tidak apa-apa kok.",
        "Hati-hati di jalan.",
        "Aku bener-bener siap.",
        "T-tunggu sebentar!",
    ):
        assert editor.postedit(intact_guard, bucket="DIALOGUE") == intact_guard


def test_postedit_v032_ambiguous_deity_nya_context_gate_and_false_positive_guards() -> None:
    """Ambiguous deity -Nya stems keep -Nya only under unit-level deity context."""
    editor = PostEditor()

    # Without deity context, ambiguous stems collapse to lowercase -nya.
    assert editor.postedit("Sesuai kehendak-Nya sendiri.", bucket="DIALOGUE") == (
        "Sesuai kehendaknya sendiri."
    )
    assert editor.postedit("Ikuti jalan-Nya yang lurus.", bucket="DIALOGUE") == (
        "Ikuti jalannya yang lurus."
    )
    # Non-deity words "doang", "disucikan", "dewasa" must NOT trigger deity context.
    assert editor.postedit("Itu doang kehendak-Nya.", bucket="DIALOGUE") == (
        "Itu doang kehendaknya."
    )
    assert editor.postedit("Tempat ini disucikan atas kuasa-Nya.", bucket="DIALOGUE") == (
        "Tempat ini disucikan atas kuasanya."
    )
    assert editor.postedit("Orang dewasa mengikuti jalan-Nya.", bucket="DIALOGUE") == (
        "Orang dewasa mengikuti jalannya."
    )

    # Unit-level deity context across MV escapes preserves -Nya on ambiguous stems.
    assert editor.postedit(r"Tuhan \C[1]memberkati jalan-Nya\C[0].", bucket="DIALOGUE") == (
        r"Tuhan \C[1]memberkati jalan-Nya\C[0]."
    )
    assert editor.postedit("Semua atas kehendak-Nya, Tuhan.", bucket="DIALOGUE") == (
        "Semua atas kehendak-Nya, Tuhan."
    )
    assert editor.postedit("Mereka berdoa memohon berkat-Nya di gereja.", bucket="DIALOGUE") == (
        "Mereka berdoa memohon berkat-Nya di gereja."
    )


def test_hotfix_d2_postedit_clitics_curved_quotes_and_mid_sentence_pronouns() -> None:
    """Hotfix D2: expanded clitic nouns, curved quote normalization, mid-sentence Aku/Kamu."""
    editor = PostEditor()

    # Expanded possessive clitic nouns without touching vocative "Ibu, aku pulang!".
    assert editor.postedit("Itu lemari pakaian aku.", bucket="DIALOGUE") == "Itu lemari pakaianku."
    assert (
        editor.postedit("Mentor aku sangat sabar.", bucket="DIALOGUE") == "Mentorku sangat sabar."
    )
    assert editor.postedit("Ibu, aku pulang!", bucket="DIALOGUE") == "Ibu, aku pulang!"

    # Curved quotes normalized to straight ASCII quotes in post-edit.
    assert (
        editor.postedit("“Halo,” katanya ‘pelan’.", bucket="DIALOGUE")
        == "\"Halo,\" katanya 'pelan'."
    )

    # Mid-sentence Aku/Kamu lowercased while preserving sentence start, direct quotes, and ALL-CAPS.
    assert (
        editor.postedit("Dia bilang Aku dan Kamu harus pergi.", bucket="DIALOGUE")
        == "Dia bilang aku dan kamu harus pergi."
    )
    assert (
        editor.postedit('Dia tersenyum, "Aku siap."', bucket="DIALOGUE")
        == 'Dia tersenyum, "Aku siap."'
    )
    assert (
        editor.postedit("AKU DAN KAMU!", source_text="ME AND YOU!", bucket="DIALOGUE")
        == "AKU DAN KAMU!"
    )


def test_hotfix_d3_narrator_register_isolation_and_colloquial_bucket_guards() -> None:
    """Hotfix D3/D4: NARRATOR uses default register in DIALOGUE, netral in SCROLL/UI/BATTLE."""
    from lokarpg.core.models import GameStyleProfile, PronounRule

    editor = PostEditor()

    # In DIALOGUE (default bucket), NARRATOR keeps default santai so MV 101 lines without
    # face_name still normalize Saya -> Aku. Non-dialogue narrative buckets stay netral.
    assert editor.resolve_register("NARRATOR") == "santai"
    assert editor.resolve_register("narrator") == "santai"
    assert editor.resolve_register("NARRATOR", bucket="DIALOGUE") == "santai"
    assert editor.resolve_register("NARRATOR", bucket="CHOICE") == "santai"
    assert editor.resolve_register("NARRATOR", bucket="SCROLL") == "netral"
    assert editor.resolve_register("narrator", bucket="UI_MENU") == "netral"
    assert editor.resolve_register("NARRATOR", bucket="BATTLE_LOG") == "netral"
    assert editor.resolve_register("Hero") == "santai"

    # Style profile override for NARRATOR with tier_3_sangat_gaul permits santai in SCROLL.
    tier3_profile = GameStyleProfile(
        genre_and_tone="Modern comedy",
        pronoun_matrix={
            "NARRATOR": PronounRule(
                self_pronoun="aku",
                other_pronoun="kamu",
                tone="santai",
                casualness_tier="tier_3_sangat_gaul",
            )
        },
    )
    assert (
        editor.resolve_register("NARRATOR", bucket="SCROLL", style_profile=tier3_profile)
        == "santai"
    )

    # Explicit tier_1_sopan_santai override for NARRATOR forces netral even in DIALOGUE.
    tier1_profile = GameStyleProfile(
        genre_and_tone="Royal chronicle",
        pronoun_matrix={
            "NARRATOR": PronounRule(
                self_pronoun="saya",
                other_pronoun="Anda",
                tone="sopan",
                casualness_tier="tier_1_sopan_santai",
            )
        },
    )
    assert (
        editor.resolve_register("NARRATOR", bucket="DIALOGUE", style_profile=tier1_profile)
        == "netral"
    )

    # Colloquial "... sekali" -> "... banget" applies in DIALOGUE/CHOICE for santai speakers only.
    assert (
        editor.postedit("Rumah ini kecil sekali.", bucket="DIALOGUE", speaker="Hero")
        == "Rumah ini kecil banget."
    )
    assert (
        editor.postedit("Rumah ini kecil sekali.", bucket="DIALOGUE", speaker="NARRATOR")
        == "Rumah ini kecil sekali."
    )
    assert (
        editor.postedit(
            "Rumah ini kecil sekali.", bucket="DIALOGUE", speaker="Hero", speaker_style="netral"
        )
        == "Rumah ini kecil sekali."
    )
    assert (
        editor.postedit(
            "Rumah ini kecil sekali.", bucket="DIALOGUE", speaker="Hero", speaker_style="formal"
        )
        == "Rumah ini kecil sekali."
    )
    for neutral_bucket in ("SCROLL", "UI_MENU", "BATTLE_LOG"):
        assert (
            editor.postedit(
                "Proses ini lama sekali.",
                bucket=neutral_bucket,  # type: ignore[arg-type]
                speaker="Hero",
            )
            == "Proses ini lama sekali."
        )


def test_hotfix_d4_narrator_dialogue_pronoun_normalization_without_slang() -> None:
    """Hotfix D4: NARRATOR DIALOGUE normalizes Saya->Aku (no pronoun_mix) while keeping no slang."""
    from lokarpg.core.models import TextUnit
    from lokarpg.core.qa import check_unit_qa

    editor = PostEditor(default_register="santai")

    # MV 101 monologue without face_name gets speaker="NARRATOR"; Saya must become Aku.
    edited = editor.postedit(
        "Saya harus kembali sekarang. Saat aku tidak ada, tolong jaga rumah ini.",
        bucket="DIALOGUE",
        speaker="NARRATOR",
    )
    assert edited == "Aku harus kembali sekarang. Saat aku tidak ada, tolong jaga rumah ini."

    unit = TextUnit(
        unit_id="u_d4_pronoun",
        file_name="Map001.json",
        bucket="DIALOGUE",
        source_text="I have to go back now. While I am away, please watch the house.",
        speaker="NARRATOR",
        location="dialogue",
    )
    qa_issues = check_unit_qa(unit, edited, force_no_lingua=True, only_codes={"qa_pronoun_mix"})
    assert qa_issues == []

    # SCROLL stays netral: Saya is preserved and colloquial banget does not trigger.
    scroll_edited = editor.postedit(
        "Saya melihat istana yang besar sekali.",
        bucket="SCROLL",
        speaker="NARRATOR",
    )
    assert scroll_edited == "Saya melihat istana yang besar sekali."

    # DIALOGUE NARRATOR still blocks colloquial "... sekali" -> "... banget".
    narr_dlg = editor.postedit(
        "Saya merasa tempat ini luas sekali.",
        bucket="DIALOGUE",
        speaker="NARRATOR",
    )
    assert narr_dlg == "Aku merasa tempat ini luas sekali."


def test_cross_letter_stutter_normalization_and_compound_protection() -> None:
    """PostEditor aligns mismatched X-Word stutters while protecting compounds and valid hits."""
    editor = PostEditor(default_register="santai")

    assert editor.postedit("A-Senang bertemu denganmu!", bucket="DIALOGUE", speaker="Hero") == (
        "S-Senang bertemu denganmu!"
    )
    assert editor.postedit("I-Aku tidak tahu...", bucket="DIALOGUE", speaker="Hero") == (
        "A-Aku tidak tahu..."
    )
    assert editor.postedit("W-Kita harus pergi!", bucket="DIALOGUE", speaker="Hero") == (
        "K-Kita harus pergi!"
    )
    assert editor.postedit("a-senang rasanya.", bucket="CHOICE", speaker="Hero") == (
        "s-senang rasanya."
    )
    assert editor.postedit("I-AKU!", bucket="SCROLL", speaker="Hero") == "A-AKU!"

    # Matching stutters stay intact.
    assert editor.postedit("T-tunggu sebentar, b-baik kan?", bucket="DIALOGUE", speaker="Hero") == (
        "T-tunggu sebentar, b-baik kan?"
    )

    # Legitimate single-letter hyphenated compounds/terms must NEVER be altered.
    compounds = (
        "Cek e-mail kamu, jangan pakai X-ray atau T-shirt.",
        "Nilainya A-rank, S-rank, B-rank, dan C-rank.",
        "Tekan D-pad lalu buat U-turn sambil dengar K-pop.",
        "Ada jack-o-lantern dan will-o-wisp di sana.",
    )
    for line in compounds:
        assert editor.postedit(line, bucket="DIALOGUE", speaker="Hero") == line


def test_santai_zero_rpd_rules_strict_scope_and_guards() -> None:
    """Conservative santai rules reduce stiff MT without touching netral/formal or non-dialogue."""
    editor = PostEditor(default_register="santai")

    for bucket in ("DIALOGUE", "CHOICE"):
        assert (
            editor.postedit(
                "Dengan aku, pergi kepada aku, untuk aku!", bucket=bucket, speaker="Hero"
            )  # type: ignore[arg-type]
            == "Denganku, pergi kepadaku, untukku!"
        )
        assert (
            editor.postedit(
                "Jangan memberitahu aku atau memberitahu kamu.", bucket=bucket, speaker="Hero"
            )  # type: ignore[arg-type]
            == "Jangan memberitahuku atau memberitahumu."
        )
        assert (
            editor.postedit("Memberitahu aku dan Memberitahu kamu.", bucket=bucket, speaker="Hero")  # type: ignore[arg-type]
            == "Memberitahuku dan Memberitahumu."
        )
        assert (
            editor.postedit("Namun, aku yakin yakni itu benar.", bucket=bucket, speaker="Hero")  # type: ignore[arg-type]
            == "Tapi, aku yakin yaitu itu benar."
        )
        assert (
            editor.postedit("Aku hendak pergi ke kota.", bucket=bucket, speaker="Hero")  # type: ignore[arg-type]
            == "Aku mau pergi ke kota."
        )
        assert (
            editor.postedit("Dia hendak menyerang sekarang.", bucket=bucket, speaker="Hero")  # type: ignore[arg-type]
            == "Dia mau menyerang sekarang."
        )
        assert (
            editor.postedit(
                "Dia bilang bahwa kamu pikir bahwa mereka tahu bahwa ini aman.",
                bucket=bucket,  # type: ignore[arg-type]
                speaker="Hero",
            )
            == "Dia bilang kalau kamu pikir kalau mereka tahu kalau ini aman."
        )
        assert (
            editor.postedit(
                "Aku rasa bahwa dia percaya bahwa kita dengar bahwa itu amat besar.",
                bucket=bucket,  # type: ignore[arg-type]
                speaker="Hero",
            )
            == "Aku rasa kalau dia percaya kalau kita dengar kalau itu sangat besar."
        )

    # Contextual guards: proper names after hendak, non-verb bahwa, bodo amat, coordinated aku.
    assert (
        editor.postedit("Itu hendak Aldric dan hendak pedang.", bucket="DIALOGUE", speaker="Hero")
        == "Itu hendak Aldric dan hendak pedang."
    )
    assert (
        editor.postedit("Fakta bahwa dia pergi itu jelas.", bucket="DIALOGUE", speaker="Hero")
        == "Fakta bahwa dia pergi itu jelas."
    )
    assert (
        editor.postedit("Bodo amat! Bodoh amat lah!", bucket="DIALOGUE", speaker="Hero")
        == "Bodo amat! Bodoh amat lah!"
    )
    assert (
        editor.postedit("Pergi dengan aku dan kamu!", bucket="DIALOGUE", speaker="Hero")
        == "Pergi dengan aku dan kamu!"
    )
    assert (
        editor.postedit("Jangan memberitahu aku dan kamu!", bucket="DIALOGUE", speaker="Hero")
        == "Jangan memberitahu aku dan kamu!"
    )
    # Must NOT blindly replace tidak -> nggak or telah -> sudah.
    assert (
        editor.postedit("Aku tidak tahu apakah dia telah tiba.", bucket="DIALOGUE", speaker="Hero")
        == "Aku tidak tahu apakah dia telah tiba."
    )

    # Strict scope: netral, formal, and SCROLL/UI_MENU/BATTLE_LOG stay completely untouched.
    stiff_sample = (
        "Dengan aku, kepada aku, untuk aku, memberitahu aku, memberitahu kamu, "
        "namun yakni dia hendak pergi karena bilang bahwa itu amat sulit."
    )
    assert (
        editor.postedit(stiff_sample, bucket="DIALOGUE", speaker="Hero", speaker_style="netral")
        == stiff_sample
    )
    assert editor.postedit(stiff_sample, bucket="DIALOGUE", speaker="King") == stiff_sample
    for other_bucket in ("SCROLL", "UI_MENU", "BATTLE_LOG"):
        assert (
            editor.postedit(stiff_sample, bucket=other_bucket, speaker="Hero")  # type: ignore[arg-type]
            == stiff_sample
        )


def test_battle_log_leading_space_lowercase_guard() -> None:
    editor = PostEditor(default_register="santai")
    assert (
        editor.postedit(" Menyerang!", bucket="BATTLE_LOG", source_text=" attacks!")
        == " menyerang!"
    )
    assert (
        editor.postedit(" Menggunakan %1!", bucket="BATTLE_LOG", source_text=" casts %1!")
        == " menggunakan %1!"
    )
    # Leading whitespace is preserved even with tabs or multiple spaces.
    assert (
        editor.postedit("  Melompat!", bucket="BATTLE_LOG", source_text="  jumps!") == "  melompat!"
    )
    # Preserve STAT_ACRONYMS, ALL CAPS, and protected_terms.
    assert (
        editor.postedit(" HP berkurang!", bucket="BATTLE_LOG", source_text=" loses HP!")
        == " HP berkurang!"
    )
    assert editor.postedit(" KO!", bucket="BATTLE_LOG", source_text=" is knocked out!") == " KO!"
    assert (
        editor.postedit(
            " Fireball meleset!",
            bucket="BATTLE_LOG",
            source_text=" fireball misses!",
            protected_terms=("Fireball",),
        )
        == " Fireball meleset!"
    )
    # MZ %1/%2 non-leading-space or capitalized source lines stay untouched.
    assert (
        editor.postedit("%1 keracunan!", bucket="BATTLE_LOG", source_text="%1 is poisoned!")
        == "%1 keracunan!"
    )
    assert (
        editor.postedit("Serangan berhasil!", bucket="BATTLE_LOG", source_text="Attack succeeded!")
        == "Serangan berhasil!"
    )


def test_deterministic_narrator_slang_cleanup_and_cross_token_quotes() -> None:
    from lokarpg.core.models import GameStyleProfile, PronounRule

    editor = PostEditor(default_register="santai")

    # 1. NARRATOR in DIALOGUE cleans up nggak / gak -> tidak preserving case.
    assert (
        editor.postedit("Dia nggak mau pergi.", bucket="DIALOGUE", speaker="NARRATOR")
        == "Dia tidak mau pergi."
    )
    assert (
        editor.postedit("Gak ada siapa-siapa.", bucket="DIALOGUE", speaker="NARRATOR")
        == "Tidak ada siapa-siapa."
    )

    # 2. Cross-token escape quote tracking: text inside quotes stays "nggak", outside becomes
    # "tidak".
    assert (
        editor.postedit(
            'Dia berbisik, "\\c[2]Aku nggak mau.\\c[0]"',
            bucket="DIALOGUE",
            speaker="NARRATOR",
        )
        == 'Dia berbisik, "\\c[2]Aku nggak mau.\\c[0]"'
    )
    assert (
        editor.postedit(
            'Dia nggak ragu berkata, "\\c[2]Aku nggak mau,\\c[0]" lalu nggak menoleh.',
            bucket="DIALOGUE",
            speaker="NARRATOR",
        )
        == 'Dia tidak ragu berkata, "\\c[2]Aku nggak mau,\\c[0]" lalu tidak menoleh.'
    )

    # 3. Unbalanced (odd count) double quotes skip cleanup completely.
    assert (
        editor.postedit(
            'Dia nggak berbisik, "\\c[2]Aku nggak mau.\\c[0]',
            bucket="DIALOGUE",
            speaker="NARRATOR",
        )
        == 'Dia nggak berbisik, "\\c[2]Aku nggak mau.\\c[0]'
    )

    # 4. tier_3_sangat_gaul for NARRATOR or non-NARRATOR speakers keep "nggak".
    tier3_profile = GameStyleProfile(
        genre_and_tone="Comedy",
        pronoun_matrix={
            "NARRATOR": PronounRule(
                self_pronoun="aku",
                other_pronoun="kamu",
                tone="gaul",
                casualness_tier="tier_3_sangat_gaul",
            )
        },
    )
    assert (
        editor.postedit(
            "Dia nggak mau pergi.",
            bucket="DIALOGUE",
            speaker="NARRATOR",
            style_profile=tier3_profile,
        )
        == "Dia nggak mau pergi."
    )
    assert (
        editor.postedit("Aku nggak mau pergi.", bucket="DIALOGUE", speaker="Lyra")
        == "Aku nggak mau pergi."
    )

    # 5. "banget", "nih", "tuh" must NOT be rewritten by narrator slang cleanup.
    assert (
        editor.postedit(
            "Itu keren banget, nih dan tuh lihat saja!",
            bucket="DIALOGUE",
            speaker="NARRATOR",
        )
        == "Itu keren banget, nih dan tuh lihat saja!"
    )

    # 6. CHOICE and SCROLL with NARRATOR also clean up nggak/gak -> tidak.
    assert (
        editor.postedit("Nggak usah pergi", bucket="CHOICE", speaker="NARRATOR")
        == "Tidak usah pergi"
    )
    assert (
        editor.postedit("Dia gak kembali.", bucket="SCROLL", speaker="NARRATOR")
        == "Dia tidak kembali."
    )
    assert (
        editor.postedit(
            "Dia nggak kembali.",
            bucket="SCROLL",
            speaker="NARRATOR",
            style_profile=tier3_profile,
        )
        == "Dia nggak kembali."
    )


def test_medal_to_medan_guard_in_posteditor() -> None:
    """Fix Medal->Medan MT hallucination only when source mentions medal without terrain words."""
    editor = PostEditor(default_register="santai")
    assert (
        editor.postedit("Medan Teka-teki Mudah", bucket="UI_MENU", source_text="Easy Puzzle Medal")
        == "Medali Teka-teki Mudah"
    )
    assert (
        editor.postedit(
            "Kau mendapat medan emas.", bucket="DIALOGUE", source_text="Got gold medal."
        )
        == "Kau mendapat medali emas."
    )
    assert editor.postedit("MEDAN", bucket="UI_MENU", source_text="MEDAL") == "MEDALI"
    # Guard must stay inactive when source mentions battlefield/field/terrain/arena/plain/medan
    # or does not mention medal at all.
    assert (
        editor.postedit("Medan Perang", bucket="UI_MENU", source_text="Battlefield Medal")
        == "Medan Perang"
    )
    assert (
        editor.postedit("Medan Magnet", bucket="UI_MENU", source_text="Magnetic Field")
        == "Medan Magnet"
    )
    assert (
        editor.postedit("Medan pertempuran.", bucket="DIALOGUE", source_text="Cross the terrain.")
        == "Medan pertempuran."
    )


def test_strip_trailing_ellipsis_punct_garbage_and_posteditor_integration() -> None:
    """Strip stray short lowercase ASCII suffix after ..!/...!/..?/...? when source matches."""
    editor = PostEditor(default_register="santai")

    # Helper direct checks: cleaned cases.
    assert (
        strip_trailing_ellipsis_punct_garbage("M-maaf, Luma..!iran", "S-sorry, Luma..!")
        == "M-maaf, Luma..!"
    )
    assert strip_trailing_ellipsis_punct_garbage("Celeste..!j", "Celeste..!") == "Celeste..!"
    assert strip_trailing_ellipsis_punct_garbage("Luma...!j", "Luma..!") == "Luma...!"
    assert strip_trailing_ellipsis_punct_garbage("Luma...?j", "Luma..?") == "Luma...?"
    assert strip_trailing_ellipsis_punct_garbage('"Luma..!j"', '"Luma..!"') == '"Luma..!"'
    assert strip_trailing_ellipsis_punct_garbage(r"Luma..!j\.", r"Luma..!\.") == r"Luma..!\."
    assert (
        strip_trailing_ellipsis_punct_garbage(r"Luma..!j\C[0]", r"Luma..!\C[0]") == r"Luma..!\C[0]"
    )
    assert strip_trailing_ellipsis_punct_garbage(r"Luma..!j\^", r"Luma..!\^") == r"Luma..!\^"

    # PostEditor.postedit integration checks: cleaned cases.
    assert (
        editor.postedit("M-maaf, Luma..!iran", bucket="DIALOGUE", source_text="S-sorry, Luma..!")
        == "M-maaf, Luma..!"
    )
    assert (
        editor.postedit("Celeste..!j", bucket="DIALOGUE", source_text="Celeste..!") == "Celeste..!"
    )
    assert editor.postedit("Luma...!j", bucket="DIALOGUE", source_text="Luma..!") == "Luma...!"
    assert editor.postedit('"Luma..!j"', bucket="DIALOGUE", source_text='"Luma..!"') == '"Luma..!"'
    assert (
        editor.postedit(r"Luma..!j\.", bucket="DIALOGUE", source_text=r"Luma..!\.") == r"Luma..!\."
    )
    assert (
        editor.postedit(r"Luma..!j\C[0]", bucket="DIALOGUE", source_text=r"Luma..!\C[0]")
        == r"Luma..!\C[0]"
    )

    # Guard must NOT modify valid or non-matching cases.
    assert (
        editor.postedit("Luma..! Ayo pergi", bucket="DIALOGUE", source_text="Luma..! Let's go")
        == "Luma..! Ayo pergi"
    )
    assert (
        editor.postedit(
            r"Wait..!just\C[0] kidding",
            bucket="DIALOGUE",
            source_text=r"Wait..!just\C[0] kidding",
        )
        == r"Wait..!just\C[0] kidding"
    )
    assert (
        editor.postedit(
            r"Wait..!just\C[0] kidding",
            bucket="DIALOGUE",
            source_text="Wait..!",
        )
        == r"Wait..!just\C[0] kidding"
    )
    assert (
        strip_trailing_ellipsis_punct_garbage("Tunggu..!aku\npergi", "Wait..!")
        == "Tunggu..!aku\npergi"
    )
    assert (
        editor.postedit("Tunggu..!dia\npergi", bucket="DIALOGUE", source_text="Wait..!\ngo")
        == "Tunggu..!dia\npergi"
    )
    assert (
        editor.postedit("Tunggu..!dia\npergi", bucket="DIALOGUE", source_text="Wait..!")
        == "Tunggu..!dia\npergi"
    )
    assert editor.postedit("Luma..!j", bucket="DIALOGUE", source_text="Luma!") == "Luma..!j"
    assert editor.postedit("Luma..?j", bucket="DIALOGUE", source_text="Luma..!") == "Luma..?j"
    assert editor.postedit("Luma..!j", bucket="DIALOGUE", source_text=None) == "Luma..!j"


def test_strip_comma_before_ellipsis_and_escape_safety() -> None:
    """Clean stray comma before ellipsis only when source lacks it, sparing MV escapes."""
    from lokarpg.l10n.en_id.postedit import strip_comma_before_ellipsis

    editor = PostEditor(default_register="santai")

    assert (
        strip_comma_before_ellipsis("Wah,... apa itu?", "Well... what is that?")
        == "Wah... apa itu?"
    )
    assert (
        strip_comma_before_ellipsis("Namun, ... dia pergi.", "However... he left.")
        == "Namun... dia pergi."
    )
    assert strip_comma_before_ellipsis('"Wah,..."', '"Well..."') == '"Wah..."'

    assert (
        editor.postedit("Wah,... apa itu?", bucket="DIALOGUE", source_text="Well... what is that?")
        == "Wah... apa itu?"
    )
    assert (
        editor.postedit(
            "Namun, ... dia pergi.",
            bucket="DIALOGUE",
            source_text="However... he left.",
        )
        == "Tapi... dia pergi."
    )
    assert (
        editor.postedit(
            "Namun, ... dia pergi.",
            bucket="SCROLL",
            source_text="However... he left.",
        )
        == "Namun... dia pergi."
    )
    assert editor.postedit('"Wah,..."', bucket="DIALOGUE", source_text='"Well..."') == '"Wah..."'

    # Source guard: preserve when source already has comma before ellipsis or source_text is None.
    assert strip_comma_before_ellipsis("Wah,...", "Well,...") == "Wah,..."
    assert editor.postedit("Wah,...", bucket="DIALOGUE", source_text="Well,...") == "Wah,..."
    assert editor.postedit("Wah,...", bucket="DIALOGUE", source_text="Well, ...") == "Wah,..."
    assert strip_comma_before_ellipsis("Wah,...", None) == "Wah,..."
    assert editor.postedit("Wah,...", bucket="DIALOGUE", source_text=None) == "Wah,..."

    # Escape tokens and quotes before ellipsis must remain 100% intact.
    assert (
        strip_comma_before_ellipsis(r"Wah,\C[1]...\C[0]", r"Well,\C[1]...\C[0]")
        == r"Wah,\C[1]...\C[0]"
    )
    assert (
        editor.postedit(
            r"Wah,\C[1]...\C[0]",
            bucket="DIALOGUE",
            source_text=r"Well,\C[1]...\C[0]",
        )
        == r"Wah, \C[1]...\C[0]"
    )
    for safe_txt, src_txt in (
        (r"Mari kita lihat,\.", "Let's see."),
        (r"Mari kita lihat,\...", r"Let's see,\..."),
        (r"Mari kita lihat,\|", "Let's see."),
        (r"Mari kita lihat,\!", "Let's see."),
        (r"Wah, \C[1]...\C[0]", r"Well, \C[1]...\C[0]"),
        ('Wah, "..."', 'Well, "..."'),
    ):
        assert strip_comma_before_ellipsis(safe_txt, src_txt) == safe_txt
        assert editor.postedit(safe_txt, bucket="DIALOGUE", source_text=src_txt) == safe_txt


def test_strip_leaked_face_tags_and_unexpected_zero_width_chars() -> None:
    """Strip leaked [face:...] and unexpected zero-width chars only when absent from source."""
    from lokarpg.l10n.en_id.postedit import (
        strip_leaked_face_tags,
        strip_unexpected_zero_width_chars,
    )

    assert (
        strip_leaked_face_tags(
            "[face:Actor2_4] [ MARCUS ] Oh, masuk akal juga!",
            "[ MARCUS ] Oh, that makes sense!",
        )
        == "[ MARCUS ] Oh, masuk akal juga!"
    )
    assert (
        strip_leaked_face_tags(
            r"\n<[ ELENA ]> [face:Actor1_0] Halo dunia!",
            r"\n<[ ELENA ]> Hello world!",
        )
        == r"\n<[ ELENA ]> Halo dunia!"
    )
    assert (
        strip_leaked_face_tags(
            "Halo dunia! [face:Actor2_4]",
            "Hello world!",
        )
        == "Halo dunia!"
    )
    assert (
        strip_leaked_face_tags(
            "[face:Actor2_4] Halo dunia!",
            "[face:Actor2_4] Hello world!",
        )
        == "[face:Actor2_4] Halo dunia!"
    )

    assert (
        strip_unexpected_zero_width_chars(
            "Bukankah penyidik \u200b\u200bitu juga bilang\u200c\u200d begitu?\ufeff",
            "Didn't that investigator say the same?",
        )
        == "Bukankah penyidik itu juga bilang begitu?"
    )
    # Preserve zero-width joiner when source already uses it (e.g. ZWJ emoji).
    zwj_src = "Family \U0001f469\u200d\U0001f467"
    zwj_dst = "Keluarga \U0001f469\u200d\U0001f467\u200b"
    assert (
        strip_unexpected_zero_width_chars(zwj_dst, zwj_src) == "Keluarga \U0001f469\u200d\U0001f467"
    )


def test_wave_c_dash_before_ellipsis_and_unconditional_bom_strip() -> None:
    """Normalize em/en-dash before ellipsis safely and strip BOM even when in source."""
    from lokarpg.l10n.en_id.postedit import (
        strip_dash_before_ellipsis,
        strip_unexpected_zero_width_chars,
    )

    editor = PostEditor(default_register="santai")

    assert (
        strip_dash_before_ellipsis("Aku tahu kamu\u2014...", "I know you...") == "Aku tahu kamu..."
    )
    assert (
        strip_dash_before_ellipsis("Aku tahu kamu\u2013\u2026", "I know you\u2026")
        == "Aku tahu kamu\u2026"
    )
    assert (
        editor.postedit("Aku tahu kamu\u2014...", bucket="DIALOGUE", source_text="I know you...")
        == "Aku tahu kamu..."
    )
    # Never strip ASCII hyphen (preserve midword truncation detection) or cutoff dash sources.
    assert strip_dash_before_ellipsis("…manusia se-...", "He is a human...") == "…manusia se-..."
    assert strip_dash_before_ellipsis("Tunggu\u2014...", "Wait\u2014") == "Tunggu\u2014..."
    assert strip_dash_before_ellipsis("Tunggu\u2014...", "Wait\u2014...") == "Tunggu\u2014..."
    assert (
        editor.postedit("Tunggu...", bucket="DIALOGUE", source_text="Wait\u2014") == "Tunggu\u2014"
    )

    # BOM (\ufeff) must always be stripped even if source_text contains it.
    assert (
        strip_unexpected_zero_width_chars("Halo\ufeff dunia", "Hello\ufeff world") == "Halo dunia"
    )
    zwj_bom_src = "Family \U0001f469\u200d\U0001f467\ufeff"
    zwj_bom_dst = "Keluarga \U0001f469\u200d\U0001f467\ufeff"
    assert (
        strip_unexpected_zero_width_chars(zwj_bom_dst, zwj_bom_src)
        == "Keluarga \U0001f469\u200d\U0001f467"
    )


def test_strip_unexpected_non_latin_chars_and_postedit_preserve_safe_unicode() -> None:
    """Strip stray non-Latin scripts/marks absent from source while sparing safe Unicode."""
    from lokarpg.l10n.en_id.postedit import strip_unexpected_non_latin_chars

    editor = PostEditor(default_register="santai")

    assert (
        strip_unexpected_non_latin_chars(
            "Dia melihat \u0a95\u0acd\u0ab7 bayangan.", "He saw a shadow."
        )
        == "Dia melihat bayangan."
    )
    assert (
        strip_unexpected_non_latin_chars("Halok\u0a95\u0acd\u0ab7dunia", "Hello world")
        == "Halokdunia"
    )
    assert (
        strip_unexpected_non_latin_chars("Dia पहुँचा ke kota.", "He arrived at the town.")
        == "Dia ke kota."
    )
    assert (
        strip_unexpected_non_latin_chars("Halo สวัสดี dunia\u0e31.", "Hello world.") == "Halo dunia."
    )
    assert (
        editor.postedit(
            "Dia melihat \u0a95\u0acd\u0ab7 bayangan.",
            bucket="DIALOGUE",
            source_text="He saw a shadow.",
        )
        == "Dia melihat bayangan."
    )

    safe_diacritics = "Café di Münster dengan Élodie, naïve, façade, garçon, über, dan cafe\u0301."
    assert strip_unexpected_non_latin_chars(safe_diacritics, "At the cafe.") == safe_diacritics

    safe_symbols = "Sensor ███ → €100 ♪ ★ ♥ … —"
    assert strip_unexpected_non_latin_chars(safe_symbols, "Sensor -> 100") == safe_symbols

    safe_emoji = "Hati \u2764\ufe0f dan keluarga \U0001f469\u200d\U0001f467"
    assert strip_unexpected_non_latin_chars(safe_emoji, "Heart and family") == safe_emoji

    safe_kaomoji = "Tunggu (´・ω・｀)! (ಥ_ಥ)"
    assert strip_unexpected_non_latin_chars(safe_kaomoji, "Wait!") == safe_kaomoji

    assert (
        strip_unexpected_non_latin_chars(
            "\\C[2]Halo\\C[0] \u0a95\u0acd\u0ab7 \\V[1]",
            r"\C[2]Hello\C[0] \V[1]",
        )
        == r"\C[2]Halo\C[0] \V[1]"
    )

    assert strip_unexpected_non_latin_chars("Kredit: かずち", "Credit: かずち") == "Kredit: かずち"
    assert strip_unexpected_non_latin_chars("Kredit: が", "Credit: か\u3099") == "Kredit: が"


def test_postedit_rpg_party_context_and_tempat_di_mana_calque() -> None:
    """Fix RPG party mistranslations only under matching source context, plus calque cleanup."""
    editor = PostEditor(default_register="santai")

    assert (
        editor.postedit(
            "Alden bergabung dengan pesta.",
            bucket="DIALOGUE",
            source_text="Alden joins the party.",
        )
        == "Alden bergabung dengan party."
    )
    assert (
        editor.postedit(
            "Alden meninggalkan pesta.",
            bucket="DIALOGUE",
            source_text="Alden left the party.",
        )
        == "Alden meninggalkan party."
    )
    assert (
        editor.postedit(
            "Anggota partai sedang beristirahat, dan anggota partai siap.",
            bucket="DIALOGUE",
            source_text="Party members are resting, and party members are ready.",
        )
        == "Anggota party sedang beristirahat, dan anggota party siap."
    )
    # Without RPG party context in source_en, literal "pesta" must remain intact.
    assert (
        editor.postedit(
            "Mereka menikmati pesta itu.",
            bucket="DIALOGUE",
            source_text="They enjoyed the party.",
        )
        == "Mereka menikmati pesta itu."
    )

    # Safe calque cleanup for tempat di mana without touching standalone questions.
    assert (
        editor.postedit("Kita berdiri di tempat di mana jalan bercabang.", bucket="DIALOGUE")
        == "Kita berdiri di tempat jalan bercabang."
    )
    assert (
        editor.postedit("Ini di tempat dimana mereka berkumpul.", bucket="DIALOGUE")
        == "Ini di tempat mereka berkumpul."
    )
    assert (
        editor.postedit("Tempat di mana kita bertemu sudah tutup.", bucket="DIALOGUE")
        == "Tempat kita bertemu sudah tutup."
    )
    assert (
        editor.postedit("Ini tempat dimana kunci itu disimpan.", bucket="DIALOGUE")
        == "Ini tempat kunci itu disimpan."
    )
    assert editor.postedit("Di mana mereka sekarang?", bucket="DIALOGUE") == (
        "Di mana mereka sekarang?"
    )


def test_postedit_splits_glued_stat_acronyms_and_recovers_hybrid_fantasy_names() -> None:
    """Split MT-glued STAT_ACRONYMS pairs and restore hybrid ID+EN fantasy compounds."""
    from lokarpg.l10n.en_id.postedit import recover_hybrid_fantasy_words

    editor = PostEditor(default_register="santai")

    # 1. Glued STAT_ACRONYMS split only when space-separated pair exists in source_text.
    assert (
        editor.postedit(
            "Status EPMP HP meningkat.",
            bucket="DIALOGUE",
            source_text="EP MP HP status increased.",
        )
        == "Status EP MP HP meningkat."
    )
    assert (
        editor.postedit(
            "Memulihkan EPMPHP.",
            bucket="BATTLE_LOG",
            source_text="Restores EP MP HP.",
        )
        == "Memulihkan EP MP HP."
    )
    assert (
        editor.postedit(
            "HPMP tetap utuh jika sumber tidak terpisah spasi.",
            bucket="DIALOGUE",
            source_text="HP/MP stays intact.",
        )
        == "HPMP tetap utuh jika sumber tidak terpisah spasi."
    )

    # 2. Hybrid ID+EN fantasy compound recovery with false-positive guards.
    assert (
        editor.postedit(
            "Selamat datang di bintangwell.",
            bucket="DIALOGUE",
            source_text="Welcome to Starwell.",
        )
        == "Selamat datang di Starwell."
    )
    assert (
        recover_hybrid_fantasy_words(
            r"Dia membawa \C[2]bulanblade\C[0] dari bintangwell.",
            r"He carries \C[2]Moonblade\C[0] from Starwell.",
        )
        == r"Dia membawa \C[2]Moonblade\C[0] dari Starwell."
    )
    # Must NOT alter Indonesian words with common suffixes or unrelated words.
    assert (
        editor.postedit(
            "Pergi ke supermarket untuk latihan.",
            bucket="DIALOGUE",
            source_text="Go to the Market for Friendship.",
        )
        == "Pergi ke supermarket untuk latihan."
    )
    assert (
        recover_hybrid_fantasy_words(
            "Itu hanyalah temanship dan perasaanment belaka.",
            "That is just Friendship and Sentiment alone.",
        )
        == "Itu hanyalah temanship dan perasaanment belaka."
    )
    assert (
        recover_hybrid_fantasy_words(
            "Lihat istana itu.",
            "Look at that Katana.",
        )
        == "Lihat istana itu."
    )
    assert (
        recover_hybrid_fantasy_words(
            "Dia membeli lemari.",
            "He bought a Gemari.",
        )
        == "Dia membeli lemari."
    )
    assert (
        recover_hybrid_fantasy_words(
            "Lihat poster itu!",
            "Look at that Foster!",
        )
        == "Lihat poster itu!"
    )
