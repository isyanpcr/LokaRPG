"""Token-safe Indonesian deterministic post-editor driven by YAML rules."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache, partial
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

import yaml

from lokarpg._paths import EN_ID_DATA_DIR
from lokarpg.core.cache import hash_source_text
from lokarpg.core.models import EscapeToken, GameStyleProfile, UnitBucket
from lokarpg.core.script_detect import detect_project_source_lang, is_cjk_script_char
from lokarpg.core.shield import (
    _LEADING_NAMEBOX_RE,
    COMMON_ENGLISH_TERMS,
    STAT_ACRONYMS,
    _slice_tokens_range,
    extract_inline_speaker_prefix,
    split_text_with_terms,
    tokenize_mv_escapes,
)

DEFAULT_POSTEDIT_RULES_PATH = EN_ID_DATA_DIR / "postedit_rules_id.yaml"
DEFAULT_FORBIDDEN_WORDS_PATH = EN_ID_DATA_DIR / "forbidden_words_id.yaml"
_DECADE_PREFIX_EXEMPT_RE = re.compile(
    r"\b(?:(?:ber)?umur(?:ku|mu|nya)?|(?:ber)?usia(?:ku|mu|nya)?|harga(?:nya)?|level|lv\.?|rp\.?"
    r"|(?:ada[ \t]+)?sekitar|kurang[ \t]+lebih|kira-kira)"
    r"(?:[ \t]+(?:sekitar|cuma))?[ \t]+$",
    re.IGNORECASE,
)
_DECADE_SUFFIX_EXEMPT_RE = re.compile(
    r"^[ \t]+(?:ribu|rb|juta|jt|orang|tahun|thn|hp|mp|sp|tp|exp|koin|emas|gold|poin"
    r"|menit|detik|jam|hari|minggu|bulan|persen|kali|buah|ekor|meter|km|cm|kg|gram)\b",
    re.IGNORECASE,
)
_DECADE_FIX_RE = re.compile(
    r"(?:(tahun|era)[ \t]+)?(?<!-)\b((?:19|20)?\d0)-an\b",
    re.IGNORECASE,
)
_MV_BATTLE_LEADING_LOWER_RE = re.compile(r"^[ \t]+[a-z]")
_MV_BATTLE_LEADING_WORD_RE = re.compile(r"^([ \t]*)([A-Za-zÀ-ÖØ-öø-ÿ][A-Za-zÀ-ÖØ-öø-ÿ'-]*)")
_LINE_MARGIN_RE = re.compile(r"^([ \t\u3000]*)(.*?)([ \t\u3000]*)$", re.DOTALL)
_JP_ELLIPSIS_RUN_RE = re.compile(r"(?:\u2026+|\u30fb{3,}|\u00b7{3,}|。{3,})")
_JP_ASCII_ELLIPSIS_RUN_RE = re.compile(r"\.{4,}")
_JP_ELLIPSIS_COMMA_RE = re.compile(r"\.{3,}\s*,")
_JP_CHOONPU_DASH_RE = re.compile(r"[\u30FC\u2015\uFF0D\u2014]{2,}")
# Strip a stray choonpu only after Latin letters and before punctuation, spaces, or EOS.
_JP_TRAILING_CHOONPU_RE = re.compile(r"(?<=[A-Za-zÀ-ÿ])\u30FC(?=[!?.,;:'\"”’)\]\s\u2014\u2026]|$)")
_JP_LATIN_INTERPUNCT_RE = re.compile(r"(?<=[A-Za-z\u00C0-\u024F])\u30fb(?=[A-Za-z\u00C0-\u024F])")
_MARKDOWN_BOLD_RE = re.compile(r"\*\*([^\s*](?:[^*\r\n]*?[^\s*])?)\*\*")
_MARKDOWN_ITALIC_RE = re.compile(r"(?<![*\d])\*([^\s*](?:[^*\r\n]*?[^\s*])?)\*(?![*\d])")
_CLITIC_TYPO_MAP: dict[str, str] = {
    "bagiu": "bagiku",
    "denganu": "denganku",
}
_CLITIC_TYPO_RE = re.compile(r"\b(bagiu|denganu)\b", re.IGNORECASE)
_JP_PUNCT_BEFORE_LATIN_RE = re.compile(r"([。、，．！？])(?=[A-Za-z])")
_URL_INLINE_RE = re.compile(r"https?://[^\s。、「」『』（）！？，．]+", re.IGNORECASE)
_JP_FULLWIDTH_ALNUM_MAP: dict[str, str] = {
    **{chr(0xFF10 + i): str(i) for i in range(10)},
    **{chr(0xFF21 + i): chr(ord("A") + i) for i in range(26)},
    **{chr(0xFF41 + i): chr(ord("a") + i) for i in range(26)},
}
_JP_FULLWIDTH_PUNCT_MAP: dict[str, str] = {
    "！": "!",
    "？": "?",
    "：": ":",
    "；": ";",
    "（": "(",
    "）": ")",
    "。": ".",
    "．": ".",
    "、": ",",
    "，": ",",
    "「": '"',
    "」": '"',
    "『": "'",
    "』": "'",
    "【": "[",
    "】": "]",
    "«": '"',
    "»": '"',
    "\u3000": " ",
}
_JP_FULLWIDTH_ALNUM_TRANS = str.maketrans(_JP_FULLWIDTH_ALNUM_MAP)
_JP_FULLWIDTH_PUNCT_TRANS = str.maketrans(_JP_FULLWIDTH_PUNCT_MAP)
_JP_FULLWIDTH_TRANS = str.maketrans({**_JP_FULLWIDTH_ALNUM_MAP, **_JP_FULLWIDTH_PUNCT_MAP})
_FULLWIDTH_EXCL_QUEST_TRANS = str.maketrans({"！": "!", "？": "?"})

RegisterKind = Literal["santai", "netral", "formal"]
_SPACE_BEFORE_PUNCT_RE = re.compile(r"(?<![ \t])[ \t]+([?!,;]|:(?![)D(\[/PpOo*]|3(?![0-9])))")
_SPACE_BEFORE_ELLIPSIS_RE = re.compile(r"(?<![ \t\u00a0])[ \t\u00a0]+(\.{3}|\.{2}(?=[!?])|…)")
_COMMA_BEFORE_ELLIPSIS_RE = re.compile(r",[ \t]*(\.{3,}|…)")
_DASH_BEFORE_ELLIPSIS_RE = re.compile(r"[\u2014\u2015\u2013][ \t]*(\.{3,}|…)")
_FACE_TAG_RE = re.compile(r"\[face:[^\]\r\n]+\]", re.IGNORECASE)
_ZERO_WIDTH_CHARS: tuple[str, ...] = ("\u200b", "\u200c", "\u200d", "\ufeff")
_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff]")
KAOMOJI_BRACKET_RE = re.compile(
    r"(?:(?<=^)|(?<=[\s\"'«“「『。、！？!?—–]))"
    r"[(\（]"
    r"(?:"
    r"[^\s()\（\）]{1,16}[▽ω∀・；´｀≧≦ಥ□￣＾][^\s()\（\）]{0,16}"
    r"|(?:[><^;*~•°TQoOxX\-][_.oO0wv▽ω~]+[><^;*~•°TQoOxX\-]|[><^][_.][><^])[;']?"
    r"|(?:QwQ|UwU|OwO|TwT|TvT|ToT|Orz)"
    r")"
    r"[)\）][;']?"
    r"(?=$|[\s.,!?;:\"'»”」』。、！？])"
)
KAOMOJI_BARE_RE = re.compile(
    r"(?<![A-Za-z0-9_])"
    r"(?:"
    r"[oOxXqQtT]_[oOxXqQtT]"
    r"|[><^;][._-][><^;]"
    r"|-_-"
    r"|(?:QwQ|UwU|OwO|TwT|TvT|ToT)"
    r")"
    r"(?![A-Za-z0-9_])"
)
_ELLIPSIS_BEFORE_WORD_RE = re.compile(r"(\.{3}|…)(?=[A-Za-z0-9])")
_SPACE_BEFORE_PERIOD_RE = re.compile(r"(?<![ \t])[ \t]+(\.)(?!\.)")
_SPLIT_PERIOD_ELLIPSIS_RE = re.compile(r"\.[ \t\u00a0]+(\.{3,})")
_TRAILING_MULTI_DOT_RE = re.compile(r"(?<=[^\s.])\.{4,}(?=[!?\"'”’»)\]]*(?:$|\s))")
_MULTI_SPACE_RE = re.compile(r" {2,}")
_SENTENCE_END_RE = re.compile(r"(?:[.!?…][\"')\]”’»]*|:(?![)D(\[/PpOo*]|3(?![0-9]))[\"'\]”’»]*)$")
_LEADING_OPENERS_RE = re.compile(r'^[ \t"\'(\[“‘—–\-~♪«]*$')
_AFTER_SENTENCE_END_RE = re.compile(
    r'(?:[.!?…;]["\')\]»]*|:(?![)D(\[/PpOo*]|3(?![0-9]))["\'\]»]*)'
    r'["\'(\[—–\-~♪« \t\n]*$'
)
_CONTINUATION_PREFIX_RE = re.compile(
    r'(?:(?::[ \t"\'(\[“‘«]*|^[ \t]*["\'(\[“‘«]+)(?:\.{2,}|…|[—–])[ \t"\'(\[“‘«]*'
    r"|^[ \t]*(?:\.{2,}|…)[ \t]*)$"
)
_CURVED_QUOTE_TRANS = str.maketrans({"“": '"', "”": '"', "‘": "'", "’": "'"})
_DOUBLE_QUOTE_TRANS = str.maketrans({"“": '"', "”": '"'})
_QUOTE_BOUNDARY_RE = re.compile(r'(["“”]|(?<![A-Za-z])[\'‘’]|(?<=[A-Za-z])[\'‘’](?![A-Za-z]))')
_NARRATOR_NGGAK_RE = re.compile(r"(?<!\w)(?:nggak|enggak|gak)(?!\w)", re.IGNORECASE)
_NARRATOR_CLEANUP_BUCKETS: frozenset[str] = frozenset({"DIALOGUE", "CHOICE", "SCROLL"})
_MEDAL_SOURCE_RE = re.compile(r"(?<!\w)medals?(?!\w)", re.IGNORECASE)
_MEDAL_TERRAIN_EXEMPT_RE = re.compile(
    r"(?<!\w)(?:field|battlefield|terrain|arena|plain|medan)(?!\w)",
    re.IGNORECASE,
)
_MEDAN_TARGET_RE = re.compile(r"(?<!\w)medan(?!\w)", re.IGNORECASE)
_PARTY_CONTEXT_RULES: tuple[tuple[re.Pattern[str], re.Pattern[str], str], ...] = (
    (
        re.compile(r"\b(?:joins?|joined)\s+the\s+party\b", re.IGNORECASE),
        re.compile(r"(?<!\w)bergabung[ \t]+dengan[ \t]+pesta(?!\w)", re.IGNORECASE),
        "bergabung dengan party",
    ),
    (
        re.compile(r"\b(?:left|leaves|leave|leaving)\s+the\s+party\b", re.IGNORECASE),
        re.compile(r"(?<!\w)meninggalkan[ \t]+pesta(?!\w)", re.IGNORECASE),
        "meninggalkan party",
    ),
    (
        re.compile(r"\bparty\s+members?\b", re.IGNORECASE),
        re.compile(r"(?<!\w)anggota[ \t]+partai(?!\w)", re.IGNORECASE),
        "anggota party",
    ),
)
_LOWERCASE_PRONOUN_RE = re.compile(r"(?<!\w)(?:aku|kamu)(?!\w)")
_MID_SENTENCE_TITLE_PRONOUN_RE = re.compile(r"(?<![\w-])(?:Aku|Kamu)(?!\w)")
_STUTTER_PRONOUN_RE = re.compile(r"(?<!\w)((?:[A-Za-z]-)+)(saya|anda)(?!\w)", re.IGNORECASE)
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
        "b-day",
        "d-day",
        "s-mode",
        "t-pose",
        "x-mark",
        "e-bike",
        "s-size",
        "m-size",
        "l-size",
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
        "g-rank",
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
        "a-cup",
        "b-cup",
        "c-cup",
        "d-cup",
        "e-cup",
        "f-cup",
        "g-cup",
        "h-cup",
        "a-level",
        "o-level",
        "t-level",
        "a-negative",
        "b-negative",
        "o-negative",
        "a-positive",
        "b-positive",
        "o-positive",
        "e-voucher",
        "e-vouchers",
        "v-sign",
        "v-signs",
        "h-bomb",
        "a-bomb",
        "n-bomb",
        "f-bomb",
        "a-line",
        "e-line",
        "t-line",
        "u-line",
        "v-line",
        "x-line",
        "h-scene",
        "h-scenes",
        "h-game",
        "h-games",
        "x-file",
        "x-files",
        "a-plus",
        "b-plus",
        "c-plus",
        "s-plus",
        "s-link",
        "s-links",
        "i-phone",
        "i-phones",
        "a-rpg",
        "a-rpgs",
        "c-rpg",
        "s-rpg",
        "t-rpg",
        "z-index",
        "a-plan",
        "b-plan",
        "c-plan",
        "x-rated",
        "r-rated",
        "e-girl",
        "e-girls",
        "h-anime",
        "d-list",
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
        "day",
        "mode",
        "pose",
        "mark",
        "bike",
        "size",
        "cup",
        "cups",
        "level",
        "levels",
        "negative",
        "positive",
        "voucher",
        "vouchers",
        "sign",
        "signs",
        "bomb",
        "bombs",
        "line",
        "lines",
        "san",
        "kun",
        "chan",
        "sama",
        "button",
        "buttons",
        "type",
        "types",
        "key",
        "keys",
        "stick",
        "sticks",
        "neck",
        "necks",
        "series",
        "model",
        "models",
        "form",
        "forms",
        "zone",
        "zones",
        "grid",
        "grids",
        "port",
        "ports",
        "pin",
        "pins",
        "bar",
        "bars",
        "box",
        "boxes",
        "frame",
        "frames",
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
        "pada",
        "kepada",
        "milik",
    }
)
_DEITY_CONTEXT_RE = re.compile(
    r"\b(?:tuhan|allah|dewa|dewi|yang\s+maha|doa(?:ku|mu|nya)?|berdoa|gereja|kuil|"
    r"pendeta|suci|ibadah|altar|salib|ilahi|malaikat|kitab|kudus)\b",
    re.IGNORECASE,
)
_MISUSED_DEITY_NYA_RE = re.compile(r"\b([A-Za-z]{2,})-Nya\b")
_CLITIC_HYPHEN_RE = re.compile(r"(?<!\w)([A-Za-z]{2,})-(ku|mu|nya|Ku|Mu|Nya|KU|MU|NYA)(?!\w)")
_CLITIC_HYPHEN_CHAIN_RE = re.compile(
    r"(?<!\w)([A-Za-z]{2,})((?:-(?:ku|mu|nya|Ku|Mu|Nya|KU|MU|NYA))+)(?!\w)"
)
_CLITIC_HYPHEN_STOP_STEMS: frozenset[str] = frozenset({"ku", "mu", "nya", "di", "ke", "se"})
_HP_GLUED_CLITIC_RE = re.compile(r"(?<!\w)(HP)(ku|mu|nya)(?!\w)", re.IGNORECASE)
_NON_HP_CLITIC_ACRONYMS: frozenset[str] = (STAT_ACRONYMS - {"HP"}) | frozenset(
    {
        "NPC",
        "KTP",
        "SIM",
        "ATM",
        "PIN",
        "PC",
        "TV",
        "AC",
        "ID",
        "VIP",
        "MVP",
        "RPG",
        "DLC",
        "GPS",
        "USB",
        "CPU",
        "GPU",
        "RAM",
        "SMS",
        "URL",
        "PDF",
        "CD",
        "DVD",
        "PVP",
        "PVE",
        "FPS",
    }
)
_NON_HP_SPACED_CLITIC_RE = re.compile(
    r"(?<!\w)("
    + "|".join(sorted(_NON_HP_CLITIC_ACRONYMS, key=len, reverse=True))
    + r")[ \t]+(ku|mu|nya|Ku|Mu|Nya|KU|MU|NYA)(?!\w)"
)
_HP_PRONOUN_CLITIC_RE = re.compile(
    r"(?<!\w)(HP)[ \t]+(saya|aku|anda|kamu|dia)(?!\w)", re.IGNORECASE
)
_DI_HP_HYPHEN_RE = re.compile(r"(?<!\w)(di)-(HP)(?!\w)", re.IGNORECASE)
_GENERAL_STORE_SPEAKER_RE = re.compile(
    r"\bgeneral[ \t]+(?:store|shop|goods|market|items?|supplies?)\b",
    re.IGNORECASE,
)
_JP_FORMAL_SPEAKERS: frozenset[str] = frozenset(
    {
        "王",
        "国王",
        "女王",
        "姫",
        "王子",
        "将軍",
        "騎士団長",
        "長老",
        "執事",
        "司祭",
        "先生",
        "様",
    }
)
_JP_FORMAL_SUFFIXES: tuple[str, ...] = ("様", "先生", "殿")
_DEFAULT_FORMAL_SPEAKERS: frozenset[str] | None = None
_DEFAULT_FORMAL_FACE_NAMES: frozenset[str] | None = None
_HP_PRONOUN_SUFFIX: dict[str, str] = {
    "saya": "ku",
    "aku": "ku",
    "anda": "mu",
    "kamu": "mu",
    "dia": "nya",
}
_DUP_NEGATION_RE = re.compile(
    r"(?<![\w-])(jangan|tidak|nggak|bukan)[ \t]+(\1)(?![\w-])",
    re.IGNORECASE,
)
_DUP_CLITIC_HYPHEN_RE = re.compile(
    r"(?<!\w)([A-Za-z]{2,})-(ku|mu|nya)(?:-\2)+(?!\w)",
    re.IGNORECASE,
)
_DUP_CLITIC_HYPHEN_NYA_RE = re.compile(
    r"(?<!\w)([A-Za-z]{2,})-(nya)(?:nya)+(?!\w)",
    re.IGNORECASE,
)
_DUP_CLITIC_ATTACHED_RE = re.compile(
    r"(?<!\w)([A-Za-z]{2,})(ku|mu|nya)(?:-\2)+(?!\w)",
    re.IGNORECASE,
)
_DUP_HP_SPACED_CLITIC_RE = re.compile(
    r"(?<!\w)(HP)[ \t]+(?:(ku|mu|nya)(?:-\2)+|(nya)(?:nya)+)(?!\w)",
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
_DOUBLE_NYA_SAFE_NAMES: frozenset[str] = frozenset(
    {
        "anya",
        "sanya",
        "vanya",
        "danya",
        "enya",
        "fanya",
        "kanya",
        "manya",
        "panya",
        "ranya",
        "yanya",
        "banya",
        "genya",
        "henya",
        "renya",
        "zanya",
        "sonya",
        "tonya",
        "monya",
        "kenya",
        "lenya",
        "senya",
    }
)
_DOUBLE_NYA_RE = re.compile(r"\b([A-Za-z]+?)(nya)((?:nya)+)\b", re.IGNORECASE)
_ACRONYM_TOKENS_SORTED: tuple[str, ...] = tuple(sorted(STAT_ACRONYMS, key=len, reverse=True))
_ACRONYM_ALT = "|".join(_ACRONYM_TOKENS_SORTED)
_ACRONYM_RE = re.compile(rf"\b(?:{_ACRONYM_ALT})\b")
_GLUED_STAT_RUN_RE = re.compile(rf"(?<![A-Za-z0-9])((?:{_ACRONYM_ALT}){{2,}})(?![A-Za-z0-9])")
_CAP_FANTASY_CANDIDATE_RE = re.compile(r"\b([A-Z][a-z]{5,})\b")
_LOWER_ALPHA_WORD_RE = re.compile(r"\b([a-z]{5,})\b")
_NON_HYBRID_SUFFIXES: frozenset[str] = frozenset(
    {
        "tion",
        "sion",
        "ment",
        "ness",
        "able",
        "ible",
        "less",
        "ship",
        "hood",
        "ward",
        "wise",
        "ical",
        "ious",
        "eous",
        "ance",
        "ence",
        "ings",
        "ally",
        "self",
        "tude",
        "logy",
    }
)
_NON_HYBRID_ENDINGS: tuple[str, ...] = ("ing", "er", "ed", "ly", "or")
_NON_FANTASY_ENGLISH_WORDS: frozenset[str] = frozenset(
    {
        "action",
        "always",
        "animal",
        "answer",
        "around",
        "battle",
        "become",
        "before",
        "behind",
        "better",
        "castle",
        "center",
        "change",
        "course",
        "create",
        "danger",
        "design",
        "detail",
        "dragon",
        "during",
        "effect",
        "energy",
        "enough",
        "expect",
        "family",
        "figure",
        "finish",
        "follow",
        "forest",
        "forget",
        "former",
        "friend",
        "future",
        "garden",
        "gather",
        "global",
        "ground",
        "happen",
        "health",
        "height",
        "hidden",
        "impact",
        "inside",
        "island",
        "leader",
        "length",
        "letter",
        "listen",
        "little",
        "living",
        "manage",
        "market",
        "master",
        "matter",
        "member",
        "memory",
        "method",
        "middle",
        "minute",
        "modern",
        "moment",
        "mother",
        "nation",
        "native",
        "nature",
        "nearby",
        "nearly",
        "normal",
        "notice",
        "number",
        "object",
        "option",
        "origin",
        "parent",
        "people",
        "period",
        "person",
        "planet",
        "please",
        "pocket",
        "powers",
        "prefer",
        "pretty",
        "prison",
        "proper",
        "public",
        "reason",
        "reduce",
        "refuse",
        "region",
        "remain",
        "remind",
        "remove",
        "repair",
        "repeat",
        "report",
        "result",
        "return",
        "reveal",
        "review",
        "reward",
        "safety",
        "school",
        "search",
        "season",
        "second",
        "secret",
        "select",
        "senior",
        "series",
        "server",
        "settle",
        "shadow",
        "shield",
        "should",
        "signal",
        "silent",
        "silver",
        "simple",
        "single",
        "sister",
        "smooth",
        "social",
        "source",
        "speech",
        "spirit",
        "spring",
        "square",
        "stable",
        "status",
        "steady",
        "stream",
        "street",
        "strike",
        "string",
        "strong",
        "studio",
        "sudden",
        "suffer",
        "summer",
        "supply",
        "switch",
        "symbol",
        "system",
        "target",
        "temple",
        "thanks",
        "theory",
        "things",
        "threat",
        "toward",
        "travel",
        "unique",
        "unless",
        "update",
        "useful",
        "valley",
        "values",
        "vessel",
        "victim",
        "vision",
        "visual",
        "volume",
        "weapon",
        "weight",
        "window",
        "winter",
        "within",
        "wonder",
        "worker",
        "writer",
        "yellow",
    }
)
_COMMON_ID_WORD_GUARDS: frozenset[str] = frozenset(
    {
        "abnormal",
        "asrama",
        "dokter",
        "dramatik",
        "durian",
        "elektronik",
        "energi",
        "fantastik",
        "heksagon",
        "hipermarket",
        "istana",
        "karakter",
        "komentar",
        "komputer",
        "lemari",
        "maksimal",
        "master",
        "mekanik",
        "minimal",
        "minimarket",
        "museum",
        "oktagon",
        "optimal",
        "organik",
        "pelarian",
        "pentagon",
        "perdana",
        "poligon",
        "poster",
        "printer",
        "romantik",
        "selamat",
        "semester",
        "seniman",
        "senter",
        "statistik",
        "subnormal",
        "supermarket",
        "teori",
        "terburu",
    }
)
_PRINTING_ESCAPE_KINDS: frozenset[str] = frozenset(
    {"ESCAPE_CORE", "ESCAPE_NESTED", "ESCAPE_PRINTF", "ESCAPE_LITERAL"}
)
_TRAILING_CONTROL_TOKEN_KINDS: frozenset[str] = frozenset(
    {
        "ESCAPE_COLOR",
        "ESCAPE_YANFLY",
        "ESCAPE_WAIT_PAIR",
        "ESCAPE_CARET",
        "ESCAPE_SIZE",
    }
)
_TRAILING_CLOSER_CHARS = " \t\r\n\"'”’»)]"
_SRC_ELLIPSIS_PUNCT_END_RE = re.compile(r"(?:\.{2,}|…)([!?]+)$")
_DST_ELLIPSIS_PUNCT_GARBAGE_RE = re.compile(r"((?:\.{2,}|…)([!?]+))([^\W\d_]{1,8})$")
_TRAILING_CUTOFF_DASH_RE = re.compile(r"(?<!-)(--?|[\u2014\u2015])$")
_TRAILING_ELLIPSIS_END_RE = re.compile(r"(?:\.{3,}|…)$")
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
    is_regex: bool = False
    not_preceded_by_re: re.Pattern[str] | None = None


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
    third_person_re: re.Pattern[str] | None = None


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

    raw_not_preceded_by = entry.get("not_preceded_by")
    not_preceded_by_re = (
        re.compile(str(raw_not_preceded_by), flags) if raw_not_preceded_by else None
    )

    return _CompiledRule(
        regex=regex,
        replacement=replacement,
        preserve_initial_case=preserve_initial_case,
        sentence_start_case=sentence_start_case,
        buckets=buckets,
        registers=registers,
        replace_group=replace_group,
        is_regex=is_regex,
        not_preceded_by_re=not_preceded_by_re,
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
    normalized_prefix = prefix.translate(_CURVED_QUOTE_TRANS)
    if _CONTINUATION_PREFIX_RE.search(normalized_prefix):
        return False
    if span_starts_sentence and _LEADING_OPENERS_RE.match(prefix):
        return True
    return bool(_AFTER_SENTENCE_END_RE.search(normalized_prefix))


def _is_source_all_caps(
    source_text: str | None,
    *,
    source_tokens: Sequence[EscapeToken] | None = None,
) -> bool | None:
    if source_text is None:
        return None
    if not source_text:
        return False
    tokens = source_tokens if source_tokens is not None else tokenize_mv_escapes(source_text)
    plain = "".join(t.raw for t in tokens if t.kind == "TEXT")
    if not plain:
        return False
    upper_count = 0
    for ch in plain:
        if ch.islower():
            return False
        if ch.isupper():
            upper_count += 1
    if upper_count <= 1:
        return False
    stripped = _ACRONYM_RE.sub("", plain)
    if stripped == plain:
        return True
    return sum(1 for ch in stripped if ch.isupper()) > 1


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
        first_person_re=re.compile(
            rf"(?<!\w)({noun_alt})[ \t]+(?:saya|aku|ku)(?!\w)",
            re.IGNORECASE,
        ),
        second_person_re=re.compile(
            rf"(?<!\w)({noun_alt})[ \t]+(?:anda|kamu|mu)(?!\w)",
            re.IGNORECASE,
        ),
        third_person_re=re.compile(rf"(?<!\w)({noun_alt})[ \t]+nya(?!\w)", re.IGNORECASE),
    )


def _apply_possessive_clitics(
    text: str,
    clitics: _PossessiveClitics,
    *,
    register: RegisterKind | None = None,
) -> str:
    def _sub(
        pattern: re.Pattern[str],
        suffix: str,
        src: str,
        *,
        skip_anda: bool = False,
        skip_saya: bool = False,
    ) -> str:
        def repl(match: re.Match[str]) -> str:
            if skip_anda and re.search(r"[ \t]+anda$", match.group(0), re.IGNORECASE):
                return match.group(0)
            if skip_saya and re.search(r"[ \t]+saya$", match.group(0), re.IGNORECASE):
                return match.group(0)
            noun = match.group(1)
            if noun.isupper() and len(noun) >= 2 and not match.group(0).isupper():
                return match.group(0)
            if match.group(0).isupper() and len(match.group(0)) > 1:
                return f"{noun.upper()}{suffix.upper()}"
            return f"{noun}{suffix}"

        return pattern.sub(repl, src)

    out = _sub(clitics.first_person_re, "ku", text, skip_saya=(register == "netral"))
    out = _sub(clitics.second_person_re, "mu", out, skip_anda=(register == "netral"))
    if clitics.third_person_re is not None:
        out = _sub(clitics.third_person_re, "nya", out)
    return out


def _normalize_hp_clitic_spacing(text: str) -> str:
    # Always split glued HP clitics ("HPmu" -> "HP mu"); MP/TP/EP/SP stay glued.
    if "hp" not in text.lower():
        return text

    def repl(match: re.Match[str]) -> str:
        stem = match.group(1)
        clitic = match.group(2)
        if match.group(0).isupper() and len(match.group(0)) > 1:
            return f"{stem.upper()} {clitic.upper()}"
        return f"{stem} {clitic.lower()}"

    return _HP_GLUED_CLITIC_RE.sub(repl, text)


def _normalize_non_hp_clitic_spacing(text: str) -> str:
    """Glue spaced clitics after curated non-HP uppercase acronyms ('MP ku' -> 'MPku')."""
    if not text or (" " not in text and "\t" not in text):
        return text

    def repl(match: re.Match[str]) -> str:
        stem, clitic = match.group(1), match.group(2)
        out_clitic = clitic if clitic.isupper() else clitic.lower()
        return f"{stem}{out_clitic}"

    return _NON_HP_SPACED_CLITIC_RE.sub(repl, text)


def _normalize_di_hp_hyphen(text: str) -> str:
    if "-" not in text or "hp" not in text.lower():
        return text
    return _DI_HP_HYPHEN_RE.sub(r"\1 \2", text)


def _normalize_hp_possessives(text: str, *, register: RegisterKind | None = None) -> str:
    # Convert pronouns ("HP kamu" -> "HP mu") only for HP; keep MP/TP/EP/SP glued.
    # Keep "HP Anda" and "HP saya" intact on netral register to preserve polite consistency.
    if "hp" not in text.lower():
        return text

    def repl(match: re.Match[str]) -> str:
        stem = match.group(1)
        pronoun = match.group(2)
        if register == "netral" and pronoun.lower() in ("anda", "saya"):
            return match.group(0)
        suffix = _HP_PRONOUN_SUFFIX[pronoun.lower()]
        if match.group(0).isupper() and len(match.group(0)) > 1:
            return f"{stem.upper()} {suffix.upper()}"
        return f"{stem} {suffix}"

    return _HP_PRONOUN_CLITIC_RE.sub(repl, text)


def _apply_stutter_pronouns(
    text: str,
    *,
    span_starts_sentence: bool,
    source_all_caps: bool | None,
) -> str:
    def repl(match: re.Match[str]) -> str:
        matched = match.group(0)
        prefix_runs = match.group(1)
        repeat_count = max(1, prefix_runs.count("-"))
        pronoun = match.group(2).lower()
        base_word = "aku" if pronoun == "saya" else "kamu"
        lead_char = base_word[0]
        target = f"{(lead_char + '-') * repeat_count}{base_word}"
        if _keep_upper_sentence_pronoun(
            text,
            match.start(),
            match.end(),
            matched,
            source_all_caps,
        ):
            return target.upper()
        if _is_match_at_sentence_start(text, match.start(), span_starts_sentence):
            if repeat_count > 1:
                parts = [f"{lead_char.upper()}-"] * repeat_count
                return f"{''.join(parts)}{lead_char.upper()}{base_word[1:]}"
            return target[0].upper() + target[1:]
        return target

    return _STUTTER_PRONOUN_RE.sub(repl, text)


def _normalize_cross_letter_stutters(text: str) -> str:
    """Align mismatched 1-letter stutter prefixes (e.g. A-Senang -> S-Senang) safely."""
    if "-" not in text:
        return text

    def repl(match: re.Match[str]) -> str:
        full = match.group(0)
        prefix, stem = match.group(1), match.group(2)
        if prefix.lower() == stem[0].lower():
            return full
        if prefix == "X" and stem[0].isupper():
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
    if "kanan?" not in text.lower():
        return text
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
    if "-Nya" not in text:
        return text

    def repl(match: re.Match[str]) -> str:
        stem = match.group(1)
        lowered = stem.lower()
        if lowered in whitelist or (has_deity_context and lowered in ambiguous_stems):
            return match.group(0)
        if lowered == "hp":
            return f"{stem} nya"
        return f"{stem}nya"

    return _MISUSED_DEITY_NYA_RE.sub(repl, text)


def _fix_duplicate_negations(text: str) -> str:
    """Collapse cross-case and non-idiomatic duplicate negations while sparing idioms/stutters."""
    if " " not in text and "\t" not in text:
        return text
    low = text.lower()
    if "jangan" not in low and "tidak" not in low and "nggak" not in low and "bukan" not in low:
        return text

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


def _fix_clitic_typos(text: str) -> str:
    """Fix missing-'k' LLM clitic typos while preserving casing."""
    if not text:
        return text
    low = text.lower()
    if "bagiu" not in low and "denganu" not in low:
        return text

    def repl(match: re.Match[str]) -> str:
        word = match.group(0)
        return _preserve_replacement_case(word, _CLITIC_TYPO_MAP[word.lower()])

    return _CLITIC_TYPO_RE.sub(repl, text)


def strip_unrequested_markdown_emphasis(dst: str, src: str | None) -> str:
    """Strip Markdown *...* / **...** pairs when the source text contains no '*'."""
    if not dst or "*" not in dst or (src is not None and ("*" in src or "＊" in src)):
        return dst

    def _clean(span: str) -> str:
        out = _MARKDOWN_BOLD_RE.sub(r"\1", span)
        return _MARKDOWN_ITALIC_RE.sub(r"\1", out)

    if "\\" not in dst and "\uff3c" not in dst:
        return _clean(dst)
    return "".join(
        _clean(tok.raw) if tok.kind == "TEXT" else tok.raw for tok in tokenize_mv_escapes(dst)
    )


def _fix_duplicate_clitics(text: str) -> str:
    """Collapse doubled/repeated -ku/-mu/-nya clitics while protecting ID base words."""
    out = text
    if (" " in out or "\t" in out) and "hp" in out.lower():

        def repl_hp_spaced(match: re.Match[str]) -> str:
            stem = match.group(1)
            clitic = match.group(2) or match.group(3)
            assert clitic is not None
            if match.group(0).isupper() and len(match.group(0)) > 1:
                return f"{stem.upper()} {clitic.upper()}"
            return f"{stem} {clitic.lower()}"

        out = _DUP_HP_SPACED_CLITIC_RE.sub(repl_hp_spaced, out)
    if "-" not in out:
        return out
    out = _DUP_CLITIC_HYPHEN_RE.sub(r"\1-\2", out)
    out = _DUP_CLITIC_HYPHEN_NYA_RE.sub(r"\1-\2", out)

    def repl_attached(match: re.Match[str]) -> str:
        stem, clitic = match.group(1), match.group(2)
        base_word = f"{stem}{clitic}"
        if base_word.lower() in _DOUBLE_CLITIC_SAFE_BASES:
            return match.group(0)
        return base_word

    return _DUP_CLITIC_ATTACHED_RE.sub(repl_attached, out)


def _fix_clitic_hyphens(text: str) -> str:
    """Attach -ku/-mu/-nya clitics while sparing prefixes, stutters, and reduplication."""
    if "-" not in text:
        return text

    def repl(match: re.Match[str]) -> str:
        stem, clitic = match.group(1), match.group(2)
        if stem.lower() in _CLITIC_HYPHEN_STOP_STEMS:
            return match.group(0)
        if stem.upper() == "HP":
            out_clitic = clitic if (stem.isupper() and clitic.isupper()) else clitic.lower()
            return f"{stem} {out_clitic}"
        if stem.isupper():
            if clitic == "Nya" and stem.lower() in DEFAULT_DEITY_NYA_WHITELIST:
                return match.group(0)
            out_clitic = clitic if clitic.isupper() else clitic.lower()
            return f"{stem}{out_clitic}"
        if clitic.islower() and (stem.islower() or (stem[0].isupper() and stem[1:].islower())):
            return f"{stem}{clitic}"
        return match.group(0)

    return _CLITIC_HYPHEN_RE.sub(repl, text)


def _fix_double_nya(text: str) -> str:
    if "nyanya" not in text.lower():
        return text

    def repl(match: re.Match[str]) -> str:
        prefix, nya, extra = match.group(1), match.group(2), match.group(3)
        base = f"{prefix}{nya}"
        low_base = base.lower()
        if (
            len(prefix) == 1
            or low_base in _DOUBLE_NYA_SAFE_NAMES
            or low_base.endswith(_DOUBLE_NYA_SAFE_STEMS)
        ):
            if len(extra) > 3:
                return f"{base}{extra[:3]}"
            return match.group(0)
        return base

    return _DOUBLE_NYA_RE.sub(repl, text)


def _dedup_clitic_tail(first: str, rest: list[str]) -> str:
    """Collapse consecutive duplicate clitics in an unattached hyphenated tail linearly."""
    out: list[str] = [first]
    prev_low = first.lower()
    for item in rest:
        low = item.lower()
        if low != prev_low:
            out.append(item)
            prev_low = low
    return "-" + "-".join(out)


def _fold_clitic_hyphen_chains(
    text: str,
    *,
    deity_nya_whitelist: frozenset[str],
    ambiguous_deity_nya_stems: frozenset[str],
    has_deity_context: bool,
) -> str:
    """Fold arbitrarily long hyphenated -ku/-mu/-nya chains in a single O(n) pass."""
    if "-" not in text:
        return text

    def repl(match: re.Match[str]) -> str:
        stem = match.group(1)
        clitics = match.group(2)[1:].split("-")
        stem_parts: list[str] = [stem]
        total_len = len(stem)
        is_upper = stem.isupper()
        is_lower = stem.islower()
        is_title = stem[0].isupper() and stem[1:].islower()
        tail_lower = stem[-3:].lower()

        i = 0
        m = len(clitics)
        while i < m:
            c = clitics[i]
            c_low = c.lower()
            nxt_i = i + 1
            while nxt_i < m and clitics[nxt_i].lower() == c_low:
                nxt_i += 1

            # Drop attached duplicate (e.g. HPku-ku -> HPku), preserving safe bases (e.g. buku-ku).
            if (
                total_len >= len(c) + 2
                and tail_lower.endswith(c_low)
                and not (
                    total_len <= 6 and "".join(stem_parts).lower() in _DOUBLE_CLITIC_SAFE_BASES
                )
            ):
                i = nxt_i
                continue

            if total_len <= 3 and "".join(stem_parts).lower() in _CLITIC_HYPHEN_STOP_STEMS:
                return "".join(stem_parts) + _dedup_clitic_tail(c, clitics[nxt_i:])

            if c == "Nya":
                cur_low = "".join(stem_parts).lower()
                if cur_low in deity_nya_whitelist or (
                    has_deity_context and cur_low in ambiguous_deity_nya_stems
                ):
                    return "".join(stem_parts) + _dedup_clitic_tail(c, clitics[nxt_i:])
                if total_len == 2 and cur_low == "hp":
                    tail = ("-" + "-".join(clitics[nxt_i:])) if nxt_i < m else ""
                    return f"{''.join(stem_parts)} nya{tail}"
                stem_parts.append("nya")
                total_len += 3
                is_upper = False
                is_lower = is_lower or is_title
                tail_lower = "nya"
                i = nxt_i
                continue

            if total_len == 2 and stem_parts[0].upper() == "HP":
                out_c = c if (is_upper and c.isupper()) else c_low
                tail = ("-" + "-".join(clitics[nxt_i:])) if nxt_i < m else ""
                return f"{''.join(stem_parts)} {out_c}{tail}"

            if is_upper:
                out_c = c if c.isupper() else c_low
                stem_parts.append(out_c)
                total_len += len(out_c)
                is_upper = out_c.isupper()
                is_lower = False
                is_title = False
                tail_lower = (tail_lower + c_low)[-3:]
                i = nxt_i
                continue

            if c.islower() and (is_lower or is_title):
                stem_parts.append(c)
                total_len += len(c)
                tail_lower = (tail_lower + c_low)[-3:]
                i = nxt_i
                continue

            return "".join(stem_parts) + _dedup_clitic_tail(c, clitics[nxt_i:])

        return "".join(stem_parts)

    return _CLITIC_HYPHEN_CHAIN_RE.sub(repl, text)


def normalize_clitic_chains_in_span(
    span: str,
    *,
    deity_nya_whitelist: frozenset[str],
    ambiguous_deity_nya_stems: frozenset[str],
    has_deity_context: bool,
) -> str:
    """Normalize clitic typos, hyphens, spacing, and duplicates idempotently in O(n)."""
    cur = _fix_clitic_typos(span)
    for _ in range(4):
        nxt = _fix_duplicate_clitics(cur)
        nxt = _fold_clitic_hyphen_chains(
            nxt,
            deity_nya_whitelist=deity_nya_whitelist,
            ambiguous_deity_nya_stems=ambiguous_deity_nya_stems,
            has_deity_context=has_deity_context,
        )
        nxt = _fix_double_nya(nxt)
        nxt = _normalize_non_hp_clitic_spacing(nxt)
        nxt = _fix_duplicate_clitics(nxt)
        nxt = _fix_double_nya(nxt)
        nxt = _normalize_hp_clitic_spacing(nxt)
        nxt = _normalize_di_hp_hyphen(nxt)
        if nxt == cur:
            break
        cur = nxt
    return cur


def _preserve_replacement_case(matched: str, rep: str) -> str:
    if not rep:
        return ""
    if matched.isupper() and len(matched) > 1:
        return rep.upper()
    if matched and matched[0].isupper():
        return rep[0].upper() + rep[1:]
    return rep[0].lower() + rep[1:]


def _rule_group_repl(
    rep: str,
    grp: int,
    preserve: bool,
    match: re.Match[str],
    *,
    is_regex: bool = False,
) -> str:
    g_start, g_end = match.span(grp)
    target_tok = match.group(grp)
    if g_start < 0 or target_tok is None:
        return match.group(0)
    m_start = match.start()
    rel_start = g_start - m_start
    rel_end = g_end - m_start
    full = match.group(0)
    expanded = match.expand(rep) if is_regex else rep
    rep_val = _preserve_replacement_case(target_tok, expanded) if preserve else expanded
    return f"{full[:rel_start]}{rep_val}{full[rel_end:]}"


def _rule_sent_repl(
    rep: str,
    src: str,
    span_starts_sentence: bool,
    source_all_caps: bool | None,
    match: re.Match[str],
    *,
    is_regex: bool = False,
) -> str:
    matched = match.group(0)
    expanded = match.expand(rep) if is_regex else rep
    if not expanded:
        return ""
    if _keep_upper_sentence_pronoun(
        src,
        match.start(),
        match.end(),
        matched,
        source_all_caps,
    ):
        return expanded.upper()
    if _is_match_at_sentence_start(src, match.start(), span_starts_sentence):
        return expanded[0].upper() + expanded[1:]
    return expanded[0].lower() + expanded[1:]


def _rule_case_repl(rep: str, match: re.Match[str], *, is_regex: bool = False) -> str:
    expanded = match.expand(rep) if is_regex else rep
    return _preserve_replacement_case(match.group(0), expanded)


def _extract_not_preceded_by_prefix(
    src: str,
    pos: int,
    preceding_text: str = "",
    *,
    limit: int = 64,
) -> str:
    """Collect up to `limit` horizontal-space-collapsed chars preceding `pos`."""
    buf: list[str] = []
    prev_ws = False
    for seg, idx in ((src, pos - 1), (preceding_text, len(preceding_text) - 1)):
        while idx >= 0 and len(buf) < limit:
            ch = seg[idx]
            if ch in ("\r", "\n"):
                buf.reverse()
                return "".join(buf)
            if ch in (" ", "\t"):
                if not prev_ws:
                    buf.append(" ")
                    prev_ws = True
            else:
                buf.append(ch)
                prev_ws = False
            idx -= 1
        if len(buf) >= limit:
            break
    buf.reverse()
    return "".join(buf)


def _append_collapsed_tail(tail: str, chunk: str, *, max_len: int = 128) -> str:
    if not chunk:
        return tail
    collapsed = re.sub(r"[ \t]{2,}", " ", chunk)
    combined = tail + collapsed
    return combined[-max_len:] if len(combined) > max_len else combined


def _apply_compiled_rules(
    text: str,
    rules: Sequence[_CompiledRule],
    *,
    bucket: str,
    register: str | None = None,
    span_starts_sentence: bool = True,
    source_all_caps: bool | None = None,
    preceding_text: str = "",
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
        if rule.not_preceded_by_re is not None:
            if rule.regex.search(out) is None:
                continue
            neg_prev = rule.not_preceded_by_re
            cur_out = out
            if rule.replace_group is not None:
                inner_fn: Any = partial(
                    _rule_group_repl,
                    rule.replacement,
                    rule.replace_group,
                    rule.preserve_initial_case,
                    is_regex=rule.is_regex,
                )
            elif rule.sentence_start_case:
                inner_fn = partial(
                    _rule_sent_repl,
                    rule.replacement,
                    cur_out,
                    span_starts_sentence,
                    source_all_caps,
                    is_regex=rule.is_regex,
                )
            elif rule.preserve_initial_case:
                inner_fn = partial(_rule_case_repl, rule.replacement, is_regex=rule.is_regex)
            elif rule.is_regex:
                inner_fn = lambda m, r=rule.replacement: m.expand(r)
            else:
                inner_fn = lambda _, r=rule.replacement: r

            def _guarded_repl(
                match: re.Match[str],
                *,
                _src: str = cur_out,
                _neg: re.Pattern[str] = neg_prev,
                _fn: Any = inner_fn,
                _prev: str = preceding_text,
            ) -> str:
                prefix = _extract_not_preceded_by_prefix(_src, match.start(), _prev)
                if _neg.search(prefix) is not None:
                    return match.group(0)
                return str(_fn(match))

            out = rule.regex.sub(_guarded_repl, out)
        elif rule.replace_group is not None:
            if rule.regex.search(out) is None:
                continue
            out = rule.regex.sub(
                partial(
                    _rule_group_repl,
                    rule.replacement,
                    rule.replace_group,
                    rule.preserve_initial_case,
                    is_regex=rule.is_regex,
                ),
                out,
            )
        elif rule.sentence_start_case:
            if rule.regex.search(out) is None:
                continue
            out = rule.regex.sub(
                partial(
                    _rule_sent_repl,
                    rule.replacement,
                    out,
                    span_starts_sentence,
                    source_all_caps,
                    is_regex=rule.is_regex,
                ),
                out,
            )
        elif rule.preserve_initial_case:
            if rule.regex.search(out) is None:
                continue
            out = rule.regex.sub(
                partial(_rule_case_repl, rule.replacement, is_regex=rule.is_regex),
                out,
            )
        else:
            # Literal rules must bypass re.sub template parsing so backslashes survive verbatim.
            if rule.is_regex:
                out = rule.regex.sub(rule.replacement, out)
            else:
                if rule.regex.search(out) is None:
                    continue
                rep = rule.replacement
                out = rule.regex.sub(lambda _, r=rep: r, out)
    return out


def _source_ends_with_three_dots(
    source_text: str | None,
    *,
    source_lang: str = "en",
    source_tokens: Sequence[EscapeToken] | None = None,
) -> bool:
    """Return True when source ends with exact three dots, ignoring trailing escapes and closers."""
    if not source_text:
        return False
    closers = " \t\r\n\"'”’»)]「」『』" if source_lang == "ja" else " \t\r\n\"'”’»)]"
    resolved = source_tokens if source_tokens is not None else tokenize_mv_escapes(source_text)
    for tok in reversed(resolved):
        if tok.kind != "TEXT":
            if tok.kind in _PRINTING_ESCAPE_KINDS and not _ICON_ESCAPE_PREFIX_RE.match(tok.raw):
                return False
            continue
        rem = tok.raw.rstrip(closers)
        if not rem:
            continue
        if (
            source_lang == "ja"
            and re.search(r"(?:\u2026+|\u30fb{3,}|\u00b7{3,}|。{3,})$", rem) is not None
        ):
            return True
        return re.search(r"(?<!\.)\.{3}$", rem) is not None
    return False


_JP_LATEX_QUOTE_OPEN_RE = re.compile(r"(?<!`)``(?!`)")
_JP_LATEX_QUOTE_CLOSE_RE = re.compile(r"(?<!')''(?!')")


def _normalize_jp_segment(seg: str) -> str:
    work = _JP_CHOONPU_DASH_RE.sub("\u2014", seg)
    work = _JP_ELLIPSIS_RUN_RE.sub("...", work)
    work = _JP_ASCII_ELLIPSIS_RUN_RE.sub("...", work).translate(_JP_FULLWIDTH_ALNUM_TRANS)
    work = _JP_PUNCT_BEFORE_LATIN_RE.sub(r"\1 ", work).translate(_JP_FULLWIDTH_PUNCT_TRANS)
    if "``" in work:
        work = _JP_LATEX_QUOTE_OPEN_RE.sub("'", work)
    if "''" in work:
        work = _JP_LATEX_QUOTE_CLOSE_RE.sub("'", work)
    work = _JP_TRAILING_CHOONPU_RE.sub("", work)
    work = _JP_LATIN_INTERPUNCT_RE.sub(" ", work)
    return _JP_ELLIPSIS_COMMA_RE.sub("...", work)


def _normalize_jp_span_preserving_urls(span: str) -> str:
    if not span:
        return span
    if "http" not in span.lower():
        return _normalize_jp_segment(span)
    parts: list[str] = []
    cursor = 0
    for match in _URL_INLINE_RE.finditer(span):
        if match.start() > cursor:
            parts.append(_normalize_jp_segment(span[cursor : match.start()]))
        parts.append(match.group(0))
        cursor = match.end()
    if cursor < len(span):
        parts.append(_normalize_jp_segment(span[cursor:]))
    return "".join(parts)


def _normalize_jp_ellipsis_span_preserving_urls(span: str) -> str:
    if not span or _JP_ELLIPSIS_RUN_RE.search(span) is None:
        return span
    if "http" not in span.lower():
        return _JP_ELLIPSIS_RUN_RE.sub("...", span)
    parts: list[str] = []
    cursor = 0
    for match in _URL_INLINE_RE.finditer(span):
        if match.start() > cursor:
            parts.append(_JP_ELLIPSIS_RUN_RE.sub("...", span[cursor : match.start()]))
        parts.append(match.group(0))
        cursor = match.end()
    if cursor < len(span):
        parts.append(_JP_ELLIPSIS_RUN_RE.sub("...", span[cursor:]))
    return "".join(parts)


def normalize_jp_ellipsis_runs_preserving_urls(text: str) -> str:
    """Collapse JP/MT ellipsis runs outside MV escapes and URLs, keeping single nakaguro."""
    if not text or _JP_ELLIPSIS_RUN_RE.search(text) is None:
        return text
    if "\\" not in text and "\uff3c" not in text:
        return _normalize_jp_ellipsis_span_preserving_urls(text)
    return "".join(
        _normalize_jp_ellipsis_span_preserving_urls(tok.raw) if tok.kind == "TEXT" else tok.raw
        for tok in tokenize_mv_escapes(text)
    )


def normalize_jp_punctuation_preserving_urls(text: str) -> str:
    """Normalize JP dashes, stray choonpu, ellipses, and fullwidth forms outside escapes/URLs."""
    if not text:
        return text
    if "\\" not in text and "\uff3c" not in text:
        return _normalize_jp_span_preserving_urls(text)
    return "".join(
        _normalize_jp_span_preserving_urls(tok.raw) if tok.kind == "TEXT" else tok.raw
        for tok in tokenize_mv_escapes(text)
    )


_DUP_FURIGANA_PAREN_RE = re.compile(
    r"\b([A-Za-z][A-Za-z0-9'\- ]{1,40}?)\s*[(\uff08]\s*\1\s*[)\uff09]",
    re.IGNORECASE,
)


_VISIBLE_RUBY_OR_ICON_RE = re.compile(
    r"^(?:\\r[b]?\[|\uff3cr[b]?\[|\\(?:i|ii|iw|ia|is|it)\[)",
    re.IGNORECASE,
)
_SINGLE_HTML_TAG_RE = re.compile(
    r"<(?:[A-Za-z][A-Za-z0-9]*\s*/?|/[A-Za-z][A-Za-z0-9]*)>",
    re.IGNORECASE,
)


def _find_trailing_html_tag_or_ws_start(text: str) -> int:
    """Return start index of trailing HTML tags/whitespace, or len(text) if none."""
    end = len(text)
    while end > 0:
        if text[end - 1].isspace():
            end -= 1
            continue
        if text[end - 1] != ">":
            break
        lt = text.rfind("<", 0, end)
        if lt < 0 or _SINGLE_HTML_TAG_RE.fullmatch(text[lt:end]) is None:
            break
        end = lt
    return end


def _is_nonprinting_trailing_control(tok: EscapeToken) -> bool:
    if tok.kind not in _TRAILING_CONTROL_TOKEN_KINDS:
        return False
    return _VISIBLE_RUBY_OR_ICON_RE.match(tok.raw) is None


def _rstrip_trailing_controls(text: str) -> str:
    tokens = list(tokenize_mv_escapes(text))
    while tokens:
        tok = tokens[-1]
        if _is_nonprinting_trailing_control(tok):
            tokens.pop()
            continue
        if tok.kind == "TEXT":
            trimmed = tok.raw[: _find_trailing_html_tag_or_ws_start(tok.raw)]
            if not trimmed:
                tokens.pop()
                continue
            return "".join(t.raw for t in tokens[:-1]) + trimmed
        break
    return "".join(t.raw for t in tokens)


def repair_unclosed_jp_quote(text: str, source_text: str) -> str:
    """Append missing closing `\"` when JP source is wrapped in a complete `「...」` pair."""
    if (
        not text
        or not source_text
        or source_text.count("「") != 1
        or source_text.count("」") != 1
        or not _rstrip_trailing_controls(source_text).endswith("」")
    ):
        return text
    stripped = text.rstrip()
    if text.count('"') % 2 != 1 or stripped.endswith('"'):
        return text
    if "\\" not in stripped and "\uff3c" not in stripped and "<" not in stripped:
        trailing_ws = text[len(stripped) :]
        return f'{stripped}"{trailing_ws}'
    tokens = list(tokenize_mv_escapes(text))
    trailing_parts: list[str] = []
    while tokens:
        tok = tokens[-1]
        if _is_nonprinting_trailing_control(tok):
            trailing_parts.append(tok.raw)
            tokens.pop()
            continue
        if tok.kind == "TEXT" and not tok.raw.strip():
            trailing_parts.append(tok.raw)
            tokens.pop()
            continue
        if tok.kind == "TEXT":
            tail_start = _find_trailing_html_tag_or_ws_start(tok.raw)
            if tail_start < len(tok.raw):
                trailing_parts.append(tok.raw[tail_start:])
            core_rstrip = tok.raw[:tail_start]
            if not core_rstrip:
                tokens.pop()
                continue
            if core_rstrip.endswith('"'):
                return text
            prefix = "".join(t.raw for t in tokens[:-1]) + core_rstrip
            return f'{prefix}"{"".join(reversed(trailing_parts))}'
        break
    prefix = "".join(t.raw for t in tokens)
    return f'{prefix}"{"".join(reversed(trailing_parts))}'


def collapse_duplicate_furigana_parens(text: str, source_text: str | None) -> str:
    """Collapse repeated ``X (X)`` furigana echoes on prose spans only."""
    if not text or not source_text:
        return text
    src_low = source_text.lower()
    if (
        "(" not in source_text
        and "\uff08" not in source_text
        and "\\rb[" not in src_low
        and "\\ruby[" not in src_low
    ):
        return text
    if "(" not in text and "\uff08" not in text:
        return text
    return "".join(
        _DUP_FURIGANA_PAREN_RE.sub(r"\1", tok.raw) if tok.kind == "TEXT" else tok.raw
        for tok in tokenize_mv_escapes(text)
    )


def _normalize_jp_text_preserving_margins(
    text: str,
    sorted_terms: Sequence[str],
) -> str:
    """Normalize fullwidth JP chars/punctuation inside each line core without touching margins."""
    out_lines: list[str] = []
    for raw_line in text.splitlines(keepends=True):
        if raw_line.endswith("\r\n"):
            line_body, line_end = raw_line[:-2], "\r\n"
        elif raw_line.endswith(("\n", "\r")):
            line_body, line_end = raw_line[:-1], raw_line[-1]
        else:
            line_body, line_end = raw_line, ""
        margin_match = _LINE_MARGIN_RE.match(line_body)
        if margin_match is None:
            out_lines.append(raw_line)
            continue
        leading_ws, core, trailing_ws = margin_match.groups()
        if not core:
            out_lines.append(raw_line)
            continue
        items = split_text_with_terms(tokenize_mv_escapes(core), sorted_terms)
        pieces: list[str] = []
        for is_term, payload in items:
            if is_term:
                assert isinstance(payload, str)
                pieces.append(payload)
            else:
                assert isinstance(payload, EscapeToken)
                pieces.append(
                    _normalize_jp_span_preserving_urls(payload.raw)
                    if payload.kind == "TEXT"
                    else payload.raw
                )
        out_lines.append(f"{leading_ws}{''.join(pieces)}{trailing_ws}{line_end}")
    return "".join(out_lines)


def _split_trailing_control_and_closers(
    text: str,
    *,
    tokens: Sequence[EscapeToken] | None = None,
) -> tuple[str | None, str]:
    """Peel trailing non-printing MV escapes, whitespace, and closing punctuation/brackets."""
    tok_list = list(tokens if tokens is not None else tokenize_mv_escapes(text))
    trailing_parts: list[str] = []
    while tok_list:
        tok = tok_list[-1]
        if tok.kind != "TEXT":
            if tok.kind in _TRAILING_CONTROL_TOKEN_KINDS or _ICON_ESCAPE_PREFIX_RE.match(tok.raw):
                trailing_parts.append(tok.raw)
                tok_list.pop()
                continue
            return None, ""
        core = tok.raw.rstrip(_TRAILING_CLOSER_CHARS)
        closer = tok.raw[len(core) :]
        if closer:
            trailing_parts.append(closer)
        if not core:
            tok_list.pop()
            continue
        prefix = "".join(t.raw for t in tok_list[:-1]) + core
        return prefix, "".join(reversed(trailing_parts))
    return None, ""


def strip_trailing_ellipsis_punct_garbage(
    text: str,
    source_text: str | None,
    *,
    source_tokens: Sequence[EscapeToken] | None = None,
    text_tokens: Sequence[EscapeToken] | None = None,
) -> str:
    """Strip stray lowercase letter suffix after ..!/...!/..?/...? when source matches."""
    if not text or not source_text:
        return text
    if not any(ch in source_text for ch in ("!", "?", "！", "？")) or (
        ".." not in source_text and "…" not in source_text
    ):
        return text
    src_core, _ = _split_trailing_control_and_closers(source_text, tokens=source_tokens)
    if not src_core:
        return text
    src_match = _SRC_ELLIPSIS_PUNCT_END_RE.search(src_core.translate(_FULLWIDTH_EXCL_QUEST_TRANS))
    if src_match is None:
        return text
    src_punct = src_match.group(1)

    dst_core, dst_trailing = _split_trailing_control_and_closers(text, tokens=text_tokens)
    if not dst_core:
        return text
    dst_match = _DST_ELLIPSIS_PUNCT_GARBAGE_RE.search(dst_core)
    if dst_match is None or dst_match.group(2) != src_punct or not dst_match.group(3).islower():
        return text
    cleaned_core = dst_core[: dst_match.start()] + dst_match.group(1)
    return f"{cleaned_core}{dst_trailing}"


def restore_trailing_cutoff_dash(
    text: str,
    source_text: str | None,
    *,
    source_tokens: Sequence[EscapeToken] | None = None,
    text_tokens: Sequence[EscapeToken] | None = None,
) -> str:
    """Restore trailing cutoff dash (-/--/em-dash) when ellipsis replaced it."""
    if not text or not source_text:
        return text
    if ("-" not in source_text and "\u2014" not in source_text and "\u2015" not in source_text) or (
        "..." not in text and "…" not in text
    ):
        return text
    src_core, _ = _split_trailing_control_and_closers(source_text, tokens=source_tokens)
    if not src_core:
        return text
    src_match = _TRAILING_CUTOFF_DASH_RE.search(src_core)
    if src_match is None or src_match.start() == 0:
        return text

    dst_core, dst_trailing = _split_trailing_control_and_closers(text, tokens=text_tokens)
    if not dst_core:
        return text
    dst_match = _TRAILING_ELLIPSIS_END_RE.search(dst_core)
    if dst_match is None or dst_match.start() == 0:
        return text
    return f"{dst_core[: dst_match.start()]}{src_match.group(1)}{dst_trailing}"


def strip_leaked_face_tags(text: str, source_text: str | None = None) -> str:
    """Strip leaked [face:...] metadata tags and redundant spaces when absent from source."""
    if not text or "[face:" not in text.lower():
        return text
    src_tags = (
        {m.group(0).lower() for m in _FACE_TAG_RE.finditer(source_text)}
        if source_text is not None
        else set()
    )

    def _clean_span(span: str, *, has_prev_token: bool) -> str:
        out: list[str] = []
        last = 0
        for match in _FACE_TAG_RE.finditer(span):
            if match.group(0).lower() in src_tags:
                continue
            before = span[last : match.start()]
            after_pos = match.end()
            while after_pos < len(span) and span[after_pos] in (" ", "\t"):
                after_pos += 1
            if before.endswith((" ", "\t")):
                stripped_before = before.rstrip(" \t")
                if after_pos < len(span) and (
                    (stripped_before and not stripped_before.endswith("\n"))
                    or (not stripped_before and has_prev_token and last == 0)
                ):
                    before = f"{stripped_before} "
                else:
                    before = stripped_before
            out.append(before)
            last = after_pos
        if last == 0:
            return span
        out.append(span[last:])
        return "".join(out)

    parts: list[str] = []
    for idx, tok in enumerate(tokenize_mv_escapes(text)):
        parts.append(
            _clean_span(tok.raw, has_prev_token=(idx > 0)) if tok.kind == "TEXT" else tok.raw
        )
    return "".join(parts)


def strip_unexpected_zero_width_chars(text: str, source_text: str | None = None) -> str:
    """Strip BOM unconditionally and zero-width characters absent from source_text."""
    if not text or _ZERO_WIDTH_RE.search(text) is None:
        return text
    if not source_text:
        return _ZERO_WIDTH_RE.sub("", text)
    disallowed = [
        ch for ch in _ZERO_WIDTH_CHARS if ch in text and (ch == "\ufeff" or ch not in source_text)
    ]
    if not disallowed:
        return text
    return re.sub("[" + "".join(disallowed) + "]", "", text)


def _is_variation_selector(cp: int) -> bool:
    return (0xFE00 <= cp <= 0xFE0F) or (0xE0100 <= cp <= 0xE01EF)


def _is_common_combining_diacritic(cp: int) -> bool:
    return (
        (0x0300 <= cp <= 0x036F)
        or (0x1AB0 <= cp <= 0x1AFF)
        or (0x1DC0 <= cp <= 0x1DFF)
        or (0x20D0 <= cp <= 0x20FF)
        or (0xFE20 <= cp <= 0xFE2F)
    )


def is_non_latin_script_char(ch: str) -> bool:
    """Return True if ch is a non-Latin script letter or script-specific combining mark."""
    cp = ord(ch)
    if cp < 0x0370:
        return False
    if is_cjk_script_char(ch):
        return True
    cat = unicodedata.category(ch)
    if cat[0] not in ("L", "M"):
        return False
    if _is_variation_selector(cp) or _is_common_combining_diacritic(cp):
        return False
    return not (cat[0] == "L" and unicodedata.name(ch, "").startswith("LATIN "))


def _collect_allowed_non_ascii_chars(source_text: str | None) -> set[str]:
    if not source_text or source_text.isascii():
        return set()
    allowed: set[str] = set()
    for form in (
        source_text,
        unicodedata.normalize("NFC", source_text),
        unicodedata.normalize("NFD", source_text),
    ):
        for ch in form:
            if not ch.isascii():
                allowed.add(ch)
    return allowed


def _kaomoji_spans(span: str) -> list[tuple[int, int]]:
    raw_spans = [
        (m.start(), m.end())
        for pat in (KAOMOJI_BRACKET_RE, KAOMOJI_BARE_RE)
        for m in pat.finditer(span)
    ]
    if not raw_spans:
        return []
    raw_spans.sort()
    merged: list[tuple[int, int]] = [raw_spans[0]]
    for start, end in raw_spans[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return merged


def _is_japanese_script_char(ch: str) -> bool:
    return is_cjk_script_char(ch)


def _filter_non_latin_segment(
    segment: str,
    allowed_chars: set[str],
    *,
    preserve_ja: bool = False,
) -> tuple[str, bool]:
    if segment.isascii():
        return segment, False
    out: list[str] = []
    changed = False
    prev_stripped = False
    for ch in segment:
        cp = ord(ch)
        if cp < 0x0080:
            out.append(ch)
            prev_stripped = False
            continue
        if ch in allowed_chars or (preserve_ja and _is_japanese_script_char(ch)):
            out.append(ch)
            prev_stripped = False
            continue
        if is_non_latin_script_char(ch):
            changed = True
            prev_stripped = True
            continue
        cat = unicodedata.category(ch)
        if prev_stripped and cat[0] == "M" and not _is_variation_selector(cp):
            changed = True
            continue
        out.append(ch)
        prev_stripped = False
    return ("".join(out) if changed else segment), changed


def strip_unexpected_non_latin_chars(
    text: str,
    source_text: str | None = None,
    *,
    source_lang: str = "en",
) -> str:
    """Strip stray non-Latin letters/marks absent from source while sparing kaomoji and symbols."""
    if not text or text.isascii():
        return text
    allowed_chars = _collect_allowed_non_ascii_chars(source_text)
    # Keep leaked CJK script chars intact in JA/ZH mode so qa_script_leak can flag them.
    preserve_ja = source_lang in ("ja", "zh")

    def _clean_text_span(span: str, *, preserve_leading_indent: bool) -> str:
        if not span or span.isascii():
            return span
        protected = _kaomoji_spans(span)
        if not protected:
            cleaned, changed = _filter_non_latin_segment(
                span, allowed_chars, preserve_ja=preserve_ja
            )
        else:
            pieces: list[str] = []
            changed = False
            cursor = 0
            for start, end in protected:
                if start > cursor:
                    part, part_changed = _filter_non_latin_segment(
                        span[cursor:start], allowed_chars, preserve_ja=preserve_ja
                    )
                    pieces.append(part)
                    changed = changed or part_changed
                pieces.append(span[start:end])
                cursor = end
            if cursor < len(span):
                part, part_changed = _filter_non_latin_segment(
                    span[cursor:], allowed_chars, preserve_ja=preserve_ja
                )
                pieces.append(part)
                changed = changed or part_changed
            cleaned = "".join(pieces) if changed else span
        if not changed:
            return span
        if not preserve_leading_indent:
            return _MULTI_SPACE_RE.sub(" ", cleaned)
        lead_len = len(cleaned) - len(cleaned.lstrip(" \t"))
        return cleaned[:lead_len] + _MULTI_SPACE_RE.sub(" ", cleaned[lead_len:])

    parts: list[str] = []
    for idx, tok in enumerate(tokenize_mv_escapes(text)):
        parts.append(
            _clean_text_span(tok.raw, preserve_leading_indent=(idx == 0))
            if tok.kind == "TEXT"
            else tok.raw
        )
    return "".join(parts)


def _sub_text_spans(
    text: str,
    pattern: re.Pattern[str],
    repl: str,
    protected_terms: Sequence[str] = (),
    *,
    sorted_terms: tuple[str, ...] | None = None,
    text_tokens: Sequence[EscapeToken] | None = None,
) -> str:
    resolved_terms = (
        sorted_terms if sorted_terms is not None else _sorted_non_stat_terms(protected_terms)
    )
    resolved_tokens = text_tokens if text_tokens is not None else tokenize_mv_escapes(text)
    items = split_text_with_terms(resolved_tokens, resolved_terms)
    out: list[str] = []
    for is_term, payload in items:
        if is_term:
            assert isinstance(payload, str)
            out.append(payload)
        else:
            assert isinstance(payload, EscapeToken)
            out.append(pattern.sub(repl, payload.raw) if payload.kind == "TEXT" else payload.raw)
    return "".join(out)


def strip_comma_before_ellipsis(
    text: str,
    source_text: str | None,
    *,
    protected_terms: Sequence[str] = (),
    source_tokens: Sequence[EscapeToken] | None = None,
    sorted_terms: tuple[str, ...] | None = None,
    text_tokens: Sequence[EscapeToken] | None = None,
) -> str:
    """Remove stray comma before ellipsis on TEXT spans unless source already has it."""
    if not text or source_text is None:
        return text
    if "," not in text or ("..." not in text and "…" not in text):
        return text
    resolved_src = source_tokens if source_tokens is not None else tokenize_mv_escapes(source_text)
    for tok in resolved_src:
        if tok.kind == "TEXT" and _COMMA_BEFORE_ELLIPSIS_RE.search(tok.raw) is not None:
            return text
    return _sub_text_spans(
        text,
        _COMMA_BEFORE_ELLIPSIS_RE,
        r"\1",
        protected_terms,
        sorted_terms=sorted_terms,
        text_tokens=text_tokens,
    )


def strip_dash_before_ellipsis(
    text: str,
    source_text: str | None,
    *,
    protected_terms: Sequence[str] = (),
    source_tokens: Sequence[EscapeToken] | None = None,
    sorted_terms: tuple[str, ...] | None = None,
    text_tokens: Sequence[EscapeToken] | None = None,
) -> str:
    """Normalize em/en-dash before ellipsis on TEXT spans when source ends with ellipsis."""
    if not text or source_text is None:
        return text
    if ("\u2014" not in text and "\u2015" not in text and "\u2013" not in text) or (
        "..." not in text and "…" not in text
    ):
        return text
    src_core, _ = _split_trailing_control_and_closers(source_text, tokens=source_tokens)
    if (
        not src_core
        or _TRAILING_CUTOFF_DASH_RE.search(src_core) is not None
        or _TRAILING_ELLIPSIS_END_RE.search(src_core) is None
    ):
        return text
    resolved_src = source_tokens if source_tokens is not None else tokenize_mv_escapes(source_text)
    for tok in resolved_src:
        if tok.kind == "TEXT" and _DASH_BEFORE_ELLIPSIS_RE.search(tok.raw) is not None:
            return text
    return _sub_text_spans(
        text,
        _DASH_BEFORE_ELLIPSIS_RE,
        r"\1",
        protected_terms,
        sorted_terms=sorted_terms,
        text_tokens=text_tokens,
    )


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
    out = _SPLIT_PERIOD_ELLIPSIS_RE.sub(r".\1", out)
    if collapse_trailing_ellipsis:
        out = _TRAILING_MULTI_DOT_RE.sub("...", out)
    if not preserve_leading_indent:
        return _MULTI_SPACE_RE.sub(" ", out)
    lead_len = len(out) - len(out.lstrip(" \t"))
    return out[:lead_len] + _MULTI_SPACE_RE.sub(" ", out[lead_len:])


_SPACE_BEFORE_OPEN_PAREN_RE = re.compile(
    r"(?<![A-Za-z0-9_/.:])([A-Za-z\u00C0-\u024F]{2,})(?=\((?!(?:s|es)\))[A-Za-z\u00C0-\u024F]{2,})"
)
_OPEN_QUOTE_LOWER_RE = re.compile(r'(["\'“‘])([a-z\u00e0-\u00ff])')
_DISALLOWED_BEFORE_QUOTE_RE = re.compile(r"(?:,|\.{2,}|\u2026|\u2014|\u2013|--)$")


def _add_space_before_open_paren_preserving_urls(span: str) -> str:
    """Insert a space between Latin word>=2 and `(word>=2)` outside URLs."""
    if "(" not in span:
        return span
    if "http" not in span.lower():
        return _SPACE_BEFORE_OPEN_PAREN_RE.sub(r"\1 ", span)
    parts: list[str] = []
    cursor = 0
    for match in _URL_INLINE_RE.finditer(span):
        if match.start() > cursor:
            parts.append(_SPACE_BEFORE_OPEN_PAREN_RE.sub(r"\1 ", span[cursor : match.start()]))
        parts.append(match.group(0))
        cursor = match.end()
    if cursor < len(span):
        parts.append(_SPACE_BEFORE_OPEN_PAREN_RE.sub(r"\1 ", span[cursor:]))
    return "".join(parts)


def _prev_visible_context(out_parts: Sequence[str]) -> str:
    """Return accumulated visible text before current span, skipping trailing zero-width codes."""
    idx = len(out_parts) - 1
    while idx >= 0 and (
        _is_zero_width_prefix_code(out_parts[idx]) or out_parts[idx] in ("\\.", "\\|", "\\!", "\\^")
    ):
        idx -= 1
    if idx < 0:
        return ""
    return "".join(out_parts[: idx + 1])


_LINE_START_SPEAKER_PAT = (
    r"(?:[A-Za-z\u00C0-\u024F]"
    r"(?:[A-Za-z0-9\u00C0-\u024F'._-]{0,19}[A-Za-z0-9\u00C0-\u024F])?"
    r"|[\*＊])"
)
_LINE_START_SPEAKER_TOKEN_RE = re.compile(rf"^{_LINE_START_SPEAKER_PAT}$")
_LINE_START_GLUED_QUOTE_RE = re.compile(
    rf'^([ \t]*{_LINE_START_SPEAKER_PAT})(["\u201c])(?=[^\s"\u201d])'
)
_OPEN_QUOTE_NONSPACE_RE = re.compile(r'^(["\u201c])(?=[^\s"\u201d])')


def _add_space_before_dialogue_quote_segment(seg: str, *, prev_visible: str) -> str:
    """Insert a space between a line-start speaker token and its opening dialogue quote."""
    if not seg or ('"' not in seg and "\u201c" not in seg):
        return seg
    lines = seg.split("\n")
    out_lines: list[str] = []
    for idx, line in enumerate(lines):
        line_prev = prev_visible.rsplit("\n", 1)[-1] if idx == 0 else ""
        if not line_prev.strip(" \t"):
            line = _LINE_START_GLUED_QUOTE_RE.sub(r"\1 \2", line, count=1)
        elif (
            not line_prev.endswith((" ", "\t"))
            and _LINE_START_SPEAKER_TOKEN_RE.fullmatch(line_prev.lstrip(" \t")) is not None
            and _OPEN_QUOTE_NONSPACE_RE.match(line) is not None
        ):
            line = f" {line}"
        out_lines.append(line)
    return "\n".join(out_lines)


def add_space_before_dialogue_quote(
    text: str,
    *,
    custom_tags: Sequence[str] = (),
    enable_mz_slug_macros: bool = True,
) -> str:
    """Space `Speaker"quote"` at line starts on TEXT tokens only without touching escapes."""
    if not text or ('"' not in text and "\u201c" not in text):
        return text
    tokens = tokenize_mv_escapes(
        text,
        custom_tags=custom_tags,
        enable_mz_slug_macros=enable_mz_slug_macros,
    )
    out: list[str] = []
    for tok in tokens:
        if tok.kind != "TEXT":
            out.append(tok.raw)
            continue
        out.append(
            _add_space_before_dialogue_quote_segment(
                tok.raw, prev_visible=_prev_visible_context(out)
            )
        )
    return "".join(out)


_NON_SPEAKER_QUOTE_INTROS: frozenset[str] = frozenset(
    {
        "kata",
        "istilah",
        "frasa",
        "tulisan",
        "teks",
        "label",
        "judul",
        "kalimat",
        "disebut",
        "berarti",
        "artinya",
    }
)


def _quote_context_allows_cap(before: str, *, allow_line_start_quote: bool) -> bool:
    """Return True if text immediately preceding an opening quote permits capitalization."""
    if before and before[-1].isalnum():
        return False
    stripped = before.rstrip(" \t")
    if not stripped or stripped.endswith("\n"):
        return allow_line_start_quote
    if _DISALLOWED_BEFORE_QUOTE_RE.search(stripped) is not None:
        return False
    if stripped.endswith((":", "!", "?")):
        return True
    if allow_line_start_quote:
        line_before = stripped.rsplit("\n", 1)[-1].lstrip(" \t")
        if line_before.casefold() in _NON_SPEAKER_QUOTE_INTROS:
            return False
        if _LINE_START_SPEAKER_TOKEN_RE.fullmatch(line_before) is not None:
            return True
    return stripped.endswith(".") and not stripped.endswith("..")


def _capitalize_dialogue_opening_quotes_segment(
    seg: str,
    *,
    prev_visible: str,
    allow_line_start_quote: bool,
) -> str:
    if not seg:
        return seg
    work = seg
    # 1. Handle opening quote right before an escape code (e.g. `Pa: "\C[1]tidak..."`).
    if prev_visible and prev_visible[-1] in ('"', "'", "\u201c", "\u2018"):
        lead_ws = len(work) - len(work.lstrip(" \t"))
        rem = work[lead_ws:]
        if (
            rem
            and rem[0].islower()
            and not _is_non_capitalizable_prose_start(rem)
            and _quote_context_allows_cap(
                prev_visible[:-1], allow_line_start_quote=allow_line_start_quote
            )
        ):
            work = f"{work[:lead_ws]}{rem[0].upper()}{rem[1:]}"

    # 2. Handle inline opening quotes inside `work` (e.g. `Pa: "aku..."`, `Halo.\nPa: "aku..."`).
    if not any(q in work for q in ('"', "'", "\u201c", "\u2018")):
        return work

    def _repl(match: re.Match[str]) -> str:
        quote_ch = match.group(1)
        first_ch = match.group(2)
        inner_rest = work[match.start(2) :]
        if _is_non_capitalizable_prose_start(inner_rest):
            return match.group(0)
        before = prev_visible + work[: match.start()]
        if not _quote_context_allows_cap(before, allow_line_start_quote=allow_line_start_quote):
            return match.group(0)
        return f"{quote_ch}{first_ch.upper()}"

    return _OPEN_QUOTE_LOWER_RE.sub(_repl, work)


def _capitalize_dialogue_opening_quotes(
    span: str,
    *,
    prev_visible: str,
    allow_line_start_quote: bool,
) -> str:
    """Capitalize first letter after dialogue opening quotes outside URLs safely."""
    if not span:
        return span
    if "http" not in span.lower():
        return _capitalize_dialogue_opening_quotes_segment(
            span,
            prev_visible=prev_visible,
            allow_line_start_quote=allow_line_start_quote,
        )
    parts: list[str] = []
    cursor = 0
    running_prev = prev_visible
    for match in _URL_INLINE_RE.finditer(span):
        if match.start() > cursor:
            seg = span[cursor : match.start()]
            updated = _capitalize_dialogue_opening_quotes_segment(
                seg,
                prev_visible=running_prev,
                allow_line_start_quote=allow_line_start_quote,
            )
            parts.append(updated)
            running_prev += updated
        url_txt = match.group(0)
        parts.append(url_txt)
        running_prev += url_txt
        cursor = match.end()
    if cursor < len(span):
        seg = span[cursor:]
        parts.append(
            _capitalize_dialogue_opening_quotes_segment(
                seg,
                prev_visible=running_prev,
                allow_line_start_quote=allow_line_start_quote,
            )
        )
    return "".join(parts)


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


def _lowercase_leading_battle_word(text: str) -> str:
    match = _MV_BATTLE_LEADING_WORD_RE.match(text)
    if match is None:
        return text
    ws, word = match.group(1), match.group(2)
    alpha = "".join(ch for ch in word if ch.isalpha())
    if not alpha or not word[0].isupper():
        return text
    if alpha.upper() in STAT_ACRONYMS or (len(alpha) >= 2 and alpha.isupper()):
        return text
    return f"{ws}{word[0].lower()}{word[1:]}{text[match.end() :]}"


def _strip_leading_prose_openers(text: str) -> tuple[int, str]:
    stripped = text.lstrip(_PROSE_OPENERS_STRIP)
    return len(text) - len(stripped), stripped


def _is_non_capitalizable_prose_start(rem: str) -> bool:
    return bool(_URL_START_RE.match(rem) or _QUANTITY_PREFIX_RE.match(rem))


def _source_body_starts_upper(
    source_text: str | None,
    *,
    bucket: UnitBucket,
    source_tokens: Sequence[EscapeToken] | None = None,
) -> bool:
    if not source_text:
        return False
    lead_ws = len(source_text) - len(source_text.lstrip(" \t"))
    work = source_text[lead_ws:]
    start = lead_ws
    namebox_match = _LEADING_NAMEBOX_RE.match(work)
    if namebox_match is not None:
        nb_len = len(namebox_match.group(0))
        work = work[nb_len:]
        start += nb_len
    if bucket == "DIALOGUE":
        sp_prefix, _ = extract_inline_speaker_prefix(work)
        if sp_prefix:
            start += len(sp_prefix)
            work = work[len(sp_prefix) :]
    resolved = (
        _slice_tokens_range(source_tokens, start, len(source_text))
        if source_tokens is not None
        else tokenize_mv_escapes(work)
    )
    for tok in resolved:
        if tok.kind != "TEXT":
            if (
                (tok.kind == "ESCAPE_YANFLY" and _LEADING_NAMEBOX_RE.fullmatch(tok.raw))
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


_JP_NON_CAP_PREFIXES: tuple[str, ...] = ("...", "\u2026", "\u2014", "\u2015", "\u30fb", "\u2025")
_JP_INLINE_SPEAKER_PREFIX_RE = re.compile(r"^[^\r\n:：]{1,24}[：:][ \t]*")
_JP_BRACKET_SPEAKER_PREFIX_RE = re.compile(
    r"^[^\r\n「『」』：:\s。！？!?.,、，\u2026\u2014\u2015\u30fb\u2025\-~〜]{1,12}(?=[「『])"
)
_JP_NARRATIVE_CLAUSE_END_RE = re.compile(
    r"(?:[はがをにでともへ]|って|った|いた|した|言う|叫ぶ|呟く)$"
)


def capitalize_dialogue_opening_quotes_in_text(
    text: str,
    *,
    source_text: str | None = None,
    bucket: str = "DIALOGUE",
    source_lang: str = "ja",
    custom_tags: Sequence[str] = (),
    enable_mz_slug_macros: bool = True,
) -> str:
    """Apply dialogue opening-quote capitalization across TEXT tokens outside escapes."""
    if not text or not any(q in text for q in ('"', "'", "\u201c", "\u2018")):
        return text
    bucket_key = bucket.strip().upper()
    allow_line_quote_cap = (
        _jp_source_allows_cap_start(source_text, bucket_key=bucket_key, source_tokens=None)
        if source_lang == "ja" and source_text is not None
        else True
    )
    tokens = tokenize_mv_escapes(
        text,
        custom_tags=custom_tags,
        enable_mz_slug_macros=enable_mz_slug_macros,
    )
    out: list[str] = []
    for tok in tokens:
        if tok.kind != "TEXT":
            out.append(tok.raw)
            continue
        out.append(
            _capitalize_dialogue_opening_quotes(
                tok.raw,
                prev_visible=_prev_visible_context(out),
                allow_line_start_quote=allow_line_quote_cap,
            )
        )
    return "".join(out)


def _jp_source_allows_cap_start(
    source_text: str | None,
    *,
    bucket_key: str,
    source_tokens: Sequence[EscapeToken] | None,
) -> bool:
    if bucket_key == "BATTLE_LOG" or not source_text:
        return False
    lead_ws = len(source_text) - len(source_text.lstrip(" \t"))
    work = source_text[lead_ws:]
    start = lead_ws
    namebox_match = _LEADING_NAMEBOX_RE.match(work)
    if namebox_match is not None:
        nb_len = len(namebox_match.group(0))
        work = work[nb_len:]
        start += nb_len
    if bucket_key == "DIALOGUE":
        sp_prefix, _ = extract_inline_speaker_prefix(work)
        if not sp_prefix:
            jp_sp = _JP_INLINE_SPEAKER_PREFIX_RE.match(work)
            if jp_sp is not None and work[jp_sp.end() :].strip():
                sp_prefix = jp_sp.group(0)
        if not sp_prefix:
            jp_br = _JP_BRACKET_SPEAKER_PREFIX_RE.match(work)
            if jp_br is not None and work[jp_br.end() + 1 :].strip():
                cand = jp_br.group(0)
                if len(cand) < 3 or _JP_NARRATIVE_CLAUSE_END_RE.search(cand) is None:
                    sp_prefix = cand
        if sp_prefix:
            start += len(sp_prefix)
            work = work[len(sp_prefix) :]
    resolved = (
        _slice_tokens_range(source_tokens, start, len(source_text))
        if source_tokens is not None
        else tokenize_mv_escapes(work)
    )
    for tok in resolved:
        if tok.kind != "TEXT":
            if (
                (tok.kind == "ESCAPE_YANFLY" and _LEADING_NAMEBOX_RE.fullmatch(tok.raw))
                or _ICON_ESCAPE_PREFIX_RE.match(tok.raw)
                or tok.kind not in _PRINTING_ESCAPE_KINDS
            ):
                continue
            return False
        rem = tok.raw.lstrip(" \t\r\n「『\"'“‘(")
        if not rem:
            continue
        return not rem.startswith(_JP_NON_CAP_PREFIXES)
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


def _capitalize_leading_prose_body(text: str) -> str:
    """Capitalize first prose letter in a body, skipping leading non-printing escapes."""
    if not text:
        return text
    if "\\" not in text[:1]:
        return _capitalize_leading_prose_alpha(text)[0]
    tokens = tokenize_mv_escapes(text)
    for idx, tok in enumerate(tokens):
        if tok.kind != "TEXT":
            if tok.kind not in _PRINTING_ESCAPE_KINDS:
                continue
            return text
        updated, resolved = _capitalize_leading_prose_alpha(tok.raw)
        if resolved:
            if updated == tok.raw:
                return text
            prefix = "".join(t.raw for t in tokens[:idx])
            suffix = "".join(t.raw for t in tokens[idx + 1 :])
            return f"{prefix}{updated}{suffix}"
    return text


def _resolve_narrator_tier(style_profile: Any | None) -> str | None:
    if style_profile is not None and hasattr(style_profile, "resolve_speaker_rule"):
        narrator_rule = style_profile.resolve_speaker_rule("NARRATOR")
    elif style_profile is not None and hasattr(style_profile, "pronoun_matrix"):
        narrator_rule = style_profile.pronoun_matrix.get("NARRATOR")
    else:
        narrator_rule = None
    return getattr(narrator_rule, "casualness_tier", None) if narrator_rule is not None else None


def _cleanup_narrator_nggak_with_quotes(span: str, in_quote: bool) -> tuple[str, bool]:
    parts = _QUOTE_BOUNDARY_RE.split(span)
    if len(parts) == 1:
        if in_quote:
            return span, True
        return (
            _NARRATOR_NGGAK_RE.sub(lambda m: _preserve_replacement_case(m.group(0), "tidak"), span),
            False,
        )
    out: list[str] = []
    cur_in_quote = in_quote
    for part in parts:
        if part in ('"', "“", "”", "'", "‘", "’"):
            cur_in_quote = not cur_in_quote
            out.append(part)
        elif not part:
            continue
        elif cur_in_quote:
            out.append(part)
        else:
            out.append(
                _NARRATOR_NGGAK_RE.sub(
                    lambda m: _preserve_replacement_case(m.group(0), "tidak"),
                    part,
                )
            )
    return "".join(out), cur_in_quote


def _has_even_double_quotes(items: Sequence[tuple[bool, EscapeToken | str]]) -> bool:
    total_quotes = sum(
        payload.raw.translate(_DOUBLE_QUOTE_TRANS).count('"')
        for is_term, payload in items
        if not is_term and isinstance(payload, EscapeToken) and payload.kind == "TEXT"
    )
    return total_quotes % 2 == 0


def _should_fix_medal_medan(source_text: str | None) -> bool:
    if not source_text:
        return False
    return (
        _MEDAL_SOURCE_RE.search(source_text) is not None
        and _MEDAL_TERRAIN_EXEMPT_RE.search(source_text) is None
    )


def _fix_medal_medan_span(span: str) -> str:
    if "medan" not in span.lower():
        return span
    return _MEDAN_TARGET_RE.sub(lambda m: _preserve_replacement_case(m.group(0), "medali"), span)


def _active_party_context_rules(
    source_text: str | None,
) -> tuple[tuple[re.Pattern[str], str], ...]:
    if not source_text:
        return ()
    return tuple(
        (target_re, replacement)
        for src_re, target_re, replacement in _PARTY_CONTEXT_RULES
        if src_re.search(source_text) is not None
    )


def _fix_party_context_span(
    span: str,
    active_rules: Sequence[tuple[re.Pattern[str], str]],
) -> str:
    out = span
    for target_re, replacement in active_rules:
        out = target_re.sub(
            lambda m, rep=replacement: _preserve_replacement_case(m.group(0), rep),
            out,
        )
    return out


def _extract_spaced_stat_pairs(
    source_text: str | None,
    *,
    source_tokens: Sequence[EscapeToken] | None = None,
) -> frozenset[tuple[str, str]]:
    if not source_text:
        return frozenset()
    resolved = source_tokens if source_tokens is not None else tokenize_mv_escapes(source_text)
    pairs: set[tuple[str, str]] = set()
    for tok in resolved:
        if tok.kind != "TEXT":
            continue
        matches = list(_ACRONYM_RE.finditer(tok.raw))
        for idx in range(len(matches) - 1):
            cur_m, nxt_m = matches[idx], matches[idx + 1]
            gap = tok.raw[cur_m.end() : nxt_m.start()]
            if gap and gap.isspace():
                pairs.add((cur_m.group(0), nxt_m.group(0)))
    return frozenset(pairs)


def _segment_glued_stat_run(
    run: str,
    spaced_pairs: frozenset[tuple[str, str]],
) -> list[str] | None:
    n = len(run)

    def _dfs(pos: int, prev: str | None) -> list[str] | None:
        if pos == n:
            return []
        for acr in _ACRONYM_TOKENS_SORTED:
            if not run.startswith(acr, pos):
                continue
            if prev is not None and (prev, acr) not in spaced_pairs:
                continue
            rest = _dfs(pos + len(acr), acr)
            if rest is not None:
                return [acr, *rest]
        return None

    parts = _dfs(0, None)
    if parts is None or len(parts) < 2:
        return None
    return parts


def _split_glued_stat_acronyms_span(
    span: str,
    spaced_pairs: frozenset[tuple[str, str]],
) -> str:
    if not spaced_pairs or not span:
        return span

    def _repl(match: re.Match[str]) -> str:
        run = match.group(1)
        parts = _segment_glued_stat_run(run, spaced_pairs)
        return " ".join(parts) if parts is not None else run

    return _GLUED_STAT_RUN_RE.sub(_repl, span)


def _extract_hybrid_fantasy_candidates(
    source_text: str | None,
    *,
    source_tokens: Sequence[EscapeToken] | None = None,
) -> tuple[tuple[str, str, str], ...]:
    """Return `(suffix_lower, src_prefix_lower, original_word)` ordered longest-suffix first."""
    if not source_text:
        return ()
    resolved = source_tokens if source_tokens is not None else tokenize_mv_escapes(source_text)
    words: list[str] = []
    seen_words: set[str] = set()
    for tok in resolved:
        if tok.kind != "TEXT":
            continue
        for match in _CAP_FANTASY_CANDIDATE_RE.finditer(tok.raw):
            word = match.group(1)
            lower = word.lower()
            if (
                lower in seen_words
                or lower in COMMON_ENGLISH_TERMS
                or lower in _NON_FANTASY_ENGLISH_WORDS
            ):
                continue
            seen_words.add(lower)
            words.append(word)

    entries: list[tuple[str, str, str]] = []
    for word in words:
        lower = word.lower()
        for prefix_len in range(2, len(lower) - 3):
            suf = lower[prefix_len:]
            if len(suf) < 4 or suf in _NON_HYBRID_SUFFIXES or suf.endswith(_NON_HYBRID_ENDINGS):
                continue
            entries.append((suf, lower[:prefix_len], word))
    entries.sort(key=lambda item: (-len(item[0]), -len(item[2]), item[2]))
    return tuple(entries)


def _recover_hybrid_fantasy_span(
    span: str,
    candidates: Sequence[tuple[str, str, str]],
    *,
    source_words_lower: frozenset[str] = frozenset(),
) -> str:
    if not candidates or not span:
        return span

    def _repl(match: re.Match[str]) -> str:
        tok = match.group(1)
        if (
            tok in _COMMON_ID_WORD_GUARDS
            or tok in COMMON_ENGLISH_TERMS
            or tok in _NON_FANTASY_ENGLISH_WORDS
            or tok in source_words_lower
            or tok.endswith(_NON_HYBRID_ENDINGS)
        ):
            return tok
        for bad_suf in _NON_HYBRID_SUFFIXES:
            if tok.endswith(bad_suf):
                return tok
        for suf, src_prefix, orig_word in candidates:
            if not tok.endswith(suf):
                continue
            if tok == orig_word.lower() or tok.endswith(orig_word.lower()):
                return tok
            target_prefix = tok[: -len(suf)]
            if len(suf) < 5 and target_prefix in (
                "ber",
                "ter",
                "mem",
                "men",
                "meng",
                "pen",
                "peng",
                "per",
            ):
                continue
            if (
                len(target_prefix) >= 2
                and len(src_prefix) >= 3
                and target_prefix != src_prefix
                and any(v in target_prefix for v in "aiueo")
            ):
                return orig_word
        return tok

    return _LOWER_ALPHA_WORD_RE.sub(_repl, span)


def recover_hybrid_fantasy_words(
    text: str,
    source_text: str | None,
    *,
    protected_terms: Sequence[str] = (),
) -> str:
    """Restore hybrid ID+EN fantasy compounds (e.g. `bintangwell` -> `Starwell`) on TEXT spans."""
    candidates = _extract_hybrid_fantasy_candidates(source_text)
    if not text or not candidates:
        return text
    src_words_lower = frozenset(re.findall(r"[a-z]+", (source_text or "").lower()))
    items = split_text_with_terms(
        tokenize_mv_escapes(text),
        _sorted_non_stat_terms(protected_terms),
    )
    out: list[str] = []
    for is_term, payload in items:
        if is_term:
            assert isinstance(payload, str)
            out.append(payload)
        else:
            assert isinstance(payload, EscapeToken)
            out.append(
                _recover_hybrid_fantasy_span(
                    payload.raw,
                    candidates,
                    source_words_lower=src_words_lower,
                )
                if payload.kind == "TEXT"
                else payload.raw
            )
    return "".join(out)


_CLITIC_EXEMPT_ACRONYMS: frozenset[str] = STAT_ACRONYMS | _NON_HP_CLITIC_ACRONYMS


@lru_cache(maxsize=512)
def _sorted_non_stat_terms_cached(terms: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(
        sorted(
            {
                t.strip()
                for t in terms
                if t.strip() and t.strip().upper() not in _CLITIC_EXEMPT_ACRONYMS
            },
            key=lambda t: (-len(t), t),
        )
    )


def _sorted_non_stat_terms(protected_terms: Sequence[str]) -> tuple[str, ...]:
    if not protected_terms:
        return ()
    return _sorted_non_stat_terms_cached(
        protected_terms if isinstance(protected_terms, tuple) else tuple(protected_terms)
    )


def cleanup_narrator_slang_in_text(
    text: str,
    *,
    bucket: UnitBucket,
    speaker: str,
    style_profile: Any | None = None,
    protected_terms: Sequence[str] = (),
    enabled: bool = True,
) -> str:
    """Deterministically normalize narrator nggak/gak -> tidak outside double quotes."""
    if not enabled or not text:
        return text
    if speaker.strip().lower() != "narrator":
        return text
    if bucket.strip().upper() not in _NARRATOR_CLEANUP_BUCKETS:
        return text
    if _resolve_narrator_tier(style_profile) == "tier_3_sangat_gaul":
        return text
    items = split_text_with_terms(
        tokenize_mv_escapes(text), _sorted_non_stat_terms(protected_terms)
    )
    if not _has_even_double_quotes(items):
        return text
    in_quote = False
    out: list[str] = []
    for is_term, payload in items:
        if is_term:
            assert isinstance(payload, str)
            out.append(payload)
        else:
            assert isinstance(payload, EscapeToken)
            if payload.kind == "TEXT":
                cleaned, in_quote = _cleanup_narrator_nggak_with_quotes(payload.raw, in_quote)
                out.append(cleaned)
            else:
                out.append(payload.raw)
    return "".join(out)


def fix_medal_medan_in_text(
    text: str,
    *,
    source_text: str | None,
    protected_terms: Sequence[str] = (),
) -> str:
    """Fix Medal->Medan MT confusion on TEXT spans unless source mentions terrain/field."""
    if not text or not _should_fix_medal_medan(source_text):
        return text
    items = split_text_with_terms(
        tokenize_mv_escapes(text), _sorted_non_stat_terms(protected_terms)
    )
    out: list[str] = []
    for is_term, payload in items:
        if is_term:
            assert isinstance(payload, str)
            out.append(payload)
        else:
            assert isinstance(payload, EscapeToken)
            out.append(
                _fix_medal_medan_span(payload.raw) if payload.kind == "TEXT" else payload.raw
            )
    return "".join(out)


@dataclass(frozen=True, slots=True)
class _CachedPostEditBaseRules:
    base_rules_hash: str
    forbidden_words_hash: str
    rules_hash: str
    forbidden_replacements: tuple[_CompiledRule, ...]
    leetspeak_stems: tuple[_LeetspeakStemRule, ...]
    decade_fix_enabled: bool
    default_register: RegisterKind
    formal_speakers: frozenset[str]
    formal_face_names: frozenset[str]
    capitalize_after_color: bool
    cleanup_narrator_slang: bool
    deity_nya_whitelist: frozenset[str]
    ambiguous_deity_nya_stems: frozenset[str]
    possessive_clitics: _PossessiveClitics | None
    register_rules: Mapping[str, tuple[_CompiledRule, ...]]
    global_calques: tuple[_CompiledRule, ...]
    bucket_calques: Mapping[str, tuple[_CompiledRule, ...]]
    interjections: tuple[_CompiledRule, ...]


@lru_cache(maxsize=16)
def _load_postedit_base_rules(
    resolved_path: str,
    mtime_ns: int,
    size: int,
    fw_resolved_path: str,
    fw_mtime_ns: int,
    fw_size: int,
    cleanup_narrator_slang: bool | None,
) -> _CachedPostEditBaseRules:
    del mtime_ns, size, fw_mtime_ns, fw_size
    path = Path(resolved_path)
    raw_bytes = path.read_bytes()
    base_rules_hash = hashlib.sha256(
        raw_bytes.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    ).hexdigest()
    raw = yaml.safe_load(raw_bytes.decode("utf-8"))
    if not isinstance(raw, dict):
        raise TypeError(f"Expected mapping in post-edit rules: {path}")

    fw_path = Path(fw_resolved_path)
    fw_bytes = fw_path.read_bytes()
    forbidden_words_hash = hashlib.sha256(
        fw_bytes.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    ).hexdigest()
    fw_raw = yaml.safe_load(fw_bytes.decode("utf-8")) or {}
    if not isinstance(fw_raw, dict):
        raise TypeError(f"Expected mapping in forbidden words rules: {fw_path}")

    rules_hash = hashlib.sha256(f"{base_rules_hash}:{forbidden_words_hash}".encode()).hexdigest()
    forbidden_replacements = tuple(
        _compile_rule(item) for item in fw_raw.get("replacements", []) or []
    )
    leetspeak_stems = tuple(
        _compile_leetspeak_stem(item) for item in fw_raw.get("mt_leetspeak_stems", []) or []
    )
    decade_fix_enabled = bool(fw_raw.get("decade_fix", False))

    default_register: RegisterKind = raw.get("default_register", "santai")
    formal_speakers = frozenset(str(s).strip().lower() for s in raw.get("formal_speakers", []))
    formal_face_names = frozenset(str(f).strip().lower() for f in raw.get("formal_face_names", []))
    capitalize_after_color = bool(raw.get("capitalize_after_color_at_sentence_start", True))
    resolved_cleanup = (
        bool(raw.get("cleanup_narrator_slang", True))
        if cleanup_narrator_slang is None
        else cleanup_narrator_slang
    )
    raw_deity = raw.get("deity_nya_whitelist")
    raw_ambiguous = raw.get("ambiguous_deity_nya_stems")
    if raw_deity is not None:
        deity_nya_whitelist = frozenset(str(w).strip().lower() for w in raw_deity if str(w).strip())
        ambiguous_deity_nya_stems = (
            frozenset(str(w).strip().lower() for w in raw_ambiguous if str(w).strip())
            if raw_ambiguous is not None
            else frozenset()
        )
    else:
        deity_nya_whitelist = DEFAULT_DEITY_NYA_WHITELIST
        ambiguous_deity_nya_stems = (
            frozenset(str(w).strip().lower() for w in raw_ambiguous if str(w).strip())
            if raw_ambiguous is not None
            else DEFAULT_AMBIGUOUS_DEITY_NYA_STEMS
        )

    possessive_clitics = _compile_possessive_clitics(raw.get("possessive_clitics"))
    casual_dialogue = tuple(
        _compile_rule(item) for item in raw.get("casual_dialogue_rules", []) or []
    )
    raw_registers = raw.get("registers", {})
    register_rules: dict[str, tuple[_CompiledRule, ...]] = {}
    for reg_name in ("santai", "netral", "formal", *raw_registers.keys()):
        if reg_name in register_rules:
            continue
        reg_items = tuple(_compile_rule(item) for item in raw_registers.get(reg_name) or [])
        if reg_name in ("santai", "netral"):
            register_rules[reg_name] = casual_dialogue + reg_items
        else:
            register_rules[reg_name] = reg_items
    calques = raw.get("calques", {})
    global_calques = tuple(_compile_rule(item) for item in calques.get("global", []))
    bucket_calques = {
        bucket_name: tuple(_compile_rule(item) for item in items or [])
        for bucket_name, items in calques.get("by_bucket", {}).items()
    }
    interjections = tuple(
        _compile_rule(item) for item in raw.get("interjections_and_honorifics", [])
    )
    return _CachedPostEditBaseRules(
        base_rules_hash=base_rules_hash,
        forbidden_words_hash=forbidden_words_hash,
        rules_hash=rules_hash,
        forbidden_replacements=forbidden_replacements,
        leetspeak_stems=leetspeak_stems,
        decade_fix_enabled=decade_fix_enabled,
        default_register=default_register,
        formal_speakers=formal_speakers,
        formal_face_names=formal_face_names,
        capitalize_after_color=capitalize_after_color,
        cleanup_narrator_slang=resolved_cleanup,
        deity_nya_whitelist=deity_nya_whitelist,
        ambiguous_deity_nya_stems=ambiguous_deity_nya_stems,
        possessive_clitics=possessive_clitics,
        register_rules=MappingProxyType(register_rules),
        global_calques=global_calques,
        bucket_calques=MappingProxyType(bucket_calques),
        interjections=interjections,
    )


def _load_default_formal_meta() -> tuple[frozenset[str], frozenset[str]]:
    global _DEFAULT_FORMAL_SPEAKERS, _DEFAULT_FORMAL_FACE_NAMES
    if _DEFAULT_FORMAL_SPEAKERS is None or _DEFAULT_FORMAL_FACE_NAMES is None:
        path = DEFAULT_POSTEDIT_RULES_PATH.resolve()
        path_stat = path.stat()
        fw_path = DEFAULT_FORBIDDEN_WORDS_PATH.resolve()
        fw_stat = fw_path.stat()
        base = _load_postedit_base_rules(
            str(path),
            path_stat.st_mtime_ns,
            path_stat.st_size,
            str(fw_path),
            fw_stat.st_mtime_ns,
            fw_stat.st_size,
            None,
        )
        _DEFAULT_FORMAL_SPEAKERS = base.formal_speakers
        _DEFAULT_FORMAL_FACE_NAMES = base.formal_face_names
    return _DEFAULT_FORMAL_SPEAKERS, _DEFAULT_FORMAL_FACE_NAMES


def resolve_effective_register(
    *,
    speaker: str = "",
    speaker_style: str | None = None,
    bucket: UnitBucket | str = "DIALOGUE",
    style_profile: Any | None = None,
    default_register: RegisterKind | None = None,
    formal_speakers: frozenset[str] | None = None,
    formal_face_names: frozenset[str] | None = None,
) -> RegisterKind | None:
    """Central 8-tier Indonesian register resolver shared by PostEditor, QA, and AITranslator."""
    cand_style = (speaker_style or "").strip().lower()
    if cand_style in ("santai", "netral", "formal"):
        return cand_style  # type: ignore[return-value]

    eff_default_reg: RegisterKind | None
    if default_register is not None:
        eff_default_reg = (
            "netral"
            if default_register == "santai"
            and style_profile is not None
            and getattr(style_profile, "default_casualness_tier", None) == "tier_1_sopan_santai"
            else default_register
        )
    elif style_profile is not None:
        prof_tier = getattr(style_profile, "default_casualness_tier", None)
        if prof_tier == "tier_1_sopan_santai":
            eff_default_reg = "netral"
        elif prof_tier in ("tier_2_santai_natural", "tier_3_sangat_gaul"):
            eff_default_reg = "santai"
        else:
            eff_default_reg = None
    else:
        eff_default_reg = None

    bucket_key = (bucket or "DIALOGUE").strip().upper()
    sp_clean = (speaker or "").strip()
    speaker_lower = sp_clean.lower()

    if speaker_lower == "narrator":
        narrator_tier = _resolve_narrator_tier(style_profile)
        if bucket_key in ("SCROLL", "UI_MENU", "BATTLE_LOG"):
            if narrator_tier == "tier_3_sangat_gaul":
                return eff_default_reg if eff_default_reg is not None else "santai"
            return "netral"
        if narrator_tier == "tier_1_sopan_santai":
            return "netral"
        return eff_default_reg

    if sp_clean:
        if style_profile is not None and hasattr(style_profile, "resolve_speaker_rule"):
            sp_rule = style_profile.resolve_speaker_rule(sp_clean)
            if sp_rule is not None:
                if getattr(sp_rule, "voice_archetype", None) in ("noble_formal", "elder_archaic"):
                    return "formal"
                if getattr(sp_rule, "casualness_tier", None) == "tier_1_sopan_santai":
                    return "netral"

        if style_profile is not None and getattr(style_profile, "formal_speakers", ()):
            profile_formal_raw = style_profile.formal_speakers
            profile_formal = {s.strip().lower() for s in profile_formal_raw if s.strip()}
            if speaker_lower in profile_formal or sp_clean in profile_formal_raw:
                return "formal"

        if sp_clean in _JP_FORMAL_SPEAKERS or sp_clean.endswith(_JP_FORMAL_SUFFIXES):
            return "formal"

        if formal_speakers is None or formal_face_names is None:
            def_formal, def_faces = _load_default_formal_meta()
            eff_formal = def_formal if formal_speakers is None else formal_speakers
            eff_faces = def_faces if formal_face_names is None else formal_face_names
        else:
            eff_formal = formal_speakers
            eff_faces = formal_face_names

        if speaker_lower.startswith("face:"):
            raw_face = speaker_lower[5:]
            base_face = raw_face.rsplit("_", 1)[0]
            if raw_face in eff_faces or base_face in eff_faces:
                return "formal"

        if speaker_lower in eff_formal:
            return "formal"
        speaker_words = set(re.findall(r"[a-z]+", speaker_lower))
        if _GENERAL_STORE_SPEAKER_RE.search(speaker_lower) is not None:
            speaker_words.discard("general")
        if speaker_words & eff_formal:
            return "formal"

    return eff_default_reg


class PostEditor:
    """Applies register pronouns, RPG calque fixes, and punctuation polish safely."""

    def __init__(
        self,
        rules_path: Path | None = None,
        *,
        forbidden_words_path: Path | None = None,
        default_register: RegisterKind | None = None,
        extra_replacements: Sequence[Mapping[str, Any]] = (),
        cleanup_narrator_slang: bool | None = None,
        source_lang: str = "en",
    ) -> None:
        self.source_lang = source_lang
        path = (rules_path or DEFAULT_POSTEDIT_RULES_PATH).resolve()
        path_stat = path.stat()
        fw_path = (forbidden_words_path or DEFAULT_FORBIDDEN_WORDS_PATH).resolve()
        fw_stat = fw_path.stat()
        base = _load_postedit_base_rules(
            str(path),
            path_stat.st_mtime_ns,
            path_stat.st_size,
            str(fw_path),
            fw_stat.st_mtime_ns,
            fw_stat.st_size,
            cleanup_narrator_slang,
        )
        self.forbidden_words_hash: str = base.forbidden_words_hash
        extra_repl_list = list(extra_replacements)
        if extra_repl_list:
            extra_hash = hashlib.sha256(
                yaml.safe_dump(extra_repl_list, sort_keys=True, allow_unicode=True).encode("utf-8")
            ).hexdigest()
            self.rules_hash = hashlib.sha256(
                f"{base.base_rules_hash}:{base.forbidden_words_hash}:{extra_hash}".encode()
            ).hexdigest()
            self._forbidden_replacements: tuple[_CompiledRule, ...] = (
                base.forbidden_replacements
                + (tuple(_compile_rule(item) for item in extra_repl_list))
            )
        else:
            self.rules_hash = base.rules_hash
            self._forbidden_replacements = base.forbidden_replacements

        self._leetspeak_stems: tuple[_LeetspeakStemRule, ...] = base.leetspeak_stems
        self._decade_fix_enabled: bool = base.decade_fix_enabled
        self.default_register: RegisterKind = default_register or base.default_register
        self.formal_speakers: frozenset[str] = base.formal_speakers
        self.formal_face_names: frozenset[str] = base.formal_face_names
        self.capitalize_after_color: bool = base.capitalize_after_color
        self.cleanup_narrator_slang: bool = base.cleanup_narrator_slang
        self.deity_nya_whitelist: frozenset[str] = base.deity_nya_whitelist
        self.ambiguous_deity_nya_stems: frozenset[str] = base.ambiguous_deity_nya_stems
        self._possessive_clitics = base.possessive_clitics
        self._register_rules: Mapping[str, tuple[_CompiledRule, ...]] = base.register_rules
        self._global_calques: tuple[_CompiledRule, ...] = base.global_calques
        self._bucket_calques: Mapping[str, tuple[_CompiledRule, ...]] = base.bucket_calques
        self._interjections: tuple[_CompiledRule, ...] = base.interjections

    def resolve_register(
        self,
        speaker: str,
        speaker_style: str | None = None,
        *,
        bucket: UnitBucket = "DIALOGUE",
        style_profile: Any | None = None,
    ) -> RegisterKind:
        """Choose Indonesian register from explicit style or formal speaker titles."""
        resolved = resolve_effective_register(
            speaker=speaker,
            speaker_style=speaker_style,
            bucket=bucket,
            style_profile=style_profile,
            default_register=self.default_register,
            formal_speakers=self.formal_speakers,
            formal_face_names=self.formal_face_names,
        )
        return resolved if resolved is not None else self.default_register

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
        source_lang: str | None = None,
        custom_tags: Sequence[str] = (),
        enable_mz_slug_macros: bool = True,
    ) -> str:
        """Post-edit unprotected text spans without altering MV escape codes or DB terms."""
        if not text:
            return text

        eff_source_lang = self.source_lang if source_lang is None else source_lang
        if eff_source_lang == "auto":
            eff_source_lang, _ = detect_project_source_lang(
                (source_text,) if source_text is not None else (text,)
            )
        is_en_source = eff_source_lang == "en"
        src_tokens = (
            tokenize_mv_escapes(
                source_text,
                custom_tags=custom_tags,
                enable_mz_slug_macros=enable_mz_slug_macros,
            )
            if source_text is not None
            else None
        )
        source_all_caps = (
            _is_source_all_caps(source_text, source_tokens=src_tokens) if is_en_source else None
        )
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
            is_en_source
            and bucket_key in _SOURCE_TAG_KANAN_BUCKETS
            and source_text is not None
            and bool(_SRC_TAG_RIGHT_RE.search(source_text))
            and not bool(_SRC_LEFT_RIGHT_RE.search(source_text))
        )

        sorted_terms = _sorted_non_stat_terms(protected_terms)
        allowlist_terms: list[str] = ["ngechat", "vibesnya", "lho"]
        if style_profile is not None:
            for aw in getattr(style_profile, "slang_allowlist", ()) or ():
                if isinstance(aw, str) and aw.strip():
                    allowlist_terms.append(aw.strip())
        if allowlist_terms:
            sorted_terms = _sorted_non_stat_terms((*sorted_terms, *allowlist_terms))
        out: list[str] = []
        work_text = strip_unexpected_zero_width_chars(text, source_text)
        if source_text is not None:
            work_text = strip_unrequested_markdown_emphasis(work_text, source_text)
        if eff_source_lang == "ja":
            work_text = _normalize_jp_text_preserving_margins(work_text, sorted_terms)
            work_text = collapse_duplicate_furigana_parens(work_text, source_text)
        work_text = strip_unexpected_non_latin_chars(
            work_text,
            source_text,
            source_lang=eff_source_lang,
        )
        nb_match = _LEADING_NAMEBOX_RE.match(work_text)
        if nb_match is not None:
            out.append(nb_match.group(0))
            work_text = work_text[len(nb_match.group(0)) :]
        if bucket_key == "DIALOGUE":
            sp_prefix, _ = extract_inline_speaker_prefix(work_text)
            if sp_prefix:
                out.append(re.sub(r"[ \t]{2,}", " ", sp_prefix))
                work_text = work_text[len(sp_prefix) :].lstrip(" \t")

        tokens = tokenize_mv_escapes(
            work_text,
            custom_tags=custom_tags,
            enable_mz_slug_macros=enable_mz_slug_macros,
        )
        has_deity_context = bool(work_text) and (
            _DEITY_CONTEXT_RE.search(" ".join(tok.raw for tok in tokens if tok.kind == "TEXT"))
            is not None
        )
        items = split_text_with_terms(tokens, sorted_terms)

        speaker_lower = speaker.strip().lower()
        narrator_tier = (
            _resolve_narrator_tier(style_profile) if speaker_lower == "narrator" else None
        )
        narrator_cleanup_active = (
            self.cleanup_narrator_slang
            and speaker_lower == "narrator"
            and bucket_key in _NARRATOR_CLEANUP_BUCKETS
            and narrator_tier != "tier_3_sangat_gaul"
        )
        if narrator_cleanup_active and not _has_even_double_quotes(items):
            narrator_cleanup_active = False
        in_quote = False
        fix_medal_medan = is_en_source and _should_fix_medal_medan(source_text)
        active_party_rules = _active_party_context_rules(source_text) if is_en_source else ()
        spaced_stat_pairs = (
            _extract_spaced_stat_pairs(source_text, source_tokens=src_tokens)
            if is_en_source
            else frozenset()
        )
        hybrid_fantasy_candidates = (
            _extract_hybrid_fantasy_candidates(source_text, source_tokens=src_tokens)
            if is_en_source
            else ()
        )
        src_words_lower = (
            frozenset(re.findall(r"[a-z]+", (source_text or "").lower()))
            if hybrid_fantasy_candidates
            else frozenset()
        )

        at_sentence_start = True
        cap_next_text = False
        cap_unit_start = (
            _source_body_starts_upper(source_text, bucket=bucket, source_tokens=src_tokens)
            if is_en_source
            else (
                _jp_source_allows_cap_start(
                    source_text,
                    bucket_key=bucket_key,
                    source_tokens=src_tokens,
                )
                if eff_source_lang == "ja"
                else False
            )
        )
        lower_mv_battle_start = (
            is_en_source
            and bucket_key == "BATTLE_LOG"
            and source_text is not None
            and bool(_MV_BATTLE_LEADING_LOWER_RE.match(source_text))
        )
        collapse_trailing_ellipsis = _source_ends_with_three_dots(
            source_text,
            source_lang=eff_source_lang,
            source_tokens=src_tokens,
        )
        prev_plain_tail = ""
        for is_term, payload in items:
            if is_term:
                assert isinstance(payload, str)
                out.append(payload)
                prev_plain_tail = _append_collapsed_tail(prev_plain_tail, payload)
                at_sentence_start = False
                cap_next_text = False
                cap_unit_start = False
                lower_mv_battle_start = False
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
                    and out[-1].endswith((",", ";"))
                ):
                    out.append(" ")
                out.append(payload.raw)
                if payload.kind == "ESCAPE_YANFLY" and _LEADING_NAMEBOX_RE.fullmatch(payload.raw):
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
                    prev_plain_tail = ""
                    at_sentence_start = False
                    cap_next_text = False
                    cap_unit_start = False
                    lower_mv_battle_start = False
                continue

            span = (
                _ELLIPSIS_BEFORE_WORD_RE.sub(r"\1 ", payload.raw)
                if ("..." in payload.raw or "…" in payload.raw)
                else payload.raw
            )
            if is_en_source and self._leetspeak_stems:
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
                preceding_text=prev_plain_tail,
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
                preceding_text=prev_plain_tail,
            )
            span = _apply_compiled_rules(
                span,
                bucket_rules,
                bucket=bucket,
                span_starts_sentence=at_sentence_start,
                source_all_caps=source_all_caps,
                preceding_text=prev_plain_tail,
            )
            span = _apply_compiled_rules(
                span,
                self._interjections,
                bucket=bucket,
                span_starts_sentence=at_sentence_start,
                preceding_text=prev_plain_tail,
            )
            span = _apply_compiled_rules(
                span,
                self._forbidden_replacements,
                bucket=bucket,
                register=forbidden_register,
                span_starts_sentence=at_sentence_start,
                preceding_text=prev_plain_tail,
            )
            if (
                self._possessive_clitics is not None
                and register in self._possessive_clitics.registers
                and bucket_key in self._possessive_clitics.buckets
            ):
                span = _apply_possessive_clitics(span, self._possessive_clitics, register=register)
                span = _normalize_hp_possessives(span, register=register)
            span = _fix_duplicate_clitics(span)
            span = _fix_double_nya(span)
            span = _normalize_hp_clitic_spacing(span)
            span = _normalize_non_hp_clitic_spacing(span)
            span = _normalize_di_hp_hyphen(span)
            span = _fix_duplicate_negations(span)
            if narrator_cleanup_active:
                span, in_quote = _cleanup_narrator_nggak_with_quotes(span, in_quote)
            if fix_medal_medan:
                span = _fix_medal_medan_span(span)
            if active_party_rules:
                span = _fix_party_context_span(span, active_party_rules)
            if spaced_stat_pairs:
                span = _split_glued_stat_acronyms_span(span, spaced_stat_pairs)
            if hybrid_fantasy_candidates:
                span = _recover_hybrid_fantasy_span(
                    span,
                    hybrid_fantasy_candidates,
                    source_words_lower=src_words_lower,
                )
            span = normalize_clitic_chains_in_span(
                span,
                deity_nya_whitelist=self.deity_nya_whitelist,
                ambiguous_deity_nya_stems=self.ambiguous_deity_nya_stems,
                has_deity_context=has_deity_context,
            )
            if self._decade_fix_enabled and "-an" in span.lower():

                def _replace_decade(match: re.Match[str], src: str = span) -> str:
                    prefix_word = match.group(1)
                    digits = match.group(2)
                    if prefix_word is None:
                        before = src[max(0, match.start() - 32) : match.start()]
                        after = src[match.end() : match.end() + 16]
                        if _DECADE_PREFIX_EXEMPT_RE.search(
                            before
                        ) or _DECADE_SUFFIX_EXEMPT_RE.match(after):
                            return match.group(0)
                        return f"tahun {digits}an"
                    return f"{prefix_word} {digits}an"

                span = _DECADE_FIX_RE.sub(_replace_decade, span)
            span = _cleanup_punctuation(
                span,
                preserve_leading_indent=(not out),
                collapse_trailing_ellipsis=collapse_trailing_ellipsis,
            )
            span = _add_space_before_open_paren_preserving_urls(span)
            if bucket_key in ("DIALOGUE", "CHOICE", "SCROLL"):
                if eff_source_lang == "ja":
                    span = _add_space_before_dialogue_quote_segment(
                        span,
                        prev_visible=_prev_visible_context(out),
                    )
                allow_line_quote_cap = (
                    _jp_source_allows_cap_start(
                        source_text,
                        bucket_key=bucket_key,
                        source_tokens=src_tokens,
                    )
                    if eff_source_lang == "ja" and source_text is not None
                    else (True if eff_source_lang == "ja" else cap_unit_start)
                )
                span = _capitalize_dialogue_opening_quotes(
                    span,
                    prev_visible=_prev_visible_context(out),
                    allow_line_start_quote=allow_line_quote_cap,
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
                    if prefix:
                        if prefix.endswith(('"', "'")):
                            return match.group(0)
                    else:
                        idx = len(out) - 1
                        while idx >= 0 and _is_zero_width_prefix_code(out[idx]):
                            idx -= 1
                        if idx >= 0 and out[idx].translate(_CURVED_QUOTE_TRANS).endswith(
                            ('"', "'")
                        ):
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
            if lower_mv_battle_start and span.strip():
                span = _lowercase_leading_battle_word(span)
                lower_mv_battle_start = False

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
                stripped_span = span.lstrip(" ")
                if (
                    out[-1].lower() in ("\\fi", "\\fb")
                    and stripped_span
                    and stripped_span[0].isascii()
                    and stripped_span[0].isalpha()
                ):
                    # Shift space right so MV/MZ obtainEscapeCode does not swallow \fi/\fb + word.
                    line_prefix = "".join(out[:-1]).rsplit("\n", 1)[-1]
                    if out[-2].endswith(" ") and line_prefix.strip(" \t"):
                        out[-2] = out[-2][:-1]
                else:
                    span = stripped_span
            out.append(span)
            prev_plain_tail = _append_collapsed_tail(prev_plain_tail, span)

        edited = "".join(out)
        edited_tokens: tuple[EscapeToken, ...] | None = None
        if source_text is not None and (
            any(ch in source_text for ch in ("!", "?", "！", "？"))
            and (".." in source_text or "…" in source_text)
            or any(ch in source_text for ch in ("-", "\u2014", "\u2015"))
            and ("..." in edited or "…" in edited)
            or any(ch in edited for ch in (",", "\u2014", "\u2015", "\u2013"))
            and ("..." in edited or "…" in edited)
        ):
            edited_tokens = tokenize_mv_escapes(
                edited,
                custom_tags=custom_tags,
                enable_mz_slug_macros=enable_mz_slug_macros,
            )
        next_edited = strip_trailing_ellipsis_punct_garbage(
            edited,
            source_text,
            source_tokens=src_tokens,
            text_tokens=edited_tokens,
        )
        if next_edited != edited:
            edited = next_edited
            edited_tokens = None
        next_edited = restore_trailing_cutoff_dash(
            edited,
            source_text,
            source_tokens=src_tokens,
            text_tokens=edited_tokens,
        )
        if next_edited != edited:
            edited = next_edited
            edited_tokens = None
        next_edited = strip_comma_before_ellipsis(
            edited,
            source_text,
            protected_terms=protected_terms,
            source_tokens=src_tokens,
            sorted_terms=sorted_terms,
            text_tokens=edited_tokens,
        )
        if next_edited != edited:
            edited = next_edited
            edited_tokens = None
        return strip_dash_before_ellipsis(
            edited,
            source_text,
            protected_terms=protected_terms,
            source_tokens=src_tokens,
            sorted_terms=sorted_terms,
            text_tokens=edited_tokens,
        )


def derive_free_register(
    explicit_register: RegisterKind | None,
    style_profile: GameStyleProfile | None,
) -> RegisterKind:
    """Derive effective Free/Hybrid Free register from explicit override or profile tier."""
    if explicit_register is not None:
        return explicit_register
    if style_profile is not None and style_profile.default_casualness_tier == "tier_1_sopan_santai":
        return "netral"
    return "santai"


def build_free_style_guide_hash(
    free_register: RegisterKind,
    style_profile: GameStyleProfile | None,
) -> str:
    """Return cache-compatible style_guide_hash preserving zero invalidation on defaults."""
    narrator_rule = (
        style_profile.resolve_speaker_rule("NARRATOR") if style_profile is not None else None
    )
    narrator_tier = narrator_rule.casualness_tier if narrator_rule is not None else ""
    parts = [f"register={free_register}"]
    if narrator_tier in ("tier_1_sopan_santai", "tier_3_sangat_gaul"):
        parts.append(f"narrator={narrator_tier}")
    if style_profile is not None:
        if (
            free_register == "santai"
            and style_profile.default_casualness_tier == "tier_1_sopan_santai"
        ):
            parts.append(f"default_tier={style_profile.default_casualness_tier}")
        pm_entries = sorted(
            (
                f"{spk.strip()}={rule.self_pronoun}/{rule.other_pronoun}/"
                f"{rule.casualness_tier}/{rule.voice_archetype}"
            )
            for spk, rule in style_profile.pronoun_matrix.items()
            if spk.strip() and spk.strip().upper() != "NARRATOR"
        )
        if pm_entries:
            parts.append("pm=" + ";".join(pm_entries))
        formal = sorted({s.strip() for s in style_profile.formal_speakers if s.strip()})
        if formal:
            parts.append("formal=" + ",".join(formal))
        if style_profile.sfx_mode != "localize":
            parts.append(f"sfx={style_profile.sfx_mode}")
        slang = sorted({s.strip() for s in style_profile.slang_allowlist if s.strip()})
        if slang:
            parts.append("slang=" + ",".join(slang))
    return hash_source_text(":".join(parts))


def postedit_indonesian(
    text: str,
    *,
    bucket: UnitBucket = "DIALOGUE",
    speaker: str = "NARRATOR",
    speaker_style: str | None = None,
    protected_terms: Sequence[str] = (),
    rules_path: Path | None = None,
    source_text: str | None = None,
    source_lang: str = "en",
) -> str:
    """Convenience wrapper for single-call deterministic Indonesian post-editing."""
    return PostEditor(rules_path=rules_path, source_lang=source_lang).postedit(
        text,
        bucket=bucket,
        speaker=speaker,
        speaker_style=speaker_style,
        protected_terms=protected_terms,
        source_text=source_text,
        source_lang=source_lang,
    )
