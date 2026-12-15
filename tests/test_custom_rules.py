from __future__ import annotations

import pytest
import yaml

from lokarpg.core.custom_rules import (
    STARTER_GLOSSARY_YAML,
    STARTER_QA_RULES_YAML,
    CustomQARules,
    compute_free_rules_hash,
    parse_custom_glossary_text,
    parse_custom_qa_rules_text,
)
from lokarpg.core.models import GameStyleProfile, GlossaryTerm


def test_parse_starter_templates_and_reject_invalid_yaml_or_regex() -> None:
    glossary = parse_custom_glossary_text(STARTER_GLOSSARY_YAML)
    assert "Potion" in glossary
    assert glossary["Potion"].target == "Ramuan"
    assert glossary["Reason"].target == "Kewarasan"
    assert glossary["Reason"].buckets == ("UI_MENU", "BATTLE_LOG")
    assert glossary["Hero"].mode == "keep"

    qa_rules = parse_custom_qa_rules_text(STARTER_QA_RULES_YAML)
    assert qa_rules.prompt_avoid_words
    assert qa_rules.replacements
    assert qa_rules.qa_forbidden_words

    with pytest.raises((ValueError, yaml.YAMLError)):
        parse_custom_glossary_text("Potion: [unclosed")

    with pytest.raises(ValueError, match="Invalid regex"):
        parse_custom_qa_rules_text("qa_forbidden_words:\n  - '[unclosed'\n")


def test_compute_free_rules_hash_zero_churn_and_invalidates_on_replacements() -> None:
    profile = GameStyleProfile(
        genre_and_tone="Fantasy RPG",
        glossary={"Potion": GlossaryTerm(target="Ramuan", mode="translate")},
    )
    assert compute_free_rules_hash(None, None) == "none"
    assert compute_free_rules_hash(profile, None) == profile.glossary_hash()

    avoid_only = CustomQARules(
        prompt_avoid_words=("tersebut",),
        replacements=(),
        qa_forbidden_words=("yakni",),
    )
    assert compute_free_rules_hash(profile, avoid_only) == profile.glossary_hash()

    with_repl_1 = CustomQARules(
        replacements=({"pattern": "tidak perlu khawatir", "replacement": "tenang saja"},)
    )
    with_repl_2 = CustomQARules(
        replacements=({"pattern": "tidak perlu khawatir", "replacement": "santai saja"},)
    )
    h1 = compute_free_rules_hash(profile, with_repl_1)
    h2 = compute_free_rules_hash(profile, with_repl_2)
    assert h1 != profile.glossary_hash()
    assert h1 != h2
