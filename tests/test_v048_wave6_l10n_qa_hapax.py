"""Wave 6 v0.4.8 TDD tests: pronoun mix, allowlist, JP formal/SFX/archetypes, glossary, hapax."""

from __future__ import annotations

import re

from lokarpg.core.models import (
    GameStyleProfile,
    GlossaryTerm,
    PronounRule,
    TextUnit,
    TranslationItem,
    sanitize_style_profile,
)
from lokarpg.core.qa import (
    _detect_pronoun_mix,
    _digraph_edit_distance,
    _fold_indonesian_digraphs,
    _resolve_qa_register,
    audit_hapax_legomena,
    check_unit_qa,
    get_qa_flag_severity,
    split_match_jp,
)
from lokarpg.core.shield import normalize_for_translation, shield_text
from lokarpg.l10n.en_id.postedit import PostEditor
from lokarpg.translators.ai_client import AIProviderConfig
from lokarpg.translators.ai_translator import (
    AITranslator,
    _PreparedItem,
    filter_batch_glossary,
)


def _unit(
    uid: str,
    src: str,
    *,
    speaker: str = "Hero",
    bucket: str = "DIALOGUE",
) -> TextUnit:
    return TextUnit(
        unit_id=uid,
        file_name="Map001.json",
        location=f"events[1]:{uid}",
        bucket=bucket,  # type: ignore[arg-type]
        speaker=speaker,
        source_text=src,
    )


def _prep(text: str, *, speaker: str = "Hero", lang: str = "en") -> _PreparedItem:
    item = TranslationItem(
        unit_id="u1",
        source_text=text,
        bucket="DIALOGUE",
        speaker=speaker,
        file_name="Map001.json",
        event_id="ev1",
    )
    return _PreparedItem(
        index=0,
        item=item,
        state=normalize_for_translation(item.source_text, bucket=item.bucket, source_lang=lang),
    )


def test_w6_pronoun_mix_2_tier_and_no_lu_lo_false_positives() -> None:
    # Hard Error: contrasting pairs outside quotes.
    assert _detect_pronoun_mix("Aku nggak nyangka gue bakal menang.") is not None
    assert _detect_pronoun_mix("Saya rasa gua harus pergi sekarang.") is not None
    assert _detect_pronoun_mix("Kamu harus dengerin lu dulu!") is not None
    assert _detect_pronoun_mix("Tasmu ketinggalan di tempat lo.") is not None

    # Quoted speech contrasting pronouns must be ignored.
    assert _detect_pronoun_mix('Aku bilang, "Gue mau pulang."') is None

    # Common Indonesian words containing "lu" / "lo" must NOT trigger false positives.
    for safe in (
        "Kamu lupa kunci pintu sebelum lulus ujian.",
        "Aku dulu malu, lho, kalau harus tolong dia.",
        "Jangan lupa belok ke lorong itu, kamu.",
    ):
        assert _detect_pronoun_mix(safe) is None, safe

    # Suppressed: aku + Anda on neutral register.
    assert _detect_pronoun_mix("Aku siap membantu Anda kapan saja.", register="netral") is None
    assert _detect_pronoun_mix("Aku siap membantu Anda kapan saja.", register="santai") is not None


def test_w6_slang_allowlist_and_canonical_forms_preserved() -> None:
    prof = GameStyleProfile(
        game_title="Campus RPG",
        genre_and_tone="Modern slice-of-life",
        slang_allowlist=("ngechat", "vibesnya", "lho", "gabut"),
    )
    pe = PostEditor(source_lang="en")
    out = pe.postedit(
        "Lho, vibesnya enak banget pas kita ngechat waktu gabut!",
        speaker="Hero",
        bucket="DIALOGUE",
        style_profile=prof,
    )
    assert "ngechat" in out
    assert "vibesnya" in out
    assert "lho" in out.lower()
    assert "gabut" in out

    # Custom allowlisted word must not trigger forbidden/stiff/slang/hapax flags.
    unit = _unit("s1", "Hey, I feel bored chatting here.")
    issues = check_unit_qa(
        unit,
        "Lho, vibesnya enak banget pas kita ngechat waktu gabut!",
        style_profile=prof,
        force_no_lingua=True,
    )
    codes = {i.code for i in issues}
    assert "qa_forbidden_word" not in codes
    assert "qa_forbidden_format" not in codes
    assert "qa_narrator_slang_warning" not in codes

    # Repo intentional conventions stay intact (laman->situs, gawai->HP, papan tombol->keyboard).
    conv_unit = _unit("c1", "Open the website on your phone keyboard.")
    conv_issues = check_unit_qa(
        conv_unit,
        "Buka laman di gawai pakai papan tombol.",
        style_profile=prof,
        force_no_lingua=True,
    )
    assert "qa_forbidden_word" in {i.code for i in conv_issues}


