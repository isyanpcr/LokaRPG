from __future__ import annotations

import copy
import time
from pathlib import Path
from typing import Any

from lokarpg.core.models import (
    EscapeToken,
    NormalizationState,
    ShieldedPayload,
    ValidationBatchReport,
    ValidationResult,
)
from lokarpg.core.shield import (
    _ACTOR_KANJI_SUFFIXES,
    _LEADING_NAMEBOX_RE,
    _SPEAKER_TAG_RE,
    _STANDALONE_NAMEBOX_RE,
    STAT_ACRONYMS,
    _compile_terms_regex,
    _match_yanfly_angle_end,
    _unescape_known_free_html_placeholders,
    collect_shield_terms,
    extract_inline_speaker_prefix,
    make_dedup_key,
    match_choice_directive_at,
    normalize_for_translation,
    restore_normalization,
    restore_stutters,
    shield_text,
    strip_trailing_ornaments,
    tokenize_mv_escapes,
    unshield_text,
)
from lokarpg.core.validator import (
    _classify_pause_zones,
    validate_batch,
    validate_translation,
    verify_structure_invariant,
)
from lokarpg.engines.rm_json.inspector import inspect_project
from lokarpg.engines.rm_json.parser import extract_project

FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures" / "sample_mv_game"


def test_tokenizer_handles_escaped_backslash_nesting_core_and_yanfly_tags() -> None:
    text = (
        r"\\N[1] \n[\v[1]] \c[2]Red\C[0] \P[1] \I[176] \g \$ \. \| \! \>fast\< "
        r"\n<Aldric> \ndc<Hero> \ntr<Guard> \w[10] \fs[24] \fn<Arial> \fr "
        r"\px[5] \py[-5] \oc[1] \ow[3] \af[1] \pf[2] "
        r"<WordWrap>wrap</WordWrap><br> %1 %2 [plain note]\^"
    )
    tokens = tokenize_mv_escapes(text)
    assert all(isinstance(t, EscapeToken) for t in tokens)

    raw_escapes = [t.raw for t in tokens if t.kind != "TEXT"]
    assert raw_escapes == [
        r"\\",
        r"\n[\v[1]]",
        r"\c[2]",
        r"\C[0]",
        r"\P[1]",
        r"\I[176]",
        r"\g",
        r"\$",
        r"\.",
        r"\|",
        r"\!",
        r"\>",
        r"\<",
        r"\n<Aldric>",
        r"\ndc<Hero>",
        r"\ntr<Guard>",
        r"\w[10]",
        r"\fs[24]",
        r"\fn<Arial>",
        r"\fr",
        r"\px[5]",
        r"\py[-5]",
        r"\oc[1]",
        r"\ow[3]",
        r"\af[1]",
        r"\pf[2]",
        "<WordWrap>",
        "</WordWrap>",
        "<br>",
        "%1",
        "%2",
        r"\^",
    ]
    assert "N[1]" in "".join(t.raw for t in tokens if t.kind == "TEXT")
    assert "[plain note]" in "".join(t.raw for t in tokens if t.kind == "TEXT")


def test_normalization_preserves_metadata_all_caps_stutter_and_noise_filter() -> None:
    noise_cases = ["...", "!!!", "---", "123", "   ", r"\N[1]!!!", r"\V[1]\G"]
    for raw in noise_cases:
        state = normalize_for_translation(raw)
        assert isinstance(state, NormalizationState)
        assert state.skip_translation is True

    valid_cases = ["300G", "Lv. 5", "...No."]
    for raw in valid_cases:
        assert normalize_for_translation(raw).skip_translation is False

    no_state = normalize_for_translation("...No.")
    assert no_state.leading_ornaments == "..."
    assert no_state.normalized_body == "No."
    assert restore_normalization("Tidak.", no_state) == "...Tidak."

    stutter_state = normalize_for_translation(r"  \n<Lyra>W-wait! I didn't mean it~ ♪\^")
    assert stutter_state.leading_spaces == "  "
    assert stutter_state.leading_namebox == r"\n<Lyra>"
    assert stutter_state.trailing_caret == r"\^"
    assert stutter_state.trailing_ornaments == "~ ♪"
    assert stutter_state.normalized_body == "Wait! I didn't mean it"
    assert (
        restore_normalization("Tunggu! Aku tidak bermaksud begitu", stutter_state)
        == r"  \n<Lyra>T-tunggu! Aku tidak bermaksud begitu~ ♪\^"
    )

    mid_stutter = normalize_for_translation("Hey! I-I need help!")
    assert mid_stutter.normalized_body == "Hey! I need help!"
    assert restore_normalization("Hei! Aku butuh bantuan!", mid_stutter) == (
        "Hei! A-aku butuh bantuan!"
    )

    non_stutter = normalize_for_translation("Check e-mail and co-op mode.")
    assert non_stutter.stutters == ()
    assert non_stutter.normalized_body == "Check e-mail and co-op mode."

    caps_state = normalize_for_translation(r"LOW HP! SAVE \N[2] NOW!")
    assert caps_state.was_all_caps is True
    assert caps_state.normalized_body == r"Low HP! Save \N[2] now!"
    assert restore_normalization(r"HP menipis! Selamatkan \N[2] sekarang!", caps_state) == (
        r"HP MENIPIS! SELAMATKAN \N[2] SEKARANG!"
    )


def test_shield_free_html_handles_paired_unpaired_colors_dm_flip_and_entities() -> None:
    src = r"%1's \C[2]Fire Sword\C[0] and \C[1]Ice"
    payload = shield_text(src, mode="free_html", protected_terms=("Fire Sword",))
    assert isinstance(payload, ShieldedPayload)

    pair_id = next(iter(payload.pair_map))
    term_dummy = next(k for k, v in payload.name_map.items() if v == "Fire Sword")
    printf_id = next(k for k, v in payload.inline_map.items() if v == "%1")
    ice_color_id = next(k for k, v in payload.inline_map.items() if v == r"\C[1]")
    assert f'<b id="{pair_id}">{term_dummy}</b>' in payload.masked_text

    # Simulate GT Indonesian DM flip, tag spacing, dropped self-closing slash, and HTML entities.
    gt_out = (
        f'<b id="{pair_id}"> {term_dummy} </b> dan '
        f'<x id="{ice_color_id}">Es milik <x id="{printf_id}"> &amp; &quot;api&quot;'
    )
    restored = unshield_text(gt_out, payload)
    assert restored == r'\C[2]Fire Sword\C[0] dan \C[1]Es milik %1 & "api"'


def test_shield_free_plain_avoids_collisions_and_protects_db_terms_not_stats() -> None:
    profile = inspect_project(FIXTURE_ROOT)
    db_terms = collect_shield_terms(profile.database)
    assert "Red Potion" in db_terms
    assert "Fireball" not in db_terms
    assert "Aldric" not in db_terms

    src = r"Alex gave \N[2] the Red Potion, NOT HP or attack, with \V[1]\G and 7391 gold."
    payload = shield_text(src, mode="free_plain", protected_terms=db_terms)
    assert "Alex" in payload.masked_text
    # \N[2] must not pick "Alex" because "Alex" already appears literally in source.
    assert payload.name_map.get("Maya") == r"\N[2]"
    assert payload.name_map.get("Kevin") == "Red Potion"
    assert "Maya" in payload.masked_text
    assert "Kevin" in payload.masked_text
    # \V[1] must avoid "7391" collision.
    assert "7392" in payload.masked_text
    assert "HP" in payload.masked_text
    assert "attack" in payload.masked_text
    assert "Red Potion" not in payload.masked_text

    # Simulate fuzzy case/space corruption by free MT.
    fuzzy_gt = "Alex memberi maya kevin, BUKAN HP atau attack, dengan 7392 zxc 00 dan 7391 emas."
    restored = unshield_text(fuzzy_gt, payload)
    assert restored == (
        r"Alex memberi \N[2] Red Potion, BUKAN HP atau attack, dengan \V[1]\G dan 7391 emas."
    )


def test_shield_ai_mode_uses_compact_ascii_tags_and_restores_cleanly() -> None:
    src = r"\N[1] casts \C[2]Fireball\C[0] using \I[176]Red Potion and \V[1]%1."
    payload = shield_text(src, mode="ai", protected_terms=("Fireball", "Red Potion"))

    for ch in ("⟦", "⟧", "【", "】"):
        assert ch not in payload.masked_text
    assert "<N" in payload.masked_text
    assert "<V" in payload.masked_text
    assert "<C" in payload.masked_text
    assert "<I" in payload.masked_text
    assert "<T0>" in payload.masked_text or "<T1>" in payload.masked_text

    restored = unshield_text(payload.masked_text, payload)
    assert restored == src


def test_context_scoped_dedup_key_separates_buckets_and_styles() -> None:
    keys = {
        make_dedup_key("UI_MENU", "NARRATOR", "Back"),
        make_dedup_key("CHOICE", "NARRATOR", "Back"),
        make_dedup_key("DIALOGUE", "Aldric", "Back", speaker_style="formal"),
        make_dedup_key("DIALOGUE", "Lyra", "Back", speaker_style="casual"),
        make_dedup_key("BATTLE_LOG", "NARRATOR", "Miss"),
        make_dedup_key("CHOICE", "NARRATOR", "Run"),
        make_dedup_key("DIALOGUE", "Aldric", "Run", speaker_style="formal"),
    }
    assert len(keys) == 7
    assert make_dedup_key("UI_MENU", "Aldric", "Save") == make_dedup_key("UI_MENU", "Lyra", "Save")


def test_is_neutral_cross_speaker_dialogue_guards() -> None:
    from lokarpg.core.shield import is_neutral_cross_speaker_dialogue

    assert (
        is_neutral_cross_speaker_dialogue(
            "The northern gate is closed.",
            speaker="Guard",
            speaker_style=None,
            pronoun_speakers={"Aldric"},
        )
        is True
    )
    assert (
        is_neutral_cross_speaker_dialogue(
            "He arrived before dawn.",
            speaker="Guard",
            speaker_style="",
            pronoun_speakers={"Aldric"},
        )
        is True
    )
    # Word boundaries: "Inside" and "Youthful" must not match "i" or "you".
    assert (
        is_neutral_cross_speaker_dialogue(
            "Inside the youthful guild hall.",
            speaker="Guard",
            speaker_style=None,
        )
        is True
    )
    # Guards that must return False:
    assert (
        is_neutral_cross_speaker_dialogue(
            "The northern gate is closed.",
            speaker="Guard",
            speaker_style="gruff",
        )
        is False
    )
    assert (
        is_neutral_cross_speaker_dialogue(
            "The northern gate is closed.",
            speaker="Aldric",
            speaker_style=None,
            pronoun_speakers={"Aldric"},
        )
        is False
    )
    assert (
        is_neutral_cross_speaker_dialogue(
            "A" * 81,
            speaker="Guard",
            speaker_style=None,
        )
        is False
    )
    for line_with_pronoun in (
        "I am ready.",
        "Give it to me.",
        "My sword is dull.",
        "That shield is mine.",
        "I'll protect myself.",
        "I'm heading out.",
        "I've seen enough.",
        "I'd wait here.",
        "You should leave.",
        "Your pack is full.",
        "Is this yours?",
        "Watch yourself.",
        "You're late.",
        "You've got this.",
        "You'd better hurry.",
        "You'll see soon.",
        "We must move.",
        "Follow us now.",
        "Our supplies are low.",
        "The victory is ours.",
        "We're almost there.",
    ):
        assert (
            is_neutral_cross_speaker_dialogue(
                line_with_pronoun,
                speaker="Guard",
                speaker_style=None,
            )
            is False
        ), line_with_pronoun


def test_is_neutral_cross_speaker_dialogue_normalized_speakers() -> None:
    from lokarpg.core.shield import is_neutral_cross_speaker_dialogue

    # Case-insensitive & face:-prefix matching prevents wrong dedup to __neutral__.
    assert (
        is_neutral_cross_speaker_dialogue(
            "The northern gate is closed.",
            speaker="face:Aldric_1",
            speaker_style=None,
            pronoun_speakers={"Aldric_1"},
        )
        is False
    )
    assert (
        is_neutral_cross_speaker_dialogue(
            "The northern gate is closed.",
            speaker="aldric",
            speaker_style=None,
            pronoun_speakers={"Aldric"},
        )
        is False
    )
    # Different sheet index (_0 vs _1) or unindexed name must NOT collide.
    assert (
        is_neutral_cross_speaker_dialogue(
            "The northern gate is closed.",
            speaker="face:Actor1_0",
            speaker_style=None,
            pronoun_speakers={"Actor1_1", "Actor1"},
        )
        is True
    )


def test_validator_3_layers_accept_dm_flips_and_unbalanced_valid_codes() -> None:
    # Layer 1: EN->ID head-initial word-order flip + nested code.
    res_flip = validate_translation(
        r"%1's \C[2]Fire Sword\C[0] for \N[\V[1]]",
        r"\C[2]Fire Sword\C[0] milik %1 untuk \n[\v[1]]",
    )
    assert isinstance(res_flip, ValidationResult)
    assert res_flip.valid is True

    # Layer 2: Unbalanced \C[n] and \{ are valid in MV as long as multiset matches source.
    res_unbalanced = validate_translation(
        r"\{HEY! \C[1]Blue \C[2]Red",
        r"\{HEI! \C[1]Biru \C[2]Merah",
    )
    assert res_unbalanced.valid is True

    # Layer 1 failures: swapped/dropped semantic tokens.
    assert validate_translation(r"Hi \N[1]", r"Hai \N[2]").valid is False
    assert validate_translation(r"%1 took %2", r"%1 menerima").valid is False
    assert validate_translation(r"Cost: \V[1]\G", r"Biaya: \V[1]").valid is False

    # Layer 2 failures: altered color or dropped size code.
    assert validate_translation(r"\C[2]Red", r"\C[3]Merah").valid is False
    assert validate_translation(r"\{Big\}", r"\{Besar").valid is False

    # Layer 3 failures: mid-string \^, embedded raw newline, inverted \>...\<.
    assert validate_translation(r"Watch out!\^", r"Awas!\^ sekarang").valid is False
    assert (
        validate_translation("Line one", "Baris satu\nBaris dua", bucket="DIALOGUE").valid is False
    )
    assert validate_translation("Yes", "Ya\nTidak", bucket="CHOICE").valid is False
    assert validate_translation(r"\>Fast\<", r"\<Cepat\>").valid is False

    # Unpaired \> in source only requires count match.
    assert validate_translation(r"\>Fast", r"\>Cepat").valid is True


def test_validate_batch_quarantines_only_failed_units() -> None:
    profile = inspect_project(FIXTURE_ROOT)
    parsed = extract_project(profile)
    eligible = [u for u in parsed.units if not u.protected_logic and not u.unsupported]

    candidates = {u.unit_id: u.source_text for u in eligible}
    bad_unit = next(u for u in eligible if r"\N[2]" in u.source_text)
    candidates[bad_unit.unit_id] = "Broken translation missing actor token!"

    report = validate_batch(parsed, candidates)
    assert isinstance(report, ValidationBatchReport)
    assert report.total_checked == len(eligible)
    assert report.total_quarantined == 1
    assert report.total_passed == len(eligible) - 1
    assert bad_unit.unit_id not in report.accepted_translations
    assert report.quarantined_units[0].unit_id == bad_unit.unit_id
    assert any(issue.layer == 1 for issue in report.quarantined_units[0].issues)


