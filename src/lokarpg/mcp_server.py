"""Read-only MCP server (stdio) exposing LokaRPG inspection tools via `MCPServer` (mcp>=2,<3)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Literal, cast, get_args

import yaml

from lokarpg import __version__
from lokarpg._paths import is_reparse_or_symlink, resolve_game_work_dir
from lokarpg.core.custom_rules import render_glossary_template_yaml
from lokarpg.core.models import (
    GameStyleProfile,
    TextUnit,
    UnitBucket,
    sanitize_style_profile,
)
from lokarpg.core.qa import check_unit_qa
from lokarpg.core.script_detect import detect_project_source_lang
from lokarpg.core.validator import validate_translation
from lokarpg.engines.rm_json.inspector import inspect_project
from lokarpg.engines.rm_json.parser import extract_project
from lokarpg.translators.ai_client import (
    DEFAULT_MODEL_BY_PROVIDER,
    AIProviderKind,
    TranslationMode,
    estimate_translation_cost,
)
from lokarpg.translators.ai_translator import translation_items_from_parsed
from lokarpg.web.security import InputValidationError, read_bounded_workspace_text

_VALID_BUCKETS: frozenset[str] = frozenset(get_args(UnitBucket))
_VALID_MODES: frozenset[str] = frozenset({"free", "hybrid", "ai"})
_MAX_TEXT_CHARS = 65_536
_MAX_MODEL_ID_CHARS = 256


def _is_unc_or_device_path(raw: str) -> bool:
    return raw[:2].replace("\\", "/") == "//" or raw[:4].replace("\\", "/") == "/??/"


def _normalize_source_lang(source_lang: str) -> str:
    req = (source_lang or "auto").strip().lower()
    if req in ("auto", "en", "ja"):
        return req
    raise ValueError(f"Unsupported source_lang: {source_lang!r}")


def _validate_project_dir(game_dir: str) -> Path:
    """Validate that `game_dir` is a safe existing local directory without UNC/traversal."""
    if not isinstance(game_dir, str) or not game_dir.strip():
        raise ValueError("game_dir must be a non-empty directory path.")
    if "\x00" in game_dir:
        raise ValueError("game_dir contains an invalid null byte.")
    cleaned = game_dir.strip()
    if ".." in Path(cleaned).parts:
        raise ValueError("Path traversal segments ('..') are not allowed in game_dir.")
    if _is_unc_or_device_path(cleaned):
        raise ValueError("UNC or device-namespace paths are not allowed for game_dir.")
    expanded = os.path.expanduser(cleaned)
    if _is_unc_or_device_path(expanded):
        raise ValueError("UNC or device-namespace paths are not allowed for game_dir.")
    # Anchor relative paths against cwd lexically so ancestor junctions/symlinks on cwd are checked.
    expanded_path = Path(os.path.abspath(expanded))
    for candidate in (expanded_path, *expanded_path.parents):
        if candidate == candidate.parent:
            break
        if is_reparse_or_symlink(candidate):
            raise ValueError("Symlink or reparse-point project directories are not allowed.")
    path = expanded_path.resolve()
    if _is_unc_or_device_path(str(path)):
        raise ValueError("UNC or device-namespace paths are not allowed for game_dir.")
    if not path.exists():
        raise FileNotFoundError(f"Project directory does not exist: {path}")
    if not path.is_dir():
        raise ValueError(f"Project path is not a directory: {path}")
    return path


def _resolve_source_lang(units: list[TextUnit], source_lang: str) -> str:
    req = (source_lang or "auto").strip().lower()
    if req in ("en", "ja"):
        return req
    detected, _ = detect_project_source_lang(u.source_text for u in units)
    return "ja" if detected == "ja" else "en"


def _load_style_profile_readonly(project_root: Path) -> GameStyleProfile | None:
    """Read `.lokarpg/style_profile.yaml` (or legacy `.rpgmv_id`) without creating files."""
    work_dir = resolve_game_work_dir(project_root, validate=True)
    profile_path = work_dir / "style_profile.yaml"
    if not (is_reparse_or_symlink(profile_path) or profile_path.is_file()):
        return None
    text = read_bounded_workspace_text(
        profile_path,
        project_root,
        label="style_profile.yaml",
    )
    if not text.strip():
        return None
    try:
        profile = GameStyleProfile.from_yaml(text)
    except InputValidationError:
        raise
    except (yaml.YAMLError, TypeError, ValueError) as exc:
        raise ValueError(f"Invalid style_profile.yaml: {exc}") from exc
    return sanitize_style_profile(profile)


def mcp_scan_project(game_dir: str, *, source_lang: str = "auto") -> dict[str, Any]:
    """Read-only scan of an RPG Maker MV/MZ project directory."""
    root = _validate_project_dir(game_dir)
    eff_lang = _normalize_source_lang(source_lang)
    profile = inspect_project(root, source_lang=eff_lang)
    parsed = extract_project(profile, source_lang=eff_lang)

    eligible = [u for u in parsed.units if not u.protected_logic and not u.unsupported]
    protected = sum(1 for u in parsed.units if u.protected_logic)
    unsupported = sum(1 for u in parsed.units if u.unsupported)
    bucket_counts: dict[str, int] = {}
    for unit in eligible:
        bucket_counts[unit.bucket] = bucket_counts.get(unit.bucket, 0) + 1

    resolved_lang = _resolve_source_lang(eligible, eff_lang)
    return {
        "engine": profile.engine,
        "engine_display_name": profile.engine_display_name,
        "game_title": profile.game_title,
        "data_dir": str(profile.data_dir),
        "source_lang": resolved_lang,
        "unit_counts": {
            "total": len(parsed.units),
            "translatable": len(eligible),
            "protected_logic": protected,
            "unsupported": unsupported,
            "by_bucket": bucket_counts,
        },
        "dialogue_blocks": len(parsed.dialogue_blocks),
        "choice_groups": len(parsed.choice_groups),
        "scroll_blocks": len(parsed.scroll_blocks),
        "untouched_logic_total": parsed.logic_scan.untouched_english_like_total,
    }


def mcp_list_units(
    game_dir: str,
    *,
    source_lang: str = "auto",
    bucket: str | None = None,
    file_name: str | None = None,
    offset: int = 0,
    limit: int = 50,
) -> dict[str, Any]:
    """List translatable text units in a read-only paginated slice."""
    root = _validate_project_dir(game_dir)
    eff_lang = _normalize_source_lang(source_lang)
    profile = inspect_project(root, source_lang=eff_lang)
    parsed = extract_project(profile, source_lang=eff_lang)

    eff_offset = max(0, int(offset))
    eff_limit = max(1, min(200, int(limit)))
    bucket_filter: str | None = None
    if bucket is not None:
        cleaned_bucket = bucket.strip().upper()
        if not cleaned_bucket or cleaned_bucket not in _VALID_BUCKETS:
            raise ValueError(f"Unsupported bucket: {bucket!r}")
        bucket_filter = cleaned_bucket
    file_filter = file_name.strip().lower() if file_name else None

    eligible = [
        u
        for u in parsed.units
        if not u.protected_logic
        and not u.unsupported
        and (bucket_filter is None or u.bucket == bucket_filter)
        and (file_filter is None or u.file_name.lower() == file_filter)
    ]
    page = eligible[eff_offset : eff_offset + eff_limit]
    return {
        "total": len(eligible),
        "offset": eff_offset,
        "limit": eff_limit,
        "units": [
            {
                "unit_id": u.unit_id,
                "file_name": u.file_name,
                "bucket": u.bucket,
                "speaker": u.speaker,
                "location": u.location,
                "source_text": u.source_text,
                "choice_prefix": u.choice_prefix,
            }
            for u in page
        ],
    }


def mcp_check_qa_unit(
    source_text: str,
    translated_text: str,
    *,
    bucket: str = "DIALOGUE",
    speaker: str = "NARRATOR",
    source_lang: str = "en",
    unit_id: str = "mcp:check",
) -> dict[str, Any]:
    """Validate and run deterministic QA checks on a single source/translation pair."""
    norm_bucket = (bucket or "DIALOGUE").strip().upper()
    if norm_bucket not in _VALID_BUCKETS:
        raise ValueError(f"Unsupported bucket: {bucket!r}")
    typed_bucket = cast(UnitBucket, norm_bucket)
    eff_lang = _normalize_source_lang(source_lang)
    if len(source_text) > _MAX_TEXT_CHARS or len(translated_text) > _MAX_TEXT_CHARS:
        raise ValueError(f"Unit text exceeds maximum length of {_MAX_TEXT_CHARS} characters.")

    validation = validate_translation(
        source_text,
        translated_text,
        bucket=typed_bucket,
        source_lang=eff_lang,
    )
    unit = TextUnit(
        unit_id=unit_id,
        file_name="mcp.json",
        bucket=typed_bucket,
        source_text=source_text,
        speaker=speaker or "NARRATOR",
        location=unit_id,
    )
    qa_issues = check_unit_qa(
        unit,
        translated_text,
        source_lang=eff_lang,
        force_no_lingua=True,
    )
    return {
        "valid": validation.valid,
        "validation_issues": [
            {"layer": iss.layer, "code": iss.code, "message": iss.message}
            for iss in validation.issues
        ],
        "qa_flags": [iss.code for iss in qa_issues],
        "qa_issues": [
            {"code": iss.code, "detail": iss.detail, "severity": iss.severity} for iss in qa_issues
        ],
    }


def mcp_estimate_cost(
    game_dir: str,
    *,
    provider: str = "gemini",
    model_id: str | None = None,
    mode: str = "hybrid",
    source_lang: str = "auto",
) -> dict[str, Any]:
    """Estimate token usage and min/max USD translation cost for a project (read-only)."""
    root = _validate_project_dir(game_dir)
    norm_provider = (provider or "").strip().lower()
    if norm_provider not in DEFAULT_MODEL_BY_PROVIDER:
        raise ValueError(f"Unsupported provider: {provider!r}")
    eff_mode = (mode or "hybrid").strip().lower()
    if eff_mode not in _VALID_MODES:
        raise ValueError(f"Unsupported mode: {mode!r}")

    typed_provider = cast(AIProviderKind, norm_provider)
    typed_mode = cast(TranslationMode, eff_mode)
    if model_id is None:
        eff_model = DEFAULT_MODEL_BY_PROVIDER[typed_provider]
    else:
        cleaned_model = model_id.strip()
        if not cleaned_model or len(cleaned_model) > _MAX_MODEL_ID_CHARS:
            raise ValueError(
                f"model_id must be 1..{_MAX_MODEL_ID_CHARS} non-whitespace characters."
            )
        eff_model = cleaned_model

    eff_lang = _normalize_source_lang(source_lang)
    profile = inspect_project(root, source_lang=eff_lang)
    parsed = extract_project(profile, source_lang=eff_lang)
    items = translation_items_from_parsed(parsed)
    eligible = [u for u in parsed.units if not u.protected_logic and not u.unsupported]
    resolved_lang = _resolve_source_lang(eligible, eff_lang)

    cost = estimate_translation_cost(
        items,
        provider=typed_provider,
        model_id=eff_model,
        mode=typed_mode,
        source_lang=resolved_lang,
    )
    return {
        "provider": typed_provider,
        "model_id": eff_model,
        "mode": typed_mode,
        "source_lang": resolved_lang,
        "translatable_units": len(items),
        "input_tokens": cost.input_tokens,
        "output_tokens_min": cost.estimated_output_tokens_min,
        "output_tokens_max": cost.estimated_output_tokens_max,
        "min_usd": cost.min_usd,
        "max_usd": cost.max_usd,
    }


def mcp_get_glossary_template(game_dir: str, *, source_lang: str = "auto") -> dict[str, Any]:
    """Return a YAML custom glossary template derived from existing style_profile.yaml."""
    root = _validate_project_dir(game_dir)
    eff_lang = _normalize_source_lang(source_lang)
    profile = inspect_project(root, source_lang=eff_lang)
    parsed = extract_project(profile, source_lang=eff_lang)
    eligible = [u for u in parsed.units if not u.protected_logic and not u.unsupported]
    resolved_lang = _resolve_source_lang(eligible, eff_lang)
    style_profile = _load_style_profile_readonly(root)
    yaml_text = render_glossary_template_yaml(style_profile, source_lang=resolved_lang)
    return {
        "source_lang": resolved_lang,
        "has_style_profile": style_profile is not None,
        "glossary_entry_count": len(style_profile.glossary) if style_profile else 0,
        "yaml": yaml_text,
    }


def create_mcp_server() -> Any:
    """Create and configure a read-only `MCPServer` (mcp>=2,<3) with 5 LokaRPG tools."""
    try:
        from mcp.server import MCPServer
        from mcp.types import ToolAnnotations
    except ImportError as exc:
        raise RuntimeError(
            'Optional dependency "mcp" is not installed. Run: pip install "lokarpg[mcp]"'
        ) from exc

    server = MCPServer(
        name="lokarpg",
        version=__version__,
        instructions=(
            "Read-only LokaRPG MCP tools for inspecting RPG Maker MV/MZ projects, "
            "checking localization QA, estimating cost, and reading glossary templates."
        ),
    )
    read_only_ann = ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )

    @server.tool(name="scan_project", annotations=read_only_ann)
    def scan_project(game_dir: str, source_lang: str = "auto") -> dict[str, Any]:
        """Scan an RPG Maker MV/MZ project directory and return counts without mutating files."""
        return mcp_scan_project(game_dir, source_lang=source_lang)

    @server.tool(name="list_units", annotations=read_only_ann)
    def list_units(
        game_dir: str,
        source_lang: str = "auto",
        bucket: str | None = None,
        file_name: str | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> dict[str, Any]:
        """List translatable text units in a paginated read-only view."""
        return mcp_list_units(
            game_dir,
            source_lang=source_lang,
            bucket=bucket,
            file_name=file_name,
            offset=offset,
            limit=limit,
        )

    @server.tool(name="check_qa_unit", annotations=read_only_ann)
    def check_qa_unit(
        source_text: str,
        translated_text: str,
        bucket: str = "DIALOGUE",
        speaker: str = "NARRATOR",
        source_lang: str = "en",
        unit_id: str = "mcp:check",
    ) -> dict[str, Any]:
        """Validate escape codes and run deterministic QA checks on one translation pair."""
        return mcp_check_qa_unit(
            source_text,
            translated_text,
            bucket=bucket,
            speaker=speaker,
            source_lang=source_lang,
            unit_id=unit_id,
        )

    @server.tool(name="estimate_cost", annotations=read_only_ann)
    def estimate_cost(
        game_dir: str,
        provider: str = "gemini",
        model_id: str | None = None,
        mode: str = "hybrid",
        source_lang: str = "auto",
    ) -> dict[str, Any]:
        """Estimate token usage and USD cost for translating an RPG Maker project."""
        return mcp_estimate_cost(
            game_dir,
            provider=provider,
            model_id=model_id,
            mode=mode,
            source_lang=source_lang,
        )

    @server.tool(name="get_glossary_template", annotations=read_only_ann)
    def get_glossary_template(game_dir: str, source_lang: str = "auto") -> dict[str, Any]:
        """Render a read-only custom glossary YAML template from the project style profile."""
        return mcp_get_glossary_template(game_dir, source_lang=source_lang)

    return server


def main() -> int:
    """Run the LokaRPG MCP server over stdio transport."""
    server = create_mcp_server()
    transport: Literal["stdio"] = "stdio"
    server.run(transport=transport)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
