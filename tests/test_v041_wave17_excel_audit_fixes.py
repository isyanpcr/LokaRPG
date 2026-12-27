"""Wave 17 regression tests from read-only audit of A Kin of Stardust Excel outputs."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
from pydantic import SecretStr

from lokarpg.core.models import TextUnit, TranslationItem
from lokarpg.core.qa import audit_hapax_legomena
from lokarpg.core.shield import (
    expand_conjunction_shield_terms,
    is_common_english_term,
    shield_text,
    unshield_text,
)
from lokarpg.core.validator import validate_translation
from lokarpg.l10n.en_id.postedit import PostEditor, _cleanup_punctuation, postedit_indonesian
from lokarpg.translators.ai_client import AIProviderConfig
from lokarpg.translators.ai_translator import AITranslator, BatchTranslationResult


def _make_unit(
    unit_id: str,
    source_text: str,
    *,
    bucket: str = "DIALOGUE",
    speaker: str = "Velo",
) -> TextUnit:
    return TextUnit(
        unit_id=unit_id,
        file_name="Map003.json",
        location=f"Map003:{unit_id}",
        bucket=bucket,
        speaker=speaker,
        source_text=source_text,
    )


def test_w17_common_english_terms_block_car_earth_fountain() -> None:
    """Basic nouns car/cars/earth/earthlings/fountain must never lock as keep terms."""
    for term in ("car", "cars", "earth", "Earth", "earthling", "earthlings", "fountain"):
        assert is_common_english_term(term) is True, f"expected common term: {term!r}"
        assert expand_conjunction_shield_terms(term) == ()


def test_w17_hapax_skips_loanword_with_clitic_and_plural_source() -> None:
    """Puzzleku! from 'My puzzles!' must not trigger qa_hapax_consonant_anomaly."""
    units = [
        _make_unit("puz_1", r"\n<Velo>My puzzles!"),
        _make_unit("puz_2", r"\n<Velo>My puzzles!"),
        _make_unit("typo_1", r"\n<Velo>Find the secret rune."),
    ]
    translations = {
        "puz_1": r"\n<Velo>Puzzleku!",
        "puz_2": r"\n<Velo>Puzzleku!",
        "typo_1": r"\n<Velo>Temukan rune xtprw itu.",
    }
    issues = audit_hapax_legomena(units, translations)
    flagged = {iss.unit_id: iss.detail for iss in issues}
    assert "puz_1" not in flagged
    assert "puz_2" not in flagged
    # Real gibberish consonant cluster typo must still be caught.
    assert "typo_1" in flagged


def test_w17_hapax_skips_plural_source_word_with_id_clitic() -> None:
    """A non-loanword plural English source word + ID clitic must not false-flag as hapax."""
    units = [_make_unit("pl_1", "The bwrps glow brightly.")]
    translations = {"pl_1": "Bwrpku bersinar terang."}
    assert audit_hapax_legomena(units, translations) == []


def test_w17_ai_capitalizes_after_leading_non_printing_escape() -> None:
    """AI path must capitalize prose after leading \\. / \\! when source starts uppercase."""
    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        api_key=SecretStr("sk-w17-cap-12345"),
        output_format="json_schema",
        rpm_limit=0,
        tpm_limit=0,
    )

    def handler(_request: httpx.Request) -> httpx.Response:
        reply = json.dumps(
            {
                "translations": [
                    {"id": 0, "text": "<Y1>aku ingin dia menjadi seperti Mentor."},
                    {"id": 1, "text": "<Y1>siap berangkat!"},
                    {"id": 2, "text": "<N1> aku harus kuat."},
                ]
            }
        )
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": reply}}]},
        )

    async def _instant_sleep(_secs: float) -> None:
        return None

    async def run() -> BatchTranslationResult:
        async with AITranslator(
            cfg,
            transport=httpx.MockTransport(handler),
            sleep_fn=_instant_sleep,
            use_short_phrases=False,
        ) as tr:
            return await tr.translate_batch(
                [
                    TranslationItem(
                        unit_id="cap_dot",
                        source_text=r"\.I would want him to be just like Mentor.",
                        bucket="DIALOGUE",
                        speaker="NARRATOR",
                    ),
                    TranslationItem(
                        unit_id="cap_bang",
                        source_text=r"\!Ready to go!",
                        bucket="DIALOGUE",
                        speaker="Hero",
                    ),
                    TranslationItem(
                        unit_id="cap_printing",
                        source_text=r"\N[1] should be strong.",
                        bucket="DIALOGUE",
                        speaker="NARRATOR",
                    ),
                ]
            )

    res = asyncio.run(run())
    by_id = {r.unit_id: r.translated_text for r in res.results}
    assert by_id["cap_dot"] == r"\.Aku ingin dia menjadi seperti Mentor."
    assert by_id["cap_bang"] == r"\!Siap berangkat!"
    # Printing escape \N[1] already starts the sentence; following word stays lowercase.
    assert by_id["cap_printing"] == r"\N[1] aku harus kuat."


def test_w17_free_plain_trims_spurious_spaces_around_color_tags_in_quotes() -> None:
    """free_plain must trim MT-inserted spaces between quotes and \\C[17]...\\C."""
    src = r'"\C[17]The Milky Way\C"?\. Wait.'
    payload = shield_text(src, mode="free_plain", normalize=False)
    simulated_mt = (
        payload.masked_text.replace("The Milky Way", "Bima Sakti")
        .replace("ZXC00", " ZXC00")
        .replace("ZXC01", "ZXC01 ")
    )
    restored = unshield_text(simulated_mt, payload, restore_norm=False)
    assert restored == r'"\C[17]Bima Sakti\C"?\. Wait.'


def test_w17_free_plain_trims_spurious_space_after_closing_fi_before_double_dot_bang() -> None:
    """free_plain must strip stray space after closing \\fi before ..! even if pad_before=True."""
    src = r'I don\'t taste any "cheese", but this is\fi really\fi yummy..!'
    payload = shield_text(src, mode="free_plain", normalize=False)
    simulated_mt = (
        payload.masked_text.replace(
            r'I don\'t taste any "cheese", but this is',
            'Aku tidak merasakan "keju" apa pun, tapi ini enak',
        )
        .replace("really", "sekali")
        .replace("yummy..!", "..!")
    )
    restored = unshield_text(simulated_mt, payload, restore_norm=False)
    assert restored == 'Aku tidak merasakan "keju" apa pun, tapi ini enak\\fi sekali\\fi..!'


def test_w17_cleanup_punctuation_strips_space_before_two_dot_bang_and_quest() -> None:
    """Post-edit punctuation cleanup must normalize ' ..!' and ' ..?' while keeping ' .. ' safe."""
    assert _cleanup_punctuation(r"enak\fi sekali\fi ..!") == r"enak\fi sekali\fi..!"
    assert _cleanup_punctuation("tunggu ..?") == "tunggu..?"
    assert _cleanup_punctuation("halo ...") == "halo..."
    assert postedit_indonesian(r"enak\fi sekali\fi ..!") == r"enak\fi sekali\fi..!"


def test_w17_run3_ai_unshield_avoids_double_space_around_opening_fi() -> None:
    """Prevent ' \\fi ' when LLM puts a space before <Y#> on (False, True) style tags."""
    src = (
        r"\n<Velo>Oh,\. s-sorry! I started yapping again!\! "
        r"I haven't even let you tell me\fi your\fi favorite snacks yet..!"
    )
    payload = shield_text(src, mode="ai")
    assert "<Y3>" in payload.masked_text and "<Y4>" in payload.masked_text

    llm_out = (
        "O-oh,<Y1> maaf! Aku mulai ngoceh lagi deh!<Y2> "
        "Aku bahkan belum dengerin <Y3>camilan<Y4> kesukaanmu..!"
    )
    restored = unshield_text(llm_out, payload)
    assert r" \fi " not in restored
    assert r"\ficamilan" not in restored
    assert r"dengerin\fi camilan\fi kesukaanmu..!" in restored

    llm_both = llm_out.replace("<Y3>camilan<Y4>", "<Y3> camilan<Y4>")
    restored_both = unshield_text(llm_both, payload)
    assert r" \fi " not in restored_both
    assert r"\ficamilan" not in restored_both
    assert r"dengerin\fi camilan\fi kesukaanmu..!" in restored_both

    # Preserve single space when LLM omits space on both sides.
    llm_tight = llm_out.replace(" <Y3>camilan<Y4>", "<Y3>camilan<Y4>")
    assert r"dengerin\fi camilan\fi kesukaanmu..!" in unshield_text(llm_tight, payload)