def test_structure_invariant_allows_autopagination_and_catches_structural_drift() -> None:
    orig_list: list[dict[str, Any]] = [
        {"code": 101, "indent": 0, "parameters": ["Actor1", 0, 0, 2]},
        {"code": 401, "indent": 0, "parameters": ["Long dialogue paragraph."]},
        {"code": 102, "indent": 0, "parameters": [["Yes", "No"], 1, 0, 2, 0]},
        {"code": 402, "indent": 0, "parameters": [0, "Yes"]},
        {"code": 0, "indent": 1, "parameters": []},
        {"code": 402, "indent": 0, "parameters": [1, "No"]},
        {"code": 0, "indent": 1, "parameters": []},
        {"code": 403, "indent": 0, "parameters": []},
        {"code": 0, "indent": 1, "parameters": []},
        {"code": 404, "indent": 0, "parameters": []},
        {"code": 105, "indent": 0, "parameters": [2, False]},
        {"code": 405, "indent": 0, "parameters": ["Scroll line 1"]},
        {"code": 405, "indent": 0, "parameters": ["Scroll line 2"]},
        {"code": 0, "indent": 0, "parameters": []},
    ]

    # Auto-paginated 101+401 split + translated 102/402/405 must pass.
    paginated_ok = copy.deepcopy(orig_list)
    paginated_ok[0:2] = [
        {"code": 101, "indent": 0, "parameters": ["Actor1", 0, 0, 2]},
        {"code": 401, "indent": 0, "parameters": ["Baris 1"]},
        {"code": 401, "indent": 0, "parameters": ["Baris 2"]},
        {"code": 401, "indent": 0, "parameters": ["Baris 3"]},
        {"code": 401, "indent": 0, "parameters": ["Baris 4"]},
        {"code": 101, "indent": 0, "parameters": ["Actor1", 0, 0, 2]},
        {"code": 401, "indent": 0, "parameters": ["Baris 5"]},
    ]
    paginated_ok[7]["parameters"][0] = ["Ya", "Tidak"]
    paginated_ok[8]["parameters"][1] = "Ya"
    paginated_ok[10]["parameters"][1] = "Tidak"
    paginated_ok[16:18] = [{"code": 405, "indent": 0, "parameters": ["Gulir 1"]}]

    assert verify_structure_invariant(orig_list, paginated_ok).valid is True

    # Desynced 402 label must fail.
    desync = copy.deepcopy(paginated_ok)
    desync[8]["parameters"][1] = "Stale English"
    assert verify_structure_invariant(orig_list, desync).valid is False

    # Mutated 101.parameters on split box must fail.
    speaker_drift = copy.deepcopy(paginated_ok)
    speaker_drift[5]["parameters"] = ["Actor1", 1, 0, 2]
    assert verify_structure_invariant(orig_list, speaker_drift).valid is False

    # Dropped 404 terminator must fail.
    dropped_404 = copy.deepcopy(paginated_ok)
    del dropped_404[14]
    assert verify_structure_invariant(orig_list, dropped_404).valid is False

    # Malformed 402 parameters, 401 indent drift, and bool/int scalar drift must fail.
    bad_402 = copy.deepcopy(paginated_ok)
    bad_402[8]["parameters"] = [0]
    assert verify_structure_invariant(orig_list, bad_402).valid is False

    indent_drift = copy.deepcopy(paginated_ok)
    indent_drift[1]["indent"] = 1
    assert verify_structure_invariant(orig_list, indent_drift).valid is False

    bool_drift = copy.deepcopy(paginated_ok)
    bool_drift[15]["parameters"] = [2, 0]
    assert verify_structure_invariant(orig_list, bool_drift).valid is False


def test_verify_structure_invariant_tolerates_orig_anomalies_and_blocks_new_desync(
    caplog: Any,
) -> None:
    orig_desync = [
        {"code": 101, "indent": 0, "parameters": ["Actor1", 0, 0, 2]},
        {"code": 401, "indent": 0, "parameters": ["Line 1"]},
        {"code": 401, "indent": 0, "parameters": ["Line 2"]},
        {"code": 401, "indent": 0, "parameters": ["Line 3"]},
        {"code": 401, "indent": 0, "parameters": ["Line 4"]},
        {"code": 401, "indent": 0, "parameters": ["Line 5"]},
        {"code": 102, "indent": 0, "parameters": [["Open Door", "Leave"], 1, 0, 2, 0]},
        {"code": 402, "indent": 0, "parameters": [0, "Old Door Label"]},
        {"code": 0, "indent": 1, "parameters": []},
        {"code": 402, "indent": 0, "parameters": [1, "Leave"]},
        {"code": 0, "indent": 1, "parameters": []},
        {"code": 404, "indent": 0, "parameters": []},
        {"code": 0, "indent": 0, "parameters": []},
    ]

    # Case 1: orig desync healed by synced 102/402 translation must pass with warning.
    healed = copy.deepcopy(orig_desync)
    healed[6]["parameters"][0] = ["Buka Pintu", "Pergi"]
    healed[7]["parameters"][1] = "Buka Pintu"
    healed[9]["parameters"][1] = "Pergi"
    with caplog.at_level("WARNING"):
        res_healed = verify_structure_invariant(orig_desync, healed)
    assert res_healed.valid is True
    assert "choice_402_label_desync" in caplog.text

    # Case 3: orig desync preserved untouched even after 101/401 pagination shifts command indices.
    paginated_untouched = [
        {"code": 101, "indent": 0, "parameters": ["Actor1", 0, 0, 2]},
        {"code": 401, "indent": 0, "parameters": ["Baris 1"]},
        {"code": 401, "indent": 0, "parameters": ["Baris 2"]},
        {"code": 401, "indent": 0, "parameters": ["Baris 3"]},
        {"code": 401, "indent": 0, "parameters": ["Baris 4"]},
        {"code": 101, "indent": 0, "parameters": ["Actor1", 0, 0, 2]},
        {"code": 401, "indent": 0, "parameters": ["Baris 5"]},
        *copy.deepcopy(orig_desync[6:]),
    ]
    assert verify_structure_invariant(orig_desync, paginated_untouched).valid is True

    # Case 5: orig desync + modified 102 without updating 402 must still fail.
    broken_patch = copy.deepcopy(orig_desync)
    broken_patch[6]["parameters"][0] = ["Buka Pintu", "Pergi"]
    broken_patch[9]["parameters"][1] = "Pergi"
    res_broken = verify_structure_invariant(orig_desync, broken_patch)
    assert res_broken.valid is False
    assert any(iss.code == "choice_402_label_desync" for iss in res_broken.issues)

    # Case 4: untouched malformed_402, continuation_indent_mismatch, malformed_405 pass.
    orig_quirky = [
        {"code": 101, "indent": 0, "parameters": ["", 0, 0, 2]},
        {"code": 401, "indent": 1, "parameters": ["Drifted indent"]},
        {"code": 102, "indent": 0, "parameters": [["Yes"], 0]},
        {"code": 402, "indent": 0, "parameters": [0]},
        {"code": 404, "indent": 0, "parameters": []},
        {"code": 105, "indent": 0, "parameters": [2, False]},
        {"code": 405, "indent": 0, "parameters": [123]},
        {"code": 0, "indent": 0, "parameters": []},
    ]
    assert verify_structure_invariant(orig_quirky, copy.deepcopy(orig_quirky)).valid is True

    # Modified indent drift on an existing 401 anomaly must still fail.
    patched_new_drift = copy.deepcopy(orig_quirky)
    patched_new_drift[1]["indent"] = 2
    assert verify_structure_invariant(orig_quirky, patched_new_drift).valid is False


def test_free_plain_adjacent_tokens_and_indonesian_noun_safety() -> None:
    adjacent_cases = [
        (r"\V[1]\G", ()),
        (r"\I[176]Red Potion", ("Red Potion",)),
        (r"\C[2]Red Potion\C[0]", ("Red Potion",)),
        (r"\C[2]Fire\C[0]", ()),
        (r"\N[1]\V[1]", ()),
        (r"Give \N[2] the \C[2]Red Potion\C[0] right now.", ("Red Potion",)),
        (r"We only have \V[1]\G left...\| What do we do?", ()),
    ]
    for src, terms in adjacent_cases:
        payload = shield_text(src, mode="free_plain", protected_terms=terms)
        restored = unshield_text(payload.masked_text, payload)
        assert restored == src
        assert validate_translation(src, restored).valid is True

    multi_actor = r"\N[1], \N[2], \N[3], \N[4], \N[5] meet the goddess."
    payload = shield_text(multi_actor, mode="free_plain")
    mt_id = payload.masked_text.replace("meet the goddess.", "bertemu sang dewi, budi, sari.")
    restored = unshield_text(mt_id, payload)
    assert "sang dewi, budi, sari." in restored
    assert validate_translation(multi_actor, restored).valid is True


def test_stutter_across_pause_escapes_double_stutters_all_caps_terms_and_literal_caret() -> None:
    # Fixture line from Map001.json with \. pause before W-wait and \| at end.
    lyra_line = r"\n<Lyra>Thank goodness!\. W-wait...\|"
    payload = shield_text(lyra_line, mode="free_plain")
    assert payload.masked_text == "Thank goodness!ZXC00 Wait...ZXC01"
    restored = unshield_text("Syukurlah! ZXC00 Tunggu... ZXC01", payload)
    assert restored == r"\n<Lyra>Syukurlah! \. T-tunggu... \|"
    assert validate_translation(lyra_line, restored).valid is True

    # Mid-sentence stutter must preserve sentence-initial capital and double stutters strip cleanly.
    mid = normalize_for_translation("Hey, w-w-wait!")
    assert mid.normalized_body == "Hey, wait!"
    assert restore_normalization("Hei, tunggu!", mid) == "Hei, t-tunggu!"

    # Multiple stutters inside the same sentence.
    multi_stutter = normalize_for_translation("W-wait, w-what?")
    assert multi_stutter.normalized_body == "Wait, what?"
    assert restore_normalization("Tunggu, apa?", multi_stutter) == "T-tunggu, a-apa?"

    # ALL CAPS sentence still protects mixed-case DB terms.
    shout = "DRINK THE RED POTION!"
    shout_payload = shield_text(shout, mode="free_plain", protected_terms=("Red Potion",))
    assert "red potion" not in shout_payload.masked_text.lower()
    assert unshield_text(shout_payload.masked_text, shout_payload) == "DRINK THE RED POTION!"

    # Literal \\ followed by ^ must not be treated as trailing \^.
    lit_state = normalize_for_translation(r"Power\\^")
    assert lit_state.trailing_caret == ""
    assert lit_state.normalized_body == r"Power\\^"
    assert validate_translation(r"Power\\^ Now!\^", r"Daya\\^ Sekarang!\^").valid is True


def test_yanfly_namebox_protection_and_free_html_void_spacing() -> None:
    """Protect Yanfly nameboxes intact and restore lost spaces around unshielded void tags."""
    src = (
        r"\n<Raka>Halt, \N[1]! Are you carrying the \C[2]Red Potion\C[0] "
        r"that \N[2] asked for?"
    )
    payload = shield_text(src, mode="free_html")
    assert payload.normalization.leading_namebox == r"\n<Raka>"
    assert "Raka" not in payload.masked_text

    # Simulate Google dropping whitespace around paired tags while preserving dummy names.
    n1_dummy = next(k for k, v in payload.name_map.items() if v == r"\N[1]")
    c2_id = next(iter(payload.pair_map))
    n2_dummy = next(k for k, v in payload.name_map.items() if v == r"\N[2]")
    gt_html = (
        f"Berhenti, {n1_dummy}! Apakah kamu membawa"
        f'<b id="{c2_id}">Ramuan Merah</b>itu {n2_dummy} diminta?'
    )
    restored = unshield_text(gt_html, payload)
    assert restored == (
        r"\n<Raka>Berhenti, \N[1]! Apakah kamu membawa \C[2]Ramuan Merah\C[0] "
        r"itu \N[2] diminta?"
    )
    assert validate_translation(src, restored).valid is True

    # Void tag spacing restoration for non-dummy escapes like \V[1].
    var_src = r"You need \V[1] coins to pass."
    var_payload = shield_text(var_src, mode="free_html")
    v1_id = next(k for k, v in var_payload.inline_map.items() if v == r"\V[1]")
    assert (
        unshield_text(f'Kamu butuh<x id="{v1_id}"/>koin untuk lewat.', var_payload)
        == r"Kamu butuh \V[1] koin untuk lewat."
    )

    # Mid-line / alternate Yanfly nameboxes stay shielded in free_html and required by validator.
    mid_src = r"\nc<Lina>Look! \nr<Alden>Watch out!"
    mid_payload = shield_text(mid_src, mode="free_html")
    assert "Lina" not in mid_payload.masked_text
    assert "Alden" not in mid_payload.masked_text
    assert unshield_text(mid_payload.masked_text, mid_payload) == mid_src
    assert validate_translation(src, r"Berhenti, \N[1]!").valid is False

    # Tight source escapes without space (\I[102]Moonlit) must stay tight after unshielding.
    tight_src = r"Equip \I[102]Moonlit Blade!"
    tight_payload = shield_text(tight_src, mode="free_html")
    icon_id = next(k for k, v in tight_payload.inline_map.items() if v == r"\I[102]")
    tight_restored = unshield_text(f'Pasang<x id="{icon_id}"/>Moonlit Blade!', tight_payload)
    assert tight_restored == r"Pasang \I[102]Moonlit Blade!"


def test_yanfly_italic_bold_font_and_position_escapes_shielded_and_validated() -> None:
    """Shield \\fi, \\fb, \\fr, \\fs[...], \\fn<...>, \\px[...], \\py[...], and nameboxes."""
    src = (
        r"\nc<Lina>\px[10]\py[20]\fn<Sans>\fs[26]\fiItalic\fbBold\fr Normal "
        r"with \n<Alden> and \nr<Raka>."
    )
    tokens = tokenize_mv_escapes(src)
    yanfly_raws = [t.raw for t in tokens if t.kind == "ESCAPE_YANFLY"]
    for expected_tok in (
        r"\nc<Lina>",
        r"\px[10]",
        r"\py[20]",
        r"\fn<Sans>",
        r"\fs[26]",
        r"\fi",
        r"\fb",
        r"\fr",
        r"\n<Alden>",
        r"\nr<Raka>",
    ):
        assert expected_tok in yanfly_raws

    for mode in ("free_html", "ai"):
        payload = shield_text(src, mode=mode)
        for esc in (r"\fi", r"\fb", r"\fr", r"\fs[26]", r"\fn<Sans>", r"\px[10]", r"\py[20]"):
            assert esc not in payload.masked_text
        assert unshield_text(payload.masked_text, payload) == src

    assert validate_translation(r"\fiSecret\fr", r"Rahasia").valid is False
    assert validate_translation(r"\fiSecret\fr", r"\fiRahasia\fr").valid is True


