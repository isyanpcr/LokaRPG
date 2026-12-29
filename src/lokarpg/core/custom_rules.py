"""External custom glossary and QA/post-edit rules loaders (YAML/JSON)."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal, get_args

import yaml
from pydantic import BaseModel, ConfigDict

from lokarpg.core.models import (
    MAX_YAML_NESTING_DEPTH,
    GameStyleProfile,
    GlossaryTerm,
    UnitBucket,
    assert_max_nesting_depth,
    canonical_json_sha256,
)
from lokarpg.core.models import (
    _NoAliasSafeLoader as _BaseNoAliasSafeLoader,
)

_VALID_UNIT_BUCKETS: frozenset[str] = frozenset(get_args(UnitBucket))
_MAX_RULES_FILE_BYTES = 1024 * 1024
_MAX_RULES_NESTING_DEPTH = MAX_YAML_NESTING_DEPTH
_MAX_REGEX_LENGTH = 512
_MAX_REGEX_AST_DEPTH = 16
_MAX_OPTIONAL_BRANCH_GROUPS = 3
_MAX_UNBOUNDED_REPEATS = 1
_MAX_REPLACEMENT_LENGTH = 512
_MAX_REPLACEMENT_BACKREFS = 4
_MAX_VARIABLE_QUANTIFIERS = 8
_MAX_ADJACENT_VARIABLE_REPEATS = 3
_LARGE_BOUNDED_REPEAT = 10
_MAX_REGEX_RULES_PER_FILE = 1000
_VALID_REGISTERS: frozenset[str] = frozenset({"santai", "netral", "formal"})
_GLOSSARY_ENTRY_FIELDS: frozenset[str] = frozenset({"target", "mode", "category", "buckets"})
_OVERLAY_ROOT_KEYS: frozenset[str] = frozenset(
    {
        "glossary",
        "schema_version",
        "source_lang",
        "prompt_avoid_words",
        "replacements",
        "postedit_rules",
        "qa_forbidden_words",
        "forbidden_words",
        "qa_rules",
    }
)

STARTER_GLOSSARY_YAML = """\
# LokaRPG Custom Glossary Starter Template (--glossary)
Hero:
  mode: keep
  category: Actors
HP:
  mode: keep
  category: Stats
MP:
  mode: keep
  category: Stats
Potion:
  target: Ramuan
  mode: translate
  category: Items
Guild:
  target: Serikat
  mode: translate
  category: Lore
Reason:
  target: Kewarasan
  mode: translate
  category: Stats
  buckets:
    - UI_MENU
    - BATTLE_LOG
"""

STARTER_QA_RULES_YAML = """\
# LokaRPG Custom QA & Post-Edit Rules Starter Template (--qa-rules)
prompt_avoid_words:
  - tersebut
  - yakni
  - hendak
replacements:
  - pattern: "tidak perlu khawatir"
    replacement: "tenang saja"
    preserve_initial_case: true
    buckets:
      - DIALOGUE
      - CHOICE
qa_forbidden_words:
  - name: formal_yakni_in_dialogue
    pattern: "\\\\byakni\\\\b"
"""


class CustomQARules(BaseModel):
    """External user-supplied QA, post-edit replacement, and prompt avoidance rules."""

    model_config = ConfigDict(frozen=True)

    prompt_avoid_words: tuple[str, ...] = ()
    replacements: tuple[dict[str, Any], ...] = ()
    qa_forbidden_words: tuple[str | dict[str, Any], ...] = ()


class _NoAliasSafeLoader(_BaseNoAliasSafeLoader):
    """YAML SafeLoader rejecting aliases, YAML 1.1 bools, non-finite floats, and dup keys."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        if not isinstance(node, yaml.MappingNode):
            raise yaml.constructor.ConstructorError(
                None,
                None,
                f"expected a mapping node, but found {node.id}",
                node.start_mark,
            )
        self.flatten_mapping(node)
        mapping: dict[Any, Any] = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            try:
                hash(key)
            except TypeError as exc:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    f"found unacceptable key ({exc})",
                    key_node.start_mark,
                ) from exc
            if key in mapping:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    f"found duplicate key {key!r}",
                    key_node.start_mark,
                )
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"Invalid JSON constant: {value}")


