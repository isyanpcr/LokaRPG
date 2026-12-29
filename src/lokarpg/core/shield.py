"""Escape-code tokenizer, reversible normalizer, dual-mode shield, and dedup keys."""

from __future__ import annotations

import html
import re
from bisect import bisect_left
from collections.abc import Callable, Iterable, Mapping, Sequence
from functools import lru_cache
from typing import Any

from lokarpg.core.models import (
    DatabaseTerms,
    EscapeToken,
    EscapeTokenKind,
    NormalizationState,
    ShieldedPayload,
    ShieldMode,
    StutterMarker,
    UnitBucket,
    _normalize_speaker_lookup_keys,
)
from lokarpg.core.script_detect import _JP_SCRIPT_RE, has_translatable_script

SHIELD_TERM_TABLES: tuple[str, ...] = (
    "Items",
    "Enemies",
    "Classes",
    "MapInfos",
)

STAT_ACRONYMS: frozenset[str] = frozenset(
    {"HP", "MP", "TP", "SP", "EP", "EXP", "ATK", "DEF", "MAT", "MDF", "AGI", "LUK"}
)

_COMMON_FUNCTION_WORDS: frozenset[str] = frozenset(
    {
        "all",
        "and",
        "or",
        "of",
        "the",
        "in",
        "on",
        "at",
        "to",
        "for",
        "with",
        "from",
        "by",
        "yes",
        "no",
        "none",
    }
)

COMMON_ENGLISH_TERMS: frozenset[str] = _COMMON_FUNCTION_WORDS | frozenset(
    {
        "apple",
        "badge",
        "bag",
        "body",
        "book",
        "box",
        "bread",
        "cake",
        "candy",
        "car",
        "card",
        "celestial",
        "ceremony",
        "city",
        "cloud",
        "coat",
        "coffee",
        "coin",
        "crown",
        "crystal",
        "cup",
        "dark",
        "day",
        "death",
        "diary",
        "doll",
        "dream",
        "dress",
        "earth",
        "earthling",
        "elf",
        "eye",
        "fire",
        "flower",
        "forest",
        "fountain",
        "gem",
        "gift",
        "glass",
        "gold",
        "hand",
        "hat",
        "heart",
        "home",
        "hope",
        "house",
        "key",
        "knife",
        "letter",
        "life",
        "light",
        "love",
        "magic",
        "map",
        "medal",
        "memory",
        "milk",
        "mind",
        "moon",
        "night",
        "note",
        "photo",
        "picture",
        "picturebook",
        "plate",
        "potion",
        "power",
        "present",
        "rain",
        "ring",
        "river",
        "room",
        "sea",
        "secret",
        "shadow",
        "shield",
        "shirt",
        "shoe",
        "silver",
        "sky",
        "smile",
        "snow",
        "song",
        "soul",
        "spirit",
        "star",
        "stone",
        "story",
        "sun",
        "sword",
        "tea",
        "ticket",
        "time",
        "town",
        "toy",
        "tree",
        "water",
        "wind",
        "world",
        "alive",
        "angel",
        "asleep",
        "attic",
        "awake",
        "basement",
        "bathroom",
        "bedroom",
        "boss",
        "boy",
        "cat",
        "confused",
        "confusion",
        "corridor",
        "dad",
        "dead",
        "demon",
        "doctor",
        "dog",
        "downstairs",
        "easy",
        "enter",
        "entrance",
        "escape",
        "exit",
        "father",
        "ghost",
        "girl",
        "guard",
        "hallway",
        "hard",
        "hero",
        "hide",
        "hungry",
        "inside",
        "king",
        "kitchen",
        "knight",
        "lobby",
        "mage",
        "man",
        "mom",
        "mother",
        "normal",
        "office",
        "outside",
        "park",
        "player",
        "prince",
        "princess",
        "queen",
        "rest",
        "return",
        "sick",
        "sleep",
        "soldier",
        "stranger",
        "street",
        "thief",
        "tired",
        "upstairs",
        "wait",
        "witch",
        "wolf",
        "woman",
        "yard",
        "actor",
        "actress",
        "advisor",
        "ambassador",
        "announcer",
        "assistant",
        "attorney",
        "baker",
        "barista",
        "barmaid",
        "baron",
        "bartender",
        "beggar",
        "bishop",
        "blacksmith",
        "bodyguard",
        "bouncer",
        "broker",
        "brother",
        "butcher",
        "butler",
        "bystander",
        "captain",
        "caretaker",
        "carpenter",
        "cashier",
        "chancellor",
        "chauffeur",
        "chef",
        "chief",
        "citizen",
        "cleaner",
        "clerk",
        "client",
        "colonel",
        "commander",
        "commoner",
        "concierge",
        "constable",
        "cook",
        "cop",
        "counselor",
        "countess",
        "courier",
        "courtesan",
        "cousin",
        "culprit",
        "custodian",
        "customer",
        "dancer",
        "dealer",
        "defendant",
        "deputy",
        "detective",
        "director",
        "doorman",
        "driver",
        "duchess",
        "duke",
        "elder",
        "employee",
        "engineer",
        "envoy",
        "escort",
        "farmer",
        "fisher",
        "fisherman",
        "gangster",
        "gardener",
        "gatekeeper",
        "gentleman",
        "governor",
        "grandma",
        "grandpa",
        "grocer",
        "guardian",
        "guest",
        "guide",
        "guy",
        "henchman",
        "hermit",
        "heroine",
        "host",
        "hostess",
        "housekeeper",
        "husband",
        "informant",
        "innkeeper",
        "inspector",
        "intern",
        "inventor",
        "jailer",
        "janitor",
        "jester",
        "journalist",
        "judge",
        "keeper",
        "kid",
        "lady",
        "landlady",
        "landlord",
        "lawyer",
        "leader",
        "legislator",
        "librarian",
        "lieutenant",
        "lord",
        "lover",
        "lumberjack",
        "madam",
        "maid",
        "manager",
        "marshal",
        "master",
        "matron",
        "mayor",
        "mechanic",
        "member",
        "merchant",
        "messenger",
        "midwife",
        "miner",
        "minister",
        "monarch",
        "nanny",
        "neighbor",
        "neighbour",
        "noble",
        "nun",
        "nurse",
        "officer",
        "outlaw",
        "owner",
        "parent",
        "partner",
        "passerby",
        "passersby",
        "passenger",
        "patient",
        "patron",
        "patroness",
        "peasant",
        "peddler",
        "pedestrian",
        "pharmacist",
        "photographer",
        "pilgrim",
        "porter",
        "postman",
        "priest",
        "priestess",
        "prisoner",
        "professor",
        "prosecutor",
        "prostitute",
        "rebel",
        "receptionist",
        "recruit",
        "referee",
        "reporter",
        "researcher",
        "resident",
        "sailor",
        "scholar",
        "scientist",
        "scout",
        "scribe",
        "secretary",
        "senator",
        "sentinel",
        "sergeant",
        "servant",
        "shepherd",
        "sheriff",
        "shopkeep",
        "shopkeeper",
        "singer",
        "sir",
        "sister",
        "smith",
        "spectator",
        "spouse",
        "spy",
        "squire",
        "stablehand",
        "steward",
        "stewardess",
        "student",
        "suspect",
        "tailor",
        "tanner",
        "tavernkeeper",
        "teacher",
        "technician",
        "teller",
        "thug",
        "townsfolk",
        "trainer",
        "traveler",
        "traveller",
        "treasurer",
        "uncle",
        "vagabond",
        "vagrant",
        "vendor",
        "veteran",
        "victim",
        "villager",
        "visitor",
        "waiter",
        "waitress",
        "wanderer",
        "warden",
        "watchman",
        "watchwoman",
        "weaver",
        "wife",
        "witness",
        "woodsman",
        "worker",
        "attack",
        "barrier",
        "bleed",
        "blind",
        "burn",
        "charm",
        "counter",
        "curse",
        "drain",
        "fear",
        "focus",
        "freeze",
        "heal",
        "poison",
        "rage",
        "recover",
        "revive",
        "shock",
        "silence",
        "strike",
        "stun",
    }
)


_DESCRIPTIVE_PHRASE_MODIFIERS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "ancient",
        "art",
        "back",
        "bath",
        "bed",
        "big",
        "blank",
        "bonus",
        "boss",
        "broken",
        "bronze",
        "celestial",
        "clean",
        "closed",
        "cold",
        "common",
        "copper",
        "corridor",
        "cute",
        "dining",
        "dirty",
        "doctor",
        "dry",
        "dusty",
        "east",
        "elder",
        "empty",
        "extra",
        "fancy",
        "final",
        "first",
        "found",
        "free",
        "fresh",
        "friend",
        "front",
        "full",
        "game",
        "golden",
        "grand",
        "great",
        "guest",
        "half",
        "hall",
        "her",
        "hidden",
        "his",
        "hot",
        "huge",
        "iron",
        "its",
        "king",
        "kitchen",
        "large",
        "last",
        "left",
        "little",
        "living",
        "locked",
        "long",
        "lost",
        "lower",
        "lucky",
        "magical",
        "main",
        "master",
        "mentor",
        "mini",
        "mom",
        "mother",
        "music",
        "my",
        "mysterious",
        "new",
        "next",
        "nice",
        "north",
        "old",
        "open",
        "our",
        "plain",
        "plastic",
        "practice",
        "pretty",
        "prince",
        "princess",
        "private",
        "puzzle",
        "queen",
        "quiet",
        "rare",
        "rest",
        "right",
        "royal",
        "rusty",
        "safe",
        "second",
        "shiny",
        "short",
        "side",
        "simple",
        "small",
        "soft",
        "south",
        "spare",
        "special",
        "steel",
        "storage",
        "strange",
        "study",
        "sweet",
        "teacher",
        "the",
        "their",
        "third",
        "tiny",
        "training",
        "treasure",
        "trophy",
        "upper",
        "used",
        "waiting",
        "warm",
        "west",
        "wet",
        "wooden",
        "worn",
        "your",
    }
)


def _is_common_single_word(word: str) -> bool:
    lower = word.lower()
    if lower in COMMON_ENGLISH_TERMS:
        return True
    if len(lower) >= 4 and lower.endswith("s") and not lower.endswith("ss"):
        if lower[:-1] in COMMON_ENGLISH_TERMS:
            return True
        if len(lower) > 5 and lower.endswith(("sses", "ches", "shes", "xes", "zes")):
            return lower[:-2] in COMMON_ENGLISH_TERMS
        if len(lower) > 5 and lower.endswith("ies"):
            return f"{lower[:-3]}y" in COMMON_ENGLISH_TERMS
        if len(lower) > 4 and lower.endswith("ves"):
            return (
                f"{lower[:-3]}f" in COMMON_ENGLISH_TERMS
                or f"{lower[:-3]}fe" in COMMON_ENGLISH_TERMS
            )
    return False


_CONJUNCTION_SPLIT_RE = re.compile(r"\s+(?:and|or|vs\.?|with)\s+|\s*&\s*", re.IGNORECASE)


def is_common_function_word(term: str) -> bool:
    """Return True if `term` is a basic English function word never safe to lock."""
    return term.strip().casefold() in _COMMON_FUNCTION_WORDS


def has_standalone_conjunction(term: str) -> bool:
    """Return True if `term` joins multiple entities with a standalone conjunction."""
    return _CONJUNCTION_SPLIT_RE.search(term.strip()) is not None


def expand_conjunction_shield_terms(
    term: str,
    *,
    allow_common: bool = False,
) -> tuple[str, ...]:
    """Split non-custom 'NameA and NameB' phrases into individually protectable names."""
    cleaned = term.strip()
    if (
        not cleaned
        or not any(ch.isalpha() for ch in cleaned)
        or cleaned.upper() in STAT_ACRONYMS
        or is_common_function_word(cleaned)
    ):
        return ()
    if has_standalone_conjunction(cleaned):
        parts: list[str] = []
        for raw_part in _CONJUNCTION_SPLIT_RE.split(cleaned):
            part = raw_part.strip()
            if (
                not part
                or not any(ch.isalpha() for ch in part)
                or part.upper() in STAT_ACRONYMS
                or is_common_function_word(part)
                or (not allow_common and is_common_english_term(part))
            ):
                continue
            parts.append(part)
        return tuple(parts)
    if not allow_common and is_common_english_term(cleaned):
        return ()
    return (cleaned,)


def _strip_possessive(word: str) -> str:
    lower = word.lower()
    if lower.endswith(("'s", "’s")) and len(lower) > 2:
        return lower[:-2]
    return lower


_RPG_PROPER_HEAD_NOUNS: frozenset[str] = frozenset(
    {
        "crown",
        "crystal",
        "fire",
        "gem",
        "heart",
        "magic",
        "potion",
        "ring",
        "shield",
        "soul",
        "spirit",
        "star",
        "stone",
        "sword",
        "world",
    }
)


def is_common_english_term(term: str) -> bool:
    """Return True for common English words or descriptive non-RPG phrases."""
    cleaned = term.strip()
    if not cleaned:
        return False
    if not any(ch.isspace() for ch in cleaned):
        return _is_common_single_word(cleaned)

    tokens = cleaned.split()
    if len(tokens) > 5:
        return False
    bases = [_strip_possessive(tok) for tok in tokens]
    if any(not b or not b.isalpha() for b in bases):
        return False
    # Exclude multi-word RPG gear/fantasy titles (e.g. "Iron Sword", "Fire Sword").
    if bases[-1] in _RPG_PROPER_HEAD_NOUNS or not _is_common_single_word(bases[-1]):
        return False
    return all(_is_common_single_word(b) or b in _DESCRIPTIVE_PHRASE_MODIFIERS for b in bases[:-1])


_DUMMY_NAMES: tuple[str, ...] = (
    "Alex",
    "Maya",
    "Kevin",
    "Clara",
    "Oscar",
    "Bruno",
    "Victor",
    "Elena",
    "Marcus",
    "Nadia",
    "Felix",
    "Diana",
    "Lucas",
    "Sonia",
    "Dante",
    "Hana",
    "Rafael",
    "Camila",
    "Simon",
    "Tessa",
    "Jonas",
    "Freya",
    "Tomas",
    "Lina",
)

_JS_COND_STRONG_CORE_RE = re.compile(r"(?:\b[svap]\s*\[|\$game|\$data|\bthis\.|[=<>!&|\[\]\(\).])")
_JS_COND_LITERAL_RE = re.compile(r"[ \t\r\n]*(?:true|false|\d+)[ \t\r\n]*")
_JS_COND_STRONG_RE = re.compile(
    r"(?:\b[svap]\s*\[|\$game|\$data|\bthis\.|[=<>!&|\[\]\(\).]|^\s*(?:true|false|\d+)\s*$)"
)
_JS_COND_GLUED_RE = re.compile(r"(?:\b[svap]\s*\[|\$game|\$data|\bthis\.|[=<>!&|])")
_ID_COLLISION_DUMMY_NAMES: frozenset[str] = frozenset({"Maya"})

_INLINE_SPEAKER_BLOCKLIST: frozenset[str] = frozenset(
    {
        "note",
        "tip",
        "hint",
        "warning",
        "system",
        "quest",
        "effect",
        "status",
        "location",
        "chapter",
        "item",
        "skill",
        "result",
        "error",
        "ps",
        "nb",
        "info",
        "notice",
        "objective",
        "target",
        "reward",
        "cost",
        "time",
        "date",
        "type",
        "class",
        "level",
        "rank",
        "mode",
        "rule",
        "rules",
        "summary",
        "update",
        "log",
        "help",
        "option",
        "plan",
        "part",
        "section",
        "stage",
        "phase",
        "step",
        "case",
        "slot",
        "page",
        "floor",
        "zone",
        "act",
        "scene",
        "tier",
        "grade",
        "volume",
        "episode",
        "area",
        "sector",
        "control",
        "controls",
        "caution",
        "alert",
        "important",
        "reminder",
        "tutorial",
        "instruction",
        "instructions",
        "requirement",
        "requirements",
        "tips",
        "notes",
        "hints",
        "warnings",
        "ok",
        "okay",
    }
)

_COLOR_OR_STYLE_ESC_PAT = (
    r"(?:\\(?:c|C)(?:\[(?:\d+|#[0-9A-Fa-f]{3}(?:[0-9A-Fa-f]{3})?)\]|(?!\[|\w))|\\(?:fb|fi|fr))"
)
_TITLE_WORD_PAT = r"[A-Z][a-z]+(?:[-'][A-Za-z][a-z]*)*\.?"
_INLINE_SPEAKER_LABEL_PAT = (
    rf"(?:{_TITLE_WORD_PAT}(?:[ ]{_TITLE_WORD_PAT}){{0,2}}"
    rf"(?:[ ](?:[A-Z]|\d{{1,2}}))?|\?{{2,}}|\\[nN]\[\d+\])"
)
_INLINE_SPEAKER_PREFIX_RE = re.compile(
    rf"^(?:{_COLOR_OR_STYLE_ESC_PAT})*(?:\\\$)?"
    rf"(?P<label>{_INLINE_SPEAKER_LABEL_PAT})"
    rf"(?:{_COLOR_OR_STYLE_ESC_PAT})*"
    rf":(?![/0-9)D3PO:(])"
    rf"(?:(?:{_COLOR_OR_STYLE_ESC_PAT})*[ \t]+|[ \t]+(?:{_COLOR_OR_STYLE_ESC_PAT})*)"
)
_BRACKET_SPEAKER_WORD_PAT = r"[A-Z][A-Za-z0-9'._-]+\.?"
_BRACKET_SPEAKER_LABEL_PAT = (
    rf"(?:\?{{2,4}}|{_BRACKET_SPEAKER_WORD_PAT}(?:[ ]{_BRACKET_SPEAKER_WORD_PAT}){{0,2}})"
)
_BRACKET_SPEAKER_PREFIX_RE = re.compile(
    rf"^\[[ \t]*(?P<label>{_BRACKET_SPEAKER_LABEL_PAT})[ \t]*\][ \t]+"
)

_MULTI_ROMAN_RE = re.compile(
    r"(?<!\w)(?:XX|XIX|XVIII|XVII|XVI|XV|XIV|XIII|XII|XI|IX|VIII|VII|VI|IV|III|II)(?!\w)"
)
_TITLE_SINGLE_VX_RE = re.compile(r"\b[A-Z][a-z]{1,20} ([VX])(?![A-Za-z'’])")
_TITLE_TRAILING_I_RE = re.compile(r"\b([A-Z][a-z]{1,20}) (I)(?=\s*(?:$|[)\].,:;!?/+(—–-]))")
_TITLE_MID_I_RE = re.compile(
    r"\b((?:[A-Z][a-z]{1,20}[ ])?)([A-Z][a-z]{1,20}) (I)(?=[ ]+(?:->|→|([A-Za-z]+)))"
)
_ROMAN_LEVEL_SKILL_NOUNS: frozenset[str] = frozenset(
    {
        "tier",
        "rank",
        "grade",
        "stage",
        "phase",
        "level",
        "lvl",
        "mark",
        "mk",
        "type",
        "class",
        "part",
        "act",
        "chapter",
        "volume",
        "vol",
        "episode",
        "ep",
        "skill",
        "spell",
        "cure",
        "heal",
        "aid",
        "potion",
        "tonic",
        "elixir",
        "slash",
        "strike",
        "blast",
        "bolt",
        "guard",
        "ward",
        "aura",
        "shield",
        "sword",
        "armor",
        "helm",
        "ring",
        "orb",
        "rune",
        "seal",
        "crest",
        "form",
        "mode",
        "stance",
        "step",
        "trial",
        "floor",
        "zone",
        "area",
        "sector",
        "talent",
        "trait",
        "perk",
        "mastery",
        "blessing",
        "curse",
        "charm",
        "scroll",
        "tome",
        "manual",
        "badge",
        "medal",
        "emblem",
        "sigil",
        "nova",
        "flare",
        "spark",
        "wave",
        "storm",
        "surge",
        "arcana",
    }
)
_ROMAN_I_NON_PRONOUN_FOLLOWERS: frozenset[str] = frozenset(
    {
        "has",
        "is",
        "was",
        "costs",
        "gives",
        "restores",
        "deals",
        "unlocks",
        "increases",
        "reduces",
        "upgrades",
        "grants",
        "heals",
        "boosts",
        "recovers",
        "inflicts",
        "consumes",
        "requires",
        "adds",
        "provides",
        "raises",
        "lowers",
        "extends",
        "doubles",
        "halves",
        "lasts",
        "takes",
        "turns",
        "becomes",
        "starts",
        "ends",
        "to",
        "from",
        "at",
        "vs",
    }
)
_PRONOUN_I_FIRST_PERSON_VERBS: frozenset[str] = frozenset(
    {
        "am",
        "saw",
        "see",
        "think",
        "thought",
        "know",
        "knew",
        "need",
        "want",
        "swear",
        "swore",
        "promise",
        "can",
        "could",
        "will",
        "would",
        "shall",
        "should",
        "may",
        "might",
        "must",
        "have",
        "had",
        "do",
        "did",
        "believe",
        "hope",
        "wish",
        "guess",
        "feel",
        "felt",
        "mean",
        "meant",
        "heard",
        "found",
        "said",
        "told",
        "asked",
        "went",
        "came",
        "got",
        "made",
        "took",
        "gave",
        "kept",
        "left",
        "tried",
        "don",
        "didn",
        "won",
        "haven",
        "hadn",
        "couldn",
        "wouldn",
        "shouldn",
        "just",
        "still",
        "never",
        "always",
        "really",
        "also",
        "only",
        "even",
        "already",
    }
)
_PRONOUN_I_PRECEDERS: frozenset[str] = frozenset(
    {
        "today",
        "yesterday",
        "tonight",
        "tomorrow",
        "first",
        "second",
        "third",
        "finally",
        "officer",
        "captain",
        "sergeant",
        "lieutenant",
        "general",
        "admiral",
        "commander",
        "chief",
        "boss",
        "sir",
        "madam",
        "lady",
        "lord",
        "king",
        "queen",
        "prince",
        "princess",
        "doctor",
        "professor",
        "brother",
        "sister",
        "father",
        "mother",
        "dad",
        "mom",
        "uncle",
        "aunt",
        "friend",
        "partner",
        "kid",
        "boy",
        "girl",
        "man",
        "woman",
        "guy",
        "guys",
        "folks",
        "everyone",
        "everybody",
        "someone",
        "somebody",
        "anyone",
        "anybody",
        "nobody",
        "listen",
        "excuse",
        "pardon",
        "alas",
        "indeed",
        "honestly",
        "seriously",
        "frankly",
        "technically",
        "basically",
        "personally",
        "supposedly",
        "apparently",
        "obviously",
        "clearly",
        "naturally",
        "luckily",
        "fortunately",
        "unfortunately",
        "surely",
        "truly",
        "am",
        "are",
        "was",
        "were",
        "do",
        "did",
        "does",
        "can",
        "could",
        "will",
        "would",
        "shall",
        "should",
        "may",
        "might",
        "must",
        "have",
        "has",
        "had",
        "if",
        "when",
        "where",
        "why",
        "how",
        "what",
        "who",
        "that",
        "and",
        "but",
        "or",
        "so",
        "as",
        "yes",
        "no",
        "hey",
        "oh",
        "ah",
        "well",
        "now",
        "then",
        "here",
        "there",
        "wait",
        "sorry",
        "please",
        "maybe",
        "look",
        "see",
        "think",
        "know",
        "guess",
        "wish",
        "hope",
        "believe",
        "swear",
        "promise",
        "because",
        "since",
        "while",
        "until",
        "before",
        "after",
        "though",
        "although",
        "unless",
        "not",
        "actually",
        "perhaps",
        "still",
        "really",
        "only",
        "even",
    }
)
_TRAILING_POSSESSIVE_APOS_RE = re.compile(r"^['’](?![A-Za-z])")

