"""Deterministic Unicode script detection for EN/JP RPG Maker source text."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any, Literal

_ASCII_ALPHA_RE = re.compile(r"[A-Za-z]")
_FULLWIDTH_ALPHA_RE = re.compile(r"[\uFF21-\uFF3A\uFF41-\uFF5A]")
_KO_HANGUL_RE = re.compile(r"[\u1100-\u11FF\u3130-\u318F\uAC00-\uD7AF]")
# Exclude U+30FC prolonged sound mark so standalone "ーー" is not classified as kana.
_JP_KANA_RE = re.compile(r"[\u3040-\u309F\u30A1-\u30FA\u30FD-\u30FF\u31F0-\u31FF\uFF66-\uFF9F]")
_JP_KANJI_RE = re.compile(r"[\u3005\u3400-\u4DBF\u4E00-\u9FFF\uF900-\uFAFF]")
# Simplified Chinese characters absent from standard Japanese Joyo kanji.
_ZH_SIMPLIFIED_RE = re.compile(
    r"[你您们这谁怎什吗呢吧还给让过么个为说欢戏开请谢"
    r"发时话样动关电认读设单确继续选隐购买卖奖击级经验币银药务获败胜错误]"
)
_JP_SCRIPT_RE = re.compile(
    r"[\u3005\u3040-\u309F\u30A1-\u30FA\u30FC-\u30FF\u31F0-\u31FF\u3400-\u4DBF\u4E00-\u9FFF\uF900-\uFAFF\uFF66-\uFF9F]"
)
_MPP_RUBY_UNWRAP_RE = re.compile(r"\{([^\{\}\|\r\n]+)\|[^\{\}\|\r\n]+\}")
_RUBY_PREFIX_RE = re.compile(r"\\(?:ruby|rb|r)\[", re.IGNORECASE)
_MV_ESCAPE_STRIP_RE = re.compile(
    r"(\\\\)|\\[A-Za-z]+\[[^\]\r\n]*\]|\\[A-Za-z]+<[^>\r\n]*>|\\[!.$|^><{}\\]|%\d+"
)


def _unwrap_ruby_tags(text: str, *, _depth: int = 0) -> str:
    """Unwrap nested \\ruby/\\rb/\\r[base,yomi] and {base|yomi} while keeping literal \\\\."""
    if _depth > 8 or ("\\" not in text and "{" not in text):
        return text
    out: list[str] = []
    pos = 0
    length = len(text)
    while pos < length:
        if text.startswith("\\\\", pos):
            out.append("\\\\")
            pos += 2
            continue
        if text[pos] == "\\":
            m = _RUBY_PREFIX_RE.match(text, pos)
            if m is not None:
                arg_start = m.end()
                depth = 1
                comma_pos = -1
                scan = arg_start
                while scan < length and depth > 0:
                    ch = text[scan]
                    if ch in ("\r", "\n"):
                        break
                    if ch == "[":
                        depth += 1
                    elif ch == "]":
                        depth -= 1
                    elif ch == "," and depth == 1 and comma_pos == -1:
                        comma_pos = scan
                    scan += 1
                if depth == 0 and comma_pos > arg_start:
                    out.append(_unwrap_ruby_tags(text[arg_start:comma_pos], _depth=_depth + 1))
                    pos = scan
                    continue
        if text[pos] == "{":
            mpp_m = _MPP_RUBY_UNWRAP_RE.match(text, pos)
            if mpp_m is not None:
                out.append(_unwrap_ruby_tags(mpp_m.group(1), _depth=_depth + 1))
                pos = mpp_m.end()
                continue
        out.append(text[pos])
        pos += 1
    return "".join(out)


def _strip_escapes_preserving_literals(text: str) -> str:
    """Strip MV escapes while preserving literal double-backslash escapes like \\\\v[1]."""
    return _MV_ESCAPE_STRIP_RE.sub(lambda m: "\\\\" if m.group(1) else "", text)


def has_translatable_script(text: str, source_lang: str = "en") -> bool:
    """Return True when text contains translatable letters for `source_lang`."""
    if not text:
        return False
    has_latin = bool(_ASCII_ALPHA_RE.search(text) or _FULLWIDTH_ALPHA_RE.search(text))
    if source_lang == "ja":
        return has_latin or bool(_JP_SCRIPT_RE.search(text))
    if source_lang == "ko":
        return has_latin or bool(_KO_HANGUL_RE.search(text))
    if source_lang == "zh":
        return has_latin or bool(_JP_KANJI_RE.search(text))
    return has_latin


def detect_project_source_lang(
    texts: Iterable[str],
) -> tuple[Literal["en", "ja", "zh", "ko"], dict[str, int]]:
    """Classify project texts into `('ja' | 'en' | 'zh' | 'ko', counts)` by script ratios."""
    counts = {
        "ja_kana": 0,
        "ja_kanji_only": 0,
        "zh_simplified": 0,
        "ko_hangul": 0,
        "en_latin": 0,
    }
    for raw in texts:
        if not isinstance(raw, str) or not raw:
            continue
        # Preserve ruby base text before stripping MV escapes so ruby-heavy JP projects stay ja.
        plain = _strip_escapes_preserving_literals(_unwrap_ruby_tags(raw))
        if _JP_KANA_RE.search(plain):
            counts["ja_kana"] += 1
        elif _KO_HANGUL_RE.search(plain):
            counts["ko_hangul"] += 1
        elif _JP_KANJI_RE.search(plain):
            counts["ja_kanji_only"] += 1
            if _ZH_SIMPLIFIED_RE.search(plain):
                counts["zh_simplified"] += 1
        elif _ASCII_ALPHA_RE.search(plain) or _FULLWIDTH_ALPHA_RE.search(plain):
            counts["en_latin"] += 1

    ja_kana = counts["ja_kana"]
    ja_kanji_only = counts["ja_kanji_only"]
    zh_simplified = counts["zh_simplified"]
    ko_hangul = counts["ko_hangul"]
    en_latin = counts["en_latin"]
    ja_total = ja_kana + ja_kanji_only
    total = ja_total + ko_hangul + en_latin

    if total > 0:
        if ko_hangul > 0 and ko_hangul >= ja_kana and ko_hangul > en_latin:
            return "ko", counts
        if ja_kana == 0 and zh_simplified > 0 and ja_kanji_only > en_latin:
            return "zh", counts
        if (
            ja_kana / total >= 0.15
            or ja_total > en_latin
            or (ja_total >= 5 and ja_total / total >= 0.15)
        ):
            return "ja", counts
    return "en", counts


def evaluate_source_lang_mismatch(
    selected_lang: str,
    detected_lang: str,
    counts: Mapping[str, int],
) -> dict[str, Any]:
    """Evaluate mismatch level between selected source language and detected script counts."""
    ja_kana = int(counts.get("ja_kana", 0) or 0)
    ja_kanji_only = int(counts.get("ja_kanji_only", 0) or 0)
    # zh_simplified is a subset of ja_kanji_only; exclude it from total to avoid double-counting.
    zh_simplified = int(counts.get("zh_simplified", 0) or 0)
    ko_hangul = int(counts.get("ko_hangul", 0) or 0)
    en_latin = int(counts.get("en_latin", 0) or 0)

    ja_total = ja_kana + ja_kanji_only
    total = ja_total + ko_hangul + en_latin
    if total > 0:
        en_ratio = en_latin / total
        ja_ratio = ja_total / total
        kana_ratio = ja_kana / total
        ko_ratio = ko_hangul / total
        zh_ratio = zh_simplified / total
    else:
        en_ratio = 0.0
        ja_ratio = 0.0
        kana_ratio = 0.0
        ko_ratio = 0.0
        zh_ratio = 0.0

    level: Literal["ok", "mixed", "strong_mismatch", "unsupported_script"] = "ok"
    suggested_lang: Literal["en", "ja"] | None = None

    if total < 10:
        level = "ok"
    elif detected_lang in ("zh", "ko") or ko_ratio >= 0.30 or (ja_kana == 0 and zh_ratio >= 0.20):
        level = "unsupported_script"
    elif selected_lang == "ja" and detected_lang == "en" and ja_ratio < 0.05 and en_ratio >= 0.85:
        level = "strong_mismatch"
        suggested_lang = "en"
    elif (
        selected_lang == "en"
        and detected_lang == "ja"
        and (kana_ratio >= 0.30 or ja_ratio >= 0.60)
        and en_ratio < 0.15
    ):
        level = "strong_mismatch"
        suggested_lang = "ja"
    elif ja_ratio >= 0.05 and en_ratio >= 0.15:
        level = "mixed"

    return {
        "level": level,
        "selected_lang": selected_lang,
        "detected_lang": detected_lang,
        "suggested_lang": suggested_lang,
        "total": total,
        "en_ratio": en_ratio,
        "ja_ratio": ja_ratio,
        "kana_ratio": kana_ratio,
        "ko_ratio": ko_ratio,
        "zh_ratio": zh_ratio,
    }