def _validate_regex_safety(pattern: str, *, label: str) -> None:
    """Validate regex syntax and reject ReDoS-prone AST shapes using stdlib parser."""
    import re._constants as sre_constants
    import re._parser as sre_parser

    if len(pattern) > _MAX_REGEX_LENGTH:
        raise ValueError(
            f"Regex in {label} exceeds maximum length of {_MAX_REGEX_LENGTH} characters"
        )
    try:
        parsed = sre_parser.parse(pattern)
    except (re.error, OverflowError) as exc:
        raise ValueError(f"Invalid regex in {label}: {exc}") from exc

    repeat_ops = {sre_constants.MAX_REPEAT, sre_constants.MIN_REPEAT}
    possessive_op = getattr(sre_constants, "POSSESSIVE_REPEAT", None)
    if possessive_op is not None:
        repeat_ops.add(possessive_op)
    atomic_op = getattr(sre_constants, "ATOMIC_GROUP", None)
    lookaround_ops = {sre_constants.ASSERT, sre_constants.ASSERT_NOT}
    groupref_ops = {sre_constants.GROUPREF, sre_constants.GROUPREF_EXISTS}

    def _subtree_has_repeat(sub: Any) -> bool:
        for op, av in sub:
            if op in repeat_ops or (atomic_op is not None and op == atomic_op):
                return True
            if op == sre_constants.SUBPATTERN and _subtree_has_repeat(av[3]):
                return True
            if op == sre_constants.BRANCH and any(_subtree_has_repeat(b) for b in av[1]):
                return True
            if op in lookaround_ops and _subtree_has_repeat(av[1]):
                return True
        return False

    def _count_branches(sub: Any) -> int:
        count = 0
        for op, av in sub:
            if op == sre_constants.BRANCH:
                count += 1
                for branch in av[1]:
                    count += _count_branches(branch)
            elif op == sre_constants.SUBPATTERN:
                count += _count_branches(av[3])
            elif op in repeat_ops:
                count += _count_branches(av[2])
            elif atomic_op is not None and op == atomic_op:
                count += _count_branches(av)
            elif op in lookaround_ops:
                count += _count_branches(av[1])
        return count

    optional_branch_count = 0
    total_branch_count = 0
    branch_product = 1
    unbounded_repeat_count = 0
    variable_quantifier_count = 0
    has_too_many_adjacent_vars = False

    def _walk(
        sub: Any,
        *,
        in_repeat: bool,
        allow_optional_branch: bool = False,
        depth: int,
    ) -> tuple[bool, bool, bool, int, int, bool]:
        nonlocal optional_branch_count, total_branch_count, branch_product
        nonlocal unbounded_repeat_count, variable_quantifier_count, has_too_many_adjacent_vars
        if depth > _MAX_REGEX_AST_DEPTH:
            raise ValueError(
                f"Regex in {label} exceeds maximum AST depth of {_MAX_REGEX_AST_DEPTH}"
            )
        prev_unbounded = False
        first_unbounded = False
        all_nullable = True
        prev_var_run = 0
        first_var_run = 0
        still_leading_bridge = True
        for op, av in sub:
            if op in groupref_ops:
                raise ValueError(f"Backreferences are not allowed in {label}")
            starts_unbounded = False
            ends_unbounded = False
            item_nullable = False
            starts_var = 0
            ends_var = 0
            item_bridge = False
            if op in repeat_ops:
                if in_repeat:
                    raise ValueError(f"Nested repeats are not allowed in {label}")
                min_count, max_count, inner = av
                is_variable = min_count < max_count
                if is_variable:
                    variable_quantifier_count += 1
                    if variable_quantifier_count > _MAX_VARIABLE_QUANTIFIERS:
                        raise ValueError(
                            f"Regex in {label} exceeds maximum of "
                            f"{_MAX_VARIABLE_QUANTIFIERS} variable quantifiers"
                        )
                is_optional_single = min_count == 0 and max_count == 1
                if is_optional_single:
                    branch_count = _count_branches(inner)
                    if branch_count > 0:
                        optional_branch_count += branch_count
                        if optional_branch_count > _MAX_OPTIONAL_BRANCH_GROUPS:
                            raise ValueError(
                                f"Regex in {label} exceeds maximum of "
                                f"{_MAX_OPTIONAL_BRANCH_GROUPS} optional branch groups"
                            )
                # Treat large bounded repeats as unbounded-like to block polynomial backtracking.
                is_unbounded = (
                    max_count == sre_constants.MAXREPEAT or max_count >= _LARGE_BOUNDED_REPEAT
                )
                if is_unbounded:
                    unbounded_repeat_count += 1
                    if unbounded_repeat_count > _MAX_UNBOUNDED_REPEATS:
                        raise ValueError(
                            f"Regex in {label} exceeds maximum of "
                            f"{_MAX_UNBOUNDED_REPEATS} unbounded repeats"
                        )
                starts_unbounded = is_unbounded
                ends_unbounded = is_unbounded
                if prev_unbounded and starts_unbounded:
                    raise ValueError(f"Adjacent unbounded repeats are not allowed in {label}")
                _, _, inner_nullable, _, _, _ = _walk(
                    inner,
                    in_repeat=True,
                    allow_optional_branch=is_optional_single,
                    depth=depth + 1,
                )
                item_nullable = min_count == 0 or inner_nullable
                if is_variable:
                    starts_var = 1
                    ends_var = 1
                    item_bridge = True
                else:
                    item_bridge = item_nullable
            elif atomic_op is not None and op == atomic_op:
                if in_repeat:
                    raise ValueError(f"Atomic groups inside repeats are not allowed in {label}")
                (
                    starts_unbounded,
                    ends_unbounded,
                    item_nullable,
                    starts_var,
                    ends_var,
                    item_bridge,
                ) = _walk(
                    av,
                    in_repeat=in_repeat,
                    allow_optional_branch=False,
                    depth=depth + 1,
                )
                if prev_unbounded and starts_unbounded:
                    raise ValueError(f"Adjacent unbounded repeats are not allowed in {label}")
            elif op == sre_constants.BRANCH:
                if in_repeat and not allow_optional_branch:
                    raise ValueError(f"Alternation inside repeats is not allowed in {label}")
                total_branch_count += 1
                branch_product *= max(1, len(av[1]))
                if total_branch_count > 12 or branch_product > 1024:
                    raise ValueError(f"Regex in {label} exceeds global alternation branch budget")
                for branch in av[1]:
                    b_start, b_end, b_nullable, b_start_var, b_end_var, b_bridge = _walk(
                        branch,
                        in_repeat=in_repeat,
                        allow_optional_branch=False,
                        depth=depth + 1,
                    )
                    starts_unbounded = starts_unbounded or b_start
                    ends_unbounded = ends_unbounded or b_end
                    item_nullable = item_nullable or b_nullable
                    starts_var = max(starts_var, b_start_var)
                    ends_var = max(ends_var, b_end_var)
                    item_bridge = item_bridge or b_bridge
                if prev_unbounded and starts_unbounded:
                    raise ValueError(f"Adjacent unbounded repeats are not allowed in {label}")
            elif op in lookaround_ops:
                if in_repeat or _subtree_has_repeat(av[1]):
                    raise ValueError(
                        f"Lookarounds with or inside repeats are not allowed in {label}"
                    )
                _walk(av[1], in_repeat=False, allow_optional_branch=False, depth=depth + 1)
                item_nullable = True
                item_bridge = True
            elif op == sre_constants.AT:
                item_nullable = True
                item_bridge = True
            elif op == sre_constants.SUBPATTERN:
                (
                    starts_unbounded,
                    ends_unbounded,
                    item_nullable,
                    starts_var,
                    ends_var,
                    item_bridge,
                ) = _walk(
                    av[3],
                    in_repeat=in_repeat,
                    allow_optional_branch=allow_optional_branch,
                    depth=depth + 1,
                )
                if prev_unbounded and starts_unbounded:
                    raise ValueError(f"Adjacent unbounded repeats are not allowed in {label}")
            if prev_var_run + starts_var >= _MAX_ADJACENT_VARIABLE_REPEATS:
                # Defer raising so optional-branch-limit errors retain precedence.
                has_too_many_adjacent_vars = True
            if all_nullable:
                first_unbounded = first_unbounded or starts_unbounded
            all_nullable = all_nullable and item_nullable
            # Propagate unbounded state across nullable gaps (e.g. a+b?a+) against ReDoS.
            prev_unbounded = ends_unbounded or (prev_unbounded and item_nullable)
            if still_leading_bridge:
                first_var_run += starts_var
            prev_var_run = prev_var_run + ends_var if item_bridge else ends_var
            still_leading_bridge = still_leading_bridge and item_bridge
        return (
            first_unbounded,
            prev_unbounded,
            all_nullable,
            first_var_run,
            prev_var_run,
            still_leading_bridge,
        )

    _walk(parsed, in_repeat=False, depth=1)
    if has_too_many_adjacent_vars:
        raise ValueError(
            f"Regex in {label} has {_MAX_ADJACENT_VARIABLE_REPEATS} or more "
            "adjacent variable repeats"
        )
    try:
        re.compile(pattern)
    except (re.error, OverflowError) as exc:
        raise ValueError(f"Invalid regex in {label}: {exc}") from exc