def test_w17_run3_validator_allows_word_attached_opening_fi_across_languages() -> None:
    """Allow valid word-boundary opening \\fi + space shifts while keeping midword_closing_tag."""
    cases = (
        (
            r"\n<Velo>It doesn't\fi smell\fi like cheese, though...",
            r"\n<Velo>Tapi tidak\fi berbau\fi seperti keju sih...",
            "en",
        ),
        (
            r"\n<Velo>I wanna try driving a\fi real\fi car one day!",
            r"\n<Velo>Suatu hari aku ingin coba menyetir mobil\fi beneran\fi!",
            "en",
        ),
        (
            r"\n<Katifei>Oh?\| If that's all, I\fi can\fi grant your wish, Velo!",
            r"\n<Katifei>Oh?\| Kalau cuma itu, aku\fi bisa\fi mengabulkan permintaanmu, Velo!",
            "en",
        ),
        (
            r"本当に\fi すごい\fi よ！",
            r"Benar-benar\fi keren\fi lho!",
            "ja",
        ),
    )
    for src, dst, lang in cases:
        res = validate_translation(src, dst, source_lang=lang)
        assert res.valid, f"{lang}: {res.issues}"

    # Existing midword_closing_tag contract remains untouched.
    res_clitic = validate_translation(
        r"tell me\fi your\fi favorite snacks",
        r"camilan\fi favorit\fimu..!",
    )
    assert not res_clitic.valid
    assert any(iss.code == "midword_closing_tag" for iss in res_clitic.issues)