_BRACKET_PREFIX_RE = re.compile(
    r"\\(c|v|n|p|i|w|fs|px|py|mx|my|align|oc|ow|rc|pop|af|pf|ii|iw|ia|is|it|ni|nw|na|ns|nt|nc|ac|an|pc|pn|ta|set|str|ruby|rb|r)\[",
    re.IGNORECASE,
)
_BRACKET_HEX_ARG_RE = re.compile(
    r"#(?:[0-9A-Fa-f]{3}|[0-9A-Fa-f]{4}|[0-9A-Fa-f]{6}|[0-9A-Fa-f]{8})\]"
)
_BRACKET_RGBA_ARG_RE = re.compile(
    r"rgba?\(\s*\d{1,3}\s*,\s*\d{1,3}\s*,\s*\d{1,3}(?:\s*,\s*(?:0|1|0?\.\d+))?\s*\)\]",
    re.IGNORECASE,
)
_BRACKET_ALIGN_WORD_ARG_RE = re.compile(r"(?:left|center|right|justify)\]", re.IGNORECASE)
_YANFLY_FLAG_RE = re.compile(r"\\(?:fi|fb|fr)", re.IGNORECASE)
_BARE_COLOR_RESET_RE = re.compile(r"\\[cC](?!\[|\w)")
_HTML_LAYOUT_RE = re.compile(r"</?(?:No)?WordWrap>|<br\s*/?>", re.IGNORECASE)
_VISUMZ_ANGLE_RE = re.compile(
    r"\\(?:FontChange|HexColor|CenterPicture|ChangeFace|picture)<[^>\r\n]+>",
    re.IGNORECASE,
)
_VISUMZ_STYLE_BRACKET_RE = re.compile(
    r"\\(?:OutlineColor|OutlineWidth|ActorFace|PartyFace|FaceIndex|TextDelay|Wait|CommonEvent)"
    r"\[[^\]\r\n]+\]",
    re.IGNORECASE,
)
_VISUMZ_WORD_FLAG_RE = re.compile(
    r"\\(?:ResetFont|ResetColor|NormalBG|DimBG|TransparentBG)(?!\w)",
    re.IGNORECASE,
)
_PLUGIN_WORD_FLAG_RE = re.compile(r"\\(?i:shake)(?![a-z])")
_G_CLITIC_SUFFIX_RE = re.compile(r"(?:ku|mu|nya)(?!\w)", re.IGNORECASE)
_VISUMZ_CORE_BRACKET_RE = re.compile(
    r"\\(?:Class(?:Name)?|Skill(?:Name)?|Item(?:Name|Quantity)?|Weapon(?:Name|Quantity)?"
    r"|Armor(?:Name|Quantity)?|State(?:Name)?|Enemy(?:Name)?|Troop(?:Name)?)\[[^\]\r\n]+\]",
    re.IGNORECASE,
)
_VISUMZ_CORE_WORD_RE = re.compile(r"\\LastGainObj(?:Name)?(?!\w)", re.IGNORECASE)
_LOCALIZE_BRACE_RE = re.compile(
    r"\\(?:translate|tl|localize|locale|loc)\{[^\}\r\n]+\}",
    re.IGNORECASE,
)
_VISUMZ_ANGLE_TAG_RE = re.compile(
    r"<(?:"
    r"/?(?:b|i|Help|RNG|left|center|right|Caps|Upper|Lower|Alt|Chaos|ColorLock)"
    r"|line\s+break|Next Page|Show|Hide|Enable|Disable"
    r"|(?:Show|Hide|Enable|Disable)\s+Switch:\s*[^>\r\n]+"
    r"|(?:Auto|Shuffle)[^>\r\n]*"
    r"|(?:Position|Coordinates|Dimensions|Offset|Choice Width|Choice Indent|BgColor):[^>\r\n]+"
    r"|(?:BgImg|FgImg)[^>\r\n]*:[^>\r\n]+"
    r")>",
    re.IGNORECASE,
)
_CUSTOM_ANGLE_TAG_RE = re.compile(r"<(/?)([A-Za-z0-9_-]{1,32})>")
_CUSTOM_BRACKET_TAG_RE = re.compile(r"\[(/?)([A-Za-z0-9_-]{1,32})\]")
_CUSTOM_TAG_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_PRINTF_RE = re.compile(r"%\d+")
_MPP_RUBY_RE = re.compile(r"\{([^\{\}\|\r\n]+)\|([^\{\}\|\r\n]+)\}")
_MPP_RUBY_FW_RE = re.compile(
    r"[\{\uff5b]([^\{\}\uff5b\uff5d\|\uff5c\r\n]+)[\|\uff5c]([^\{\}\uff5b\uff5d\|\uff5c\r\n]+)[\}\uff5d]"
)
_BROKEN_BRACKET_PREFIXES: frozenset[str] = frozenset(
    {
        "c",
        "v",
        "n",
        "p",
        "i",
        "w",
        "fs",
        "px",
        "py",
        "oc",
        "ow",
        "af",
        "pf",
        "ii",
        "iw",
        "ia",
        "is",
        "it",
        "ni",
        "nw",
        "na",
        "ns",
        "nt",
        "nc",
        "ac",
        "an",
        "pc",
        "pn",
        "ta",
        "set",
        "str",
        "ruby",
        "rb",
        "r",
    }
)
_MZ_SLUG_MACRO_RE = re.compile(r"\[([a-z][a-z0-9_]{1,31})\]")
_MZ_SLUG_UI_COMMON_WORDS: frozenset[str] = frozenset(
    {
        "yes",
        "no",
        "ok",
        "back",
        "cancel",
        "save",
        "load",
        "exit",
        "none",
        "empty",
        "unknown",
        "locked",
        "optional",
        "default",
        "sigh",
        "hint",
        "menu",
        "warning",
        "continue",
        "whisper",
    }
)
_CUSTOM_BRACKET_UI_GUARD_WORDS: frozenset[str] = _MZ_SLUG_UI_COMMON_WORDS | frozenset(
    {
        "hp",
        "mp",
        "tp",
        "sp",
        "ep",
        "exp",
        "atk",
        "def",
        "mat",
        "mdf",
        "agi",
        "luk",
        "tip",
        "armor",
        "weapon",
        "leader",
        "avatar",
    }
)
_LEADING_NAMEBOX_RE = re.compile(
    r"^(?:\\n(?:bl|br|d[lcr]?|t[lcr]?|[lcrb1-5])?<[^>\r\n]+>)",
    re.IGNORECASE,
)
_SPEAKER_TAG_RE = re.compile(
    r"\\n(?:l|c|r|b|bl|br|d[lcr]?|t[lcr]?|[1-5])?<([^<>\r\n]+)>",
    re.IGNORECASE,
)
_STANDALONE_NAMEBOX_RE = re.compile(
    r"^\s*\\n(?:l|c|r|b|bl|br|d[lcr]?|t[lcr]?|[1-5])?<([^<>\r\n]+)>\s*$",
    re.IGNORECASE,
)
# Omit word-boundary lookbehind so glued_left JS-condition checks still run.
_TOKEN_TRIGGER_RE = re.compile(r"[\\\uFF3C\uFFE5\u00A5<%\[\{\uFF5B\$\uFF04]|if\(|en\(")
_JS_TEMPLATE_NUMERIC_RE = re.compile(r"^[+-]?\d+(?:[.,]\d+)?$")
_JS_TEMPLATE_IDENT_RE = re.compile(r"(?:[^\W\d]|\$)")
_LEADING_ORNAMENTS_RE = re.compile(
    r"^((?:\.{3,}+|\u30fb{3,}+|…|[~♪\uff0a])"
    r"(?:\s*+(?:\.{3,}+|\u30fb{3,}+|…|[~♪\uff0a]))*+\s*+)"
)
_LEADING_DOT_ORNAMENT_RE = re.compile(r"^[ \t]*+(?:\.{2,}+|\u30fb{2,}+|\u00b7{2,}+|…)++[ \t]*+")
_TRAILING_DOT_ORNAMENT_RE = re.compile(
    r"(?<![ \t])(?<!\.\.)(?<!\u30fb\u30fb)(?<!\u00b7\u00b7)"
    r"[ \t]*+(?:\.{2,}+|\u30fb{2,}+|\u00b7{2,}+|…)++[ \t]*+$"
)
_TRAILING_SINGLE_DOT_RE = re.compile(r"[ \t]*\.[ \t]*$")
_SENTENCE_SPLIT_RE = re.compile(
    r"((?:(?<!\bMr)(?<!\bMs)(?<!\bDr)(?<!\bJr)(?<!\bSr)(?<!\bSt)"
    r"(?<!\bMrs)(?<!\bProf)\.(?!\.)"
    r"|(?<![.!?…])(?:\.[.!?…]++|[!?…][.!?…]*+))(?:\s++|$))",
    re.IGNORECASE,
)
# Exclude possessive 's and trailing apostrophes so trailing capitalized words stay separate.
_HONORIFIC_WORD_PAT = r"[A-Z](?:[a-zA-Z]|-[A-Za-z]|['’](?![sS]?(?![A-Za-z]))[A-Za-z])+"
_HONORIFIC_WORD_CI_PAT = r"[A-Za-z](?:[A-Za-z]|-[A-Za-z]|['’](?![sS]?(?![A-Za-z]))[A-Za-z])+"
_HONORIFIC_PROPER_NOUN_RE = re.compile(
    rf"\b(?:(?:Mr|Mrs|Ms|Dr|Prof)\.|Doctor|Sir)\s+"
    rf"({_HONORIFIC_WORD_PAT}(?:\s+{_HONORIFIC_WORD_PAT})?)"
)
_HONORIFIC_PROPER_NOUN_CI_RE = re.compile(
    rf"\b(?:(?:Mr|Mrs|Ms|Dr|Prof)\.|Doctor|Sir)\s+({_HONORIFIC_WORD_CI_PAT})",
    re.IGNORECASE,
)
_HONORIFIC_CONTRACTION_RE = re.compile(r"^[A-Za-z]['’](?:m|re|ve|d|ll)$", re.IGNORECASE)
_HONORIFIC_PROSE_STOPWORDS: frozenset[str] = frozenset(
    {
        "i",
        "it",
        "he",
        "she",
        "we",
        "they",
        "you",
        "this",
        "that",
        "there",
        "here",
        "what",
        "who",
        "please",
    }
)
_ALPHA_APOS_WORD_RE = re.compile(r"[A-Za-z]+(?:['’][A-Za-z]+)*")
_ASTERISK_SFX_CANDIDATE_RE = re.compile(r"\*([^*\r\n]{1,120})\*")
_ASTERISK_SFX_WORD_RE = re.compile(r"[A-Za-z]+")
_ASTERISK_SFX_STOPWORDS: frozenset[str] = frozenset(
    {
        "i",
        "you",
        "he",
        "she",
        "we",
        "they",
        "is",
        "are",
        "was",
        "were",
        "the",
        "that",
        "this",
        "have",
        "has",
        "not",
        "to",
        "of",
        "in",
        "for",
        "with",
        "and",
        "but",
    }
)
_ASTERISK_SFX_STEMS: frozenset[str] = frozenset(
    {
        "squish",
        "splurt",
        "splish",
        "tap",
        "thud",
        "thump",
        "clang",
        "creak",
        "sigh",
        "gasp",
        "gulp",
        "sniff",
        "sob",
        "cough",
        "pant",
        "groan",
        "moan",
        "growl",
        "hiss",
        "click",
        "boom",
        "bang",
        "splash",
        "drip",
        "rustle",
        "swoosh",
        "slash",
        "huff",
        "puff",
        "wheeze",
        "giggle",
        "chuckle",
        "snicker",
        "snort",
        "yawn",
        "hic",
        "hiccup",
        "slurp",
        "smack",
        "clap",
        "knock",
        "ding",
        "buzz",
        "beep",
        "ring",
        "crack",
        "snap",
        "pop",
        "crunch",
        "squelch",
        "plop",
    }
)
_EXPRESSIVE_STUTTER_STRIP_RE = re.compile(r"\b([A-Za-z])-(?:\1-)*(?=\1[A-Za-z]*)", re.IGNORECASE)
_EXPRESSIVE_VOCALIZATION_RE = re.compile(
    r"^(?:"
    r"hm|hn|nn|sh|zz"
    r"|tsk|tch|ngh|rgh|ghk|mgh|hgh|ngk|mnh|hnh"
    r"|n++[gr]*+h++|n{2,}+g*+h*+|n++g{2,}+h*+|h++n++g++h*+"
    r"|h*+m{2,}+p*+h*+|g++r{2,}+|s++h{2,}+|t++s++k++|t++c++h++"
    r"|p++f{2,}+t*+|p++s{2,}+t*+|b++r{2,}+|z{3,}+|m++h++m++"
    r"|([aeou])\1*+h++"
    r"|h([aeou])\2++h*+"
    r"|h[aeo]h++"
    r"|hu{2,}+h++"
    r"|(?:ha){2,}+h?+|(?:he){2,}+h?+|(?:ho){2,}+h?+"
    r"|u++g++h++"
    r"|(?:a++r++|u++r++|e++r++)g++h++"
    r"|b++l++[ae]++r*+g++h++"
    r"|[bgw]a++h++"
    r"|p++h++e++w++|w++h++e++w++|w++h++o++a++|w++o++a++h++"
    r"|u++h*+m++"
    r"|a++w++|o++w++"
    r"|e{2,}+k++|e{2,}+p++"
    r"|o{2,}+f++"
    r"|[kgh]ya++h*+"
    r")$",
    re.IGNORECASE,
)
_SINGLE_TITLE_NAME_RE = re.compile(r"^[A-Z][a-z]{2,}$")
_COMMON_NON_NAME_WORDS: frozenset[str] = frozenset(
    {
        "about",
        "adventurer",
        "alchemist",
        "am",
        "an",
        "and",
        "apothecary",
        "are",
        "artificer",
        "as",
        "at",
        "bard",
        "be",
        "beggar",
        "blacksmith",
        "brewer",
        "brigand",
        "butcher",
        "by",
        "carpenter",
        "champion",
        "chronicler",
        "colonel",
        "commoner",
        "do",
        "druid",
        "enchanter",
        "fisher",
        "fisherman",
        "fortuneteller",
        "gladiator",
        "go",
        "grandma",
        "grandpa",
        "guardian",
        "he",
        "hermit",
        "if",
        "in",
        "innkeeper",
        "inventor",
        "is",
        "it",
        "jester",
        "keeper",
        "librarian",
        "lumberjack",
        "marshal",
        "me",
        "mercenary",
        "miner",
        "monarch",
        "my",
        "necromancer",
        "no",
        "of",
        "oh",
        "on",
        "or",
        "oracle",
        "outlaw",
        "peasant",
        "pharmacist",
        "pilgrim",
        "ranger",
        "rebel",
        "referee",
        "scribe",
        "sentinel",
        "shepherd",
        "sheriff",
        "shopkeep",
        "smith",
        "so",
        "sorcerer",
        "sorceress",
        "squire",
        "steward",
        "tailor",
        "tanner",
        "tavernkeeper",
        "tinker",
        "to",
        "trainer",
        "traveler",
        "traveller",
        "treasurer",
        "up",
        "us",
        "vagabond",
        "vagrant",
        "vs",
        "wanderer",
        "warlock",
        "warlord",
        "warrior",
        "was",
        "watchman",
        "we",
        "weaver",
        "woodsman",
        "above",
        "across",
        "actor",
        "actress",
        "advisor",
        "after",
        "again",
        "against",
        "agent",
        "all",
        "almost",
        "alone",
        "along",
        "already",
        "also",
        "although",
        "always",
        "ambassador",
        "among",
        "announcer",
        "another",
        "answer",
        "any",
        "anybody",
        "anyone",
        "anything",
        "anyway",
        "archer",
        "around",
        "artist",
        "ask",
        "assassin",
        "assistant",
        "attack",
        "august",
        "aunt",
        "away",
        "baby",
        "back",
        "bad",
        "baker",
        "band",
        "bandit",
        "bar",
        "barmaid",
        "baron",
        "bartender",
        "base",
        "beat",
        "because",
        "been",
        "before",
        "begin",
        "behind",
        "below",
        "beside",
        "best",
        "better",
        "between",
        "beyond",
        "big",
        "bill",
        "bishop",
        "black",
        "blue",
        "bold",
        "boss",
        "both",
        "boy",
        "brave",
        "break",
        "broker",
        "brother",
        "brown",
        "burn",
        "busy",
        "butler",
        "buy",
        "call",
        "calm",
        "camp",
        "can",
        "captain",
        "care",
        "case",
        "cash",
        "cashier",
        "catch",
        "cause",
        "chance",
        "chancellor",
        "chase",
        "check",
        "chef",
        "chief",
        "child",
        "children",
        "choice",
        "citizen",
        "class",
        "clear",
        "cleric",
        "clerk",
        "client",
        "close",
        "cold",
        "come",
        "commander",
        "constable",
        "cook",
        "cool",
        "cop",
        "could",
        "counselor",
        "count",
        "countess",
        "courier",
        "court",
        "cousin",
        "crew",
        "crime",
        "crowd",
        "cry",
        "culprit",
        "cure",
        "customer",
        "dad",
        "dancer",
        "danger",
        "dark",
        "dash",
        "dawn",
        "dead",
        "deal",
        "dealer",
        "dear",
        "deep",
        "defend",
        "detective",
        "die",
        "director",
        "doctor",
        "does",
        "doing",
        "done",
        "doubt",
        "down",
        "dragon",
        "drive",
        "driver",
        "drop",
        "duke",
        "duchess",
        "during",
        "dusk",
        "dwarf",
        "each",
        "early",
        "east",
        "easy",
        "eat",
        "elder",
        "elf",
        "else",
        "employee",
        "empty",
        "end",
        "enemy",
        "engineer",
        "enough",
        "enter",
        "envoy",
        "escape",
        "even",
        "evening",
        "every",
        "everybody",
        "everyone",
        "everything",
        "evil",
        "excuse",
        "exit",
        "extra",
        "face",
        "fact",
        "faith",
        "fake",
        "fall",
        "false",
        "family",
        "famous",
        "far",
        "farmer",
        "fast",
        "father",
        "favor",
        "fear",
        "feel",
        "few",
        "fight",
        "final",
        "finally",
        "find",
        "fine",
        "finish",
        "first",
        "fix",
        "flee",
        "fly",
        "folk",
        "folks",
        "follow",
        "food",
        "fool",
        "for",
        "force",
        "forget",
        "forgive",
        "form",
        "former",
        "forward",
        "found",
        "free",
        "fresh",
        "friend",
        "from",
        "front",
        "full",
        "fun",
        "funny",
        "future",
        "game",
        "gang",
        "gangster",
        "gate",
        "general",
        "gentleman",
        "get",
        "ghost",
        "giant",
        "girl",
        "give",
        "glad",
        "glory",
        "goblin",
        "going",
        "good",
        "governor",
        "grab",
        "grace",
        "grand",
        "great",
        "green",
        "groan",
        "group",
        "guard",
        "guards",
        "guess",
        "guest",
        "guide",
        "guilt",
        "guy",
        "guys",
        "had",
        "half",
        "halt",
        "happy",
        "hard",
        "has",
        "hate",
        "have",
        "heal",
        "healer",
        "health",
        "hear",
        "hello",
        "help",
        "her",
        "here",
        "hero",
        "heroine",
        "hers",
        "hey",
        "hide",
        "high",
        "him",
        "his",
        "hit",
        "hold",
        "hole",
        "home",
        "honest",
        "honor",
        "hope",
        "host",
        "hostess",
        "hot",
        "hour",
        "how",
        "however",
        "hug",
        "huh",
        "human",
        "hunter",
        "hurry",
        "hurt",
        "husband",
        "idea",
        "idle",
        "inside",
        "inspector",
        "intern",
        "into",
        "issue",
        "item",
        "jail",
        "jailer",
        "job",
        "join",
        "journalist",
        "joy",
        "judge",
        "jump",
        "just",
        "keep",
        "kick",
        "kid",
        "kids",
        "kill",
        "kind",
        "king",
        "kiss",
        "knight",
        "know",
        "lady",
        "late",
        "later",
        "laugh",
        "law",
        "lawyer",
        "lead",
        "leader",
        "learn",
        "leave",
        "left",
        "legislator",
        "less",
        "let",
        "letter",
        "lie",
        "lieutenant",
        "like",
        "line",
        "listen",
        "little",
        "live",
        "load",
        "local",
        "lock",
        "logic",
        "long",
        "look",
        "lord",
        "lose",
        "lost",
        "lot",
        "loud",
        "love",
        "lover",
        "low",
        "luck",
        "mad",
        "madam",
        "made",
        "mage",
        "magic",
        "maid",
        "main",
        "make",
        "man",
        "manager",
        "many",
        "march",
        "mark",
        "market",
        "master",
        "match",
        "matter",
        "may",
        "maybe",
        "mayor",
        "mean",
        "meaning",
        "mechanic",
        "member",
        "men",
        "merchant",
        "mercy",
        "messenger",
        "middle",
        "midnight",
        "might",
        "mind",
        "mine",
        "minister",
        "minute",
        "miss",
        "mission",
        "moan",
        "mode",
        "mole",
        "mom",
        "moment",
        "money",
        "monk",
        "monster",
        "month",
        "more",
        "morning",
        "most",
        "mother",
        "move",
        "much",
        "murder",
        "must",
        "name",
        "narrator",
        "near",
        "need",
        "neighbor",
        "neighbour",
        "neither",
        "never",
        "new",
        "next",
        "nice",
        "night",
        "ninja",
        "noble",
        "nobody",
        "noise",
        "none",
        "noon",
        "nope",
        "normal",
        "north",
        "not",
        "nothing",
        "notice",
        "now",
        "nurse",
        "object",
        "offer",
        "officer",
        "often",
        "okay",
        "old",
        "once",
        "one",
        "only",
        "onto",
        "open",
        "option",
        "orc",
        "order",
        "other",
        "our",
        "ours",
        "out",
        "outside",
        "over",
        "own",
        "owner",
        "pack",
        "page",
        "pain",
        "pair",
        "paladin",
        "pant",
        "pardon",
        "parent",
        "part",
        "partner",
        "pass",
        "passenger",
        "past",
        "path",
        "patient",
        "patron",
        "pay",
        "peace",
        "pedestrian",
        "peddler",
        "people",
        "perhaps",
        "person",
        "phase",
        "photographer",
        "pick",
        "piece",
        "pirate",
        "place",
        "plan",
        "play",
        "player",
        "please",
        "pleasure",
        "point",
        "police",
        "poor",
        "power",
        "present",
        "price",
        "pride",
        "priest",
        "prince",
        "princess",
        "prison",
        "prisoner",
        "prize",
        "problem",
        "professor",
        "proof",
        "proud",
        "public",
        "pull",
        "punch",
        "purpose",
        "push",
        "put",
        "quest",
        "quick",
        "quiet",
        "quit",
        "rank",
        "rare",
        "rate",
        "rather",
        "read",
        "ready",
        "real",
        "really",
        "reason",
        "receptionist",
        "recruit",
        "red",
        "rent",
        "report",
        "reporter",
        "request",
        "researcher",
        "resident",
        "rest",
        "result",
        "return",
        "reward",
        "rich",
        "ride",
        "right",
        "risk",
        "robbery",
        "rogue",
        "room",
        "round",
        "rule",
        "run",
        "rush",
        "sad",
        "safe",
        "said",
        "sailor",
        "same",
        "samurai",
        "save",
        "say",
        "scholar",
        "scientist",
        "score",
        "scout",
        "scream",
        "search",
        "second",
        "secret",
        "section",
        "see",
        "seek",
        "sell",
        "senator",
        "send",
        "sense",
        "sergeant",
        "serious",
        "servant",
        "set",
        "several",
        "shadow",
        "shake",
        "shall",
        "shame",
        "share",
        "she",
        "shield",
        "shop",
        "shopkeeper",
        "short",
        "should",
        "shout",
        "show",
        "shut",
        "side",
        "sigh",
        "sign",
        "silence",
        "silent",
        "simple",
        "since",
        "singer",
        "sir",
        "sister",
        "sit",
        "skeleton",
        "skill",
        "slap",
        "sleep",
        "slime",
        "slow",
        "small",
        "smile",
        "smoke",
        "soft",
        "soldier",
        "some",
        "somebody",
        "someone",
        "something",
        "sometimes",
        "soon",
        "sorry",
        "sort",
        "soul",
        "sound",
        "south",
        "speak",
        "spectator",
        "spell",
        "spirit",
        "sport",
        "spot",
        "spouse",
        "spy",
        "staff",
        "stage",
        "stand",
        "start",
        "state",
        "status",
        "stay",
        "step",
        "still",
        "stop",
        "store",
        "story",
        "strange",
        "stranger",
        "street",
        "strong",
        "student",
        "stuff",
        "style",
        "such",
        "suit",
        "sure",
        "suspect",
        "swim",
        "system",
        "take",
        "talent",
        "talk",
        "tall",
        "target",
        "task",
        "tax",
        "teacher",
        "team",
        "technician",
        "tell",
        "test",
        "than",
        "thank",
        "thanks",
        "that",
        "the",
        "theft",
        "their",
        "theirs",
        "them",
        "then",
        "there",
        "these",
        "they",
        "thief",
        "thing",
        "think",
        "third",
        "this",
        "those",
        "though",
        "thought",
        "through",
        "throw",
        "thug",
        "thus",
        "till",
        "time",
        "tip",
        "title",
        "today",
        "together",
        "told",
        "tomorrow",
        "too",
        "tool",
        "top",
        "total",
        "touch",
        "town",
        "trade",
        "train",
        "trap",
        "trial",
        "trick",
        "trouble",
        "true",
        "truly",
        "trust",
        "truth",
        "try",
        "turn",
        "twice",
        "two",
        "type",
        "uncle",
        "under",
        "unit",
        "unknown",
        "unless",
        "until",
        "upon",
        "use",
        "usual",
        "vampire",
        "vendor",
        "very",
        "veteran",
        "victim",
        "villager",
        "visitor",
        "voice",
        "wait",
        "waiter",
        "waitress",
        "wake",
        "walk",
        "want",
        "war",
        "warden",
        "warm",
        "watch",
        "way",
        "weak",
        "weapon",
        "wear",
        "week",
        "welcome",
        "well",
        "were",
        "west",
        "what",
        "whatever",
        "when",
        "where",
        "which",
        "while",
        "whisper",
        "white",
        "who",
        "whoever",
        "whom",
        "whose",
        "why",
        "wide",
        "wife",
        "wild",
        "will",
        "win",
        "wink",
        "wise",
        "wish",
        "witch",
        "with",
        "within",
        "without",
        "witness",
        "wizard",
        "woman",
        "women",
        "word",
        "work",
        "worker",
        "world",
        "worse",
        "worst",
        "would",
        "write",
        "wrong",
        "year",
        "yes",
        "yesterday",
        "yet",
        "you",
        "young",
        "your",
        "yours",
        "zombie",
        "attorney",
        "barista",
        "bodyguard",
        "bouncer",
        "bystander",
        "caretaker",
        "chauffeur",
        "cleaner",
        "concierge",
        "courtesan",
        "custodian",
        "defendant",
        "deputy",
        "doorman",
        "enchantress",
        "escort",
        "gardener",
        "gatekeeper",
        "grocer",
        "henchman",
        "housekeeper",
        "informant",
        "janitor",
        "landlady",
        "landlord",
        "matron",
        "midwife",
        "nanny",
        "nun",
        "passerby",
        "passersby",
        "patroness",
        "porter",
        "postman",
        "priestess",
        "prosecutor",
        "prostitute",
        "secretary",
        "stablehand",
        "stewardess",
        "teller",
        "townsfolk",
        "watchwoman",
    }
)
_STUTTER_RE = re.compile(
    r"\b([A-Za-z])(?:-\1)+([A-Za-z]*(?:['’][A-Za-z]+)?)\b",
    re.IGNORECASE,
)
_ACRONYM_SPLIT_RE = re.compile(
    r"(\b(?:" + "|".join(sorted(STAT_ACRONYMS, key=len, reverse=True)) + r")\b)"
)
_HYPHEN_WORD_RE = re.compile(r"\b([A-Za-z][A-Za-z']*(?:-[A-Za-z']+)*)\b")
_HTML_BOLD_RE = re.compile(
    r"<\s*(b|i|strong)\s+id\s*=\s*['\"]?(\d+)['\"]?\s*>"
    r"((?:(?!<\s*\1\s+id\s*=).)*?)<\s*/\s*\1\s*>",
    re.IGNORECASE | re.DOTALL,
)
_HTML_VOID_RE = re.compile(r"<\s*x\s+id\s*=\s*['\"]?(\d+)['\"]?\s*/?\s*>", re.IGNORECASE)
_HTML_VOID_SPLIT_RE = re.compile(r"(<\s*x\s+id\s*=\s*['\"]?\d+['\"]?\s*/?\s*>)", re.IGNORECASE)
_AI_TAG_RE = re.compile(r"<\s*([A-Za-z]+\d+)\s*>")

_YANFLY_ANGLE_PREFIXES: tuple[str, ...] = (
    "nbl",
    "nbr",
    "ndl",
    "ndc",
    "ndr",
    "ntl",
    "ntc",
    "ntr",
    "nb",
    "nd",
    "nt",
    "nc",
    "nl",
    "nr",
    "n1",
    "n2",
    "n3",
    "n4",
    "n5",
    "fn",
    "n",
)


def _match_bracket_num_arg_end(text: str, arg_pos: int) -> int | None:
    """Match an optional sign, one or more ASCII digits, and a closing ']' linearly."""
    n = len(text)
    idx = arg_pos
    if idx < n and text[idx] in ("+", "-"):
        idx += 1
    digit_start = idx
    while idx < n and "0" <= text[idx] <= "9":
        idx += 1
    if idx == digit_start or idx >= n or text[idx] != "]":
        return None
    return idx + 1


def _match_bracket_csv_num_arg_end(
    text: str,
    arg_pos: int,
    *,
    min_args: int = 2,
    max_args: int = 4,
) -> int | None:
    """Match comma-separated signed int/float args terminated by ']' linearly."""
    n = len(text)
    idx = arg_pos
    count = 0
    while True:
        while idx < n and text[idx] in (" ", "\t"):
            idx += 1
        if idx < n and text[idx] in ("+", "-"):
            idx += 1
        digit_start = idx
        while idx < n and "0" <= text[idx] <= "9":
            idx += 1
        if idx < n and text[idx] == ".":
            frac_start = idx + 1
            idx += 1
            while idx < n and "0" <= text[idx] <= "9":
                idx += 1
            if idx == frac_start:
                return None
        if idx == digit_start:
            return None
        count += 1
        while idx < n and text[idx] in (" ", "\t"):
            idx += 1
        if idx >= n:
            return None
        if text[idx] == "]":
            return idx + 1 if min_args <= count <= max_args else None
        if text[idx] != "," or count >= max_args:
            return None
        idx += 1


def _match_js_template_expr(
    text: str,
    pos: int,
    *,
    max_len: int = 4096,
    dead_opens: set[int] | None = None,
    base_pos: int = 0,
    truncated: bool = False,
    tail_text: str | None = None,
    tail_base: int = 0,
    allow_fw_close: bool = False,
) -> EscapeToken | None:
    """Match balanced ${...} JS template expressions with quote-, comment-, and regex-aware scan."""
    if not text.startswith("${", pos):
        return None
    if dead_opens is not None and (base_pos + pos) in dead_opens:
        return None
    n = len(text)
    limit = min(n, pos + max_len)
    frames: list[tuple[str, int]] = [("expr", pos)]
    quote: str | None = None
    in_block_comment = False
    eff_prev_idx: int | None = None
    last_regex_end_idx = -1
    hit_eol_or_eof = False
    scan = pos + 2

    def _mark_dead_frames() -> None:
        if dead_opens is None:
            return
        for f_kind, f_pos in frames:
            if f_kind == "expr":
                dead_opens.add(base_pos + f_pos)
            elif f_kind == "brace" and f_pos > 0 and text[f_pos - 1] == "$":
                dead_opens.add(base_pos + f_pos - 1)

    def _mark_truncated_dead_frames() -> None:
        if dead_opens is None:
            return
        open_entries: list[tuple[int, int]] = []
        max_open = pos
        braces_needed = 0
        for f_kind, f_pos in reversed(frames):
            if f_kind not in ("expr", "brace"):
                continue
            braces_needed += 1
            if f_kind == "expr":
                open_pos = f_pos
            elif f_pos > 0 and text[f_pos - 1] == "$":
                open_pos = f_pos - 1
            else:
                continue
            max_open = max(max_open, open_pos)
            open_entries.append((open_pos, braces_needed))
        if not open_entries:
            return
        src = tail_text if tail_text is not None else text
        src_n = len(src)
        tail_pos = tail_base + limit
        tail_end = min(src_n, tail_base + max_open + max_len)
        nl_r = src.find("\r", tail_pos, tail_end)
        nl_n = src.find("\n", tail_pos, tail_end)
        if nl_r != -1:
            tail_end = min(tail_end, nl_r)
        if nl_n != -1:
            tail_end = min(tail_end, nl_n)
        rbrace_positions: list[int] = []
        cur_rb = tail_pos
        while len(rbrace_positions) < braces_needed and cur_rb < tail_end:
            rb_a = src.find("}", cur_rb, tail_end)
            rb_f = src.find("\uff5d", cur_rb, tail_end)
            if rb_a != -1 and rb_f != -1:
                nxt_rb = min(rb_a, rb_f)
            else:
                nxt_rb = rb_a if rb_a != -1 else rb_f
            if nxt_rb == -1:
                break
            rbrace_positions.append(nxt_rb - tail_base)
            cur_rb = nxt_rb + 1
        rb_count = len(rbrace_positions)
        for open_pos, need in open_entries:
            if need > rb_count or rbrace_positions[need - 1] >= open_pos + max_len:
                dead_opens.add(base_pos + open_pos)

    while scan < limit and frames:
        ch = text[scan]
        if ch in ("\r", "\n"):
            hit_eol_or_eof = True
            break
        if in_block_comment:
            if ch == "*" and scan + 1 < limit and text[scan + 1] == "/":
                in_block_comment = False
                scan += 2
                continue
            scan += 1
            continue
        if quote is not None:
            if ch == "\\":
                if scan + 1 >= limit or text[scan + 1] in ("\r", "\n"):
                    if (scan + 1 < limit and text[scan + 1] in ("\r", "\n")) or (
                        not truncated and scan + 1 >= n
                    ):
                        _mark_dead_frames()
                    elif truncated:
                        _mark_truncated_dead_frames()
                    return None
                scan += 2
                continue
            if ch == quote:
                quote = None
                eff_prev_idx = scan
            scan += 1
            continue
        top_kind = frames[-1][0]
        if top_kind == "template":
            if ch == "\\":
                if scan + 1 >= limit or text[scan + 1] in ("\r", "\n"):
                    if (scan + 1 < limit and text[scan + 1] in ("\r", "\n")) or (
                        not truncated and scan + 1 >= n
                    ):
                        _mark_dead_frames()
                    elif truncated:
                        _mark_truncated_dead_frames()
                    return None
                scan += 2
                continue
            if ch == "`":
                frames.pop()
                eff_prev_idx = scan
                scan += 1
                continue
            if ch == "$" and scan + 1 < limit and text[scan + 1] == "{":
                frames.append(("expr", scan))
                eff_prev_idx = scan + 1
                scan += 2
                continue
            scan += 1
            continue
        if ch == "/" and scan + 1 < limit:
            nxt = text[scan + 1]
            if nxt == "/":
                _mark_dead_frames()
                return None
            if nxt == "*":
                in_block_comment = True
                scan += 2
                continue
        if ch == "/" and _is_regex_slash_start(
            text,
            pos + 2,
            scan,
            eff_prev_idx=eff_prev_idx,
            prev_was_regex=(eff_prev_idx is not None and eff_prev_idx == last_regex_end_idx),
        ):
            reg_end = _scan_js_regex_end(text, scan, limit)
            if reg_end is None:
                if not truncated:
                    _mark_dead_frames()
                else:
                    _mark_truncated_dead_frames()
                return None
            eff_prev_idx = reg_end - 1
            last_regex_end_idx = reg_end - 1
            scan = reg_end
            continue
        if ch in ("'", '"'):
            quote = ch
        elif ch == "`":
            frames.append(("template", scan))
        elif ch == "{":
            frames.append(("brace", scan))
            eff_prev_idx = scan
        elif ch == "}":
            frames.pop()
            eff_prev_idx = scan
        elif not ch.isspace():
            eff_prev_idx = scan
        scan += 1
    if frames or quote is not None or in_block_comment:
        if hit_eol_or_eof or (not truncated and scan >= n and limit == n):
            _mark_dead_frames()
        elif truncated and scan == limit:
            _mark_truncated_dead_frames()
        return None
    inner = text[pos + 2 : scan - 1].strip()
    if not inner or _JS_TEMPLATE_NUMERIC_RE.match(inner):
        return None
    if _JS_TEMPLATE_IDENT_RE.search(inner) is None:
        return None
    raw = text[pos:scan]
    return EscapeToken(kind="ESCAPE_CORE", raw=raw, code_key=raw.lower())


def _find_line_end_cached(text: str, pos: int, close_cache: dict[str, int] | None) -> int:
    if close_cache is not None:
        cached_eol = close_cache.get("_eol", -1)
        if close_cache.get("_eol_start", 0) <= pos <= cached_eol:
            return cached_eol
    n = len(text)
    nl_r = text.find("\r", pos)
    nl_n = text.find("\n", pos)
    eol = n
    if nl_r != -1:
        eol = min(eol, nl_r)
    if nl_n != -1:
        eol = min(eol, nl_n)
    if close_cache is not None:
        close_cache["_eol_start"] = pos
        close_cache["_eol"] = eol
    return eol


def _match_js_template_expr_anywidth(
    text: str,
    pos: int,
    *,
    close_cache: dict[str, int] | None = None,
    dead_opens: set[int] | None = None,
) -> EscapeToken | None:
    """Match `${...}` or fullwidth/mixed `＄｛...｝` in O(n) amortized time."""
    n = len(text)
    if pos + 1 >= n:
        return None
    ch = text[pos]
    nxt = text[pos + 1]
    if ch not in ("$", "\uff04") or nxt not in ("{", "\uff5b"):
        return None
    if dead_opens is not None and pos in dead_opens:
        return None
    if close_cache is not None and pos < close_cache.get("${_no_close", -1):
        return None

    eol = _find_line_end_cached(text, pos, close_cache)
    search_start = pos + 2
    next_rbrace = -1
    if close_cache is not None:
        cached_rb = close_cache.get("${_next_rb", -2)
        cached_rb_eol = close_cache.get("${_next_rb_eol", -1)
        if cached_rb_eol == eol and (cached_rb == -1 or cached_rb >= search_start):
            next_rbrace = cached_rb
    if next_rbrace == -1 and (
        close_cache is None
        or close_cache.get("${_next_rb_eol", -1) != eol
        or close_cache.get("${_next_rb", -2) != -1
    ):
        rb_ascii = text.find("}", search_start, eol)
        rb_fw = text.find("\uff5d", search_start, eol)
        if rb_ascii != -1 and rb_fw != -1:
            next_rbrace = min(rb_ascii, rb_fw)
        else:
            next_rbrace = rb_ascii if rb_ascii != -1 else rb_fw
        if close_cache is not None:
            close_cache["${_next_rb"] = next_rbrace
            close_cache["${_next_rb_eol"] = eol

    if next_rbrace == -1:
        if close_cache is not None:
            close_cache["${_no_close"] = eol
        return None
    if next_rbrace >= pos + 4096:
        return None

    limit = min(eol, pos + 4096)
    if ch == "$" and nxt == "{":
        next_fw_rb = -2
        if close_cache is not None:
            cached_fw = close_cache.get("${_next_fw_rb", -2)
            cached_fw_eol = close_cache.get("${_next_fw_rb_eol", -1)
            if cached_fw_eol == eol and (cached_fw == -1 or cached_fw >= search_start):
                next_fw_rb = cached_fw
        if next_fw_rb == -2:
            next_fw_rb = text.find("\uff5d", search_start, eol)
            if close_cache is not None:
                close_cache["${_next_fw_rb"] = next_fw_rb
                close_cache["${_next_fw_rb_eol"] = eol
        has_fw_rbrace = next_fw_rb != -1 and next_fw_rb < limit
        tok = _match_js_template_expr(
            text,
            pos,
            dead_opens=None if has_fw_rbrace else dead_opens,
            truncated=(limit < eol),
        )
        if tok is not None:
            return tok
        # Fallback for mixed halfwidth opener `${` with fullwidth closer `｝` (or inner fullwidth).
        if not has_fw_rbrace:
            return None

    norm_slice = text[pos:limit].translate(_FULLWIDTH_ESCAPE_TRANS)
    norm_tok = _match_js_template_expr(
        norm_slice,
        0,
        dead_opens=dead_opens,
        base_pos=pos,
        truncated=(limit < eol),
        tail_text=text,
        tail_base=pos,
        allow_fw_close=True,
    )
    if norm_tok is None:
        return None
    return EscapeToken(
        kind=norm_tok.kind,
        raw=text[pos : pos + len(norm_tok.raw)],
        code_key=norm_tok.code_key,
    )


