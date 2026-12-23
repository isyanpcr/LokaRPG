"""Pure-Python katakana romanization and Japanese actor name helpers."""

from __future__ import annotations

import re
from collections.abc import Iterable

_JP_MIDDLE_DOT = "\u30fb"
_JP_CHOONPU = "\u30fc"
_JP_SOKUON = "\u30c3"
_VOWELS = frozenset("aeiou")

# Ordered longest-first so multi-character suffixes match before single kanji/kana.
_JP_HONORIFICS: tuple[str, ...] = (
    "ちゃん",
    "先生",
    "さん",
    "くん",
    "さま",
    "様",
    "殿",
)

_KATAKANA_DIGRAPHS: dict[str, str] = {
    "キャ": "kya",
    "キュ": "kyu",
    "キョ": "kyo",
    "キェ": "kye",
    "シャ": "sha",
    "シュ": "shu",
    "ショ": "sho",
    "シェ": "she",
    "シィ": "shi",
    "チャ": "cha",
    "チュ": "chu",
    "チョ": "cho",
    "チェ": "che",
    "チィ": "chi",
    "ニャ": "nya",
    "ニュ": "nyu",
    "ニョ": "nyo",
    "ニェ": "nye",
    "ヒャ": "hya",
    "ヒュ": "hyu",
    "ヒョ": "hyo",
    "ヒェ": "hye",
    "ミャ": "mya",
    "ミュ": "myu",
    "ミョ": "myo",
    "ミェ": "mye",
    "リャ": "rya",
    "リュ": "ryu",
    "リョ": "ryo",
    "リェ": "rye",
    "ギャ": "gya",
    "ギュ": "gyu",
    "ギョ": "gyo",
    "ギェ": "gye",
    "ジャ": "ja",
    "ジュ": "ju",
    "ジョ": "jo",
    "ジェ": "je",
    "ジィ": "ji",
    "ヂャ": "ja",
    "ヂュ": "ju",
    "ヂョ": "jo",
    "ビャ": "bya",
    "ビュ": "byu",
    "ビョ": "byo",
    "ビェ": "bye",
    "ピャ": "pya",
    "ピュ": "pyu",
    "ピョ": "pyo",
    "ピェ": "pye",
    "ヴァ": "va",
    "ヴィ": "vi",
    "ヴェ": "ve",
    "ヴォ": "vo",
    "ヴャ": "vya",
    "ヴュ": "vyu",
    "ヴョ": "vyo",
    "ファ": "fa",
    "フィ": "fi",
    "フェ": "fe",
    "フォ": "fo",
    "フャ": "fya",
    "フュ": "fyu",
    "フョ": "fyo",
    "ティ": "ti",
    "トゥ": "tu",
    "テュ": "tyu",
    "ディ": "di",
    "ドゥ": "du",
    "デュ": "dyu",
    "ウィ": "wi",
    "ウェ": "we",
    "ウォ": "wo",
    "ツァ": "tsa",
    "ツィ": "tsi",
    "ツェ": "tse",
    "ツォ": "tso",
    "クァ": "kwa",
    "クィ": "kwi",
    "クェ": "kwe",
    "クォ": "kwo",
    "グァ": "gwa",
    "グィ": "gwi",
    "グェ": "gwe",
    "グォ": "gwo",
    "スィ": "si",
    "ズィ": "zi",
    "イェ": "ye",
}

_KATAKANA_MONOGRAPHS: dict[str, str] = {
    "ア": "a",
    "イ": "i",
    "ウ": "u",
    "エ": "e",
    "オ": "o",
    "カ": "ka",
    "キ": "ki",
    "ク": "ku",
    "ケ": "ke",
    "コ": "ko",
    "サ": "sa",
    "シ": "shi",
    "ス": "su",
    "セ": "se",
    "ソ": "so",
    "タ": "ta",
    "チ": "chi",
    "ツ": "tsu",
    "テ": "te",
    "ト": "to",
    "ナ": "na",
    "ニ": "ni",
    "ヌ": "nu",
    "ネ": "ne",
    "ノ": "no",
    "ハ": "ha",
    "ヒ": "hi",
    "フ": "fu",
    "ヘ": "he",
    "ホ": "ho",
    "マ": "ma",
    "ミ": "mi",
    "ム": "mu",
    "メ": "me",
    "モ": "mo",
    "ヤ": "ya",
    "ユ": "yu",
    "ヨ": "yo",
    "ラ": "ra",
    "リ": "ri",
    "ル": "ru",
    "レ": "re",
    "ロ": "ro",
    "ワ": "wa",
    "ヰ": "i",
    "ヱ": "e",
    "ヲ": "o",
    "ン": "n",
    "ガ": "ga",
    "ギ": "gi",
    "グ": "gu",
    "ゲ": "ge",
    "ゴ": "go",
    "ザ": "za",
    "ジ": "ji",
    "ズ": "zu",
    "ゼ": "ze",
    "ゾ": "zo",
    "ダ": "da",
    "ヂ": "ji",
    "ヅ": "zu",
    "デ": "de",
    "ド": "do",
    "バ": "ba",
    "ビ": "bi",
    "ブ": "bu",
    "ベ": "be",
    "ボ": "bo",
    "パ": "pa",
    "ピ": "pi",
    "プ": "pu",
    "ペ": "pe",
    "ポ": "po",
    "ヴ": "vu",
    "ァ": "a",
    "ィ": "i",
    "ゥ": "u",
    "ェ": "e",
    "ォ": "o",
    "ャ": "ya",
    "ュ": "yu",
    "ョ": "yo",
    "ヮ": "wa",
    "ヵ": "ka",
    "ヶ": "ke",
}


