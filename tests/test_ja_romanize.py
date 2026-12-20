from __future__ import annotations

from lokarpg.l10n.ja_id import (
    expand_jp_actor_name_entries,
    romanize_katakana,
    split_jp_name_parts,
    strip_jp_honorific,
)


def test_strip_jp_honorific_removes_common_suffixes_and_guards_empty_base() -> None:
    assert strip_jp_honorific("デルカさん") == "デルカ"
    assert strip_jp_honorific("カイトくん") == "カイト"
    assert strip_jp_honorific("マイリちゃん") == "マイリ"
    assert strip_jp_honorific("ヴァイス様") == "ヴァイス"
    assert strip_jp_honorific("バーリさま") == "バーリ"
    assert strip_jp_honorific("カルド殿") == "カルド"
    assert strip_jp_honorific("アーク先生") == "アーク"
    assert strip_jp_honorific("  デルカ様  ") == "デルカ"
    assert strip_jp_honorific("デルカ") == "デルカ"
    # Do not strip when the honorific itself is the entire string.
    assert strip_jp_honorific("先生") == "先生"
    assert strip_jp_honorific("さん") == "さん"
    assert strip_jp_honorific("   ") == ""


def test_split_jp_name_parts_splits_middle_dot_and_trims() -> None:
    assert split_jp_name_parts("デルカ・ヴァイス") == ("デルカ", "ヴァイス")
    assert split_jp_name_parts(" デルカ ・ ヴァイス ") == ("デルカ", "ヴァイス")
    assert split_jp_name_parts("デルカ・・ヴァイス") == ("デルカ", "ヴァイス")
    assert split_jp_name_parts("デルカ") == ("デルカ",)
    assert split_jp_name_parts("・") == ()
    assert split_jp_name_parts("") == ()


def test_romanize_katakana_game_names_digraphs_sokuon_and_choonpu() -> None:
    # Core RPG names using vowel-doubling choonpu convention (avoids アーク -> "Aku").
    assert romanize_katakana("デルカ") == "Deruka"
    assert romanize_katakana("カイト") == "Kaito"
    assert romanize_katakana("バーリ") == "Baari"
    assert romanize_katakana("ヴァイス") == "Vaisu"
    assert romanize_katakana("カルド") == "Karudo"
    assert romanize_katakana("マイリ") == "Mairi"
    assert romanize_katakana("アーク") == "Aaku"
    assert romanize_katakana("デルカ・ヴァイス") == "Deruka Vaisu"

    # Standard yoon and loanword digraphs.
    assert romanize_katakana("キャラクター") == "Kyarakutaa"
    assert romanize_katakana("シュナイダー") == "Shunaidaa"
    assert romanize_katakana("チャールズ") == "Chaaruzu"
    assert romanize_katakana("ニャルラト") == "Nyarurato"
    assert romanize_katakana("ヒュドラ") == "Hyudora"
    assert romanize_katakana("ミュー") == "Myuu"
    assert romanize_katakana("リョウ") == "Ryou"
    assert romanize_katakana("ギャラクシー") == "Gyarakushii"
    assert romanize_katakana("ジョーカー") == "Jookaa"
    assert romanize_katakana("ビョルン") == "Byorun"
    assert romanize_katakana("ピュア") == "Pyua"
    assert romanize_katakana("ヴィクトリア") == "Vikutoria"
    assert romanize_katakana("ヴェール") == "Veeru"
    assert romanize_katakana("ヴォルフ") == "Vorufu"
    assert romanize_katakana("ファルコン") == "Farukon"
    assert romanize_katakana("フィオナ") == "Fiona"
    assert romanize_katakana("フェリクス") == "Ferikusu"
    assert romanize_katakana("フォックス") == "Fokkusu"
    assert romanize_katakana("ティナ") == "Tina"
    assert romanize_katakana("ディーン") == "Diin"
    assert romanize_katakana("トゥルー") == "Turuu"
    assert romanize_katakana("ドゥーム") == "Duumu"
    assert romanize_katakana("ウィリアム") == "Wiriamu"
    assert romanize_katakana("ウェンディ") == "Wendi"
    assert romanize_katakana("ウォルター") == "Worutaa"
    assert romanize_katakana("シェリル") == "Sheriru"
    assert romanize_katakana("ジェイド") == "Jeido"
    assert romanize_katakana("チェルシー") == "Cherushii"
    assert romanize_katakana("ツァイト") == "Tsaito"
    assert romanize_katakana("ツェル") == "Tseru"
    assert romanize_katakana("ツォン") == "Tson"
    assert romanize_katakana("テュール") == "Tyuuru"
    assert romanize_katakana("デューク") == "Dyuuku"
    assert romanize_katakana("フューリー") == "Fyuurii"

    # Sokuon gemination including Hepburn tch.
    assert romanize_katakana("キット") == "Kitto"
    assert romanize_katakana("ロック") == "Rokku"
    assert romanize_katakana("マッチャ") == "Matcha"
    assert romanize_katakana("アッ") == "A"

    # Leading or repeated choonpu should not emit stray hyphens or triple vowels.
    assert romanize_katakana("ー") is None
    assert romanize_katakana("アーー") == "Aa"


def test_romanize_katakana_returns_none_for_kanji_or_mixed_scripts() -> None:
    assert romanize_katakana("蒼井海斗") is None
    assert romanize_katakana("村長") is None
    assert romanize_katakana("デルカ様") is None
    assert romanize_katakana("デルカ・海斗") is None
    assert romanize_katakana("でるか") is None
    assert romanize_katakana("Delka") is None
    assert romanize_katakana("   ") is None


def test_expand_jp_actor_name_entries_handles_honorifics_parts_and_kanji() -> None:
    assert expand_jp_actor_name_entries("デルカ様") == {"デルカ": "Deruka"}
    assert expand_jp_actor_name_entries("デルカ・ヴァイス") == {
        "デルカ・ヴァイス": "Deruka Vaisu",
        "デルカ": "Deruka",
        "ヴァイス": "Vaisu",
    }
    assert expand_jp_actor_name_entries("デルカ・ヴァイスさん") == {
        "デルカ・ヴァイス": "Deruka Vaisu",
        "デルカ": "Deruka",
        "ヴァイス": "Vaisu",
    }
    # Single-character split fragments are omitted to prevent aggressive partial matches.
    assert expand_jp_actor_name_entries("ア・ビ") == {"ア・ビ": "A Bi"}
    assert expand_jp_actor_name_entries("蒼井海斗") == {"蒼井海斗": None}
    assert expand_jp_actor_name_entries("蒼井・海斗") == {
        "蒼井・海斗": None,
        "蒼井": None,
        "海斗": None,
    }
    assert expand_jp_actor_name_entries("   ") == {}
