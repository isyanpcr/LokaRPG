"""Wave G2b v0.4.7 TDD tests: postedit rules, quote cap, stutters, HP clitics, fantasy guard."""

from __future__ import annotations

import pytest

from lokarpg.l10n.en_id.postedit import (
    PostEditor,
    _apply_stutter_pronouns,
    _capitalize_dialogue_opening_quotes_segment,
    _normalize_cross_letter_stutters,
    recover_hybrid_fantasy_words,
)
from lokarpg.translators import ai_translator

# --- 1. F-06: inline word quote capitalization guard ---


def test_f06_inline_word_quote_not_capitalized_while_speaker_quote_is() -> None:
    assert (
        _capitalize_dialogue_opening_quotes_segment(
            'Kata "keren" itu.',
            prev_visible="",
            allow_line_start_quote=True,
        )
        == 'Kata "keren" itu.'
    )
    assert (
        _capitalize_dialogue_opening_quotes_segment(
            'Istilah "kuat" ini sering dipakai.',
            prev_visible="",
            allow_line_start_quote=True,
        )
        == 'Istilah "kuat" ini sering dipakai.'
    )
    assert (
        _capitalize_dialogue_opening_quotes_segment(
            'Alice "aku pergi"',
            prev_visible="",
            allow_line_start_quote=True,
        )
        == 'Alice "Aku pergi"'
    )


# --- 2. F-07: cross-letter stutter technical/game stems ---


@pytest.mark.parametrize("sample", ["X-button", "C-type", "S-rank", "T-shirt", "U-turn", "V-neck"])
def test_f07_cross_letter_stutters_preserve_codes_and_game_terms(sample: str) -> None:
    assert _normalize_cross_letter_stutters(sample) == sample


def test_f07_cross_letter_stutters_still_normalizes_real_stutters() -> None:
    assert _normalize_cross_letter_stutters("A-Senang bertemu.") == "S-Senang bertemu."
    assert _normalize_cross_letter_stutters("I-Aku tidak tahu.") == "A-Aku tidak tahu."
    assert _normalize_cross_letter_stutters("W-Kita harus pergi.") == "K-Kita harus pergi."


# --- 3. F-26: repeated stutter pronouns ---


def test_f26_apply_stutter_pronouns_handles_repeated_stutters() -> None:
    assert (
        _apply_stutter_pronouns(
            "S-S-Saya tidak tahu.",
            span_starts_sentence=True,
            source_all_caps=False,
        )
        == "A-A-Aku tidak tahu."
    )
    assert (
        _apply_stutter_pronouns(
            "A-A-Anda siapa?",
            span_starts_sentence=True,
            source_all_caps=False,
        )
        == "K-K-Kamu siapa?"
    )


# --- 4. F-08: HP clitic spacing consistency in ai_translator ---


def test_f08_ai_translator_prompts_use_spaced_hp_mu() -> None:
    assert "HPmu" not in ai_translator._INDONESIAN_PRAGMATIC_RULES
    assert "HPmu" not in ai_translator._JA_ID_PRAGMATIC_RULES
    assert "HP mu" in ai_translator._INDONESIAN_PRAGMATIC_RULES
    assert "HP mu" in ai_translator._JA_ID_PRAGMATIC_RULES
    assert ai_translator._normalize_hp_clitic_spacing("HPmu pulih!") == "HP mu pulih!"


# --- 5. F-24: hybrid fantasy recovery false positive guards ---


def test_f24_recover_hybrid_fantasy_words_guards_common_words() -> None:
    assert recover_hybrid_fantasy_words("Aku suka durian.", "Talk to Dorian.") == "Aku suka durian."
    assert (
        recover_hybrid_fantasy_words("Pergi ke museum.", "Enter the Colosseum.")
        == "Pergi ke museum."
    )
    assert recover_hybrid_fantasy_words("Pergi ke bintangwell.", "Go to Starwell.") == (
        "Pergi ke Starwell."
    )


# --- 6. F-25: YAML rules false positive guards ---


def test_f25_yaml_rules_avoid_oh_lord_miss_rate_and_laman_istana() -> None:
    ed = PostEditor(source_lang="en")
    assert ed.postedit("Oh Lord!", bucket="DIALOGUE") == "Oh Lord!"
    assert ed.postedit("Miss Rate", bucket="UI_MENU") == "Miss Rate"
    assert ed.postedit("Miss Alice", bucket="DIALOGUE") == "Nona Alice"
    assert ed.postedit("Di laman istana itu.", bucket="DIALOGUE") == "Di laman istana itu."
    assert ed.postedit("Kunjungi laman resmi kami.", bucket="DIALOGUE") == (
        "Kunjungi situs resmi kami."
    )