def _count_template_backrefs(parsed_template: Any) -> int:
    if isinstance(parsed_template, list):
        return sum(1 for item in parsed_template if isinstance(item, int))
    # Python 3.11 parse_template returns (groups, literals) where groups holds backref entries.
    if isinstance(parsed_template, tuple) and len(parsed_template) == 2:
        groups = parsed_template[0]
        if isinstance(groups, list):
            return len(groups)
    return 0


def _load_yaml_or_json_text(raw_text: str, *, label: str, is_json: bool = False) -> Any:
    if not isinstance(raw_text, str):
        raise TypeError(f"{label} must be a string, got {type(raw_text).__name__}")
    if len(raw_text.encode("utf-8")) > _MAX_RULES_FILE_BYTES:
        raise ValueError(f"{label} exceeds {_MAX_RULES_FILE_BYTES} byte limit")
    bom_stripped = raw_text.removeprefix("\ufeff")
    stripped = bom_stripped.lstrip()
    if is_json or stripped.startswith(("{", "[")):
        try:
            loaded = json.loads(bom_stripped, parse_constant=_reject_json_constant)
        except json.JSONDecodeError as exc:
            if is_json:
                raise ValueError(f"Invalid JSON in {label}: {exc}") from exc
        except RecursionError as exc:
            raise ValueError(f"Invalid JSON in {label}: nesting too deep") from exc
        except ValueError as exc:
            raise ValueError(f"Invalid JSON in {label}: {exc}") from exc
        else:
            assert_max_nesting_depth(loaded, max_depth=_MAX_RULES_NESTING_DEPTH, label=label)
            return loaded
    try:
        loaded = yaml.load(bom_stripped, Loader=_NoAliasSafeLoader)
    except (
        yaml.YAMLError,
        RecursionError,
        IndexError,
        KeyError,
        AttributeError,
        ValueError,
        TypeError,
        OverflowError,
    ) as exc:
        raise ValueError(f"Invalid YAML/JSON in {label}: {exc}") from exc
    assert_max_nesting_depth(loaded, max_depth=_MAX_RULES_NESTING_DEPTH, label=label)
    return loaded