def test_cluster1_choice_cond_tokenization_and_layer1_validation() -> None:
    """Tokenize glued/trailing/leading MPP_ChoiceEX directives and validate in Layer 1."""
    assert match_choice_directive_at("Staffif(s[483])", 5) == ("if(s[483])", 15)
    assert match_choice_directive_at("Enter en(s[1])", 6) == ("en(s[1])", 14)
    assert match_choice_directive_at('if(fn("a)") && v[2] >= 1)Go', 0) == (
        'if(fn("a)") && v[2] >= 1)',
        25,
    )
    assert match_choice_directive_at("If(s[1])", 0) is None
    assert match_choice_directive_at("EN(s[1])", 0) is None
    assert match_choice_directive_at("open(s)", 2) is None
    assert match_choice_directive_at("green(s)", 3) is None
    assert match_choice_directive_at("motif(s)", 3) is None
    assert match_choice_directive_at("if()", 0) is None

    glued_tokens = tokenize_mv_escapes("Staffif(s[483])")
    assert [(t.kind, t.raw, t.code_key) for t in glued_tokens] == [
        ("TEXT", "Staff", ""),
        ("ESCAPE_CHOICE_COND", "if(s[483])", "if(s[483])"),
    ]

    # Case-sensitive code_key preserves JS identifier case.
    js_tokens = tokenize_mv_escapes("if($gameSwitches.value(2))Open")
    assert js_tokens[0].kind == "ESCAPE_CHOICE_COND"
    assert js_tokens[0].code_key == "if($gameSwitches.value(2))"

    # False-positive English words (including glued mid-word numbers/dots) stay plain TEXT.
    for benign in ("open(s)", "green(s)", "motif(s)", "Open(1)", "Green(2)", "Token(10)"):
        toks = tokenize_mv_escapes(benign)
        assert len(toks) == 1 and toks[0].kind == "TEXT", benign
    dotted = tokenize_mv_escapes("written(see Ch. 1)")
    assert len(dotted) == 1 and dotted[0].kind == "TEXT"

    # Layer 1 validation accepts intact directives and rejects translated/corrupted ones.
    assert validate_translation("Staffif(s[483])", "Stafif(s[483])", bucket="CHOICE").valid is True
    bad = validate_translation("Staffif(s[483])", "Stafjika(s[483])", bucket="CHOICE")
    assert bad.valid is False
    assert any(issue.layer == 1 for issue in bad.issues)

    case_drift = validate_translation(
        "if($gameSwitches.value(2))Open",
        "if($gameswitches.value(2))Buka",
        bucket="CHOICE",
    )
    assert case_drift.valid is False
    assert any(issue.layer == 1 for issue in case_drift.issues)


def test_cluster2_dummy_masking_possessives_dedup_collision_pool_and_guard() -> None:
    """Verify dummy proper-noun masking, s-possessives, dedup, exhaustion, and space guard."""
    # Possessive 's and direct object in free_html.
    poss_payload = shield_text(
        "Alden's lantern guides Valen.",
        mode="free_html",
        protected_terms=("Alden", "Valen"),
    )
    alden_dummy = next(k for k, v in poss_payload.name_map.items() if v == "Alden")
    valen_dummy = next(k for k, v in poss_payload.name_map.items() if v == "Valen")
    assert f"{alden_dummy}'s lantern guides {valen_dummy}." == poss_payload.masked_text
    assert (
        unshield_text(f"Lentera milik {alden_dummy} memandu {valen_dummy}.", poss_payload)
        == "Lentera milik Alden memandu Valen."
    )

    # Trailing possessive apostrophe (s') prefers an s-ending dummy name (Marcus/Lucas/Jonas/Tomas).
    s_poss = shield_text(
        "James' lantern belongs to James.",
        mode="free_html",
        protected_terms=("James",),
    )
    assert len(s_poss.name_map) == 1
    james_dummy = next(iter(s_poss.name_map))
    assert james_dummy in {"Marcus", "Lucas", "Jonas", "Tomas"}
    assert s_poss.masked_text == f"{james_dummy}' lantern belongs to {james_dummy}."
    assert unshield_text(s_poss.masked_text, s_poss) == "James' lantern belongs to James."

    # Deduplication within a single unit (both terms and \N[id]).
    dedup_payload = shield_text(
        r"Alden told \N[1] that Alden trusts \N[1].",
        mode="free_plain",
        protected_terms=("Alden",),
    )
    assert len(dedup_payload.name_map) == 2
    assert unshield_text(dedup_payload.masked_text, dedup_payload) == (
        r"Alden told \N[1] that Alden trusts \N[1]."
    )

    # Collision avoidance with dummy names already present in source (case-insensitive).
    coll_payload = shield_text(
        "Alex and maya met Valen.",
        mode="free_html",
        protected_terms=("Valen",),
    )
    assert "Alex" not in coll_payload.name_map
    assert "Maya" not in coll_payload.name_map
    assert coll_payload.name_map == {"Kevin": "Valen"}
    assert unshield_text("Alex dan maya bertemu kevin.", coll_payload) == (
        "Alex dan maya bertemu Valen."
    )

    # Single-pass restoration prevents chained substitution even if original contains a dummy name.
    chain_payload = ShieldedPayload(
        mode="free_html",
        masked_text="Alex met maya.",
        normalization=normalize_for_translation("Maya met Elena."),
        name_map={"Alex": "Maya", "Maya": "Elena"},
    )
    assert unshield_text("Alex bertemu maya.", chain_payload) == "Maya bertemu Elena."

    # Mixed-case deduplicated dummies restore all variants while keeping Indonesian "dunia maya".
    mixed_case_payload = shield_text(
        "Alden told Alden to go.",
        mode="free_html",
        protected_terms=("Alden",),
    )
    assert unshield_text("Alex menyuruh alex pergi.", mixed_case_payload) == (
        "Alden menyuruh Alden pergi."
    )
    maya_guard_payload = ShieldedPayload(
        mode="free_html",
        masked_text="Maya enters the virtual world.",
        normalization=normalize_for_translation("Alden enters the virtual world."),
        name_map={"Maya": "Alden"},
    )
    assert unshield_text("Maya masuk ke dunia maya.", maya_guard_payload) == (
        "Alden masuk ke dunia maya."
    )
    assert unshield_text("Dia melihat maya di sana.", maya_guard_payload) == (
        "Dia melihat Alden di sana."
    )

    # Pool exhaustion (>24 distinct terms) falls back to <x id="N"/> (free_html) / ZXCxx (plain).
    many_terms = tuple(f"Relic{i:02d}" for i in range(26))
    many_src = " ".join(many_terms)
    html_exhaust = shield_text(many_src, mode="free_html", protected_terms=many_terms)
    assert len(html_exhaust.name_map) == 24
    assert len(html_exhaust.inline_map) == 2
    assert unshield_text(html_exhaust.masked_text, html_exhaust) == many_src

    # Word-boundary space guard prevents glued fallback void tags like Relic24tangan.
    fallback_id = next(k for k, v in html_exhaust.inline_map.items() if v == "Relic24")
    glued_out = unshield_text(f'<x id="{fallback_id}"/>tangan', html_exhaust)
    assert glued_out == "Relic24 tangan"
    glued_before = unshield_text(f'tangan<x id="{fallback_id}"/>', html_exhaust)
    assert glued_before == "tangan Relic24"

    plain_exhaust = shield_text(many_src, mode="free_plain", protected_terms=many_terms)
    assert len(plain_exhaust.name_map) == 24
    assert any(k.startswith("ZXC") for k in plain_exhaust.inline_map)
    assert unshield_text(plain_exhaust.masked_text, plain_exhaust) == many_src


def test_cluster3_sp_inline_speaker_stutter_sync_and_roman_numerals() -> None:
    """Verify SP acronym, inline MV speaker prefix, postedit/stutter sync, and Roman numerals."""
    assert "SP" in STAT_ACRONYMS
    sp_caps = normalize_for_translation("RESTORE SP NOW!")
    assert sp_caps.was_all_caps is True
    assert sp_caps.normalized_body == "Restore SP now!"

    # Inline MV speaker extraction: valid prefixes.
    assert extract_inline_speaker_prefix("Aldric: Hold the line!") == ("Aldric: ", "Aldric")
    assert extract_inline_speaker_prefix("Lady Elena: Follow me.") == (
        "Lady Elena: ",
        "Lady Elena",
    )
    assert extract_inline_speaker_prefix(r"\c[1]Aldric:\c[0] Stand back!") == (
        r"\c[1]Aldric:\c[0] ",
        "Aldric",
    )
    assert extract_inline_speaker_prefix("???: Who goes there?") == ("???: ", "???")
    assert extract_inline_speaker_prefix(r"\n[1]: Let's move out.") == (r"\n[1]: ", r"\n[1]")

    # Inline MV speaker extraction: rejected non-speaker labels, URLs, timestamps, emoticons.
    for rejected in (
        "Note: Press Shift to run.",
        "Tip: Save often.",
        "Warning: Danger ahead.",
        "System: Progress saved.",
        "Quest: Find the compass.",
        "Help: Open the journal.",
        "Http://example.com/guide",
        "10:30 meeting starts.",
        "Aldric:) Hello!",
        "Aldric:D Great!",
        "Aldric:3 Cute!",
        "Aldric:P Oops!",
        "Aldric:O Whoa!",
        "Aldric: ",
    ):
        assert extract_inline_speaker_prefix(rejected) == ("", ""), rejected

    # Normalization strips inline speaker ONLY for DIALOGUE bucket.
    dlg_state = normalize_for_translation(r"\c[1]Aldric:\c[0] ...W-wait!", bucket="DIALOGUE")
    assert dlg_state.leading_speaker_prefix == r"\c[1]Aldric:\c[0] "
    assert dlg_state.leading_ornaments == "..."
    assert dlg_state.normalized_body == "Wait!"
    assert restore_normalization("Tunggu!", dlg_state) == r"\c[1]Aldric:\c[0] ...T-tunggu!"

    ui_state = normalize_for_translation("Aldric: Ready", bucket="UI_MENU")
    assert ui_state.leading_speaker_prefix == ""
    assert ui_state.normalized_body == "Aldric: Ready"

    # postedit_fn runs BEFORE stutter restoration and ALL-CAPS uppercasing.
    caps_stutter = normalize_for_translation("Aldric: H-HURRY, W-WAIT!", bucket="DIALOGUE")
    restored_caps = restore_normalization(
        "Cepat, tunggu!",
        caps_stutter,
        postedit_fn=lambda s: s.replace("Cepat", "Terburu-buru"),
    )
    assert restored_caps == "Aldric: T-TERBURU-BURU, T-TUNGGU!"

    # Reduplicated Indonesian hyphenated words stay intact as one word token during stutter sync.
    redup_state = normalize_for_translation("H-hurry, w-wait!")
    assert restore_stutters("Terburu-buru, tunggu!", redup_state.stutters) == (
        "T-terburu-buru, t-tunggu!"
    )

    # Roman numeral protection: II..X and Title-Case trailing I, without touching pronoun I.
    for roman_src, expected_roman in (
        ("First Aid I", "I"),
        ("Potion I", "I"),
        ("Skill I", "I"),
        ("Fireball II", "II"),
        ("Cure III", "III"),
        ("Chapter IV: Dawn", "IV"),
        ("Rank V", "V"),
        ("Shield VI", "VI"),
        ("Blade IX", "IX"),
        ("Mark X", "X"),
    ):
        r_payload = shield_text(roman_src, mode="free_html", bucket="UI_MENU")
        assert expected_roman in r_payload.name_map.values(), roman_src
        assert unshield_text(r_payload.masked_text, r_payload) == roman_src

    for pronoun_src in (
        "I'm ready to leave.",
        "I am going north.",
        "I was there yesterday.",
        "I can help you.",
        "I will protect the village.",
        "I have the lantern.",
        "I think we should rest.",
        "Am I too late?",
        "Can I join the party?",
        "Wait, I found the key!",
        "Not I!",
        "Actually I...",
        "Perhaps I.",
        "Only I!",
        "Even I!",
    ):
        p_payload = shield_text(pronoun_src, mode="free_html")
        assert "I" not in p_payload.name_map.values(), pronoun_src
        assert "I" in p_payload.masked_text, pronoun_src


def test_shield_mid_sentence_roman_i_and_suffixed_speaker_labels() -> None:
    """Mid-sentence Roman I is protected only when syntactically safe, plus suffixed speakers."""
    # Positive mid-sentence Roman I cases.
    for roman_src, expected_values in (
        ("First Aid I has been upgraded to First Aid II!", {"I", "II"}),
        ("Cure I restores 50 HP.", {"I"}),
        ("Tier I unlocks at Lv 5", {"I"}),
        ("Arcana I -> Arcana II", {"I", "II"}),
        ("Skill I vs Skill II", {"I", "II"}),
    ):
        payload = shield_text(roman_src, mode="free_html", bucket="UI_MENU")
        assert expected_values <= set(payload.name_map.values()), roman_src
        assert unshield_text(payload.masked_text, payload) == roman_src

    # Negative pronoun I cases (must NEVER be locked as Roman numeral I).
    for pronoun_src in (
        "Today I saw a bird.",
        "Yesterday I visited the guild.",
        "Wait I can explain.",
        "First I need to rest.",
        "Officer I swear I saw it.",
        "Actually I have the map.",
        "Today I saw Chapter II.",
    ):
        payload = shield_text(pronoun_src, mode="free_html")
        assert "I" not in payload.name_map.values(), pronoun_src
        assert "I" in payload.masked_text, pronoun_src

    # Protected DB non-actor term + Roman I vs Actor name + pronoun I.
    db_skill = shield_text(
        "Slash I deals heavy damage.",
        mode="free_html",
        protected_terms=("Slash",),
    )
    assert "I" in db_skill.name_map.values()

    actor_pronoun = shield_text(
        "Aldric I think saw the guard.",
        mode="free_html",
        protected_terms=("Aldric",),
    )
    assert "I" not in actor_pronoun.name_map.values()

    # Suffixed speaker labels accepted.
    for raw, exp_prefix, exp_label in (
        ("Guard A: Hold right there.", "Guard A: ", "Guard A"),
        ("Man B: What happened here?", "Man B: ", "Man B"),
        ("Woman A: Look out!", "Woman A: ", "Woman A"),
        ("Bathing Customer A: Warm water!", "Bathing Customer A: ", "Bathing Customer A"),
        ("Customer 1: Table for two.", "Customer 1: ", "Customer 1"),
        (r"\c[1]Guard A:\c[0] Stand back!", r"\c[1]Guard A:\c[0] ", "Guard A"),
    ):
        assert extract_inline_speaker_prefix(raw) == (exp_prefix, exp_label), raw

    # Single-letter/digit or blocklisted suffixed system labels rejected.
    for rejected in (
        "A: First option",
        "I: Introduction",
        "1: Choice one",
        "Note A: Check logs.",
        "Item B: Healing herb.",
        "Rank S: Rare drop.",
        "Option A: Continue.",
        "Type B: Standard.",
        "Class A: Knight.",
        "Plan B: Retreat.",
        "Part 1: Prologue.",
        "Section A: Controls.",
    ):
        assert extract_inline_speaker_prefix(rejected) == ("", ""), rejected


def test_validator_rejects_empty_translation_body_but_allows_nonalpha_units() -> None:
    """validate_translation rejects empty/punctuation-only bodies while allowing noise units."""
    for src, dst in (
        ("I see.", "..."),
        ("I see.", "   "),
        ("Logan: Hello there.", "Logan: ..."),
        ("Legislator Carter: Wait.", "Legislator Carter: "),
        (r"\n<Logan>Wait a second.", r"\n<Logan>..."),
        (r"I have \N[1] coins.", r"\N[1]"),
        (r"\c[1]Wait!\c[0]", r"\c[1]...\c[0]"),
    ):
        res = validate_translation(src, dst, bucket="DIALOGUE")
        assert res.valid is False, (src, dst)
        assert any(iss.code == "empty_translation_body" for iss in res.issues), (src, dst, res)

    for src, dst in (
        ("...", "..."),
        (r"\N[1]!!!", r"\N[1]!!!"),
        ("123", "123"),
        ("Logan: ...", "Logan: ..."),
        ("300G", "300G"),
        ("Logan: Hello.", "Logan: Halo."),
    ):
        res = validate_translation(src, dst, bucket="DIALOGUE")
        assert res.valid is True, (src, dst, res)