def _match_yanfly_angle_end(text: str, pos: int) -> int | None:
    """Match a Yanfly angle-bracket escape linearly without regex backtracking."""
    if pos >= len(text) or text[pos] != "\\":
        return None
    head = text[pos + 1 : pos + 5].lower()
    for pfx in _YANFLY_ANGLE_PREFIXES:
        if head.startswith(pfx) and len(head) > len(pfx) and head[len(pfx)] == "<":
            body_start = pos + 1 + len(pfx) + 1
            if body_start < len(text) and text[body_start] == "<":
                close = text.find(">>", body_start + 1)
                if close > body_start + 1:
                    seg = text[body_start:close]
                    if "\r" in seg or "\n" in seg:
                        return None
                    return close + 2
                return None
            close = text.find(">", body_start)
            if close > body_start:
                seg = text[body_start:close]
                if "\r" in seg or "\n" in seg:
                    return None
                return close + 1
            return None
    return None


def strip_trailing_ornaments(text: str) -> str:
    """Trim trailing ellipsis/tilde/note/middle-dot ornaments and preceding spaces in O(n) time."""
    cut = len(text)
    while cut > 0:
        scan = cut
        last = text[scan - 1]
        if last in ("…", "~", "♪"):
            scan -= 1
        elif last == ".":
            while scan > 0 and text[scan - 1] == ".":
                scan -= 1
            if cut - scan < 3:
                break
        elif last == "\u30fb":
            while scan > 0 and text[scan - 1] == "\u30fb":
                scan -= 1
            if cut - scan < 3:
                break
        else:
            break
        while scan > 0 and text[scan - 1].isspace():
            scan -= 1
        cut = scan
    return text[:cut]


def _match_bracket_code(
    text: str,
    pos: int,
    *,
    depth: int = 0,
    max_depth: int = 8,
) -> tuple[str, str, int] | None:
    """Iteratively match RPG Maker bracket escape codes in O(n) time."""
    if depth > max_depth:
        return None
    length = len(text)
    stack: list[tuple[str, int]] = []
    cur = pos

    while True:
        match = _BRACKET_PREFIX_RE.match(text, cur)
        if match is None:
            return None
        prefix = match.group(1).lower()
        arg_pos = match.end()
        if arg_pos >= length:
            return None

        end_pos: int | None = None
        if prefix in ("nw", "ruby", "rb", "r", "set", "str"):
            # Scan balanced brackets before nested-escape recursion so leading tags match.
            b_depth = 1
            scan = arg_pos
            while scan < length and b_depth > 0:
                ch = text[scan]
                if ch in ("\r", "\n"):
                    break
                if ch == "[":
                    b_depth += 1
                    if b_depth > max_depth + 1:
                        return None
                elif ch == "]":
                    b_depth -= 1
                scan += 1
            if b_depth == 0:
                end_pos = scan
        elif text[arg_pos] == "\\":
            if depth + len(stack) >= max_depth:
                return None
            stack.append((prefix, cur))
            cur = arg_pos
            continue
        else:
            num_end = _match_bracket_num_arg_end(text, arg_pos)
            if num_end is not None:
                end_pos = num_end
            elif prefix in ("ta", "align"):
                align_match = _BRACKET_ALIGN_WORD_ARG_RE.match(text, arg_pos)
                if align_match is not None:
                    end_pos = align_match.end()
            elif prefix in ("c", "oc", "rc", "pop"):
                csv_end = _match_bracket_csv_num_arg_end(text, arg_pos)
                if csv_end is not None:
                    end_pos = csv_end
                elif prefix in ("c", "oc"):
                    hex_match = _BRACKET_HEX_ARG_RE.match(text, arg_pos)
                    if hex_match is not None:
                        end_pos = hex_match.end()
                    else:
                        rgba_match = _BRACKET_RGBA_ARG_RE.match(text, arg_pos)
                        if rgba_match is not None:
                            end_pos = rgba_match.end()

        if end_pos is None:
            return None

        while stack:
            if end_pos < length and text[end_pos] in ("+", "-"):
                arith_end = _match_bracket_num_arg_end(text, end_pos)
                if arith_end is not None:
                    prefix, cur = stack.pop()
                    end_pos = arith_end
                    continue
            if end_pos >= length or text[end_pos] != "]":
                return None
            prefix, cur = stack.pop()
            end_pos += 1

        return prefix, text[cur:end_pos], end_pos


def _split_ruby_top_level(inner: str) -> tuple[str, str] | None:
    """Split ruby payload `base,yomi` at the first comma on bracket depth 0."""
    depth = 0
    for idx, ch in enumerate(inner):
        if ch in ("[", "\uff3b"):
            depth += 1
        elif ch in ("]", "\uff3d") and depth > 0:
            depth -= 1
        elif ch in (",", "\uff0c") and depth == 0:
            return inner[:idx], inner[idx + 1 :]
    return None


def strip_ruby_tags(text: str, *, _depth: int = 0) -> str:
    """Replace `\\ruby`/`\\RB`/`\\rb`/`\\r[base,yomi]` and `{base|yomi}` with base text."""
    if _depth > 8 or (
        "\\" not in text
        and "\uff3c" not in text
        and "\uffe5" not in text
        and "\u00a5" not in text
        and "{" not in text
        and "\uff5b" not in text
    ):
        return text
    out: list[str] = []
    pos = 0
    length = len(text)
    close_cache: dict[str, int] = {}
    dead_tpl_opens: set[int] = set()
    while pos < length:
        ch = text[pos]
        if ch in ("\\", "\uff3c", "\uffe5", "\u00a5"):
            if text.startswith(ch + ch, pos):
                out.append(ch + ch)
                pos += 2
                continue
            if pos + 1 < length and text[pos + 1] in ("{", "\uff5b"):
                fw_ruby_hit = _MPP_RUBY_FW_RE.match(text, pos + 1)
                if fw_ruby_hit is not None:
                    out.append(strip_ruby_tags(fw_ruby_hit.group(1), _depth=_depth + 1))
                    pos = fw_ruby_hit.end()
                    continue
            used_fw_fallback = False
            if ch == "\\":
                hit = _match_bracket_code(text, pos)
                if (
                    hit is None
                    and pos + 1 < length
                    and (not text[pos + 1].isascii() or text[pos + 1] in ("r", "R"))
                ):
                    slice_end = _find_fullwidth_escape_slice_end(
                        text, pos, close_cache=close_cache, brackets_only=True
                    )
                    if slice_end != -1:
                        cand_text = "\\" + text[pos + 1 : slice_end].translate(
                            _FULLWIDTH_ESCAPE_TRANS
                        )
                        if cand_text != text[pos:slice_end]:
                            hit = _match_bracket_code(cand_text, 0)
                            used_fw_fallback = hit is not None
            else:
                slice_end = _find_fullwidth_escape_slice_end(
                    text, pos, close_cache=close_cache, brackets_only=True
                )
                if slice_end == -1:
                    out.append(ch)
                    pos += 1
                    continue
                cand_text = "\\" + text[pos + 1 : slice_end].translate(_FULLWIDTH_ESCAPE_TRANS)
                hit = _match_bracket_code(cand_text, 0)
            if hit is not None:
                prefix, raw, end_pos = hit
                actual_raw = text[pos : pos + len(raw)]
                actual_end = pos + len(raw) if (ch != "\\" or used_fw_fallback) else end_pos
                if prefix in ("ruby", "rb", "r"):
                    bracket_idx = actual_raw.find("[")
                    if bracket_idx < 0:
                        bracket_idx = actual_raw.find("\uff3b")
                    if bracket_idx >= 0 and actual_raw.endswith(("]", "\uff3d")):
                        inner = actual_raw[bracket_idx + 1 : -1]
                        parts = _split_ruby_top_level(inner)
                        if parts is not None:
                            out.append(strip_ruby_tags(parts[0], _depth=_depth + 1))
                            pos = actual_end
                            continue
                out.append(actual_raw)
                pos = actual_end
                continue
        elif ch in ("$", "\uff04") and pos + 1 < length and text[pos + 1] in ("{", "\uff5b"):
            tpl_tok = _match_js_template_expr_anywidth(
                text,
                pos,
                close_cache=close_cache,
                dead_opens=dead_tpl_opens,
            )
            if tpl_tok is not None:
                out.append(tpl_tok.raw)
                pos += len(tpl_tok.raw)
                continue
        elif ch in ("{", "\uff5b") and not (pos > 0 and text[pos - 1] in ("$", "\uff04")):
            mpp_hit = _MPP_RUBY_FW_RE.match(text, pos)
            if mpp_hit is not None:
                out.append(strip_ruby_tags(mpp_hit.group(1), _depth=_depth + 1))
                pos = mpp_hit.end()
                continue
        out.append(ch)
        pos += 1
    return "".join(out)


def _classify_bracket_kind(prefix: str, raw: str) -> EscapeTokenKind:
    if prefix == "c":
        return "ESCAPE_COLOR"
    if "\\" in raw[1:]:
        return "ESCAPE_NESTED"
    if prefix in ("v", "n", "p", "i"):
        return "ESCAPE_CORE"
    return "ESCAPE_YANFLY"


def _normalize_custom_tags(custom_tags: Iterable[str]) -> frozenset[str]:
    if not custom_tags:
        return frozenset()
    out: set[str] = set()
    for tag in custom_tags:
        if not isinstance(tag, str):
            continue
        cleaned = tag.strip().lower()
        if (cleaned.startswith("<") and cleaned.endswith(">")) or (
            cleaned.startswith("[") and cleaned.endswith("]")
        ):
            cleaned = cleaned[1:-1].lstrip("/").strip()
        if cleaned and _CUSTOM_TAG_NAME_RE.fullmatch(cleaned):
            out.add(cleaned)
    return frozenset(out)


_FULLWIDTH_ESCAPE_TRANS = str.maketrans(
    "ＡＢＣＤＥＦＧＨＩＪＫＬＭＮＯＰＱＲＳＴＵＶＷＸＹＺ"
    "ａｂｃｄｅｆｇｈｉｊｋｌｍｎｏｐｑｒｓｔｕｖｗｘｙｚ"
    "０１２３４５６７８９［］＜＞｛｝！．｜＾＄＃",
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789[]<>{}!.|^$#",
)


_VALID_FW_ANGLE_PREFIXES: frozenset[str] = frozenset(_YANFLY_ANGLE_PREFIXES) | frozenset(
    {"fontchange", "hexcolor", "centerpicture", "changeface", "picture"}
)
_VALID_FW_BRACE_PREFIXES: frozenset[str] = frozenset(
    {"translate", "tl", "localize", "locale", "loc"}
)


def _find_cached_fw_closer(
    text: str,
    search_start: int,
    eol: int,
    *,
    cache_key: str,
    ascii_ch: str,
    fw_ch: str,
    close_cache: dict[str, int] | None,
) -> int:
    if close_cache is not None and close_cache.get(f"{cache_key}_eol", -1) == eol:
        cached = close_cache.get(cache_key, -2)
        if cached == -1 or cached >= search_start:
            return cached
    p_ascii = text.find(ascii_ch, search_start, eol)
    p_fw = text.find(fw_ch, search_start, eol)
    if p_ascii != -1 and p_fw != -1:
        found = min(p_ascii, p_fw)
    else:
        found = p_ascii if p_ascii != -1 else p_fw
    if close_cache is not None:
        close_cache[f"{cache_key}_eol"] = eol
        close_cache[cache_key] = found
    return found


def _find_cached_fw_double_gt(
    text: str,
    search_start: int,
    eol: int,
    close_cache: dict[str, int] | None,
) -> int:
    if close_cache is not None and close_cache.get("<<_eol", -1) == eol:
        cached = close_cache.get("<<_next", -2)
        if cached == -1 or cached >= search_start:
            return cached
    cur = search_start
    found = -1
    while cur + 1 < eol:
        c = text[cur]
        if c in (">", "\uff1e") and text[cur + 1] in (">", "\uff1e"):
            found = cur
            break
        cur += 1
    if close_cache is not None:
        close_cache["<<_eol"] = eol
        close_cache["<<_next"] = found
    return found


def _find_fullwidth_escape_slice_end(
    text: str,
    pos: int,
    *,
    close_cache: dict[str, int] | None = None,
    brackets_only: bool = False,
) -> int:
    """Bound fullwidth escape slicing so delimited codes >128 chars match in O(n) time."""
    n = len(text)
    scan = pos + 1
    while scan < n and scan - (pos + 1) < 20:
        ch = text[scan].translate(_FULLWIDTH_ESCAPE_TRANS)
        if not (ch.isascii() and ch.isalnum()):
            break
        scan += 1
    if scan < n and scan > pos + 1:
        opener = text[scan].translate(_FULLWIDTH_ESCAPE_TRANS)
        if brackets_only and opener != "[":
            return -1
        if opener == "[":
            if close_cache is not None and scan < close_cache.get("[", -1):
                return -1
            b_depth = 1
            saw_close = False
            cur = scan + 1
            while cur < n and b_depth > 0:
                c = text[cur].translate(_FULLWIDTH_ESCAPE_TRANS)
                if c in ("\r", "\n"):
                    if close_cache is not None and not saw_close:
                        close_cache["["] = cur
                    return -1
                if c == "[":
                    b_depth += 1
                    if b_depth > 9:
                        return -1
                elif c == "]":
                    saw_close = True
                    b_depth -= 1
                cur += 1
            if b_depth == 0:
                return cur
            if close_cache is not None and not saw_close:
                close_cache["["] = n
            return -1
        if opener == "<":
            prefix_norm = text[pos + 1 : scan].translate(_FULLWIDTH_ESCAPE_TRANS).lower()
            if prefix_norm not in _VALID_FW_ANGLE_PREFIXES:
                return -1
            eol = _find_line_end_cached(text, scan, close_cache)
            if scan + 1 < eol and text[scan + 1].translate(_FULLWIDTH_ESCAPE_TRANS) == "<":
                if close_cache is not None and scan < close_cache.get("<<", -1):
                    return -1
                found = _find_cached_fw_double_gt(text, scan + 2, eol, close_cache)
                if found == -1:
                    if close_cache is not None:
                        close_cache["<<"] = eol
                    return -1
                return found + 2
            if close_cache is not None and scan < close_cache.get("<", -1):
                return -1
            found = _find_cached_fw_closer(
                text,
                scan + 1,
                eol,
                cache_key="<_next",
                ascii_ch=">",
                fw_ch="\uff1e",
                close_cache=close_cache,
            )
            if found == -1:
                if close_cache is not None:
                    close_cache["<"] = eol
                return -1
            return found + 1
        if opener == "{":
            prefix_norm = text[pos + 1 : scan].translate(_FULLWIDTH_ESCAPE_TRANS).lower()
            if prefix_norm not in _VALID_FW_BRACE_PREFIXES:
                return -1
            if close_cache is not None and scan < close_cache.get("{", -1):
                return -1
            eol = _find_line_end_cached(text, scan, close_cache)
            found = _find_cached_fw_closer(
                text,
                scan + 1,
                eol,
                cache_key="{_next",
                ascii_ch="}",
                fw_ch="\uff5d",
                close_cache=close_cache,
            )
            if found == -1:
                if close_cache is not None:
                    close_cache["{"] = eol
                return -1
            return found + 1
    return min(n, pos + 128)


def _match_escape_at(
    text: str,
    pos: int,
    *,
    custom_tag_set: frozenset[str] = frozenset(),
    enable_mz_slug_macros: bool = True,
    close_cache: dict[str, int] | None = None,
    dead_tpl_opens: set[int] | None = None,
) -> EscapeToken | None:
    ch = text[pos]
    if ch in ("$", "\uff04"):
        return _match_js_template_expr_anywidth(
            text,
            pos,
            close_cache=close_cache,
            dead_opens=dead_tpl_opens,
        )
    if ch in ("\uff3c", "\uffe5", "\u00a5"):
        if ch == "\u00a5" and (
            pos + 1 >= len(text) or text[pos + 1].isdigit() or text[pos + 1].isspace()
        ):
            return None
        if text.startswith(ch + ch, pos):
            return EscapeToken(kind="ESCAPE_LITERAL", raw=ch + ch, code_key="\\\\")
        if pos + 1 < len(text) and text[pos + 1] in ("{", "\uff5b"):
            fw_ruby_hit = _MPP_RUBY_FW_RE.match(text, pos + 1)
            if fw_ruby_hit is not None:
                raw = text[pos : fw_ruby_hit.end()]
                norm_key = fw_ruby_hit.group(0).translate(_FULLWIDTH_ESCAPE_TRANS).lower()
                return EscapeToken(kind="ESCAPE_YANFLY", raw=raw, code_key=norm_key)
        slice_end = _find_fullwidth_escape_slice_end(text, pos, close_cache=close_cache)
        if slice_end == -1:
            return None
        norm_slice = "\\" + text[pos + 1 : slice_end].translate(_FULLWIDTH_ESCAPE_TRANS)
        norm_tok = _match_escape_at(
            norm_slice,
            0,
            custom_tag_set=custom_tag_set,
            enable_mz_slug_macros=enable_mz_slug_macros,
        )
        if norm_tok is None:
            return None
        return EscapeToken(
            kind=norm_tok.kind,
            raw=text[pos : pos + len(norm_tok.raw)],
            code_key=norm_tok.code_key,
        )

    if ch == "\\":
        if text.startswith("\\\\", pos):
            return EscapeToken(kind="ESCAPE_LITERAL", raw="\\\\", code_key="\\\\")

        for core_re in (_VISUMZ_CORE_BRACKET_RE, _VISUMZ_CORE_WORD_RE, _LOCALIZE_BRACE_RE):
            core_hit = core_re.match(text, pos)
            if core_hit is not None:
                raw = core_hit.group(0)
                return EscapeToken(kind="ESCAPE_CORE", raw=raw, code_key=raw.lower())

        for yanfly_re in (
            _VISUMZ_ANGLE_RE,
            _VISUMZ_STYLE_BRACKET_RE,
            _VISUMZ_WORD_FLAG_RE,
            _PLUGIN_WORD_FLAG_RE,
        ):
            yanfly_hit = yanfly_re.match(text, pos)
            if yanfly_hit is not None:
                raw = yanfly_hit.group(0)
                code_key = (
                    raw.translate(_FULLWIDTH_ESCAPE_TRANS).lower()
                    if raw[:9].lower() == "\\hexcolor"
                    else raw.lower()
                )
                return EscapeToken(kind="ESCAPE_YANFLY", raw=raw, code_key=code_key)

        angle_end = _match_yanfly_angle_end(text, pos)
        if angle_end is not None:
            raw = text[pos:angle_end]
            return EscapeToken(kind="ESCAPE_YANFLY", raw=raw, code_key=raw.lower())

        bracket_hit = _match_bracket_code(text, pos)
        if bracket_hit is not None:
            prefix, raw, _ = bracket_hit
            return EscapeToken(
                kind=_classify_bracket_kind(prefix, raw),
                raw=raw,
                code_key=raw.lower(),
            )

        flag_match = _YANFLY_FLAG_RE.match(text, pos)
        if flag_match is not None:
            raw = flag_match.group(0)
            return EscapeToken(kind="ESCAPE_YANFLY", raw=raw, code_key=raw.lower())

        bare_color_match = _BARE_COLOR_RESET_RE.match(text, pos)
        if bare_color_match is not None:
            raw = bare_color_match.group(0)
            return EscapeToken(kind="ESCAPE_COLOR", raw=raw, code_key="\\c")

        if pos + 1 < len(text):
            nxt = text[pos + 1]
            raw = text[pos : pos + 2]
            if nxt in ("g", "G"):
                if (
                    pos + 2 >= len(text)
                    or not (
                        (text[pos + 2].isascii() and text[pos + 2].isalpha())
                        or text[pos + 2] == "_"
                    )
                    or _G_CLITIC_SUFFIX_RE.match(text, pos + 2) is not None
                ):
                    return EscapeToken(kind="ESCAPE_CORE", raw=raw, code_key=raw.lower())
            elif nxt == "$":
                return EscapeToken(kind="ESCAPE_CORE", raw=raw, code_key=raw.lower())
            if nxt in (".", "|", "!"):
                return EscapeToken(kind="ESCAPE_YANFLY", raw=raw, code_key=raw)
            if nxt in (">", "<"):
                return EscapeToken(kind="ESCAPE_WAIT_PAIR", raw=raw, code_key=raw)
            if nxt == "^":
                return EscapeToken(kind="ESCAPE_CARET", raw=raw, code_key=raw)
            if nxt in ("{", "\uff5b"):
                fw_ruby_hit = _MPP_RUBY_FW_RE.match(text, pos + 1)
                if fw_ruby_hit is not None:
                    raw = text[pos : fw_ruby_hit.end()]
                    norm_key = fw_ruby_hit.group(0).translate(_FULLWIDTH_ESCAPE_TRANS).lower()
                    return EscapeToken(kind="ESCAPE_YANFLY", raw=raw, code_key=norm_key)
            if nxt in ("{", "}"):
                return EscapeToken(kind="ESCAPE_SIZE", raw=raw, code_key=raw)
            if not nxt.isascii() or nxt in ("r", "R", "c", "C", "o", "O", "h", "H"):
                slice_end = _find_fullwidth_escape_slice_end(text, pos, close_cache=close_cache)
                if slice_end != -1:
                    norm_slice = "\\" + text[pos + 1 : slice_end].translate(_FULLWIDTH_ESCAPE_TRANS)
                    if norm_slice != text[pos:slice_end]:
                        norm_tok = _match_escape_at(
                            norm_slice,
                            0,
                            custom_tag_set=custom_tag_set,
                            enable_mz_slug_macros=enable_mz_slug_macros,
                        )
                        if norm_tok is not None:
                            return EscapeToken(
                                kind=norm_tok.kind,
                                raw=text[pos : pos + len(norm_tok.raw)],
                                code_key=norm_tok.code_key,
                            )
        return None

    if ch == "<":
        for tag_re in (_HTML_LAYOUT_RE, _VISUMZ_ANGLE_TAG_RE):
            html_match = tag_re.match(text, pos)
            if html_match is not None:
                raw = html_match.group(0)
                return EscapeToken(kind="ESCAPE_YANFLY", raw=raw, code_key=raw.lower())
        if custom_tag_set:
            custom_match = _CUSTOM_ANGLE_TAG_RE.match(text, pos)
            if custom_match is not None and custom_match.group(2).lower() in custom_tag_set:
                raw = custom_match.group(0)
                return EscapeToken(kind="ESCAPE_YANFLY", raw=raw, code_key=raw.lower())
        return None

    if ch == "%":
        printf_match = _PRINTF_RE.match(text, pos)
        if printf_match is not None:
            raw = printf_match.group(0)
            return EscapeToken(kind="ESCAPE_PRINTF", raw=raw, code_key=raw)
        return None

    if ch == "[":
        if custom_tag_set:
            custom_b_match = _CUSTOM_BRACKET_TAG_RE.match(text, pos)
            if custom_b_match is not None:
                is_closing = custom_b_match.group(1) == "/"
                tag_name = custom_b_match.group(2).lower()
                if tag_name in custom_tag_set and (
                    is_closing or tag_name not in _CUSTOM_BRACKET_UI_GUARD_WORDS
                ):
                    raw = custom_b_match.group(0)
                    return EscapeToken(kind="ESCAPE_YANFLY", raw=raw, code_key=raw.lower())
        if enable_mz_slug_macros:
            slug_match = _MZ_SLUG_MACRO_RE.match(text, pos)
            if slug_match is not None:
                if pos >= 2:
                    scan = pos - 1
                    while scan >= 0 and text[scan].isalpha() and (pos - scan) <= 6:
                        scan -= 1
                    if (
                        scan >= 0
                        and text[scan] == "\\"
                        and text[scan + 1 : pos].lower() in _BROKEN_BRACKET_PREFIXES
                    ):
                        bs_start = scan
                        while bs_start > 0 and text[bs_start - 1] == "\\":
                            bs_start -= 1
                        if (scan - bs_start + 1) % 2 == 1:
                            return None
                slug = slug_match.group(1)
                if slug in _CUSTOM_BRACKET_UI_GUARD_WORDS:
                    end_pos = slug_match.end()
                    is_chained = (pos > 0 and text[pos - 1] == "]") or (
                        _MZ_SLUG_MACRO_RE.match(text, end_pos) is not None
                    )
                    if not is_chained:
                        return None
                raw = slug_match.group(0)
                return EscapeToken(kind="ESCAPE_CORE", raw=raw, code_key=raw)
        return None

    if ch in ("{", "\uff5b"):
        mpp_ruby_match = _MPP_RUBY_FW_RE.match(text, pos)
        if mpp_ruby_match is not None:
            raw = mpp_ruby_match.group(0)
            norm_key = raw.translate(_FULLWIDTH_ESCAPE_TRANS).lower()
            return EscapeToken(kind="ESCAPE_YANFLY", raw=raw, code_key=norm_key)
        return None

    return None


def _skip_js_quote(text: str, pos: int, *, _depth: int = 0) -> int:
    """Skip a JS quoted string literal starting at `pos`, returning index after closing quote."""
    quote = text[pos]
    pos += 1
    length = len(text)
    while pos < length:
        ch = text[pos]
        if ch == "\\":
            pos += 3 if text.startswith("\r\n", pos + 1) else 2
            continue
        if quote in ("'", '"') and ch in ("\r", "\n"):
            return pos
        if quote == "`" and _depth < 8 and text.startswith("${", pos):
            pos += 2
            brace_depth = 1
            while pos < length and brace_depth > 0:
                inner_ch = text[pos]
                if inner_ch in ("'", '"', "`"):
                    pos = _skip_js_quote(text, pos, _depth=_depth + 1)
                    continue
                if inner_ch == "{":
                    brace_depth += 1
                elif inner_ch == "}":
                    brace_depth -= 1
                pos += 1
            continue
        if ch == quote:
            return pos + 1
        pos += 1
    return length


_JS_QUOTE_PREFIX_KEYWORDS: frozenset[str] = frozenset(
    {
        "return",
        "case",
        "throw",
        "typeof",
        "void",
        "delete",
        "in",
        "of",
        "instanceof",
        "new",
        "else",
        "yield",
        "await",
    }
)


def _record_dead_quote_range(
    dead_quote_eol: dict[str, tuple[int, int]],
    quote: str,
    fail_start: int,
    fail_end: int,
) -> None:
    prev = dead_quote_eol.get(quote)
    if prev is not None and prev[1] == fail_end:
        dead_quote_eol[quote] = (min(prev[0], fail_start), fail_end)
    else:
        dead_quote_eol[quote] = (fail_start, fail_end)


def _skip_js_quote_closed(
    text: str,
    pos: int,
    dead_quote_eol: dict[str, tuple[int, int]],
    *,
    dead_state: dict[str, int] | None = None,
    dead_bt_starts: set[int] | None = None,
    _depth: int = 0,
) -> int | None:
    """Skip a closed JS quoted string starting at `pos`, or return None if unclosed."""
    del _depth
    quote = text[pos]
    dead_range = dead_quote_eol.get(quote)
    if dead_range is not None and dead_range[0] <= pos < dead_range[1]:
        return None
    if quote == "`" and dead_bt_starts is not None and pos in dead_bt_starts:
        return None
    length = len(text)
    if quote in ("'", '"'):
        cur = pos + 1
        while cur < length:
            ch = text[cur]
            if ch == "\\":
                cur += 3 if text.startswith("\r\n", cur + 1) else 2
                continue
            if ch in ("\r", "\n"):
                _record_dead_quote_range(dead_quote_eol, quote, pos, cur)
                return None
            if ch == quote:
                return cur + 1
            cur += 1
        _record_dead_quote_range(dead_quote_eol, quote, pos, length)
        return None

    eff_dead_state = dead_state if dead_state is not None else {}
    bt_stack: list[list[Any]] = [[pos, False]]
    expr_stack: list[list[Any]] = []
    cur = pos + 1
    while bt_stack and cur < length:
        if len(expr_stack) < len(bt_stack):
            ch = text[cur]
            if ch == "\\":
                cur += 3 if text.startswith("\r\n", cur + 1) else 2
                continue
            if ch == "$" and cur + 1 < length and text[cur + 1] == "{":
                bt_stack[-1][1] = True
                expr_stack.append([cur + 2, None, -1, 1])
                cur += 2
                continue
            if ch == "`":
                bt_stack.pop()
                cur += 1
                if not bt_stack:
                    return cur
                expr_stack[-1][1] = cur - 1
                continue
            cur += 1
            continue

        es = expr_stack[-1]
        inner_ch = text[cur]
        if inner_ch in ("'", '"'):
            q_dead = dead_quote_eol.get(inner_ch)
            if q_dead is not None and q_dead[0] <= cur < q_dead[1]:
                es[1] = cur
                cur += 1
                continue
            q_scan = cur + 1
            q_closed = -1
            while q_scan < length:
                qc = text[q_scan]
                if qc == "\\":
                    q_scan += 3 if text.startswith("\r\n", q_scan + 1) else 2
                    continue
                if qc in ("\r", "\n"):
                    _record_dead_quote_range(dead_quote_eol, inner_ch, cur, q_scan)
                    break
                if qc == inner_ch:
                    q_closed = q_scan + 1
                    break
                q_scan += 1
            else:
                _record_dead_quote_range(dead_quote_eol, inner_ch, cur, length)
            if q_closed != -1:
                es[1] = q_closed - 1
                cur = q_closed
                continue
            es[1] = cur
            cur += 1
            continue
        if inner_ch == "`":
            bt_dead = dead_quote_eol.get("`")
            if (bt_dead is not None and bt_dead[0] <= cur < bt_dead[1]) or (
                dead_bt_starts is not None and cur in dead_bt_starts
            ):
                es[1] = cur
                cur += 1
                continue
            bt_stack.append([cur, False])
            cur += 1
            continue
        if inner_ch == "/":
            skipped = _skip_js_comment_or_regex_in_paren(
                text,
                cur,
                es[0],
                length,
                es[1],
                eff_dead_state,
                prev_was_regex=(es[1] is not None and es[1] == es[2]),
            )
            if skipped is not None:
                cur, es[1], was_rx = skipped
                if was_rx and es[1] is not None:
                    es[2] = es[1]
                continue
        if inner_ch == "{":
            es[3] += 1
            es[1] = cur
        elif inner_ch == "}":
            es[3] -= 1
            if es[3] == 0:
                expr_stack.pop()
                cur += 1
                continue
            es[1] = cur
        elif not inner_ch.isspace():
            es[1] = cur
        cur += 1

    if len(bt_stack) == 1 and not bt_stack[0][1]:
        _record_dead_quote_range(dead_quote_eol, "`", pos, length)
    elif dead_bt_starts is not None:
        for bt_pos, _ in bt_stack:
            dead_bt_starts.add(bt_pos)
    return None


def _is_word_internal_apostrophe(text: str, pos: int) -> bool:
    """Return True for prose contractions (e.g. Don't, Player's), not JS string openers."""
    if pos <= 0 or text[pos] != "'" or not text[pos - 1].isalnum():
        return False
    end = pos
    start = end - 1
    while start >= 0 and (text[start].isalnum() or text[start] in ("_", "$")):
        start -= 1
    if start >= 0 and text[start] == ".":
        return False
    return text[start + 1 : end] not in _JS_QUOTE_PREFIX_KEYWORDS


def _skip_js_comment_or_regex_in_paren(
    text: str,
    scan: int,
    start_floor: int,
    length: int,
    eff_prev_idx: int | None,
    dead_state: dict[str, int],
    *,
    prev_was_regex: bool = False,
) -> tuple[int, int | None, bool] | None:
    """Skip JS `/*...*/`, `//...`, or `/.../` at `scan`; return `(next_pos, eff_prev, was_rx)`."""
    if text[scan] != "/":
        return None
    if scan + 1 < length:
        nxt = text[scan + 1]
        if nxt == "*":
            bc_dead_from = dead_state.get("block_comment", -1)
            if bc_dead_from != -1 and scan >= bc_dead_from:
                return None
            end_c = text.find("*/", scan + 2)
            if end_c == -1:
                dead_state["block_comment"] = (
                    scan if bc_dead_from == -1 else min(bc_dead_from, scan)
                )
                return None
            return end_c + 2, eff_prev_idx, False
        if nxt == "/":
            nl_r = text.find("\r", scan + 2)
            nl_n = text.find("\n", scan + 2)
            end_l = length
            if nl_r != -1:
                end_l = min(end_l, nl_r)
            if nl_n != -1:
                end_l = min(end_l, nl_n)
            return end_l, eff_prev_idx, False
    if _is_regex_slash_start(
        text,
        start_floor,
        scan,
        eff_prev_idx=eff_prev_idx,
        prev_was_regex=prev_was_regex,
    ):
        reg_end = _scan_js_regex_end(text, scan, length, dead_state=dead_state)
        if reg_end is not None:
            return reg_end, reg_end - 1, True
    return None