def _read_text_file(path: Path, *, label: str) -> str:
    if not path.is_file():
        raise FileNotFoundError(f"{label} file not found: {path}")
    try:
        with path.open("rb") as handle:
            raw_bytes = handle.read(_MAX_RULES_FILE_BYTES + 1)
    except OSError as exc:
        raise ValueError(f"Cannot read {label} file {path}: {exc}") from exc
    if len(raw_bytes) > _MAX_RULES_FILE_BYTES:
        raise ValueError(f"{label} file exceeds {_MAX_RULES_FILE_BYTES} byte limit: {path}")
    encoding = "utf-8-sig" if path.suffix.lower() == ".json" else "utf-8"
    try:
        return raw_bytes.decode(encoding)
    except UnicodeDecodeError as exc:
        raise ValueError(f"Cannot decode {label} file {path}: {exc}") from exc


def _parse_glossary_buckets(
    raw_buckets: Any,
    *,
    src: str,
    label: str,
) -> tuple[UnitBucket, ...]:
    if raw_buckets is None:
        return ()
    if not isinstance(raw_buckets, (list, tuple)):
        raise TypeError(
            f"Custom glossary entry {src!r} in {label} has invalid 'buckets': expected a list"
        )
    parsed: list[UnitBucket] = []
    for item in raw_buckets:
        if not isinstance(item, str):
            raise TypeError(f"Invalid bucket {item!r} in custom glossary entry {src!r} in {label}")
        normalized = item.strip().upper()
        if normalized not in _VALID_UNIT_BUCKETS:
            raise ValueError(
                f"Invalid bucket {item!r} in custom glossary entry {src!r} in {label}; "
                f"expected one of {sorted(_VALID_UNIT_BUCKETS)}"
            )
        bucket_val: UnitBucket = normalized  # type: ignore[assignment]
        if bucket_val not in parsed:
            parsed.append(bucket_val)
    return tuple(parsed)