def test_shield_doctor_allcaps_honorific_and_dollar_speaker_prefix() -> None:
    """Doctor honorifics, ALL-CAPS honorific lines, and \\$ speaker prefixes are protected."""
    doc_payload = shield_text("Ask Doctor Sage about the ledger.", mode="free_html")
    assert "Sage" not in doc_payload.masked_text
    assert "Sage" in doc_payload.name_map.values()
    assert "Doctor" in doc_payload.masked_text
    dummy_sage = next(k for k, v in doc_payload.name_map.items() if v == "Sage")
    assert (
        unshield_text(f"Tanya Dokter {dummy_sage} tentang buku besar itu.", doc_payload)
        == "Tanya Dokter Sage tentang buku besar itu."
    )

    # Normal lowercase verb after Doctor must NOT be locked.
    doc_verb = shield_text("Doctor said the clinic is closed.", mode="free_html")
    assert "said" not in doc_verb.name_map.values()

    # ALL-CAPS honorifics must still lock the surname/name while guarding common words.
    caps_dr = shield_text("ASK DR. VANCE!", mode="free_html")
    assert "Vance" in caps_dr.name_map.values()
    assert "Vance" not in caps_dr.masked_text
    dummy_v = next(k for k, v in caps_dr.name_map.items() if v == "Vance")
    assert unshield_text(f"Tanya dr. {dummy_v}!", caps_dr) == "TANYA DR. VANCE!"

    caps_doc = shield_text("CALL DOCTOR SAGE!", mode="free_html")
    assert any(v.lower() == "sage" for v in caps_doc.name_map.values())
    assert "sage" not in caps_doc.masked_text.lower()
    dummy_cs = next(k for k, v in caps_doc.name_map.items() if v.lower() == "sage")
    assert unshield_text(f"Panggil dokter {dummy_cs}!", caps_doc) == "PANGGIL DOKTER SAGE!"

    caps_common = shield_text("DR. PLEASE HELP!", mode="free_html")
    assert "please" not in {v.lower() for v in caps_common.name_map.values()}
    caps_stops = shield_text("MR. AND MRS. VANCE! DOCTOR IS HERE!", mode="free_html")
    locked_lower = {v.lower() for v in caps_stops.name_map.values()}
    assert "and" not in locked_lower
    assert "is" not in locked_lower
    assert "vance" in locked_lower

    # Optional \$ escape directly before inline speaker label (still bounded to 1-3 words).
    assert extract_inline_speaker_prefix(r"\$Street Doctor: Stay calm.") == (
        r"\$Street Doctor: ",
        "Street Doctor",
    )
    assert extract_inline_speaker_prefix(r"\c[1]\$Street Doctor:\c[0] Wait.") == (
        r"\c[1]\$Street Doctor:\c[0] ",
        "Street Doctor",
    )
    assert extract_inline_speaker_prefix(r"\$Too Many Capitalized Words Here: Hi.") == ("", "")


def test_validator_detects_internal_tag_leaks_and_unexpected_angle_tags() -> None:
    """Reject leaked AI/HTML placeholders and invented tags while allowing MV escapes and math."""
    internal_leak_cases = (
        ("Visit the guild hall.", "Kunjungi <T0>."),
        ("Inspector Bramwell: Follow me.", "<T0:Inspector Bramwell>: Ikuti aku."),
        ("Visit the Sun Gallery.", "Kunjungi <T*Sun Gallery>."),
        ("Use Iron Gauntlet now!", "Gunakan <T*>Iron Gauntlet</T*> sekarang!"),
        ("Use Iron Gauntlet now!", "Gunakan Iron Gauntlet</T*> sekarang!"),
        ("Hello traveler.", "Halo <N1>."),
        ("Watch out!", "<C2>Awas!"),
        ("Talk to the guard.", "Bicara pada <T0"),
        ("Visit the gallery.", "Kunjungi <T*Art"),
        ("Watch out!", "Awas! <N1"),
        ("Check value.", "Periksa <V2"),
        ("Watch out!", "Awas! < T* >"),
        ("Watch out!", "Awas! < N1 >"),
        ("Strong blow!", '<b id="1">Pukulan kuat!</b>'),
        ("Take the potion.", 'Ambil ramuan <x id="2"/>.'),
    )
    for src, dst in internal_leak_cases:
        res = validate_translation(src, dst, bucket="DIALOGUE")
        assert res.valid is False, (src, dst)
        codes = {iss.code for iss in res.issues}
        assert "internal_tag_leak" in codes, (src, dst, res)
        assert "unexpected_angle_tag" not in codes, (src, dst, res)
        assert all(iss.layer == 1 for iss in res.issues if iss.code == "internal_tag_leak")

    unexpected_angle_cases = (
        ("Talk to the hero.", "Bicara pada <hero>pahlawan</hero>."),
        ("Open the chest.", 'Buka <span class="item">peti</span>.'),
        ("Read the notice.", "Baca <note>catatan</note>."),
        ("Beware of traps.", "Waspada <em>jebakan</em>."),
    )
    for src, dst in unexpected_angle_cases:
        res = validate_translation(src, dst, bucket="DIALOGUE")
        assert res.valid is False, (src, dst)
        codes = {iss.code for iss in res.issues}
        assert "unexpected_angle_tag" in codes, (src, dst, res)
        assert "internal_tag_leak" not in codes, (src, dst, res)
        assert all(iss.layer == 1 for iss in res.issues if iss.code == "unexpected_angle_tag")

    allowed_cases = (
        (
            "<b>Caution!</b> <WordWrap>Line one<br>Line two</WordWrap>",
            "<b>Hati-hati!</b> <WordWrap>Baris satu<br>Baris dua</WordWrap>",
        ),
        (r"\n<Elena><Help>Check status.", r"\n<Elena><Help>Periksa status."),
        ("Ensure x < 5 and y > 3.", "Pastikan x < 5 dan y > 3."),
        ("Check x < T1 > 0.", "Periksa x < T1 > 0."),
        ("Ensure a < b and c > d.", "Pastikan a < b dan c > d."),
        ("I <3 this village!", "Aku <3 desa ini!"),
        ("Cost < 100G > 50G", "Biaya < 100G > 50G"),
        ("HP < 50% and MP > 10", "HP < 50% dan MP > 10"),
        ("Press <Action> to continue.", "Tekan <Action> untuk lanjut."),
        ("Literal <T0> token in source.", "Token <T0> literal di sumber."),
        (r"Press <\C[2]Confirm\C[0]> now.", r"Tekan <\C[2]Konfirmasi\C[0]> sekarang."),
    )
    for src, dst in allowed_cases:
        res = validate_translation(src, dst, bucket="DIALOGUE")
        assert res.valid is True, (src, dst, res)

    # Choice conditions containing `<` remain valid ESCAPE_CHOICE_COND tokens.
    res_choice_lt = validate_translation(
        "if(v[1] < 5)Attack", "if(v[1] < 5)Serang", bucket="CHOICE"
    )
    assert res_choice_lt.valid is True, res_choice_lt

    # Combined internal and invented angle tags report both layer-1 codes cleanly.
    res_both = validate_translation("Hello hero.", "Halo <T0> <hero>pahlawan</hero>.")
    assert {iss.code for iss in res_both.issues} == {"internal_tag_leak", "unexpected_angle_tag"}

    # validate_batch quarantines units with leaked tags.
    profile = inspect_project(FIXTURE_ROOT)
    parsed = extract_project(profile)
    eligible = [u for u in parsed.units if not u.protected_logic and not u.unsupported]
    candidates = {u.unit_id: u.source_text for u in eligible}
    target_unit = eligible[0]
    candidates[target_unit.unit_id] = f"{target_unit.source_text} <T0:Leaked>"
    batch_report = validate_batch(parsed, candidates)
    assert batch_report.total_quarantined == 1
    assert batch_report.quarantined_units[0].unit_id == target_unit.unit_id
    assert any(iss.code == "internal_tag_leak" for iss in batch_report.quarantined_units[0].issues)


def test_common_english_skill_state_map_terms_not_locked_while_classes_protected() -> None:
    """Common EN words in Skills/States/MapInfos must not auto-lock, unlike Classes/proper nouns."""
    from lokarpg.core.models import DatabaseTerms
    from lokarpg.core.shield import is_common_english_term

    common_words = (
        "wait",
        "outside",
        "inside",
        "confusion",
        "escape",
        "guard",
        "sleep",
        "hard",
        "easy",
        "normal",
        "exit",
    )
    for word in common_words:
        assert is_common_english_term(word) is True, word

    db = DatabaseTerms(
        terms_by_table={
            "Actors": ("Aldric",),
            "Classes": ("Paladin",),
            "Skills": ("Wait", "Escape", "Guard", "Silver Slash"),
            "States": ("Confusion", "Sleep"),
            "MapInfos": ("Outside", "Inside", "Exit", "Hard", "Easy", "Normal", "Crystal Cave"),
        },
        protected_terms=frozenset({"Aldric", "Paladin", "Silver Slash", "Crystal Cave"}),
    )
    shielded = set(collect_shield_terms(db))
    assert {"Paladin", "Crystal Cave"} <= shielded
    assert "Silver Slash" not in shielded
    for w in common_words:
        assert w.capitalize() not in shielded

    payload = shield_text(
        "Wait outside or escape inside before Paladin casts Silver Slash!",
        mode="free_plain",
        protected_terms=collect_shield_terms(db),
    )
    assert "Wait" in payload.masked_text
    assert "outside" in payload.masked_text
    assert "escape" in payload.masked_text
    assert "inside" in payload.masked_text
    assert "Paladin" not in payload.masked_text
    assert "Silver Slash" in payload.masked_text


def test_bare_c_color_reset_and_toggle_style_roundtrip() -> None:
    """Bare \\C resets color without shadowing VisuMZ/letters; \\fi...\\fi toggles cleanly."""
    from lokarpg.core.shield import tokenize_mv_escapes
    from lokarpg.l10n.en_id.postedit import PostEditor, _is_zero_width_prefix_code

    tokens = tokenize_mv_escapes(r"\C[18]NOT\C!")
    assert [(t.kind, t.raw, t.code_key) for t in tokens] == [
        ("ESCAPE_COLOR", r"\C[18]", r"\c[18]"),
        ("TEXT", "NOT", ""),
        ("ESCAPE_COLOR", r"\C", r"\c"),
        ("TEXT", "!", ""),
    ]

    # Must not match when followed by a word character (\Cernah) or shadow VisuMZ tags.
    word_tokens = tokenize_mv_escapes(r"\C[18]P\Cernah")
    assert [t.kind for t in word_tokens] == ["ESCAPE_COLOR", "TEXT"]
    assert word_tokens[1].raw == r"P\Cernah"

    visu_tokens = tokenize_mv_escapes(r"\CenterPicture<1> \Class[2]")
    assert all(t.code_key != r"\c" for t in visu_tokens)

    # Round-trip bare \C across all shield modes.
    for mode in ("ai", "free_html", "free_plain"):
        payload = shield_text(r"\C[18]NOT\C!", mode=mode)
        if mode == "free_html":
            assert '<b id="' in payload.masked_text
            assert "</b>" in payload.masked_text
        restored = unshield_text(payload.masked_text, payload)
        assert restored == r"\C[18]NOT\C!"

    # Round-trip toggle \fi...\fi and \fb...\fb across all shield modes.
    for src, expected_tag in ((r"\fi word\fi", "i"), (r"\fb bold\fb", "strong")):
        for mode in ("ai", "free_html", "free_plain"):
            payload = shield_text(src, mode=mode)
            if mode == "free_html":
                assert f'<{expected_tag} id="' in payload.masked_text
                assert f"</{expected_tag}>" in payload.masked_text
            assert unshield_text(payload.masked_text, payload) == src

    # Unclosed \fi and crossing \fb inside \fi must fall back to void tags in free_html.
    unclosed = shield_text(r"\fi still italic", mode="free_html")
    assert '<x id="' in unclosed.masked_text
    assert "<i " not in unclosed.masked_text
    assert unshield_text(unclosed.masked_text, unclosed) == r"\fi still italic"

    crossing = shield_text(r"\fi one \fb two\fi", mode="free_html")
    assert "<i " not in crossing.masked_text
    assert unshield_text(crossing.masked_text, crossing) == r"\fi one \fb two\fi"

    # PostEditor must treat bare \C as reset, not opening color prefix.
    assert _is_zero_width_prefix_code(r"\C") is False
    assert _is_zero_width_prefix_code(r"\c") is False
    editor = PostEditor()
    edited = editor.postedit(r"\C[2]halo,\C dunia", source_text=r"\C[2]hello,\C world")
    assert edited == r"\C[2]Halo,\C dunia"


def test_validator_midword_closing_tag_rules() -> None:
    """Mid-word closing tags reject broken splits while allowing valid clitics & source parity."""
    # Undelimited \C splitting a word is always rejected (even before Indonesian clitic 'mu').
    res_cernah = validate_translation(r"\C[18]NOT\C", r"\C[18]P\Cernah")
    assert not res_cernah.valid
    assert any(iss.code == "midword_closing_tag" for iss in res_cernah.issues)

    res_cmu = validate_translation(r"\C[2]Potion\C", r"\C[2]Ramuan\Cmu")
    assert not res_cmu.valid
    assert any(iss.code == "midword_closing_tag" for iss in res_cmu.issues)

    # Delimited \C[0] splitting a non-clitic word is rejected.
    res_c0_split = validate_translation(r"\C[18]NOT\C[0]", r"\C[18]P\C[0]ernah")
    assert not res_c0_split.valid
    assert any(iss.code == "midword_closing_tag" for iss in res_c0_split.issues)

    # Delimited \C[0] followed by valid Indonesian clitic passes.
    res_c0_clitic = validate_translation(r"\C[2]Potion\C[0]", r"\C[2]Ramuan\C[0]mu")
    assert res_c0_clitic.valid, res_c0_clitic.issues

    # Source parity: when source itself splits a word, target split is allowed.
    res_parity = validate_translation(r"\C[2]Super\C[0]hero", r"\C[2]Super\C[0]hero")
    assert res_parity.valid, res_parity.issues


def test_descriptive_multiword_items_and_rooms_not_auto_locked() -> None:
    """Descriptive multi-word items/rooms stay translatable while proper nouns stay locked."""
    from lokarpg.core.models import DatabaseTerms
    from lokarpg.core.shield import is_common_english_term

    for phrase in (
        "Empty Plate",
        "Mentor's Letter",
        "Bonus Room",
        "My Diary",
        "Easy Puzzle Medal",
        "Normal Puzzle Medal",
        "Hard Puzzle Medal",
    ):
        assert is_common_english_term(phrase) is True, phrase

    for proper in ("Planet Popstar", "Velo", "Heru-Isim", "Crystal Cave", "Red Potion"):
        assert is_common_english_term(proper) is False, proper

    db = DatabaseTerms(
        terms_by_table={
            "Items": ("Empty Plate", "Mentor's Letter", "My Diary", "Easy Puzzle Medal"),
            "MapInfos": ("Bonus Room", "Planet Popstar"),
            "Actors": ("Velo", "Heru-Isim"),
        },
        protected_terms=frozenset({"Planet Popstar", "Velo", "Heru-Isim"}),
    )
    shielded = set(collect_shield_terms(db))
    assert "Planet Popstar" in shielded
    for phrase in ("Empty Plate", "Mentor's Letter", "My Diary", "Easy Puzzle Medal", "Bonus Room"):
        assert phrase not in shielded


def test_free_html_style_toggle_preserves_boundary_spaces_after_mt() -> None:
    """Boundary spaces inside \fi...\fi survive when MT strips or shifts inner spaces."""
    # Case 1: Leading space after opening \fi moved outside by MT or dropped completely.
    p1 = shield_text(r"Don't I look\fi adorable\fi", mode="free_html")
    assert ' <i id="0">adorable</i>' in p1.masked_text
    assert unshield_text(r'Bukankah aku terlihat <i id="0">menggemaskan</i>', p1) == (
        r"Bukankah aku terlihat\fi menggemaskan\fi"
    )
    assert unshield_text(r'Bukankah aku terlihat<i id="0">menggemaskan</i>', p1) == (
        r"Bukankah aku terlihat\fi menggemaskan\fi"
    )

    # Case 2: Start-of-line \fi Especially\fi where MT strips leading space completely.
    p2 = shield_text(r"\fi Especially\fi", mode="free_html")
    assert unshield_text(r'<i id="0">Apalagi</i>', p2) == r"\fi Apalagi\fi"

    # Case 3: Trailing space before closing \fi moved outside or dropped by MT.
    p3 = shield_text(r"\fihello \fiworld", mode="free_html")
    assert unshield_text(r'<i id="0">halo</i> dunia', p3) == r"\fihalo \fidunia"
    assert unshield_text(r'<i id="0">halo</i>dunia', p3) == r"\fihalo \fidunia"


