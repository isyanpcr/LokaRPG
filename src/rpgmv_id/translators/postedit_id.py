"""Token-safe Indonesian deterministic post-editor driven by YAML rules."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml

from rpgmv_id.models import EscapeToken, UnitBucket
from rpgmv_id.shield import STAT_ACRONYMS, split_text_with_terms, tokenize_mv_escapes

DEFAULT_POSTEDIT_RULES_PATH = (
    Path(__file__).resolve().parents[1] / "data" / "postedit_rules_id.yaml"
)

RegisterKind = Literal["santai", "netral", "formal"]
_LEADING_NAMEBOX_RE = re.compile(r"^\\(?:nd[cr]?|nt[cr]?|n[cr]?)<[^>]+>$", re.IGNORECASE)
_SPACE_BEFORE_PUNCT_RE = re.compile(r"[ \t]+([?!,;:])")
_SPACE_BEFORE_ELLIPSIS_RE = re.compile(r"[ \t]+(\.{3}|…)")
_SPACE_BEFORE_PERIOD_RE = re.compile(r"[ \t]+(\.)(?!\.)")
_MULTI_SPACE_RE = re.compile(r" {2,}")
_SENTENCE_END_RE = re.compile(r"[.!?…][\"')\]”’]*$")
_LEADING_OPENERS_RE = re.compile(r'^[ \t"\'(\[]*$')
_AFTER_SENTENCE_END_RE = re.compile(r'(?:[.!?…]["\')\]]*[ \t]+|\n[ \t]*)["\'(\[]*$')


@dataclass(frozen=True)
class _CompiledRule:
    regex: re.Pattern[str]
    replacement: str
    preserve_initial_case: bool
    sentence_start_case: bool = False
    buckets: frozenset[str] | None = None


def _compile_rule(entry: dict[str, Any]) -> _CompiledRule:
    pattern = str(entry["pattern"])
    replacement = str(entry["replacement"])
    preserve_initial_case = bool(entry.get("preserve_initial_case", False))
    sentence_start_case = bool(entry.get("sentence_start_case", False))
    case_sensitive = bool(entry.get("case_sensitive", False))
    next_capitalized = bool(entry.get("next_capitalized", False))
    raw_buckets = entry.get("buckets")
    buckets = frozenset(str(b) for b in raw_buckets) if raw_buckets else None

    left = r"(?<!\w)" if pattern[0].isalnum() or pattern[0] == "_" else ""
    if next_capitalized:
        right = r"(?=[ \t]+(?-i:[A-Z]))"
    elif pattern[-1].isalnum() or pattern[-1] == "_":
        right = r"(?!\w)"
    else:
        right = ""

    flags = 0 if case_sensitive else re.IGNORECASE
    regex = re.compile(f"{left}{re.escape(pattern)}{right}", flags)
    return _CompiledRule(
        regex=regex,
        replacement=replacement,
        preserve_initial_case=preserve_initial_case,
        sentence_start_case=sentence_start_case,
        buckets=buckets,
    )


def _is_match_at_sentence_start(span: str, start: int, span_starts_sentence: bool) -> bool:
    prefix = span[:start]
    if span_starts_sentence and _LEADING_OPENERS_RE.match(prefix):
        return True
    return bool(_AFTER_SENTENCE_END_RE.search(prefix))


def _apply_compiled_rules(
    text: str,
    rules: Sequence[_CompiledRule],
    *,
    bucket: UnitBucket,
    span_starts_sentence: bool = True,
) -> str:
    out = text
    for rule in rules:
        if rule.buckets is not None and bucket not in rule.buckets:
            continue
        if rule.sentence_start_case:

            def sent_repl(
                match: re.Match[str],
                rep: str = rule.replacement,
                src: str = out,
            ) -> str:
                matched = match.group(0)
                if matched.isupper() and len(matched) > 1:
                    return rep.upper()
                if _is_match_at_sentence_start(src, match.start(), span_starts_sentence):
                    return rep[0].upper() + rep[1:]
                return rep[0].lower() + rep[1:]

            out = rule.regex.sub(sent_repl, out)
        elif rule.preserve_initial_case:

            def repl(match: re.Match[str], rep: str = rule.replacement) -> str:
                matched = match.group(0)
                if matched.isupper() and len(matched) > 1:
                    return rep.upper()
                if matched and matched[0].isupper():
                    return rep[0].upper() + rep[1:]
                return rep[0].lower() + rep[1:]

            out = rule.regex.sub(repl, out)
        else:
            out = rule.regex.sub(rule.replacement, out)
    return out


def _cleanup_punctuation(text: str) -> str:
    out = _SPACE_BEFORE_PUNCT_RE.sub(r"\1", text)
    out = _SPACE_BEFORE_ELLIPSIS_RE.sub(r"\1", out)
    out = _SPACE_BEFORE_PERIOD_RE.sub(r"\1", out)
    lead_len = len(out) - len(out.lstrip(" \t"))
    return out[:lead_len] + _MULTI_SPACE_RE.sub(" ", out[lead_len:])


def _capitalize_leading_word(text: str) -> str:
    for idx, ch in enumerate(text):
        if ch in (" ", "\t"):
            continue
        if ch.isalpha():
            return f"{text[:idx]}{ch.upper()}{text[idx + 1 :]}"
        return text
    return text


class PostEditor:
    """Applies register pronouns, RPG calque fixes, and punctuation polish safely."""

    def __init__(
        self,
        rules_path: Path | None = None,
        *,
        default_register: RegisterKind | None = None,
    ) -> None:
        path = rules_path or DEFAULT_POSTEDIT_RULES_PATH
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise TypeError(f"Expected mapping in post-edit rules: {path}")

        self.default_register: RegisterKind = (
            default_register or raw.get("default_register", "santai")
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

        self._register_rules: dict[str, tuple[_CompiledRule, ...]] = {
            reg_name: tuple(_compile_rule(item) for item in reg_items or [])
            for reg_name, reg_items in raw.get("registers", {}).items()
        }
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
    ) -> RegisterKind:
        """Choose Indonesian register from explicit style or formal speaker titles."""
        if speaker_style in ("santai", "netral", "formal"):
            return speaker_style

        speaker_lower = speaker.strip().lower()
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
    ) -> str:
        """Post-edit unprotected text spans without altering MV escape codes or DB terms."""
        if not text:
            return text

        register = self.resolve_register(speaker, speaker_style)
        reg_rules = self._register_rules.get(register, ())
        bucket_rules = self._bucket_calques.get(bucket, ())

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
        tokens = tokenize_mv_escapes(text)
        items = split_text_with_terms(tokens, sorted_terms)

        out: list[str] = []
        at_sentence_start = True
        cap_next_text = False
        for is_term, payload in items:
            if is_term:
                assert isinstance(payload, str)
                out.append(payload)
                at_sentence_start = False
                cap_next_text = False
                continue

            assert isinstance(payload, EscapeToken)
            if payload.kind != "TEXT":
                out.append(payload.raw)
                if payload.kind == "ESCAPE_YANFLY" and _LEADING_NAMEBOX_RE.match(payload.raw):
                    continue
                if (
                    self.capitalize_after_color
                    and payload.kind == "ESCAPE_COLOR"
                    and payload.code_key != "\\c[0]"
                    and at_sentence_start
                ):
                    cap_next_text = True
                    continue
                at_sentence_start = False
                cap_next_text = False
                continue

            span = payload.raw
            span = _apply_compiled_rules(
                span,
                reg_rules,
                bucket=bucket,
                span_starts_sentence=at_sentence_start,
            )
            span = _apply_compiled_rules(
                span,
                self._global_calques,
                bucket=bucket,
                span_starts_sentence=at_sentence_start,
            )
            span = _apply_compiled_rules(
                span,
                bucket_rules,
                bucket=bucket,
                span_starts_sentence=at_sentence_start,
            )
            span = _apply_compiled_rules(
                span,
                self._interjections,
                bucket=bucket,
                span_starts_sentence=at_sentence_start,
            )
            span = _cleanup_punctuation(span)

            if self.capitalize_after_color and cap_next_text and span.strip():
                span = _capitalize_leading_word(span)
                cap_next_text = False

            stripped = span.strip()
            if stripped:
                at_sentence_start = bool(_SENTENCE_END_RE.search(stripped))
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
) -> str:
    """Convenience wrapper for single-call deterministic Indonesian post-editing."""
    return PostEditor(rules_path=rules_path).postedit(
        text,
        bucket=bucket,
        speaker=speaker,
        speaker_style=speaker_style,
        protected_terms=protected_terms,
    )