def test_w17_run3_ai_unshield_keeps_space_after_closing_fi() -> None:
    """Only skip trailing space on opening \\fi/\\fb, never after closing style toggles."""
    payload = shield_text(r"I\fi love\fi snacks!", mode="ai")
    restored = unshield_text("Aku <Y1> suka <Y2> camilan!", payload)
    assert restored == r"Aku\fi suka \fi camilan!"
    assert r"\fisuka" not in restored
    assert restored.endswith(r"\fi camilan!")

    payload_fb = shield_text(r"I\fb hate\fb traps!", mode="ai")
    restored_fb = unshield_text("Aku <Y1> benci <Y2> jebakan!", payload_fb)
    assert restored_fb == r"Aku\fb benci \fb jebakan!"
    assert r"\fbbenci" not in restored_fb
    assert restored_fb.endswith(r"\fb jebakan!")


def test_w17_shift_style_space_avoids_greedy_escape_and_preserves_indent() -> None:
    """Shift left space right on \\fi/\\fb before Latin words while keeping line indentation."""
    p_barrier = shield_text(r"because\fi barriers\fi", mode="ai")
    assert unshield_text("karena <Y1>penghalang<Y2>", p_barrier) == r"karena\fi penghalang\fi"

    p_term = shield_text(r"because\fi Barrier\fi", mode="ai", protected_terms=("Barrier",))
    assert unshield_text("karena <Y1><T0><Y2>", p_term) == r"karena\fi Barrier\fi"
    assert unshield_text("karena <Y1> <T0><Y2>", p_term) == r"karena\fi Barrier\fi"

    p_indent = shield_text(r"\fi Hello\fi", mode="ai")
    assert unshield_text("    <Y1> Halo<Y2>", p_indent, restore_norm=False) == r"    \fi Halo\fi"
    assert unshield_text("\t<Y1> Halo<Y2>", p_indent, restore_norm=False) == "\t\\fi Halo\\fi"

    p_multiline = shield_text("Line 1\n\\fi Hello\\fi", mode="ai")
    assert (
        unshield_text("Baris 1\n    <Y1> Halo<Y2>", p_multiline, restore_norm=False)
        == "Baris 1\n    \\fi Halo\\fi"
    )
    assert (
        unshield_text("Baris 1\n\t<Y1> Halo<Y2>", p_multiline, restore_norm=False)
        == "Baris 1\n\t\\fi Halo\\fi"
    )

    editor = PostEditor()
    assert editor.postedit(r"\! \fi Banyak sekali!\fi") == r"\!\fi Banyak sekali!\fi"
    assert editor.postedit(r"    \fi Halo\fi") == r"    \fi Halo\fi"
    assert editor.postedit("\t\\fi Halo\\fi") == "\t\\fi Halo\\fi"