def test_qa_midword_truncation_detection() -> None:
    """QA flags mid-word hyphen truncation unless source also ends with dash/ellipsis/tilde."""
    from lokarpg.core.models import TextUnit
    from lokarpg.core.qa import check_unit_qa

    unit_en = TextUnit(
        unit_id="u_trunc_1",
        file_name="Map001.json",
        bucket="DIALOGUE",
        source_text="He is a human boy",
        location="dialogue",
    )
    issues = check_unit_qa(
        unit_en,
        r"...anak laki-laki manusia se-\^",
        force_no_lingua=True,
        only_codes={"qa_midword_truncation"},
    )
    assert len(issues) == 1
    assert issues[0].code == "qa_midword_truncation"
    assert issues[0].severity == "error"

    # Quoted truncation also caught.
    issues_quoted = check_unit_qa(
        unit_en,
        '"Dia anak manusia se-"',
        force_no_lingua=True,
        only_codes={"qa_midword_truncation"},
    )
    assert len(issues_quoted) == 1
    assert issues_quoted[0].code == "qa_midword_truncation"

    # Source ending with explicit dash/em-dash/en-dash/double-dash must NOT be flagged.
    for src in ("Wait-", "Wait—", "Wait–", "Wait--"):
        u = TextUnit(
            unit_id="u_ok",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text=src,
            location="dialogue",
        )
        ok_issues = check_unit_qa(
            u,
            "Tunggu-",
            force_no_lingua=True,
            only_codes={"qa_midword_truncation"},
        )
        assert ok_issues == [], f"Unexpected flag for source {src!r}: {ok_issues}"

    # Hotfix D4: Source ending with ellipsis or tilde does NOT excuse mid-word hyphen truncation.
    for src in ("He is a human...", "He is a human…", "He is a human~"):
        u_el = TextUnit(
            unit_id="u_d4_el",
            file_name="Map001.json",
            bucket="DIALOGUE",
            source_text=src,
            location="dialogue",
        )
        for bad_dst in ("…manusia se-", "…manusia se-...", "…manusia se-…"):
            flagged = check_unit_qa(
                u_el,
                bad_dst,
                force_no_lingua=True,
                only_codes={"qa_midword_truncation"},
            )
            assert len(flagged) == 1, f"Expected truncation flag for {src!r} -> {bad_dst!r}"
            assert flagged[0].code == "qa_midword_truncation"


def test_hotfix_d3_validator_pause_zone_and_midword_guards() -> None:
    """Hotfix D3: 3-zone pause shift detection (LEADING/INTERIOR/TRAILING) & mid-word pause."""
    # Shifting an interior/trailing pause to LEADING must fail Layer 3.
    res_shift = validate_translation(r"Yeah,\. that's true...", r"\.Iya, itu benar...")
    assert not res_shift.valid
    assert any(iss.layer == 3 and iss.code == "pause_shifted_to_start" for iss in res_shift.issues)

    # Leading namebox, inline speaker prefix, and zero-width setup codes are ignored for LEADING.
    res_nb = validate_translation(r"\n<Alice>Yeah,\. right.", r"\n<Alice>\.Iya, benar.")
    assert not res_nb.valid
    assert any(iss.code == "pause_shifted_to_start" for iss in res_nb.issues)

    res_sp = validate_translation(r"Alice: Wait,\| what?", r"Alice: \|Tunggu, apa?")
    assert not res_sp.valid
    assert any(iss.code == "pause_shifted_to_start" for iss in res_sp.issues)

    res_setup = validate_translation(r"\C[2]Hello,\! friend.", r"\C[2]\!Halo, teman.")
    assert not res_setup.valid
    assert any(iss.code == "pause_shifted_to_start" for iss in res_setup.issues)

    # Source that genuinely starts with a pause (with or without setup codes) is allowed.
    assert validate_translation(r"\.Wait...", r"\.Tunggu...").valid
    assert validate_translation(r"\C[1]\.Wait...", r"\C[1]\.Tunggu...").valid

    # Reasonable EN->ID clause reordering keeping pause in INTERIOR or TRAILING is allowed.
    assert validate_translation(r"Wait,\. really?", r"Beneran,\. tunggu dulu?").valid
    assert validate_translation(r"Wait,\. really?", r"Beneran nih?\. ").valid

    # Mid-word pause between word characters must fail Layer 3.
    res_mid = validate_translation(r"Yeah,\. true.", r"Iya, be\.nar.")
    assert not res_mid.valid
    assert any(iss.layer == 3 and iss.code == "pause_mid_word" for iss in res_mid.issues)

    res_mid_pipe = validate_translation(r"Wait\| now", r"Tung\|gu sekarang")
    assert not res_mid_pipe.valid
    assert any(iss.code == "pause_mid_word" for iss in res_mid_pipe.issues)

    # Source parity: if source already has mid-word pause, matching count is allowed.
    assert validate_translation(r"be\.nar", r"be\.nar").valid


def test_hybrid_validator_rejects_midword_fi_fb_clitic_and_preserves_parity() -> None:
    """Mid-word \\fi/\\fb splits (e.g. favorit\\fimu) fail midword_closing_tag unless in source."""
    res_clitic_fi = validate_translation(
        r"tell me\fi your\fi favorite snacks",
        r"camilan\fi favorit\fimu..!",
    )
    assert not res_clitic_fi.valid
    assert any(iss.code == "midword_closing_tag" for iss in res_clitic_fi.issues)

    res_clitic_fb = validate_translation(
        r"tell me\fb your\fb favorite snacks",
        r"camilan\fb favorit\fbmu..!",
    )
    assert not res_clitic_fb.valid
    assert any(iss.code == "midword_closing_tag" for iss in res_clitic_fb.issues)

    res_split = validate_translation(r"word\fi test", r"ka\fita coba")
    assert not res_split.valid
    assert any(iss.code == "midword_closing_tag" for iss in res_split.issues)

    # Normal space-delimited style toggles (including trailing space) stay valid.
    assert validate_translation(
        r"where\fi are\fi you from?", r"\fi kamu\fi berasal dari mana?"
    ).valid
    assert validate_translation(r"where\fi are\fi you from?", r"Dari mana\fi asalmu\fi?").valid

    # Source parity: if source already has mid-word \fi/\fb, matching count is allowed.
    assert validate_translation(r"be\finar", r"be\finar").valid
    assert validate_translation(r"te\fbbal", r"te\fbbal").valid


def test_hybrid_ai_unshield_restores_fi_fb_boundary_spaces() -> None:
    """mode='ai' deterministically restores lost boundary spaces around \\fi/\\fb cleanly."""
    p_barrier = shield_text(r"\fi barrier\fi", mode="ai")
    assert unshield_text("<Y1>penghalang<Y2>", p_barrier) == r"\fi penghalang\fi"

    p_where = shield_text(r"where\fi are\fi you from?", mode="ai")
    assert unshield_text("<Y1>dari mana<Y2>kamu berasal?", p_where) == (
        r"\fi dari mana\fi kamu berasal?"
    )
    # Must NOT insert space before punctuation like '?'
    assert unshield_text("Kamu berasal <Y1>dari mana<Y2>?", p_where) == (
        r"Kamu berasal\fi dari mana\fi?"
    )

    p_bold = shield_text(r"\fb bold\fb notice", mode="ai")
    assert unshield_text("<Y1>tebal<Y2>peringatan", p_bold) == r"\fb tebal\fb peringatan"

    # Source without spaces keeps unspaced output.
    p_tight = shield_text(r"\fibarrier\fi", mode="ai")
    assert unshield_text("<Y1>penghalang<Y2>", p_tight) == r"\fipenghalang\fi"

    # True mid-word clitic bug ('favorit<Y2>mu') stays intact so validator rejects it.
    p_clitic = shield_text(r"tell me\fi your\fi favorite snacks", mode="ai")
    unshielded_clitic = unshield_text("camilan<Y1> favorit<Y2>mu..!", p_clitic)
    assert unshielded_clitic == r"camilan\fi favorit\fimu..!"
    assert any(
        iss.code == "midword_closing_tag"
        for iss in validate_translation(
            p_clitic.normalization.normalized_body, unshielded_clitic
        ).issues
    )


def test_restore_normalization_deduplicates_ellipsis_inside_outer_closers() -> None:
    """Ellipsis inside closing quotes/brackets/escapes deduplicates before outer dot restore."""
    st_quote = normalize_for_translation('"Dad"...')
    assert restore_normalization('"ayah..."', st_quote) == '"ayah"...'

    st_single_q = normalize_for_translation("'Wait'...")
    assert restore_normalization("'Tunggu...'", st_single_q) == "'Tunggu'..."

    st_curly_q = normalize_for_translation("”Wait”...")
    assert restore_normalization("”Tunggu…”", st_curly_q) == "”Tunggu”..."

    st_paren = normalize_for_translation("(Wait)...")
    assert restore_normalization("(Tunggu...)", st_paren) == "(Tunggu)..."

    st_bracket = normalize_for_translation("[Wait]...")
    assert restore_normalization("[Tunggu...]", st_bracket) == "[Tunggu]..."

    st_color_bare = normalize_for_translation(r"\C[17]Milky Way\C...")
    assert restore_normalization(r"\C[17]Bima Sakti...\C", st_color_bare) == (
        r"\C[17]Bima Sakti\C..."
    )

    st_color_zero = normalize_for_translation(r"\C[2]Crystal\C[0]...")
    assert restore_normalization(r"\C[2]Kristal...\C[0]", st_color_zero) == (
        r"\C[2]Kristal\C[0]..."
    )

    st_style = normalize_for_translation(r"\fiWait\fi...")
    assert restore_normalization(r"\fiTunggu...\fi", st_style) == r"\fiTunggu\fi..."
    assert restore_normalization(
        r"\fbTunggu...\fr", normalize_for_translation(r"\fbWait\fr...")
    ) == (r"\fbTunggu\fr...")

    # Preserve genuine abbreviations and 6-dot vocalization ornaments.
    assert restore_normalization('"Dr."', normalize_for_translation('"Dr."...')) == '"Dr."...'
    assert restore_normalization("Ugh...", normalize_for_translation("Ugh......")) == "Ugh......"


def test_free_html_trims_spurious_outer_spaces_at_quotes_and_punct_without_word_glue() -> None:
    """Trim MT-inserted outer spaces at quotes/brackets/punct when source had no outer space."""
    from lokarpg.core.shield import _restore_void_tags_with_spacing

    # Paired color tag inside quotes (had_before=False, had_after=False).
    p_quote = shield_text(r'"\C[17]Milky Way\C"?', mode="free_html")
    assert unshield_text(r'" <b id="0">Bima Sakti</b> "?', p_quote) == r'"\C[17]Bima Sakti\C"?'

    # Paired color tag inside parentheses & before exclamation mark.
    p_paren = shield_text(r"(\C[17]Milky Way\C)!", mode="free_html")
    assert unshield_text(r'( <b id="0">Bima Sakti</b> )!', p_paren) == r"(\C[17]Bima Sakti\C)!"

    # Unpaired / void color tags inside quotes.
    void_out = _restore_void_tags_with_spacing(
        r'" <x id="0"/>Bima Sakti<x id="1"/> "?',
        {"0": r"\C[17]", "1": r"\C"},
        {"0": (False, False), "1": (False, False)},
    )
    assert void_out == r'"\C[17]Bima Sakti\C"?'

    # Start-of-string leading space and trailing punctuation space on void tag.
    void_lead = _restore_void_tags_with_spacing(
        r' <x id="0"/>Bima Sakti<x id="1"/> !',
        {"0": r"\C[17]", "1": r"\C[0]"},
        {"0": (False, False), "1": (False, False)},
    )
    assert void_lead == r"\C[17]Bima Sakti\C[0]!"

    # Word reordering before/after tag with had_before=False/had_after=False must NOT glue words.
    p_reorder = shield_text(r"\C[17]Red Potion\C", mode="free_html")
    assert unshield_text(r'Minuman <b id="0">Ramuan Merah</b> itu', p_reorder) == (
        r"Minuman \C[17]Ramuan Merah\C itu"
    )

    # Existing had_before=True / had_after=True spacing and \fi...\fi spacing stay intact.
    p_normal = shield_text(r"Look at \C[17]Milky Way\C now!", mode="free_html")
    assert unshield_text(r'Lihat<b id="0">Bima Sakti</b>sekarang!', p_normal) == (
        r"Lihat \C[17]Bima Sakti\C sekarang!"
    )


def test_strip_stutters_recognizes_english_contractions() -> None:
    """Contracted English stutters (I-I'm, I-I'll, I-I've, I-I'd, W-We're) strip cleanly."""
    cases = [
        ("I-I'm sorry!", "I'm sorry!", "Aku minta maaf!", "A-aku minta maaf!"),
        ("I-I'll go.", "I'll go.", "Aku akan pergi.", "A-aku akan pergi."),
        ("I-I've tried.", "I've tried.", "Aku sudah coba.", "A-aku sudah coba."),
        ("I-I'd run.", "I'd run.", "Aku mau lari.", "A-aku mau lari."),
        ("W-We're fine.", "We're fine.", "Kita baik-baik saja.", "K-kita baik-baik saja."),
    ]
    for src, expected_body, mt_id, expected_restored in cases:
        state = normalize_for_translation(src)
        assert state.normalized_body == expected_body, src
        assert len(state.stutters) == 1, src
        assert restore_normalization(mt_id, state) == expected_restored, src


def test_ai_color_tag_stray_trailing_space_guard() -> None:
    """Remove stray single LLM-inserted space after \\C[n] when source had none."""
    # Source has NO space after \C[2]: stray single space before word must be stripped.
    p_tight = shield_text(r"Use \C[2]Fireball\C[0] now!", mode="ai")
    assert p_tight.masked_text == "Use <C1>Fireball<C2> now!"
    assert (
        unshield_text("Gunakan <C1> Bola Api<C2> sekarang!", p_tight)
        == r"Gunakan \C[2]Bola Api\C[0] sekarang!"
    )

    # Source HAS a space after \C[2]: space must be preserved.
    p_spaced = shield_text(r"Use \C[2] Fireball\C[0] now!", mode="ai")
    assert (
        unshield_text("Gunakan <C1> Bola Api<C2> sekarang!", p_spaced)
        == r"Gunakan \C[2] Bola Api\C[0] sekarang!"
    )

    # Color at start of line with no trailing space in source.
    p_lead = shield_text(r"\C[17]Milky Way\C", mode="ai")
    assert unshield_text("<C1> Bima Sakti<C2>", p_lead) == r"\C[17]Bima Sakti\C"


def test_common_picturebook_and_celestial_body_not_auto_locked() -> None:
    """Common Picturebook and celestial body are skipped while proper nouns stay protected."""
    from lokarpg.core.models import DatabaseTerms
    from lokarpg.core.shield import is_common_english_term

    for phrase in ("Picturebook", "celestial body", "Celestial Body"):
        assert is_common_english_term(phrase) is True, phrase

    for proper in ("Planet Popstar", "Velo", "Heru-Isim"):
        assert is_common_english_term(proper) is False, proper

    db = DatabaseTerms(
        terms_by_table={
            "Items": ("Picturebook", "Easy Puzzle Medal"),
            "MapInfos": ("Planet Popstar",),
            "Actors": ("Velo", "Heru-Isim"),
        },
        protected_terms=frozenset({"Planet Popstar", "Velo", "Heru-Isim"}),
    )
    shielded = set(collect_shield_terms(db))
    assert "Planet Popstar" in shielded
    assert "Picturebook" not in shielded
    assert "Easy Puzzle Medal" not in shielded