class _ChoiceDirectiveScanner:
    """Linear-time, directive-local scanner for MPP_ChoiceEX `if(...)`/`en(...)`."""

    __slots__ = (
        "_dead_bt_starts",
        "_dead_quote_eol",
        "_dead_state",
        "_glued_done",
        "_glued_match",
        "_length",
        "_paren_map",
        "_strong_done",
        "_strong_match",
        "_text",
        "_unclosed",
    )

    def __init__(self, text: str) -> None:
        self._text = text
        self._length = len(text)
        self._paren_map: dict[int, int] = {}
        self._unclosed: set[int] = set()
        self._dead_quote_eol: dict[str, tuple[int, int]] = {}
        self._dead_bt_starts: set[int] = set()
        self._dead_state: dict[str, int] = {}
        self._glued_match: re.Match[str] | None = None
        self._glued_done = False
        self._strong_match: re.Match[str] | None = None
        self._strong_done = False

    def _find_close_end(self, open_pos: int) -> int | None:
        cached = self._paren_map.get(open_pos)
        if cached is not None:
            return cached
        if open_pos in self._unclosed:
            return None
        text = self._text
        length = self._length
        paren_map = self._paren_map
        dead_q = self._dead_quote_eol
        dead_bt = self._dead_bt_starts
        dead_state = self._dead_state
        paren_stack: list[int] = [open_pos]
        eff_prev_idx: int | None = None
        last_regex_end_idx = -1
        scan = open_pos + 1
        while scan < length and paren_stack:
            ch = text[scan]
            if ch in ("'", '"', "`"):
                if _is_word_internal_apostrophe(text, scan):
                    eff_prev_idx = scan
                    scan += 1
                    continue
                q_end = _skip_js_quote_closed(
                    text, scan, dead_q, dead_state=dead_state, dead_bt_starts=dead_bt
                )
                if q_end is not None:
                    eff_prev_idx = q_end - 1
                    scan = q_end
                    continue
                eff_prev_idx = scan
                scan += 1
                continue
            if ch == "/":
                skipped = _skip_js_comment_or_regex_in_paren(
                    text,
                    scan,
                    open_pos + 1,
                    length,
                    eff_prev_idx,
                    dead_state,
                    prev_was_regex=(
                        eff_prev_idx is not None and eff_prev_idx == last_regex_end_idx
                    ),
                )
                if skipped is not None:
                    scan, eff_prev_idx, was_rx = skipped
                    if was_rx and eff_prev_idx is not None:
                        last_regex_end_idx = eff_prev_idx
                    continue
            if ch == "(":
                paren_stack.append(scan)
                eff_prev_idx = scan
            elif ch == ")":
                paren_map[paren_stack.pop()] = scan + 1
                eff_prev_idx = scan
            elif not ch.isspace():
                eff_prev_idx = scan
            scan += 1
        if paren_stack:
            self._unclosed.update(paren_stack)
        return paren_map.get(open_pos)

    def _has_cond(self, inner_start: int, inner_end: int, *, glued_left: bool) -> bool:
        if glued_left:
            if self._glued_done:
                return False
            m = self._glued_match
            if m is None or m.start() < inner_start:
                m = _JS_COND_GLUED_RE.search(self._text, inner_start)
                self._glued_match = m
                if m is None:
                    self._glued_done = True
                    return False
            return m.end() <= inner_end
        if not self._strong_done:
            m = self._strong_match
            if m is None or m.start() < inner_start:
                m = _JS_COND_STRONG_CORE_RE.search(self._text, inner_start)
                self._strong_match = m
                if m is None:
                    self._strong_done = True
            if m is not None and m.end() <= inner_end:
                return True
        return _JS_COND_LITERAL_RE.fullmatch(self._text, inner_start, inner_end) is not None

    def match_at(self, pos: int) -> tuple[str, int] | None:
        if not self._text.startswith(("if(", "en("), pos):
            return None
        end_pos = self._find_close_end(pos + 2)
        if end_pos is None:
            return None
        glued_left = pos > 0 and self._text[pos - 1].isalnum()
        if not self._has_cond(pos + 3, end_pos - 1, glued_left=glued_left):
            return None
        return self._text[pos:end_pos], end_pos


def _build_js_paren_map(text: str) -> dict[int, int]:
    """Precompute quote-, comment-, and regex-aware balanced `(` -> `)` end indices in O(n)."""
    open_to_close: dict[int, int] = {}
    paren_stack: list[int] = []
    dead_q: dict[str, tuple[int, int]] = {}
    dead_bt: set[int] = set()
    dead_state: dict[str, int] = {}
    eff_prev_idx: int | None = None
    last_regex_end_idx = -1
    scan = 0
    length = len(text)
    while scan < length:
        ch = text[scan]
        if ch in ("'", '"', "`"):
            if _is_word_internal_apostrophe(text, scan):
                eff_prev_idx = scan
                scan += 1
                continue
            q_end = _skip_js_quote_closed(
                text, scan, dead_q, dead_state=dead_state, dead_bt_starts=dead_bt
            )
            if q_end is not None:
                eff_prev_idx = q_end - 1
                scan = q_end
                continue
            eff_prev_idx = scan
            scan += 1
            continue
        if ch == "/":
            skipped = _skip_js_comment_or_regex_in_paren(
                text,
                scan,
                0,
                length,
                eff_prev_idx,
                dead_state,
                prev_was_regex=(eff_prev_idx is not None and eff_prev_idx == last_regex_end_idx),
            )
            if skipped is not None:
                scan, eff_prev_idx, was_rx = skipped
                if was_rx and eff_prev_idx is not None:
                    last_regex_end_idx = eff_prev_idx
                continue
        if ch == "(":
            paren_stack.append(scan)
            eff_prev_idx = scan
        elif ch == ")" and paren_stack:
            open_to_close[paren_stack.pop()] = scan + 1
            eff_prev_idx = scan
        elif not ch.isspace():
            eff_prev_idx = scan
        scan += 1
    return open_to_close


def _scan_balanced_paren(text: str, open_paren_pos: int) -> int | None:
    """Return exclusive end index after matching `)` for `(`, or None if unbalanced."""
    if open_paren_pos < 0 or open_paren_pos >= len(text) or text[open_paren_pos] != "(":
        return None
    dead_q: dict[str, tuple[int, int]] = {}
    dead_bt: set[int] = set()
    dead_state: dict[str, int] = {}
    eff_prev_idx: int | None = None
    last_regex_end_idx = -1
    scan = open_paren_pos + 1
    depth = 1
    length = len(text)
    while scan < length and depth > 0:
        ch = text[scan]
        if ch in ("'", '"', "`"):
            if _is_word_internal_apostrophe(text, scan):
                eff_prev_idx = scan
                scan += 1
                continue
            q_end = _skip_js_quote_closed(
                text, scan, dead_q, dead_state=dead_state, dead_bt_starts=dead_bt
            )
            if q_end is not None:
                eff_prev_idx = q_end - 1
                scan = q_end
                continue
            eff_prev_idx = scan
            scan += 1
            continue
        if ch == "/":
            skipped = _skip_js_comment_or_regex_in_paren(
                text,
                scan,
                open_paren_pos + 1,
                length,
                eff_prev_idx,
                dead_state,
                prev_was_regex=(eff_prev_idx is not None and eff_prev_idx == last_regex_end_idx),
            )
            if skipped is not None:
                scan, eff_prev_idx, was_rx = skipped
                if was_rx and eff_prev_idx is not None:
                    last_regex_end_idx = eff_prev_idx
                continue
        if ch == "(":
            depth += 1
            eff_prev_idx = scan
        elif ch == ")":
            depth -= 1
            eff_prev_idx = scan
        elif not ch.isspace():
            eff_prev_idx = scan
        scan += 1
    return scan if depth == 0 else None


def match_choice_directive_at(
    text: str,
    pos: int,
    *,
    _end_pos: int | None = None,
) -> tuple[str, int] | None:
    """Match a case-sensitive MPP_ChoiceEX `if(...)`/`en(...)` directive at `pos`."""
    if not text.startswith(("if(", "en("), pos):
        return None
    end_pos = _scan_balanced_paren(text, pos + 2) if _end_pos is None else _end_pos
    if end_pos is None:
        return None
    inner_start = pos + 3
    inner_end = end_pos - 1
    glued_left = pos > 0 and text[pos - 1].isalnum()
    if glued_left:
        if _JS_COND_GLUED_RE.search(text, inner_start, inner_end) is None:
            return None
    elif (
        _JS_COND_STRONG_CORE_RE.search(text, inner_start, inner_end) is None
        and _JS_COND_LITERAL_RE.fullmatch(text, inner_start, inner_end) is None
    ):
        return None
    return text[pos:end_pos], end_pos


_TOKENIZE_CACHE_MAX_LEN = 1024


def _tokenize_mv_escapes_impl(
    text: str,
    custom_tag_set: frozenset[str],
    enable_mz_slug_macros: bool,
) -> tuple[EscapeToken, ...]:
    tokens: list[EscapeToken] = []
    text_buf: list[str] = []
    pos = 0
    length = len(text)
    search_trigger = _TOKEN_TRIGGER_RE.search
    choice_scanner: _ChoiceDirectiveScanner | None = None
    close_cache: dict[str, int] = {}
    dead_tpl_opens: set[int] = set()

    while pos < length:
        m = search_trigger(text, pos)
        if m is None:
            if not tokens and not text_buf and pos == 0:
                return (EscapeToken(kind="TEXT", raw=text),)
            text_buf.append(text[pos:])
            break
        m_start = m.start()
        if m_start > pos:
            text_buf.append(text[pos:m_start])
        ch = text[m_start]
        if ch in ("\\", "\uff3c", "\uffe5", "\u00a5", "<", "%", "[", "{", "\uff5b", "$", "\uff04"):
            matched = _match_escape_at(
                text,
                m_start,
                custom_tag_set=custom_tag_set,
                enable_mz_slug_macros=enable_mz_slug_macros,
                close_cache=close_cache,
                dead_tpl_opens=dead_tpl_opens,
            )
            if matched is not None:
                if text_buf:
                    tokens.append(EscapeToken(kind="TEXT", raw="".join(text_buf)))
                    text_buf.clear()
                tokens.append(matched)
                pos = m_start + len(matched.raw)
                continue
        else:
            if choice_scanner is None:
                choice_scanner = _ChoiceDirectiveScanner(text)
            cond_hit = choice_scanner.match_at(m_start)
            if cond_hit is not None:
                raw, end_pos = cond_hit
                if text_buf:
                    tokens.append(EscapeToken(kind="TEXT", raw="".join(text_buf)))
                    text_buf.clear()
                tokens.append(EscapeToken(kind="ESCAPE_CHOICE_COND", raw=raw, code_key=raw))
                pos = end_pos
                continue
        text_buf.append(ch)
        pos = m_start + 1

    if text_buf:
        tokens.append(EscapeToken(kind="TEXT", raw="".join(text_buf)))

    return tuple(tokens)


@lru_cache(maxsize=4096)
def _tokenize_mv_escapes_cached(
    text: str,
    custom_tag_set: frozenset[str],
    enable_mz_slug_macros: bool,
) -> tuple[EscapeToken, ...]:
    return _tokenize_mv_escapes_impl(text, custom_tag_set, enable_mz_slug_macros)


def tokenize_mv_escapes(
    text: str,
    *,
    custom_tags: Iterable[str] = (),
    enable_mz_slug_macros: bool = True,
) -> tuple[EscapeToken, ...]:
    """Tokenize MV core, nested, printf, choice-cond, and Yanfly escape codes."""
    if not text:
        return ()
    custom_tag_set = _normalize_custom_tags(custom_tags)
    if len(text) <= _TOKENIZE_CACHE_MAX_LEN:
        return _tokenize_mv_escapes_cached(text, custom_tag_set, enable_mz_slug_macros)
    return _tokenize_mv_escapes_impl(text, custom_tag_set, enable_mz_slug_macros)


def _sentence_case_segment(segment: str, capitalize_start: bool) -> tuple[str, bool]:
    """Convert an ALL-CAPS prose segment to sentence case while preserving stat acronyms."""
    parts = _ACRONYM_SPLIT_RE.split(segment)
    out: list[str] = []
    need_cap = capitalize_start

    for idx, part in enumerate(parts):
        if idx % 2 == 1:
            out.append(part)
            need_cap = False
            continue

        chars = list(part.lower())
        for pos, ch in enumerate(chars):
            if ch.isalpha():
                if need_cap:
                    chars[pos] = ch.upper()
                    need_cap = False
            elif ch in (".", "!", "?", "…"):
                need_cap = True
        out.append("".join(chars))

    return "".join(out), need_cap


def _slice_tokens_range(
    tokens: Sequence[EscapeToken],
    start: int,
    end: int,
) -> list[EscapeToken]:
    """Slice tokens by character offsets [start, end) in their joined raw text."""
    if start >= end or not tokens:
        return []
    out: list[EscapeToken] = []
    pos = 0
    for tok in tokens:
        tok_len = len(tok.raw)
        tok_end = pos + tok_len
        if tok_end <= start:
            pos = tok_end
            continue
        if pos >= end:
            break
        if pos >= start and tok_end <= end:
            out.append(tok)
        else:
            s = max(0, start - pos)
            e = min(tok_len, end - pos)
            if e > s:
                out.append(EscapeToken(kind=tok.kind, raw=tok.raw[s:e], code_key=tok.code_key))
        pos = tok_end
    return out


def _normalize_all_caps(
    text: str,
    *,
    source_lang: str = "en",
    tokens: Sequence[EscapeToken] | None = None,
) -> tuple[str, bool]:
    # Fullwidth Latin uppercase inside JA text must not force ALL CAPS on the ID output.
    if source_lang == "ja":
        return text, False
    resolved_tokens = tokens if tokens is not None else tokenize_mv_escapes(text)
    plain_text = "".join(t.raw for t in resolved_tokens if t.kind == "TEXT")
    prose_without_acronyms = _ACRONYM_SPLIT_RE.sub("", plain_text)
    upper_count = sum(1 for ch in prose_without_acronyms if ch.isupper())
    lower_count = sum(1 for ch in prose_without_acronyms if ch.islower())

    if upper_count <= 3 or lower_count > 0:
        return text, False

    out: list[str] = []
    need_cap = True
    for tok in resolved_tokens:
        if tok.kind == "TEXT":
            converted, need_cap = _sentence_case_segment(tok.raw, need_cap)
            out.append(converted)
        else:
            out.append(tok.raw)
    return "".join(out), True


def _split_tokens_by_sentence(tokens: Sequence[EscapeToken]) -> list[list[EscapeToken]]:
    """Group tokens into sentences, splitting only within TEXT spans (never inside escapes)."""
    sentences: list[list[EscapeToken]] = [[]]
    for tok in tokens:
        if tok.kind != "TEXT":
            sentences[-1].append(tok)
            continue

        parts = _SENTENCE_SPLIT_RE.split(tok.raw)
        for idx in range(0, len(parts), 2):
            body_part = parts[idx]
            delim_part = parts[idx + 1] if idx + 1 < len(parts) else ""
            if body_part or delim_part:
                sentences[-1].append(EscapeToken(kind="TEXT", raw=body_part + delim_part))
            if delim_part:
                sentences.append([])

    if len(sentences) > 1 and not sentences[-1]:
        sentences.pop()
    return sentences


def _strip_stutters(
    text: str,
    *,
    tokens: Sequence[EscapeToken] | None = None,
) -> tuple[str, tuple[StutterMarker, ...]]:
    if "-" not in text:
        return text, ()
    resolved_tokens = tokens if tokens is not None else tokenize_mv_escapes(text)
    sentences = _split_tokens_by_sentence(resolved_tokens)
    rebuilt: list[str] = []
    markers: list[StutterMarker] = []

    for s_idx, sent_tokens in enumerate(sentences):
        word_counter = 0
        for tok in sent_tokens:
            if tok.kind != "TEXT":
                rebuilt.append(tok.raw)
                continue
            if "-" not in tok.raw:
                rebuilt.append(tok.raw)
                continue

            last = 0
            out_chunks: list[str] = []
            for word_match in _HYPHEN_WORD_RE.finditer(tok.raw):
                stutter_match = _STUTTER_RE.fullmatch(word_match.group(1))
                if stutter_match is not None:
                    first, rest = stutter_match.group(1), stutter_match.group(2)
                    markers.append(
                        StutterMarker(
                            sentence_index=s_idx,
                            word_index=word_counter,
                            upper_initial=first.isupper(),
                        )
                    )
                    out_chunks.append(tok.raw[last : word_match.start()])
                    out_chunks.append(f"{first}{rest}")
                    last = word_match.end()
                word_counter += 1

            out_chunks.append(tok.raw[last:])
            rebuilt.append("".join(out_chunks))

    return "".join(rebuilt), tuple(markers)


def _apply_stutter_to_word(word: str, upper_initial: bool) -> str:
    if not word:
        return word
    keep_upper = upper_initial or word[0].isupper()
    lead = word[0].upper() if keep_upper else word[0].lower()
    return f"{lead}-{word.lower()}"


def _restore_stutters(text: str, markers: tuple[StutterMarker, ...]) -> str:
    if not markers:
        return text

    sentences = _split_tokens_by_sentence(tokenize_mv_escapes(text))
    by_sentence: dict[int, list[StutterMarker]] = {}
    for marker in markers:
        by_sentence.setdefault(marker.sentence_index, []).append(marker)

    rebuilt: list[str] = []
    for s_idx, sent_tokens in enumerate(sentences):
        sent_markers = by_sentence.get(s_idx)
        if not sent_markers:
            rebuilt.extend(t.raw for t in sent_tokens)
            continue

        word_positions: list[tuple[int, int, int, str]] = []
        for t_idx, tok in enumerate(sent_tokens):
            if tok.kind != "TEXT":
                continue
            for m in _HYPHEN_WORD_RE.finditer(tok.raw):
                word_positions.append((t_idx, m.start(), m.end(), m.group(1)))

        if not word_positions:
            rebuilt.extend(t.raw for t in sent_tokens)
            continue

        replacements: dict[tuple[int, int], tuple[int, str]] = {}
        used_word_slots: set[int] = set()
        for marker in sent_markers:
            slot = min(marker.word_index, len(word_positions) - 1)
            while slot in used_word_slots and slot + 1 < len(word_positions):
                slot += 1
            if slot in used_word_slots:
                continue
            used_word_slots.add(slot)
            t_idx, start, end, word = word_positions[slot]
            replacements[(t_idx, start)] = (
                end,
                _apply_stutter_to_word(word, marker.upper_initial),
            )

        for t_idx, tok in enumerate(sent_tokens):
            if tok.kind != "TEXT":
                rebuilt.append(tok.raw)
                continue
            token_edits = [
                (start, end, rep)
                for (et_idx, start), (end, rep) in replacements.items()
                if et_idx == t_idx
            ]
            if not token_edits:
                rebuilt.append(tok.raw)
                continue
            token_edits.sort()
            last = 0
            for start, end, rep in token_edits:
                rebuilt.append(tok.raw[last:start])
                rebuilt.append(rep)
                last = end
            rebuilt.append(tok.raw[last:])

    return "".join(rebuilt)


restore_stutters = _restore_stutters


_BRACKET_TITLE_PREFIX_WORDS: frozenset[str] = frozenset(
    {"mr", "mrs", "ms", "dr", "prof", "doctor", "sir", "lady", "lord"}
)
_SCROLL_STANDALONE_HONORIFIC_RE = re.compile(
    r"^(?:(?:Mr|Mrs|Ms|Dr|Prof)\.|Doctor|Sir)[ \t]+"
    r"[A-Z][A-Za-z0-9'’._-]*(?:[ \t]+[A-Z][A-Za-z0-9'’._-]*)?[ \t]*,?[ \t]*$"
)
_SCROLL_CREDIT_HANDLE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9'’._-]{1,24}$")
_SCROLL_PROSE_BLOCK_WORDS: frozenset[str] = frozenset(
    {
        "the",
        "a",
        "an",
        "and",
        "or",
        "but",
        "in",
        "on",
        "at",
        "to",
        "for",
        "of",
        "by",
        "with",
        "from",
        "into",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "special",
        "thanks",
        "music",
        "story",
        "art",
        "design",
        "director",
        "producer",
        "staff",
        "credits",
        "cast",
        "team",
        "end",
        "chapter",
        "prologue",
        "epilogue",
        "act",
        "hello",
        "hi",
        "hey",
        "sorry",
        "please",
        "wait",
        "yes",
        "no",
        "well",
        "look",
        "listen",
        "stop",
        "run",
        "help",
        "bye",
        "goodbye",
    }
)


_JP_SCROLL_CREDIT_LABELS: tuple[str, ...] = (
    "スペシャルサンクス",
    "効果音",
    "企画",
    "制作",
    "音楽",
    "素材",
    "協力",
)
_JP_SCROLL_CREDIT_LABEL_RE = re.compile(
    r"^(?:" + "|".join(re.escape(lbl) for lbl in _JP_SCROLL_CREDIT_LABELS) + r")(?:\s|[:：]|$)"
)


def _is_scroll_credit_line(text: str) -> bool:
    plain = "".join(t.raw for t in tokenize_mv_escapes(text) if t.kind == "TEXT").strip()
    if not plain:
        return False
    if not plain.endswith(("。", "！", "？", ".", "!", "?", "…")):
        if len(plain) <= 32 and plain.endswith("様"):
            return True
        if _JP_SCROLL_CREDIT_LABEL_RE.match(plain) is not None:
            return True
    if _SCROLL_STANDALONE_HONORIFIC_RE.fullmatch(plain) is not None:
        m = _HONORIFIC_PROPER_NOUN_RE.search(plain)
        if m is None:
            return False
        return not _is_honorific_prose_stopword(m.group(1))

    if "," not in plain or plain.rstrip().endswith((".", "!", "?", "…")):
        return False
    segments = [seg.strip() for seg in plain.split(",") if seg.strip()]
    if len(segments) < 2:
        return False
    has_credit_marker = plain.rstrip().endswith(",") or len(segments) >= 3
    for seg in segments:
        if _SCROLL_STANDALONE_HONORIFIC_RE.fullmatch(seg) is not None:
            m = _HONORIFIC_PROPER_NOUN_RE.search(seg)
            if m is None or _is_honorific_prose_stopword(m.group(1)):
                return False
            has_credit_marker = True
            continue
        if _SCROLL_CREDIT_HANDLE_RE.fullmatch(seg) is None:
            return False
        if seg.islower() or seg.lower() in _SCROLL_PROSE_BLOCK_WORDS or is_common_english_term(seg):
            return False
        if any(ch.isdigit() or ch == "_" for ch in seg) or re.search(r"[a-z][A-Z]", seg):
            has_credit_marker = True
    return has_credit_marker


def _is_scroll_credit_honorific_items(
    items: Sequence[tuple[bool, EscapeToken | str]],
) -> bool:
    plain = "".join(
        payload.raw
        for is_term, payload in items
        if not is_term and isinstance(payload, EscapeToken) and payload.kind == "TEXT"
    ).strip()
    if not plain or _HONORIFIC_PROPER_NOUN_RE.search(plain) is None:
        return False
    rem = _HONORIFIC_PROPER_NOUN_RE.sub(" ", plain).strip()
    if not rem:
        return True
    if rem.endswith((".", "!", "?", "…")):
        return False
    rem_words = _ALPHA_APOS_WORD_RE.findall(rem)
    return len(rem_words) <= 2


def _extract_bracket_speaker_prefix(text: str) -> tuple[str, str]:
    match = _BRACKET_SPEAKER_PREFIX_RE.match(text)
    if match is None:
        return "", ""
    rest = text[match.end() :]
    rest_plain = "".join(t.raw for t in tokenize_mv_escapes(rest) if t.kind == "TEXT")
    if not rest.strip() or (
        not re.search(r"[A-Za-z]", rest_plain) and re.search(r"\d", rest_plain)
    ):
        return "", ""

    label = " ".join(match.group("label").split())
    if label.startswith("?"):
        return match.group(0), label

    raw_words = [w.rstrip(".") for w in label.split()]
    words = [w.lower() for w in raw_words if w]
    if not words:
        return "", ""
    if any(w in _INLINE_SPEAKER_BLOCKLIST for w in words):
        return "", ""
    if len(words) == 1:
        if words[0] in _COMMON_NON_NAME_WORDS:
            return "", ""
    else:
        non_title_words = [
            w for idx, w in enumerate(words) if not (idx == 0 and w in _BRACKET_TITLE_PREFIX_WORDS)
        ]
        if not non_title_words or any(w in _COMMON_NON_NAME_WORDS for w in non_title_words):
            return "", ""
    return match.group(0), label


def extract_inline_speaker_prefix(text: str) -> tuple[str, str]:
    """Extract MV inline speaker prefix (`Name: `, `[ NAME ] `, `???: `, `\\n[1]: `)."""
    match = _INLINE_SPEAKER_PREFIX_RE.match(text)
    if match is None:
        return _extract_bracket_speaker_prefix(text)
    rest = text[match.end() :]
    if not rest.strip():
        return "", ""

    label = match.group("label").strip()
    if "/" in label:
        return "", ""
    if not label.startswith("?") and not label.startswith("\\"):
        norm_label = label.lower().replace(".", "")
        raw_words = [w.rstrip(".") for w in label.split()]
        words = [w.lower() for w in raw_words]
        if len(words) > 4 and any(
            phrase in norm_label
            for phrase in ("needed to", "required to", "used to", "press ", "hold ", "click ")
        ):
            return "", ""
        has_single_suffix = len(raw_words) >= 2 and (
            raw_words[-1].isdigit() or (len(raw_words[-1]) == 1 and raw_words[-1].isupper())
        )
        base_words = words[:-1] if has_single_suffix else words
        if (
            norm_label in _INLINE_SPEAKER_BLOCKLIST
            or (words and all(w in _INLINE_SPEAKER_BLOCKLIST for w in words))
            or (base_words and all(w in _INLINE_SPEAKER_BLOCKLIST for w in base_words))
        ):
            return "", ""

    return match.group(0), label


def strip_inline_speaker_for_check(
    text: str,
    *,
    expected_prefix: str = "",
) -> tuple[str, str]:
    """Strip inline speaker prefix, including trailing-colon stubs when expected."""
    sp_prefix, _ = extract_inline_speaker_prefix(text)
    if sp_prefix:
        return sp_prefix, text[len(sp_prefix) :]
    if expected_prefix:
        stripped_exp = expected_prefix.rstrip()
        if text == stripped_exp or text.startswith(expected_prefix):
            return stripped_exp, text[len(stripped_exp) :].lstrip()
        if text.rstrip().endswith(":"):
            stub_prefix, _ = extract_inline_speaker_prefix(f"{text} x")
            if stub_prefix:
                return text, ""
    return "", text


_JA_INLINE_SPEAKER_ROLE_MAP: dict[str, str] = {
    "王様": "Raja",
    "国王": "Raja",
    "女王": "Ratu",
    "王女": "Putri",
    "王子": "Pangeran",
    "兵士": "Prajurit",
    "衛兵": "Penjaga",
    "村人": "Penduduk",
    "町人": "Warga",
    "店主": "Pemilik Toko",
    "店員": "Penjaga Toko",
    "長老": "Tetua",
    "神父": "Pendeta",
    "巫女": "Miko",
    "勇者": "Pahlawan",
    "魔王": "Raja Iblis",
    "魔女": "Penyihir",
    "医者": "Dokter",
    "先生": "Guru",
    "少年": "Anak Laki-laki",
    "少女": "Gadis",
    "老人": "Kakek",
    "老婆": "Nenek",
    "謎の声": "Suara Misterius",
    "王": "Raja",
    "姫": "Putri",
    "男": "Pria",
    "女": "Wanita",
    "声": "Suara",
}
_JA_INLINE_ROLE_PREFIX_RE = re.compile(
    r"^(?P<label>"
    + "|".join(re.escape(k) for k in sorted(_JA_INLINE_SPEAKER_ROLE_MAP, key=len, reverse=True))
    + r")(?=「)"
)
_JA_SINGLE_KATA_SPEAKER_RE = re.compile(r"^([\u30a1-\u30f6])(?=「)")


def _normalize_for_translation_with_tokens(
    text: str,
    *,
    bucket: UnitBucket = "DIALOGUE",
    custom_tags: Iterable[str] = (),
    source_lang: str = "en",
    strip_ruby: bool = True,
    precomputed_tokens: Sequence[EscapeToken] | None = None,
    enable_mz_slug_macros: bool = True,
) -> tuple[NormalizationState, Sequence[EscapeToken] | None]:
    """Filter non-translatable noise and return (state, reusable_body_tokens_or_None)."""
    work_source = strip_ruby_tags(text) if (source_lang == "ja" and strip_ruby) else text
    tokens = (
        precomputed_tokens
        if precomputed_tokens is not None
        else tokenize_mv_escapes(
            work_source,
            custom_tags=custom_tags,
            enable_mz_slug_macros=enable_mz_slug_macros,
        )
    )
    plain = "".join(t.raw for t in tokens if t.kind == "TEXT")
    if not has_translatable_script(plain, source_lang):
        return (
            NormalizationState(
                original_text=text,
                normalized_body="",
                skip_translation=True,
            ),
            None,
        )

    lead_len = len(work_source) - len(work_source.lstrip(" \t\r\n"))
    leading_spaces = work_source[:lead_len]
    stripped = work_source[lead_len:]
    trail_len = len(stripped) - len(stripped.rstrip(" \t\r\n"))
    trailing_spaces = stripped[len(stripped) - trail_len :] if trail_len else ""
    work = stripped[: len(stripped) - trail_len] if trail_len else stripped
    body_start = lead_len
    body_end = len(work_source) - trail_len

    if bucket == "SCROLL" and _is_scroll_credit_line(work):
        return (
            NormalizationState(
                original_text=text,
                normalized_body="",
                skip_translation=True,
            ),
            None,
        )

    leading_namebox = ""
    leading_namebox_space = ""
    namebox_match = _LEADING_NAMEBOX_RE.match(work)
    if namebox_match is None and work.startswith("\u3000"):
        fw_len = len(work) - len(work.lstrip("\u3000"))
        fw_nb_match = _LEADING_NAMEBOX_RE.match(work[fw_len:])
        if fw_nb_match is not None:
            leading_spaces += work[:fw_len]
            work = work[fw_len:]
            body_start += fw_len
            namebox_match = fw_nb_match
    if namebox_match is not None:
        leading_namebox = namebox_match.group(0)
        work = work[len(leading_namebox) :]
        body_start += len(leading_namebox)
        ws_len = len(work) - len(work.lstrip(" \t"))
        if ws_len > 0:
            leading_namebox_space = work[:ws_len]
            work = work[ws_len:]
            body_start += ws_len

    leading_speaker_prefix = ""
    if bucket == "DIALOGUE":
        raw_sp_prefix, _ = extract_inline_speaker_prefix(work)
        if not raw_sp_prefix and source_lang == "ja":
            ja_role_match = _JA_INLINE_ROLE_PREFIX_RE.match(work)
            if ja_role_match is not None:
                ja_label = ja_role_match.group("label")
                leading_speaker_prefix = f"{_JA_INLINE_SPEAKER_ROLE_MAP[ja_label]}: "
                work = work[len(ja_label) :]
                body_start += len(ja_label)
            elif not leading_speaker_prefix:
                single_kata_match = _JA_SINGLE_KATA_SPEAKER_RE.match(work)
                if single_kata_match is not None:
                    from lokarpg.l10n.ja_id.romanize import romanize_kana

                    romaji = (romanize_kana(single_kata_match.group(1)) or "").strip()
                    if romaji:
                        leading_speaker_prefix = f"{romaji.capitalize()}: "
                        work = work[1:]
                        body_start += 1
        if raw_sp_prefix:
            leading_speaker_prefix = raw_sp_prefix
            work = work[len(leading_speaker_prefix) :]
            body_start += len(leading_speaker_prefix)
            rem_tokens = _slice_tokens_range(tokens, body_start, body_end)
            rem_plain = "".join(t.raw for t in rem_tokens if t.kind == "TEXT")
            if not has_translatable_script(rem_plain, source_lang):
                return (
                    NormalizationState(
                        original_text=text,
                        normalized_body="",
                        skip_translation=True,
                    ),
                    None,
                )

    work_tokens = _slice_tokens_range(tokens, body_start, body_end)
    trailing_caret = ""
    if work_tokens and work_tokens[-1].kind == "ESCAPE_CARET":
        trailing_caret = work_tokens[-1].raw
        raw_prefix = work[: -len(trailing_caret)]
        # Preserve optional spaces right before trailing \^ inside trailing_caret.
        trimmed_prefix = raw_prefix.rstrip()
        trailing_caret = raw_prefix[len(trimmed_prefix) :] + trailing_caret
        work = trimmed_prefix
        body_end -= len(trailing_caret)
        work_tokens = _slice_tokens_range(tokens, body_start, body_end)

    outer_bracket_open = ""
    outer_bracket_close = ""
    if (
        source_lang == "ja"
        and len(work) >= 3
        and work[0] == "【"
        and work[-1] == "】"
        and "【" not in work[1:-1]
        and "】" not in work[1:-1]
    ):
        outer_bracket_open = "["
        outer_bracket_close = "]"
        work = work[1:-1]
        body_start += 1
        body_end -= 1
        work_tokens = _slice_tokens_range(tokens, body_start, body_end)

    leading_ornaments = ""
    lead_orn_match = _LEADING_ORNAMENTS_RE.match(work)
    if lead_orn_match is not None:
        leading_ornaments = lead_orn_match.group(1)
        work = work[len(leading_ornaments) :]
        body_start += len(leading_ornaments)

    trailing_ornaments = ""
    stripped_trailing = strip_trailing_ornaments(work)
    if len(stripped_trailing) != len(work):
        trailing_ornaments = work[len(stripped_trailing) :]
        work = stripped_trailing
        body_end -= len(trailing_ornaments)

    if outer_bracket_open or outer_bracket_close:
        leading_ornaments = outer_bracket_open + leading_ornaments
        trailing_ornaments = trailing_ornaments + outer_bracket_close

    if leading_ornaments or trailing_ornaments:
        work_tokens = _slice_tokens_range(tokens, body_start, body_end)

    work, was_all_caps = _normalize_all_caps(
        work,
        source_lang=source_lang,
        tokens=work_tokens,
    )
    work, stutters = _strip_stutters(
        work,
        tokens=None if was_all_caps else work_tokens,
    )
    reusable_tokens = work_tokens if (not was_all_caps and not stutters) else None

    return (
        NormalizationState(
            original_text=text,
            normalized_body=work,
            skip_translation=False,
            leading_spaces=leading_spaces,
            trailing_spaces=trailing_spaces,
            leading_namebox=leading_namebox,
            leading_namebox_space=leading_namebox_space,
            leading_speaker_prefix=leading_speaker_prefix,
            leading_ornaments=leading_ornaments,
            trailing_ornaments=trailing_ornaments,
            trailing_caret=trailing_caret,
            was_all_caps=was_all_caps,
            stutters=stutters,
        ),
        reusable_tokens,
    )