def _validate_rule_buckets(raw_buckets: Any, *, entry_label: str, label: str) -> None:
    if raw_buckets is None:
        return
    if not isinstance(raw_buckets, (list, tuple)):
        raise TypeError(f"'{entry_label}' in {label} has invalid 'buckets': expected a list")
    for item in raw_buckets:
        if not isinstance(item, str):
            raise TypeError(f"Invalid bucket {item!r} in '{entry_label}' in {label}")
        normalized = item.strip().upper()
        if normalized not in _VALID_UNIT_BUCKETS:
            raise ValueError(
                f"Invalid bucket {item!r} in '{entry_label}' in {label}; "
                f"expected one of {sorted(_VALID_UNIT_BUCKETS)}"
            )


def _validate_rule_registers(raw_registers: Any, *, entry_label: str, label: str) -> None:
    if raw_registers is None:
        return
    if not isinstance(raw_registers, (list, tuple)):
        raise TypeError(f"'{entry_label}' in {label} has invalid 'registers': expected a list")
    for item in raw_registers:
        if not isinstance(item, str):
            raise TypeError(f"Invalid register {item!r} in '{entry_label}' in {label}")
        normalized = item.strip().lower()
        if normalized not in _VALID_REGISTERS:
            raise ValueError(
                f"Invalid register {item!r} in '{entry_label}' in {label}; "
                f"expected one of {sorted(_VALID_REGISTERS)}"
            )


def _is_single_term_mapping(value: Mapping[Any, Any]) -> bool:
    if not value:
        return False
    keys = {str(k) for k in value}
    if not (keys <= _GLOSSARY_ENTRY_FIELDS):
        return False
    if "target" not in keys and "mode" not in keys:
        return False
    return all(
        isinstance(v, str) or v is None or (str(k) == "buckets" and isinstance(v, (list, tuple)))
        for k, v in value.items()
    )


def _is_glossary_container(value: Any) -> bool:
    if isinstance(value, list):
        return all(isinstance(item, Mapping) for item in value)
    if isinstance(value, Mapping):
        if _is_single_term_mapping(value):
            return False
        return all(isinstance(v, (str, Mapping)) for v in value.values())
    return False


def _parse_glossary_mode(
    raw_mode: Any,
    *,
    src: str,
    label: str,
) -> Literal["keep", "translate"]:
    if raw_mode is None:
        return "translate"
    normalized = raw_mode.strip().lower() if isinstance(raw_mode, str) else ""
    if normalized not in ("keep", "translate"):
        raise ValueError(
            f"Custom glossary entry {src!r} in {label} has invalid 'mode': {raw_mode!r}; "
            "expected 'keep' or 'translate'"
        )
    return normalized  # type: ignore[return-value]


def parse_custom_glossary_text(
    raw_text: str,
    *,
    label: str = "Custom glossary",
    is_json: bool = False,
) -> dict[str, GlossaryTerm]:
    """Parse custom EN->ID glossary terms from a YAML or JSON string."""
    loaded = _load_yaml_or_json_text(raw_text, label=label, is_json=is_json)
    if loaded is None:
        return {}
    if (
        isinstance(loaded, Mapping)
        and "glossary" in loaded
        and set(loaded.keys()) <= _OVERLAY_ROOT_KEYS
        and _is_glossary_container(loaded["glossary"])
    ):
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
                    raise ValueError(f"Custom glossary entry {src!r} in {label} has empty target")
                terms[src] = GlossaryTerm(target=target, mode="translate", category="Custom")
            elif isinstance(raw_val, Mapping):
                mode = _parse_glossary_mode(raw_val.get("mode"), src=src, label=label)
                target_raw = raw_val.get("target")
                target = str(target_raw).strip() if target_raw is not None else ""
                if mode == "keep" and not target:
                    target = src
                if not target:
                    raise ValueError(
                        f"Custom glossary entry {src!r} in {label} requires a non-empty target"
                    )
                category = str(raw_val.get("category") or "Custom").strip() or "Custom"
                buckets = _parse_glossary_buckets(raw_val.get("buckets"), src=src, label=label)
                terms[src] = GlossaryTerm(
                    target=target,
                    mode=mode,
                    category=category,
                    buckets=buckets,
                )
            else:
                raise TypeError(
                    f"Custom glossary entry {src!r} in {label} must be a string or mapping"
                )
        return terms

    if isinstance(loaded, list):
        for idx, item in enumerate(loaded):
            if not isinstance(item, Mapping):
                raise TypeError(f"Custom glossary list item #{idx} in {label} must be a mapping")
            src = str(item.get("source") or item.get("term") or "").strip()
            if not src:
                raise ValueError(f"Custom glossary list item #{idx} in {label} requires 'source'")
            mode = _parse_glossary_mode(item.get("mode"), src=src, label=label)
            target_raw = item.get("target")
            target = str(target_raw).strip() if target_raw is not None else ""
            if mode == "keep" and not target:
                target = src
            if not target:
                raise ValueError(f"Custom glossary entry {src!r} in {label} requires 'target'")
            category = str(item.get("category") or "Custom").strip() or "Custom"
            buckets = _parse_glossary_buckets(item.get("buckets"), src=src, label=label)
            terms[src] = GlossaryTerm(
                target=target,
                mode=mode,
                category=category,
                buckets=buckets,
            )
        return terms

    raise ValueError(f"{label} must contain a mapping or list of {{source, target}} entries")