def test_validator_detects_dangling_opening_color_tag_with_valid_exceptions() -> None:
    """Flag non-zero \\C[k] without visible text after it while keeping valid resets/sources."""
    from lokarpg.core.shield import tokenize_mv_escapes
    from lokarpg.core.validator import _count_dangling_opening_color_tags, validate_translation

    assert _count_dangling_opening_color_tags(tokenize_mv_escapes(r"Velo! \C[17]")) == 1
    assert _count_dangling_opening_color_tags(tokenize_mv_escapes(r"Velo!\C[17]\C[0]")) == 1
    assert _count_dangling_opening_color_tags(tokenize_mv_escapes(r"Velo! \C[0]")) == 0
    assert _count_dangling_opening_color_tags(tokenize_mv_escapes(r"Halo \C[17]\N[1]")) == 0

    bad_end = validate_translation(
        r"Got \C[17]Velo's Diary!",
        r"Mendapatkan Buku Harian Velo! \C[17]",
        bucket="DIALOGUE",
    )
    assert not bad_end.valid
    assert any(iss.layer == 2 and iss.code == "dangling_color_tag" for iss in bad_end.issues)
    assert any(r"\C[17]" in iss.message for iss in bad_end.issues)

    bad_empty_pair = validate_translation(
        r"Got \C[17]Velo's Diary\C[0]!",
        r"Mendapatkan Buku Harian Velo!\C[17]\C[0]",
        bucket="DIALOGUE",
    )
    assert not bad_empty_pair.valid
    assert any(iss.code == "dangling_color_tag" for iss in bad_empty_pair.issues)

    # Valid exceptions: \C[0]/\C reset at end, \C[17]\N[1], and dangling \C[17] already in source.
    assert validate_translation(
        r"Got \C[17]Velo's Diary\C[0]!",
        r"Mendapatkan Buku Harian \C[17]Velo!\C[0]",
        bucket="DIALOGUE",
    ).valid
    assert validate_translation(
        r"Look at \C[17]\N[1]",
        r"Lihat \C[17]\N[1]",
        bucket="DIALOGUE",
    ).valid
    assert validate_translation(
        r"Next box: \C[17]",
        r"Kotak berikut: \C[17]",
        bucket="DIALOGUE",
    ).valid


def test_leading_namebox_space_preserved_without_doubling() -> None:
    """Preserve single space after \\n<[ NAME ]> without doubling or adding missing space."""
    from lokarpg.core.shield import normalize_for_translation, restore_normalization

    spaced_state = normalize_for_translation(r"\n<[ ELENA ]> Wilkershire's office.")
    assert spaced_state.leading_namebox == r"\n<[ ELENA ]>"
    assert spaced_state.leading_namebox_space == " "
    assert spaced_state.normalized_body == "Wilkershire's office."
    assert restore_normalization("Kantor Wilkershire.", spaced_state) == (
        r"\n<[ ELENA ]> Kantor Wilkershire."
    )
    assert restore_normalization(" Kantor Wilkershire.", spaced_state) == (
        r"\n<[ ELENA ]> Kantor Wilkershire."
    )

    payload_spaced = shield_text(r"\n<[ ELENA ]> Hello there!", mode="free_html")
    assert unshield_text("Halo di sana!", payload_spaced) == r"\n<[ ELENA ]> Halo di sana!"

    tight_state = normalize_for_translation(r"\n<[ELENA]>Hello")
    assert tight_state.leading_namebox == r"\n<[ELENA]>"
    assert tight_state.leading_namebox_space == ""
    assert tight_state.normalized_body == "Hello"
    assert restore_normalization("Halo", tight_state) == r"\n<[ELENA]>Halo"
    assert restore_normalization(" Halo", tight_state) == r"\n<[ELENA]>Halo"


def test_bracket_speaker_prefix_protection_and_blocklist_guards() -> None:
    """Protect [ NAME ] and [ ??? ] speaker prefixes in DIALOGUE without catching UI tags."""
    from lokarpg.core.shield import normalize_for_translation, restore_normalization

    elena_state = normalize_for_translation("[ ELENA ] The first book.", bucket="DIALOGUE")
    assert elena_state.leading_speaker_prefix == "[ ELENA ] "
    assert elena_state.normalized_body == "The first book."
    assert restore_normalization("Buku pertama.", elena_state) == "[ ELENA ] Buku pertama."

    mystery_state = normalize_for_translation("[ ??? ] That is not for you.", bucket="DIALOGUE")
    assert mystery_state.leading_speaker_prefix == "[ ??? ] "
    assert mystery_state.normalized_body == "That is not for you."
    assert restore_normalization("Itu bukan urusan kamu.", mystery_state) == (
        "[ ??? ] Itu bukan urusan kamu."
    )

    multi_state = normalize_for_translation("[ MARCUS VANCE ] Hold on.", bucket="DIALOGUE")
    assert multi_state.leading_speaker_prefix == "[ MARCUS VANCE ] "
    assert multi_state.normalized_body == "Hold on."

    honorific_state = normalize_for_translation("[ Mr. Vance ] Hold on.", bucket="DIALOGUE")
    assert honorific_state.leading_speaker_prefix == "[ Mr. Vance ] "
    assert honorific_state.normalized_body == "Hold on."

    combined_state = normalize_for_translation(
        r"\n<[ ELENA ]> [ MARCUS ] Watch out!", bucket="DIALOGUE"
    )
    assert combined_state.leading_namebox == r"\n<[ ELENA ]>"
    assert combined_state.leading_namebox_space == " "
    assert combined_state.leading_speaker_prefix == "[ MARCUS ] "
    assert restore_normalization("Awas!", combined_state) == r"\n<[ ELENA ]> [ MARCUS ] Awas!"

    # Ignore UI tags, non-dialogue buckets, lowercase notes, stats, and 1-letter prompts.
    for non_speaker in (
        "[ WARNING ] Low battery.",
        "[ SYSTEM ] Game saved.",
        "[ NOTE ] Check the drawer.",
        "[ ITEM ] Found a Potion.",
        "[ OK ] Continue.",
        "[whispering] Be quiet.",
        "[ +10 ATK ] Sword Slash.",
        "[ 1/4 ] Page one.",
        "[A] Confirm.",
        "[ ELENA ] 123",
    ):
        st = normalize_for_translation(non_speaker, bucket="DIALOGUE")
        assert st.leading_speaker_prefix == "", non_speaker

    non_dialogue = normalize_for_translation("[ ELENA ] Open menu", bucket="UI_MENU")
    assert non_dialogue.leading_speaker_prefix == ""

    from lokarpg.core.shield import is_expressive_vocalization

    assert is_expressive_vocalization(r"\n<[ ELENA ]> [ MARCUS ] Ngh...") is True


def test_validator_detects_leaked_face_tags() -> None:
    """Validator flags [face:...] leaked in translation when absent from source."""
    bad = validate_translation(
        "[ MARCUS ] Oh, that makes sense!",
        "[face:Actor2_4] [ MARCUS ] Oh, masuk akal juga!",
        bucket="DIALOGUE",
    )
    assert not bad.valid
    assert any(iss.layer == 1 and iss.code == "internal_tag_leak" for iss in bad.issues)

    bad_upper = validate_translation(
        "Hello there!",
        "[FACE:Actor1_0] Halo di sana!",
        bucket="DIALOGUE",
    )
    assert not bad_upper.valid
    assert any(iss.code == "internal_tag_leak" for iss in bad_upper.issues)

    # Allowed if source itself contained the exact [face:...] tag.
    ok_src = validate_translation(
        "[face:Actor2_4] Hello there!",
        "[face:Actor2_4] Halo di sana!",
        bucket="DIALOGUE",
    )
    assert ok_src.valid


def test_shake_escape_protection_and_g_word_boundary() -> None:
    """Protect \\Shake (including glued \\ShakeA) and prevent \\g/\\G from matching prose words."""
    toks_spaced = tokenize_mv_escapes(r"\Shake O-Oh my God!")
    assert [(t.kind, t.raw) for t in toks_spaced] == [
        ("ESCAPE_YANFLY", r"\Shake"),
        ("TEXT", " O-Oh my God!"),
    ]

    toks_glued = tokenize_mv_escapes(r"\ShakeA skeleton?")
    assert [(t.kind, t.raw) for t in toks_glued] == [
        ("ESCAPE_YANFLY", r"\Shake"),
        ("TEXT", "A skeleton?"),
    ]

    toks_word = tokenize_mv_escapes(r"\Shaken to the core.")
    assert [(t.kind, t.raw) for t in toks_word] == [("TEXT", r"\Shaken to the core.")]

    toks_g = tokenize_mv_escapes(r"\Goyang terus! 100\G")
    assert [(t.kind, t.raw) for t in toks_g] == [
        ("TEXT", r"\Goyang terus! 100"),
        ("ESCAPE_CORE", r"\G"),
    ]

    # Void guard respects had_after=False for glued \ShakeA while keeping spaced \Shake.
    glued_payload = shield_text(r"\ShakeA skeleton?", mode="free_html")
    assert unshield_text('<x id="0"/>A skeleton?', glued_payload) == r"\ShakeA skeleton?"
    assert unshield_text('<x id="0"/> Sebuah kerangka?', glued_payload) == r"\ShakeSebuah kerangka?"

    spaced_payload = shield_text(r"\Shake O-Oh my God!", mode="free_html")
    assert unshield_text('<x id="0"/>Oh ya ampun!', spaced_payload) == r"\Shake O-oh ya ampun!"

    assert (
        validate_translation(
            r"\n<[ ELENA ]> \ShakeA skeleton? What is this?",
            r"\n<[ ELENA ]> \ShakeSebuah kerangka? Apa ini?",
            bucket="DIALOGUE",
        ).valid
        is True
    )


def test_scroll_credit_honorific_protection_vs_narrative() -> None:
    """Short SCROLL credit lines protect honorific+name while narrative SCROLL lines translate."""
    from lokarpg.core.shield import normalize_for_translation

    for credit_line in (
        "Mr. Vance",
        "Ms. Clara",
        "Dr. Grey",
        "Mr. Vance,",
        "Elena, Marcus, Himeworks, Waynee95, Mr. Vance,",
    ):
        st = normalize_for_translation(credit_line, bucket="SCROLL")
        assert st.skip_translation is True, credit_line

    mixed_credit = normalize_for_translation("Created by Mr. Vance", bucket="SCROLL")
    assert mixed_credit.skip_translation is False
    mixed_payload = shield_text("Created by Mr. Vance", mode="free_html", bucket="SCROLL")
    assert "Mr. Vance" in mixed_payload.name_map.values()

    narrative = normalize_for_translation(
        "Mr. Vance walked through the silent hall.", bucket="SCROLL"
    )
    assert narrative.skip_translation is False
    assert normalize_for_translation("Hello, Elena", bucket="SCROLL").skip_translation is False
    nar_payload = shield_text(
        "Mr. Vance walked through the silent hall.", mode="free_html", bucket="SCROLL"
    )
    assert "Mr. Vance" not in nar_payload.name_map.values()
    assert "Vance" in nar_payload.name_map.values()


def test_wave_c_bracket_speaker_pure_punct_bypass_and_two_item_scroll_credits() -> None:
    """Bypass [ NAME ] + pure punctuation and protect 2-item CamelCase SCROLL credits."""
    from lokarpg.core.shield import extract_inline_speaker_prefix, normalize_for_translation

    for raw_line, expected_prefix, expected_label in (
        ("[ MARCUS ] .....", "[ MARCUS ] ", "MARCUS"),
        ("[ ELENA ] ...", "[ ELENA ] ", "ELENA"),
        ("[ ??? ] ?!", "[ ??? ] ", "???"),
        (r"[ MARCUS ] \.", "[ MARCUS ] ", "MARCUS"),
        ("[ ELENA ] —", "[ ELENA ] ", "ELENA"),
    ):
        assert extract_inline_speaker_prefix(raw_line) == (
            expected_prefix,
            expected_label,
        ), raw_line
        st = normalize_for_translation(raw_line, bucket="DIALOGUE")
        assert st.skip_translation is True, raw_line

    for non_speaker in (
        "[ ELENA ] 123",
        "[ WARNING ] .....",
        "[ SYSTEM ] ...",
        "[ MARCUS ]   ",
    ):
        assert extract_inline_speaker_prefix(non_speaker) == ("", ""), non_speaker

    assert (
        normalize_for_translation("[ WARNING ] .....", bucket="DIALOGUE").skip_translation is False
    )

    assert (
        normalize_for_translation("Limezu, VectorPixelStar", bucket="SCROLL").skip_translation
        is True
    )
    assert (
        normalize_for_translation(r"\C[0]Limezu, VectorPixelStar", bucket="SCROLL").skip_translation
        is True
    )
    assert normalize_for_translation("Hello, Elena", bucket="SCROLL").skip_translation is False
    assert normalize_for_translation("MARCUS, ELENA", bucket="SCROLL").skip_translation is False
    assert normalize_for_translation("HP, MP", bucket="SCROLL").skip_translation is False


def test_wave_d_mz_slug_macro_protection_and_regressions() -> None:
    """Protect lowercase MZ plugin [slug] macros while keeping UI brackets and Game 2 speakers."""
    from lokarpg.core.models import DatabaseTerms
    from lokarpg.core.shield import (
        collect_actor_shield_terms,
        is_common_english_term,
    )

    for macro in ("[hero]", "[emperor]", "[thiefblack]", "[neosoulgamer]", "[redmerchant]"):
        toks = tokenize_mv_escapes(macro)
        assert len(toks) == 1
        assert toks[0].kind == "ESCAPE_CORE"
        assert toks[0].raw == macro
        assert normalize_for_translation(macro, bucket="UI_MENU").skip_translation is True

    chained = tokenize_mv_escapes(r"[announcement][hero] left the party.\|\|\|\^")
    assert [t.raw for t in chained if t.kind == "ESCAPE_CORE"] == ["[announcement]", "[hero]"]

    # Validator Layer 1/2 must treat [hero] as visible ESCAPE_CORE, not dangling/pause-shift.
    assert validate_translation(r"\C[2][hero]\C[0]", r"\C[2][hero]\C[0]").valid is True
    assert validate_translation(r"[hero]\. Wait", r"[hero]\. Tunggu").valid is True
    assert validate_translation("[hero] left", "Hero pergi").valid is False

    # Regressions: UI brackets, single-letter brackets, common lowercase UI words, Game 2 speakers.
    for ui_txt in (
        "[Save]",
        "[New Game]",
        "[Yes]",
        "[Press Enter]",
        "[plain note]",
        "[a]",
        "[i]",
        "[x]",
    ):
        toks = tokenize_mv_escapes(ui_txt)
        assert all(t.kind == "TEXT" for t in toks), ui_txt

    for common_low in ("[yes]", "[no]", "[ok]", "[save]", "[load]", "[exit]"):
        toks = tokenize_mv_escapes(common_low)
        assert all(t.kind == "TEXT" for t in toks), common_low
        assert normalize_for_translation(common_low, bucket="UI_MENU").skip_translation is False

    # Chained common lowercase words ARE treated as plugin macros.
    chained_low = tokenize_mv_escapes("[yes][ok]")
    assert [t.raw for t in chained_low if t.kind == "ESCAPE_CORE"] == ["[yes]", "[ok]"]

    assert extract_inline_speaker_prefix("[ ELENA ] Hello there") == ("[ ELENA ] ", "ELENA")
    assert extract_inline_speaker_prefix("[ ??? ] Who?") == ("[ ??? ] ", "???")

    # Quick sanity for common term helpers imported here
    assert is_common_english_term("All") is True
    assert collect_actor_shield_terms(DatabaseTerms()) == ()