def normalize_for_translation(
    text: str,
    *,
    bucket: UnitBucket = "DIALOGUE",
    custom_tags: Iterable[str] = (),
    source_lang: str = "en",
    strip_ruby: bool = True,
    _precomputed_tokens: Sequence[EscapeToken] | None = None,
    enable_mz_slug_macros: bool = True,
) -> NormalizationState:
    """Filter non-translatable noise and strip outer metadata, ALL CAPS, and stutters."""
    state, _ = _normalize_for_translation_with_tokens(
        text,
        bucket=bucket,
        custom_tags=custom_tags,
        source_lang=source_lang,
        strip_ruby=strip_ruby,
        precomputed_tokens=_precomputed_tokens,
        enable_mz_slug_macros=enable_mz_slug_macros,
    )
    return state


_CLOSING_ORNAMENT_ESCAPES: frozenset[str] = frozenset(
    {"\\c", "\\c[0]", "\\fi", "\\fb", "\\fr", "\\resetcolor", "\\resetfont", "\\}"}
)


def _split_trailing_closers_for_ornament(text: str) -> tuple[str, str]:
    """Peel outer closing quotes, brackets, and closing MV escapes before dot deduplication."""
    tokens = list(tokenize_mv_escapes(text))
    closers: list[str] = []
    while tokens:
        last = tokens[-1]
        if last.kind != "TEXT":
            if last.code_key in _CLOSING_ORNAMENT_ESCAPES:
                closers.append(last.raw)
                tokens.pop()
                continue
            break
        raw = last.raw
        idx = len(raw)
        while idx > 0 and raw[idx - 1] in " \t\"'”’»)]":
            idx -= 1
        if idx < len(raw):
            closers.append(raw[idx:])
            if idx == 0:
                tokens.pop()
                continue
            tokens[-1] = EscapeToken(kind="TEXT", raw=raw[:idx])
        break
    return "".join(t.raw for t in tokens), "".join(reversed(closers))


_JA_MV_BATTLE_PARTICLE_START_RE = re.compile(r"^[はをのに]")


def needs_ja_mv_battle_leading_space(
    source_text: str,
    *,
    bucket: UnitBucket,
    source_lang: str,
) -> bool:
    """Return True for MV JA BATTLE_LOG templates without leading %1 starting with a particle."""
    if source_lang != "ja" or bucket != "BATTLE_LOG":
        return False
    stripped = source_text.lstrip(" \t")
    return (
        bool(stripped)
        and not stripped.startswith("%1")
        and _JA_MV_BATTLE_PARTICLE_START_RE.match(stripped) is not None
    )


def restore_normalization(
    translated_body: str,
    state: NormalizationState,
    *,
    postedit_fn: Callable[[str], str] | None = None,
    preserve_leading_space: bool = False,
) -> str:
    """Re-apply postedit, stutters, ALL CAPS, ornaments, speaker, namebox, caret, and spaces."""
    if state.skip_translation:
        return state.original_text

    body = postedit_fn(translated_body) if postedit_fn is not None else translated_body
    body = _restore_stutters(body, state.stutters)
    if state.was_all_caps:
        tokens = tokenize_mv_escapes(body)
        body = "".join(t.raw.upper() if t.kind == "TEXT" else t.raw for t in tokens)

    # Deduplicate overlapping ellipsis ornaments added by MT or post-editing.
    if state.leading_ornaments and state.leading_ornaments.rstrip().endswith(
        ("...", "…", "\u30fb\u30fb\u30fb")
    ):
        body = _LEADING_DOT_ORNAMENT_RE.sub("", body)
    trailing_ornaments = state.trailing_ornaments
    if trailing_ornaments and trailing_ornaments.lstrip().startswith((".", "…", "\u30fb")):
        trailing_ornaments = trailing_ornaments.lstrip(" \t")
        norm_core, _ = _split_trailing_closers_for_ornament(state.normalized_body)
        body_core, body_closers = _split_trailing_closers_for_ornament(body)
        if not norm_core.endswith(("..", "…", "\u30fb\u30fb")) or (
            bool(body_closers) and body_core.rstrip().endswith(("..", "…", "\u30fb\u30fb"))
        ):
            body_core = _TRAILING_DOT_ORNAMENT_RE.sub("", body_core)
        if trailing_ornaments.startswith((".", "…", "\u30fb")) and not norm_core.endswith("."):
            body_core = _TRAILING_SINGLE_DOT_RE.sub("", body_core)
        body = f"{body_core}{body_closers}"

    # Strip spurious MT-added leading spaces when source has no leading slot keeping them,
    # or when a leading slot already owns the boundary whitespace.
    if (
        preserve_leading_space
        and not state.leading_spaces
        and not state.leading_namebox_space
        and not state.leading_speaker_prefix
        and not state.leading_ornaments
    ):
        trimmed = body.lstrip(" \t")
        if trimmed and not trimmed.startswith(("\n", "\r")):
            body = f" {trimmed}"
    elif (
        (
            not state.leading_namebox_space
            and not state.leading_speaker_prefix
            and not state.leading_ornaments
        )
        or state.leading_namebox_space.endswith((" ", "\t"))
        or state.leading_speaker_prefix.endswith((" ", "\t"))
        or state.leading_ornaments.endswith((" ", "\t"))
        or (bool(state.leading_ornaments) and state.leading_spaces.endswith((" ", "\t")))
    ):
        body = body.lstrip(" \t")
    rest = (
        f"{state.leading_speaker_prefix}"
        f"{state.leading_ornaments}"
        f"{body}"
        f"{trailing_ornaments}"
        f"{state.trailing_caret}"
        f"{state.trailing_spaces}"
    )
    namebox_gap = (
        ""
        if state.leading_namebox_space and rest.startswith((" ", "\t"))
        else state.leading_namebox_space
    )
    if not state.leading_namebox and state.leading_spaces.endswith((" ", "\t")):
        if namebox_gap.startswith((" ", "\t")):
            namebox_gap = namebox_gap.lstrip(" \t")
        if not namebox_gap and rest.startswith((" ", "\t")):
            rest = rest.lstrip(" \t")
    return f"{state.leading_spaces}{state.leading_namebox}{namebox_gap}{rest}"


def collect_shield_terms(database: DatabaseTerms) -> tuple[str, ...]:
    """Collect protected database terms (excluding Actors and common words) sorted longest-first."""
    terms: set[str] = set()
    for table in SHIELD_TERM_TABLES:
        for term in database.terms_by_table.get(table, ()):
            for expanded in expand_conjunction_shield_terms(term, allow_common=False):
                terms.add(expanded)
    return tuple(sorted(terms, key=lambda t: (-len(t), t)))


def collect_actor_shield_terms(database: DatabaseTerms) -> tuple[str, ...]:
    """Collect non-generic Actor names from database sorted longest-first."""
    terms: set[str] = set()
    for term in database.terms_by_table.get("Actors", ()):
        for expanded in expand_conjunction_shield_terms(term, allow_common=False):
            terms.add(expanded)
    return tuple(sorted(terms, key=lambda t: (-len(t), t)))


def _is_expressive_vocalization_token(tok: str) -> bool:
    if len(tok) > 64 or (tok.isupper() and len(tok) <= 2):
        return False
    return _EXPRESSIVE_VOCALIZATION_RE.fullmatch(tok) is not None


def _is_asterisk_sfx_block(inner: str) -> bool:
    if not inner or inner[0].isspace() or inner[-1].isspace():
        return False
    if any(ch.isdigit() or (ch.isalpha() and not ch.isascii()) for ch in inner):
        return False
    words = _ASTERISK_SFX_WORD_RE.findall(inner)
    if not words:
        return False
    stems = {w.lower() for w in words}
    if len(stems) > 2 or (stems & _ASTERISK_SFX_STOPWORDS):
        return False
    if all(_is_expressive_vocalization_token(w) for w in words):
        return True
    if stems.issubset(_ASTERISK_SFX_STEMS):
        return True
    return len(words) >= 2 and len(stems) == 1


def strip_asterisk_sfx(text: str) -> tuple[str, bool]:
    """Strip valid `*...*` SFX blocks and return `(cleaned_text, had_sfx)`."""
    if "*" not in text:
        return text, False
    had_sfx = False

    def _repl(match: re.Match[str]) -> str:
        nonlocal had_sfx
        if _is_asterisk_sfx_block(match.group(1)):
            had_sfx = True
            return " "
        return match.group(0)

    return _ASTERISK_SFX_CANDIDATE_RE.sub(_repl, text), had_sfx


def is_expressive_vocalization(text: str) -> bool:
    """Return True when prose (after speaker/stutter/escape strip) is solely vocalizations."""
    work = text.lstrip()
    nb_match = _LEADING_NAMEBOX_RE.match(work)
    if nb_match is not None:
        work = work[len(nb_match.group(0)) :].lstrip(" \t")
    sp_prefix, _ = extract_inline_speaker_prefix(work)
    if sp_prefix:
        work = work[len(sp_prefix) :]
    plain = "".join(tok.raw for tok in tokenize_mv_escapes(work) if tok.kind == "TEXT")
    if any(ch.isdigit() or (ch.isalpha() and not ch.isascii()) for ch in plain):
        return False
    plain = _EXPRESSIVE_STUTTER_STRIP_RE.sub("", plain)
    plain, has_sfx = strip_asterisk_sfx(plain)
    if has_sfx and "*" in plain:
        return False
    words = _ALPHA_APOS_WORD_RE.findall(plain)
    if not words:
        return has_sfx
    return all(_is_expressive_vocalization_token(w) for w in words)


def _is_honorific_prose_stopword(captured: str) -> bool:
    if _HONORIFIC_CONTRACTION_RE.fullmatch(captured):
        return True
    first_word = captured.split()[0].lower()
    if first_word in _HONORIFIC_PROSE_STOPWORDS:
        return True
    if "'" in first_word or "’" in first_word:
        stem, suffix = re.split(r"['’]", first_word, maxsplit=1)
        if stem in _HONORIFIC_PROSE_STOPWORDS and suffix in {"m", "re", "ve", "d", "ll"}:
            return True
    return False


def _protect_honorific_proper_nouns(
    items: Sequence[tuple[bool, EscapeToken | str]],
    *,
    case_insensitive: bool = False,
    protect_full_honorific: bool = False,
) -> list[tuple[bool, EscapeToken | str]]:
    pattern = _HONORIFIC_PROPER_NOUN_CI_RE if case_insensitive else _HONORIFIC_PROPER_NOUN_RE
    out: list[tuple[bool, EscapeToken | str]] = []
    for is_term, payload in items:
        if is_term:
            out.append((is_term, payload))
            continue
        assert isinstance(payload, EscapeToken)
        if payload.kind != "TEXT":
            out.append((is_term, payload))
            continue
        last = 0
        for match in pattern.finditer(payload.raw):
            captured = match.group(1)
            if _is_honorific_prose_stopword(captured):
                continue
            if case_insensitive:
                low = captured.lower()
                if (
                    low in _COMMON_NON_NAME_WORDS
                    or low in _INLINE_SPEAKER_BLOCKLIST
                    or is_common_english_term(captured)
                ):
                    continue
            span_idx = 0 if protect_full_honorific else 1
            tail_start, tail_end = match.span(span_idx)
            if tail_start > last:
                out.append((False, EscapeToken(kind="TEXT", raw=payload.raw[last:tail_start])))
            out.append((True, match.group(span_idx)))
            last = tail_end
        if last < len(payload.raw):
            out.append((False, EscapeToken(kind="TEXT", raw=payload.raw[last:])))
    return out


def protect_inline_entities(
    items: Sequence[tuple[bool, EscapeToken | str]],
    *,
    case_insensitive: bool = False,
    bucket: UnitBucket = "DIALOGUE",
) -> list[tuple[bool, EscapeToken | str]]:
    """Apply honorific proper-noun and Roman-numeral protection to tokenized items."""
    protect_full = bucket == "SCROLL" and _is_scroll_credit_honorific_items(items)
    protected = _protect_honorific_proper_nouns(
        items,
        case_insensitive=case_insensitive,
        protect_full_honorific=protect_full,
    )
    if not case_insensitive:
        protected = _protect_roman_numerals(protected)
    return protected


def collect_safe_speaker_names(
    units: Sequence[object],
    *,
    exclude_terms: Iterable[str] = (),
    min_count: int = 2,
) -> tuple[str, ...]:
    """Harvest unambiguous single-word Title-Case NPC names appearing >=2x as dialogue speakers."""
    excluded_lower = {t.strip().lower() for t in exclude_terms if t and t.strip()}
    counts: dict[str, int] = {}
    for unit in units:
        if getattr(unit, "bucket", None) != "DIALOGUE":
            continue
        if getattr(unit, "protected_logic", False) or getattr(unit, "unsupported", False):
            continue
        speaker = str(getattr(unit, "speaker", "") or "").strip()
        if not speaker or speaker == "NARRATOR" or speaker.startswith("face:"):
            src = str(getattr(unit, "source_text", "") or "")
            _, inline_label = extract_inline_speaker_prefix(src)
            speaker = inline_label.strip()
        if not _SINGLE_TITLE_NAME_RE.fullmatch(speaker):
            continue
        low = speaker.lower()
        if (
            low in excluded_lower
            or low in _COMMON_NON_NAME_WORDS
            or low in _INLINE_SPEAKER_BLOCKLIST
            or is_common_english_term(speaker)
        ):
            continue
        counts[speaker] = counts.get(speaker, 0) + 1
    safe = [name for name, cnt in counts.items() if cnt >= min_count]
    return tuple(sorted(safe, key=lambda n: (-len(n), n)))


JA_GENERIC_SPEAKER_ROLES: frozenset[str] = frozenset(
    {
        "ナレーター",
        "ナレーション",
        "ナレ",
        "システム",
        "メッセージ",
        "インフォ",
        "チュートリアル",
        "ガイド",
        "オペレーター",
        "アナウンサー",
        "アナウンス",
        "レポーター",
        "スタッフ",
        "プレイヤー",
        "キャラクター",
        "モブ",
        "ダミー",
        "テスト",
        "イベント",
        "ボス",
        "ラスボス",
        "モンスター",
        "エネミー",
        "ヒーロー",
        "ヒロイン",
        "メイド",
        "シスター",
        "ナイト",
        "ガード",
        "ソルジャー",
        "キング",
        "クイーン",
        "プリンス",
        "プリンセス",
        "ゴブリン",
        "スライム",
        "ドラゴン",
        "オーク",
        "エルフ",
        "ドワーフ",
        "ゾンビ",
        "ゴースト",
        "デーモン",
        "エンジェル",
        "マスター",
        "オーナー",
        "ウェイトレス",
        "ウェイター",
        "バーテンダー",
        "シェフ",
        "ドクター",
        "ナース",
        "ギルドマスター",
        "ショップ",
        "ポリス",
        "ハンター",
        "アサシン",
        "アーチャー",
        "メイジ",
        "プリースト",
        "パラディン",
        "ローグ",
        "シーフ",
        "ファイター",
        "ウォリアー",
        "バード",
        "モンク",
        "ネクロマンサー",
        "ウィザード",
        "ウィッチ",
        "バンディット",
        "スミス",
        "キャプテン",
        "コマンダー",
        "ジェネラル",
        "ディーラー",
        "エンジニア",
        "ギャング",
        "客",
        "男",
        "女",
        "少年",
        "少女",
        "青年",
        "老人",
        "老婆",
        "子供",
        "子ども",
        "村人",
        "町人",
        "住民",
        "市民",
        "兵士",
        "衛兵",
        "門番",
        "騎士",
        "王子",
        "王女",
        "王様",
        "国王",
        "女王",
        "大臣",
        "将軍",
        "隊長",
        "長老",
        "神父",
        "司祭",
        "巫女",
        "魔女",
        "魔法使い",
        "勇者",
        "魔王",
        "店主",
        "店員",
        "商人",
        "宿屋",
        "宿屋の主人",
        "受付",
        "受付嬢",
        "学者",
        "医者",
        "先生",
        "生徒",
        "学生",
        "師匠",
        "弟子",
        "父",
        "母",
        "兄",
        "姉",
        "弟",
        "妹",
        "祖父",
        "祖母",
        "旦那",
        "奥さん",
        "娘",
        "息子",
        "謎の声",
        "声",
        "誰か",
        "通行人",
        "旅人",
        "冒険者",
        "傭兵",
        "盗賊",
        "海賊",
        "山賊",
        "農夫",
        "漁師",
        "鍛冶屋",
        "貴族",
        "執事",
        "侍女",
        "使用人",
        "警備員",
        "警察",
        "刑事",
        "記者",
        "主人公",
        "構成員",
        "一同",
        "若頭",
        "全員",
    }
)

_JA_SPEAKER_TRAILING_INDEX_RE = re.compile(r"[A-Za-z0-9\uFF10-\uFF19\uFF21-\uFF3A\uFF41-\uFF5A]+$")


def collect_safe_ja_speaker_names(
    parsed: object,
    min_count: int = 2,
    *,
    exclude_terms: Iterable[str] = (),
) -> tuple[str, ...]:
    """Harvest recurring non-Actor JP speaker names from MZ 101 params[4] and MV namebox tags."""
    from lokarpg.l10n.ja_id.romanize import split_jp_name_parts, strip_jp_honorific

    name_re = re.compile(
        rf"^[{_KATAKANA_CLASS}{_KANJI_CLASS}]+(?:\u30fb[{_KATAKANA_CLASS}{_KANJI_CLASS}]+)*$"
    )
    excluded: set[str] = set()

    def _add_excluded(raw: str) -> None:
        cleaned = raw.strip()
        if not cleaned:
            return
        excluded.add(cleaned.casefold())
        base = strip_jp_honorific(cleaned)
        if base:
            excluded.add(base.casefold())
            if "\u30fb" in base:
                for part in split_jp_name_parts(base):
                    if len(part) >= 2:
                        excluded.add(part.casefold())

    for term in exclude_terms:
        if term:
            _add_excluded(term)
    profile = getattr(parsed, "profile", None)
    database = getattr(profile, "database", None) if profile is not None else None
    terms_by_table = getattr(database, "terms_by_table", None) if database is not None else None
    if isinstance(terms_by_table, Mapping):
        for actor in terms_by_table.get("Actors", ()):
            if isinstance(actor, str):
                _add_excluded(actor)

    def _normalize_candidate(raw: str | None) -> str | None:
        if not raw:
            return None
        cand = raw.strip()
        if not cand or cand.upper() == "NARRATOR" or cand.startswith("face:"):
            return None
        if len(cand) < 2 or len(cand) > 20:
            return None
        if _JP_SCRIPT_RE.search(cand) is None:
            return None
        base_role = _JA_SPEAKER_TRAILING_INDEX_RE.sub("", cand).strip()
        if cand in JA_GENERIC_SPEAKER_ROLES or base_role in JA_GENERIC_SPEAKER_ROLES:
            return None
        if name_re.fullmatch(cand) is None:
            return None
        cand_cf = cand.casefold()
        stripped_cf = strip_jp_honorific(cand).casefold()
        if cand_cf in excluded or stripped_cf in excluded:
            return None
        return cand

    counts: dict[str, int] = {}
    seen_speaker_unit_ids: set[str] = set()
    seen_block_unit_ids: set[str] = set()

    for block in getattr(parsed, "dialogue_blocks", ()) or ():
        sp_uid = getattr(block, "speaker_name_unit_id", None)
        if isinstance(sp_uid, str) and sp_uid:
            seen_speaker_unit_ids.add(sp_uid)
        for uid in getattr(block, "unit_ids", ()) or ():
            if isinstance(uid, str) and uid:
                seen_block_unit_ids.add(uid)
        raw_sp = getattr(block, "speaker_name_source", None)
        if not (isinstance(raw_sp, str) and raw_sp.strip()):
            params = getattr(block, "header_parameters", ()) or ()
            if len(params) > 4 and isinstance(params[4], str):
                raw_sp = params[4]
        cand = _normalize_candidate(raw_sp if isinstance(raw_sp, str) else None)
        if cand is not None:
            counts[cand] = counts.get(cand, 0) + 1

    for unit in getattr(parsed, "units", ()) or ():
        if getattr(unit, "protected_logic", False) or getattr(unit, "unsupported", False):
            continue
        uid = str(getattr(unit, "unit_id", "") or "")
        if uid in seen_speaker_unit_ids:
            continue
        bucket = getattr(unit, "bucket", None)
        src = str(getattr(unit, "source_text", "") or "")
        if bucket == "UI_MENU" and uid.endswith(":speaker"):
            cand = _normalize_candidate(src)
            if cand is not None:
                counts[cand] = counts.get(cand, 0) + 1
            continue
        if bucket != "DIALOGUE":
            continue
        tag_hits = _SPEAKER_TAG_RE.findall(src)
        if tag_hits:
            matched_in_unit: set[str] = set()
            for raw_tag in tag_hits:
                cand = _normalize_candidate(raw_tag)
                if cand is not None and cand not in matched_in_unit:
                    matched_in_unit.add(cand)
                    counts[cand] = counts.get(cand, 0) + 1
        elif uid not in seen_block_unit_ids:
            cand = _normalize_candidate(str(getattr(unit, "speaker", "") or ""))
            if cand is not None:
                counts[cand] = counts.get(cand, 0) + 1

    safe = [name for name, cnt in counts.items() if cnt >= min_count]
    return tuple(sorted(safe, key=lambda n: (-len(n), n)))


def _protect_roman_numerals(
    items: Sequence[tuple[bool, EscapeToken | str]],
) -> list[tuple[bool, EscapeToken | str]]:
    """Protect uppercase Roman numerals (II..XX, Title-Case V/X, safe I) from MT drift."""
    has_other_roman_series = False
    for idx, (is_term, payload) in enumerate(items):
        if is_term:
            assert isinstance(payload, str)
            if _MULTI_ROMAN_RE.search(payload) or _TITLE_SINGLE_VX_RE.search(payload):
                has_other_roman_series = True
                break
            continue
        assert isinstance(payload, EscapeToken)
        if payload.kind != "TEXT":
            continue
        if _MULTI_ROMAN_RE.search(payload.raw) or _TITLE_SINGLE_VX_RE.search(payload.raw):
            has_other_roman_series = True
            break
        if idx > 0 and items[idx - 1][0] and re.match(r"^ ([VX])(?![A-Za-z'’])", payload.raw):
            has_other_roman_series = True
            break

    out: list[tuple[bool, EscapeToken | str]] = []
    for idx, (is_term, payload) in enumerate(items):
        if is_term:
            out.append((is_term, payload))
            continue
        assert isinstance(payload, EscapeToken)
        if payload.kind != "TEXT":
            out.append((is_term, payload))
            continue

        raw = payload.raw
        spans: list[tuple[int, int]] = []

        for m in _MULTI_ROMAN_RE.finditer(raw):
            spans.append((m.start(), m.end()))
        for m in _TITLE_SINGLE_VX_RE.finditer(raw):
            spans.append((m.start(1), m.end(1)))
        for m in _TITLE_TRAILING_I_RE.finditer(raw):
            if m.group(1).lower() not in _PRONOUN_I_PRECEDERS:
                spans.append((m.start(2), m.end(2)))
        for m in _TITLE_MID_I_RE.finditer(raw):
            prev_word_lower = m.group(2).lower()
            if prev_word_lower in _PRONOUN_I_PRECEDERS:
                continue
            follower_word = (m.group(4) or "").lower()
            is_symbol_follower = not follower_word
            safe_series = has_other_roman_series and (
                is_symbol_follower or follower_word not in _PRONOUN_I_FIRST_PERSON_VERBS
            )
            has_qualified_preceder = bool(m.group(1)) or (
                prev_word_lower in _ROMAN_LEVEL_SKILL_NOUNS
            )
            has_non_pronoun_follower = is_symbol_follower or (
                follower_word in _ROMAN_I_NON_PRONOUN_FOLLOWERS
            )
            if safe_series or (has_qualified_preceder and has_non_pronoun_follower):
                spans.append((m.start(3), m.end(3)))

        # Handle Title-Case term immediately preceding ` I` / ` V` / ` X` (e.g. protected skill).
        if idx > 0 and items[idx - 1][0]:
            prev_term = items[idx - 1][1]
            assert isinstance(prev_term, str)
            prev_word_m = re.search(r"\b([A-Z][a-z]{1,20})$", prev_term)
            if prev_word_m is not None:
                prev_word_lower = prev_word_m.group(1).lower()
                vx_m = re.match(r"^ ([VX])(?![A-Za-z'’])", raw)
                if vx_m is not None:
                    spans.append((vx_m.start(1), vx_m.end(1)))
                elif prev_word_lower not in _PRONOUN_I_PRECEDERS:
                    i_m = re.match(r"^ (I)(?=\s*(?:$|[)\].,:;!?/+(—–-]))", raw)
                    if i_m is not None:
                        spans.append((i_m.start(1), i_m.end(1)))
                    else:
                        mid_i_m = re.match(r"^ (I)(?=[ ]+(?:->|→|([A-Za-z]+)))", raw)
                        if mid_i_m is not None:
                            follower_word = (mid_i_m.group(2) or "").lower()
                            is_symbol_follower = not follower_word
                            safe_series = has_other_roman_series and (
                                is_symbol_follower
                                or follower_word not in _PRONOUN_I_FIRST_PERSON_VERBS
                            )
                            non_pronoun_follower = is_symbol_follower or (
                                follower_word in _ROMAN_I_NON_PRONOUN_FOLLOWERS
                                and (
                                    follower_word != "was"
                                    or " " in prev_term.strip()
                                    or prev_word_lower in _ROMAN_LEVEL_SKILL_NOUNS
                                )
                            )
                            if safe_series or non_pronoun_follower:
                                spans.append((mid_i_m.start(1), mid_i_m.end(1)))

        if not spans:
            out.append((False, payload))
            continue

        spans.sort(key=lambda s: (s[0], -(s[1] - s[0])))
        merged: list[tuple[int, int]] = []
        for start, end in spans:
            if merged and start < merged[-1][1]:
                continue
            merged.append((start, end))

        last = 0
        for start, end in merged:
            if start > last:
                out.append((False, EscapeToken(kind="TEXT", raw=raw[last:start])))
            out.append((True, raw[start:end]))
            last = end
        if last < len(raw):
            out.append((False, EscapeToken(kind="TEXT", raw=raw[last:])))

    return out


# Exclude middle dot (・) so nakaguro remains a boundary between distinct katakana names.
_KATAKANA_CLASS = r"\u30A1-\u30FA\u30FC-\u30FF\u31F0-\u31FF\uFF66-\uFF9F"
_KANJI_CLASS = r"\u3005\u3400-\u4DBF\u4E00-\u9FFF\uF900-\uFAFF"
_LATIN_WORD_CLASS = r"A-Za-z0-9_\u00C0-\u00D6\u00D8-\u00F6\u00F8-\u00FF\u0100-\u024F\u1E00-\u1EFF"
_PURE_KATAKANA_RE = re.compile(rf"^[{_KATAKANA_CLASS}]+$")
_PURE_KANJI_RE = re.compile(rf"^[{_KANJI_CLASS}]+$")
_ACTOR_KANJI_SUFFIXES: tuple[str, ...] = (
    "様",
    "殿",
    "氏",
    "君",
    "嬢",
    "伯",
    "公",
    "王",
    "妃",
    "姫",
    "神",
    "卿",
    "師",
    "兄",
    "姉",
    "弟",
    "妹",
    "父",
    "母",
    "達",
    "家",
    "隊",
    "組",
    "軍",
    "団",
    "派",
    "陣",
    "衆",
    "側",
)
_ACTOR_KANJI_SUFFIX_CLASS = "".join(_ACTOR_KANJI_SUFFIXES)
_KATA_LEFT_BOUND = rf"(?<![{_KATAKANA_CLASS}])"
_KATA_RIGHT_BOUND = rf"(?![{_KATAKANA_CLASS}])"
_KATA_SHORT_RIGHT_BOUND = (
    rf"(?![{_KATAKANA_CLASS}])(?!(?![{_ACTOR_KANJI_SUFFIX_CLASS}])[{_KANJI_CLASS}])"
)
_KANJI_LEFT_BOUND = rf"(?<![{_KANJI_CLASS}])"
_KANJI_RIGHT_BOUND = rf"(?![{_KANJI_CLASS}])"


@lru_cache(maxsize=64)
def _compile_terms_regex(terms: tuple[str, ...], ignore_case: bool) -> re.Pattern[str]:
    flags = re.IGNORECASE if ignore_case else 0
    cjk_terms: list[str] = []
    latin_terms: list[str] = []
    for term in terms:
        if _JP_SCRIPT_RE.search(term):
            cjk_terms.append(term)
        else:
            latin_terms.append(term)
    cjk_terms.sort(key=lambda t: (-len(t), t))
    latin_terms.sort(key=lambda t: (-len(t), t))
    branches: list[str] = []
    if cjk_terms:
        # Keep katakana/kanji boundaries so short terms don't split compound words.
        cjk_alts: list[str] = []
        for t in cjk_terms:
            esc = re.escape(t)
            if _PURE_KATAKANA_RE.fullmatch(t):
                right_bound = _KATA_SHORT_RIGHT_BOUND if len(t) <= 3 else _KATA_RIGHT_BOUND
                cjk_alts.append(f"{_KATA_LEFT_BOUND}{esc}{right_bound}")
            elif len(t) <= 2 and _PURE_KANJI_RE.fullmatch(t):
                cjk_alts.append(f"{_KANJI_LEFT_BOUND}{esc}{_KANJI_RIGHT_BOUND}")
            else:
                cjk_alts.append(esc)
        branches.append(f"(?:{'|'.join(cjk_alts)})")
    if latin_terms:
        branches.append(
            rf"(?<![{_LATIN_WORD_CLASS}])(?:"
            + "|".join(re.escape(t) for t in latin_terms)
            + rf")(?![{_LATIN_WORD_CLASS}])"
        )
    return re.compile("|".join(branches), flags)