def _infer_rpgmv_id_project_root(path: Path) -> Path | None:
    from lokarpg._paths import infer_workspace_project_root

    return infer_workspace_project_root(path)


def _read_rules_text(
    path: Path,
    *,
    label: str,
    project_root: Path | None = None,
    max_bytes: int | None = None,
) -> str:
    inferred_root = project_root or _infer_rpgmv_id_project_root(path)
    if inferred_root is not None:
        from lokarpg.web.security import MAX_RULES_YAML_BYTES, read_bounded_workspace_text

        cap = max_bytes if max_bytes is not None else MAX_RULES_YAML_BYTES
        encoding = "utf-8-sig" if path.suffix.lower() == ".json" else "utf-8"
        if not path.exists() and not path.is_symlink():
            raise FileNotFoundError(f"{label} file not found: {path}")
        try:
            return read_bounded_workspace_text(
                path,
                inferred_root,
                max_bytes=cap,
                encoding=encoding,
                label=label,
            )
        except UnicodeDecodeError as exc:
            raise ValueError(f"Cannot decode {label} file {path}: {exc}") from exc
    return _read_text_file(path, label=label)


def load_custom_glossary(
    path: Path,
    *,
    project_root: Path | None = None,
    max_bytes: int | None = None,
) -> dict[str, GlossaryTerm]:
    """Load custom EN->ID glossary terms from a YAML or JSON file."""
    raw_text = _read_rules_text(
        path,
        label="Custom glossary",
        project_root=project_root,
        max_bytes=max_bytes,
    )
    return parse_custom_glossary_text(
        raw_text,
        label=f"Custom glossary file {path}",
        is_json=(path.suffix.lower() == ".json"),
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


def parse_custom_qa_rules_text(
    raw_text: str,
    *,
    label: str = "Custom QA rules",
    is_json: bool = False,
) -> CustomQARules:
    """Parse optional prompt_avoid_words, replacements, and qa_forbidden_words from text."""
    loaded = _load_yaml_or_json_text(raw_text, label=label, is_json=is_json)
    if loaded is None:
        return CustomQARules()
    if not isinstance(loaded, Mapping):
        raise TypeError(f"{label} must contain a mapping at root")

    raw_avoid = loaded.get("prompt_avoid_words")
    avoid_words: list[str] = []
    if raw_avoid is not None:
        if not isinstance(raw_avoid, list):
            raise ValueError(f"'prompt_avoid_words' in {label} must be a list of strings")
        for idx, item in enumerate(raw_avoid):
            if not isinstance(item, str):
                raise TypeError(f"'prompt_avoid_words[{idx}]' in {label} must be a string")
            text = item.strip()
            if text and text not in avoid_words:
                avoid_words.append(text)

    combined_raw_repl: list[tuple[str, Any]] = []
    for key_name in ("replacements", "postedit_rules"):
        raw_section = loaded.get(key_name)
        if raw_section is None:
            continue
        if not isinstance(raw_section, list):
            raise TypeError(f"'{key_name}' in {label} must be a list of rule mappings")
        for idx, item in enumerate(raw_section):
            combined_raw_repl.append((f"{key_name}[{idx}]", item))

    regex_count = 0
    replacements: list[dict[str, Any]] = []
    for entry_label, item in combined_raw_repl:
        if not isinstance(item, Mapping):
            raise TypeError(f"'{entry_label}' in {label} must be a mapping")
        entry = dict(item)
        if "pattern" not in entry and "source" in entry:
            raw_src = entry.pop("source")
            if not isinstance(raw_src, str) or not raw_src.strip():
                raise ValueError(f"'{entry_label}' in {label} has invalid 'source'")
            entry["pattern"] = raw_src.strip()
            if "replacement" not in entry and "target" in entry:
                raw_target = entry.pop("target")
                if not isinstance(raw_target, str):
                    raise TypeError(f"'{entry_label}.target' in {label} must be a string")
                entry["replacement"] = raw_target
        pat = entry.get("pattern")
        rep = entry.get("replacement")
        if not isinstance(pat, str) or not pat.strip():
            raise ValueError(f"'{entry_label}' in {label} requires non-empty string 'pattern'")
        if not isinstance(rep, str):
            raise TypeError(f"'{entry_label}' in {label} requires string 'replacement'")
        compiled: re.Pattern[str] | None = None
        if entry.get("regex"):
            regex_count += 1
            if regex_count > _MAX_REGEX_RULES_PER_FILE:
                raise ValueError(
                    f"{label} exceeds maximum of {_MAX_REGEX_RULES_PER_FILE} regex rules"
                )
            _validate_regex_safety(pat, label=f"'{entry_label}' in {label}")
            compiled = re.compile(pat)
        raw_npb = entry.get("not_preceded_by")
        if raw_npb is not None:
            if not isinstance(raw_npb, str) or not raw_npb.strip():
                raise ValueError(
                    f"'{entry_label}' in {label} requires non-empty string 'not_preceded_by'"
                )
            regex_count += 1
            if regex_count > _MAX_REGEX_RULES_PER_FILE:
                raise ValueError(
                    f"{label} exceeds maximum of {_MAX_REGEX_RULES_PER_FILE} regex rules"
                )
            _validate_regex_safety(raw_npb, label=f"'{entry_label}.not_preceded_by' in {label}")
            try:
                re.compile(raw_npb)
            except re.error as exc:
                raise ValueError(
                    f"Invalid 'not_preceded_by' regex in '{entry_label}' in {label}: {exc}"
                ) from exc
        raw_replace_group = entry.get("replace_group")
        if raw_replace_group is not None:
            if not isinstance(raw_replace_group, int) or isinstance(raw_replace_group, bool):
                raise ValueError(
                    f"'{entry_label}' in {label} has invalid 'replace_group': expected integer"
                )
            if compiled is None:
                raise ValueError(
                    f"'{entry_label}' in {label} cannot use 'replace_group' without regex=true"
                )
            if raw_replace_group < 0 or raw_replace_group > compiled.groups:
                raise ValueError(
                    f"'{entry_label}' in {label} has out-of-range 'replace_group' "
                    f"{raw_replace_group}; pattern defines {compiled.groups} group(s)"
                )
        if len(rep) > _MAX_REPLACEMENT_LENGTH:
            raise ValueError(
                f"Replacement template in '{entry_label}' in {label} exceeds maximum length "
                f"of {_MAX_REPLACEMENT_LENGTH} characters"
            )
        if entry.get("sentence_start_case") and not rep:
            raise ValueError(
                f"'{entry_label}' in {label} cannot use 'sentence_start_case' "
                "with empty 'replacement'"
            )
        if compiled is not None:
            import re._parser as sre_parser

            try:
                parsed_template = sre_parser.parse_template(rep, compiled)
            except (re.error, IndexError) as exc:
                raise ValueError(
                    f"Invalid replacement template in '{entry_label}' in {label}: {exc}"
                ) from exc
            if _count_template_backrefs(parsed_template) > _MAX_REPLACEMENT_BACKREFS:
                raise ValueError(
                    f"Replacement template in '{entry_label}' in {label} exceeds maximum of "
                    f"{_MAX_REPLACEMENT_BACKREFS} backreferences"
                )
        _validate_rule_buckets(entry.get("buckets"), entry_label=entry_label, label=label)
        _validate_rule_registers(entry.get("registers"), entry_label=entry_label, label=label)
        replacements.append(entry)

    combined_raw_forbidden: list[tuple[str, Any]] = []
    for key_name in ("qa_forbidden_words", "forbidden_words", "qa_rules"):
        raw_section = loaded.get(key_name)
        if raw_section is None:
            continue
        if not isinstance(raw_section, list):
            raise TypeError(f"'{key_name}' in {label} must be a list")
        for idx, item in enumerate(raw_section):
            combined_raw_forbidden.append((f"{key_name}[{idx}]", item))

    forbidden_words: list[str | dict[str, Any]] = []
    for entry_label, item in combined_raw_forbidden:
        if isinstance(item, str):
            pat = item.strip()
            if pat:
                regex_count += 1
                if regex_count > _MAX_REGEX_RULES_PER_FILE:
                    raise ValueError(
                        f"{label} exceeds maximum of {_MAX_REGEX_RULES_PER_FILE} regex rules"
                    )
                _validate_regex_safety(pat, label=f"'{entry_label}' in {label}")
                forbidden_words.append(pat)
        elif isinstance(item, Mapping):
            raw_pat = item.get("pattern") or item.get("regex")
            pat = raw_pat.strip() if isinstance(raw_pat, str) else ""
            if not pat:
                raise ValueError(f"'{entry_label}' in {label} requires 'pattern'")
            regex_count += 1
            if regex_count > _MAX_REGEX_RULES_PER_FILE:
                raise ValueError(
                    f"{label} exceeds maximum of {_MAX_REGEX_RULES_PER_FILE} regex rules"
                )
            _validate_regex_safety(pat, label=f"'{entry_label}' in {label}")
            _validate_rule_buckets(item.get("buckets"), entry_label=entry_label, label=label)
            _validate_rule_registers(item.get("registers"), entry_label=entry_label, label=label)
            forbidden_words.append(dict(item))
        else:
            raise TypeError(f"'{entry_label}' in {label} must be a string or mapping")

    return CustomQARules(
        prompt_avoid_words=tuple(avoid_words),
        replacements=tuple(replacements),
        qa_forbidden_words=tuple(forbidden_words),
    )


def load_custom_qa_rules(
    path: Path,
    *,
    project_root: Path | None = None,
    max_bytes: int | None = None,
) -> CustomQARules:
    """Load optional prompt_avoid_words, replacements, and qa_forbidden_words from YAML/JSON."""
    raw_text = _read_rules_text(
        path,
        label="Custom QA rules",
        project_root=project_root,
        max_bytes=max_bytes,
    )
    return parse_custom_qa_rules_text(
        raw_text,
        label=f"Custom QA rules file {path}",
        is_json=(path.suffix.lower() == ".json"),
    )


def compute_free_rules_hash(
    style_profile: GameStyleProfile | None,
    custom_qa_rules: CustomQARules | None,
) -> str:
    """Return Free/Hybrid glossary hash incorporating custom replacements when present."""
    base_hash = style_profile.glossary_hash() if style_profile is not None else "none"
    if custom_qa_rules is None or not custom_qa_rules.replacements:
        return base_hash
    return canonical_json_sha256(
        {
            "glossary_hash": base_hash,
            "replacements": list(custom_qa_rules.replacements),
        }
    )


def render_glossary_template_yaml(
    profile: GameStyleProfile | None,
    *,
    source_lang: str = "ja",
) -> str:
    """Render a valid custom glossary YAML template with low-confidence entries commented out."""
    lang_label = (source_lang or "ja").strip().upper() or "JA"
    lines: list[str] = [f"# LokaRPG Custom Glossary Template ({lang_label} -> ID)"]
    if profile is None or not profile.glossary:
        lines.append("# Uncomment and edit entries below as needed:")
        lines.append("# 蒼井海斗:")
        lines.append("#   target: Aoi Kaito")
        lines.append("#   mode: translate")
        lines.append("#   category: Actors")
        return "\n".join(lines) + "\n"

    active_entries: dict[str, dict[str, Any]] = {}
    low_entries: list[tuple[str, dict[str, Any]]] = []
    for raw_term, entry in profile.glossary.items():
        term = raw_term.strip()
        if not term:
            continue
        payload: dict[str, Any] = {
            "target": entry.target,
            "mode": entry.mode,
        }
        if entry.category:
            payload["category"] = entry.category
        if entry.buckets:
            payload["buckets"] = list(entry.buckets)
        if entry.confidence == "low":
            low_entries.append((term, payload))
        else:
            active_entries[term] = payload

    if active_entries:
        dumped_active = yaml.safe_dump(
            active_entries,
            sort_keys=False,
            allow_unicode=True,
        ).rstrip("\n")
        lines.append(dumped_active)

    if low_entries:
        if active_entries:
            lines.append("")
        lines.append("# Low-confidence entries (review, adjust target, then uncomment to apply):")
        for term, payload in low_entries:
            dumped = yaml.safe_dump(
                {term: payload},
                sort_keys=False,
                allow_unicode=True,
            ).rstrip("\n")
            for row in dumped.splitlines():
                lines.append(f"# {row}")

    return "\n".join(lines) + "\n"