def test_wave_d_common_terms_plurals_and_conjunction_split() -> None:
    """Reject function/common words even in Actors and split 'NameA and NameB' phrases."""
    from lokarpg.core.models import DatabaseTerms
    from lokarpg.core.shield import (
        collect_actor_shield_terms,
        collect_shield_terms,
        is_common_english_term,
    )

    for word in ("All", "Ceremony", "Thieves", "wolves", "knives", "elves", "and", "the"):
        assert is_common_english_term(word) is True, word

    db = DatabaseTerms(
        terms_by_table={
            "Actors": ("All", "Elena and Marcus", "Kaelen"),
            "Enemies": ("All", "Ceremony", "Thieves", "Elena and Marcus", "Shadow Drake"),
        }
    )
    actor_terms = collect_actor_shield_terms(db)
    assert "All" not in actor_terms
    assert "Elena and Marcus" not in actor_terms
    assert "Elena" in actor_terms
    assert "Marcus" in actor_terms
    assert "Kaelen" in actor_terms

    shield_terms = collect_shield_terms(db)
    for blocked in ("All", "Ceremony", "Thieves", "Elena and Marcus"):
        assert blocked not in shield_terms
    assert "Shadow Drake" in shield_terms
    assert "Elena" in shield_terms
    assert "Marcus" in shield_terms


def test_wave_d_url_and_bare_domain_protection() -> None:
    """Mask URLs and bare domains as opaque placeholders without hitting prose/JS dots."""
    p_html = shield_text("<hl>itch.io<rhl>", mode="free_html")
    assert "itch.io" in p_html.inline_map.values()
    assert "itch.io" not in p_html.name_map.values()
    assert unshield_text(p_html.masked_text, p_html) == "<hl>itch.io<rhl>"

    p_plain = shield_text("Visit https://example.com/guide. Now!", mode="free_plain")
    assert "https://example.com/guide" in p_plain.inline_map.values()
    assert "https://example.com/guide." not in p_plain.inline_map.values()
    assert unshield_text(p_plain.masked_text, p_plain) == "Visit https://example.com/guide. Now!"

    p_ai = shield_text("Check www.discord.gg/abc and itch.io!", mode="ai")
    assert "www.discord.gg/abc" in p_ai.inline_map.values()
    assert "itch.io" in p_ai.inline_map.values()
    assert unshield_text(p_ai.masked_text, p_ai) == "Check www.discord.gg/abc and itch.io!"

    for non_url in (
        "end.Next",
        "Mr.Lin",
        "$gameVariables.value",
        "AudioManager.playSe(x)",
        "v[1].name",
    ):
        p = shield_text(non_url, mode="free_html")
        assert non_url not in p.inline_map.values()
        assert not p.inline_map, non_url


def test_wave_d_battle_log_printf1_uses_dummy_name_only_in_battle_log() -> None:
    """Mask %1 as dummy name only in BATTLE_LOG while keeping %2 and DIALOGUE %1 in inline_map."""
    p_btl = shield_text("%1 attacks!", mode="free_html", bucket="BATTLE_LOG")
    assert "%1" in p_btl.name_map.values()
    assert "%1" not in p_btl.inline_map.values()

    p_btl2 = shield_text("%1 took %2 damage!", mode="free_html", bucket="BATTLE_LOG")
    assert "%1" in p_btl2.name_map.values()
    assert "%2" in p_btl2.inline_map.values()

    p_dlg = shield_text(r"%1's \C[2]Fire Sword\C[0]", mode="free_html", bucket="DIALOGUE")
    assert "%1" in p_dlg.inline_map.values()
    assert "%1" not in p_dlg.name_map.values()


def test_custom_tags_preserve_boundary_space_across_shield_modes() -> None:
    """Custom <hl>/<rhl> tags are masked as void/AI tags and recover lost leading spaces."""
    src = "Obtain this item from <hl>example.org<rhl> safely."

    p_html = shield_text(src, mode="free_html", custom_tags=("hl", "rhl"))
    assert "<hl>" in p_html.inline_map.values()
    assert "<rhl>" in p_html.inline_map.values()
    assert "example.org" in p_html.inline_map.values()
    assert "<hl>" not in p_html.masked_text
    hl_id = next(k for k, v in p_html.inline_map.items() if v == "<hl>")
    ex_id = next(k for k, v in p_html.inline_map.items() if v == "example.org")
    rhl_id = next(k for k, v in p_html.inline_map.items() if v == "<rhl>")
    assert p_html.void_spacing[hl_id] == (True, False)
    simulated_mt = (
        f'Dapatkan item ini dari<x id="{hl_id}"/><x id="{ex_id}"/><x id="{rhl_id}"/> secara aman.'
    )
    assert (
        unshield_text(simulated_mt, p_html)
        == "Dapatkan item ini dari <hl>example.org<rhl> secara aman."
    )

    p_plain = shield_text(src, mode="free_plain", custom_tags=("hl", "rhl"))
    assert "<hl>" in p_plain.inline_map.values()
    assert "<rhl>" in p_plain.inline_map.values()
    assert "<hl>" not in p_plain.masked_text
    assert unshield_text(p_plain.masked_text, p_plain) == src

    p_ai = shield_text(src, mode="ai", custom_tags=("HL", "RHL"))
    assert "<hl>" in {v.lower() for v in p_ai.inline_map.values()}
    assert "<rhl>" in {v.lower() for v in p_ai.inline_map.values()}
    hl_ai_tag = next(k for k, v in p_ai.inline_map.items() if v.lower() == "<hl>")
    assert p_ai.void_spacing[hl_ai_tag] == (True, False)
    ex_ai_tag = next(k for k, v in p_ai.inline_map.items() if v == "example.org")
    rhl_ai_tag = next(k for k, v in p_ai.inline_map.items() if v.lower() == "<rhl>")
    assert (
        unshield_text(f"Ambil dari{hl_ai_tag}{ex_ai_tag}{rhl_ai_tag} dengan aman.", p_ai)
        == "Ambil dari <hl>example.org<rhl> dengan aman."
    )


def test_wave1_void_tag_trail_space_bracket_custom_tags_and_ep_acronym() -> None:
    """Verify tight prefix space trimming, [tag] vs [UI] guards, and EP in STAT_ACRONYMS."""
    from lokarpg.core.shield import STAT_ACRONYMS

    assert "EP" in STAT_ACRONYMS

    # 1. Strip MT-inserted extra space after <hl> and <br> only when had_after=False.
    p_tight = shield_text(
        "<hl>Mana Marksman<rhl><br>Party member",
        mode="free_html",
        custom_tags=("hl", "rhl"),
    )
    hl_id = next(k for k, v in p_tight.inline_map.items() if v == "<hl>")
    rhl_id = next(k for k, v in p_tight.inline_map.items() if v == "<rhl>")
    br_id = next(k for k, v in p_tight.inline_map.items() if v == "<br>")
    mt_extra_space = f'<x id="{hl_id}"/> Mana Marksman<x id="{rhl_id}"/><x id="{br_id}"/> Anggota'
    assert unshield_text(mt_extra_space, p_tight) == "<hl>Mana Marksman<rhl><br>Anggota"

    p_spaced = shield_text("<br> World", mode="free_html")
    br_sp_id = next(k for k, v in p_spaced.inline_map.items() if v == "<br>")
    assert unshield_text(f'<x id="{br_sp_id}"/> Dunia', p_spaced) == "<br> Dunia"

    # 2. Bracket custom_tags [hl]/[rhl]/[2hl]/[announcement] protected; [Tip]/[Armor] left as TEXT.
    macros = ("hl", "rhl", "2hl", "announcement", "tip", "armor", "hp", "mp", "weapon")
    toks_macro = tokenize_mv_escapes("[hl]Boost [2hl]x2[/hl][rhl]", custom_tags=macros)
    assert [t.raw for t in toks_macro if t.kind == "ESCAPE_YANFLY"] == [
        "[hl]",
        "[2hl]",
        "[/hl]",
        "[rhl]",
    ]
    toks_ui = tokenize_mv_escapes("[Tip] Check [Armor] and [HP] first.", custom_tags=macros)
    assert all(t.kind == "TEXT" for t in toks_ui)
    assert normalize_for_translation("[Tip]", custom_tags=macros).skip_translation is False
    assert normalize_for_translation("[rhl]", custom_tags=macros).skip_translation is True

    # 3. EP MP HP stays intact through shield + unshield.
    p_ep = shield_text("Restores EP MP HP for allies.", mode="free_html")
    assert unshield_text("Memulihkan EP MP HP untuk sekutu.", p_ep) == (
        "Memulihkan EP MP HP untuk sekutu."
    )


def test_free_plain_anchors_outer_structural_tags_without_touching_inline_or_other_modes() -> None:
    """Anchor outer alignment/font tags in free_plain only without altering inline/break tags."""
    p_center = shield_text("<Center>Conquest Card Game", mode="free_plain")
    assert p_center.leading_tags == "<Center>"
    assert p_center.trailing_tags == ""
    assert "<Center>" not in p_center.masked_text
    assert p_center.masked_text == "Conquest Card Game"
    assert unshield_text("Permainan Kartu Conquest", p_center) == "<Center>Permainan Kartu Conquest"

    p_wrapped = shield_text(
        r"\FontChange<GameFont><Left>Status Menu</Left></WordWrap>",
        mode="free_plain",
    )
    assert p_wrapped.leading_tags == r"\FontChange<GameFont><Left>"
    assert p_wrapped.trailing_tags == "</Left></WordWrap>"
    assert p_wrapped.masked_text == "Status Menu"
    assert (
        unshield_text("Menu Status", p_wrapped)
        == r"\FontChange<GameFont><Left>Menu Status</Left></WordWrap>"
    )

    # Non-free_plain modes must keep leading_tags/trailing_tags empty.
    for other_mode in ("free_html", "ai"):
        p_other = shield_text("<Center>Conquest Card Game", mode=other_mode)
        assert p_other.leading_tags == ""
        assert p_other.trailing_tags == ""
        assert "<Center>" in p_other.inline_map.values()

    # Inline formatting tags, <br>, and pause escapes must not be anchored.
    p_inline = shield_text(
        "<hl>West<rhl>: Westwind Port<br>",
        mode="free_plain",
        custom_tags=("hl", "rhl"),
    )
    assert p_inline.leading_tags == ""
    assert p_inline.trailing_tags == ""
    assert "<hl>" in p_inline.inline_map.values()
    assert "<br>" in p_inline.inline_map.values()
    assert unshield_text(p_inline.masked_text, p_inline) == "<hl>West<rhl>: Westwind Port<br>"

    lyra_line = r"\n<Lyra>Thank goodness!\. W-wait...\|"
    p_lyra = shield_text(lyra_line, mode="free_plain")
    assert p_lyra.leading_tags == ""
    assert p_lyra.trailing_tags == ""
    assert p_lyra.masked_text == "Thank goodness!ZXC00 Wait...ZXC01"


def test_redos_hardening_linear_time_inputs() -> None:
    adv_bracket = r"\C[" + "9" * 5000
    adv_yanfly = r"\fn<" + r"\n<" * 2000
    adv_ornament = "teks" + " " * 5000 + "…" + "~" * 5000

    start = time.process_time()
    bracket_tokens = tokenize_mv_escapes(adv_bracket)
    yanfly_tokens = tokenize_mv_escapes(adv_yanfly)
    stripped_adv = strip_trailing_ornaments(adv_ornament)
    val_adv = validate_translation(adv_ornament, "teks", bucket="DIALOGUE")
    elapsed = time.process_time() - start

    assert elapsed < 1.5
    assert "".join(t.raw for t in bracket_tokens) == adv_bracket
    assert "".join(t.raw for t in yanfly_tokens) == adv_yanfly
    assert stripped_adv == "teks"
    assert val_adv.valid is True

    c1_tokens = tokenize_mv_escapes(r"\C[1]")
    assert [(t.kind, t.raw) for t in c1_tokens] == [("ESCAPE_COLOR", r"\C[1]")]

    fn_tokens = tokenize_mv_escapes(r"\fn<Arial>")
    assert [(t.kind, t.raw) for t in fn_tokens] == [("ESCAPE_YANFLY", r"\fn<Arial>")]

    assert strip_trailing_ornaments("Halo... ~") == "Halo"
    norm_halo = normalize_for_translation("Halo... ~")
    assert norm_halo.normalized_body == "Halo"
    assert norm_halo.trailing_ornaments == "... ~"


def test_shield_term_replacements_restore_latin_across_modes_and_clitics() -> None:
    replacements = {
        "デルカ・ヴァイス": "Deruka Vaisu",
        "デルカ": "Deruka",
        "ヴァイス": "Vaisu",
    }

    # AI mode restores canonical Latin directly from <T#> placeholders.
    p_ai = shield_text(
        "デルカの部屋",
        mode="ai",
        protected_terms=("デルカ",),
        term_replacements=replacements,
        source_lang="ja",
    )
    assert "<T0>" in p_ai.masked_text
    assert p_ai.inline_map["<T0>"] == "Deruka"
    assert unshield_text("Kamar <T0>nya", p_ai) == "Kamar Derukanya"

    # free_html and free_plain preserve Indonesian clitics via dummy name_map.
    for mode in ("free_html", "free_plain"):
        p_free = shield_text(
            "デルカは来た",
            mode=mode,
            term_replacements=replacements,
            source_lang="ja",
        )
        assert len(p_free.name_map) == 1
        dummy, target = next(iter(p_free.name_map.items()))
        assert target == "Deruka"
        assert dummy in p_free.masked_text
        assert (
            unshield_text(
                f"{dummy}nya, {dummy}ku, {dummy}mu, {dummy}kah, {dummy}lah, {dummy}pun",
                p_free,
            )
            == "Derukanya, Derukaku, Derukamu, Derukakah, Derukalah, Derukapun"
        )

    # Collision guard for dummy name "Maya" stays intact with term_replacements.
    p_maya = shield_text(
        "デルカの部屋",
        mode="free_plain",
        term_replacements={"デルカ": "Deruka"},
        source_lang="ja",
    ).model_copy(update={"name_map": {"Maya": "Deruka"}})
    assert unshield_text("Dunia maya dan Mayaku", p_maya) == "Dunia maya dan Mayaku"

    # When term_replacements is None or empty, existing identity behavior is unchanged.
    p_default = shield_text(
        "デルカの部屋",
        mode="ai",
        protected_terms=("デルカ",),
        term_replacements=None,
        source_lang="ja",
    )
    assert p_default.inline_map["<T0>"] == "デルカ"
    assert unshield_text("Kamar <T0>", p_default) == "Kamar デルカ"


def test_shield_katakana_boundary_treats_nakaguro_as_separator() -> None:
    # Longest-match-first keeps compound middle-dot names intact over shorter components.
    pat_compound = _compile_terms_regex(("デルカ・ヴァイス", "デルカ"), ignore_case=False)
    assert [m.group(0) for m in pat_compound.finditer("デルカ・ヴァイスの部屋")] == [
        "デルカ・ヴァイス"
    ]

    # Nakaguro (・) also separates two distinct character names in Japanese RPG text.
    pat_pair = _compile_terms_regex(("アリス", "ボブ"), ignore_case=False)
    assert [m.group(0) for m in pat_pair.finditer("アリス・ボブが来た")] == ["アリス", "ボブ"]

    # Katakana substring guard must still block matches inside longer katakana words.
    pat_ark = _compile_terms_regex(("アーク",), ignore_case=False)
    assert [m.group(0) for m in pat_ark.finditer("ダークナイトだ")] == []
    assert [m.group(0) for m in pat_ark.finditer("アークヴァイス")] == []

    # Full middle-dot name wins during masking and restores cleanly to Latin.
    p_full = shield_text(
        "デルカ・ヴァイスの部屋",
        mode="ai",
        term_replacements={"デルカ・ヴァイス": "Deruka Vaisu", "デルカ": "Deruka"},
        source_lang="ja",
    )
    assert p_full.masked_text == "<T0>の部屋"
    assert p_full.inline_map["<T0>"] == "Deruka Vaisu"
    assert unshield_text("Kamar <T0>", p_full) == "Kamar Deruka Vaisu"

    # Katakana term followed by kanji (e.g. honorific or noun) still matches.
    for sample in ("デルカ様", "デルカ家"):
        p_kanji = shield_text(
            sample,
            mode="ai",
            term_replacements={"デルカ": "Deruka"},
            source_lang="ja",
        )
        assert p_kanji.masked_text.startswith("<T0>")
        assert p_kanji.inline_map["<T0>"] == "Deruka"