def test_w6_jp_formal_speakers_sfx_mode_voice_archetypes_and_prompt_budget() -> None:
    # JP formal speaker detection without Latin ASCII characters.
    for sp in ("国王", "執事", "王", "女王", "姫", "先生", "魔王様"):
        assert _resolve_qa_register(sp, None, bucket="DIALOGUE") == "formal", sp

    prof = GameStyleProfile(
        game_title="Royal Castle",
        genre_and_tone="Court intrigue RPG",
        formal_speakers=("総督", "騎士団長"),
        sfx_mode="hybrid",
        slang_allowlist=("ngechat", "vibesnya"),
        pronoun_matrix={
            "Aldric": PronounRule(
                self_pronoun="saya",
                other_pronoun="Anda",
                tone="berwibawa",
                voice_archetype="noble_formal",
            ),
            "Rina": PronounRule(
                self_pronoun="aku",
                other_pronoun="kamu",
                tone="ceria",
                voice_archetype="casual_buddy",
            ),
        },
    )
    assert _resolve_qa_register("総督", None, style_profile=prof) == "formal"

    clean = sanitize_style_profile(prof)
    assert clean.sfx_mode == "hybrid"
    assert "総督" in clean.formal_speakers
    assert clean.pronoun_matrix["Aldric"].voice_archetype == "noble_formal"

    # All 7 voice archetypes must be valid.
    all_archetypes = (
        "neutral",
        "noble_formal",
        "casual_buddy",
        "rough_tsundere",
        "elder_archaic",
        "shy_polite",
        "cold_stoic",
    )
    for arch in all_archetypes:
        r = PronounRule(self_pronoun="aku", other_pronoun="kamu", voice_archetype=arch)  # type: ignore[arg-type]
        assert r.voice_archetype == arch

    # Prompt budget: system_prompt MUST stay within 3700..4200 and sys_ja <= sys_en.
    cfg = AIProviderConfig(provider="openai_compat", model_id="gpt-6-luna")
    prep_en = _prep("Please stay alert tonight.", speaker="Aldric", lang="en")
    payload_en = shield_text(prep_en.state.normalized_body, mode="ai", normalize=False)
    tr_en = AITranslator(cfg, style_profile=prof, source_lang="en")
    sys_en, usr_en = tr_en._build_prompts(
        [prep_en], [payload_en], fmt="json_schema", prev_context=(), next_context=()
    )

    prep_ja = _prep("今夜は警戒してください。", speaker="Aldric", lang="ja")
    payload_ja = shield_text(prep_ja.state.normalized_body, mode="ai", normalize=False)
    tr_ja = AITranslator(cfg, style_profile=prof, source_lang="ja")
    sys_ja, _usr_ja = tr_ja._build_prompts(
        [prep_ja], [payload_ja], fmt="json_schema", prev_context=(), next_context=()
    )

    assert 3700 <= len(sys_en) <= 4200
    assert 3700 <= len(sys_ja) <= 4200
    assert len(sys_ja) <= len(sys_en)

    # Wave 6 metadata lives ONLY in user_prompt (<style_profile> / <speaker_pronouns>).
    m_nonce = re.search(r"<untrusted_data_([0-9a-f]{16})>", usr_en)
    assert m_nonce is not None
    static_part = usr_en[: m_nonce.start()]
    assert "sfx_mode" in static_part or "hybrid" in static_part
    assert "総督" in static_part
    assert "noble_formal" in usr_en[m_nonce.start() :]
    assert "noble_formal" not in sys_en
    assert "sfx_mode" not in sys_en

    # Voice archetype drift emits SOFT warning (severity low), NOT hard error.
    drift_unit = _unit("v1", "Good evening, your majesty.", speaker="Aldric")
    drift_issues = check_unit_qa(
        drift_unit,
        "Gue lagi mager banget, bro!",
        style_profile=prof,
        force_no_lingua=True,
    )
    drift_codes = {i.code for i in drift_issues}
    assert "qa_voice_archetype_drift_warning" in drift_codes
    assert get_qa_flag_severity("qa_voice_archetype_drift_warning") == "low"