@lru_cache(maxsize=64)
def _prepare_sorted_terms(terms: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(
        sorted(
            {t.strip() for t in terms if t.strip() and t.strip().upper() not in STAT_ACRONYMS},
            key=lambda t: (-len(t), t),
        )
    )


def split_text_with_terms(
    tokens: Sequence[EscapeToken],
    terms: Sequence[str],
    *,
    ignore_case: bool = False,
) -> list[tuple[bool, EscapeToken | str]]:
    """Expand tokens into `(is_protected_term, token_or_term_str)` items."""
    if not terms:
        return [(False, tok) for tok in tokens]

    terms_key = terms if isinstance(terms, tuple) else tuple(terms)
    term_re = _compile_terms_regex(terms_key, ignore_case)
    items: list[tuple[bool, EscapeToken | str]] = []
    for tok in tokens:
        if tok.kind != "TEXT":
            items.append((False, tok))
            continue

        last = 0
        for m in term_re.finditer(tok.raw):
            if m.start() > last:
                items.append((False, EscapeToken(kind="TEXT", raw=tok.raw[last : m.start()])))
            items.append((True, m.group(0)))
            last = m.end()
        if last < len(tok.raw):
            items.append((False, EscapeToken(kind="TEXT", raw=tok.raw[last:])))

    return items


def _find_matching_color_reset(
    items: Sequence[tuple[bool, EscapeToken | str]],
    open_idx: int,
    close_indices: Mapping[int, tuple[str, str]] | None = None,
) -> int | None:
    r"""Find matching `\C[0]` only if no intervening color change or outer close precedes it."""
    for j in range(open_idx + 1, len(items)):
        if close_indices and j in close_indices:
            return None
        is_term, payload = items[j]
        if is_term:
            continue
        assert isinstance(payload, EscapeToken)
        if payload.kind == "ESCAPE_COLOR":
            if payload.code_key in ("\\c[0]", "\\c"):
                return j
            return None
    return None


def _find_matching_style_reset(
    items: Sequence[tuple[bool, EscapeToken | str]],
    open_idx: int,
    close_indices: Mapping[int, tuple[str, str]],
) -> int | None:
    r"""Find matching `\fr` or same-tag toggle for `\fi`/`\fb` without crossing styles."""
    _, open_payload = items[open_idx]
    assert isinstance(open_payload, EscapeToken)
    open_code_key = open_payload.code_key
    for j in range(open_idx + 1, len(items)):
        if j in close_indices:
            return None
        is_term, payload = items[j]
        if is_term:
            continue
        assert isinstance(payload, EscapeToken)
        if payload.kind == "ESCAPE_YANFLY":
            if payload.code_key in (open_code_key, "\\fr"):
                return j
            if payload.code_key in ("\\fi", "\\fb"):
                return None
    return None


def _item_ends_with_space(item: tuple[bool, EscapeToken | str]) -> bool:
    is_term, payload = item
    if is_term:
        return False
    assert isinstance(payload, EscapeToken)
    return payload.kind == "TEXT" and bool(payload.raw) and payload.raw[-1].isspace()


def _item_starts_with_space(item: tuple[bool, EscapeToken | str]) -> bool:
    is_term, payload = item
    if is_term:
        return False
    assert isinstance(payload, EscapeToken)
    return payload.kind == "TEXT" and bool(payload.raw) and payload.raw[0].isspace()


def _is_dummy_maskable_item(item: tuple[bool, EscapeToken | str]) -> str | None:
    """Return original string if item should be masked with a dummy proper noun."""
    is_term, payload = item
    if is_term:
        assert isinstance(payload, str)
        return payload
    assert isinstance(payload, EscapeToken)
    if payload.kind != "TEXT" and payload.code_key.startswith(("\\n[", "\\p[")):
        return payload.raw
    return None


def _collect_trailing_possessive_targets(
    items: Sequence[tuple[bool, EscapeToken | str]],
) -> set[str]:
    """Identify dummy-maskable originals followed immediately by trailing possessive `'`."""
    targets: set[str] = set()
    for idx, item in enumerate(items):
        orig = _is_dummy_maskable_item(item)
        if orig is None or idx + 1 >= len(items):
            continue
        nxt_is_term, nxt_payload = items[idx + 1]
        if (
            not nxt_is_term
            and isinstance(nxt_payload, EscapeToken)
            and nxt_payload.kind == "TEXT"
            and _TRAILING_POSSESSIVE_APOS_RE.match(nxt_payload.raw) is not None
        ):
            targets.add(orig)
    return targets


_DUMMY_NAME_COLLISION_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(cand) for cand in _DUMMY_NAMES) + r")\b",
    re.IGNORECASE,
)


class _DummyNameAllocator:
    """Allocate deduplicated, collision-free neutral dummy names for proper nouns & actors."""

    def __init__(self, source_text: str) -> None:
        self._source_text = source_text
        self._available: list[str] | None = None
        self._used: set[str] = set()
        self._orig_to_dummy: dict[str, str] = {}
        self.name_map: dict[str, str] = {}

    def _ensure_available(self) -> list[str]:
        if self._available is None:
            taken = {
                m.group(0).lower() for m in _DUMMY_NAME_COLLISION_RE.finditer(self._source_text)
            }
            self._available = [cand for cand in _DUMMY_NAMES if cand.lower() not in taken]
        return self._available

    def alloc(
        self,
        original: str,
        *,
        prefer_s_ending: bool = False,
        restore_value: str | None = None,
    ) -> str | None:
        existing = self._orig_to_dummy.get(original)
        if existing is not None:
            return existing

        available = self._ensure_available()
        chosen: str | None = None
        if prefer_s_ending:
            for cand in available:
                if cand not in self._used and cand.endswith("s"):
                    chosen = cand
                    break
        if chosen is None:
            for cand in available:
                if cand not in self._used:
                    chosen = cand
                    break
        if chosen is None:
            return None

        self._used.add(chosen)
        self._orig_to_dummy[original] = chosen
        self.name_map[chosen] = original if restore_value is None else restore_value
        return chosen


_JP_DUMMY_PAD_EXCLUDED_CHARS: frozenset[str] = frozenset("「」『』。、！？")
_JP_ELLIPSIS_ONLY_RE = re.compile(r"^[\u30fb\u2026\s]+([！!？?。]*)\s*$")
_JP_SKIPPED_END_PUNCT_TRANS = str.maketrans({"！": "!", "？": "?", "。": "."})


def is_jp_ellipsis_only_unit(text: str, *, source_lang: str) -> bool:
    """Return True strictly for JP-source units consisting only of middle-dot/ellipsis/space."""
    return (
        source_lang == "ja"
        and bool(text)
        and _JP_ELLIPSIS_ONLY_RE.fullmatch(text) is not None
        and any(ch in ("\u30fb", "\u2026") for ch in text)
    )


def resolve_skipped_unit_text(
    source_text: str,
    *,
    source_lang: str,
    job_entry_text: str | None = None,
) -> str:
    """Resolve display/export text for skipped units, checking JP ellipsis-only first."""
    if source_lang == "ja":
        if is_jp_ellipsis_only_unit(source_text, source_lang=source_lang):
            match = _JP_ELLIPSIS_ONLY_RE.fullmatch(source_text)
            trailing = (
                match.group(1).translate(_JP_SKIPPED_END_PUNCT_TRANS) if match is not None else ""
            )
            return f"...{trailing}"
        if job_entry_text and job_entry_text != source_text:
            return job_entry_text
    return source_text


def _is_jp_dummy_pad_char(ch: str) -> bool:
    return (
        bool(ch)
        and ch not in _JP_DUMMY_PAD_EXCLUDED_CHARS
        and (_JP_SCRIPT_RE.search(ch) is not None or (ch.isascii() and ch.isalnum()))
    )


def _emit_free_dummy(
    out: list[str],
    dummy: str,
    items: Sequence[tuple[bool, EscapeToken | str]],
    idx: int,
    *,
    source_lang: str,
) -> None:
    """Append a GT dummy name, padding JP/ASCII boundaries strictly for source_lang='ja'."""
    if source_lang == "ja":
        if idx > 0 and out and out[-1] and not out[-1][-1].isspace():
            prev_is_term, prev_tok = items[idx - 1]
            if not prev_is_term and isinstance(prev_tok, EscapeToken) and prev_tok.kind == "TEXT":
                prev_ch = prev_tok.raw[-1:] if prev_tok.raw else ""
                if _is_jp_dummy_pad_char(prev_ch):
                    out.append(" ")
        out.append(dummy)
        if idx + 1 < len(items):
            next_is_term, next_tok = items[idx + 1]
            if not next_is_term and isinstance(next_tok, EscapeToken) and next_tok.kind == "TEXT":
                next_ch = next_tok.raw[:1] if next_tok.raw else ""
                if _is_jp_dummy_pad_char(next_ch):
                    out.append(" ")
        return
    out.append(dummy)


def _build_term_replacement_cf_map(
    replacements: Mapping[str, str] | None,
) -> dict[str, str] | None:
    if not replacements:
        return None
    cf_map: dict[str, str] = {}
    for k, v in replacements.items():
        cf_map.setdefault(k.casefold(), v)
    return cf_map


def _resolve_term_replacement(
    term: str,
    replacements: Mapping[str, str] | None,
    cf_map: Mapping[str, str] | None = None,
) -> str:
    if not replacements:
        return term
    exact = replacements.get(term)
    if exact is not None:
        return exact
    folded_key = term.casefold()
    if cf_map is not None:
        folded = cf_map.get(folded_key)
        if folded is not None:
            return folded
    for k, v in replacements.items():
        if k.casefold() == folded_key:
            return v
    return term


def _mask_free_html(
    items: Sequence[tuple[bool, EscapeToken | str]],
    source_text: str,
    *,
    bucket: UnitBucket = "DIALOGUE",
    term_replacements: Mapping[str, str] | None = None,
    source_lang: str = "en",
) -> tuple[
    str,
    dict[str, str],
    dict[str, str],
    dict[str, tuple[str, str, bool, bool]],
    dict[str, tuple[bool, bool]],
    dict[str, tuple[bool, bool]],
]:
    next_id = 0
    inline_map: dict[str, str] = {}
    pair_map: dict[str, tuple[str, str, bool, bool]] = {}
    void_spacing: dict[str, tuple[bool, bool]] = {}
    pair_outer_spacing: dict[str, tuple[bool, bool]] = {}
    close_indices: dict[int, tuple[str, str]] = {}
    outer_trail_close_indices: set[int] = set()
    strip_leading_space_indices: set[int] = set()
    strip_trailing_space_indices: set[int] = set()
    allocator = _DummyNameAllocator(source_text)
    possessive_targets = _collect_trailing_possessive_targets(items)
    repl_cf_map = _build_term_replacement_cf_map(term_replacements)
    out: list[str] = []

    def emit_void(idx: int, raw_val: str) -> None:
        nonlocal next_id
        tag_id = str(next_id)
        next_id += 1
        inline_map[tag_id] = raw_val
        void_spacing[tag_id] = (
            _item_ends_with_space(items[idx - 1]) if idx > 0 else False,
            _item_starts_with_space(items[idx + 1]) if idx + 1 < len(items) else False,
        )
        out.append(f'<x id="{tag_id}"/>')

    for idx, (is_term, payload) in enumerate(items):
        if idx in close_indices:
            _, html_tag = close_indices[idx]
            out.append(f"</{html_tag}>")
            if idx in outer_trail_close_indices:
                out.append(" ")
            continue

        if is_term:
            assert isinstance(payload, str)
            resolved = _resolve_term_replacement(payload, term_replacements, repl_cf_map)
            dummy = allocator.alloc(
                payload,
                prefer_s_ending=payload in possessive_targets,
                restore_value=resolved,
            )
            if dummy is not None:
                _emit_free_dummy(out, dummy, items, idx, source_lang=source_lang)
            else:
                emit_void(idx, resolved)
            continue

        assert isinstance(payload, EscapeToken)
        if payload.kind == "TEXT":
            text_val = payload.raw
            if idx in strip_leading_space_indices and text_val.startswith(" "):
                text_val = text_val[1:]
            if idx in strip_trailing_space_indices and text_val.endswith(" "):
                text_val = text_val[:-1]
            out.append(html.escape(text_val, quote=False))
            continue

        if payload.code_key.startswith(("\\n[", "\\p[")) or (
            bucket == "BATTLE_LOG" and payload.raw == "%1"
        ):
            dummy = allocator.alloc(
                payload.raw,
                prefer_s_ending=payload.raw in possessive_targets,
            )
            if dummy is not None:
                _emit_free_dummy(out, dummy, items, idx, source_lang=source_lang)
            else:
                emit_void(idx, payload.raw)
            continue

        close_idx: int | None = None
        html_tag: str | None = None
        if payload.kind == "ESCAPE_COLOR" and payload.code_key not in ("\\c[0]", "\\c"):
            close_idx = _find_matching_color_reset(items, idx, close_indices)
            html_tag = "b"
        elif payload.kind == "ESCAPE_YANFLY" and payload.code_key in ("\\fi", "\\fb"):
            close_idx = _find_matching_style_reset(items, idx, close_indices)
            html_tag = "i" if payload.code_key == "\\fi" else "strong"

        if close_idx is not None and html_tag is not None:
            close_tok = items[close_idx][1]
            assert isinstance(close_tok, EscapeToken)
            tag_id = str(next_id)
            next_id += 1
            inner_parts = [
                it[1].raw if isinstance(it[1], EscapeToken) else it[1]
                for it in items[idx + 1 : close_idx]
            ]
            inner_joined = "".join(inner_parts)
            had_lead = inner_joined.startswith(" ")
            had_trail = inner_joined.endswith(" ")
            had_before = _item_ends_with_space(items[idx - 1]) if idx > 0 else False
            had_after = (
                _item_starts_with_space(items[close_idx + 1])
                if close_idx + 1 < len(items)
                else False
            )
            pair_map[tag_id] = (payload.raw, close_tok.raw, had_lead, had_trail)
            pair_outer_spacing[tag_id] = (had_before, had_after)
            # Move boundary spaces inside style tags (\fi/\fb) outside HTML before MT so
            # Google Translate doesn't swallow leading/trailing spaces inside <i>...</i>.
            emit_outer_lead = False
            emit_outer_trail = False
            if html_tag in ("i", "strong") and idx + 1 < close_idx:
                first_is_term, first_tok = items[idx + 1]
                if (
                    had_lead
                    and not first_is_term
                    and isinstance(first_tok, EscapeToken)
                    and first_tok.kind == "TEXT"
                    and first_tok.raw.startswith(" ")
                ):
                    strip_leading_space_indices.add(idx + 1)
                    if not had_before:
                        emit_outer_lead = True
                last_is_term, last_tok = items[close_idx - 1]
                if (
                    had_trail
                    and not last_is_term
                    and isinstance(last_tok, EscapeToken)
                    and last_tok.kind == "TEXT"
                    and last_tok.raw.endswith(" ")
                ):
                    strip_trailing_space_indices.add(close_idx - 1)
                    if not had_after:
                        emit_outer_trail = True
            close_indices[close_idx] = (tag_id, html_tag)
            if emit_outer_trail:
                outer_trail_close_indices.add(close_idx)
            if emit_outer_lead:
                out.append(" ")
            out.append(f'<{html_tag} id="{tag_id}">')
            continue

        emit_void(idx, payload.raw)

    return (
        "".join(out),
        inline_map,
        allocator.name_map,
        pair_map,
        void_spacing,
        pair_outer_spacing,
    )


def _text_token_ends_alnum(item: tuple[bool, EscapeToken | str]) -> bool:
    is_term, payload = item
    if is_term:
        return True
    assert isinstance(payload, EscapeToken)
    if payload.kind == "TEXT":
        return bool(payload.raw) and payload.raw[-1].isalnum()
    return payload.code_key.startswith(("\\n[", "\\p[", "\\v[")) or payload.kind == "ESCAPE_PRINTF"


def _text_token_starts_alnum(item: tuple[bool, EscapeToken | str]) -> bool:
    is_term, payload = item
    if is_term:
        return True
    assert isinstance(payload, EscapeToken)
    if payload.kind == "TEXT":
        return bool(payload.raw) and payload.raw[0].isalnum()
    return payload.code_key.startswith(("\\n[", "\\p[", "\\v[")) or payload.kind == "ESCAPE_PRINTF"


def _mask_free_plain(
    items: Sequence[tuple[bool, EscapeToken | str]],
    source_text: str,
    *,
    bucket: UnitBucket = "DIALOGUE",
    term_replacements: Mapping[str, str] | None = None,
    source_lang: str = "en",
) -> tuple[str, dict[str, str], dict[str, str], dict[str, tuple[bool, bool]]]:
    inline_map: dict[str, str] = {}
    void_spacing: dict[str, tuple[bool, bool]] = {}
    used_tokens: set[str] = set()
    source_lower = source_text.lower()
    repl_cf_map = _build_term_replacement_cf_map(term_replacements)
    blocked_zxc_runs: set[str] = set()
    zxc_pos = source_lower.find("zxc")
    while zxc_pos != -1:
        dig_start = zxc_pos + 3
        dig_end = dig_start
        while (
            dig_end < len(source_lower)
            and source_lower[dig_end].isascii()
            and source_lower[dig_end].isdigit()
        ):
            dig_end += 1
        if dig_end - dig_start >= 2:
            blocked_zxc_runs.add(source_lower[dig_start:dig_end])
        zxc_pos = source_lower.find("zxc", zxc_pos + 1)
    blocked_zxc_digits = sorted(blocked_zxc_runs)

    blocked_nums: set[str] = set()
    num_sources = [source_text]
    if term_replacements:
        num_sources.extend(term_replacements.values())
    for ns_text in num_sources:
        idx_n = 0
        ns_len = len(ns_text)
        while idx_n < ns_len:
            if ns_text[idx_n].isascii() and ns_text[idx_n].isdigit():
                end_n = idx_n + 1
                while end_n < ns_len and (
                    (ns_text[end_n].isascii() and ns_text[end_n].isdigit())
                    or (
                        ns_text[end_n] == ","
                        and end_n + 3 < ns_len
                        and ns_text[end_n + 1 : end_n + 4].isascii()
                        and ns_text[end_n + 1 : end_n + 4].isdigit()
                    )
                ):
                    end_n += 1
                digits = ns_text[idx_n:end_n].replace(",", "")
                dlen = len(digits)
                if dlen >= 4:
                    blocked_nums.add(digits)
                    max_w = min(dlen, 8)
                    for win in range(4, max_w + 1):
                        for start_w in range(dlen - win + 1):
                            blocked_nums.add(digits[start_w : start_w + win])
                idx_n = end_n
                continue
            idx_n += 1

    num_val = 7391
    opaque_idx = 0
    allocator = _DummyNameAllocator(source_text)
    possessive_targets = _collect_trailing_possessive_targets(items)
    out: list[str] = []

    def next_opaque() -> str:
        nonlocal opaque_idx
        while True:
            num_part = f"{opaque_idx:02d}"
            cand = f"ZXC{num_part}"
            opaque_idx += 1
            b_idx = bisect_left(blocked_zxc_digits, num_part)
            is_blocked = b_idx < len(blocked_zxc_digits) and blocked_zxc_digits[b_idx].startswith(
                num_part
            )
            if not is_blocked and cand not in used_tokens:
                used_tokens.add(cand)
                return cand

    def next_sentinel_num() -> str:
        nonlocal num_val
        while str(num_val) in blocked_nums or str(num_val) in used_tokens:
            num_val += 1
        cand = str(num_val)
        num_val += 1
        used_tokens.add(cand)
        return cand

    def emit_opaque(idx: int, raw_value: str) -> None:
        tok = next_opaque()
        inline_map[tok] = raw_value
        pad_before = _text_token_ends_alnum(items[idx - 1]) if idx > 0 else False
        pad_after = _text_token_starts_alnum(items[idx + 1]) if idx + 1 < len(items) else False
        void_spacing[tok] = (pad_before, pad_after)
        if pad_before:
            out.append(" ")
        out.append(tok)
        if pad_after:
            out.append(" ")

    for idx, (is_term, payload) in enumerate(items):
        if is_term:
            assert isinstance(payload, str)
            resolved = _resolve_term_replacement(payload, term_replacements, repl_cf_map)
            dummy = allocator.alloc(
                payload,
                prefer_s_ending=payload in possessive_targets,
                restore_value=resolved,
            )
            if dummy is not None:
                _emit_free_dummy(out, dummy, items, idx, source_lang=source_lang)
            else:
                emit_opaque(idx, resolved)
            continue

        assert isinstance(payload, EscapeToken)
        if payload.kind == "TEXT":
            out.append(payload.raw)
            continue

        lower = payload.code_key
        if lower.startswith(("\\n[", "\\p[")) or (bucket == "BATTLE_LOG" and payload.raw == "%1"):
            dummy = allocator.alloc(
                payload.raw,
                prefer_s_ending=payload.raw in possessive_targets,
            )
            if dummy is not None:
                _emit_free_dummy(out, dummy, items, idx, source_lang=source_lang)
            else:
                emit_opaque(idx, payload.raw)
        elif lower.startswith("\\v[") or payload.kind == "ESCAPE_PRINTF":
            prev_is_digit = False
            if idx > 0:
                p_is_term, p_payload = items[idx - 1]
                if not p_is_term and isinstance(p_payload, EscapeToken):
                    if p_payload.kind == "TEXT":
                        prev_is_digit = bool(p_payload.raw) and p_payload.raw[-1].isdigit()
                    elif p_payload.code_key.startswith("\\v[") or p_payload.kind == "ESCAPE_PRINTF":
                        prev_is_digit = True
            next_is_digit = False
            if idx + 1 < len(items):
                n_is_term, n_payload = items[idx + 1]
                if not n_is_term and isinstance(n_payload, EscapeToken):
                    if n_payload.kind == "TEXT":
                        next_is_digit = bool(n_payload.raw) and n_payload.raw[0].isdigit()
                    elif n_payload.code_key.startswith("\\v[") or n_payload.kind == "ESCAPE_PRINTF":
                        next_is_digit = True
            if prev_is_digit or next_is_digit:
                emit_opaque(idx, payload.raw)
            else:
                tok = next_sentinel_num()
                inline_map[tok] = payload.raw
                out.append(tok)
        else:
            emit_opaque(idx, payload.raw)

    return "".join(out), inline_map, allocator.name_map, void_spacing


def _ai_tag_prefix(tok: EscapeToken) -> str:
    lower = tok.code_key
    if lower.startswith("\\n["):
        return "N"
    if lower.startswith("\\p["):
        return "P"
    if lower.startswith("\\v["):
        return "V"
    if tok.kind == "ESCAPE_COLOR":
        return "C"
    if lower.startswith("\\i["):
        return "I"
    if tok.kind == "ESCAPE_PRINTF":
        return "F"
    if lower in ("\\g", "\\$"):
        return "G"
    return "Y"


_AI_SPACE_RESTORE_KEYS: frozenset[str] = frozenset({"\\fi", "\\fb"})
_AI_ENTITY_TAG_PREFIXES: tuple[str, ...] = ("<T", "<N", "<P")
_AI_MIDWORD_CLITIC_RE = re.compile(r"^(?:ku|mu|nya|lah|kah|tah|pun)(?![A-Za-z])", re.IGNORECASE)


def _mask_ai(
    items: Sequence[tuple[bool, EscapeToken | str]],
    source_text: str,
    *,
    void_spacing: dict[str, tuple[bool, bool]] | None = None,
    custom_tag_set: frozenset[str] = frozenset(),
    term_replacements: Mapping[str, str] | None = None,
) -> tuple[str, dict[str, str]]:
    inline_map: dict[str, str] = {}
    counters: dict[str, int] = {}
    source_lower = source_text.lower()
    taken_lower: set[str] = {f"<{m.group(1).lower()}>" for m in _AI_TAG_RE.finditer(source_text)}
    repl_cf_map = _build_term_replacement_cf_map(term_replacements)
    term_idx = 0
    out: list[str] = []

    def alloc_tag(prefix: str, start_at: int) -> str:
        idx = counters.get(prefix, start_at)
        while True:
            tag = f"<{prefix}{idx}>"
            tag_low = tag.lower()
            idx += 1
            if tag_low not in source_lower and tag_low not in taken_lower and tag not in inline_map:
                counters[prefix] = idx
                taken_lower.add(tag_low)
                return tag

    for idx, (is_term, payload) in enumerate(items):
        if is_term:
            assert isinstance(payload, str)
            tag = alloc_tag("T", term_idx)
            term_idx = counters["T"]
            inline_map[tag] = _resolve_term_replacement(payload, term_replacements, repl_cf_map)
            if void_spacing is not None and idx > 0 and _item_ends_with_space(items[idx - 1]):
                # Record left space only so trailing clitics like <T0>nya remain attached.
                void_spacing[tag] = (True, False)
            out.append(tag)
            continue

        assert isinstance(payload, EscapeToken)
        if payload.kind == "TEXT":
            out.append(payload.raw)
            continue

        tag = alloc_tag(_ai_tag_prefix(payload), 1)
        inline_map[tag] = payload.raw
        if void_spacing is not None:
            is_nonreset_color = payload.kind == "ESCAPE_COLOR" and payload.code_key not in (
                "\\c[0]",
                "\\c",
            )
            is_custom_tag = (
                bool(custom_tag_set)
                and payload.kind == "ESCAPE_YANFLY"
                and (
                    (payload.code_key.startswith("<") and payload.code_key.endswith(">"))
                    or (payload.code_key.startswith("[") and payload.code_key.endswith("]"))
                )
                and payload.code_key[1:-1].lstrip("/") in custom_tag_set
            )
            if payload.raw.lower() in _AI_SPACE_RESTORE_KEYS or is_nonreset_color or is_custom_tag:
                had_before = idx > 0 and _item_ends_with_space(items[idx - 1])
                had_after = idx + 1 < len(items) and _item_starts_with_space(items[idx + 1])
                if had_before or had_after or is_nonreset_color:
                    void_spacing[tag] = (had_before, had_after)
        out.append(tag)

    return "".join(out), inline_map


_EXPLICIT_URL_RE = re.compile(r"\b(?:https?://|www\.)[^\s<>\]\"']+", re.IGNORECASE)
_BARE_DOMAIN_RE = re.compile(
    r"(?<![A-Za-z0-9_@./-])"
    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"(?:com|net|org|io|gg|co|dev|app|me|tv|jp|id|uk|us|de|fr|info|biz|xyz|moe|cc|ly|sh|site)"
    r"(?:/[^\s<>\]\"']*)?(?![A-Za-z0-9_(\[])"
)


def _protect_urls_and_domains(
    items: Sequence[tuple[bool, EscapeToken | str]],
) -> list[tuple[bool, EscapeToken | str]]:
    """Mask explicit URLs and bare lowercase domains as opaque non-translatable tokens."""
    out: list[tuple[bool, EscapeToken | str]] = []
    for is_term, payload in items:
        if is_term:
            out.append((is_term, payload))
            continue
        assert isinstance(payload, EscapeToken)
        if payload.kind != "TEXT":
            out.append((is_term, payload))
            continue
        raw = payload.raw
        spans: list[tuple[int, int]] = []
        for pat in (_EXPLICIT_URL_RE, _BARE_DOMAIN_RE):
            for match in pat.finditer(raw):
                start, end = match.span()
                while end > start and raw[end - 1] in ".,!?;:)":
                    end -= 1
                if end > start:
                    spans.append((start, end))
        if not spans:
            out.append((False, payload))
            continue
        spans.sort(key=lambda s: (s[0], -(s[1] - s[0])))
        merged: list[tuple[int, int]] = []
        for start, end in spans:
            if merged and start < merged[-1][1]:
                continue
            merged.append((start, end))
        last = 0
        for start, end in merged:
            if start > last:
                out.append((False, EscapeToken(kind="TEXT", raw=raw[last:start])))
            url_raw = raw[start:end]
            out.append((False, EscapeToken(kind="ESCAPE_YANFLY", raw=url_raw, code_key=url_raw)))
            last = end
        if last < len(raw):
            out.append((False, EscapeToken(kind="TEXT", raw=raw[last:])))
    return out


_FREE_PLAIN_OUTER_TAG_PAT = r"(?:</?(?:center|left|right|wordwrap)>|\\FontChange<[^>\r\n]+>)"
_FREE_PLAIN_OUTER_SINGLE_TAG_RE = re.compile(_FREE_PLAIN_OUTER_TAG_PAT, re.IGNORECASE)
_FREE_PLAIN_OUTER_LEAD_RE = re.compile(
    rf"^(?:{_FREE_PLAIN_OUTER_TAG_PAT}[ \t]*+)++",
    re.IGNORECASE,
)


def _match_trailing_free_plain_outer_tag_start(text: str, end: int) -> int | None:
    if end <= 0 or text[end - 1] != ">":
        return None
    lt = text.rfind("<", 0, end)
    if lt < 0:
        return None
    cand_start = lt - 11 if lt >= 11 and text[lt - 11 : lt].lower() == "\\fontchange" else lt
    if _FREE_PLAIN_OUTER_SINGLE_TAG_RE.fullmatch(text, cand_start, end) is None:
        return None
    return cand_start


def _peel_free_plain_outer_tags(text: str) -> tuple[str, str, str]:
    """Separate outer alignment/font tags at string edges for free_plain in O(n) time."""
    lead_m = _FREE_PLAIN_OUTER_LEAD_RE.match(text)
    leading = lead_m.group(0) if lead_m is not None else ""
    rest = text[len(leading) :]
    cut = len(rest)
    while cut > 0:
        tag_start = _match_trailing_free_plain_outer_tag_start(rest, cut)
        if tag_start is None:
            break
        ws_start = tag_start
        while ws_start > 0 and rest[ws_start - 1] in (" ", "\t"):
            ws_start -= 1
        cut = ws_start
    core = rest[:cut]
    trailing = rest[cut:]
    if not core:
        return "", text, ""
    return leading, core, trailing


_JP_STAT_ACRONYM_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:"
    + "|".join(re.escape(a) for a in sorted(STAT_ACRONYMS, key=len, reverse=True))
    + r")(?![A-Za-z0-9_])"
)


def _protect_jp_stat_acronyms(
    items: Sequence[tuple[bool, EscapeToken | str]],
) -> list[tuple[bool, EscapeToken | str]]:
    """Mask standalone ASCII RPG stat acronyms in JP free mode as opaque inline tokens."""
    out: list[tuple[bool, EscapeToken | str]] = []
    for is_term, payload in items:
        if is_term:
            out.append((is_term, payload))
            continue
        assert isinstance(payload, EscapeToken)
        if payload.kind != "TEXT":
            out.append((is_term, payload))
            continue
        raw = payload.raw
        last = 0
        matched = False
        for match in _JP_STAT_ACRONYM_RE.finditer(raw):
            matched = True
            start, end = match.span()
            if start > last:
                out.append((False, EscapeToken(kind="TEXT", raw=raw[last:start])))
            acr = raw[start:end]
            out.append((False, EscapeToken(kind="ESCAPE_YANFLY", raw=acr, code_key=acr)))
            last = end
        if not matched:
            out.append((False, payload))
        elif last < len(raw):
            out.append((False, EscapeToken(kind="TEXT", raw=raw[last:])))
    return out


_JP_SCROLL_DEFAULT_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    ("RPGツクール", "RPG Maker"),
    ("ツクール", "RPG Maker"),
)
_JP_SCROLL_NOTION_RE = re.compile(r"(?<![A-Za-z0-9_])Notion(?![A-Za-z0-9_])")


def _protect_jp_scroll_notion(
    items: Sequence[tuple[bool, EscapeToken | str]],
) -> list[tuple[bool, EscapeToken | str]]:
    """Mask case-sensitive Notion in JA SCROLL credits so MT does not translate it to Gagasan."""
    out: list[tuple[bool, EscapeToken | str]] = []
    for is_term, payload in items:
        if is_term:
            out.append((is_term, payload))
            continue
        assert isinstance(payload, EscapeToken)
        if payload.kind != "TEXT" or "Notion" not in payload.raw:
            out.append((is_term, payload))
            continue
        raw = payload.raw
        last = 0
        matched = False
        for match in _JP_SCROLL_NOTION_RE.finditer(raw):
            matched = True
            start, end = match.span()
            if start > last:
                out.append((False, EscapeToken(kind="TEXT", raw=raw[last:start])))
            tok_txt = raw[start:end]
            out.append((False, EscapeToken(kind="ESCAPE_YANFLY", raw=tok_txt, code_key=tok_txt)))
            last = end
        if not matched:
            out.append((False, payload))
        elif last < len(raw):
            out.append((False, EscapeToken(kind="TEXT", raw=raw[last:])))
    return out