def test_w21_fullwidth_backslash_escape_and_validator_code_key() -> None:
    long_base = "漢" * 90
    long_yomi = "か" * 90
    fw_ruby = f"\uff3cr[{long_base},{long_yomi}]"
    assert len(fw_ruby) > 128
    tokens = tokenize_mv_escapes(f"前{fw_ruby}後")
    ruby_tokens = [t for t in tokens if t.kind != "TEXT"]
    assert len(ruby_tokens) == 1
    assert ruby_tokens[0].raw == fw_ruby

    long_name = "A" * 150
    fw_name = f"\uff3cn<{long_name}>"
    name_tokens = [t for t in tokenize_mv_escapes(fw_name) if t.kind != "TEXT"]
    assert len(name_tokens) == 1
    assert name_tokens[0].raw == fw_name

    # Standalone long fullwidth backslashes must still tokenize quickly without O(n^2) copying.
    t0 = time.process_time()
    _ = tokenize_mv_escapes("\uff3ca" * 4000)
    _ = tokenize_mv_escapes("\uff3c" + "x" * 8000)
    assert time.process_time() - t0 < 1.5

    # Validator uses code_key for fullwidth wait pairs, pauses, and JP ruby auto-detection.
    res_wait_ok = validate_translation(
        "\uff3c>cepat\uff3c<", "\uff3c>cepat\uff3c<", source_lang="en"
    )
    assert res_wait_ok.valid
    res_wait_bad = validate_translation(
        "\uff3c>cepat\uff3c<", "\uff3c<cepat\uff3c>", source_lang="en"
    )
    assert any(i.code == "wait_pair_unbalanced" for i in res_wait_bad.issues)
    res_pause = validate_translation("Halo\uff3c.dunia", "Halo\uff3c.dunia", source_lang="en")
    assert res_pause.valid
    res_midword_pause = validate_translation(
        "Halo \uff3c. dunia", "Halo\uff3c.dunia", source_lang="en"
    )
    assert any(i.code == "pause_mid_word" for i in res_midword_pause.issues)
    assert _classify_pause_zones("\uff3c.Halo dunia") == {"LEADING": 1}
    assert _classify_pause_zones("Halo dunia\uff3c.") == {"TRAILING": 1}
    res_fw_ruby = validate_translation("\uff3cr[漢字,かんじ]だ", "Ini kanji")
    assert res_fw_ruby.valid


def test_w21_regex_guards_reject_newlines() -> None:
    assert _match_yanfly_angle_end("\\n<Foo\nBar>", 0) is None
    assert _match_yanfly_angle_end("\\n<Foo\rBar>", 0) is None
    assert _match_yanfly_angle_end("\\n<<Foo\nBar>>", 0) is None
    assert _match_yanfly_angle_end("\\n<Foo>", 0) == 7
    assert _match_yanfly_angle_end("\\n<<Foo>>", 0) == 9

    assert _LEADING_NAMEBOX_RE.match("\\n<Foo\nBar> halo") is None
    assert _LEADING_NAMEBOX_RE.match("\\n<Foo\rBar> halo") is None
    assert _SPEAKER_TAG_RE.search("\\n<Foo\nBar>") is None
    assert _SPEAKER_TAG_RE.search("\\n<Foo\rBar>") is None
    assert _STANDALONE_NAMEBOX_RE.match("\\n<Foo\nBar>") is None
    assert _STANDALONE_NAMEBOX_RE.match("\\n<Foo\rBar>") is None


def test_w21_unescape_html_placeholders_per_tag_tracking() -> None:
    pair_map = {"0": (r"\fb", r"\fr", False, False), "1": (r"\fi", r"\fr", False, False)}
    inline_map = {"2": r"\N[1]"}

    mixed = (
        '&lt;b id="0"&gt;bold&lt;/i&gt;&lt;/b&gt; '
        '&lt;i id="1"&gt;ital&lt;/i&gt; '
        '&lt;strong id="0"&gt;str&lt;/strong&gt; '
        '&lt;x id="2"/&gt;'
    )
    out = _unescape_known_free_html_placeholders(mixed, pair_map, inline_map)
    assert out == (
        '<b id="0">bold&lt;/i&gt;</b> <i id="1">ital</i> <strong id="0">str</strong> <x id="2"/>'
    )


def test_w21_ai_term_left_spacing_clitic_tah_and_void_fallback() -> None:
    # Left space on <T0> restores space in "ya<T0>" while keeping <T0>nya / <T0>tah tight.
    p_ai = shield_text("Hey Kaito, welcome!", mode="ai", protected_terms=("Kaito",))
    assert "<T0>" in p_ai.masked_text
    assert unshield_text("ya<T0>", p_ai) == "ya Kaito"
    assert unshield_text("Kamar <T0>nya", p_ai) == "Kamar Kaitonya"
    assert unshield_text("Siapa<T0>tah", p_ai) == "Siapa Kaitotah"

    # Enclitic -tah is protected by dummy collision guard for "Maya".
    p_maya = shield_text(
        "デルカの部屋",
        mode="free_plain",
        term_replacements={"デルカ": "Deruka"},
        source_lang="ja",
    ).model_copy(update={"name_map": {"Maya": "Deruka"}})
    assert unshield_text("Mayatah dan Mayaku", p_maya) == "Mayatah dan Mayaku"

    # Fallback <x id="0"/> keeps clitics tight while preserving word spacing and escape tightness.
    many_terms = tuple(f"Relic{i:02d}" for i in range(25)) + ("Kaito",)
    exhausted = shield_text(" ".join(many_terms), mode="free_html", protected_terms=many_terms)
    kaito_id = next(k for k, v in exhausted.inline_map.items() if v == "Kaito")
    assert unshield_text(f'<x id="{kaito_id}"/>nya', exhausted) == "Kaitonya"
    assert unshield_text(f'<x id="{kaito_id}"/>tah', exhausted) == "Kaitotah"
    assert unshield_text(f'<x id="{kaito_id}"/>tangan', exhausted) == "Kaito tangan"

    p_nv = shield_text(r"\N[1]の\V[1]\G \C[1]kata", mode="free_html", source_lang="ja").model_copy(
        update={
            "inline_map": {"0": r"\N[1]", "1": r"\V[1]", "2": r"\G", "3": r"\C[1]"},
            "void_spacing": {
                "0": (False, False),
                "1": (False, False),
                "2": (False, True),
                "3": (True, False),
            },
        }
    )
    assert unshield_text('<x id="0"/>nya', p_nv) == r"\N[1]nya"
    assert unshield_text('<x id="0"/>tangan', p_nv) == r"\N[1] tangan"
    assert unshield_text('<x id="1"/><x id="2"/>', p_nv) == r"\V[1]\G"
    assert unshield_text('<x id="3"/>kata', p_nv) == r"\C[1]kata"


def test_w21_short_katakana_kanji_boundary_uses_suffix_allowlist() -> None:
    assert "様" in _ACTOR_KANJI_SUFFIXES
    assert "家" in _ACTOR_KANJI_SUFFIXES
    pat = _compile_terms_regex(("アーク", "デルカ"), ignore_case=False)
    assert [m.group(0) for m in pat.finditer("アーク溶接")] == []
    assert [m.group(0) for m in pat.finditer("デルカ様")] == ["デルカ"]
    assert [m.group(0) for m in pat.finditer("デルカ家")] == ["デルカ"]
    assert [m.group(0) for m in pat.finditer("アークの剣")] == ["アーク"]


def test_broken_bracket_prefix_check_equivalence_and_linear_perf() -> None:
    """Reject odd-backslash broken prefixes without regex backtracking on long repeats."""
    for blocked in (
        r"\c[hero]",
        r"\C[hero]",
        r"\\\c[hero]",
        r"\ruby[hero]",
        r"\RUBY[hero]",
        r"\str[hero]",
        r"\v[hero]",
    ):
        toks = tokenize_mv_escapes(blocked)
        assert not any(t.kind == "ESCAPE_CORE" and t.raw == "[hero]" for t in toks), blocked

    for allowed in (
        "[hero]",
        r"\\c[hero]",
        r"\\\\c[hero]",
        r"\foo[hero]",
        r"\c [hero]",
    ):
        toks = tokenize_mv_escapes(allowed)
        assert any(t.kind == "ESCAPE_CORE" and t.raw == "[hero]" for t in toks), allowed

    spaces_input = r"\c" + (" " * 20000) + "[hero]"
    backslashes_input = ("\\" * 20001) + "c[hero]"

    t0 = time.process_time()
    space_toks = tokenize_mv_escapes(spaces_input)
    bs_toks = tokenize_mv_escapes(backslashes_input)
    elapsed = time.process_time() - t0

    assert any(t.kind == "ESCAPE_CORE" and t.raw == "[hero]" for t in space_toks)
    assert not any(t.kind == "ESCAPE_CORE" and t.raw == "[hero]" for t in bs_toks)
    assert elapsed < 1.5, f"broken bracket prefix check took {elapsed:.4f}s"


def test_wave1c_extended_bracket_escapes_and_rgba_colors() -> None:
    """\\ALIGN, \\MX, \\MY, \\TA[center], #RRGGBBAA, and rgb/rgba are tokenized & preserved."""
    samples = (
        r"\ALIGN[center]Welcome!",
        r"\ALIGN[right]Score",
        r"\TA[center]Title",
        r"\TA[left]Body",
        r"\MX[20]Hello",
        r"\MY[-10]Hello",
        r"\C[#FF0000FF]Red\C[0]",
        r"\C[rgba(255, 0, 0, 0.5)]Half\C[0]",
        r"\OC[rgb(10,20,30)]Outlined",
    )
    for src in samples:
        toks = tokenize_mv_escapes(src)
        non_text = [t for t in toks if t.kind != "TEXT"]
        assert non_text, f"Expected escape token in {src!r}, got {toks!r}"
        payload = shield_text(src, mode="ai")
        restored = unshield_text(payload.masked_text, payload)
        assert restored == src
        assert validate_translation(src, restored).valid is True


def test_wave1c_free_plain_thousands_grouped_sentinel_restores() -> None:
    """4-digit free_plain sentinels restore even when MT inserts thousands dots or commas."""
    src = r"You gained \V[1] EXP!"
    payload = shield_text(src, mode="free_plain")
    digit_keys = [k for k in payload.inline_map if k.isdigit() and len(k) == 4]
    assert digit_keys, f"Expected 4-digit sentinel in {payload.inline_map!r}"
    sentinel = digit_keys[0]
    for sep in (".", ",", " "):
        grouped = f"{sentinel[:-3]}{sep}{sentinel[-3:]}"
        mt_out = payload.masked_text.replace(sentinel, grouped)
        restored = unshield_text(mt_out, payload)
        assert restored == src, (sep, mt_out, restored)


def test_wave1c_mv_disables_mz_slug_macros_across_pipeline() -> None:
    """When enable_mz_slug_macros=False (MV), [laughs]/[cough]/[enter] remain plain TEXT."""
    from lokarpg.core.models import TextUnit
    from lokarpg.core.qa import check_unit_qa
    from lokarpg.l10n.en_id.postedit import PostEditor

    norm = normalize_for_translation("[cough]", enable_mz_slug_macros=False)
    assert norm.skip_translation is False
    assert norm.normalized_body == "[cough]"

    sh = shield_text("[laughs] Funny!", mode="ai", enable_mz_slug_macros=False)
    assert "[laughs]" in sh.masked_text

    val = validate_translation(
        "[laughs] Funny!",
        "[tertawa] Lucu!",
        enable_mz_slug_macros=False,
    )
    assert val.valid is True, val.issues

    pe = PostEditor()
    assert (
        pe.postedit(
            "[laughs] Hey!",
            source_text="[laughs] Hey!",
            enable_mz_slug_macros=False,
        )
        == "[laughs] Hei!"
    )

    u = TextUnit(
        unit_id="mv_slug",
        file_name="Map001.json",
        bucket="DIALOGUE",
        source_text="[laughs] Funny!",
        location="Map001:ev1:0",
    )
    qa_issues = check_unit_qa(
        u,
        "[tertawa] Lucu!",
        force_no_lingua=True,
        enable_mz_slug_macros=False,
    )
    assert not any(i.code == "qa_tag_leak" for i in qa_issues)


def test_wave1c_indonesian_yaml_false_positive_guards() -> None:
    """Demon Lord, Lengkapi misimu, and Gawai sihir kuno are preserved while true hits work."""
    from lokarpg.core.models import TextUnit
    from lokarpg.core.qa import check_unit_qa
    from lokarpg.l10n.en_id.postedit import PostEditor

    pe = PostEditor()
    assert pe.postedit("Defeat the Demon Lord!", bucket="DIALOGUE") == "Defeat the Demon Lord!"
    assert pe.postedit("Dark Lord rises.", bucket="DIALOGUE") == "Dark Lord rises."
    assert pe.postedit("Hey, Lord Aldric!", bucket="DIALOGUE") == "Hei, Tuan Aldric!"

    assert pe.postedit("Lengkapi", bucket="UI_MENU") == "Pasang"
    assert pe.postedit("Lengkapi misimu", bucket="UI_MENU") == "Lengkapi misimu"

    assert pe.postedit("Gawai sihir kuno", bucket="DIALOGUE") == "Gawai sihir kuno"
    assert pe.postedit("Buka gawai baru", bucket="DIALOGUE") == "Buka HP baru"

    u_magic = TextUnit(
        unit_id="gawai_magic",
        file_name="Map001.json",
        bucket="DIALOGUE",
        source_text="An ancient magical artifact.",
        location="Map001:ev1:0",
    )
    assert not any(
        i.code == "qa_forbidden_word"
        for i in check_unit_qa(u_magic, "Gawai sihir kuno.", force_no_lingua=True)
    )


def test_w5a_fullwidth_jp_escape_roundtrips_postedit_and_validate() -> None:
    """Fullwidth JP escapes (＼Ｃ［２］) tokenize as ESCAPE_COLOR and survive PostEditor."""
    from lokarpg.core.shield import tokenize_mv_escapes
    from lokarpg.l10n.en_id.postedit import PostEditor

    src = "＼Ｃ［２］テスト＼Ｃ［０］"
    toks = tokenize_mv_escapes(src)
    assert [t.kind for t in toks] == ["ESCAPE_COLOR", "TEXT", "ESCAPE_COLOR"]
    assert toks[0].raw == "＼Ｃ［２］"
    assert toks[2].raw == "＼Ｃ［０］"

    pe = PostEditor(source_lang="ja")
    for mode in ("ai", "free_html", "free_plain"):
        payload = shield_text(src, mode=mode)
        unshielded = unshield_text(payload.masked_text, payload)
        edited = pe.postedit(unshielded, source_text=src, source_lang="ja")
        res = validate_translation(src, edited, source_lang="ja")
        assert res.valid is True, (mode, edited, res.issues)
