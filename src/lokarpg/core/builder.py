"""Output patch ZIP builder, delta patcher, coverage report, Excel review, and MTool interop."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import time
import zipfile
import zlib
from collections import Counter, defaultdict, deque
from collections.abc import Collection, Mapping, Sequence
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, get_args

if TYPE_CHECKING:
    from openpyxl.cell import WriteOnlyCell

from lokarpg.core.cache import (
    TranslationCache,
    assert_no_secrets,
    build_cache_key,
    hash_source_text,
)
from lokarpg.core.layout import apply_layout, resolve_layout_config
from lokarpg.core.models import (
    CacheEntry,
    CoverageQuarantinedItem,
    CoverageReport,
    DeltaPatchEntry,
    DeltaPatchFile,
    EncryptedOrCorruptDataError,
    ExternalLocalizationInfo,
    LayoutPlan,
    LayoutProfile,
    LayoutReport,
    ParsedProject,
    QAReport,
    QuarantinedUnit,
    RefusedSegment,
    SystemTranslationReport,
    TextUnit,
    UnitBucket,
    ValidationIssue,
)
from lokarpg.core.precedence import (
    build_unit_manual_keys,
    build_unit_manual_xlsx_key,
    resolve_effective_translation,
)
from lokarpg.core.qa import classify_qa_flags_severity, count_qa_severities
from lokarpg.core.shield import tokenize_mv_escapes
from lokarpg.core.validator import (
    collect_command_skeleton,
    evaluate_structure_invariants,
    validate_batch,
    validate_translation,
)
from lokarpg.engines.base import EngineType, get_engine_spec
from lokarpg.engines.rm_json import inspector
from lokarpg.engines.rm_json.inspector import (
    decode_mv_json_bytes,
    inspect_project,
    read_mv_json,
)
from lokarpg.engines.rm_json.parser import (
    EventStructureSnapshot,
    InjectedEventFile,
    extract_project,
    inject_project,
    snapshot_event_structure,
)

logger = logging.getLogger(__name__)
_VALID_BUCKETS: frozenset[str] = frozenset(get_args(UnitBucket))


def _coerce_bucket(raw: str) -> UnitBucket:
    if raw in _VALID_BUCKETS:
        return raw  # type: ignore[return-value]
    return "DIALOGUE"


class OutputBuildError(RuntimeError):
    """Raised when structural validation fails prior to packaging output patches."""


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_bytes_capped(
    path: Path,
    max_bytes: int,
    *,
    kind: str = "JSON",
    error_code: str = "json_too_large",
) -> bytes:
    # Check stat size before reading to avoid loading oversized files into memory.
    if path.stat().st_size > max_bytes:
        raise EncryptedOrCorruptDataError(
            error_code,
            f"File {kind} melebihi batas ukuran aman ({max_bytes} byte): {path.name}",
        )
    return path.read_bytes()


def _verify_event_data_invariants(orig: Any, patched: Any, file_name: str) -> None:
    if orig is None:
        return
    snapshot = (
        orig
        if isinstance(orig, EventStructureSnapshot)
        else snapshot_event_structure(orig, file_name)
    )
    if snapshot is None:
        return

    cmd_checks: list[tuple[str, tuple[int, ...], list[Any]]] = []
    if snapshot.kind == "common_events":
        if not isinstance(patched, list):
            raise OutputBuildError(f"{file_name} must remain a JSON array")
        if snapshot.top_len != len(patched):
            raise OutputBuildError(f"Array length changed in {file_name}")
        for idx, p_ev in enumerate(patched):
            key = (idx,)
            if key in snapshot.command_skeletons:
                if not isinstance(p_ev, dict) or not isinstance(p_ev.get("list"), list):
                    raise OutputBuildError(
                        f"Corrupted event entry in {file_name} commonEvents[{idx}]"
                    )
                cmd_checks.append((f"commonEvents[{idx}]", key, p_ev["list"]))
    else:
        if snapshot.kind == "troops":
            if not isinstance(patched, list):
                raise OutputBuildError(f"{file_name} must remain a JSON array")
            patched_items = patched
            array_err = f"Array length changed in {file_name}"
            prefix = "troops"
        else:
            if not isinstance(patched, dict) or not isinstance(patched.get("events"), list):
                raise OutputBuildError(
                    f"{file_name} must remain a JSON object with an 'events' array"
                )
            patched_items = patched["events"]
            array_err = f"Event array length changed in {file_name}"
            prefix = "events"

        if snapshot.top_len != len(patched_items):
            raise OutputBuildError(array_err)
        for idx, p_item in enumerate(patched_items):
            if idx in snapshot.page_counts:
                if not isinstance(p_item, dict) or not isinstance(p_item.get("pages"), list):
                    raise OutputBuildError(f"Corrupted item entry in {file_name} {prefix}[{idx}]")
                if snapshot.page_counts[idx] != len(p_item["pages"]):
                    raise OutputBuildError(f"Page count changed in {file_name} {prefix}[{idx}]")
                for p_idx, p_pg in enumerate(p_item["pages"]):
                    key = (idx, p_idx)
                    if key in snapshot.command_skeletons:
                        if not isinstance(p_pg, dict) or not isinstance(p_pg.get("list"), list):
                            raise OutputBuildError(
                                f"Corrupted page entry in {file_name} "
                                f"{prefix}[{idx}].pages[{p_idx}]"
                            )
                        cmd_checks.append((f"{prefix}[{idx}].pages[{p_idx}]", key, p_pg["list"]))

    non_fatal_warnings: list[tuple[str, ValidationIssue]] = []
    for label, key, p_list in cmd_checks:
        orig_skeleton, orig_anomalies = snapshot.command_skeletons[key]
        patched_skeleton, patched_anomalies = collect_command_skeleton(p_list, "patched")
        fatal, warnings = evaluate_structure_invariants(
            orig_skeleton,
            orig_anomalies,
            patched_skeleton,
            patched_anomalies,
        )
        for warn in warnings:
            logger.debug(
                "Non-fatal structure anomaly in %s (%s): %s - %s",
                file_name,
                label,
                warn.code,
                warn.message,
            )
            non_fatal_warnings.append((label, warn))
        if fatal:
            first = fatal[0]
            raise OutputBuildError(
                f"Structure check failed in {file_name} ({label}): {first.code} - {first.message}"
            )

    if non_fatal_warnings:
        first_label, first_warn = non_fatal_warnings[0]
        logger.warning(
            "Non-fatal structure anomalies in %s: %d pre-existing issue(s) tolerated "
            "(first in %s: %s - %s)",
            file_name,
            len(non_fatal_warnings),
            first_label,
            first_warn.code,
            first_warn.message,
        )


def _verify_event_file_invariants(orig_path: Path, patched_path: Path, file_name: str) -> None:
    orig = read_mv_json(orig_path)
    patched = read_mv_json(patched_path)
    _verify_event_data_invariants(orig, patched, file_name)


def _strict_values_equal(orig_val: Any, patched_val: Any) -> bool:
    if type(orig_val) is not type(patched_val):
        return False
    if isinstance(orig_val, dict):
        if set(orig_val.keys()) != set(patched_val.keys()):
            return False
        return all(_strict_values_equal(orig_val[k], patched_val[k]) for k in orig_val)
    if isinstance(orig_val, list):
        if len(orig_val) != len(patched_val):
            return False
        return all(
            _strict_values_equal(o_item, p_item)
            for o_item, p_item in zip(orig_val, patched_val, strict=True)
        )
    return bool(orig_val == patched_val)


def _system_message_placeholders(text: str) -> Counter[str]:
    return Counter(
        tok.code_key
        for tok in tokenize_mv_escapes(text)
        if tok.kind == "ESCAPE_PRINTF" or tok.code_key == "\\g"
    )


_DATABASE_MESSAGE_ALLOWED_FIELDS: dict[str, frozenset[str]] = {
    "Actors.json": frozenset({"name", "nickname", "profile", "note"}),
    "Classes.json": frozenset({"name", "note"}),
    "Skills.json": frozenset({"name", "description", "message1", "message2", "note"}),
    "Items.json": frozenset({"name", "description", "note"}),
    "Weapons.json": frozenset({"name", "description", "note"}),
    "Armors.json": frozenset({"name", "description", "note"}),
    "Enemies.json": frozenset({"name", "note"}),
    "States.json": frozenset({"name", "message1", "message2", "message3", "message4", "note"}),
}

_HELP_DESC_BLOCK_RE = re.compile(
    r"(<Help\s+Description>)(.*?)(</Help\s+Description>)",
    re.IGNORECASE | re.DOTALL,
)


def _strip_help_description_body(note: str) -> str:
    return _HELP_DESC_BLOCK_RE.sub(lambda m: f"{m.group(1)}{m.group(3)}", note)


def _verify_database_messages_data_invariants(
    orig: Any,
    patched_data: Any,
    file_name: str,
    allowed_fields: Collection[str],
) -> None:
    if not isinstance(orig, list) or not isinstance(patched_data, list):
        raise OutputBuildError(f"{file_name} must remain a JSON array")
    if len(orig) != len(patched_data):
        raise OutputBuildError(
            f"Array length changed in {file_name}: {len(orig)} != {len(patched_data)}"
        )

    allowed_set = set(allowed_fields)
    for idx, (o_row, p_row) in enumerate(zip(orig, patched_data, strict=True)):
        if o_row is None:
            if p_row is not None:
                raise OutputBuildError(f"{file_name}[{idx}] null slot was overwritten")
            continue
        if p_row is None:
            raise OutputBuildError(f"{file_name}[{idx}] became null")
        if not isinstance(o_row, dict) or not isinstance(p_row, dict):
            raise OutputBuildError(f"Type changed for {file_name}[{idx}]")
        if set(o_row.keys()) != set(p_row.keys()):
            raise OutputBuildError(f"Keys changed in {file_name}[{idx}]")

        for key, o_val in o_row.items():
            p_val = p_row[key]
            if key not in allowed_set:
                if not _strict_values_equal(o_val, p_val):
                    raise OutputBuildError(f"Non-message field changed in {file_name}[{idx}].{key}")
                continue
            if type(o_val) is not type(p_val):
                raise OutputBuildError(f"Type changed for {file_name}[{idx}].{key}")
            if isinstance(o_val, str):
                if key == "note":
                    if _strip_help_description_body(o_val) != _strip_help_description_body(p_val):
                        raise OutputBuildError(
                            f"Non-Help Description note content changed in {file_name}[{idx}].note"
                        )
                    continue
                expected = _system_message_placeholders(o_val)
                actual = _system_message_placeholders(p_val)
                if expected != actual:
                    raise OutputBuildError(
                        f"Placeholder mismatch in {file_name}[{idx}].{key}: "
                        f"expected {dict(expected)}, got {dict(actual)}"
                    )
            elif not _strict_values_equal(o_val, p_val):
                raise OutputBuildError(f"{file_name}[{idx}].{key} changed")


def _verify_database_messages_invariants(
    orig_path: Path,
    patched_data: Any,
    file_name: str,
    allowed_fields: Collection[str],
) -> None:
    _verify_database_messages_data_invariants(
        read_mv_json(orig_path), patched_data, file_name, allowed_fields
    )


def _verify_system_data_invariants(orig: Any, patched: Any) -> None:
    if not isinstance(orig, dict) or not isinstance(patched, dict):
        raise OutputBuildError("System.json must remain a JSON object")

    if set(orig.keys()) != set(patched.keys()):
        raise OutputBuildError("Top-level keys changed in System.json")

    if not _strict_values_equal(orig.get("versionId"), patched.get("versionId")):
        raise OutputBuildError("System.json 'versionId' changed")
    if not _strict_values_equal(orig.get("encryptionKey"), patched.get("encryptionKey")):
        raise OutputBuildError("System.json 'encryptionKey' changed")

    for key, orig_val in orig.items():
        if key != "terms" and not _strict_values_equal(orig_val, patched[key]):
            raise OutputBuildError(f"Non-terms field changed in System.json: {key}")

    if "terms" not in orig:
        return

    orig_terms = orig["terms"]
    patched_terms = patched["terms"]
    if orig_terms is None and patched_terms is None:
        return
    if not isinstance(orig_terms, dict) or not isinstance(patched_terms, dict):
        raise OutputBuildError("System.json 'terms' must remain a JSON object")
    if set(orig_terms.keys()) != set(patched_terms.keys()):
        raise OutputBuildError("Keys changed inside System.json 'terms'")

    for field in orig_terms:
        if field in ("commands", "messages"):
            continue
        if not _strict_values_equal(orig_terms[field], patched_terms[field]):
            raise OutputBuildError(f"System.json 'terms.{field}' changed")

    if "commands" in orig_terms:
        orig_commands = orig_terms["commands"]
        patched_commands = patched_terms["commands"]
        if orig_commands is None:
            if patched_commands is not None:
                raise OutputBuildError("System.json 'terms.commands' changed from null")
        else:
            if not isinstance(orig_commands, list) or not isinstance(patched_commands, list):
                raise OutputBuildError("System.json 'terms.commands' must remain an array")
            if len(orig_commands) != len(patched_commands):
                raise OutputBuildError(
                    f"System.json 'terms.commands' length changed: "
                    f"{len(orig_commands)} != {len(patched_commands)}"
                )
            for idx, (o_cmd, p_cmd) in enumerate(zip(orig_commands, patched_commands, strict=True)):
                if o_cmd is None and p_cmd is not None:
                    raise OutputBuildError(
                        f"System.json 'terms.commands[{idx}]' null slot was overwritten"
                    )
                if o_cmd is not None and p_cmd is None:
                    raise OutputBuildError(f"System.json 'terms.commands[{idx}]' became null")
                if type(o_cmd) is not type(p_cmd):
                    raise OutputBuildError(f"Type changed for System.json 'terms.commands[{idx}]'")

    if "messages" in orig_terms:
        orig_msgs = orig_terms["messages"]
        patched_msgs = patched_terms["messages"]
        if orig_msgs is None:
            if patched_msgs is not None:
                raise OutputBuildError("System.json 'terms.messages' changed from null")
        else:
            if not isinstance(orig_msgs, dict) or not isinstance(patched_msgs, dict):
                raise OutputBuildError("System.json 'terms.messages' must remain a JSON object")
            if set(orig_msgs.keys()) != set(patched_msgs.keys()):
                raise OutputBuildError("Keys changed inside System.json 'terms.messages'")
            for msg_key, o_val in orig_msgs.items():
                p_val = patched_msgs[msg_key]
                if type(o_val) is not type(p_val):
                    raise OutputBuildError(
                        f"Type changed for System.json 'terms.messages.{msg_key}'"
                    )
                if isinstance(o_val, str):
                    expected = _system_message_placeholders(o_val)
                    actual = _system_message_placeholders(p_val)
                    if expected != actual:
                        raise OutputBuildError(
                            f"Placeholder mismatch in System.json 'terms.messages.{msg_key}': "
                            f"expected {dict(expected)}, got {dict(actual)}"
                        )
                elif not _strict_values_equal(o_val, p_val):
                    raise OutputBuildError(f"System.json 'terms.messages.{msg_key}' changed")


def _verify_system_json_invariants(orig_path: Path, patched_path: Path) -> None:
    _verify_system_data_invariants(read_mv_json(orig_path), read_mv_json(patched_path))


def _format_external_plugin_label(ext_info: ExternalLocalizationInfo) -> str:
    """Return a human-readable plugin label for external localization guides."""
    return ext_info.plugin_name.replace("_", " ").strip() or "External Localization"


def _cara_pasang_text(
    game_title: str,
    rel_prefix: str,
    *,
    engine: EngineType = "mv",
    external_localization: ExternalLocalizationInfo | None = None,
) -> str:
    """Build concise, engine- and patch-type-specific installation instructions."""
    spec = get_engine_spec(engine)
    title = game_title or spec.display_name
    data_rel_path = f"{rel_prefix.rstrip('/')}/"

    joiplay_note = (
        "\nCatatan JoiPlay (Android):\n"
        "- Ekstrak ZIP memakai ZArchiver agar struktur folder & huruf besar/kecil tetap utuh.\n"
        "- Jika patch belum terbaca, hapus file .file_list dan .path_cache di folder game.\n"
    )
    if external_localization is not None and external_localization.selected_source_language:
        plugin_label = _format_external_plugin_label(external_localization)
        ext_rel_path = external_localization.file_rel_path
        return (
            f"CARA PASANG - {title} ({spec.display_name} - {plugin_label})\n\n"
            f"1. Cadangkan file {ext_rel_path} asli.\n"
            f"2. Ekstrak ZIP ini ke folder utama game (sejajar .exe).\n"
            f"3. Pilih Replace / Timpa saat diminta (folder {data_rel_path} tidak berubah).\n\n"
            f"Uninstall: kembalikan file {ext_rel_path} cadangan Anda.\n"
            f"{joiplay_note}"
        )

    return (
        f"CARA PASANG - {title} ({spec.display_name})\n\n"
        f"1. Cadangkan folder {data_rel_path} asli.\n"
        f"2. Ekstrak ZIP ini ke folder utama game (sejajar .exe).\n"
        f"3. Pilih Replace / Timpa saat diminta.\n\n"
        f"Uninstall: kembalikan folder {data_rel_path} cadangan Anda.\n"
        f"{joiplay_note}"
    )


def build_patch_zip(
    parsed: ParsedProject,
    translations: Mapping[str, str],
    output_zip_path: Path,
    *,
    layout_plan: LayoutPlan | None = None,
    translate_system: bool = True,
    system_dict_path: Path | None = None,
    font_path_override: Path | None = None,
    force_fallback_font: bool = False,
    source_lang: str = "en",
    layout_profile: LayoutProfile = "default",
    save_safe: bool = False,
) -> tuple[Path, dict[str, Any]]:
    """Verify structure invariants and package a strict-allowlist `<GameName>_patch_id.zip`."""
    eff_save_safe = bool(save_safe or (layout_plan is not None and layout_plan.config.save_safe))
    plan = layout_plan or apply_layout(
        parsed,
        translations,
        font_path_override=font_path_override,
        force_fallback_font=force_fallback_font,
        layout_profile=layout_profile,
        save_safe=eff_save_safe,
    )
    src_data_dir = parsed.profile.data_dir
    try:
        rel_prefix = src_data_dir.relative_to(parsed.profile.project_root).as_posix()
    except ValueError:
        rel_prefix = "data"
    if rel_prefix in ("", "."):
        rel_prefix = "data"
    if parsed.profile.engine == "mz" and rel_prefix.casefold() not in (
        "data",
        "contents/resources/app.nw/data",
    ):
        raise OutputBuildError(f"RPG Maker MZ patch requires 'data' prefix, got {rel_prefix!r}")

    out_path = output_zip_path.resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=out_path.parent,
        prefix=".patch-id-",
        suffix=".zip.tmp",
        delete=False,
    ) as tmp_f:
        tmp_zip_path = Path(tmp_f.name)

    try:
        with (
            zipfile.ZipFile(tmp_zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf,
            tempfile.TemporaryDirectory() as tmp_dir_str,
        ):
            staging_dir = Path(tmp_dir_str)
            file_records: list[dict[str, Any]] = []
            ext_info = parsed.profile.external_localization
            if ext_info is not None and ext_info.selected_source_language:
                from lokarpg.engines.rm_json.external_l10n import inject_hendrix_csv

                sys_report = None
                raw_ext_rel = ext_info.file_rel_path.replace("\\", "/")
                ext_rel_pure = PurePosixPath(raw_ext_rel)
                if (
                    not raw_ext_rel
                    or raw_ext_rel.startswith("/")
                    or ext_rel_pure.is_absolute()
                    or not ext_rel_pure.parts
                    or ".." in ext_rel_pure.parts
                    or ext_rel_pure.as_posix() == "."
                    or ":" in ext_rel_pure.parts[0]
                ):
                    raise OutputBuildError(
                        f"Unsafe external localization path: {ext_info.file_rel_path!r}"
                    )
                ext_rel_norm = ext_rel_pure.as_posix()
                project_root_resolved = parsed.profile.project_root.resolve()
                ext_src_path = (project_root_resolved / ext_rel_norm).resolve()
                try:
                    ext_src_path.relative_to(project_root_resolved)
                except ValueError as exc:
                    raise OutputBuildError(
                        f"External localization path escapes project root: "
                        f"{ext_info.file_rel_path!r}"
                    ) from exc
                ext_staged_path = staging_dir / ext_rel_pure.name
                ext_layout_cfg = resolve_layout_config(
                    parsed.profile,
                    used_fallback_font=force_fallback_font,
                )
                inject_hendrix_csv(
                    parsed.profile,
                    plan.translations,
                    ext_staged_path,
                    layout_config=ext_layout_cfg,
                    font_path_override=font_path_override,
                    force_fallback=force_fallback_font,
                )
                from lokarpg.engines.rm_json.external_l10n import (
                    MAX_CSV_FILE_BYTES,
                    MAX_STAGED_CSV_FILE_BYTES,
                )

                orig_bytes = _read_bytes_capped(
                    ext_src_path,
                    MAX_CSV_FILE_BYTES,
                    kind="CSV",
                    error_code="csv_too_large",
                )
                patched_bytes = _read_bytes_capped(
                    ext_staged_path,
                    MAX_STAGED_CSV_FILE_BYTES,
                    kind="CSV",
                    error_code="csv_too_large",
                )
                file_name = ext_rel_pure.name
                zf.writestr(ext_rel_norm, patched_bytes)
                file_records.append(
                    {
                        "archive_path": ext_rel_norm,
                        "file_name": file_name,
                        "orig_sha256": _sha256_bytes(orig_bytes),
                        "patched_sha256": _sha256_bytes(patched_bytes),
                        "bytes_size": len(patched_bytes),
                    }
                )
            else:
                captured_events: dict[str, InjectedEventFile] = {}
                sys_report = inject_project(
                    parsed,
                    plan.translations,
                    output_data_dir=staging_dir,
                    translate_system=translate_system,
                    system_dict_path=system_dict_path,
                    paginated_blocks=plan.paginated_blocks,
                    capture_injected=captured_events,
                    write_event_files=False,
                    source_lang=source_lang,
                    save_safe=eff_save_safe,
                )

                staged_files = {
                    staged_file.name: staged_file
                    for staged_file in staging_dir.glob("*.json")
                    if staged_file.is_file()
                }
                candidate_names = sorted(set(captured_events) | set(staged_files))

                db_allowed_cf = {
                    name.casefold(): fields
                    for name, fields in _DATABASE_MESSAGE_ALLOWED_FIELDS.items()
                }
                for file_name in candidate_names:
                    file_name_cf = file_name.casefold()
                    if file_name_cf == "mapinfos.json":
                        continue
                    orig_file = inspector.find_child_ci(src_data_dir, file_name, want_dir=False)
                    if orig_file is None or not orig_file.is_file():
                        continue
                    orig_bytes = _read_bytes_capped(orig_file, inspector.MAX_JSON_FILE_BYTES)
                    captured = captured_events.pop(file_name, None)
                    patched_bytes = (
                        captured.patched_bytes
                        if captured is not None
                        else _read_bytes_capped(
                            staged_files[file_name], inspector.MAX_JSON_FILE_BYTES
                        )
                    )
                    orig_sha = _sha256_bytes(orig_bytes)
                    patched_sha = _sha256_bytes(patched_bytes)
                    if orig_sha == patched_sha:
                        continue

                    if file_name_cf == "system.json":
                        _verify_system_data_invariants(
                            decode_mv_json_bytes(orig_bytes, orig_file),
                            decode_mv_json_bytes(patched_bytes, staged_files[file_name]),
                        )
                    elif file_name_cf in db_allowed_cf:
                        patched_db_data = (
                            captured.patched_data
                            if captured is not None
                            else decode_mv_json_bytes(patched_bytes, staged_files[file_name])
                        )
                        _verify_database_messages_data_invariants(
                            decode_mv_json_bytes(orig_bytes, orig_file),
                            patched_db_data,
                            file_name,
                            db_allowed_cf[file_name_cf],
                        )
                    elif captured is not None:
                        _verify_event_data_invariants(
                            captured.orig_snapshot,
                            captured.patched_data,
                            file_name,
                        )
                    else:
                        _verify_event_data_invariants(
                            decode_mv_json_bytes(orig_bytes, orig_file),
                            decode_mv_json_bytes(patched_bytes, staged_files[file_name]),
                            file_name,
                        )

                    out_file_name = orig_file.name
                    archive_path = f"{rel_prefix}/{out_file_name}"
                    zf.writestr(archive_path, patched_bytes)
                    file_records.append(
                        {
                            "archive_path": archive_path,
                            "file_name": out_file_name,
                            "orig_sha256": orig_sha,
                            "patched_sha256": patched_sha,
                            "bytes_size": len(patched_bytes),
                        }
                    )

                # Patch active js/plugins.js display parameters when present and translated.
                has_plugins_translations = any(
                    u.file_name == "plugins.js"
                    and not u.protected_logic
                    and not u.unsupported
                    and u.unit_id in plan.translations
                    for u in parsed.units
                )
                js_dir = (
                    inspector.find_child_ci(parsed.profile.app_root, "js", want_dir=True)
                    if has_plugins_translations
                    else None
                )
                orig_plugins_js = (
                    inspector.find_child_ci(js_dir, "plugins.js", want_dir=False)
                    if js_dir is not None
                    else None
                )
                if orig_plugins_js is not None and js_dir is not None and orig_plugins_js.is_file():
                    if inspector._is_reparse_or_symlink(js_dir) or inspector._is_reparse_or_symlink(
                        orig_plugins_js
                    ):
                        logger.warning(
                            "Skipping js/plugins.js patching (symlink/reparse point): %s",
                            orig_plugins_js,
                        )
                    else:
                        from lokarpg.engines.rm_json.plugins_parser import (
                            inject_plugins_js_translations,
                        )

                        try:
                            safe_plugins_js = inspector._ensure_within_base(
                                orig_plugins_js,
                                parsed.profile.project_root.resolve(),
                                "plugins.js",
                            )
                            orig_p_bytes = _read_bytes_capped(
                                safe_plugins_js, inspector.MAX_JSON_FILE_BYTES
                            )
                            orig_p_text = orig_p_bytes.decode("utf-8-sig", errors="strict")
                        except (UnicodeDecodeError, EncryptedOrCorruptDataError, OSError) as exc:
                            logger.warning("Skipping invalid js/plugins.js during build: %s", exc)
                            orig_p_text = ""
                        if orig_p_text:
                            patched_p_text = inject_plugins_js_translations(
                                orig_p_text,
                                parsed.units,
                                plan.translations,
                                source_lang=source_lang,
                                custom_tags=parsed.profile.plugins.custom_text_macros,
                                enable_mz_slug_macros=parsed.profile.engine != "mv",
                            )
                            if patched_p_text != orig_p_text:
                                patched_p_bytes = patched_p_text.encode(
                                    "utf-8-sig"
                                    if orig_p_bytes.startswith(b"\xef\xbb\xbf")
                                    else "utf-8"
                                )
                                try:
                                    app_rel = (
                                        parsed.profile.app_root.resolve()
                                        .relative_to(parsed.profile.project_root.resolve())
                                        .as_posix()
                                    )
                                except ValueError:
                                    app_rel = ""
                                p_rel = (
                                    f"{app_rel}/{js_dir.name}/{orig_plugins_js.name}"
                                    if app_rel and app_rel != "."
                                    else f"{js_dir.name}/{orig_plugins_js.name}"
                                )
                                zf.writestr(p_rel, patched_p_bytes)
                                file_records.append(
                                    {
                                        "archive_path": p_rel,
                                        "file_name": orig_plugins_js.name,
                                        "orig_sha256": _sha256_bytes(orig_p_bytes),
                                        "patched_sha256": _sha256_bytes(patched_p_bytes),
                                        "bytes_size": len(patched_p_bytes),
                                    }
                                )

            manifest: dict[str, Any] = {
                "schema_version": 1,
                "engine": parsed.profile.engine_display_name,
                "engine_id": parsed.profile.engine,
                "game_title": parsed.profile.game_title,
                "data_prefix": rel_prefix,
                "layout_profile": plan.config.layout_profile,
                "save_safe": eff_save_safe,
                "created_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "active_plugins": list(parsed.profile.plugins.active_plugins),
                "system_report": sys_report.model_dump(mode="json") if sys_report else None,
                "files": file_records,
            }
            assert_no_secrets(manifest, field_path="manifest")

            manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
            cara_bytes = _cara_pasang_text(
                parsed.profile.game_title,
                rel_prefix,
                engine=parsed.profile.engine,
                external_localization=parsed.profile.external_localization,
            ).encode("utf-8")
            zf.writestr("manifest.json", manifest_bytes)
            zf.writestr("CARA_PASANG.txt", cara_bytes)

        with tmp_zip_path.open("rb+") as zip_handle:
            os.fsync(zip_handle.fileno())
        _replace_with_retry(tmp_zip_path, out_path)
    finally:
        if tmp_zip_path.exists():
            tmp_zip_path.unlink(missing_ok=True)

    return out_path, manifest


def _replace_with_retry(
    src: Path,
    dst: Path,
    *,
    attempts: int = 5,
    base_delay: float = 0.02,
) -> None:
    # Retry briefly on Windows AV/indexer transient PermissionError (WinError 5/32).
    for attempt in range(attempts):
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            is_retryable = isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in (
                5,
                32,
            )
            if not is_retryable or attempt == attempts - 1:
                raise
            time.sleep(base_delay * (attempt + 1))


def _atomic_write_text(path: Path, text: str) -> Path:
    out = path.resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".lokarpg-", suffix=".tmp", dir=out.parent)
    tmp_path = Path(tmp_name)
    fd_owned = False
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            fd_owned = True
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        _replace_with_retry(tmp_path, out)
    except BaseException:
        if not fd_owned:
            with suppress(OSError):
                os.close(fd)
        with suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise
    return out


def export_delta_patch(
    parsed: ParsedProject,
    translations: Mapping[str, str],
    output_path: Path,
) -> DeltaPatchFile:
    """Export portable community `patch-delta.json` containing hashes and translations only."""
    entries: list[DeltaPatchEntry] = []
    for unit in parsed.units:
        if unit.protected_logic or unit.unsupported or unit.unit_id not in translations:
            continue
        entries.append(
            DeltaPatchEntry(
                file_name=unit.file_name,
                unit_id=unit.unit_id,
                location=unit.location,
                source_hash=hash_source_text(unit.source_text),
                translation=translations[unit.unit_id],
                bucket=unit.bucket,
                speaker=unit.speaker,
            )
        )

    delta = DeltaPatchFile(
        schema_version=1,
        engine=parsed.profile.engine,
        game_title=parsed.profile.game_title,
        entries=tuple(entries),
    )
    _atomic_write_text(
        output_path,
        json.dumps(delta.model_dump(mode="json"), ensure_ascii=False, indent=2),
    )
    return delta


def _pop_unused_index(queue: deque[int] | None, used_indices: set[int]) -> int | None:
    if not queue:
        return None
    while queue:
        idx = queue.popleft()
        if idx not in used_indices:
            used_indices.add(idx)
            return idx
    return None


def _pop_tiered_delta_index(
    by_bs: Mapping[tuple[Any, str, str], deque[int]],
    by_b: Mapping[tuple[Any, str], deque[int]],
    by_h: Mapping[Any, deque[int]],
    prefix: Any,
    used_indices: set[int],
    unit: TextUnit,
) -> int | None:
    # Prefer exact (bucket, speaker), then wildcard exacts, then same-bucket, then wildcard-bucket.
    for key in (
        (prefix, unit.bucket, unit.speaker),
        (prefix, unit.bucket, ""),
        (prefix, "", unit.speaker),
        (prefix, "", ""),
    ):
        hit = _pop_unused_index(by_bs.get(key), used_indices)
        if hit is not None:
            return hit
    hit = _pop_unused_index(by_b.get((prefix, unit.bucket)), used_indices)
    if hit is not None:
        return hit
    return _pop_unused_index(by_h.get(prefix), used_indices)


def apply_delta_patch(
    game_root: Path,
    delta_path: Path,
    output_zip_path: Path,
    *,
    font_path_override: Path | None = None,
    force_fallback_font: bool = False,
    source_lang: str = "en",
) -> tuple[Path, dict[str, Any], int]:
    """Re-apply `patch-delta.json` to a target game dir with source_hash shift fallback."""
    profile = inspect_project(game_root, source_lang=source_lang)
    delta = DeltaPatchFile.model_validate_json(
        _read_bytes_capped(delta_path, inspector.MAX_JSON_FILE_BYTES).decode("utf-8-sig")
    )
    if delta.engine != profile.engine:
        raise OutputBuildError(
            f"Delta patch engine ({delta.engine!r}) does not match target project "
            f"engine ({profile.engine!r})"
        )
    parsed = extract_project(profile, source_lang=source_lang)

    entries = delta.entries
    exact_map: dict[tuple[str, str, str], int] = {}
    file_by_bs: dict[tuple[tuple[str, str], str, str], deque[int]] = defaultdict(deque)
    file_by_b: dict[tuple[tuple[str, str], str], deque[int]] = defaultdict(deque)
    file_by_h: dict[tuple[str, str], deque[int]] = defaultdict(deque)
    global_by_bs: dict[tuple[str, str, str], deque[int]] = defaultdict(deque)
    global_by_b: dict[tuple[str, str], deque[int]] = defaultdict(deque)
    global_by_h: dict[str, deque[int]] = defaultdict(deque)

    for idx, entry in enumerate(entries):
        file_prefix = (entry.file_name, entry.source_hash)
        exact_key = (entry.file_name, entry.unit_id, entry.source_hash)
        if exact_key in exact_map:
            logger.warning(
                "Duplicate exact delta entry for %s/%s; keeping latest",
                entry.file_name,
                entry.unit_id,
            )
        exact_map[exact_key] = idx
        file_by_bs[(file_prefix, entry.bucket, entry.speaker)].append(idx)
        global_by_bs[(entry.source_hash, entry.bucket, entry.speaker)].append(idx)
        if entry.bucket:
            file_by_b[(file_prefix, entry.bucket)].append(idx)
            global_by_b[(entry.source_hash, entry.bucket)].append(idx)
        else:
            file_by_h[file_prefix].append(idx)
            global_by_h[entry.source_hash].append(idx)

    matched_translations: dict[str, str] = {}
    matched_units: set[str] = set()
    used_indices: set[int] = set()
    unit_hashes: dict[str, str] = {
        unit.unit_id: hash_source_text(unit.source_text)
        for unit in parsed.units
        if not unit.protected_logic and not unit.unsupported
    }

    # Pass 1: exact (file_name, unit_id, source_hash) matches.
    for unit in parsed.units:
        if unit.protected_logic or unit.unsupported:
            continue
        src_hash = unit_hashes[unit.unit_id]
        exact_idx = exact_map.get((unit.file_name, unit.unit_id, src_hash))
        if exact_idx is not None and exact_idx not in used_indices:
            used_indices.add(exact_idx)
            matched_translations[unit.unit_id] = entries[exact_idx].translation
            matched_units.add(unit.unit_id)

    # Pass 2: same-file (file_name, source_hash) fallback when event indices shifted.
    for unit in parsed.units:
        if unit.protected_logic or unit.unsupported or unit.unit_id in matched_units:
            continue
        src_hash = unit_hashes[unit.unit_id]
        chosen_idx = _pop_tiered_delta_index(
            file_by_bs,
            file_by_b,
            file_by_h,
            (unit.file_name, src_hash),
            used_indices,
            unit,
        )
        if chosen_idx is not None:
            matched_translations[unit.unit_id] = entries[chosen_idx].translation
            matched_units.add(unit.unit_id)

    # Pass 3: global source_hash fallback across refactored files.
    for unit in parsed.units:
        if unit.protected_logic or unit.unsupported or unit.unit_id in matched_units:
            continue
        src_hash = unit_hashes[unit.unit_id]
        chosen_idx = _pop_tiered_delta_index(
            global_by_bs,
            global_by_b,
            global_by_h,
            src_hash,
            used_indices,
            unit,
        )
        if chosen_idx is not None:
            matched_translations[unit.unit_id] = entries[chosen_idx].translation
            matched_units.add(unit.unit_id)

    val_report = validate_batch(
        parsed,
        matched_translations,
        source_lang=source_lang,
        custom_tags=parsed.profile.plugins.custom_text_macros,
        enable_mz_slug_macros=(parsed.profile.engine != "mv"),
    )
    if val_report.quarantined_units:
        logger.warning(
            "Quarantined %d invalid delta entry(s) before patch packaging",
            len(val_report.quarantined_units),
        )
    valid_translations = val_report.accepted_translations

    plan = apply_layout(
        parsed,
        valid_translations,
        font_path_override=font_path_override,
        force_fallback_font=force_fallback_font,
    )
    zip_path, manifest = build_patch_zip(
        parsed,
        valid_translations,
        output_zip_path,
        layout_plan=plan,
        source_lang=source_lang,
    )
    return zip_path, manifest, len(valid_translations)


def build_coverage_report(
    parsed: ParsedProject,
    translations: Mapping[str, str],
    *,
    qa_report: QAReport | None = None,
    quarantined_items: Sequence[QuarantinedUnit | RefusedSegment | CoverageQuarantinedItem] = (),
    system_report: SystemTranslationReport | None = None,
    layout_report: LayoutReport | None = None,
) -> CoverageReport:
    """Summarize translation coverage, quarantine/refusal details, QA, and untouched logic."""
    eligible_units = [u for u in parsed.units if not u.protected_logic and not u.unsupported]
    units_by_id = {u.unit_id: u for u in eligible_units}

    quarantined_list: list[CoverageQuarantinedItem] = []
    quarantined_ids: set[str] = set()
    for item in quarantined_items:
        if isinstance(item, CoverageQuarantinedItem):
            cov_item = item
        elif isinstance(item, RefusedSegment):
            cov_item = CoverageQuarantinedItem(
                unit_id=item.unit_id,
                file_name=item.file_name,
                location=units_by_id[item.unit_id].location if item.unit_id in units_by_id else "",
                reason=f"{item.reason}: {item.detail}".strip(": "),
            )
        else:
            unit_obj = units_by_id.get(item.unit_id)
            cov_item = CoverageQuarantinedItem(
                unit_id=item.unit_id,
                file_name=item.file_name,
                location=unit_obj.location if unit_obj else "",
                reason="; ".join(f"{iss.code}" for iss in item.issues) or "quarantined",
            )
        quarantined_list.append(cov_item)
        quarantined_ids.add(cov_item.unit_id)

    translated_count = sum(
        1 for u in eligible_units if u.unit_id in translations and u.unit_id not in quarantined_ids
    )
    total = len(eligible_units)
    pct = round((translated_count / total) * 100.0, 2) if total > 0 else 0.0

    qa_high_count, qa_medium_count, qa_low_count = (
        count_qa_severities(qa_report.unit_flags) if qa_report else (0, 0, 0)
    )

    return CoverageReport(
        game_title=parsed.profile.game_title,
        engine=parsed.profile.engine,
        engine_display_name=parsed.profile.engine_display_name,
        total_units=total,
        translated_units=translated_count,
        translated_percent=pct,
        quarantined_count=len(quarantined_list),
        quarantined_items=tuple(quarantined_list),
        qa_flagged_count=qa_report.total_flagged if qa_report else 0,
        qa_high_count=qa_high_count,
        qa_medium_count=qa_medium_count,
        qa_low_count=qa_low_count,
        qa_flag_counts=dict(qa_report.flag_counts) if qa_report else {},
        system_report=system_report,
        layout_report=layout_report,
        mapinfos_untouched=True,
        untouched_logic_counts=dict(parsed.logic_scan.untouched_english_like_counts),
        untouched_logic_total=parsed.logic_scan.untouched_english_like_total,
    )


def _make_str_cell(
    ws: Any,
    value: str,
    *,
    _cell_cls: Any = None,
    _illegal_re: Any = None,
) -> WriteOnlyCell:
    if _cell_cls is None or _illegal_re is None:
        from openpyxl.cell import WriteOnlyCell as _write_only_cell
        from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE as _illegal_chars_re

        _cell_cls = _write_only_cell
        _illegal_re = _illegal_chars_re
    normalized = value.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _illegal_re.sub("", normalized)
    if len(cleaned) > 32_767:
        logger.warning("Truncating Excel cell from %d to 32767 characters", len(cleaned))
        cleaned = cleaned[:32_767]
    cell = _cell_cls(ws, value=cleaned)
    cell.data_type = "s"
    cell.number_format = "@"
    return cell


_MAX_XLSX_ENTRIES = 2000
_MAX_XLSX_UNCOMPRESSED_BYTES = 64 * 1024 * 1024
_MAX_XLSX_RATIO_THRESHOLD_BYTES = 1024 * 1024
_MAX_XLSX_COMPRESSION_RATIO = 100
_XLSX_SCAN_CHUNK_BYTES = 64 * 1024
_XLSX_SCAN_OVERLAP_BYTES = 64
_FORBIDDEN_XML_MARKERS: tuple[bytes, ...] = (b"<!doctype", b"<!entity")


def _validate_xlsx_zip_safety(xlsx_path: Path) -> None:
    """Reject malformed, zip-bomb, or DTD/entity-bearing XLSX archives before parsing."""
    try:
        with zipfile.ZipFile(xlsx_path, "r") as zf:
            infos = zf.infolist()
            if len(infos) > _MAX_XLSX_ENTRIES:
                raise ValueError(
                    f"XLSX archive entry count exceeds {_MAX_XLSX_ENTRIES}: {xlsx_path}"
                )
            total_compress_size = sum(info.compress_size for info in infos if not info.is_dir())
            total_bytes = 0
            for info in infos:
                if info.is_dir():
                    continue
                scan_xml = info.filename.lower().endswith((".xml", ".rels", ".vml"))
                entry_bytes = 0
                tail = b""
                with zf.open(info, "r") as stream:
                    while True:
                        chunk = stream.read(_XLSX_SCAN_CHUNK_BYTES)
                        if not chunk:
                            break
                        entry_bytes += len(chunk)
                        total_bytes += len(chunk)
                        if total_bytes > _MAX_XLSX_UNCOMPRESSED_BYTES:
                            raise ValueError(
                                f"XLSX uncompressed size exceeds "
                                f"{_MAX_XLSX_UNCOMPRESSED_BYTES} bytes: {xlsx_path}"
                            )
                        if entry_bytes > _MAX_XLSX_RATIO_THRESHOLD_BYTES and (
                            info.compress_size == 0
                            or entry_bytes > info.compress_size * _MAX_XLSX_COMPRESSION_RATIO
                        ):
                            raise ValueError(
                                f"XLSX entry compression ratio exceeds "
                                f"{_MAX_XLSX_COMPRESSION_RATIO}x: {info.filename}"
                            )
                        if total_bytes > _MAX_XLSX_RATIO_THRESHOLD_BYTES and (
                            total_compress_size == 0
                            or total_bytes > total_compress_size * _MAX_XLSX_COMPRESSION_RATIO
                        ):
                            raise ValueError(
                                f"XLSX total compression ratio exceeds "
                                f"{_MAX_XLSX_COMPRESSION_RATIO}x: {xlsx_path}"
                            )
                        if scan_xml:
                            combined = tail + chunk
                            # Strip NULs so UTF-16/UTF-32 encoded DTD/ENTITY markers are detected.
                            normalized = combined.replace(b"\x00", b"").lower()
                            if any(marker in normalized for marker in _FORBIDDEN_XML_MARKERS):
                                raise ValueError(
                                    f"Unsafe XML declaration in XLSX entry: {info.filename}"
                                )
                            tail = combined[-_XLSX_SCAN_OVERLAP_BYTES:]
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError, zlib.error, EOFError) as exc:
        raise ValueError(f"Invalid or unsafe XLSX archive: {xlsx_path}") from exc


_XLSX_HEADERS: tuple[str, ...] = (
    "unit_id",
    "file_name",
    "location",
    "bucket",
    "speaker",
    "source_en",
    "translation_id",
    "qa_flags",
    "status",
    "severity",
)
_QUARANTINED_XLSX_HEADERS: tuple[str, ...] = (
    *_XLSX_HEADERS,
    "quarantine_reason",
    "candidate_id",
)
_COLLAPSED_REVIEW_XLSX_HEADERS: tuple[str, ...] = (
    *_XLSX_HEADERS,
    "occurrence_count",
    "unit_ids",
)
_MAX_COLLAPSED_UNIT_IDS_CHARS = 30_000


def _chunk_collapsed_review_entries(
    entries: Sequence[tuple[int, TextUnit, tuple[str, ...], int]],
    *,
    max_chars: int,
) -> list[list[tuple[int, TextUnit, tuple[str, ...], int]]]:
    chunks: list[list[tuple[int, TextUnit, tuple[str, ...], int]]] = []
    cur_chunk: list[tuple[int, TextUnit, tuple[str, ...], int]] = []
    cur_chars = 0
    for entry in entries:
        uid_len = len(entry[1].unit_id)
        added_len = uid_len if not cur_chunk else (1 + uid_len)
        if cur_chunk and (cur_chars + added_len > max_chars):
            chunks.append(cur_chunk)
            cur_chunk = [entry]
            cur_chars = uid_len
        else:
            cur_chunk.append(entry)
            cur_chars += added_len
    if cur_chunk:
        chunks.append(cur_chunk)
    return chunks


def _build_unit_manual_xlsx_key(
    unit_id: str,
    speaker_id: str,
    context_bucket: str,
    source_text: str,
    *,
    source_lang: str = "en",
) -> str:
    return build_unit_manual_xlsx_key(
        unit_id,
        speaker_id,
        context_bucket,
        source_text,
        source_lang=source_lang,
    )


def export_review_xlsx(
    parsed: ParsedProject,
    translations: Mapping[str, str],
    output_path: Path,
    *,
    qa_report: QAReport | None = None,
    quarantined_unit_ids: Sequence[str] | set[str] | frozenset[str] = (),
    quarantined_items: Sequence[CoverageQuarantinedItem | QuarantinedUnit] = (),
    quarantine_reasons: Mapping[str, str] | None = None,
    quarantine_candidates: Mapping[str, str] | None = None,
    collapsed: bool = False,
    repair_summary: Any = None,
) -> Path:
    """Export formula-safe `.xlsx` with exclusive `Review` and `Quarantined` sheets."""
    reason_map: dict[str, str] = {}
    candidate_map: dict[str, str] = {}
    q_set = set(quarantined_unit_ids)
    for q_item in quarantined_items:
        q_set.add(q_item.unit_id)
        if isinstance(q_item, CoverageQuarantinedItem):
            if q_item.reason:
                reason_map[q_item.unit_id] = q_item.reason
        else:
            issue_codes = "; ".join(iss.code for iss in q_item.issues)
            reason_map[q_item.unit_id] = issue_codes or "quarantined"
            if q_item.candidate_text:
                candidate_map[q_item.unit_id] = q_item.candidate_text
    if quarantine_reasons:
        reason_map.update(quarantine_reasons)
    if quarantine_candidates:
        candidate_map.update(quarantine_candidates)

    eligible = [u for u in parsed.units if not u.protected_logic and not u.unsupported]

    review_rows: list[tuple[tuple[int, int], tuple[str, ...]]] = []
    quarantined_rows: list[tuple[int, tuple[str, ...]]] = []
    collapsed_groups: dict[
        tuple[str, str, str, str],
        list[tuple[int, TextUnit, tuple[str, ...], int]],
    ] = {}
    for idx, unit in enumerate(eligible):
        flags = qa_report.unit_flags.get(unit.unit_id, ()) if qa_report else ()
        is_q = unit.unit_id in q_set
        has_flags = bool(flags)
        if is_q:
            q_row = (
                unit.unit_id,
                unit.file_name,
                unit.location,
                unit.bucket,
                unit.speaker,
                unit.source_text,
                translations.get(unit.unit_id, ""),
                ",".join(flags),
                "quarantined",
                classify_qa_flags_severity(flags) if flags else "",
                reason_map.get(unit.unit_id, "quarantined"),
                candidate_map.get(unit.unit_id, ""),
            )
            quarantined_rows.append((idx, q_row))
            continue

        if has_flags:
            priority = 1
            status = "flagged"
        elif unit.unit_id in translations:
            priority = 2
            status = "translated"
        else:
            priority = 3
            status = "pending"

        dst_val = translations.get(unit.unit_id, "")
        if collapsed:
            g_key = (unit.bucket, unit.speaker, unit.source_text, dst_val)
            collapsed_groups.setdefault(g_key, []).append((idx, unit, flags, priority))
        else:
            row_vals = (
                unit.unit_id,
                unit.file_name,
                unit.location,
                unit.bucket,
                unit.speaker,
                unit.source_text,
                dst_val,
                ",".join(flags),
                status,
                classify_qa_flags_severity(flags) if flags else "",
            )
            review_rows.append(((priority, idx), row_vals))

    if collapsed:
        status_by_prio = {1: "flagged", 2: "translated", 3: "pending"}
        for g_key, g_entries in collapsed_groups.items():
            bucket_val, speaker_val, source_val, dst_val = g_key
            for chunk in _chunk_collapsed_review_entries(
                g_entries, max_chars=_MAX_COLLAPSED_UNIT_IDS_CHARS
            ):
                first_idx, rep_unit, _, _ = chunk[0]
                chunk_uids = [u.unit_id for _, u, _, _ in chunk]
                chunk_flags = sorted({flag for _, _, flgs, _ in chunk for flag in flgs})
                chunk_prio = min(prio for _, _, _, prio in chunk)
                row_vals = (
                    rep_unit.unit_id,
                    rep_unit.file_name,
                    rep_unit.location,
                    bucket_val,
                    speaker_val,
                    source_val,
                    dst_val,
                    ",".join(chunk_flags),
                    status_by_prio[chunk_prio],
                    classify_qa_flags_severity(chunk_flags) if chunk_flags else "",
                    str(len(chunk_uids)),
                    ";".join(chunk_uids),
                )
                review_rows.append(((chunk_prio, first_idx), row_vals))

    review_rows.sort(key=lambda pair: pair[0])
    quarantined_rows.sort(key=lambda pair: pair[0])

    import openpyxl
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE

    review_headers = _COLLAPSED_REVIEW_XLSX_HEADERS if collapsed else _XLSX_HEADERS
    wb = openpyxl.Workbook(write_only=True)
    try:
        ws_review = wb.create_sheet(title="Review")
        ws_review.append(
            [
                _make_str_cell(
                    ws_review,
                    header,
                    _cell_cls=WriteOnlyCell,
                    _illegal_re=ILLEGAL_CHARACTERS_RE,
                )
                for header in review_headers
            ]
        )
        for _, vals in review_rows:
            ws_review.append(
                [
                    _make_str_cell(
                        ws_review,
                        val,
                        _cell_cls=WriteOnlyCell,
                        _illegal_re=ILLEGAL_CHARACTERS_RE,
                    )
                    for val in vals
                ]
            )

        ws_quar = wb.create_sheet(title="Quarantined")
        ws_quar.append(
            [
                _make_str_cell(
                    ws_quar,
                    header,
                    _cell_cls=WriteOnlyCell,
                    _illegal_re=ILLEGAL_CHARACTERS_RE,
                )
                for header in _QUARANTINED_XLSX_HEADERS
            ]
        )
        for _, vals in quarantined_rows:
            ws_quar.append(
                [
                    _make_str_cell(
                        ws_quar,
                        val,
                        _cell_cls=WriteOnlyCell,
                        _illegal_re=ILLEGAL_CHARACTERS_RE,
                    )
                    for val in vals
                ]
            )

        if repair_summary is not None:
            from openpyxl.packaging.custom import IntProperty, StringProperty

            def _rs_val(key: str, default: Any) -> Any:
                if isinstance(repair_summary, Mapping):
                    return repair_summary.get(key, default)
                return getattr(repair_summary, key, default)

            aborted = str(_rs_val("aborted_reason", "") or "").strip() or "none"
            wb.custom_doc_props.append(
                IntProperty(
                    name="lokarpg_repair_attempted",
                    value=int(_rs_val("attempted", 0) or 0),
                )
            )
            wb.custom_doc_props.append(
                IntProperty(
                    name="lokarpg_repair_accepted",
                    value=int(_rs_val("accepted", 0) or 0),
                )
            )
            wb.custom_doc_props.append(
                IntProperty(
                    name="lokarpg_repair_rejected",
                    value=int(_rs_val("rejected", 0) or 0),
                )
            )
            wb.custom_doc_props.append(
                IntProperty(
                    name="lokarpg_repair_failed",
                    value=int(_rs_val("failed", 0) or 0),
                )
            )
            wb.custom_doc_props.append(
                IntProperty(
                    name="lokarpg_repair_skipped",
                    value=int(_rs_val("skipped", 0) or 0),
                )
            )
            wb.custom_doc_props.append(
                StringProperty(
                    name="lokarpg_repair_aborted_reason",
                    value=aborted,
                )
            )

        out = output_path.resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".lokarpg-", suffix=".tmp", dir=out.parent)
        tmp_path = Path(tmp_name)
        fd_owned = False
        try:
            with os.fdopen(fd, "wb") as handle:
                fd_owned = True
                wb.save(handle)
                handle.flush()
                os.fsync(handle.fileno())
            _replace_with_retry(tmp_path, out)
        finally:
            if not fd_owned:
                with suppress(OSError):
                    os.close(fd)
            with suppress(OSError):
                tmp_path.unlink(missing_ok=True)
        return out
    finally:
        _close_write_only_workbook(wb)


def _close_write_only_workbook(wb: Any) -> None:
    """Close initialized write-only worksheets before workbook close without spawning temp files."""
    for ws in getattr(wb, "worksheets", ()):
        writer = getattr(ws, "_writer", None)
        if writer is None:
            continue
        if getattr(ws, "_WriteOnlyWorksheet__saved", False):
            continue
        try:
            ws.close()
        except Exception:  # noqa: BLE001
            with suppress(Exception):
                writer.close()
    with suppress(Exception):
        wb.close()


def _should_skip_existing_import(
    dst_str: str,
    *,
    src_hash: str,
    bucket_str: str,
    manual_key: str,
    job_key: str | None,
    existing_entries: Mapping[str, CacheEntry],
    human_tm: Mapping[tuple[str, str], CacheEntry],
    non_human_texts: Mapping[tuple[str, str], set[str]],
    unit_manual_key: str | None = None,
    accepted_repair_text: str | None = None,
    is_shared_collision: bool = False,
    is_quarantined: bool = False,
) -> bool:
    if unit_manual_key is not None:
        existing_unit_manual = existing_entries.get(unit_manual_key)
        if existing_unit_manual is not None:
            return existing_unit_manual.translated_text == dst_str
    if is_shared_collision:
        return False
    existing_manual = existing_entries.get(manual_key)
    if existing_manual is not None:
        return existing_manual.translated_text == dst_str
    tm_hit = human_tm.get((src_hash, bucket_str))
    if (
        tm_hit is not None
        and tm_hit.translated_text == dst_str
        and tm_hit.model_id not in ("editor", "xlsx_unit")
        and (unit_manual_key is None or existing_entries.get(unit_manual_key) is not None)
    ):
        return True
    # Do not let non-human matches suppress rescuing quarantined or keyless units.
    if is_quarantined:
        return False
    if accepted_repair_text is not None:
        return dst_str == accepted_repair_text
    existing_job = existing_entries.get(job_key) if job_key else None
    if existing_job is not None and existing_job.translated_text == dst_str:
        return True
    if not job_key:
        return False
    return dst_str in non_human_texts.get((src_hash, bucket_str), set())


def import_review_xlsx(
    xlsx_path: Path,
    cache: TranslationCache,
    *,
    parsed: ParsedProject | None = None,
    job_id: str | None = None,
    allow_overwrite_human: bool = True,
    source_lang: str = "en",
) -> int:
    """Import human translations from `.xlsx` (`Review` + `Quarantined` or v0.3.1 1-sheet)."""
    _validate_xlsx_zip_safety(xlsx_path)
    import openpyxl

    wb = openpyxl.load_workbook(xlsx_path, read_only=True, data_only=False)
    wb_values = None
    unit_by_uid: dict[str, TextUnit] = (
        {u.unit_id: u for u in parsed.units} if parsed is not None else {}
    )
    missing_uids: list[str] = []
    try:
        if "Review" in wb.sheetnames or "Quarantined" in wb.sheetnames:
            sheets = [wb[name] for name in ("Review", "Quarantined") if name in wb.sheetnames]
        elif wb.active is not None:
            sheets = [wb.active]
        else:
            return 0

        prog_map = {}
        effective_job_id: str | None = job_id
        if job_id is not None:
            prog_map = cache.get_unit_progress_map(job_id)
        elif parsed is not None:
            latest_job = cache.get_latest_job_for_project(
                parsed.profile.project_root,
                prefer_completed=True,
            )
            if latest_job is not None:
                effective_job_id = latest_job.job_id
                prog_map = cache.get_unit_progress_map(latest_job.job_id)

        required = ("unit_id", "bucket", "speaker", "source_en", "translation_id")
        seen_by_uid: dict[str, tuple[str, tuple[str, str, str, str, str]]] = {}
        conflicted_uids: set[str] = set()
        for ws in sheets:
            rows_iter = ws.iter_rows(values_only=False)
            header_cells = next(rows_iter, None)
            if header_cells is None:
                continue
            header_row = tuple(cell.value for cell in header_cells)
            col_map = {
                str(name).strip(): idx for idx, name in enumerate(header_row) if name is not None
            }
            if any(req not in col_map for req in required):
                raise ValueError(f"Missing required XLSX columns in {xlsx_path} ({ws.title})")
            has_unit_ids_col = "unit_ids" in col_map
            ws_values_rows: list[tuple[Any, ...]] | None = None

            for row_idx, cell_row in enumerate(rows_iter, start=1):
                uid_cell = (
                    cell_row[col_map["unit_id"]] if col_map["unit_id"] < len(cell_row) else None
                )
                bucket_cell = (
                    cell_row[col_map["bucket"]] if col_map["bucket"] < len(cell_row) else None
                )
                speaker_cell = (
                    cell_row[col_map["speaker"]] if col_map["speaker"] < len(cell_row) else None
                )
                src_cell = (
                    cell_row[col_map["source_en"]] if col_map["source_en"] < len(cell_row) else None
                )
                dst_cell = (
                    cell_row[col_map["translation_id"]]
                    if col_map["translation_id"] < len(cell_row)
                    else None
                )
                raw_unit_ids_cell = (
                    cell_row[col_map["unit_ids"]]
                    if has_unit_ids_col and col_map["unit_ids"] < len(cell_row)
                    else None
                )
                uid = uid_cell.value if uid_cell is not None else None
                bucket = bucket_cell.value if bucket_cell is not None else None
                speaker = speaker_cell.value if speaker_cell is not None else None
                src_en = src_cell.value if src_cell is not None else None
                dst_id = dst_cell.value if dst_cell is not None else None
                raw_unit_ids = raw_unit_ids_cell.value if raw_unit_ids_cell is not None else None

                if (
                    uid is None
                    or str(uid) == ""
                    or src_en is None
                    or str(src_en) == ""
                    or dst_cell is None
                ):
                    continue
                if getattr(dst_cell, "data_type", None) == "e":
                    logger.warning(
                        "Skipping error cell for unit_id %s in %s",
                        uid,
                        ws.title,
                    )
                    continue
                if getattr(dst_cell, "data_type", None) == "f":
                    if wb_values is None:
                        wb_values = openpyxl.load_workbook(
                            xlsx_path, read_only=True, data_only=True
                        )
                    if ws_values_rows is None and ws.title in wb_values.sheetnames:
                        ws_values_rows = list(wb_values[ws.title].iter_rows(values_only=False))
                    cached_cell = None
                    if (
                        ws_values_rows is not None
                        and row_idx < len(ws_values_rows)
                        and col_map["translation_id"] < len(ws_values_rows[row_idx])
                    ):
                        cached_cell = ws_values_rows[row_idx][col_map["translation_id"]]
                    if cached_cell is not None and getattr(cached_cell, "data_type", None) == "e":
                        logger.warning(
                            "Skipping formula error cell for unit_id %s in %s",
                            uid,
                            ws.title,
                        )
                        continue
                    cached_val = cached_cell.value if cached_cell is not None else None
                    if cached_val is None or not str(cached_val).strip():
                        logger.warning(
                            "Skipping formula cell without cached value for unit_id %s in %s",
                            uid,
                            ws.title,
                        )
                        continue
                    dst_id = cached_val
                if dst_id is None:
                    continue
                dst_str = str(dst_id).replace("\r\n", "\n").replace("\r", "\n")
                if not dst_str.strip():
                    continue

                uid_str = str(uid)
                bucket_str = "DIALOGUE" if bucket is None or str(bucket) == "" else str(bucket)
                speaker_str = "NARRATOR" if speaker is None or str(speaker) == "" else str(speaker)
                src_str = str(src_en).replace("\r\n", "\n").replace("\r", "\n")

                parsed_unit_ids = (
                    list(
                        dict.fromkeys(u.strip() for u in str(raw_unit_ids).split(";") if u.strip())
                    )
                    if has_unit_ids_col and raw_unit_ids is not None
                    else []
                )
                target_uids = parsed_unit_ids or [uid_str]

                for target_uid in target_uids:
                    prev = seen_by_uid.get(target_uid)
                    if prev is not None:
                        prev_sheet, prev_tuple = prev
                        if prev_tuple[4] != dst_str:
                            logger.warning(
                                "Conflicting translations for unit_id %s across sheets "
                                "(%s vs %s); skipping conflicted unit",
                                target_uid,
                                prev_sheet,
                                ws.title,
                            )
                            conflicted_uids.add(target_uid)
                        continue
                    seen_by_uid[target_uid] = (
                        ws.title,
                        (target_uid, bucket_str, speaker_str, src_str, dst_str),
                    )

        candidates: list[tuple[str, str, str, str, str, str, str, str | None]] = []
        lookup_keys: list[str] = []
        sig_distinct_dsts: dict[tuple[str, str, str], set[str]] = defaultdict(set)
        enable_mz_slug = parsed.profile.engine != "mv" if parsed is not None else True
        custom_tags = parsed.profile.plugins.custom_text_macros if parsed is not None else ()
        for uid_str, (_sheet_title, row_tuple) in seen_by_uid.items():
            if uid_str in conflicted_uids:
                continue
            uid_str, bucket_str, speaker_str, src_str, dst_str = row_tuple
            if parsed is not None:
                unit = unit_by_uid.get(uid_str)
                if unit is None:
                    missing_uids.append(uid_str)
                    continue
                canonical_src = unit.source_text
                canonical_speaker = unit.speaker
                canonical_bucket = unit.bucket
            else:
                canonical_src = src_str
                canonical_speaker = speaker_str
                canonical_bucket = bucket_str
            validation = validate_translation(
                canonical_src,
                dst_str,
                bucket=_coerce_bucket(canonical_bucket),
                source_lang=source_lang,
                custom_tags=custom_tags,
                enable_mz_slug_macros=enable_mz_slug,
            )
            if not validation.valid:
                logger.warning(
                    "Skipping invalid XLSX row for %s: %s",
                    uid_str,
                    "; ".join(iss.code for iss in validation.issues),
                )
                continue

            unit_manual_key = _build_unit_manual_xlsx_key(
                uid_str,
                canonical_speaker,
                canonical_bucket,
                canonical_src,
                source_lang=source_lang,
            )
            manual_key = build_cache_key(
                mode="human",
                provider="manual",
                model_id="xlsx",
                prompt_ver="v1",
                glossary_hash="none",
                pronoun_matrix_hash="none",
                style_guide_hash="none",
                speaker_id=canonical_speaker,
                context_bucket=canonical_bucket,
                normalized_source=canonical_src,
                source_lang=source_lang,
            )
            job_key = (
                prog_map[uid_str].cache_key
                if uid_str in prog_map and prog_map[uid_str].cache_key
                else None
            )
            lookup_keys.append(unit_manual_key)
            lookup_keys.append(manual_key)
            if job_key is not None and job_key not in (unit_manual_key, manual_key):
                lookup_keys.append(job_key)
            sig_distinct_dsts[(canonical_speaker, canonical_bucket, canonical_src)].add(dst_str)
            candidates.append(
                (
                    uid_str,
                    canonical_bucket,
                    canonical_speaker,
                    canonical_src,
                    dst_str,
                    unit_manual_key,
                    manual_key,
                    job_key,
                )
            )
        if missing_uids:
            sample = ", ".join(missing_uids[:10])
            suffix = " ..." if len(missing_uids) > 10 else ""
            logger.warning(
                "Skipping %d XLSX unit_id(s) not found in project: %s%s",
                len(missing_uids),
                sample,
                suffix,
            )
    finally:
        try:
            if wb_values is not None:
                wb_values.close()
        finally:
            wb.close()

    if not candidates:
        return 0

    existing_entries = cache.get_translations_batch(lookup_keys)
    tm_keys = [
        (hash_source_text(src_str), bucket_str)
        for _uid_str, bucket_str, _, src_str, *_ in candidates
    ]
    human_tm = cache.lookup_human_tm_batch(tm_keys, source_lang=source_lang)
    non_human_texts = cache.lookup_non_human_texts_batch(tm_keys, source_lang=source_lang)
    accepted_repairs = (
        cache.get_unit_repairs_batch(
            effective_job_id,
            source_lang,
            [(uid_str, hash_source_text(src_str)) for uid_str, _, _, src_str, *_ in candidates],
        )
        if effective_job_id is not None
        else {}
    )

    to_upsert: list[CacheEntry] = []
    imported_units = 0
    for (
        uid_str,
        bucket_str,
        speaker_str,
        src_str,
        dst_str,
        unit_manual_key,
        manual_key,
        job_key,
    ) in candidates:
        prog_record = prog_map.get(uid_str)
        is_quarantined = prog_record is not None and prog_record.status == "quarantined"
        src_hash = hash_source_text(src_str)
        repair_rec = accepted_repairs.get((uid_str, src_hash))
        accepted_repair_text = (
            repair_rec.repaired_text
            if repair_rec is not None
            and repair_rec.status == "accepted"
            and repair_rec.repaired_text is not None
            else None
        )
        is_shared_collision = len(sig_distinct_dsts[(speaker_str, bucket_str, src_str)]) > 1
        if _should_skip_existing_import(
            dst_str,
            src_hash=src_hash,
            bucket_str=bucket_str,
            unit_manual_key=unit_manual_key,
            accepted_repair_text=accepted_repair_text,
            manual_key=manual_key,
            job_key=job_key,
            is_shared_collision=is_shared_collision,
            is_quarantined=is_quarantined,
            existing_entries=existing_entries,
            human_tm=human_tm,
            non_human_texts=non_human_texts,
        ):
            continue

        existing_unit_manual = existing_entries.get(unit_manual_key)
        existing_job = existing_entries.get(job_key) if job_key is not None else None
        if not allow_overwrite_human and (
            (existing_unit_manual is not None and existing_unit_manual.origin == "human_edit")
            or (existing_job is not None and existing_job.origin == "human_edit")
        ):
            continue

        keys_to_write = [unit_manual_key]
        if not is_shared_collision and manual_key not in keys_to_write:
            keys_to_write.append(manual_key)
        if not allow_overwrite_human:
            keys_to_write = [
                k
                for k in keys_to_write
                if (prev := existing_entries.get(k)) is None or prev.origin != "human_edit"
            ]
            if not keys_to_write:
                continue

        for key in keys_to_write:
            to_upsert.append(
                CacheEntry(
                    cache_key=key,
                    source_hash=src_hash,
                    context_bucket=bucket_str,
                    speaker_id=speaker_str,
                    mode="human",
                    provider="manual",
                    model_id="xlsx_unit" if key == unit_manual_key else "xlsx",
                    source_text=src_str,
                    translated_text=dst_str,
                    origin="human_edit",
                    source_lang=source_lang,
                )
            )
        imported_units += 1

    if to_upsert:
        cache.upsert_translations(to_upsert, allow_overwrite_human=allow_overwrite_human)
    return imported_units


def export_mtool_json(
    parsed: ParsedProject,
    translations: Mapping[str, str],
    output_path: Path,
) -> Path:
    """Export flat MTool `ManualTransFile.json` (`source_text -> translated_text`)."""
    flat: dict[str, str] = {}
    for unit in parsed.units:
        if unit.protected_logic or unit.unsupported or unit.unit_id not in translations:
            continue
        flat[unit.source_text] = translations[unit.unit_id]

    return _atomic_write_text(
        output_path,
        json.dumps(flat, ensure_ascii=False, indent=2),
    )


def import_mtool_json(
    mtool_path: Path,
    parsed: ParsedProject,
    cache: TranslationCache | None = None,
    *,
    allow_overwrite_human: bool = True,
    source_lang: str = "en",
) -> dict[str, str]:
    """Import MTool flat key-value JSON back into `unit_id -> translation` mapping."""

    def _mtool_pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        obj: dict[str, Any] = {}
        for k, v in pairs:
            if k in obj:
                logger.warning("Duplicate key in MTool JSON %s: %r", mtool_path.name, k)
            obj[k] = v
        return obj

    raw = json.loads(
        _read_bytes_capped(mtool_path, inspector.MAX_JSON_FILE_BYTES).decode("utf-8-sig"),
        object_pairs_hook=_mtool_pairs_hook,
    )
    if not isinstance(raw, dict):
        raise TypeError(f"Expected JSON object in MTool file: {mtool_path}")

    raw_normalized: dict[str, Any] | None = None
    mapped: dict[str, str] = {}
    candidates: list[tuple[TextUnit, str, str, str | None, str, bool]] = []
    prog_map = {}
    lookup_keys: list[str] = []
    if cache is not None:
        latest_job = cache.get_latest_job_for_project(
            parsed.profile.project_root,
            prefer_completed=True,
        )
        if latest_job is not None:
            prog_map = cache.get_unit_progress_map(latest_job.job_id)

    for unit in parsed.units:
        if unit.protected_logic or unit.unsupported:
            continue
        val = raw.get(unit.source_text)
        if val is None:
            if raw_normalized is None:
                raw_normalized = {}
                for k, v in raw.items():
                    nk = k.replace("\r\n", "\n").replace("\r", "\n")
                    if nk in raw_normalized:
                        logger.warning("Duplicate key in MTool JSON %s: %r", mtool_path.name, k)
                    raw_normalized[nk] = v
            val = raw_normalized.get(unit.source_text)
        if not isinstance(val, str) or not val.strip():
            continue
        val = val.replace("\r\n", "\n").replace("\r", "\n")
        validation = validate_translation(
            unit.source_text,
            val,
            bucket=unit.bucket,
            source_lang=source_lang,
            custom_tags=parsed.profile.plugins.custom_text_macros,
            enable_mz_slug_macros=(parsed.profile.engine != "mv"),
        )
        if not validation.valid:
            logger.warning(
                "Skipping invalid MTool entry for %s: %s",
                unit.unit_id,
                "; ".join(iss.code for iss in validation.issues),
            )
            continue
        mapped[unit.unit_id] = val
        if cache is not None:
            mtool_key = build_cache_key(
                mode="human",
                provider="manual",
                model_id="mtool",
                prompt_ver="v1",
                glossary_hash="none",
                pronoun_matrix_hash="none",
                style_guide_hash="none",
                speaker_id=unit.speaker,
                context_bucket=unit.bucket,
                normalized_source=unit.source_text,
                source_lang=source_lang,
            )
            prog = prog_map.get(unit.unit_id)
            is_quarantined = prog is not None and prog.status == "quarantined"
            unit_manual_key = _build_unit_manual_xlsx_key(
                unit.unit_id,
                unit.speaker,
                unit.bucket,
                unit.source_text,
                source_lang=source_lang,
            )
            job_key = prog.cache_key if prog is not None and prog.cache_key else None
            lookup_keys.append(unit_manual_key)
            lookup_keys.append(mtool_key)
            if job_key is not None and job_key != mtool_key:
                lookup_keys.append(job_key)
            candidates.append((unit, val, mtool_key, job_key, unit_manual_key, is_quarantined))

    if cache is not None and candidates:
        existing_entries = cache.get_translations_batch(lookup_keys)
        tm_keys = [(hash_source_text(u.source_text), u.bucket) for u, *_ in candidates]
        human_tm = cache.lookup_human_tm_batch(tm_keys, source_lang=source_lang)
        non_human_texts = cache.lookup_non_human_texts_batch(tm_keys, source_lang=source_lang)
        sig_distinct_dsts: dict[tuple[str, str, str], set[str]] = defaultdict(set)
        for unit, val, _mtool_key, _job_key, unit_manual_key, _is_q in candidates:
            sig = (unit.speaker, unit.bucket, unit.source_text)
            sig_distinct_dsts[sig].add(val)
            existing_unit_manual = existing_entries.get(unit_manual_key)
            if (
                not allow_overwrite_human
                and existing_unit_manual is not None
                and existing_unit_manual.origin == "human_edit"
            ):
                sig_distinct_dsts[sig].add(existing_unit_manual.translated_text)
        entries: list[CacheEntry] = []
        for unit, val, mtool_key, job_key, unit_manual_key, is_quarantined in candidates:
            existing_unit_manual = existing_entries.get(unit_manual_key)
            existing_job = existing_entries.get(job_key) if job_key is not None else None
            if not allow_overwrite_human and (
                (existing_unit_manual is not None and existing_unit_manual.origin == "human_edit")
                or (existing_job is not None and existing_job.origin == "human_edit")
            ):
                continue
            src_hash = hash_source_text(unit.source_text)
            is_shared_collision = (
                len(sig_distinct_dsts[(unit.speaker, unit.bucket, unit.source_text)]) > 1
            )
            if _should_skip_existing_import(
                val,
                src_hash=src_hash,
                bucket_str=unit.bucket,
                unit_manual_key=unit_manual_key,
                manual_key=mtool_key,
                job_key=job_key,
                is_shared_collision=is_shared_collision,
                is_quarantined=is_quarantined,
                existing_entries=existing_entries,
                human_tm=human_tm,
                non_human_texts=non_human_texts,
            ):
                continue
            keys_to_write = [unit_manual_key]
            if not is_shared_collision and mtool_key not in keys_to_write:
                keys_to_write.append(mtool_key)
            if not allow_overwrite_human:
                keys_to_write = [
                    k
                    for k in keys_to_write
                    if (prev := existing_entries.get(k)) is None or prev.origin != "human_edit"
                ]
                if not keys_to_write:
                    continue
            for key in keys_to_write:
                entries.append(
                    CacheEntry(
                        cache_key=key,
                        source_hash=src_hash,
                        context_bucket=unit.bucket,
                        speaker_id=unit.speaker,
                        mode="human",
                        provider="manual",
                        model_id="xlsx_unit" if key == unit_manual_key else "mtool",
                        source_text=unit.source_text,
                        translated_text=val,
                        origin="human_edit",
                        source_lang=source_lang,
                    )
                )
        if entries:
            cache.upsert_translations(entries, allow_overwrite_human=allow_overwrite_human)
    return mapped


def export_gettext_po(
    parsed: ParsedProject,
    translations: Mapping[str, str],
    output_path: Path,
    *,
    source_lang: str = "en",
    qa_flags_by_unit: Mapping[str, Sequence[str]] | None = None,
) -> Path:
    """Export eligible units and translations to UTF-8 Gettext `.po` format."""
    import polib

    po = polib.POFile(wrapwidth=0)
    po.metadata = {
        "Project-Id-Version": parsed.profile.game_title or "LokaRPG",
        "Language": "id",
        "MIME-Version": "1.0",
        "Content-Type": "text/plain; charset=UTF-8",
        "Content-Transfer-Encoding": "8bit",
        "X-Source-Language": source_lang,
    }
    for unit in parsed.units:
        if unit.protected_logic or unit.unsupported:
            continue
        comment_lines = [
            f"speaker: {unit.speaker}",
            f"location: {unit.location}",
            f"bucket: {unit.bucket}",
        ]
        if qa_flags_by_unit:
            flags = qa_flags_by_unit.get(unit.unit_id)
            if flags:
                comment_lines.append(f"qa: {', '.join(flags)}")
        po.append(
            polib.POEntry(
                msgctxt=unit.unit_id,
                msgid=unit.source_text,
                msgstr=translations.get(unit.unit_id, ""),
                comment="\n".join(comment_lines),
            )
        )
    return _atomic_write_text(output_path, str(po))


def import_gettext_po(
    parsed: ParsedProject,
    po_path: Path,
    cache: TranslationCache,
    *,
    source_lang: str = "en",
    allow_overwrite_human: bool = False,
) -> dict[str, str]:
    """Import edited Gettext `.po` entries back into `TranslationCache` as `human_edit`."""
    import polib

    _read_bytes_capped(po_path, inspector.MAX_JSON_FILE_BYTES)
    po = polib.pofile(str(po_path), encoding="utf-8-sig")

    units_by_id = {
        u.unit_id: u for u in parsed.units if not u.protected_logic and not u.unsupported
    }
    prog_map = {}
    latest_job = cache.get_latest_job_for_project(
        parsed.profile.project_root,
        prefer_completed=True,
    )
    if latest_job is not None:
        prog_map = cache.get_unit_progress_map(latest_job.job_id)

    candidates: list[tuple[TextUnit, str, str, str | None, str, bool]] = []
    lookup_keys: list[str] = []
    blocked_sigs: set[tuple[str, str, str]] = set()
    seen_uids: set[str] = set()
    for entry in po:
        if entry.obsolete:
            continue
        uid = (entry.msgctxt or "").strip()
        if not uid or uid not in units_by_id:
            continue
        if uid in seen_uids:
            logger.warning("Skipping duplicate PO msgctxt entry for %s", uid)
            continue
        unit = units_by_id[uid]
        sig = (unit.speaker, unit.bucket, unit.source_text)
        if "fuzzy" in entry.flags:
            blocked_sigs.add(sig)
            continue
        raw_src = (entry.msgid or "").replace("\r\n", "\n").replace("\r", "\n")
        norm_unit_src = unit.source_text.replace("\r\n", "\n").replace("\r", "\n")
        if raw_src != norm_unit_src:
            logger.warning("Skipping PO entry with mismatched msgid for %s", uid)
            continue
        val = (entry.msgstr or "").replace("\r\n", "\n").replace("\r", "\n")
        if not val.strip():
            blocked_sigs.add(sig)
            continue
        validation = validate_translation(
            unit.source_text,
            val,
            bucket=unit.bucket,
            source_lang=source_lang,
            custom_tags=parsed.profile.plugins.custom_text_macros,
            enable_mz_slug_macros=(parsed.profile.engine != "mv"),
        )
        if not validation.valid:
            logger.warning(
                "Skipping invalid PO entry for %s: %s",
                unit.unit_id,
                "; ".join(iss.code for iss in validation.issues),
            )
            continue
        seen_uids.add(uid)
        po_key = build_cache_key(
            mode="human",
            provider="manual",
            model_id="po",
            prompt_ver="v1",
            glossary_hash="none",
            pronoun_matrix_hash="none",
            style_guide_hash="none",
            speaker_id=unit.speaker,
            context_bucket=unit.bucket,
            normalized_source=unit.source_text,
            source_lang=source_lang,
        )
        prog = prog_map.get(unit.unit_id)
        is_quarantined = prog is not None and prog.status == "quarantined"
        unit_manual_key = build_unit_manual_xlsx_key(
            unit.unit_id,
            unit.speaker,
            unit.bucket,
            unit.source_text,
            source_lang=source_lang,
        )
        job_key = prog.cache_key if prog is not None and prog.cache_key else None
        lookup_keys.append(unit_manual_key)
        lookup_keys.append(po_key)
        if job_key is not None and job_key != po_key:
            lookup_keys.append(job_key)
        candidates.append((unit, val, po_key, job_key, unit_manual_key, is_quarantined))

    imported: dict[str, str] = {}
    if not candidates:
        return imported

    existing_entries = cache.get_translations_batch(lookup_keys)
    tm_keys = [(hash_source_text(u.source_text), u.bucket) for u, *_ in candidates]
    human_tm = cache.lookup_human_tm_batch(tm_keys, source_lang=source_lang)
    non_human_texts = cache.lookup_non_human_texts_batch(tm_keys, source_lang=source_lang)
    sig_distinct_dsts: dict[tuple[str, str, str], set[str]] = defaultdict(set)
    for unit, val, _po_key, _job_key, unit_manual_key, _is_q in candidates:
        sig = (unit.speaker, unit.bucket, unit.source_text)
        sig_distinct_dsts[sig].add(val)
        existing_unit_manual = existing_entries.get(unit_manual_key)
        if (
            not allow_overwrite_human
            and existing_unit_manual is not None
            and existing_unit_manual.origin == "human_edit"
        ):
            sig_distinct_dsts[sig].add(existing_unit_manual.translated_text)

    to_write: list[CacheEntry] = []
    for unit, val, po_key, job_key, unit_manual_key, is_quarantined in candidates:
        existing_unit_manual = existing_entries.get(unit_manual_key)
        existing_job = existing_entries.get(job_key) if job_key is not None else None
        if not allow_overwrite_human and (
            (existing_unit_manual is not None and existing_unit_manual.origin == "human_edit")
            or (existing_job is not None and existing_job.origin == "human_edit")
        ):
            continue
        src_hash = hash_source_text(unit.source_text)
        sig = (unit.speaker, unit.bucket, unit.source_text)
        is_shared_collision = sig in blocked_sigs or len(sig_distinct_dsts[sig]) > 1
        if _should_skip_existing_import(
            val,
            src_hash=src_hash,
            bucket_str=unit.bucket,
            unit_manual_key=unit_manual_key,
            manual_key=po_key,
            job_key=job_key,
            is_shared_collision=is_shared_collision,
            is_quarantined=is_quarantined,
            existing_entries=existing_entries,
            human_tm=human_tm,
            non_human_texts=non_human_texts,
        ):
            continue
        keys_to_write = [unit_manual_key]
        if not is_shared_collision and po_key not in keys_to_write:
            keys_to_write.append(po_key)
        if not allow_overwrite_human:
            keys_to_write = [
                k
                for k in keys_to_write
                if (prev := existing_entries.get(k)) is None or prev.origin != "human_edit"
            ]
            if not keys_to_write:
                continue
        for key in keys_to_write:
            to_write.append(
                CacheEntry(
                    cache_key=key,
                    source_hash=src_hash,
                    context_bucket=unit.bucket,
                    speaker_id=unit.speaker,
                    mode="human",
                    provider="manual",
                    model_id="xlsx_unit" if key == unit_manual_key else "po",
                    source_text=unit.source_text,
                    translated_text=val,
                    origin="human_edit",
                    source_lang=source_lang,
                )
            )
        imported[unit.unit_id] = val

    if to_write:
        cache.upsert_translations(to_write, allow_overwrite_human=allow_overwrite_human)
    return imported


def resolve_cached_translations(
    parsed: ParsedProject,
    cache: TranslationCache,
    *,
    job_id: str | None = None,
    source_lang: str = "en",
    out_winner_tiers: dict[str, str] | None = None,
) -> tuple[dict[str, str], list[CoverageQuarantinedItem]]:
    """Resolve effective cached translations and quarantined items via 6-tier precedence."""
    if job_id is not None:
        resolved_job_id: str | None = job_id
    else:
        latest_job = cache.get_latest_job_for_project(
            parsed.profile.project_root,
            prefer_completed=True,
        )
        resolved_job_id = latest_job.job_id if latest_job else None

    eligible_units = [u for u in parsed.units if not u.protected_logic and not u.unsupported]
    manual_keys: dict[str, tuple[str, str, str]] = {}
    unit_source_hashes: dict[str, str] = {}
    tm_keys: list[tuple[str, str]] = []
    for unit in eligible_units:
        shash = hash_source_text(unit.source_text)
        unit_source_hashes[unit.unit_id] = shash
        manual_keys[unit.unit_id] = build_unit_manual_keys(unit, source_lang=source_lang)
        tm_keys.append((shash, unit.bucket))

    snapshot = cache.load_resolution_snapshot(
        resolved_job_id,
        [key for triple in manual_keys.values() for key in triple],
        tm_keys=tm_keys,
        repair_keys=list(unit_source_hashes.items()),
        source_lang=source_lang,
    )

    translations: dict[str, str] = {}
    quarantined_items: list[CoverageQuarantinedItem] = []

    for unit in eligible_units:
        shash = unit_source_hashes[unit.unit_id]
        k_unit_xlsx, k_xlsx, k_mtool = manual_keys[unit.unit_id]
        prog = snapshot.progress_map.get(unit.unit_id)
        job_entry = snapshot.entries.get(prog.cache_key) if prog and prog.cache_key else None
        eff = resolve_effective_translation(
            unit,
            unit_manual_entry=snapshot.entries.get(k_unit_xlsx),
            xlsx_entry=snapshot.entries.get(k_xlsx),
            mtool_entry=snapshot.entries.get(k_mtool),
            tm_entry=snapshot.human_tm.get((shash, unit.bucket)),
            repair_entry=snapshot.repairs.get((unit.unit_id, shash)),
            prog=prog,
            job_entry=job_entry,
            source_lang=source_lang,
        )
        if eff.is_quarantined:
            quarantined_items.append(
                CoverageQuarantinedItem(
                    unit_id=unit.unit_id,
                    file_name=unit.file_name,
                    location=unit.location,
                    reason=eff.quarantine_reason or "quarantined",
                )
            )
            if out_winner_tiers is not None:
                out_winner_tiers[unit.unit_id] = eff.winner_bucket
            continue
        if eff.tier != "untranslated":
            translations[unit.unit_id] = eff.text
            if out_winner_tiers is not None:
                out_winner_tiers[unit.unit_id] = eff.winner_bucket

    return translations, quarantined_items