def shield_text(
    text: str,
    *,
    mode: ShieldMode = "free_plain",
    protected_terms: Iterable[str] = (),
    term_replacements: Mapping[str, str] | None = None,
    normalize: bool = True,
    ignore_case: bool | None = None,
    bucket: UnitBucket = "DIALOGUE",
    custom_tags: Iterable[str] = (),
    source_lang: str = "en",
    enable_mz_slug_macros: bool = True,
) -> ShieldedPayload:
    """Normalize and mask MV escape codes and optional database terms."""
    custom_tag_set = _normalize_custom_tags(custom_tags)
    reusable_tokens: Sequence[EscapeToken] | None = None
    if normalize:
        state, reusable_tokens = _normalize_for_translation_with_tokens(
            text,
            bucket=bucket,
            custom_tags=custom_tag_set,
            source_lang=source_lang,
            enable_mz_slug_macros=enable_mz_slug_macros,
        )
    else:
        state = NormalizationState(original_text=text, normalized_body=text)
    if state.skip_translation:
        return ShieldedPayload(
            mode=mode,
            masked_text=text,
            skip_translation=True,
            normalization=state,
        )

    terms_tuple = protected_terms if isinstance(protected_terms, tuple) else tuple(protected_terms)
    resolved_replacements: dict[str, str] | None = None
    if term_replacements:
        cleaned_replacements = {
            k.strip(): v for k, v in term_replacements.items() if k.strip() and v
        }
        if cleaned_replacements:
            resolved_replacements = cleaned_replacements
            terms_tuple = (*terms_tuple, *cleaned_replacements.keys())
    if source_lang == "ja" and bucket == "SCROLL":
        scroll_defaults = {
            src_k: dst_v
            for src_k, dst_v in _JP_SCROLL_DEFAULT_REPLACEMENTS
            if resolved_replacements is None or src_k not in resolved_replacements
        }
        if scroll_defaults:
            resolved_replacements = {**(resolved_replacements or {}), **scroll_defaults}
            terms_tuple = (*terms_tuple, *scroll_defaults.keys())
    sorted_terms = _prepare_sorted_terms(terms_tuple) if terms_tuple else ()
    leading_tags = ""
    trailing_tags = ""
    body_for_mask = state.normalized_body
    if mode == "free_plain":
        leading_tags, body_for_mask, trailing_tags = _peel_free_plain_outer_tags(
            state.normalized_body
        )

    if reusable_tokens is not None and body_for_mask == state.normalized_body:
        tokens = reusable_tokens
    else:
        tokens = tokenize_mv_escapes(
            body_for_mask,
            custom_tags=custom_tag_set,
            enable_mz_slug_macros=enable_mz_slug_macros,
        )
    case_insensitive = state.was_all_caps if ignore_case is None else ignore_case
    items = split_text_with_terms(tokens, sorted_terms, ignore_case=case_insensitive)
    items = _protect_urls_and_domains(items)
    if source_lang == "ja" and bucket == "SCROLL":
        items = _protect_jp_scroll_notion(items)
    if source_lang == "ja" and mode in ("free_html", "free_plain"):
        items = _protect_jp_stat_acronyms(items)
    if mode in ("free_html", "free_plain"):
        items = protect_inline_entities(items, case_insensitive=case_insensitive, bucket=bucket)

    name_map: dict[str, str] = {}
    pair_map: dict[str, tuple[str, str, bool, bool]] = {}
    void_spacing: dict[str, tuple[bool, bool]] = {}
    pair_outer_spacing: dict[str, tuple[bool, bool]] = {}
    if mode == "free_html":
        masked, inline_map, name_map, pair_map, void_spacing, pair_outer_spacing = _mask_free_html(
            items,
            state.normalized_body,
            bucket=bucket,
            term_replacements=resolved_replacements,
            source_lang=source_lang,
        )
    elif mode == "free_plain":
        masked, inline_map, name_map, void_spacing = _mask_free_plain(
            items,
            state.normalized_body,
            bucket=bucket,
            term_replacements=resolved_replacements,
            source_lang=source_lang,
        )
    elif mode == "ai":
        masked, inline_map = _mask_ai(
            items,
            state.normalized_body,
            void_spacing=void_spacing,
            custom_tag_set=custom_tag_set,
            term_replacements=resolved_replacements,
        )
    else:
        raise ValueError(f"Unsupported shield mode: {mode}")

    return ShieldedPayload(
        mode=mode,
        masked_text=masked,
        skip_translation=False,
        normalization=state,
        inline_map=inline_map,
        name_map=name_map,
        pair_map=pair_map,
        void_spacing=void_spacing,
        pair_outer_spacing=pair_outer_spacing,
        leading_tags=leading_tags,
        trailing_tags=trailing_tags,
    )


def _restore_ai_tags_with_spacing(
    body: str,
    lookup: dict[str, str],
    spacing_lookup: dict[str, tuple[bool, bool]],
) -> str:
    """Restore <X#> AI placeholders while recovering lost boundary spaces around \\fi/\\fb."""
    matches = list(_AI_TAG_RE.finditer(body))
    if not matches:
        return body

    rebuilt: list[str] = []
    pos = 0
    style_open: dict[str, bool] = {"\\fi": False, "\\fb": False}
    for m_idx, match in enumerate(matches):
        if match.start() > pos:
            rebuilt.append(body[pos : match.start()])
        pos = match.end()
        tag_id = f"<{match.group(1).upper()}>"
        orig = lookup.get(tag_id)
        if orig is None:
            rebuilt.append(match.group(0))
            continue

        had_before, had_after = spacing_lookup.get(tag_id, (False, False))
        is_entity_tag = tag_id.startswith(_AI_ENTITY_TAG_PREFIXES)
        prev_txt = "".join(rebuilt)
        if (had_before and _needs_leading_space(prev_txt, had_before)) or (
            is_entity_tag
            and prev_txt
            and prev_txt[-1].isalnum()
            and _JP_SCRIPT_RE.search(prev_txt[-1]) is None
            and not _is_tight_prefix_escape(orig)
        ):
            rebuilt.append(" ")

        next_end = matches[m_idx + 1].start() if m_idx + 1 < len(matches) else len(body)
        orig_lower = orig.lower()
        is_nonreset_color = orig_lower.startswith("\\c[") and orig_lower != "\\c[0]"
        is_opening_style = False
        if orig_lower in ("\\fr", "\\resetfont"):
            style_open["\\fi"] = False
            style_open["\\fb"] = False
        elif orig_lower in _AI_SPACE_RESTORE_KEYS:
            is_opening_style = not style_open[orig_lower]
            style_open[orig_lower] = is_opening_style
        prev_has_space = bool(prev_txt) and prev_txt[-1] in (" ", "\t")
        skip_style_trail_space = (
            is_opening_style and not had_before and had_after and prev_has_space
        )
        if skip_style_trail_space:
            while pos < next_end and body[pos] in (" ", "\t"):
                pos += 1
        if (
            is_nonreset_color
            and not had_after
            and tag_id in spacing_lookup
            and pos < next_end
            and body[pos : pos + 1] == " "
            and pos + 1 < next_end
            and body[pos + 1].isalpha()
        ):
            pos += 1
        next_part = body[pos:next_end]
        effective_next = next_part
        if not effective_next and m_idx + 1 < len(matches):
            next_tag = f"<{matches[m_idx + 1].group(1).upper()}>"
            effective_next = lookup.get(next_tag, "")
        if (
            skip_style_trail_space
            and effective_next
            and effective_next[0].isascii()
            and effective_next[0].isalpha()
        ):
            # Shift space right so MV/MZ obtainEscapeCode does not swallow \fi/\fb + word.
            if prev_txt.endswith(" ") and prev_txt.rsplit("\n", 1)[-1].strip(" \t"):
                for r_idx in range(len(rebuilt) - 1, -1, -1):
                    if rebuilt[r_idx]:
                        rebuilt[r_idx] = rebuilt[r_idx][:-1]
                        break
            skip_style_trail_space = False
        rebuilt.append(orig)
        if (
            had_after
            and not skip_style_trail_space
            and _needs_trailing_space(effective_next, had_after)
            and not (
                bool(prev_txt)
                and prev_txt[-1].isalpha()
                and bool(_AI_MIDWORD_CLITIC_RE.match(next_part))
            )
        ) or (
            is_entity_tag
            and next_part
            and next_part[0].isalnum()
            and _JP_SCRIPT_RE.search(next_part[0]) is None
            and _AI_MIDWORD_CLITIC_RE.match(next_part) is None
            and not (
                tag_id.startswith("<T")
                and next_part[0] in ("s", "S")
                and (len(next_part) == 1 or not next_part[1].isalpha())
            )
        ):
            rebuilt.append(" ")

    if pos < len(body):
        rebuilt.append(body[pos:])
    return "".join(rebuilt)


_LEAD_SPACE_PREV_RE = re.compile(r"[A-Za-z0-9,;:.!?)\]…—–\"'”’»~]$")
_TRAIL_SPACE_NEXT_CHARS: frozenset[str] = frozenset("(\"“'‘")


def _needs_leading_space(prev_txt: str, had_before: bool) -> bool:
    return (
        had_before
        and bool(prev_txt)
        and not prev_txt[-1].isspace()
        and bool(_LEAD_SPACE_PREV_RE.search(prev_txt))
    )


def _needs_trailing_space(next_part: str, had_after: bool) -> bool:
    return (
        had_after
        and bool(next_part)
        and not next_part[0].isspace()
        and (next_part[0].isalnum() or next_part[0] in _TRAIL_SPACE_NEXT_CHARS)
    )


def _split_html_paired_tags(body: str) -> list[str]:
    parts: list[str] = []
    last = 0
    for match in _HTML_BOLD_RE.finditer(body):
        parts.append(body[last : match.start()])
        parts.append(match.group(0))
        last = match.end()
    parts.append(body[last:])
    return parts


_SPURIOUS_TAG_LEAD_SPACE_RE = re.compile(r'(?:(?<=^)|(?<=["\'(\[{“‘«]))[ \t]+$')
_SPURIOUS_TAG_TRAIL_SPACE_RE = re.compile(r'^[ \t]+(?=["\')\]}”’».,!?:;]|$)')


def _trim_rebuilt_trailing_spurious_space(rebuilt: list[str]) -> None:
    """Trim MT-inserted space right after string start or opening quote/bracket."""
    prev_txt = "".join(rebuilt)
    match = _SPURIOUS_TAG_LEAD_SPACE_RE.search(prev_txt)
    if match is None:
        return
    remaining = len(match.group(0))
    for r_idx in range(len(rebuilt) - 1, -1, -1):
        if remaining <= 0:
            break
        chunk = rebuilt[r_idx]
        if not chunk:
            continue
        if len(chunk) <= remaining:
            remaining -= len(chunk)
            rebuilt[r_idx] = ""
        else:
            rebuilt[r_idx] = chunk[:-remaining]
            remaining = 0


def _restore_bold_tags_with_spacing(
    body: str,
    pair_map: dict[str, tuple[str, str, bool, bool]],
    pair_outer_spacing: dict[str, tuple[bool, bool]],
) -> str:
    while _HTML_BOLD_RE.search(body):
        parts = _split_html_paired_tags(body)
        if len(parts) == 1:
            break
        rebuilt: list[str] = []
        changed = False
        for idx, part in enumerate(parts):
            if idx % 2 == 0:
                rebuilt.append(part)
                continue
            m = _HTML_BOLD_RE.fullmatch(part)
            if m is None:
                rebuilt.append(part)
                continue
            tag_id, inner = m.group(2), m.group(3)
            entry = pair_map.get(tag_id)
            if entry is None:
                rebuilt.append(part)
                continue
            changed = True
            open_code, close_code, had_lead, had_trail = entry
            had_before, had_after = pair_outer_spacing.get(tag_id, (False, False))
            if not had_lead:
                inner = inner.lstrip(" ")
            elif not inner.startswith(" "):
                if not had_before:
                    for r_idx in range(len(rebuilt) - 1, -1, -1):
                        if rebuilt[r_idx]:
                            rebuilt[r_idx] = rebuilt[r_idx].removesuffix(" ")
                            break
                inner = f" {inner}"
            if not had_trail:
                inner = inner.rstrip(" ")
            elif not inner.endswith(" "):
                if not had_after and idx + 1 < len(parts) and parts[idx + 1].startswith(" "):
                    parts[idx + 1] = parts[idx + 1][1:]
                inner = f"{inner} "
            if not had_before:
                _trim_rebuilt_trailing_spurious_space(rebuilt)
            if _needs_leading_space("".join(rebuilt), had_before):
                rebuilt.append(" ")
            rebuilt.append(f"{open_code}{inner}{close_code}")
            if not had_after and idx + 1 < len(parts):
                parts[idx + 1] = _SPURIOUS_TAG_TRAIL_SPACE_RE.sub("", parts[idx + 1])
            next_part = parts[idx + 1] if idx + 1 < len(parts) else ""
            if _needs_trailing_space(next_part, had_after):
                rebuilt.append(" ")
        updated = "".join(rebuilt)
        if not changed or updated == body:
            break
        body = updated
    return body


_TIGHT_PREFIX_CODES: tuple[str, ...] = (
    "\\c[",
    "\\i[",
    "\\ii[",
    "\\iw[",
    "\\ia[",
    "\\is[",
    "\\fi",
    "\\fb",
    "\\fs[",
    "\\shake",
    "\\{",
    "\\}",
    "<b>",
    "<i>",
)


_TIGHT_LAYOUT_EXACT_CODES: frozenset[str] = frozenset(
    {"<br>", "<line break>", "<center>", "<left>", "<right>"}
)
_TIGHT_LAYOUT_PREFIX_CODES: tuple[str, ...] = ("<auto", "<position:")


def _is_tight_prefix_escape(orig: str) -> bool:
    lower = orig.lower()
    if lower in ("\\c[0]", "\\c"):
        return False
    if lower.startswith(_TIGHT_PREFIX_CODES):
        return True
    if lower in _TIGHT_LAYOUT_EXACT_CODES or lower.startswith(_TIGHT_LAYOUT_PREFIX_CODES):
        return True
    angle_m = _CUSTOM_ANGLE_TAG_RE.fullmatch(orig)
    if angle_m is not None and not angle_m.group(1):
        return True
    bracket_m = _CUSTOM_BRACKET_TAG_RE.fullmatch(orig)
    return bracket_m is not None and not bracket_m.group(1)


def _needs_void_word_guard_before(
    prev_txt: str,
    orig: str,
    *,
    had_before: bool = True,
) -> bool:
    if not prev_txt or not orig or _is_tight_prefix_escape(orig):
        return False
    prev_ch = prev_txt[-1]
    if not prev_ch.isalnum():
        return False
    if not had_before and _JP_SCRIPT_RE.search(prev_ch) is not None:
        return False
    return orig[0].isalnum() or orig.lower().startswith(("\\n[", "\\p["))


def _needs_void_word_guard_after(
    next_part: str,
    orig: str,
    *,
    had_after: bool = True,
) -> bool:
    if not next_part or not orig or _is_tight_prefix_escape(orig):
        return False
    lower_orig = orig.lower()
    if (
        not had_after
        and orig.startswith("\\")
        and not lower_orig.startswith(("\\n[", "\\p[", "\\v["))
    ):
        return False
    next_ch = next_part[0]
    if not next_ch.isalnum():
        return False
    if not had_after and _JP_SCRIPT_RE.search(next_ch) is not None:
        return False
    return orig[-1].isalnum() or lower_orig.startswith(("\\n[", "\\p["))


def _restore_void_tags_with_spacing(
    body: str,
    inline_map: dict[str, str],
    void_spacing: dict[str, tuple[bool, bool]],
) -> str:
    parts = _HTML_VOID_SPLIT_RE.split(body)
    if len(parts) == 1:
        return body

    rebuilt: list[str] = []
    strip_next_leading_space = False
    for idx in range(len(parts)):
        part = parts[idx]
        if idx % 2 == 0:
            if strip_next_leading_space:
                strip_next_leading_space = False
                if part.startswith(" "):
                    stripped = part.lstrip(" ")
                    if stripped and not stripped.startswith(("\n", "\r")):
                        part = stripped
            rebuilt.append(part)
            continue
        id_match = _HTML_VOID_RE.fullmatch(part)
        if id_match is None:
            rebuilt.append(part)
            continue
        tag_id = id_match.group(1)
        orig = inline_map.get(tag_id)
        if orig is None:
            rebuilt.append(part)
            continue
        had_before, had_after = void_spacing.get(tag_id, (False, False))
        if not had_before:
            _trim_rebuilt_trailing_spurious_space(rebuilt)
        prev_txt = "".join(rebuilt)
        if _needs_leading_space(prev_txt, had_before) or _needs_void_word_guard_before(
            prev_txt, orig, had_before=had_before
        ):
            rebuilt.append(" ")
        rebuilt.append(orig)
        if not had_after and idx + 1 < len(parts):
            parts[idx + 1] = _SPURIOUS_TAG_TRAIL_SPACE_RE.sub("", parts[idx + 1])
        next_part = parts[idx + 1] if idx + 1 < len(parts) else ""
        is_glued_clitic_after = (
            bool(next_part)
            and bool(orig)
            and not _is_tight_prefix_escape(orig)
            and (orig[-1].isalnum() or orig.lower().startswith(("\\n[", "\\p[", "\\v[")))
            and _AI_MIDWORD_CLITIC_RE.match(next_part) is not None
        )
        if not is_glued_clitic_after and (
            _needs_trailing_space(next_part, had_after)
            or (had_after and next_part.startswith(("\\fi", "\\fb", "\\FI", "\\FB")))
            or _needs_void_word_guard_after(next_part, orig, had_after=had_after)
        ):
            rebuilt.append(" ")
        elif not had_after and _is_tight_prefix_escape(orig):
            strip_next_leading_space = True
    return "".join(rebuilt)


_NAME_MAP_LEFT_BOUND = rf"(?<![{_LATIN_WORD_CLASS}])"
_NAME_MAP_RIGHT_BOUND = rf"(?=(?:nya|ku|mu|kah|lah|tah|pun)?(?![{_LATIN_WORD_CLASS}]))"
_ID_COLLISION_DUMMY_NAMES_LOWER: frozenset[str] = frozenset(
    k.casefold() for k in _ID_COLLISION_DUMMY_NAMES
)
_ID_CLITIC_SUFFIX_RE = re.compile(
    rf"(?:nya|ku|mu|kah|lah|tah|pun)(?![{_LATIN_WORD_CLASS}])",
    re.IGNORECASE,
)
_ID_COLLISION_PRECEDING_RE = re.compile(
    rf"(?<![{_LATIN_WORD_CLASS}])(?:"
    r"dunia|alam|ruang|realitas|citra|jagat|identitas|uang"
    r"|bayangan|sosok|wujud|ilusi|pantulan|refleksi|simulasi|karakter|avatar"
    r"|makhluk|roh|jiwa|arwah|hantu|tubuh|bentuk|wajah|suara|cahaya|kabut"
    r"|media|jaringan|layar|kawasan|tempat|kota|negeri|semu|gaib"
    r")\s+$",
    re.IGNORECASE,
)


def _restore_name_map(
    body: str,
    name_map: Mapping[str, str],
    *,
    strip_jp_dummy_pad: bool = False,
) -> str:
    """Restore dummy proper-noun placeholders in one single regex pass without chaining."""
    if not name_map:
        return body
    keys = sorted(name_map.keys(), key=len, reverse=True)
    exact_lookup = {k: name_map[k] for k in keys}
    ci_lookup: dict[str, str] = {}
    for k in keys:
        if (
            k in _ID_COLLISION_DUMMY_NAMES
            and re.search(
                rf"{_NAME_MAP_LEFT_BOUND}{re.escape(k)}{_NAME_MAP_RIGHT_BOUND}",
                body,
            )
            is not None
        ):
            continue
        ci_lookup[k.casefold()] = name_map[k]
    pat = re.compile(
        _NAME_MAP_LEFT_BOUND
        + r"(?:"
        + "|".join(re.escape(k) for k in keys)
        + r")"
        + _NAME_MAP_RIGHT_BOUND,
        re.IGNORECASE,
    )

    def _is_jp_pad_char(ch: str) -> bool:
        return (
            bool(ch)
            and ch not in _JP_DUMMY_PAD_EXCLUDED_CHARS
            and _JP_SCRIPT_RE.search(ch) is not None
        )

    def _resolve_token(m: re.Match[str]) -> tuple[str, bool]:
        tok = m.group(0)
        folded = tok.casefold()
        if folded in _ID_COLLISION_DUMMY_NAMES_LOWER:
            if _ID_CLITIC_SUFFIX_RE.match(body, m.end()) is not None:
                return tok, False
            if tok.islower() and _ID_COLLISION_PRECEDING_RE.search(body[: m.start()]) is not None:
                return tok, False
        if tok in exact_lookup:
            return exact_lookup[tok], True
        if folded in ci_lookup:
            return ci_lookup[folded], True
        return tok, False

    if not strip_jp_dummy_pad:
        return pat.sub(lambda m: _resolve_token(m)[0], body)

    parts: list[str] = []
    pos = 0
    body_len = len(body)
    for m in pat.finditer(body):
        rep, replaced = _resolve_token(m)
        seg_start = m.start()
        seg_end = m.end()
        if replaced:
            if (
                seg_start - 1 > pos
                and body[seg_start - 1] == " "
                and _is_jp_pad_char(body[seg_start - 2])
            ):
                seg_start -= 1
            if (
                seg_end + 1 < body_len
                and body[seg_end] == " "
                and _is_jp_pad_char(body[seg_end + 1])
            ):
                seg_end += 1
        parts.append(body[pos:seg_start])
        parts.append(rep)
        pos = seg_end
    parts.append(body[pos:])
    return "".join(parts)


_ESCAPED_FREE_HTML_TAG_RE = re.compile(
    r"&lt;(/?)(b|i|strong|x)"
    r"((?:\s+id\s*=\s*(?:&quot;|\"|&#39;|')?(\d+)(?:&quot;|\"|&#39;|')?)?\s*/?)&gt;",
    re.IGNORECASE,
)


def _unescape_known_free_html_placeholders(
    body: str,
    pair_map: Mapping[str, object],
    inline_map: Mapping[str, str],
) -> str:
    """Unescape entity-encoded placeholder tags only for IDs belonging to this payload."""
    if "&lt;" not in body:
        return body
    known_pair_ids = set(pair_map.keys())
    known_inline_ids = set(inline_map.keys())
    present_open_pair_ids = {
        m.group(2)
        for m in re.finditer(
            r"<(b|i|strong)\s+id\s*=\s*['\"]?(\d+)['\"]?\s*>",
            body,
            re.IGNORECASE,
        )
    }
    present_x = {
        m.group(1)
        for m in re.finditer(r"<x\s+id\s*=\s*['\"]?(\d+)['\"]?\s*/?>", body, re.IGNORECASE)
    }
    # Track open tag stack so crossed closers stay escaped (strict LIFO nesting).
    open_pair_stack: list[str] = []
    pair_tag_names = frozenset(("b", "i", "strong"))

    def _replace(match: re.Match[str]) -> str:
        slash, tag, rest, tag_id = match.groups()
        tag_l = tag.lower()
        if tag_l in pair_tag_names:
            if slash:
                if open_pair_stack and open_pair_stack[-1] == tag_l:
                    open_pair_stack.pop()
                    return f"</{tag}>"
                return match.group(0)
            if tag_id and tag_id in known_pair_ids and tag_id not in present_open_pair_ids:
                open_pair_stack.append(tag_l)
                return f"<{tag}{html.unescape(rest)}>"
            return match.group(0)
        if tag_id and tag_id in known_inline_ids and tag_id not in present_x:
            return f"<{slash}{tag}{html.unescape(rest)}>"
        return match.group(0)

    return _ESCAPED_FREE_HTML_TAG_RE.sub(_replace, body)


def unshield_text(
    translated_masked: str,
    payload: ShieldedPayload,
    *,
    restore_norm: bool = True,
) -> str:
    """Restore masked placeholders/tags and optionally re-apply normalization state."""
    if payload.skip_translation:
        return payload.normalization.original_text

    body = translated_masked
    if payload.mode == "free_html":
        amp_tok: str | None = None
        pair_map = payload.pair_map
        inline_map = payload.inline_map
        has_raw_amp = any("&" in v for v in inline_map.values()) or any(
            "&" in entry[0] or "&" in entry[1] for entry in pair_map.values()
        )
        if has_raw_amp:
            idx = 0
            while f"\x00AMP{idx}\x00" in body:
                idx += 1
            amp_tok = f"\x00AMP{idx}\x00"
            inline_map = {k: v.replace("&", amp_tok) for k, v in inline_map.items()}
            pair_map = {
                k: (o.replace("&", amp_tok), c.replace("&", amp_tok), hl, ht)
                for k, (o, c, hl, ht) in pair_map.items()
            }
        body = _unescape_known_free_html_placeholders(body, pair_map, inline_map)
        # Restore paired tags before void tags so literal HTML <b>/</b>/<i>/</i>
        # inside <x id="..."/> never collide with paired closing tags.
        body = _restore_bold_tags_with_spacing(
            body,
            pair_map,
            payload.pair_outer_spacing,
        )
        body = _restore_void_tags_with_spacing(
            body,
            inline_map,
            payload.void_spacing,
        )
        body = html.unescape(body)
        if amp_tok is not None:
            body = body.replace(amp_tok, "&")
        has_jp_source = bool(_JP_SCRIPT_RE.search(payload.normalization.normalized_body))
        body = _restore_name_map(
            body,
            payload.name_map,
            strip_jp_dummy_pad=has_jp_source,
        )
    elif payload.mode == "free_plain":
        # Restore ZXC and sentinel digits before dummy names so adjacent tokens get word bounds.
        opaque_items = [(k, v) for k, v in payload.inline_map.items() if k.startswith("ZXC")]
        digit_items = [(k, v) for k, v in payload.inline_map.items() if k.isdigit()]
        legacy_name_map = {
            k: v
            for k, v in payload.inline_map.items()
            if not k.startswith("ZXC") and not k.isdigit()
        }

        for placeholder, original in sorted(opaque_items, key=lambda kv: -len(kv[0])):
            suffix = placeholder[3:]
            pad_before, pad_after = payload.void_spacing.get(placeholder, (False, False))
            lead_ws = r"[ \t]?" if pad_before else ""
            trail_ws = r"[ \t]?" if pad_after else ""
            pat = re.compile(
                rf"{lead_ws}ZXC\s*{re.escape(suffix)}(?!\d){trail_ws}",
                re.IGNORECASE,
            )
            if original.lower() in _AI_SPACE_RESTORE_KEYS:
                orig_space_before = not pad_before and bool(
                    re.search(rf"[ \t]{re.escape(placeholder)}(?!\d)", payload.masked_text)
                )
                orig_space_after = not pad_after and bool(
                    re.search(rf"{re.escape(placeholder)}(?!\d)[ \t]", payload.masked_text)
                )

                def _replace_style_tag(
                    match: re.Match[str],
                    *,
                    rep: str = original,
                    had_before: bool = orig_space_before,
                    had_after: bool = orig_space_after,
                ) -> str:
                    src = match.string
                    prev_txt = src[: match.start()]
                    next_part = src[match.end() :]
                    lead = " " if _needs_leading_space(prev_txt, had_before) else ""
                    # Preserve midword clitic glitches (e.g. favorit\fimu) for validator rejection.
                    trail = (
                        " "
                        if _needs_trailing_space(next_part, had_after)
                        and not (
                            bool(prev_txt)
                            and prev_txt[-1].isalpha()
                            and bool(_AI_MIDWORD_CLITIC_RE.match(next_part))
                        )
                        else ""
                    )
                    return f"{lead}{rep}{trail}"

                # Strip spurious space after closing \fi/\fb before punctuation/EOL.
                rebuilt_parts: list[str] = []
                last_end = 0
                for m in pat.finditer(body):
                    rebuilt_parts.append(body[last_end : m.start()])
                    rebuilt_parts.append(_replace_style_tag(m))
                    last_end = m.end()
                    if not pad_after:
                        trail_spurious = _SPURIOUS_TAG_TRAIL_SPACE_RE.match(body[last_end:])
                        if trail_spurious is not None:
                            last_end += trail_spurious.end()
                rebuilt_parts.append(body[last_end:])
                body = "".join(rebuilt_parts)
            else:
                orig_space_before = not pad_before and bool(
                    re.search(rf"[ \t]{re.escape(placeholder)}(?!\d)", payload.masked_text)
                )
                orig_space_after = not pad_after and bool(
                    re.search(rf"{re.escape(placeholder)}(?!\d)[ \t]", payload.masked_text)
                )
                rebuilt_parts = []
                last_end = 0
                for m in pat.finditer(body):
                    rebuilt_parts.append(body[last_end : m.start()])
                    if not pad_before and not orig_space_before:
                        _trim_rebuilt_trailing_spurious_space(rebuilt_parts)
                    rebuilt_parts.append(original)
                    last_end = m.end()
                    if not pad_after and not orig_space_after:
                        trail_spurious = _SPURIOUS_TAG_TRAIL_SPACE_RE.match(body[last_end:])
                        if trail_spurious is not None:
                            last_end += trail_spurious.end()
                rebuilt_parts.append(body[last_end:])
                body = "".join(rebuilt_parts)

        for placeholder, original in sorted(digit_items, key=lambda kv: -len(kv[0])):
            if 4 <= len(placeholder) <= 6 and placeholder.isdigit():
                pat = re.compile(
                    rf"(?<!\d){re.escape(placeholder[:-3])}[.,\s]?{re.escape(placeholder[-3:])}(?!\d)"
                )
            else:
                pat = re.compile(rf"(?<!\d){re.escape(placeholder)}(?!\d)")
            body = pat.sub(lambda _m, rep=original: rep, body)

        merged_name_map = {**legacy_name_map, **payload.name_map}
        has_jp_source = bool(_JP_SCRIPT_RE.search(payload.normalization.normalized_body))
        body = _restore_name_map(
            body,
            merged_name_map,
            strip_jp_dummy_pad=has_jp_source,
        )
        if payload.leading_tags or payload.trailing_tags:
            if payload.leading_tags.endswith((" ", "\t")):
                body = body.lstrip(" \t")
            if payload.trailing_tags.startswith((" ", "\t")):
                body = body.rstrip(" \t")
            body = f"{payload.leading_tags}{body}{payload.trailing_tags}"
    elif payload.mode == "ai":
        lookup = {k.upper(): v for k, v in payload.inline_map.items()}
        if payload.void_spacing or any(k.startswith(_AI_ENTITY_TAG_PREFIXES) for k in lookup):
            spacing_lookup = {k.upper(): v for k, v in payload.void_spacing.items()}
            body = _restore_ai_tags_with_spacing(body, lookup, spacing_lookup)
        else:
            body = _AI_TAG_RE.sub(
                lambda m: lookup.get(f"<{m.group(1).upper()}>", m.group(0)),
                body,
            )
    else:
        raise ValueError(f"Unsupported shield mode: {payload.mode}")

    if restore_norm:
        return restore_normalization(body, payload.normalization)
    return body


def make_dedup_key(
    bucket: UnitBucket,
    speaker: str,
    normalized_source: str,
    *,
    speaker_style: str | None = None,
) -> tuple[str, str, str]:
    """Build a context-scoped deduplication key preventing cross-bucket collisions."""
    if bucket == "DIALOGUE":
        register = speaker_style if speaker_style else speaker
    else:
        register = speaker_style if speaker_style else "neutral"
    return (bucket, register, normalized_source)


_FIRST_SECOND_PERSON_PRONOUN_RE = re.compile(
    r"\b(?:i|me|my|mine|myself|i'm|i've|i'd|i'll|you|your|yours|yourself|you're|you've|you'd|you'll|we|us|our|ours|we're)\b",
    re.IGNORECASE,
)
_JP_FALSE_POSITIVE_GUARD_RE = re.compile(r"私立|下僕|[\u4E00-\u9FFF]君|じゃない|じゃあ")
_JP_PRONOUN_OR_PARTICLE_RE = re.compile(
    r"(?:"
    r"わたくし|わたし|ワタシ|あたし|私"
    r"|ぼく|ボク|僕"
    r"|おれ|オレ|俺様|俺"
    r"|わし|ワシ|儂|拙者|うち|ウチ|自分"
    r"|あなた|貴方|あんた|きみ|君"
    r"|おまえ|お前|てめえ|貴様|お主|そなた|貴殿"
    r"|(?:だぜ|だぞ|わよ|かしら|ですわ|ござる|じゃ)(?=$|[。！？!?…\s」』）])"
    r")"
)