def strip_jp_honorific(name: str) -> str:
    """Strip one common trailing Japanese honorific when a non-empty base remains."""
    cleaned = name.strip()
    if not cleaned:
        return ""
    for suffix in _JP_HONORIFICS:
        if cleaned.endswith(suffix):
            base = cleaned[: -len(suffix)].strip()
            if base:
                return base
    return cleaned


def split_jp_name_parts(name: str) -> tuple[str, ...]:
    """Split a compound Japanese name on the middle dot (・) and trim whitespace."""
    if not name:
        return ()
    return tuple(part.strip() for part in name.split(_JP_MIDDLE_DOT) if part.strip())


def _romanize_katakana_word(word: str) -> str | None:
    """Romanize a single katakana word into Title Case Latin (Hepburn)."""
    out: list[str] = []
    idx = 0
    length = len(word)
    pending_sokuon = False
    prev_was_choonpu = False

    while idx < length:
        ch = word[idx]
        if ch == _JP_CHOONPU:
            # Double the preceding vowel once to preserve length and avoid ID word
            # collisions (e.g. アーク -> "Aaku" instead of pronoun "Aku").
            if not prev_was_choonpu and out and out[-1][-1] in _VOWELS:
                out.append(out[-1][-1])
            pending_sokuon = False
            prev_was_choonpu = True
            idx += 1
            continue

        if ch == _JP_SOKUON:
            pending_sokuon = True
            prev_was_choonpu = False
            idx += 1
            continue

        prev_was_choonpu = False
        pair = word[idx : idx + 2]
        if len(pair) == 2 and pair in _KATAKANA_DIGRAPHS:
            syllable = _KATAKANA_DIGRAPHS[pair]
            idx += 2
        elif ch in _KATAKANA_MONOGRAPHS:
            syllable = _KATAKANA_MONOGRAPHS[ch]
            idx += 1
        else:
            return None

        if pending_sokuon:
            # Hepburn renders geminate ch as tch (e.g. マッチャ -> Matcha).
            if syllable.startswith("ch"):
                out.append("t")
            elif syllable and syllable[0] not in _VOWELS:
                out.append(syllable[0])
            pending_sokuon = False

        out.append(syllable)

    if not out:
        return None
    joined = "".join(out)
    return joined[:1].upper() + joined[1:]


def romanize_katakana(text: str) -> str | None:
    """Romanize katakana text (including ・ compounds) to Title Case Latin.

    Returns ``None`` for empty strings, kanji, hiragana, or mixed non-katakana input
    so nanori kanji readings are never guessed.
    """
    cleaned = text.strip()
    if not cleaned:
        return None

    parts = split_jp_name_parts(cleaned)
    if not parts:
        return None

    romanized_parts: list[str] = []
    for part in parts:
        romanized = _romanize_katakana_word(part)
        if romanized is None:
            return None
        romanized_parts.append(romanized)
    return " ".join(romanized_parts)


def romanize_kana(text: str) -> str | None:
    """Romanize hiragana/katakana text (preserving spaces & Title Case) via romanize_katakana."""
    cleaned = text.strip()
    if not cleaned:
        return None
    converted = "".join(
        chr(ord(ch) + 0x60) if "\u3041" <= ch <= "\u3096" else ch for ch in cleaned
    )
    parts = [p for p in re.split(r"[\s\u3000\u30fb]+", converted) if p]
    if not parts:
        return None
    out: list[str] = []
    for part in parts:
        rom = romanize_katakana(part)
        if rom is None:
            return None
        out.append(rom)
    return " ".join(out)


_FURIGANA_PATTERN_RE = re.compile(
    r"([\u4e00-\u9faf\u3005\u30f6]{2,10})\s*"
    r"[\uff08(]([\u3041-\u3096\u30a1-\u30fa\u30fc\s\u3000]{2,20})[\uff09)]"
)


def extract_furigana_readings(texts: Iterable[str]) -> dict[str, str]:
    """Extract official kanji -> Title Case romaji readings from inline furigana."""
    readings: dict[str, str] = {}
    for raw in texts:
        if not raw or ("(" not in raw and "\uff08" not in raw):
            continue
        for match in _FURIGANA_PATTERN_RE.finditer(raw):
            kanji = match.group(1).strip()
            kana = match.group(2).strip()
            if not kanji or kanji in readings:
                continue
            rom = romanize_kana(kana)
            if rom is not None:
                readings[kanji] = rom
    return readings


def expand_jp_actor_name_entries(raw_name: str) -> dict[str, str | None]:
    """Build ``{jp_base_key: latin_or_none}`` entries for an actor name.

    Strips trailing honorifics and includes ``・``-split components of at least
    two characters to avoid aggressive single-character matches.
    """
    base = strip_jp_honorific(raw_name)
    if not base:
        return {}

    entries: dict[str, str | None] = {base: romanize_katakana(base)}
    if _JP_MIDDLE_DOT in base:
        for part in split_jp_name_parts(base):
            if len(part) >= 2 and part not in entries:
                entries[part] = romanize_katakana(part)
    return entries