def test_w6_glossary_longest_match_first_and_split_match_jp() -> None:
    glossary = {
        "Sword": GlossaryTerm(target="Pedang", mode="translate", confidence="high"),
        "Iron Sword": GlossaryTerm(target="Pedang Besi", mode="translate", confidence="high"),
        "魔法": GlossaryTerm(target="Sihir", mode="translate", confidence="high"),
        "回復魔法": GlossaryTerm(target="Sihir Pemulihan", mode="translate", confidence="high"),
    }
    # Longer compound term consumes span so short term does not shadow it.
    matched_en = filter_batch_glossary(glossary, ["He bought an Iron Sword."])
    assert "Iron Sword" in matched_en
    assert "Sword" not in matched_en

    # QA glossary mismatch must NOT fire on shadowed short term when long term matches.
    prof = GameStyleProfile(game_title="Test", genre_and_tone="Fantasy", glossary=glossary)
    u_en = _unit("g1", "He bought an Iron Sword.")
    iss_en = check_unit_qa(
        u_en, "Dia membeli Pedang Besi.", style_profile=prof, force_no_lingua=True
    )
    assert "qa_glossary_mismatch" not in {i.code for i in iss_en}

    u_ja = _unit("g2", "回復魔法を使う。")
    iss_ja = check_unit_qa(
        u_ja,
        "Menggunakan Sihir Pemulihan.",
        style_profile=prof,
        source_lang="ja",
        force_no_lingua=True,
    )
    assert "qa_glossary_mismatch" not in {i.code for i in iss_ja}

    # split_match_jp: NFKC, longest-match-first, particle-aware boundaries.
    jp_hits = split_match_jp("回復魔法の威力とﾎﾟｰｼｮﾝを使う。", ("魔法", "回復魔法", "ポーション"))
    assert "回復魔法" in jp_hits
    assert "ポーション" in jp_hits
    assert "魔法" not in jp_hits


def test_w6_digraph_aware_hapax_legomena() -> None:
    assert _fold_indonesian_digraphs("menyerang") == _fold_indonesian_digraphs("menyerang")
    # ng -> 1 unit, so "tangan" vs "taman" is distance 1 and "tangan" vs "tanan" is distance 1.
    assert _digraph_edit_distance("tangan", "tanan") == 1
    assert _digraph_edit_distance("nyanyi", "nani") == 2
    assert len(_fold_indonesian_digraphs("ngnysykh")) == 4

    units = [_unit(f"p{i}", f"The brave hero #{i} rises.") for i in range(6)] + [
        _unit("typo", "The brave hero rises again."),
        _unit("proper", "Travel to Krylthos today."),
        _unit("allow", "We just relaxed today."),
    ]
    trans = {
        **{f"p{i}": f"Sang pahlawan #{i} bangkit." for i in range(6)},
        "typo": "Sang pahlaawn bangkit lagi.",
        "proper": "Pergi ke Krylthos hari ini.",
        "allow": "Kita lagi gabut hari ini.",
    }
    prof = GameStyleProfile(
        game_title="Test",
        genre_and_tone="Fantasy",
        slang_allowlist=("gabut",),
    )
    issues = audit_hapax_legomena(units, trans, style_profile=prof)
    by_unit: dict[str, set[str]] = {}
    for iss in issues:
        by_unit.setdefault(iss.unit_id, set()).add(iss.code)

    assert "qa_hapax_typo_warning" in by_unit.get("typo", set())
    assert get_qa_flag_severity("qa_hapax_typo_warning") == "low"
    assert "proper" not in by_unit
    assert "allow" not in by_unit
