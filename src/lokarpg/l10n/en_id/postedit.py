"""Token-safe Indonesian deterministic post-editor driven by YAML rules."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml

from lokarpg._paths import EN_ID_DATA_DIR
from lokarpg.core.models import EscapeToken, UnitBucket
from lokarpg.core.shield import (
    STAT_ACRONYMS,
    extract_inline_speaker_prefix,
    split_text_with_terms,
    tokenize_mv_escapes,
)

DEFAULT_POSTEDIT_RULES_PATH = EN_ID_DATA_DIR / "postedit_rules_id.yaml"
DEFAULT_FORBIDDEN_WORDS_PATH = EN_ID_DATA_DIR / "forbidden_words_id.yaml"
_DECADE_FIX_RE = re.compile(r"(?:tahun[ \t]+)?\b(\d{2})-an\b", re.IGNORECASE)

RegisterKind = Literal["santai", "netral", "formal"]
_LEADING_NAMEBOX_PREFIX_RE = re.compile(r"^\\(?:nd[cr]?|nt[cr]?|n[cr]?)<[^>]+>", re.IGNORECASE)
_LEADING_NAMEBOX_RE = re.compile(r"^\\(?:nd[cr]?|nt[cr]?|n[cr]?)<[^>]+>$", re.IGNORECASE)
_SPACE_BEFORE_PUNCT_RE = re.compile(r"[ \t]+([?!,;]|:(?![)D(\[/PpOo*]|3(?![0-9])))")
_SPACE_BEFORE_ELLIPSIS_RE = re.compile(r"[ \t]+(\.{3}|…)")
_ELLIPSIS_BEFORE_WORD_RE = re.compile(r"(\.{3}|…)(?=[A-Za-z0-9])")
_SPACE_BEFORE_PERIOD_RE = re.compile(r"[ \t]+(\.)(?!\.)")
_TRAILING_MULTI_DOT_RE = re.compile(r"(?<=[^\s.])\.{4,}(?=[!?\"'”’»)\]]*(?:$|\s))")
_MULTI_SPACE_RE = re.compile(r" {2,}")
_SENTENCE_END_RE = re.compile(r"(?:[.!?…][\"')\]”’»]*|:(?![)D(\[/PpOo*]|3(?![0-9]))[\"'\]”’»]*)$")
_LEADING_OPENERS_RE = re.compile(r'^[ \t"\'(\[“‘—–\-~♪«]*$')
_AFTER_SENTENCE_END_RE = re.compile(
    r'(?:[.!?…]["\')\]»]*|:(?![)D(\[/PpOo*]|3(?![0-9]))["\'\]»]*|\n)'
    r'["\'(\[—–\-~♪« \t]*$'
)
_CURVED_QUOTE_TRANS = str.maketrans({"“": '"', "”": '"', "‘": "'", "’": "'"})
_LOWERCASE_PRONOUN_RE = re.compile(r"(?<!\w)(?:aku|kamu)(?!\w)")
_MID_SENTENCE_TITLE_PRONOUN_RE = re.compile(r"(?<![\w-])(?:Aku|Kamu)(?!\w)")
_STUTTER_PRONOUN_RE = re.compile(r"(?<!\w)([A-Za-z])-(saya|anda)(?!\w)", re.IGNORECASE)
_CROSS_LETTER_STUTTER_RE = re.compile(r"(?<![\w-])([A-Za-z])-([A-Za-z]{2,})(?![\w-])")
_NON_STUTTER_HYPHEN_COMPOUNDS: frozenset[str] = frozenset(
    {
        "e-mail",
        "e-book",
        "e-card",
        "e-commerce",
        "e-money",
        "e-wallet",
        "e-learning",
        "e-ticket",
        "e-sport",
        "e-sports",
        "e-ktp",
        "e-toll",
        "e-banking",
        "e-voting",
        "e-sim",
        "e-shop",
        "e-pass",
        "e-paper",
        "x-ray",
        "x-rays",
        "t-shirt",
        "t-shirts",
        "t-bone",
        "t-rex",
        "t-cell",
        "t-cells",
        "t-junction",
        "d-pad",
        "d-pads",
        "d-day",
        "u-turn",
        "u-turns",
        "u-boat",
        "k-pop",
        "j-pop",
        "c-pop",
        "j-rock",
        "j-rpg",
        "k-drama",
        "v-neck",
        "v-tuber",
        "v-sync",
        "g-sync",
        "g-force",
        "g-spot",
        "g-string",
        "x-wing",
        "x-axis",
        "y-axis",
        "z-axis",
        "x-factor",
        "x-men",
        "x-chromosome",
        "y-chromosome",
        "o-ring",
        "i-beam",
        "c-section",
        "n-word",
        "f-word",
        "b-movie",
        "b-boy",
        "a-list",
        "b-list",
        "c-list",
        "a-team",
        "b-team",
        "a-frame",
        "h-frame",
        "l-shape",
        "u-shape",
        "v-shape",
        "s-curve",
        "a-side",
        "b-side",
        "s-rank",
        "a-rank",
        "b-rank",
        "c-rank",
        "d-rank",
        "e-rank",
        "f-rank",
        "s-tier",
        "a-tier",
        "b-tier",
        "c-tier",
        "d-tier",
        "e-tier",
        "f-tier",
        "s-class",
        "a-class",
        "b-class",
        "c-class",
        "d-class",
        "e-class",
        "f-class",
    }
)
_NON_STUTTER_ENGLISH_STEMS: frozenset[str] = frozenset(
    {
        "rank",
        "ranks",
        "tier",
        "tiers",
        "class",
        "classes",
        "grade",
        "grades",
        "mail",
        "mails",
        "ray",
        "rays",
        "shirt",
        "shirts",
        "pad",
        "pads",
        "turn",
        "turns",
        "pop",
        "rock",
        "drama",
        "sync",
        "ktp",
    }
)
_STUTTER_PRONOUN_BUCKETS: frozenset[str] = frozenset({"DIALOGUE", "CHOICE", "SCROLL"})
_SRC_TAG_RIGHT_RE = re.compile(r",\s*right\?", re.IGNORECASE)
_SRC_LEFT_RIGHT_RE = re.compile(r"\bleft\s*,\s*right\?", re.IGNORECASE)
_ID_TAG_KANAN_RE = re.compile(r",\s*kanan\?", re.IGNORECASE)
_SOURCE_TAG_KANAN_BUCKETS: frozenset[str] = frozenset({"DIALOGUE", "CHOICE"})
DEFAULT_DEITY_NYA_WHITELIST: frozenset[str] = frozenset(
    {
        "tuhan",
        "allah",
        "firman",
        "sabda",
        "rahmat",
        "hadirat",
        "surga",
        "hamba",
        "umat",
        "karunia",
        "hidayah",
        "magfirah",
        "mukjizat",
        "ridho",
        "rida",
        "anugerah",
    }
)
DEFAULT_AMBIGUOUS_DEITY_NYA_STEMS: frozenset[str] = frozenset(
    {
        "kehendak",
        "berkat",
        "berkah",
        "takdir",
        "kuasa",
        "ajaran",
        "kasih",
        "ciptaan",
        "murka",
        "ampunan",
        "perlindungan",
        "petunjuk",
        "nama",
        "jalan",
        "sisi",
    }
)
_DEITY_CONTEXT_RE = re.compile(
    r"\b(?:tuhan|allah|dewa|dewi|yang\s+maha|doa(?:ku|mu|nya)?|berdoa|gereja|kuil|"
    r"pendeta|suci|ibadah|altar|salib|ilahi|malaikat|kitab|kudus)\b",
    re.IGNORECASE,
)
_MISUSED_DEITY_NYA_RE = re.compile(r"\b([A-Za-z]{2,})-Nya\b")
_CLITIC_HYPHEN_RE = re.compile(r"(?<!\w)([A-Za-z]{2,})-(ku|mu|nya|KU|MU|NYA)(?!\w)")
_CLITIC_HYPHEN_STOP_STEMS: frozenset[str] = frozenset({"ku", "mu", "nya", "di", "ke", "se"})
_DUP_NEGATION_RE = re.compile(
    r"(?<![\w-])(jangan|tidak|nggak|bukan)[ \t]+(\1)(?![\w-])",
    re.IGNORECASE,
)
_DUP_CLITIC_HYPHEN_RE = re.compile(
    r"(?<!\w)([A-Za-z]{2,})-(ku|mu|nya)-\2(?!\w)",
    re.IGNORECASE,
)
_DUP_CLITIC_ATTACHED_RE = re.compile(
    r"(?<!\w)([A-Za-z]{2,})(ku|mu|nya)-\2(?!\w)",
    re.IGNORECASE,
)
_DOUBLE_CLITIC_SAFE_BASES: frozenset[str] = frozenset(
    {
        "buku",
        "kuku",
        "suku",
        "saku",
        "laku",
        "paku",
        "baku",
        "aku",
        "daku",
        "siku",
        "kaku",
        "beku",
        "liku",
        "duku",
        "bangku",
        "tungku",
        "tamu",
        "ilmu",
        "jamu",
        "kamu",
        "temu",
        "semu",
        "ramu",
        "jemu",
        "tanya",
        "nanya",
        "hanya",
        "punya",
        "nyonya",
    }
)
_DOUBLE_NYA_SAFE_STEMS: tuple[str, ...] = ("tanya", "nanya", "hanya", "punya", "nyonya")
_DOUBLE_NYA_RE = re.compile(r"\b([A-Za-z]+?)(nya)nya\b", re.IGNORECASE)
_ACRONYM_RE = re.compile(r"\b(?:" + "|".join(sorted(STAT_ACRONYMS, key=len, reverse=True)) + r")\b")
_PRINTING_ESCAPE_KINDS: frozenset[str] = frozenset(
    {"ESCAPE_CORE", "ESCAPE_NESTED", "ESCAPE_PRINTF", "ESCAPE_LITERAL"}
)
_ICON_ESCAPE_PREFIX_RE = re.compile(r"^\\(?:i|ii|iw|ia|is|it)\[", re.IGNORECASE)
_PROSE_OPENERS_STRIP = " \t\"'([{“‘—–-~♪«." + "…"
_URL_START_RE = re.compile(r"^(?:https?://|www\.)", re.IGNORECASE)
_QUANTITY_PREFIX_RE = re.compile(r"^x\d+\b", re.IGNORECASE)


@dataclass(frozen=True)
class _CompiledRule:
    regex: re.Pattern[str]
    replacement: str
    preserve_initial_case: bool
    sentence_start_case: bool = False
    buckets: frozenset[str] | None = None
    registers: frozenset[str] | None = None
    replace_group: int | None = None


@dataclass(frozen=True)
class _LeetspeakStemRule:
    regex: re.Pattern[str]
    replacement: str


@dataclass(frozen=True)
class _PossessiveClitics:
    registers: frozenset[str]
    buckets: frozenset[str]
    first_person_re: re.Pattern[str]
    second_person_re: re.Pattern[str]


def _compile_rule(entry: dict[str, Any]) -> _CompiledRule:
    pattern = str(entry["pattern"])
    replacement = str(entry["replacement"])
    preserve_initial_case = bool(entry.get("preserve_initial_case", False))
    sentence_start_case = bool(entry.get("sentence_start_case", False))
    case_sensitive = bool(entry.get("case_sensitive", False))
    next_capitalized = bool(entry.get("next_capitalized", False))
    is_regex = bool(entry.get("regex", False))
    raw_replace_group = entry.get("replace_group")
    replace_group = int(raw_replace_group) if raw_replace_group is not None else None
    raw_buckets = entry.get("buckets")
    buckets = frozenset(str(b).strip().upper() for b in raw_buckets) if raw_buckets else None
    raw_registers = entry.get("registers")
    registers = frozenset(str(r).strip().lower() for r in raw_registers) if raw_registers else None

    flags = 0 if case_sensitive else re.IGNORECASE
    if is_regex:
        regex = re.compile(pattern, flags)
    else:
        left = r"(?<!\w)" if pattern[0].isalnum() or pattern[0] == "_" else ""
        if next_capitalized:
            right = r"(?=[ \t]+(?-i:[A-Z]))"
        elif pattern[-1].isalnum() or pattern[-1] == "_":
            right = r"(?!\w)"
        else:
            right = ""
        regex = re.compile(f"{left}{re.escape(pattern)}{right}", flags)

    return _CompiledRule(
        regex=regex,
        replacement=replacement,
        preserve_initial_case=preserve_initial_case,
        sentence_start_case=sentence_start_case,
        buckets=buckets,
        registers=registers,
        replace_group=replace_group,
    )


def _compile_leetspeak_stem(entry: dict[str, Any]) -> _LeetspeakStemRule:
    pattern = str(entry["pattern"])
    replacement = str(entry["replacement"])
    regex = re.compile(
        rf"(?<!\w)({re.escape(pattern)})(?:-?(nya|ku|mu)|(l))?(?!\w)",
        re.IGNORECASE,
    )
    return _LeetspeakStemRule(regex=regex, replacement=replacement)


def _apply_leetspeak_stems(
    text: str,
    rules: Sequence[_LeetspeakStemRule],
) -> str:
    out = text
    for rule in rules:
        rep = rule.replacement

        def repl(match: re.Match[str], base: str = rep) -> str:
            full = match.group(0)
            stem = match.group(1)
            suffix = match.group(2) or match.group(3) or ""
            if full.isupper():
                return f"{base}{suffix}".upper()
            if stem.isupper():
                return f"{base.upper()}{suffix.lower()}"
            if stem and stem[0].isupper():
                return f"{base[0].upper()}{base[1:]}{suffix.lower()}"
            return f"{base.lower()}{suffix.lower()}"

        out = rule.regex.sub(repl, out)
    return out


def _is_match_at_sentence_start(span: str, start: int, span_starts_sentence: bool) -> bool:
    prefix = span[:start]
    if span_starts_sentence and _LEADING_OPENERS_RE.match(prefix):
        return True
    normalized_prefix = prefix.translate(_CURVED_QUOTE_TRANS)
    return bool(_AFTER_SENTENCE_END_RE.search(normalized_prefix))


def _is_source_all_caps(source_text: str | None) -> bool | None:
    if source_text is None:
        return None
    tokens = tokenize_mv_escapes(source_text)
    plain = "".join(t.raw for t in tokens if t.kind == "TEXT")
    stripped = _ACRONYM_RE.sub("", plain)
    upper_count = sum(1 for ch in stripped if ch.isupper())
    lower_count = sum(1 for ch in stripped if ch.islower())
    return upper_count > 1 and lower_count == 0


def _local_sentence_window(src: str, start: int, end: int) -> tuple[str, str]:
    sent_seps = {".", "!", "?", "…", "\n"}
    left_idx = start
    while left_idx > 0 and src[left_idx - 1] not in sent_seps:
        left_idx -= 1
    right_idx = end
    length = len(src)
    while right_idx < length and src[right_idx] not in sent_seps:
        right_idx += 1
    return src[left_idx:start], src[end:right_idx]


def _keep_upper_sentence_pronoun(
    src: str,
    start: int,
    end: int,
    matched: str,
    source_all_caps: bool | None,
) -> bool:
    if not (matched.isupper() and len(matched) > 1):
        return False
    left_ctx, right_ctx = _local_sentence_window(src, start, end)
    other_chars = left_ctx + right_ctx
    if any(ch.islower() for ch in other_chars):
        return False
    if any(ch.isalpha() for ch in other_chars):
        return True
    return source_all_caps is not False


def _compile_possessive_clitics(cfg: Any) -> _PossessiveClitics | None:
    if not isinstance(cfg, Mapping):
        return None
    raw_nouns = [str(n).strip() for n in cfg.get("nouns", []) if str(n).strip()]
    if not raw_nouns:
        return None
    unique_nouns = sorted(set(raw_nouns), key=lambda item: (-len(item), item))
    noun_alt = "|".join(re.escape(n) for n in unique_nouns)
    registers = frozenset(
        str(r).strip().lower() for r in cfg.get("registers", ("santai", "netral"))
    )
    buckets = frozenset(str(b).strip().upper() for b in cfg.get("buckets", ("DIALOGUE", "CHOICE")))
    return _PossessiveClitics(
        registers=registers,
        buckets=buckets,
        first_person_re=re.compile(rf"(?<!\w)({noun_alt})[ \t]+(?:saya|aku)(?!\w)", re.IGNORECASE),
        second_person_re=re.compile(
            rf"(?<!\w)({noun_alt})[ \t]+(?:anda|kamu)(?!\w)",
            re.IGNORECASE,
        ),
    )


def _apply_possessive_clitics(text: str, clitics: _PossessiveClitics) -> str:
    def _sub(pattern: re.Pattern[str], suffix: str, src: str) -> str:
        def repl(match: re.Match[str]) -> str:
            noun = match.group(1)
            if match.group(0).isupper() and len(match.group(0)) > 1:
                return f"{noun.upper()}{suffix.upper()}"
            return f"{noun}{suffix}"

        return pattern.sub(repl, src)

    out = _sub(clitics.first_person_re, "ku", text)
    return _sub(clitics.second_person_re, "mu", out)


def _apply_stutter_pronouns(
    text: str,
    *,
    span_starts_sentence: bool,
    source_all_caps: bool | None,
) -> str:
    def repl(match: re.Match[str]) -> str:
        matched = match.group(0)
        pronoun = match.group(2).lower()
        target = "a-aku" if pronoun == "saya" else "k-kamu"
        if _keep_upper_sentence_pronoun(
            text,
            match.start(),
            match.end(),
            matched,
            source_all_caps,
        ):
            return target.upper()
        if _is_match_at_sentence_start(text, match.start(), span_starts_sentence):
            return target[0].upper() + target[1:]
        return target

    return _STUTTER_PRONOUN_RE.sub(repl, text)


def _normalize_cross_letter_stutters(text: str) -> str:
    """Align mismatched 1-letter stutter prefixes (e.g. A-Senang -> S-Senang) safely."""

    def repl(match: re.Match[str]) -> str:
        full = match.group(0)
        prefix, stem = match.group(1), match.group(2)
        if prefix.lower() == stem[0].lower():
            return full
        lower_full = full.lower()
        lower_stem = stem.lower()
        if lower_full in _NON_STUTTER_HYPHEN_COMPOUNDS or lower_stem in _NON_STUTTER_ENGLISH_STEMS:
            return full
        lead = stem[0].upper() if prefix.isupper() else stem[0].lower()
        return f"{lead}-{stem}"

    return _CROSS_LETTER_STUTTER_RE.sub(repl, text)


def _fix_source_tag_kanan(
    text: str,
    *,
    register: RegisterKind,
    source_all_caps: bool | None,
) -> str:
    rep = ", bukan?" if register == "formal" else ", kan?"

    def repl(match: re.Match[str]) -> str:
        if _keep_upper_sentence_pronoun(
            text,
            match.start(),
            match.end(),
            match.group(0),
            source_all_caps,
        ):
            return rep.upper()
        return rep

    return _ID_TAG_KANAN_RE.sub(repl, text)


def has_deity_context_in_text(text: str) -> bool:
    """Return True when unit-level plain text contains explicit religious/deity context."""
    if not text:
        return False
    plain = " ".join(tok.raw for tok in tokenize_mv_escapes(text) if tok.kind == "TEXT")
    return _DEITY_CONTEXT_RE.search(plain) is not None


def _fix_misused_deity_nya(
    text: str,
    whitelist: frozenset[str],
    *,
    ambiguous_stems: frozenset[str] = DEFAULT_AMBIGUOUS_DEITY_NYA_STEMS,
    has_deity_context: bool = False,
) -> str:
    def repl(match: re.Match[str]) -> str:
        stem = match.group(1)
        lowered = stem.lower()
        if lowered in whitelist or (has_deity_context and lowered in ambiguous_stems):
            return match.group(0)
        return f"{stem}nya"

    return _MISUSED_DEITY_NYA_RE.sub(repl, text)


def _fix_duplicate_negations(text: str) -> str:
    """Collapse cross-case and non-idiomatic duplicate negations while sparing idioms/stutters."""

    def repl(match: re.Match[str]) -> str:
        first, second = match.group(1), match.group(2)
        if first.isupper():
            return first
        if second.isupper():
            return second
        if first.lower() == "jangan":
            return match.group(0)
        return first

    return _DUP_NEGATION_RE.sub(repl, text)


def _fix_duplicate_clitics(text: str) -> str:
    """Collapse doubled -ku/-mu/-nya clitics in 2 passes while protecting ID base words."""
    out = _DUP_CLITIC_HYPHEN_RE.sub(r"\1-\2", text)

    def repl_attached(match: re.Match[str]) -> str:
        stem, clitic = match.group(1), match.group(2)
        base_word = f"{stem}{clitic}"
        if base_word.lower() in _DOUBLE_CLITIC_SAFE_BASES:
            return match.group(0)
        return base_word

    return _DUP_CLITIC_ATTACHED_RE.sub(repl_attached, out)


def _fix_clitic_hyphens(text: str) -> str:
    """Attach -ku/-mu/-nya clitics while sparing prefixes, stutters, and reduplication."""

    def repl(match: re.Match[str]) -> str:
        stem, clitic = match.group(1), match.group(2)
        if stem.lower() in _CLITIC_HYPHEN_STOP_STEMS:
            return match.group(0)
        if stem.isupper() and (clitic.isupper() or clitic.islower()):
            return f"{stem}{clitic}"
        if clitic.islower() and (stem.islower() or (stem[0].isupper() and stem[1:].islower())):
            return f"{stem}{clitic}"
        return match.group(0)

    return _CLITIC_HYPHEN_RE.sub(repl, text)


def _fix_double_nya(text: str) -> str:
    def repl(match: re.Match[str]) -> str:
        base = f"{match.group(1)}{match.group(2)}"
        if base.lower().endswith(_DOUBLE_NYA_SAFE_STEMS):
            return match.group(0)
        return base

    return _DOUBLE_NYA_RE.sub(repl, text)


def _preserve_replacement_case(matched: str, rep: str) -> str:
    if matched.isupper() and len(matched) > 1:
        return rep.upper()
    if matched and matched[0].isupper():
        return rep[0].upper() + rep[1:]
    return rep[0].lower() + rep[1:]


def _apply_compiled_rules(
    text: str,
    rules: Sequence[_CompiledRule],
    *,
    bucket: str,
    register: str | None = None,
    span_starts_sentence: bool = True,
    source_all_caps: bool | None = None,
) -> str:
    bucket_key = bucket.strip().upper()
    register_key = register.strip().lower() if register is not None else None
    out = text
    for rule in rules:
        if rule.buckets is not None and bucket_key not in rule.buckets:
            continue
        if rule.registers is not None and (
            register_key is None or register_key not in rule.registers
        ):
            continue
        if rule.replace_group is not None:

            def group_repl(
                match: re.Match[str],
                rep: str = rule.replacement,
                grp: int = rule.replace_group,
                preserve: bool = rule.preserve_initial_case,
            ) -> str:
                g_start, g_end = match.span(grp)
                m_start = match.start()
                rel_start = g_start - m_start
                rel_end = g_end - m_start
                full = match.group(0)
                target_tok = match.group(grp)
                rep_val = _preserve_replacement_case(target_tok, rep) if preserve else rep
                return f"{full[:rel_start]}{rep_val}{full[rel_end:]}"

            out = rule.regex.sub(group_repl, out)
        elif rule.sentence_start_case:

            def sent_repl(
                match: re.Match[str],
                rep: str = rule.replacement,
                src: str = out,
            ) -> str:
                matched = match.group(0)
                if _keep_upper_sentence_pronoun(
                    src,
                    match.start(),
                    match.end(),
                    matched,
                    source_all_caps,
                ):
                    return rep.upper()
                if _is_match_at_sentence_start(src, match.start(), span_starts_sentence):
                    return rep[0].upper() + rep[1:]
                return rep[0].lower() + rep[1:]

            out = rule.regex.sub(sent_repl, out)
        elif rule.preserve_initial_case:

            def repl(match: re.Match[str], rep: str = rule.replacement) -> str:
                return _preserve_replacement_case(match.group(0), rep)

            out = rule.regex.sub(repl, out)
        else:
            out = rule.regex.sub(rule.replacement, out)
    return out


def _source_ends_with_three_dots(source_text: str | None) -> bool:
    """Return True when source ends with exact three dots, ignoring trailing escapes and closers."""
    if not source_text:
        return False
    for tok in reversed(tokenize_mv_escapes(source_text)):
        if tok.kind != "TEXT":
            if tok.kind in _PRINTING_ESCAPE_KINDS and not _ICON_ESCAPE_PREFIX_RE.match(tok.raw):
                return False
            continue
        rem = tok.raw.rstrip(" \t\r\n\"'”’»)]")
        if not rem:
            continue
        return re.search(r"(?<!\.)\.{3}$", rem) is not None
    return False


def _cleanup_punctuation(
    text: str,
    *,
    preserve_leading_indent: bool = True,
    collapse_trailing_ellipsis: bool = False,
) -> str:
    out = text.replace("‽", "?!").translate(_CURVED_QUOTE_TRANS)
    out = _SPACE_BEFORE_PUNCT_RE.sub(r"\1", out)
    out = _SPACE_BEFORE_ELLIPSIS_RE.sub(r"\1", out)
    out = _ELLIPSIS_BEFORE_WORD_RE.sub(r"\1 ", out)
    out = _SPACE_BEFORE_PERIOD_RE.sub(r"\1", out)
    if collapse_trailing_ellipsis:
        out = _TRAILING_MULTI_DOT_RE.sub("...", out)
    if not preserve_leading_indent:
        return _MULTI_SPACE_RE.sub(" ", out)
    lead_len = len(out) - len(out.lstrip(" \t"))
    return out[:lead_len] + _MULTI_SPACE_RE.sub(" ", out[lead_len:])


def _is_zero_width_prefix_code(token_raw: str) -> bool:
    lower = token_raw.lower()
    if lower in ("\\c[0]", "\\c"):
        return False
    if lower.startswith("\\c["):
        return True
    if lower in ("\\fi", "\\fb", "\\{"):
        return True
    return lower.startswith("\\fs[")


def _capitalize_leading_word(text: str) -> str:
    for idx, ch in enumerate(text):
        if ch in (" ", "\t"):
            continue
        if ch.isalpha():
            return f"{text[:idx]}{ch.upper()}{text[idx + 1 :]}"
        return text
    return text


def _strip_leading_prose_openers(text: str) -> tuple[int, str]:
    stripped = text.lstrip(_PROSE_OPENERS_STRIP)
    return len(text) - len(stripped), stripped


def _is_non_capitalizable_prose_start(rem: str) -> bool:
    return bool(_URL_START_RE.match(rem) or _QUANTITY_PREFIX_RE.match(rem))


def _source_body_starts_upper(source_text: str | None, *, bucket: UnitBucket) -> bool:
    if not source_text:
        return False
    work = source_text.lstrip(" \t")
    namebox_match = _LEADING_NAMEBOX_PREFIX_RE.match(work)
    if namebox_match is not None:
        work = work[len(namebox_match.group(0)) :]
    if bucket == "DIALOGUE":
        sp_prefix, _ = extract_inline_speaker_prefix(work)
        if sp_prefix:
            work = work[len(sp_prefix) :]
    for tok in tokenize_mv_escapes(work):
        if tok.kind != "TEXT":
            if (
                (tok.kind == "ESCAPE_YANFLY" and _LEADING_NAMEBOX_RE.match(tok.raw))
                or _ICON_ESCAPE_PREFIX_RE.match(tok.raw)
                or tok.kind not in _PRINTING_ESCAPE_KINDS
            ):
                continue
            return False
        _, rem = _strip_leading_prose_openers(tok.raw)
        if not rem:
            continue
        if _is_non_capitalizable_prose_start(rem):
            return False
        return rem[0].isalpha() and rem[0].isupper()
    return False


def _capitalize_leading_prose_alpha(text: str) -> tuple[str, bool]:
    """Capitalize first non-opener alpha if safe; return (updated, resolved)."""
    lead_len, rem = _strip_leading_prose_openers(text)
    if not rem:
        return text, False
    if _is_non_capitalizable_prose_start(rem) or not rem[0].isalpha():
        return text, True
    if rem[0].islower():
        return f"{text[:lead_len]}{rem[0].upper()}{rem[1:]}", True
    return text, True


class PostEditor:
    """Applies register pronouns, RPG calque fixes, and punctuation polish safely."""

    def __init__(
        self,
        rules_path: Path | None = None,
        *,
        forbidden_words_path: Path | None = None,
        default_register: RegisterKind | None = None,
        extra_replacements: Sequence[Mapping[str, Any]] = (),
    ) -> None:
        path = rules_path or DEFAULT_POSTEDIT_RULES_PATH
        raw_bytes = path.read_bytes()
        base_rules_hash = hashlib.sha256(raw_bytes).hexdigest()
        raw = yaml.safe_load(raw_bytes.decode("utf-8"))
        if not isinstance(raw, dict):
            raise TypeError(f"Expected mapping in post-edit rules: {path}")

        fw_path = forbidden_words_path or DEFAULT_FORBIDDEN_WORDS_PATH
        fw_bytes = fw_path.read_bytes()
        self.forbidden_words_hash: str = hashlib.sha256(fw_bytes).hexdigest()
        fw_raw = yaml.safe_load(fw_bytes.decode("utf-8")) or {}
        if not isinstance(fw_raw, dict):
            raise TypeError(f"Expected mapping in forbidden words rules: {fw_path}")
        extra_repl_list = list(extra_replacements)
        if extra_repl_list:
            extra_hash = hashlib.sha256(
                yaml.safe_dump(extra_repl_list, sort_keys=True, allow_unicode=True).encode("utf-8")
            ).hexdigest()
            self.rules_hash = hashlib.sha256(
                f"{base_rules_hash}:{self.forbidden_words_hash}:{extra_hash}".encode()
            ).hexdigest()
        else:
            self.rules_hash = hashlib.sha256(
                f"{base_rules_hash}:{self.forbidden_words_hash}".encode()
            ).hexdigest()
        self._forbidden_replacements: tuple[_CompiledRule, ...] = tuple(
            _compile_rule(item)
            for item in (*(fw_raw.get("replacements", []) or []), *extra_repl_list)
        )
        self._leetspeak_stems: tuple[_LeetspeakStemRule, ...] = tuple(
            _compile_leetspeak_stem(item) for item in fw_raw.get("mt_leetspeak_stems", []) or []
        )
        self._decade_fix_enabled: bool = bool(fw_raw.get("decade_fix", False))

        self.default_register: RegisterKind = default_register or raw.get(
            "default_register", "santai"
        )
        self.formal_speakers: frozenset[str] = frozenset(
            str(s).strip().lower() for s in raw.get("formal_speakers", [])
        )
        self.formal_face_names: frozenset[str] = frozenset(
            str(f).strip().lower() for f in raw.get("formal_face_names", [])
        )
        self.capitalize_after_color: bool = bool(
            raw.get("capitalize_after_color_at_sentence_start", True)
        )
        raw_deity = raw.get("deity_nya_whitelist")
        raw_ambiguous = raw.get("ambiguous_deity_nya_stems")
        if raw_deity is not None:
            self.deity_nya_whitelist: frozenset[str] = frozenset(
                str(w).strip().lower() for w in raw_deity if str(w).strip()
            )
            self.ambiguous_deity_nya_stems: frozenset[str] = (
                frozenset(str(w).strip().lower() for w in raw_ambiguous if str(w).strip())
                if raw_ambiguous is not None
                else frozenset()
            )
        else:
            self.deity_nya_whitelist = DEFAULT_DEITY_NYA_WHITELIST
            self.ambiguous_deity_nya_stems = (
                frozenset(str(w).strip().lower() for w in raw_ambiguous if str(w).strip())
                if raw_ambiguous is not None
                else DEFAULT_AMBIGUOUS_DEITY_NYA_STEMS
            )

        self._possessive_clitics = _compile_possessive_clitics(raw.get("possessive_clitics"))
        casual_dialogue = tuple(
            _compile_rule(item) for item in raw.get("casual_dialogue_rules", []) or []
        )
        raw_registers = raw.get("registers", {})
        self._register_rules: dict[str, tuple[_CompiledRule, ...]] = {}
        for reg_name in ("santai", "netral", "formal", *raw_registers.keys()):
            if reg_name in self._register_rules:
                continue
            reg_items = tuple(_compile_rule(item) for item in raw_registers.get(reg_name) or [])
            if reg_name in ("santai", "netral"):
                self._register_rules[reg_name] = casual_dialogue + reg_items
            else:
                self._register_rules[reg_name] = reg_items
        calques = raw.get("calques", {})
        self._global_calques: tuple[_CompiledRule, ...] = tuple(
            _compile_rule(item) for item in calques.get("global", [])
        )
        self._bucket_calques: dict[str, tuple[_CompiledRule, ...]] = {
            bucket_name: tuple(_compile_rule(item) for item in items or [])
            for bucket_name, items in calques.get("by_bucket", {}).items()
        }
        self._interjections: tuple[_CompiledRule, ...] = tuple(
            _compile_rule(item) for item in raw.get("interjections_and_honorifics", [])
        )

    def resolve_register(
        self,
        speaker: str,
        speaker_style: str | None = None,
        *,
        bucket: UnitBucket = "DIALOGUE",
        style_profile: Any | None = None,
    ) -> RegisterKind:
        """Choose Indonesian register from explicit style or formal speaker titles."""
        if speaker_style in ("santai", "netral", "formal"):
            return speaker_style

        bucket_key = bucket.strip().upper()
        speaker_lower = speaker.strip().lower()
        if speaker_lower == "narrator":
            narrator_rule = (
                style_profile.pronoun_matrix.get("NARRATOR")
                if style_profile is not None and hasattr(style_profile, "pronoun_matrix")
                else None
            )
            narrator_tier = (
                getattr(narrator_rule, "casualness_tier", None)
                if narrator_rule is not None
                else None
            )
            if bucket_key in ("SCROLL", "UI_MENU", "BATTLE_LOG"):
                if narrator_tier == "tier_3_sangat_gaul":
                    return self.default_register
                return "netral"
            if narrator_tier == "tier_1_sopan_santai":
                return "netral"
            return self.default_register

        if speaker_lower.startswith("face:"):
            raw_face = speaker_lower[5:]
            base_face = raw_face.rsplit("_", 1)[0]
            if raw_face in self.formal_face_names or base_face in self.formal_face_names:
                return "formal"

        speaker_words = set(re.findall(r"[a-z]+", speaker_lower))
        if speaker_lower in self.formal_speakers or (speaker_words & self.formal_speakers):
            return "formal"

        return self.default_register

    def postedit(
        self,
        text: str,
        *,
        bucket: UnitBucket = "DIALOGUE",
        speaker: str = "NARRATOR",
        speaker_style: str | None = None,
        protected_terms: Sequence[str] = (),
        source_text: str | None = None,
        style_profile: Any | None = None,
    ) -> str:
        """Post-edit unprotected text spans without altering MV escape codes or DB terms."""
        if not text:
            return text

        source_all_caps = _is_source_all_caps(source_text)
        bucket_key = bucket.strip().upper()
        register = self.resolve_register(
            speaker,
            speaker_style,
            bucket=bucket,
            style_profile=style_profile,
        )
        forbidden_register = (
            "netral"
            if (
                register in ("netral", "formal")
                or speaker.strip().upper() == "NARRATOR"
                or bucket_key not in ("DIALOGUE", "CHOICE")
            )
            else register
        )
        reg_rules = self._register_rules.get(register, ())
        bucket_rules = self._bucket_calques.get(bucket, ())
        fix_tag_kanan = (
            bucket_key in _SOURCE_TAG_KANAN_BUCKETS
            and source_text is not None
            and bool(_SRC_TAG_RIGHT_RE.search(source_text))
            and not bool(_SRC_LEFT_RIGHT_RE.search(source_text))
        )

        sorted_terms = tuple(
            sorted(
                {
                    t.strip()
                    for t in protected_terms
                    if t.strip() and t.strip().upper() not in STAT_ACRONYMS
                },
                key=lambda t: (-len(t), t),
            )
        )
        out: list[str] = []
        work_text = text
        nb_match = _LEADING_NAMEBOX_PREFIX_RE.match(work_text)
        if nb_match is not None:
            out.append(nb_match.group(0))
            work_text = work_text[len(nb_match.group(0)) :]
        if bucket_key == "DIALOGUE":
            sp_prefix, _ = extract_inline_speaker_prefix(work_text)
            if sp_prefix:
                out.append(re.sub(r"[ \t]{2,}", " ", sp_prefix))
                work_text = work_text[len(sp_prefix) :].lstrip(" \t")

        has_deity_context = has_deity_context_in_text(work_text)
        tokens = tokenize_mv_escapes(work_text)
        items = split_text_with_terms(tokens, sorted_terms)

        at_sentence_start = True
        cap_next_text = False
        cap_unit_start = _source_body_starts_upper(source_text, bucket=bucket)
        collapse_trailing_ellipsis = _source_ends_with_three_dots(source_text)
        for is_term, payload in items:
            if is_term:
                assert isinstance(payload, str)
                out.append(payload)
                at_sentence_start = False
                cap_next_text = False
                cap_unit_start = False
                continue

            assert isinstance(payload, EscapeToken)
            if payload.kind != "TEXT":
                if (
                    out
                    and (
                        payload.kind == "ESCAPE_CORE"
                        or (
                            payload.kind == "ESCAPE_COLOR"
                            and payload.code_key not in ("\\c[0]", "\\c")
                        )
                    )
                    and re.search(r"[,;]$", out[-1])
                ):
                    out.append(" ")
                out.append(payload.raw)
                if payload.kind == "ESCAPE_YANFLY" and _LEADING_NAMEBOX_RE.match(payload.raw):
                    continue
                if _ICON_ESCAPE_PREFIX_RE.match(payload.raw):
                    continue
                if (
                    self.capitalize_after_color
                    and payload.kind == "ESCAPE_COLOR"
                    and payload.code_key not in ("\\c[0]", "\\c")
                    and at_sentence_start
                ):
                    cap_next_text = True
                    continue
                if payload.kind in _PRINTING_ESCAPE_KINDS:
                    at_sentence_start = False
                    cap_next_text = False
                    cap_unit_start = False
                continue

            span = _ELLIPSIS_BEFORE_WORD_RE.sub(r"\1 ", payload.raw)
            if self._leetspeak_stems:
                span = _apply_leetspeak_stems(span, self._leetspeak_stems)
            if register == "santai" and bucket_key in _STUTTER_PRONOUN_BUCKETS:
                span = _apply_stutter_pronouns(
                    span,
                    span_starts_sentence=at_sentence_start,
                    source_all_caps=source_all_caps,
                )
            span = _apply_compiled_rules(
                span,
                reg_rules,
                bucket=bucket,
                span_starts_sentence=at_sentence_start,
                source_all_caps=source_all_caps,
            )
            if bucket_key in _STUTTER_PRONOUN_BUCKETS:
                span = _normalize_cross_letter_stutters(span)

            def _cap_pronoun(
                match: re.Match[str],
                src_span: str = span,
                starts_sent: bool = at_sentence_start,
            ) -> str:
                if _is_match_at_sentence_start(src_span, match.start(), starts_sent):
                    word = match.group(0)
                    return word[0].upper() + word[1:]
                return match.group(0)

            span = _LOWERCASE_PRONOUN_RE.sub(_cap_pronoun, span)
            span = _apply_compiled_rules(
                span,
                self._global_calques,
                bucket=bucket,
                span_starts_sentence=at_sentence_start,
                source_all_caps=source_all_caps,
            )
            span = _apply_compiled_rules(
                span,
                bucket_rules,
                bucket=bucket,
                span_starts_sentence=at_sentence_start,
                source_all_caps=source_all_caps,
            )
            span = _apply_compiled_rules(
                span,
                self._interjections,
                bucket=bucket,
                span_starts_sentence=at_sentence_start,
            )
            span = _apply_compiled_rules(
                span,
                self._forbidden_replacements,
                bucket=bucket,
                register=forbidden_register,
                span_starts_sentence=at_sentence_start,
            )
            if (
                self._possessive_clitics is not None
                and register in self._possessive_clitics.registers
                and bucket_key in self._possessive_clitics.buckets
            ):
                span = _apply_possessive_clitics(span, self._possessive_clitics)
            span = _fix_duplicate_negations(span)
            span = _fix_duplicate_clitics(span)
            span = _fix_misused_deity_nya(
                span,
                self.deity_nya_whitelist,
                ambiguous_stems=self.ambiguous_deity_nya_stems,
                has_deity_context=has_deity_context,
            )
            span = _fix_clitic_hyphens(span)
            span = _fix_double_nya(span)
            if self._decade_fix_enabled:
                span = _DECADE_FIX_RE.sub(lambda m: f"tahun {m.group(1)}an", span)
            span = _cleanup_punctuation(
                span,
                preserve_leading_indent=(not out),
                collapse_trailing_ellipsis=collapse_trailing_ellipsis,
            )
            if fix_tag_kanan:
                span = _fix_source_tag_kanan(
                    span,
                    register=register,
                    source_all_caps=source_all_caps,
                )

            if bucket_key in ("DIALOGUE", "CHOICE", "SCROLL"):

                def _lower_mid_pronoun(
                    match: re.Match[str],
                    src_span: str = span,
                    starts_sent: bool = at_sentence_start,
                ) -> str:
                    if _is_match_at_sentence_start(src_span, match.start(), starts_sent):
                        return match.group(0)
                    prefix = src_span[: match.start()].translate(_CURVED_QUOTE_TRANS)
                    if prefix.endswith(('"', "'")):
                        return match.group(0)
                    return match.group(0).lower()

                span = _MID_SENTENCE_TITLE_PRONOUN_RE.sub(_lower_mid_pronoun, span)

            if self.capitalize_after_color and cap_next_text and span.strip():
                span = _capitalize_leading_word(span)
                cap_next_text = False
            if cap_unit_start and span.strip():
                span, resolved = _capitalize_leading_prose_alpha(span)
                if resolved:
                    cap_unit_start = False

            if span.strip() and not _LEADING_OPENERS_RE.match(span):
                at_sentence_start = bool(
                    _AFTER_SENTENCE_END_RE.search(span.translate(_CURVED_QUOTE_TRANS))
                )
            if (
                span.startswith(" ")
                and len(out) >= 2
                and _is_zero_width_prefix_code(out[-1])
                and out[-2].endswith((" ", "\t"))
            ):
                span = span.lstrip(" ")
            out.append(span)

        return "".join(out)


def postedit_indonesian(
    text: str,
    *,
    bucket: UnitBucket = "DIALOGUE",
    speaker: str = "NARRATOR",
    speaker_style: str | None = None,
    protected_terms: Sequence[str] = (),
    rules_path: Path | None = None,
    source_text: str | None = None,
) -> str:
    """Convenience wrapper for single-call deterministic Indonesian post-editing."""
    return PostEditor(rules_path=rules_path).postedit(
        text,
        bucket=bucket,
        speaker=speaker,
        speaker_style=speaker_style,
        protected_terms=protected_terms,
        source_text=source_text,
    )