def test_w17_run3_postedit_compound_bathroom_and_diary_clitics() -> None:
    """Normalize compound kamar mandi/buku harian and misplaced buku-clitic before harian."""
    editor = PostEditor()

    assert (
        editor.postedit(
            "Itu pintu menuju kamar mandi ku!",
            source_text="It's the door to my bathroom!",
            bucket="DIALOGUE",
        )
        == "Itu pintu menuju kamar mandiku!"
    )
    for raw, src, expected in (
        ("Buku aku harian!", "My diary!", "Buku harianku!"),
        ("Buku ku harian!", "My diary!", "Buku harianku!"),
        ("Bukuku harian!", "My diary!", "Buku harianku!"),
        ("Buku harian aku!", "My diary!", "Buku harianku!"),
        ("Bukumu harian!", "Your diary!", "Buku harianmu!"),
        ("Buku kamu harian!", "Your diary!", "Buku harianmu!"),
        ("Bukunya harian!", "Their diary!", "Buku hariannya!"),
    ):
        assert editor.postedit(raw, source_text=src, bucket="DIALOGUE") == expected

    assert editor.postedit("Bawa buku-ku!", bucket="DIALOGUE") == "Bawa bukuku!"
    assert editor.postedit("Itu lemari pakaian aku.", bucket="DIALOGUE") == "Itu lemari pakaianku."
    assert editor.postedit("HP ku, HP mu, HP nya.", bucket="DIALOGUE") == "HP ku, HP mu, HP nya."


def test_w17_run3_ai_restores_missing_terminal_punct_after_ellipsis() -> None:
    """Restore missing '!' or '?' when source ends with ..!/...!/..?/...? and dst ends ../..."""
    cfg = AIProviderConfig(
        provider="openai_compat",
        model_id="gpt-4o-mini",
        api_key=SecretStr("sk-w17-punct-12345"),
        output_format="json_schema",
        rpm_limit=0,
        tpm_limit=0,
    )
    items = [
        TranslationItem(
            unit_id="excl_2",
            source_text="I haven't heard your snacks yet..!",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="quest_3",
            source_text="Are you sure...?",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="already_ok",
            source_text="Wait..!",
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="quoted_ctrl",
            source_text=r'"Really..?"\C[0]',
            bucket="DIALOGUE",
        ),
        TranslationItem(
            unit_id="mismatch_other",
            source_text="Look out!",
            bucket="DIALOGUE",
        ),
    ]
    replies_by_src = {
        "I haven't heard your snacks yet..!": "Aku belum dengar camilanmu..",
        "Are you sure...?": "Kamu yakin...",
        "Wait..!": "Tunggu..!",
        '"Really..?"<C1>': '"Benarkah.."<C1>',
        "Look out!": "Awas.",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_txt = body["messages"][1]["content"]
        rows = [
            json.loads(ln)
            for ln in user_txt.split("TARGET ITEMS TO TRANSLATE:\n", 1)[1].splitlines()
            if ln.strip().startswith("{")
        ]
        replies = [{"id": r["id"], "text": replies_by_src.get(r["text"], r["text"])} for r in rows]
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps({"translations": replies})},
                    }
                ]
            },
        )

    async def _instant_sleep(_secs: float) -> None:
        return None

    async def run() -> dict[str, Any]:
        async with AITranslator(
            cfg,
            transport=httpx.MockTransport(handler),
            sleep_fn=_instant_sleep,
            use_short_phrases=False,
        ) as tr:
            res = await tr.translate_batch(items)
        return {r.unit_id: r for r in res.results}

    out = asyncio.run(run())
    assert out["excl_2"].translated_text == "Aku belum dengar camilanmu..!"
    assert not out["excl_2"].quarantined
    assert "qa_end_punctuation_mismatch" not in out["excl_2"].qa_flags

    assert out["quest_3"].translated_text == "Kamu yakin...?"
    assert not out["quest_3"].quarantined
    assert "qa_end_punctuation_mismatch" not in out["quest_3"].qa_flags

    assert out["already_ok"].translated_text == "Tunggu..!"
    assert out["quoted_ctrl"].translated_text == r'"Benarkah..?"\C[0]'
    assert "qa_end_punctuation_mismatch" not in out["quoted_ctrl"].qa_flags

    # Non-ellipsis mismatch must keep qa_end_punctuation_mismatch without quarantine.
    assert out["mismatch_other"].translated_text == "Awas."
    assert not out["mismatch_other"].quarantined
    assert "qa_end_punctuation_mismatch" in out["mismatch_other"].qa_flags
