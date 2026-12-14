"""External custom glossary and QA/post-edit rules loaders (YAML/JSON)."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict

from lokarpg.core.models import GameStyleProfile, GlossaryTerm


class CustomQARules(BaseModel):
    """External user-supplied QA, post-edit replacement, and prompt avoidance rules."""

    model_config = ConfigDict(frozen=True)

    prompt_avoid_words: tuple[str, ...] = ()
    replacements: tuple[dict[str, Any], ...] = ()
    qa_forbidden_words: tuple[str | dict[str, Any], ...] = ()


def _load_yaml_or_json(path: Path, *, label: str) -> Any:
    if not path.is_file():
        raise FileNotFoundError(f"{label} file not found: {path}")
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"Cannot read {label} file {path}: {exc}") from exc
    try:
        return yaml.safe_load(raw_text)
    except yaml.YAMLError as exc:
        raise ValueError(f"Invalid YAML/JSON in {label} file {path}: {exc}") from exc


def load_custom_glossary(path: Path) -> dict[str, GlossaryTerm]:
    """Load custom EN->ID glossary terms from a YAML or JSON file.

    Supported formats:
    - Mapping: ``{"potion": "ramuan", "Hero": {"mode": "keep"}}`` (or ``{"glossary": ...}``)
    - List: ``[{"source": "potion", "target": "ramuan"}, {"source": "Hero", "mode": "keep"}]``
    """
    loaded = _load_yaml_or_json(path, label="Custom glossary")
    if loaded is None:
        return {}
    if isinstance(loaded, Mapping) and set(loaded.keys()) == {"glossary"}:
        loaded = loaded["glossary"]

    terms: dict[str, GlossaryTerm] = {}
    if isinstance(loaded, Mapping):
        for raw_src, raw_val in loaded.items():
            src = str(raw_src).strip()
            if not src:
                continue
            if isinstance(raw_val, str):
                target = raw_val.strip()
                if not target:
                    raise ValueError(f"Custom glossary entry {src!r} in {path} has empty target")
                terms[src] = GlossaryTerm(target=target, mode="translate", category="Custom")
            elif isinstance(raw_val, Mapping):
                mode_raw = str(raw_val.get("mode") or "translate").strip().lower()
                mode = "keep" if mode_raw == "keep" else "translate"
                target_raw = raw_val.get("target")
                target = str(target_raw).strip() if target_raw is not None else ""
                if mode == "keep" and not target:
                    target = src
                if not target:
                    raise ValueError(
                        f"Custom glossary entry {src!r} in {path} requires a non-empty target"
                    )
                category = str(raw_val.get("category") or "Custom").strip() or "Custom"
                terms[src] = GlossaryTerm(target=target, mode=mode, category=category)
            else:
                raise TypeError(
                    f"Custom glossary entry {src!r} in {path} must be a string or mapping"
                )
        return terms

    if isinstance(loaded, list):
        for idx, item in enumerate(loaded):
            if not isinstance(item, Mapping):
                raise TypeError(f"Custom glossary list item #{idx} in {path} must be a mapping")
            src = str(item.get("source") or item.get("term") or "").strip()
            if not src:
                raise ValueError(f"Custom glossary list item #{idx} in {path} requires 'source'")
            mode_raw = str(item.get("mode") or "translate").strip().lower()
            mode = "keep" if mode_raw == "keep" else "translate"
            target_raw = item.get("target")
            target = str(target_raw).strip() if target_raw is not None else ""
            if mode == "keep" and not target:
                target = src
            if not target:
                raise ValueError(f"Custom glossary entry {src!r} in {path} requires 'target'")
            category = str(item.get("category") or "Custom").strip() or "Custom"
            terms[src] = GlossaryTerm(target=target, mode=mode, category=category)
        return terms

    raise ValueError(
        f"Custom glossary file {path} must contain a mapping or list of {{source, target}} entries"
    )


def merge_custom_glossary(
    profile: GameStyleProfile | None,
    custom_glossary: Mapping[str, GlossaryTerm],
) -> GameStyleProfile:
    """Merge custom glossary entries with priority over profiler-generated glossary."""
    if profile is None:
        return GameStyleProfile(
            genre_and_tone="Natural Indonesian RPG localization",
            glossary=dict(custom_glossary),
        )
    if not custom_glossary:
        return profile
    custom_cf = {k.casefold() for k in custom_glossary}
    merged = {k: v for k, v in profile.glossary.items() if k.casefold() not in custom_cf}
    merged.update(custom_glossary)
    return profile.model_copy(update={"glossary": merged})


def load_custom_qa_rules(path: Path) -> CustomQARules:
    """Load optional prompt_avoid_words, replacements, and qa_forbidden_words from YAML/JSON."""
    loaded = _load_yaml_or_json(path, label="Custom QA rules")
    if loaded is None:
        return CustomQARules()
    if not isinstance(loaded, Mapping):
        raise TypeError(f"Custom QA rules file {path} must contain a mapping at root")

    raw_avoid = loaded.get("prompt_avoid_words")
    avoid_words: list[str] = []
    if raw_avoid is not None:
        if not isinstance(raw_avoid, list):
            raise ValueError(f"'prompt_avoid_words' in {path} must be a list of strings")
        for idx, item in enumerate(raw_avoid):
            if not isinstance(item, str):
                raise TypeError(f"'prompt_avoid_words[{idx}]' in {path} must be a string")
            text = item.strip()
            if text and text not in avoid_words:
                avoid_words.append(text)

    raw_repl = loaded.get("replacements")
    replacements: list[dict[str, Any]] = []
    if raw_repl is not None:
        if not isinstance(raw_repl, list):
            raise ValueError(f"'replacements' in {path} must be a list of rule mappings")
        for idx, item in enumerate(raw_repl):
            if not isinstance(item, Mapping):
                raise TypeError(f"'replacements[{idx}]' in {path} must be a mapping")
            entry = dict(item)
            if "pattern" not in entry and "source" in entry:
                raw_src = entry.pop("source")
                if not isinstance(raw_src, str) or not raw_src.strip():
                    raise ValueError(f"'replacements[{idx}]' in {path} has invalid 'source'")
                entry["pattern"] = raw_src.strip()
                if "replacement" not in entry and "target" in entry:
                    raw_target = entry.pop("target")
                    if not isinstance(raw_target, str):
                        raise TypeError(f"'replacements[{idx}].target' in {path} must be a string")
                    entry["replacement"] = raw_target
            pat = entry.get("pattern")
            rep = entry.get("replacement")
            if not isinstance(pat, str) or not pat:
                raise ValueError(f"'replacements[{idx}]' in {path} requires string 'pattern'")
            if not isinstance(rep, str):
                raise TypeError(f"'replacements[{idx}]' in {path} requires string 'replacement'")
            if entry.get("regex"):
                try:
                    re.compile(pat)
                except re.error as exc:
                    raise ValueError(
                        f"Invalid regex in 'replacements[{idx}]' in {path}: {exc}"
                    ) from exc
            replacements.append(entry)

    raw_forbidden = loaded.get("qa_forbidden_words")
    forbidden_words: list[str | dict[str, Any]] = []
    if raw_forbidden is not None:
        if not isinstance(raw_forbidden, list):
            raise ValueError(f"'qa_forbidden_words' in {path} must be a list")
        for idx, item in enumerate(raw_forbidden):
            if isinstance(item, str):
                pat = item.strip()
                if pat:
                    try:
                        re.compile(pat)
                    except re.error as exc:
                        raise ValueError(
                            f"Invalid regex in 'qa_forbidden_words[{idx}]' in {path}: {exc}"
                        ) from exc
                    forbidden_words.append(pat)
            elif isinstance(item, Mapping):
                raw_pat = item.get("pattern") or item.get("regex")
                pat = raw_pat.strip() if isinstance(raw_pat, str) else ""
                if not pat:
                    raise ValueError(f"'qa_forbidden_words[{idx}]' in {path} requires 'pattern'")
                try:
                    re.compile(pat)
                except re.error as exc:
                    raise ValueError(
                        f"Invalid regex in 'qa_forbidden_words[{idx}]' in {path}: {exc}"
                    ) from exc
                forbidden_words.append(dict(item))
            else:
                raise TypeError(
                    f"'qa_forbidden_words[{idx}]' in {path} must be a string or mapping"
                )

    return CustomQARules(
        prompt_avoid_words=tuple(avoid_words),
        replacements=tuple(replacements),
        qa_forbidden_words=tuple(forbidden_words),
    )