def is_neutral_cross_speaker_dialogue(
    normalized_source: str,
    *,
    speaker: str,
    speaker_style: str | None,
    pronoun_speakers: set[str] | frozenset[str] | None = None,
    source_lang: str = "en",
) -> bool:
    """Return True when a short dialogue line is safe to deduplicate across speakers."""
    if speaker_style:
        return False
    if pronoun_speakers:
        speaker_cands = _normalize_speaker_lookup_keys(speaker)
        if any(cand in pronoun_speakers for cand in speaker_cands):
            return False
        speaker_cand_set = set(speaker_cands)
        if any(
            cand in speaker_cand_set
            for entry in pronoun_speakers
            for cand in _normalize_speaker_lookup_keys(entry)
        ):
            return False
    if not normalized_source or len(normalized_source) > 80:
        return False
    if source_lang == "ja":
        cleaned = _JP_FALSE_POSITIVE_GUARD_RE.sub("", normalized_source)
        return not _JP_PRONOUN_OR_PARTICLE_RE.search(cleaned)
    return not _FIRST_SECOND_PERSON_PRONOUN_RE.search(normalized_source)


_EXEC_FULLWIDTH_TRANS = str.maketrans(
    "\uff3c\uffe5\uffe6\uff04\uff3b\uff3d\uff1c\uff1e\uff5b\uff5d",
    "\\\u00a5\u20a9$[]<>{}",
)
_EXEC_BRACKET_RE = re.compile(r"\\(?:js|eval|script)\s*(\\?\[|<<|<)", re.IGNORECASE)
_EXEC_EVALTEXT_RE = re.compile(r"\\evaltext\s*(<<|<)", re.IGNORECASE)
_EXEC_HTML_EVAL_OPEN_RE = re.compile(r"<\s*eval\b[^<>]*>", re.IGNORECASE)
_EXEC_HTML_EVAL_CLOSE_RE = re.compile(r"</\s*eval\s*>", re.IGNORECASE)
_EXEC_HTML_EVAL_EVENT_RE = re.compile(
    r"<!--|<\s*eval\b[^<>]*>|</\s*eval\s*>",
    re.IGNORECASE,
)
_EXEC_REGEX_PREFIX_KW = frozenset(
    {
        "return",
        "throw",
        "case",
        "in",
        "typeof",
        "void",
        "delete",
        "new",
        "yield",
        "await",
        "else",
        "do",
        "instanceof",
    }
)
_EXEC_WS_COLLAPSE_RE = re.compile(r"\s+")
_EXEC_PURE_NUM_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")
_EXEC_PREFIX_CASE_RE = re.compile(r"^(\\(?:evaltext|script|eval|js)|<\s*eval\b)", re.IGNORECASE)
_EXEC_CLOSE_EVAL_CASE_RE = re.compile(r"(</\s*eval\s*>)$", re.IGNORECASE)
_EXEC_EVASION_ZW_CHARS = (
    "\u200b",
    "\u00ad",
    "\u2060",
    "\ufeff",
    "\u200c",
    "\u200d",
    "\u200e",
    "\u200f",
    "\u202a",
    "\u202b",
    "\u202c",
    "\u202d",
    "\u202e",
    "\u2066",
    "\u2067",
    "\u2068",
    "\u2069",
    "\u061c",
    "\u034f",
    "\u180e",
)
_EXEC_EVASION_DELETE_TRANS = str.maketrans("", "", "".join(_EXEC_EVASION_ZW_CHARS))


_EXEC_FW_CHARS = (
    "\uff3c",
    "\uffe5",
    "\uffe6",
    "\uff04",
    "\uff3b",
    "\uff3d",
    "\uff1c",
    "\uff1e",
    "\uff5b",
    "\uff5d",
)


def _normalize_exec_scan_text(text: str) -> str:
    if not text:
        return ""
    out = text
    if any(ch in out for ch in _EXEC_FW_CHARS):
        out = out.translate(_EXEC_FULLWIDTH_TRANS)
    if any(ch in out for ch in _EXEC_EVASION_ZW_CHARS):
        out = out.translate(_EXEC_EVASION_DELETE_TRANS)
    return out


_EXEC_COND_HEADER_KW = frozenset({"if", "while", "for", "with"})
_EXEC_REGEX_KW_LAST_CHARS = frozenset("netofsywde")
_EXEC_REGEX_PREFIX_CHARS = frozenset("([{:,;!?&|~^+-*%<=>}/")
_EXEC_REGEX_FAST_CHECK = frozenset(" \t\r\n\v\f([{:,;!?&|~^+-*%<=>}/)netofsywde")
_EXEC_ANGLE_SHIFT_NEXT_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_$(\"'`+-!~=> \t\r\n\v\f"
)


def _advance_eff_prev_idx(text: str, floor: int, end_pos: int, eff_prev_idx: int) -> int:
    k = end_pos - 1
    while k >= floor and text[k].isspace():
        k -= 1
    return k if k >= floor else eff_prev_idx


def _is_member_access_dot(text: str, floor: int, dot_idx: int) -> bool:
    """Return True when `text[dot_idx]` is a property-access `.` (not `...` spread)."""
    if dot_idx < floor or text[dot_idx] != ".":
        return False
    return not (dot_idx - 2 >= floor and text[dot_idx - 1] == "." and text[dot_idx - 2] == ".")


def _prev_js_line_start(text: str, floor: int, idx: int) -> int:
    nl_n = text.rfind("\n", floor, idx + 1)
    nl_r = text.rfind("\r", floor, idx + 1)
    start = max(floor, nl_n + 1, nl_r + 1)
    if not text.isascii():
        nl_ls = text.rfind("\u2028", start, idx + 1)
        nl_ps = text.rfind("\u2029", start, idx + 1)
        start = max(start, nl_ls + 1, nl_ps + 1)
    return start


def _find_js_block_comment_open(text: str, floor: int, close_star_idx: int) -> int:
    """Find the outermost `/*` matching `*/` at `close_star_idx` linearly."""
    last_open = text.rfind("/*", floor, close_star_idx)
    if last_open == -1:
        return -1
    prev_close = text.rfind("*/", floor, last_open)
    if prev_close != -1:
        if prev_close > floor and text[prev_close - 1] == "/":
            prev_prev_close = text.rfind("*/", floor, prev_close - 1)
            earlier_from = floor if prev_prev_close == -1 else prev_prev_close + 2
            bound = (
                prev_close - 1
                if text.find("/*", earlier_from, prev_close - 1) == -1
                else prev_close + 2
            )
        else:
            bound = prev_close + 2
    else:
        bound = floor

    search_pos = bound
    while True:
        cand = text.find("/*", search_pos, last_open)
        if cand == -1:
            return last_open
        line_start = _prev_js_line_start(text, floor, cand)
        q: str | None = None
        in_lc = False
        k = line_start
        while k < cand:
            c = text[k]
            if q is not None:
                if c == "\\" and k + 1 < cand:
                    k += 2
                    continue
                if c == q:
                    q = None
                k += 1
                continue
            if c == "/" and k + 1 < cand and text[k + 1] == "/":
                in_lc = True
                break
            if c in ("'", '"', "`"):
                q = c
            k += 1
        if not in_lc and q is None:
            return cand
        if in_lc:
            nl_n = text.find("\n", cand + 2, last_open)
            nl_r = text.find("\r", cand + 2, last_open)
            if nl_n != -1 and nl_r != -1:
                search_pos = min(nl_n, nl_r) + 1
            elif nl_n != -1 or nl_r != -1:
                search_pos = (nl_n if nl_n != -1 else nl_r) + 1
            else:
                return last_open
        else:
            j = cand + 2
            while j < last_open:
                cj = text[j]
                if cj in ("\n", "\r"):
                    j += 1
                    break
                if cj == "\\" and j + 1 < last_open:
                    j += 2
                    continue
                if cj == q:
                    j += 1
                    break
                j += 1
            search_pos = j


def _strip_js_line_comment_on_line(text: str, floor: int, idx: int) -> int | None:
    """If `idx` lies inside a trailing `// ...` comment on its line, return index before `//`."""
    line_start = _prev_js_line_start(text, floor, idx)
    line_end = idx + 1
    if text.find("//", line_start, line_end) == -1:
        return None
    k = line_start
    first_close = text.find("*/", line_start, line_end)
    if first_close != -1:
        open_before = _find_js_block_comment_open(text, floor, first_close)
        if open_before != -1 and open_before < line_start:
            k = first_close + 2
    q: str | None = None
    in_bc = False
    while k < line_end:
        c = text[k]
        if in_bc:
            if c == "*" and k + 1 < line_end and text[k + 1] == "/":
                in_bc = False
                k += 2
                continue
            k += 1
            continue
        if q is not None:
            if c == "\\" and k + 1 < line_end:
                k += 2
                continue
            if c == q:
                q = None
            k += 1
            continue
        if c == "/" and k + 1 < line_end:
            nxt = text[k + 1]
            if nxt == "/":
                return k - 1
            if nxt == "*":
                in_bc = True
                k += 2
                continue
        elif c in ("'", '"', "`"):
            q = c
        k += 1
    return None


def _skip_ws_and_block_comments_back(text: str, floor: int, idx: int) -> int:
    while idx >= floor:
        crossed_nl = False
        while idx >= floor and text[idx].isspace():
            if text[idx] in ("\n", "\r", "\u2028", "\u2029"):
                crossed_nl = True
            idx -= 1
        if idx < floor:
            break
        if crossed_nl:
            lc_before = _strip_js_line_comment_on_line(text, floor, idx)
            if lc_before is not None:
                idx = lc_before
                continue
        if idx - 1 >= floor and text[idx] == "/" and text[idx - 1] == "*":
            open_c = _find_js_block_comment_open(text, floor, idx - 1)
            if open_c == -1:
                break
            idx = open_c - 1
            continue
        break
    return idx


def _preceding_word_is_in(text: str, start: int, end_pos: int, words: frozenset[str]) -> bool:
    j = end_pos - 1
    if j >= start and (text[j] == "/" or text[j].isspace()):
        j = _skip_ws_and_block_comments_back(text, start, j)
    if j < start:
        return False
    w_end = j + 1
    while j >= start and (text[j].isalnum() or text[j] in ("_", "$")):
        j -= 1
    if j + 1 == w_end:
        return False
    if text[j + 1 : w_end] not in words:
        return False
    p = j
    if p >= start and (text[p] == "/" or text[p].isspace()):
        p = _skip_ws_and_block_comments_back(text, start, p)
    return not _is_member_access_dot(text, start, p)


def _is_regex_slash_start(
    text: str,
    start: int,
    slash_idx: int,
    *,
    after_cond_paren: bool = False,
    eff_prev_idx: int | None = None,
    prev_was_regex: bool = False,
) -> bool:
    if eff_prev_idx is not None:
        j = eff_prev_idx
    else:
        j = slash_idx - 1
        if j >= start and (text[j] == "/" or text[j].isspace()):
            j = _skip_ws_and_block_comments_back(text, start, j)
    if j < start:
        return True
    prev_ch = text[j]
    if prev_ch == "/":
        return not prev_was_regex
    if prev_ch in ("+", "-"):
        k = j
        while k >= start and text[k] == prev_ch:
            k -= 1
        return ((j - k) % 2) == 1
    if prev_ch in _EXEC_REGEX_PREFIX_CHARS:
        return True
    if prev_ch == ")":
        return after_cond_paren
    if prev_ch in _EXEC_REGEX_KW_LAST_CHARS:
        end_w = j + 1
        while j >= start and (text[j].isalnum() or text[j] in ("_", "$")):
            j -= 1
        word_start = j + 1
        if text[word_start:end_w] not in _EXEC_REGEX_PREFIX_KW:
            return False
        p = j
        if p >= start and (text[p] == "/" or text[p].isspace()):
            p = _skip_ws_and_block_comments_back(text, start, p)
        return not _is_member_access_dot(text, start, p)
    return False


def _scan_js_regex_end(
    text: str,
    slash_idx: int,
    n: int,
    *,
    dead_state: dict[str, int] | None = None,
) -> int | None:
    """Return index immediately after closing `/` (and flags), or None if unclosed on line."""
    eol = n
    if dead_state is not None:
        c_start = dead_state.get("rx_line_start", -1)
        c_eol = dead_state.get("rx_line_eol", -1)
        if c_start <= slash_idx <= c_eol:
            eol = c_eol
        else:
            nl_r = text.find("\r", slash_idx, n)
            nl_n = text.find("\n", slash_idx, n)
            eol = n
            if nl_r != -1:
                eol = min(eol, nl_r)
            if nl_n != -1:
                eol = min(eol, nl_n)
            prev_r = text.rfind("\r", 0, slash_idx)
            prev_n = text.rfind("\n", 0, slash_idx)
            dead_state["rx_line_start"] = max(prev_r, prev_n) + 1
            dead_state["rx_line_eol"] = eol
        if dead_state.get("rx_no_slash_eol", -1) == eol and slash_idx + 1 >= dead_state.get(
            "rx_no_slash_from", n
        ):
            return None
    scan_limit = min(n, eol)
    dead_lb_active = dead_state is not None and dead_state.get("rx_dead_lb_eol", -1) == eol
    dead_lb_start = dead_state.get("rx_dead_lb_start", -1) if dead_lb_active else -1
    dead_lb_end = dead_state.get("rx_dead_lb_end", -1) if dead_lb_active else -1

    j = slash_idx + 1
    in_class = False
    first_lb = -1
    last_rb = -1
    last_slash = -1
    while j < scan_limit:
        c = text[j]
        if c == "\n" or c == "\r":
            break
        if c == "\\" and j + 1 < scan_limit:
            if text[j + 1] in ("\r", "\n"):
                break
            j += 2
            continue
        if c == "[":
            if not in_class:
                if dead_lb_active and dead_lb_start <= j <= dead_lb_end:
                    return None
                if first_lb == -1:
                    first_lb = j
                in_class = True
        elif c == "]":
            if in_class:
                in_class = False
                last_rb = j
        elif c == "/":
            last_slash = j
            if not in_class:
                j += 1
                while j < n and text[j].isalpha():
                    j += 1
                return j
        j += 1
    if dead_state is not None:
        if last_slash == -1:
            if dead_state.get("rx_no_slash_eol", -1) == eol:
                dead_state["rx_no_slash_from"] = min(dead_state["rx_no_slash_from"], slash_idx + 1)
            else:
                dead_state["rx_no_slash_eol"] = eol
                dead_state["rx_no_slash_from"] = slash_idx + 1
        elif first_lb != -1 and (in_class or last_rb > last_slash):
            lb_end = scan_limit if in_class else last_slash
            if dead_state.get("rx_dead_lb_eol", -1) == eol:
                dead_state["rx_dead_lb_start"] = min(dead_state["rx_dead_lb_start"], first_lb)
                dead_state["rx_dead_lb_end"] = max(dead_state["rx_dead_lb_end"], lb_end)
            else:
                dead_state["rx_dead_lb_eol"] = eol
                dead_state["rx_dead_lb_start"] = first_lb
                dead_state["rx_dead_lb_end"] = lb_end
    return None


def _scan_html_eval_end(text: str, start: int) -> tuple[int, bool]:
    """Scan nested `<eval>...</eval>` linearly, ignoring `</eval>` inside HTML comments."""
    n = len(text)
    depth = 1
    scan_pos = start
    while depth > 0:
        m_ev = _EXEC_HTML_EVAL_EVENT_RE.search(text, scan_pos)
        if m_ev is None:
            return n, True
        tok = m_ev.group(0)
        if tok == "<!--":
            end_c = text.find("-->", m_ev.end())
            if end_c == -1:
                return n, True
            scan_pos = end_c + 3
        elif tok.startswith("</"):
            depth -= 1
            scan_pos = m_ev.end()
        else:
            depth += 1
            scan_pos = m_ev.end()
    return scan_pos, False


_EXEC_BALANCED_SKIP_CACHE: dict[tuple[str, str], re.Pattern[str]] = {}


def _balanced_skip_re(open_ch: str, close_ch: str) -> re.Pattern[str]:
    key = (open_ch, close_ch)
    pat = _EXEC_BALANCED_SKIP_CACHE.get(key)
    if pat is None:
        chars = {"'", '"', "`", "(", ")", "{", "}", open_ch, close_ch}
        escaped = "".join(re.escape(c) for c in sorted(chars))
        lb_chars = "".join(re.escape(c) for c in sorted(_EXEC_REGEX_FAST_CHECK | {open_ch}))
        # Skip division `/` directly in C; emit `/` only for comments (`//`, `/*`),
        # immediately after `*/`, string start, or positions that could start a JS regex.
        pat = re.compile(rf"[{escaped}]|/(?=[/*])|(?<=[{lb_chars}])/|(?<=\*/)/|\A/")
        _EXEC_BALANCED_SKIP_CACHE[key] = pat
    return pat


def _scan_balanced_delim(text: str, start: int, open_ch: str, close_ch: str) -> int:
    """Scan balanced open/close delimiters linearly, respecting strings, comments, and regex."""
    depth = 1
    quote: str | None = None
    idx = start
    n = len(text)
    regex_failed_line_end = -1
    skip_re = _balanced_skip_re(open_ch, close_ch)
    fast_regex_check = _EXEC_REGEX_FAST_CHECK
    text_find = text.find
    tpl_brace_stack: list[int] = []
    sub_brace = 0
    cond_paren_stack: list[bool] = []
    last_closed_cond_paren_end = -1
    eff_prev_idx = -1
    last_regex_end_idx = -1
    prev_scan_floor = start
    match_iter = skip_re.finditer(text, start)
    for m in match_iter:
        m_pos = m.start()
        if m_pos < idx:
            continue
        if quote is not None:
            # Advance char-by-char inside the active quote starting from `idx`.
            while idx < n and quote is not None:
                ch = text[idx]
                if ch == "\\" and idx + 1 < n:
                    idx += 2
                    continue
                if quote == "`" and ch == "$" and idx + 1 < n and text[idx + 1] == "{":
                    if open_ch == "{":
                        tpl_brace_stack.append(depth)
                        depth += 1
                    else:
                        tpl_brace_stack.append(sub_brace)
                        sub_brace += 1
                    quote = None
                    idx += 2
                    break
                if ch == quote:
                    quote = None
                idx += 1
            eff_prev_idx = idx - 1
            prev_scan_floor = idx
            if m_pos < idx or quote is not None:
                continue
        idx = m_pos
        ch = text[idx]
        if ch in ("'", '"', "`"):
            quote = ch
            idx += 1
            continue
        if ch == "/" and idx + 1 < n:
            nxt = text[idx + 1]
            if nxt == "/":
                eff_prev_idx = _advance_eff_prev_idx(text, prev_scan_floor, idx, eff_prev_idx)
                nl = text_find("\n", idx + 2)
                idx = n if nl == -1 else nl + 1
                prev_scan_floor = idx
                continue
            if nxt == "*":
                eff_prev_idx = _advance_eff_prev_idx(text, prev_scan_floor, idx, eff_prev_idx)
                end_c = text_find("*/", idx + 2)
                if end_c == -1:
                    return n
                idx = end_c + 2
                prev_scan_floor = idx
                continue
            if idx >= regex_failed_line_end:
                prev_ch = text[idx - 1] if idx > start else ""
                if not prev_ch or prev_ch in fast_regex_check or prev_scan_floor == idx:
                    eff_prev_idx = _advance_eff_prev_idx(text, prev_scan_floor, idx, eff_prev_idx)
                    after_cond = (
                        eff_prev_idx >= start and eff_prev_idx == last_closed_cond_paren_end
                    )
                    if _is_regex_slash_start(
                        text,
                        start,
                        idx,
                        after_cond_paren=after_cond,
                        eff_prev_idx=eff_prev_idx,
                        prev_was_regex=(eff_prev_idx == last_regex_end_idx),
                    ):
                        rx_end = _scan_js_regex_end(text, idx, n)
                        if rx_end is not None:
                            eff_prev_idx = rx_end - 1
                            last_regex_end_idx = rx_end - 1
                            prev_scan_floor = rx_end
                            idx = rx_end
                            continue
                        nl = text_find("\n", idx + 1)
                        regex_failed_line_end = n if nl == -1 else nl + 1
            eff_prev_idx = idx
            prev_scan_floor = idx + 1
            idx += 1
            continue
        if ch == "(":
            eff_prev_idx = _advance_eff_prev_idx(text, prev_scan_floor, idx, eff_prev_idx)
            cond_paren_stack.append(
                _preceding_word_is_in(
                    text,
                    start,
                    eff_prev_idx + 1 if eff_prev_idx >= start else start,
                    _EXEC_COND_HEADER_KW,
                )
            )
        elif ch == ")" and cond_paren_stack and cond_paren_stack.pop():
            last_closed_cond_paren_end = idx
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            if (
                close_ch == "}"
                and tpl_brace_stack
                and open_ch == "{"
                and depth - 1 == tpl_brace_stack[-1]
            ):
                tpl_brace_stack.pop()
                depth -= 1
                quote = "`"
                idx += 1
                continue
            depth -= 1
            if depth == 0:
                return idx + 1
        elif open_ch != "{":
            if ch == "{":
                sub_brace += 1
            elif ch == "}":
                if tpl_brace_stack and sub_brace - 1 == tpl_brace_stack[-1]:
                    tpl_brace_stack.pop()
                    sub_brace -= 1
                    quote = "`"
                    idx += 1
                    continue
                if sub_brace > 0:
                    sub_brace -= 1
        eff_prev_idx = idx
        prev_scan_floor = idx + 1
        idx += 1
    return n


_EXEC_ANGLE_SKIP_RE = re.compile(r"['\"`/()\[\]{}]|>{2,}|>")
_EXEC_ANGLE_NON_GT_RE = re.compile(r"['\"`/()\[\]{}]")


def _scan_angle_delim(text: str, start: int, closer: str) -> int:
    n = len(text)
    idx = start
    quote: str | None = None
    paren = 0
    bracket = 0
    brace = 0
    regex_failed_line_end = -1
    fast_regex_check = _EXEC_REGEX_FAST_CHECK
    text_find = text.find
    tpl_brace_stack: list[int] = []
    cond_paren_stack: list[bool] = []
    last_closed_cond_paren_end = -1
    eff_prev_idx = -1
    last_regex_end_idx = -1
    prev_scan_floor = start
    # Monotonic caches keep repeated lookaheads strictly O(n) on long inputs.
    next_close = -2
    next_open = -2
    next_nl = -2
    next_lt = -2
    seg_end = -1
    seg_last_gt = -2
    for m in _EXEC_ANGLE_SKIP_RE.finditer(text, start):
        m_pos = m.start()
        if m_pos < idx:
            continue
        if quote is not None:
            while idx < n and quote is not None:
                ch = text[idx]
                if ch == "\\" and idx + 1 < n:
                    idx += 2
                    continue
                if quote == "`" and ch == "$" and idx + 1 < n and text[idx + 1] == "{":
                    tpl_brace_stack.append(brace)
                    brace += 1
                    quote = None
                    idx += 2
                    break
                if ch == quote:
                    quote = None
                idx += 1
            eff_prev_idx = idx - 1
            prev_scan_floor = idx
            if m_pos < idx or quote is not None:
                continue
        idx = m_pos
        ch = text[idx]
        if ch in ("'", '"', "`"):
            quote = ch
            idx += 1
            continue
        if ch == "/" and idx + 1 < n:
            nxt = text[idx + 1]
            if nxt == "/":
                eff_prev_idx = _advance_eff_prev_idx(text, prev_scan_floor, idx, eff_prev_idx)
                nl = text_find("\n", idx + 2)
                idx = n if nl == -1 else nl + 1
                prev_scan_floor = idx
                continue
            if nxt == "*":
                eff_prev_idx = _advance_eff_prev_idx(text, prev_scan_floor, idx, eff_prev_idx)
                end_c = text_find("*/", idx + 2)
                if end_c == -1:
                    return n
                idx = end_c + 2
                prev_scan_floor = idx
                continue
            if idx >= regex_failed_line_end:
                prev_ch = text[idx - 1] if idx > start else ""
                if not prev_ch or prev_ch in fast_regex_check or prev_scan_floor == idx:
                    eff_prev_idx = _advance_eff_prev_idx(text, prev_scan_floor, idx, eff_prev_idx)
                    after_cond = (
                        eff_prev_idx >= start and eff_prev_idx == last_closed_cond_paren_end
                    )
                    if _is_regex_slash_start(
                        text,
                        start,
                        idx,
                        after_cond_paren=after_cond,
                        eff_prev_idx=eff_prev_idx,
                        prev_was_regex=(eff_prev_idx == last_regex_end_idx),
                    ):
                        rx_end = _scan_js_regex_end(text, idx, n)
                        if rx_end is not None:
                            eff_prev_idx = rx_end - 1
                            last_regex_end_idx = rx_end - 1
                            prev_scan_floor = rx_end
                            idx = rx_end
                            continue
                        nl = text_find("\n", idx + 1)
                        regex_failed_line_end = n if nl == -1 else nl + 1
            eff_prev_idx = idx
            prev_scan_floor = idx + 1
            idx += 1
            continue
        if ch == "(":
            eff_prev_idx = _advance_eff_prev_idx(text, prev_scan_floor, idx, eff_prev_idx)
            cond_paren_stack.append(
                _preceding_word_is_in(
                    text,
                    start,
                    eff_prev_idx + 1 if eff_prev_idx >= start else start,
                    _EXEC_COND_HEADER_KW,
                )
            )
            paren += 1
        elif ch == ")" and paren > 0:
            paren -= 1
            if cond_paren_stack and cond_paren_stack.pop():
                last_closed_cond_paren_end = idx
        elif ch == "[":
            bracket += 1
        elif ch == "]" and bracket > 0:
            bracket -= 1
        elif ch == "{":
            brace += 1
        elif ch == "}":
            if tpl_brace_stack and brace - 1 == tpl_brace_stack[-1]:
                tpl_brace_stack.pop()
                brace -= 1
                quote = "`"
                idx += 1
                continue
            if brace > 0:
                brace -= 1
        elif paren == 0 and bracket == 0 and brace == 0 and ch == ">":
            if closer == ">>":
                if idx + 1 < n and text[idx + 1] == ">":
                    prev_ch = text[idx - 1] if idx > start else ""
                    next_after = text[idx + 2] if idx + 2 < n else ""
                    is_shift_op = (
                        (prev_ch.isspace() and next_after.isspace())
                        or next_after in ("=", ">")
                        or (
                            bool(prev_ch)
                            and (prev_ch.isalnum() or prev_ch in "_$)]'\"`")
                            and next_after in _EXEC_ANGLE_SHIFT_NEXT_CHARS
                        )
                    )
                    if is_shift_op:
                        base_from = idx + 2
                        if next_close == -2 or (next_close != -1 and next_close < base_from):
                            next_close = text_find(">>", base_from)
                        if next_open == -2 or (next_open != -1 and next_open < base_from):
                            next_open = text_find("<<", base_from)
                        if next_close != -1 and (next_open == -1 or next_close < next_open):
                            idx += 3 if next_after == ">" else 2
                            eff_prev_idx = idx - 1
                            prev_scan_floor = idx
                            continue
                    return idx + 2
            else:
                if idx + 1 < n and text[idx + 1] == ">":
                    end_gt = m.end()
                    run_len = end_gt - idx
                    if run_len == 1 or run_len % 2 == 0:
                        idx = idx + 2 if run_len == 1 else end_gt
                        continue
                    idx = end_gt - 1
                prev_ch = text[idx - 1] if idx > start else ""
                next_ch = text[idx + 1] if idx + 1 < n else ""
                # Skip comparison/arrow operators (>, >=, =>) inside JS expressions.
                if prev_ch == "=" or next_ch == "=" or (prev_ch == " " and next_ch == " "):
                    idx += 1
                    continue
                # Also skip unspaced `>` comparison (e.g. `\evalText<x>0>`) when another
                # closing `>` appears later on the same line without an intervening `<`.
                if idx >= seg_end:
                    if next_nl == -2 or (next_nl != -1 and next_nl <= idx):
                        next_nl = text_find("\n", idx + 1)
                    if next_lt == -2 or (next_lt != -1 and next_lt <= idx):
                        next_lt = text_find("<", idx + 1)
                    if next_nl == -1:
                        seg_end = n if next_lt == -1 else next_lt
                    elif next_lt == -1:
                        seg_end = next_nl
                    else:
                        seg_end = min(next_lt, next_nl)
                    seg_last_gt = text.rfind(">", idx + 1, seg_end)
                    if (
                        seg_last_gt > idx
                        and _EXEC_ANGLE_NON_GT_RE.search(text, idx + 1, seg_last_gt) is None
                    ):
                        lg_prev = text[seg_last_gt - 1] if seg_last_gt > start else ""
                        lg_next = text[seg_last_gt + 1] if seg_last_gt + 1 < n else ""
                        if (
                            lg_prev != "="
                            and lg_next != "="
                            and not (lg_prev == " " and lg_next == " ")
                        ):
                            return seg_last_gt + 1
                        idx = seg_last_gt
                        continue
                if seg_last_gt > idx:
                    eff_prev_idx = idx
                    prev_scan_floor = idx + 1
                    idx += 1
                    continue
                return idx + 1
        eff_prev_idx = idx
        prev_scan_floor = idx + 1
        idx += 1
    return n


def _canonicalize_exec_token(raw: str) -> str:
    collapsed = _EXEC_WS_COLLAPSE_RE.sub(" ", raw).strip()
    out = _EXEC_PREFIX_CASE_RE.sub(lambda m: m.group(1).lower(), collapsed, count=1)
    if out.startswith("<eval"):
        out = _EXEC_CLOSE_EVAL_CASE_RE.sub(lambda m: m.group(1).lower(), out, count=1)
    return out


def extract_executable_syntax_tokens(text: str) -> list[str]:
    """Extract RPG Maker / JS executable-syntax tokens without 60/256-char length caps.

    Normalizes fullwidth escapes (`\\uff3c`, `\\uffe5`, `\\uff04`, etc.) and detects:
    - `\\js[...]`, `\\eval[...]`, `\\script[...]`
    - `\\evalText<...>` / `\\evalText<<...>>`
    - `<eval>...</eval>` (and bare `<eval>` tags)
    - `${...}` JS template expressions of arbitrary length (including multi-line)
    """
    if not text:
        return []
    norm = _normalize_exec_scan_text(text)
    # Also map U+00A5 yen / U+20A9 won sign when followed by an exec keyword.
    if "\u00a5" in norm or "\u20a9" in norm:
        norm = re.sub(
            r"[\u00a5\u20a9]\s*(?=(?:js|eval|script|evaltext)\s*\\?[\[<])",
            lambda _: "\\",
            norm,
            flags=re.IGNORECASE,
        )

    tokens: list[str] = []
    n = len(norm)
    pos = 0
    html_close_exhausted = False
    while pos < n:
        ch = norm[pos]
        if ch == "\\":
            m_br = _EXEC_BRACKET_RE.match(norm, pos)
            if m_br is not None:
                opener = m_br.group(1)
                if opener in ("[", r"\["):
                    end = _scan_balanced_delim(norm, m_br.end(), "[", "]")
                elif opener == "<<":
                    end = _scan_angle_delim(norm, m_br.end(), ">>")
                else:
                    end = _scan_angle_delim(norm, m_br.end(), ">")
                tokens.append(_canonicalize_exec_token(norm[pos:end]))
                pos = end
                continue
            m_et = _EXEC_EVALTEXT_RE.match(norm, pos)
            if m_et is not None:
                opener = m_et.group(1)
                closer = ">>" if opener == "<<" else ">"
                end = _scan_angle_delim(norm, m_et.end(), closer)
                tokens.append(_canonicalize_exec_token(norm[pos:end]))
                pos = end
                continue
        elif ch == "<":
            m_open = _EXEC_HTML_EVAL_OPEN_RE.match(norm, pos)
            if m_open is not None:
                if html_close_exhausted:
                    end = n
                else:
                    end, exhausted = _scan_html_eval_end(norm, m_open.end())
                    if exhausted:
                        html_close_exhausted = True
                tokens.append(_canonicalize_exec_token(norm[pos:end]))
                pos = end
                continue
        elif ch == "$" and pos + 1 < n and norm[pos + 1] == "{":
            end = _scan_balanced_delim(norm, pos + 2, "{", "}")
            inner = (
                norm[pos + 2 : end - 1]
                if end <= n and norm[end - 1 : end] == "}"
                else norm[pos + 2 : end]
            )
            inner_stripped = inner.strip()
            if inner_stripped and _EXEC_PURE_NUM_RE.fullmatch(inner_stripped) is None:
                tokens.append(_canonicalize_exec_token(norm[pos:end]))
                pos = end
                continue
        pos += 1
    return tokens
