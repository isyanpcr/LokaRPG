from __future__ import annotations

import copy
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
    collect_shield_terms,
    make_dedup_key,
    normalize_for_translation,
    restore_normalization,
    shield_text,
    tokenize_mv_escapes,
    unshield_text,
)
from lokarpg.core.validator import (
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
    term_id = next(k for k, v in payload.inline_map.items() if v == "Fire Sword")
    printf_id = next(k for k, v in payload.inline_map.items() if v == "%1")
    ice_color_id = next(k for k, v in payload.inline_map.items() if v == r"\C[1]")
    assert f'<b id="{pair_id}"><x id="{term_id}"/></b>' in payload.masked_text

    # Simulate GT Indonesian DM flip, tag spacing, dropped self-closing slash, and HTML entities.
    gt_out = (
        f'<b id="{pair_id}"> <x id="{term_id}"/> </b> dan '
        f'<x id="{ice_color_id}">Es milik <x id="{printf_id}"> &amp; &quot;api&quot;'
    )
    restored = unshield_text(gt_out, payload)
    assert restored == r'\C[2]Fire Sword\C[0] dan \C[1]Es milik %1 & "api"'


def test_shield_free_plain_avoids_collisions_and_protects_db_terms_not_stats() -> None:
    profile = inspect_project(FIXTURE_ROOT)
    db_terms = collect_shield_terms(profile.database)
    assert "Red Potion" in db_terms
    assert "Fireball" in db_terms
    assert "Aldric" not in db_terms

    src = r"Alex gave \N[2] the Red Potion, NOT HP or attack, with \V[1]\G and 7391 gold."
    payload = shield_text(src, mode="free_plain", protected_terms=db_terms)
    assert "Alex" in payload.masked_text
    # \N[2] must not pick "Alex" because "Alex" already appears literally in source.
    assert "Maya" in payload.masked_text
    # \V[1] must avoid "7391" collision.
    assert "7392" in payload.masked_text
    assert "HP" in payload.masked_text
    assert "attack" in payload.masked_text
    assert "Red Potion" not in payload.masked_text

    # Simulate fuzzy case/space corruption by free MT.
    fuzzy_gt = "Alex memberi maya zxc 00, BUKAN HP atau attack, dengan 7392 zxc01 dan 7391 emas."
    restored = unshield_text(fuzzy_gt, payload)
    assert restored == (
        r"Alex memberi \N[2] Red Potion, BUKAN HP atau attack, dengan \V[1] \G dan 7391 emas."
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

    # Simulate Google dropping whitespace around <x id="..."/> void tags.
    n1_id = next(k for k, v in payload.inline_map.items() if v == r"\N[1]")
    c2_id = next(iter(payload.pair_map))
    n2_id = next(k for k, v in payload.inline_map.items() if v == r"\N[2]")
    gt_html = (
        f'Berhenti,<x id="{n1_id}"/>! Apakah kamu membawa'
        f'<b id="{c2_id}">Ramuan Merah</b>itu<x id="{n2_id}"/>diminta?'
    )
    restored = unshield_text(gt_html, payload)
    assert restored == (
        r"\n<Raka>Berhenti, \N[1]! Apakah kamu membawa \C[2]Ramuan Merah\C[0] "
        r"itu \N[2] diminta?"
    )
    assert validate_translation(src, restored).valid is True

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
