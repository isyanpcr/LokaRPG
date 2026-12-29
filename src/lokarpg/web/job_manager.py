"""Background translation job orchestration, pause/resume/cancel control, and SSE streaming."""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import hmac
import importlib.util
import inspect
import json
import logging
import os
import re
import tempfile
import threading
import time
import uuid
from collections import OrderedDict, deque
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from queue import SimpleQueue
from typing import Any, Literal
from urllib.parse import quote

import httpx
import yaml

from lokarpg import __version__ as _LOKARPG_VERSION
from lokarpg._paths import (
    DEFAULT_PATCH_ZIP_NAME,
    build_patch_zip_filename,
    resolve_game_work_dir,
)
from lokarpg.core.builder import (
    _build_unit_manual_xlsx_key,
    build_coverage_report,
    build_patch_zip,
    export_delta_patch,
    export_mtool_json,
    export_review_xlsx,
    import_review_xlsx,
    resolve_cached_translations,
)
from lokarpg.core.cache import TranslationCache, WorkspaceJobLock, hash_source_text
from lokarpg.core.custom_rules import (
    CustomQARules,
    compute_free_rules_hash,
    load_custom_glossary,
    load_custom_qa_rules,
    merge_custom_glossary,
    parse_custom_glossary_text,
    parse_custom_qa_rules_text,
)
from lokarpg.core.layout import (
    TextWidthMeasurer,
    apply_layout,
    resolve_layout_config,
    wrap_text_to_lines,
)
from lokarpg.core.models import (
    AIProviderKind,
    BillingTier,
    CacheEntry,
    CostEstimate,
    EditorBatchMutationResponse,
    EditorFileSummary,
    EditorGlobalSummary,
    EditorRebuildResponse,
    EditorReplaceApplyResponse,
    EditorReplacePreviewResponse,
    EditorReplaceSample,
    EditorScope,
    EditorUnitItem,
    EditorUnitMutationResponse,
    EditorUnitsResponse,
    EditorUnitStatus,
    FallbackProviderEntry,
    FreeEngineKind,
    GameStyleProfile,
    GlossaryTerm,
    JobEventEntry,
    JobSnapshot,
    LayoutProfile,
    ParsedProject,
    PauseReason,
    PhaseStep,
    PhaseStepId,
    PhaseStepStatus,
    ProjectProfile,
    SfxMode,
    SkippedUnitItem,
    SkippedUnitsResponse,
    SystemTranslationReport,
    TextUnit,
    TimingBreakdown,
    TranslatedItemResult,
    TranslationItem,
    TranslationMode,
    UnitProgressRecord,
    UnitRepairRecord,
    WebJobPhase,
    WebJobStatus,
    WebJobSummary,
    WebPreviewSample,
    WebQAFlaggedItem,
    WebScanSummary,
    is_active_keep_glossary_term,
    is_exempt_keep_category,
)
from lokarpg.core.precedence import (
    build_unit_manual_keys,
    resolve_effective_translation,
)
from lokarpg.core.preview_assets import (
    build_preview_layout,
    extract_window_palette,
    load_face_portrait_png,
    read_system_preview_meta,
)
from lokarpg.core.qa import (
    _QAContext,
    build_script_leak_exempt_terms,
    check_unit_qa,
    classify_qa_flags_severity,
    run_qa,
)
from lokarpg.core.script_detect import detect_project_source_lang, evaluate_source_lang_mismatch
from lokarpg.core.shield import (
    is_common_english_term,
    normalize_for_translation,
    resolve_skipped_unit_text,
    tokenize_mv_escapes,
)
from lokarpg.core.validator import validate_translation
from lokarpg.engines.rm_json.inspector import find_child_ci, inspect_project
from lokarpg.engines.rm_json.parser import extract_project
from lokarpg.l10n.en_id.postedit import (
    PostEditor,
    RegisterKind,
    build_free_style_guide_hash,
    derive_free_register,
)
from lokarpg.translators._http import PinnedDNSTransport
from lokarpg.translators.ai_client import (
    DEFAULT_MODEL_BY_PROVIDER,
    AIClient,
    AIProviderConfig,
    KeyPoolState,
    build_token_bucket_pacer,
    estimate_translation_cost,
    provider_requires_api_key,
    recommended_batch_sizing,
    sanitize_error_text,
)
from lokarpg.translators.ai_translator import (
    AITranslator,
    classify_hybrid_route,
    translation_items_from_parsed,
)
from lokarpg.translators.base import (
    BackendTelemetry,
    CircuitBreakerOpenError,
    DailyQuotaExhaustedError,
    PauseableBackendError,
    PaymentRequiredError,
    TranslationBackendError,
)
from lokarpg.translators.chrome_bridge import ChromeBridgeTranslator, StaleClientBatchError
from lokarpg.translators.free_google import (
    BaseFreeTranslator,
    FreeGoogleTranslator,
    fold_unlocked_actors_into_rules_hash,
    seed_free_ja_actor_profile,
)
from lokarpg.translators.profiler import GameStyleProfiler
from lokarpg.web.security import (
    MAX_RULES_YAML_BYTES,
    MAX_XLSX_BYTES,
    CredentialStore,
    InputValidationError,
    UploadTooLargeError,
    assert_safe_workspace_path,
    read_bounded_workspace_text,
    safe_extract_zip,
)

ArtifactKind = Literal["zip", "delta", "xlsx", "report", "mtool"]
logger = logging.getLogger(__name__)

_TERMINAL_STATUSES: frozenset[WebJobStatus] = frozenset({"completed", "cancelled", "failed"})
_ACTIVE_STATUSES: frozenset[WebJobStatus] = frozenset({"queued", "running", "paused"})
_MAX_JOB_SUBSCRIBERS = 32
_SubscriberQueue = asyncio.Queue[tuple[str, int, JobSnapshot | None]]
_RESERVED_SUB_QUEUE: contextvars.ContextVar[_SubscriberQueue | None] = contextvars.ContextVar(
    "lokarpg_reserved_sub_queue", default=None
)
MAX_CACHED_SCANS = 12
MAX_RETAINED_TERMINAL_JOBS = 64
TERMINAL_JOB_TTL_SECONDS = 24 * 3600.0
_MAP_FILE_RE = re.compile(r"^Map\d{3,}\.json$")
_PREPARING_PHASE_DETAIL = "Menyiapkan file game & memeriksa cache…"
_PAUSE_PENDING_DETAIL = "Menunggu batch aktif selesai untuk jeda aman…"

_PHASE_STEP_LABELS: tuple[tuple[PhaseStepId, str], ...] = (
    ("prepare", "Memindai & menyiapkan unit"),
    ("profiling", "Profil gaya & glosarium"),
    ("free_translate", "Jalur Gratis (UI/Item/Sistem)"),
    ("ai_translate", "Jalur AI (Dialog & Cerita)"),
    ("export", "Menyusun patch ZIP & Excel review"),
)

_ARTIFACT_META: dict[ArtifactKind, tuple[str, str]] = {
    "zip": (DEFAULT_PATCH_ZIP_NAME, "application/zip"),
    "delta": ("patch-delta.json", "application/json"),
    "xlsx": (
        "review.xlsx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ),
    "report": ("coverage_report.json", "application/json"),
    "mtool": ("ManualTransFile.json", "application/json"),
}


class ScanNotFoundError(LookupError):
    """Raised when a referenced `scan_id` does not exist."""


class JobNotFoundError(LookupError):
    """Raised when a referenced `job_id` does not exist."""


class JobConflictError(RuntimeError):
    """Raised when an operation conflicts with the job's current lifecycle state."""


class ReplacePreviewStaleError(JobConflictError):
    """Raised when Find & Replace apply receives a stale `expected_preview_hash`."""


class MissingCredentialError(InputValidationError):
    """Raised when an AI provider requires an API key that has not been configured."""


class UnitNotFoundError(LookupError):
    """Raised when a referenced `unit_id` does not exist in the job's project."""


class EditorValidationError(ValueError):
    """Raised when an edited translation fails hard escape/structure validation."""

    def __init__(self, errors: Sequence[str]) -> None:
        self.errors = tuple(errors)
        super().__init__("; ".join(self.errors) or "Invalid translation edit")


class _JobCancelledError(Exception):
    """Internal cooperative signal raised inside daemon worker on cancel or shutdown."""


def _resolve_future_result(fut: asyncio.Future[Any], result: Any) -> None:
    if not fut.done():
        fut.set_result(result)


def _resolve_future_error(fut: asyncio.Future[Any], exc: BaseException) -> None:
    if not fut.done():
        fut.set_exception(exc)


async def _run_in_daemon_thread(
    fn: Callable[..., Any],
    /,
    *args: Any,
    **kwargs: Any,
) -> Any:
    """Run blocking work in a daemon thread so Ctrl+C never blocks default executor exit."""
    loop = asyncio.get_running_loop()
    fut: asyncio.Future[Any] = loop.create_future()

    def _target() -> None:
        if fut.cancelled():
            return
        try:
            res = fn(*args, **kwargs)
        except BaseException as exc:  # noqa: BLE001
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(_resolve_future_error, fut, exc)
        else:
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(_resolve_future_result, fut, res)

    thread = threading.Thread(target=_target, name="lokarpg-bg-io", daemon=True)
    thread.start()
    return await fut


class _DaemonJobWorker:
    """Per-job daemon worker thread ensuring blocking steps never hang Uvicorn shutdown."""

    def __init__(self, name: str) -> None:
        self._queue: SimpleQueue[
            tuple[
                Callable[..., Any],
                tuple[Any, ...],
                dict[str, Any],
                asyncio.AbstractEventLoop | None,
                asyncio.Future[Any] | None,
            ]
            | None
        ] = SimpleQueue()
        self.thread = threading.Thread(target=self._run_loop, name=name, daemon=True)
        self._busy_event = threading.Event()
        self._state_lock = threading.Lock()
        self._started = False
        self._stopped = False

    @property
    def is_busy(self) -> bool:
        return self._busy_event.is_set()

    @property
    def is_stopped(self) -> bool:
        with self._state_lock:
            return self._stopped

    @property
    def is_queue_empty(self) -> bool:
        return self._queue.empty()

    def start(self) -> None:
        with self._state_lock:
            if not self._started and not self._stopped:
                self._started = True
                self.thread.start()

    def stop(self) -> None:
        with self._state_lock:
            if not self._stopped:
                self._stopped = True
                self._queue.put(None)

    def _run_loop(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            fn, args, kwargs, loop, fut = item
            if fut is not None and fut.cancelled():
                continue
            self._busy_event.set()
            try:
                res = fn(*args, **kwargs)
            except BaseException as exc:  # noqa: BLE001
                self._busy_event.clear()
                if loop is not None and fut is not None:
                    with suppress(RuntimeError):
                        loop.call_soon_threadsafe(_resolve_future_error, fut, exc)
                else:
                    logger.warning("Background worker task %r failed: %s", fn, exc)
            else:
                self._busy_event.clear()
                if loop is not None and fut is not None:
                    with suppress(RuntimeError):
                        loop.call_soon_threadsafe(_resolve_future_result, fut, res)
            finally:
                self._busy_event.clear()

    def submit_best_effort(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> bool:
        """Enqueue work without awaiting a result when the worker is active and not stopped."""
        with self._state_lock:
            if self._stopped or not self._started:
                return False
            self._queue.put((fn, args, kwargs, None, None))
            return True

    async def run(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Any] = loop.create_future()
        with self._state_lock:
            if self._stopped:
                raise _JobCancelledError("Daemon job worker stopped")
            if not self._started:
                self._started = True
                self.thread.start()
            self._queue.put((fn, args, kwargs, loop, fut))
        return await fut


_UNSET_WORKSPACE_PATH = Path("__unset__")


@dataclass
class _WorkspaceEntry:
    scan_id: str
    project_root: Path
    profile: ProjectProfile
    parsed: ParsedProject
    items: tuple[TranslationItem, ...]
    work_dir: Path
    db_path: Path
    style_profile_path: Path
    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    summary: WebScanSummary | None = None
    custom_glossary_path: Path = _UNSET_WORKSPACE_PATH
    custom_qa_rules_path: Path = _UNSET_WORKSPACE_PATH

    def __post_init__(self) -> None:
        if self.custom_glossary_path == _UNSET_WORKSPACE_PATH:
            self.custom_glossary_path = self.work_dir / "custom_glossary.yaml"
        if self.custom_qa_rules_path == _UNSET_WORKSPACE_PATH:
            self.custom_qa_rules_path = self.work_dir / "custom_qa_rules.yaml"


@dataclass
class _PhaseStepState:
    id: PhaseStepId
    label: str
    status: PhaseStepStatus = "pending"
    elapsed_seconds: float = 0.0
    detail: str = ""
    started_at: float | None = None

    def start(self, now: float, detail: str = "") -> None:
        self.status = "running"
        if detail:
            self.detail = detail
        if self.started_at is None:
            self.started_at = now

    def pause(self, now: float) -> None:
        if self.status == "running":
            if self.started_at is not None:
                self.elapsed_seconds += max(0.0, now - self.started_at)
                self.started_at = None
            self.status = "paused"

    def resume(self, now: float) -> None:
        if self.status == "paused":
            self.status = "running"
            if self.started_at is None:
                self.started_at = now

    def finish(
        self,
        now: float,
        status: PhaseStepStatus = "done",
        detail: str | None = None,
    ) -> None:
        if self.started_at is not None:
            self.elapsed_seconds += max(0.0, now - self.started_at)
            self.started_at = None
        self.status = status
        if detail is not None:
            self.detail = detail

    def active_elapsed(self, now: float) -> float:
        """Return unrounded active elapsed seconds for this phase, excluding pauses."""
        elapsed = self.elapsed_seconds
        if self.status == "running" and self.started_at is not None:
            elapsed += max(0.0, now - self.started_at)
        return elapsed

    def snapshot(self, now: float) -> PhaseStep:
        return PhaseStep(
            id=self.id,
            label=self.label,
            status=self.status,
            elapsed_seconds=round(self.active_elapsed(now), 3),
            detail=self.detail,
        )


@dataclass
class _LaneRateState:
    remaining: int = 0
    session_elapsed_anchor: float = 0.0
    last_commit_elapsed: float = 0.0
    work_units: int = 0
    work_seconds: float = 0.0
    work_chunks: int = 0
    ewma_rate: float | None = None
    active_chunk_len: int = 160


def _resolve_detected_source_lang(summary: WebScanSummary | None) -> Literal["en", "ja"]:
    lang = summary.detected_source_lang if summary is not None else "en"
    return "ja" if lang == "ja" else "en"


_POSIX_REDACT_ROOTS: tuple[str, ...] = (
    "/private/var/",
    "/private/tmp/",
    "/home/",
    "/Users/",
    "/var/",
    "/tmp/",
    "/opt/",
    "/etc/",
    "/mnt/",
    "/media/",
    "/Volumes/",
    "/root/",
)
_PATH_HARD_STOP_CHARS: frozenset[str] = frozenset('\r\n"<>|;,:()\\/')
_PATH_LEAF_EXT_RE = re.compile(r"^[^.\s\\/:][^\\/:]*\.([A-Za-z][A-Za-z0-9]{1,9})$")
_KNOWN_FILE_EXTS: frozenset[str] = frozenset(
    {
        "json",
        "js",
        "mjs",
        "cjs",
        "ts",
        "py",
        "db",
        "sqlite",
        "sqlite3",
        "rpgmvp",
        "rpgmvo",
        "rpgmvm",
        "rpgproject",
        "rmmzproject",
        "rvdata2",
        "yaml",
        "yml",
        "toml",
        "xml",
        "txt",
        "log",
        "xlsx",
        "xls",
        "zip",
        "png",
        "jpg",
        "jpeg",
        "webp",
        "gif",
        "ogg",
        "m4a",
        "wav",
        "mp3",
        "css",
        "html",
        "htm",
        "md",
        "po",
        "csv",
        "tmp",
        "bak",
        "lock",
        "ini",
        "cfg",
        "conf",
        "exe",
        "dll",
        "cmd",
        "bat",
        "ps1",
        "sh",
        "ttf",
        "otf",
        "woff",
        "woff2",
        "map",
    }
)
_MAX_PATH_SEG_SPACE_WORDS = 6
_PATH_EXT_HARD_PROSE_STOP_WORDS: frozenset[str] = frozenset(
    {
        "failed",
        "error",
        "fallback",
        "retry",
        "attempt",
        "gagal",
        "saat",
    }
)


def _match_path_root_at(text: str, pos: int, n: int) -> tuple[int, bool, bool, bool] | None:
    """Return `(body_start, allow_bs, escaped_bs, fwd_rooted)` for a local/UNC/`file://` root."""
    ch = text[pos]
    prev = text[pos - 1] if pos > 0 else ""

    # 1. file:// URI (file://fileserver/..., file:////fileserver/..., file://localhost/..., file:///C:/...)
    if (ch in ("f", "F")) and text[pos : pos + 7].lower() == "file://":
        if prev.isalnum() or prev == "_":
            return None

        def _consume_file_host_sep(sep_pos: int) -> tuple[int, bool, bool]:
            if text[sep_pos] == "\\":
                if sep_pos + 1 < n and text[sep_pos + 1] == "\\":
                    return sep_pos + 2, True, False
                return sep_pos + 1, False, False
            return sep_pos + 1, False, True

        def _consume_file_drive_prefix(p_drive: int) -> tuple[int, bool, bool, bool]:
            fwd_rooted = text[p_drive + 2] == "/"
            escaped_bs = text[p_drive + 2] == "\\" and p_drive + 3 < n and text[p_drive + 3] == "\\"
            p_end = p_drive + (4 if escaped_bs else 3)
            if escaped_bs:
                while p_end + 1 < n and text[p_end] == "\\" and text[p_end + 1] == "\\":
                    p_end += 2
            else:
                while p_end < n and text[p_end] == "\\":
                    p_end += 1
            return p_end, True, escaped_bs, fwd_rooted

        p = pos + 7
        if text[p : p + 9].lower() == "localhost" and p + 9 < n and text[p + 9] in ("/", "\\"):
            if text[p + 9] == "/":
                p += 9  # keep leading '/' for drive/POSIX checks below
            elif p + 10 < n and text[p + 10] == "\\":
                p += 11  # skip JSON-escaped 'localhost\\' before drive check
            else:
                p += 10  # skip 'localhost\' before drive check
        if p + 1 < n and text[p] == "/" and text[p + 1] == "/":
            # file:////host/share/... (UNC) or file://///C:/...
            while p < n and text[p] == "/":
                p += 1
            if p >= n or text[p] in " \t\r\n\"'<>|;,":
                return None
            if (
                p + 2 < n
                and text[p].isascii()
                and text[p].isalpha()
                and text[p + 1] == ":"
                and text[p + 2] in ("/", "\\")
            ):
                return _consume_file_drive_prefix(p)
            h = p
            while (
                h < n
                and text[h] not in "/\\"
                and not text[h].isspace()
                and text[h] not in "\"'<>|;,"
            ):
                h += 1
            if h == p or h >= n or text[h] not in ("/", "\\"):
                return None
            next_p, esc_bs, fwd_r = _consume_file_host_sep(h)
            return next_p, True, esc_bs, fwd_r
        if (
            p + 3 < n
            and text[p] == "/"
            and text[p + 1].isascii()
            and text[p + 1].isalpha()
            and text[p + 2] == ":"
            and text[p + 3] in ("/", "\\")
        ):
            p += 1
        if p >= n or text[p] in " \t\r\n\"'<>|;,":
            return None
        # Consume drive prefix or POSIX/UNC root inside file://
        if (
            p + 2 < n
            and text[p].isascii()
            and text[p].isalpha()
            and text[p + 1] == ":"
            and text[p + 2] in ("/", "\\")
        ):
            return _consume_file_drive_prefix(p)
        if text[p] == "/":
            for root in _POSIX_REDACT_ROOTS:
                if text.startswith(root, p):
                    return p + len(root), False, False, True
            return p + 1, False, False, True
        # file://host/share/...
        h = p
        while (
            h < n and text[h] not in "/\\" and not text[h].isspace() and text[h] not in "\"'<>|;,"
        ):
            h += 1
        if h == p or h >= n or text[h] not in ("/", "\\"):
            return None
        next_p, esc_bs, fwd_r = _consume_file_host_sep(h)
        return next_p, True, esc_bs, fwd_r

    # 2. Windows drive path (C:\..., C:\\..., C:/...) — checked before UNC so C:\\ never leaks C:
    if (
        ch.isascii()
        and ch.isalpha()
        and pos + 2 < n
        and text[pos + 1] == ":"
        and text[pos + 2] in ("\\", "/")
        and not (prev.isalnum() or prev == "_")
    ):
        fwd_rooted = text[pos + 2] == "/"
        escaped_bs = text[pos + 2] == "\\" and pos + 3 < n and text[pos + 3] == "\\"
        p = pos + (4 if escaped_bs else 3)
        return p, True, escaped_bs, fwd_rooted

    # 3. Extended-length Windows (\\?\C:\..., \\?\UNC\..., \\.\...) & UNC backslash path
    if (
        ch == "\\"
        and pos + 2 < n
        and text[pos + 1] == "\\"
        and not (prev.isalnum() or prev in ("_", "\\", ":"))
    ):
        p = pos + 2
        while p < n and p - pos < 4 and text[p] == "\\":
            p += 1
        escaped_bs = (p - pos) >= 4
        if p < n and text[p] in ("?", "."):
            ext_sep = _is_path_sep_at(text, p + 1, n, True, escaped_bs=escaped_bs)
            if ext_sep:
                q = p + 1 + ext_sep
                if text[q : q + 3].lower() == "unc":
                    unc_sep = _is_path_sep_at(text, q + 3, n, True, escaped_bs=escaped_bs)
                    if unc_sep:
                        h = q + 3 + unc_sep
                        host_start = h
                        while (
                            h < n
                            and not text[h].isspace()
                            and text[h] not in _PATH_HARD_STOP_CHARS
                            and text[h] != "'"
                        ):
                            h += 1
                        h_sep = _is_path_sep_at(text, h, n, True, escaped_bs=escaped_bs)
                        if h > host_start and h_sep:
                            return h + h_sep, True, escaped_bs, False
                if q + 2 < n and text[q].isascii() and text[q].isalpha() and text[q + 1] == ":":
                    d_sep = _is_path_sep_at(text, q + 2, n, True, escaped_bs=escaped_bs)
                    if d_sep:
                        return q + 2 + d_sep, True, escaped_bs, False
                return q, True, escaped_bs, False
        host_start = p
        while (
            p < n
            and not text[p].isspace()
            and text[p] not in _PATH_HARD_STOP_CHARS
            and text[p] != "'"
        ):
            p += 1
        sep_len = _is_path_sep_at(text, p, n, True, escaped_bs=escaped_bs)
        if p > host_start and sep_len:
            return p + sep_len, True, escaped_bs, False
        return None

    # 4. UNC forward-slash path (//host/share/...)
    if (
        ch == "/"
        and pos + 2 < n
        and text[pos + 1] == "/"
        and not (prev.isalnum() or prev in ("_", ":", "/"))
    ):
        p = pos + 2
        host_start = p
        while (
            p < n
            and not text[p].isspace()
            and text[p] not in _PATH_HARD_STOP_CHARS
            and text[p] != "'"
        ):
            p += 1
        if p > host_start and p < n and text[p] in ("/", "\\"):
            fwd_r = text[p] == "/"
            p += 1
            return p, True, False, fwd_r
        return None

    # 5. POSIX absolute path (/private/var/..., /home/..., /Volumes/..., /root/...)
    if ch == "/" and not (prev.isalnum() or prev == "_"):
        for root in _POSIX_REDACT_ROOTS:
            if text.startswith(root, pos):
                return pos + len(root), False, False, True

    return None


def _scan_path_atom(text: str, pos: int, n: int) -> int:
    """Scan one non-space path atom supporting word-internal apostrophes and nested `(...)`."""
    p = pos
    while p < n:
        c = text[p]
        if c.isspace() or c in _PATH_HARD_STOP_CHARS:
            if c == "(":
                # Consume balanced nested parens like `(x86)` or `(EN (US))` only if no '/' inside.
                depth = 1
                q = p + 1
                valid_paren = True
                while q < n and depth > 0:
                    cq = text[q]
                    if cq in ("\r", "\n", '"', "<", ">", "|", ";", ",", "\\", "/"):
                        valid_paren = False
                        break
                    if cq == "(":
                        depth += 1
                    elif cq == ")":
                        depth -= 1
                    q += 1
                if valid_paren and depth == 0:
                    p = q
                    continue
            break
        if c == "'":
            if p > pos and text[p - 1].isalnum() and p + 1 < n and text[p + 1].isalnum():
                p += 1
                continue
            break
        p += 1
    return p


def _fwd_bs_looks_like_path_sep(text: str, pos: int, n: int) -> bool:
    """Return True when `\\n`/`\\r`/`\\t` after a `/` root is a mixed-sep path segment."""
    cur = pos
    for _ in range(4):
        nxt_end = _scan_path_atom(text, cur + 1, n)
        nxt_seg = text[cur + 1 : nxt_end]
        if not nxt_seg:
            return False
        clean_nxt = nxt_seg.rstrip(".!?")
        if clean_nxt:
            nxt_ext = _PATH_LEAF_EXT_RE.fullmatch(clean_nxt)
            if nxt_ext is not None and nxt_ext.group(1).lower() in _KNOWN_FILE_EXTS:
                return True
        if nxt_end >= n:
            return False
        after = text[nxt_end]
        if after == "/":
            return len(nxt_seg) >= 2
        if after == "\\":
            if nxt_end + 1 < n and text[nxt_end + 1] == '"':
                return False
            if nxt_end + 1 < n and text[nxt_end + 1] in ("n", "r", "t"):
                if len(nxt_seg) == 1:
                    return False
                cur = nxt_end
                continue
            return True
        return False
    return False


def _is_path_sep_at(
    text: str,
    pos: int,
    n: int,
    allow_backslash: bool,
    *,
    escaped_bs: bool = False,
    fwd_rooted: bool = False,
    prev_has_known_ext: bool = False,
) -> int:
    """Return length of path separator at `pos` (1 or 2 for `\\\\`), or 0."""
    if pos >= n:
        return 0
    c = text[pos]
    if c == "/":
        return 1
    if allow_backslash and c == "\\":
        if pos + 1 < n and text[pos + 1] == "\\":
            return 2
        if escaped_bs:
            return 0
        if pos + 1 < n and text[pos + 1] == '"':
            return 0
        if fwd_rooted and pos + 1 < n and text[pos + 1] in ("n", "r", "t"):
            if prev_has_known_ext:
                return 0
            return 1 if _fwd_bs_looks_like_path_sep(text, pos, n) else 0
        return 1
    return 0


def _redact_local_paths(text: str) -> str:
    """Linear single-pass local/UNC/`file://` path redactor preserving URLs and prose."""
    if not text or ("/" not in text and "\\" not in text):
        return text
    n = len(text)
    out: list[str] = []
    i = 0
    while i < n:
        # Preserve http:// and https:// URLs verbatim.
        if text[i] in ("h", "H") and (
            text[i : i + 8].lower() == "https://" or text[i : i + 7].lower() == "http://"
        ):
            j = i + (8 if text[i : i + 8].lower() == "https://" else 7)
            while j < n and not text[j].isspace() and text[j] not in "\"'<>|;,)":
                j += 1
            out.append(text[i:j])
            i = j
            continue

        root_hit = _match_path_root_at(text, i, n)
        if root_hit is None:
            out.append(text[i])
            i += 1
            continue

        body_start, allow_bs, escaped_bs, fwd_rooted = root_hit
        p = body_start
        last_leaf = ""
        last_end = body_start
        trailing_sep = False
        has_any_segment = False

        while p < n:
            seg_start = p
            atom_end = _scan_path_atom(text, p, n)
            if atom_end == seg_start:
                break
            has_any_segment = True
            seg_text = text[seg_start:atom_end]
            last_leaf = seg_text
            last_end = atom_end
            trailing_sep = False
            ext_m = _PATH_LEAF_EXT_RE.fullmatch(seg_text)
            seg_has_known_ext = ext_m is not None and ext_m.group(1).lower() in _KNOWN_FILE_EXTS

            sep_len = _is_path_sep_at(
                text,
                atom_end,
                n,
                allow_bs,
                escaped_bs=escaped_bs,
                fwd_rooted=fwd_rooted,
                prev_has_known_ext=seg_has_known_ext,
            )
            if sep_len:
                p = atom_end + sep_len
                last_end = p
                last_leaf = ""
                trailing_sep = True
                continue

            # Strip trailing sentence punctuation (.!?) from terminal file segments.
            trail_end = atom_end
            while trail_end > seg_start and text[trail_end - 1] in ".!?":
                trail_end -= 1
            if trail_end < atom_end and trail_end > seg_start:
                stripped_seg = text[seg_start:trail_end]
                if _PATH_LEAF_EXT_RE.fullmatch(stripped_seg) is not None:
                    last_leaf = stripped_seg
                    last_end = trail_end
                    break

            # Stop before spaces/prose once a known file extension is reached,
            # unless immediately bridged by a non-prose directory name to a separator.
            if seg_has_known_ext and not (atom_end < n and text[atom_end] == " "):
                break

            # Allow bounded spaces inside directory names ONLY if followed by a path separator.
            if atom_end < n and text[atom_end] == " ":
                look = atom_end
                words_seen = 0
                found_sep_after = 0
                while look < n and text[look] == " " and words_seen < _MAX_PATH_SEG_SPACE_WORDS:
                    while look < n and text[look] == " ":
                        look += 1
                    if look >= n or text[look] in _PATH_HARD_STOP_CHARS and text[look] != "(":
                        break
                    w_end = _scan_path_atom(text, look, n)
                    if w_end == look:
                        break
                    words_seen += 1
                    word_text = text[look:w_end]
                    if seg_has_known_ext and word_text.lower() in _PATH_EXT_HARD_PROSE_STOP_WORDS:
                        break
                    w_ext = _PATH_LEAF_EXT_RE.fullmatch(word_text)
                    w_has_known_ext = (
                        w_ext is not None and w_ext.group(1).lower() in _KNOWN_FILE_EXTS
                    )
                    w_sep = _is_path_sep_at(
                        text,
                        w_end,
                        n,
                        allow_bs,
                        escaped_bs=escaped_bs,
                        fwd_rooted=fwd_rooted,
                        prev_has_known_ext=w_has_known_ext,
                    )
                    if w_sep and text[w_end] == "/" and word_text.isdigit():
                        after_start = w_end + w_sep
                        after_end = _scan_path_atom(text, after_start, n)
                        after_tok = text[after_start:after_end].rstrip(".!?")
                        if after_tok.isdigit() and (
                            after_end >= n or text[after_end] not in ("/", "\\")
                        ):
                            w_sep = 0
                    if w_sep and seg_has_known_ext and text[w_end] == "/":
                        next_start = w_end + w_sep
                        next_end = _scan_path_atom(text, next_start, n)
                        next_tok = text[next_start:next_end]
                        has_next_sep = (
                            next_end < n
                            and _is_path_sep_at(
                                text,
                                next_end,
                                n,
                                allow_bs,
                                escaped_bs=escaped_bs,
                                fwd_rooted=fwd_rooted,
                            )
                            > 0
                        )
                        next_clean = next_tok.rstrip(".!?")
                        next_ext_m = _PATH_LEAF_EXT_RE.fullmatch(next_clean) if next_clean else None
                        next_has_known_ext = (
                            next_ext_m is not None
                            and next_ext_m.group(1).lower() in _KNOWN_FILE_EXTS
                        )
                        if not (next_end == next_start or has_next_sep or next_has_known_ext):
                            w_sep = 0
                    if w_sep:
                        found_sep_after = w_end + w_sep
                        break
                    if word_text[-1] in ".!?":
                        break
                    w_ext = _PATH_LEAF_EXT_RE.fullmatch(word_text)
                    if w_ext is not None and w_ext.group(1).lower() in _KNOWN_FILE_EXTS:
                        break
                    look = w_end
                if found_sep_after:
                    p = found_sep_after
                    last_end = p
                    last_leaf = ""
                    trailing_sep = True
                    continue
            break

        if not has_any_segment:
            out.append(text[i])
            i += 1
            continue

        if trailing_sep or not last_leaf:
            out.append("[path-lokal]/")
        else:
            out.append(f"[path-lokal]/{last_leaf}")
        i = last_end
    return "".join(out)


_EN_EVENT_REPLACEMENTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\brate limit exceeded\b", re.IGNORECASE), "batas laju permintaan terlampaui"),
    (re.compile(r"\btoo many requests\b", re.IGNORECASE), "terlalu banyak permintaan"),
    (re.compile(r"\brequest timed out\b", re.IGNORECASE), "waktu permintaan habis"),
    (re.compile(r"\bconnection timed out\b", re.IGNORECASE), "waktu koneksi habis"),
    (re.compile(r"\btimed out\b", re.IGNORECASE), "waktu habis"),
    (re.compile(r"\bservice unavailable\b", re.IGNORECASE), "layanan sedang tidak tersedia"),
    (re.compile(r"\binsufficient quota\b", re.IGNORECASE), "kuota API habis"),
    (re.compile(r"\bquota exceeded\b", re.IGNORECASE), "kuota terlampaui"),
    (re.compile(r"\binvalid api key\b", re.IGNORECASE), "kunci API tidak valid"),
    (re.compile(r"\bincorrect api key\b", re.IGNORECASE), "kunci API salah"),
    (re.compile(r"\bunauthorized\b", re.IGNORECASE), "akses tidak sah"),
    (re.compile(r"\bconnection refused\b", re.IGNORECASE), "koneksi ditolak"),
    (re.compile(r"\bconnection reset\b", re.IGNORECASE), "koneksi terputus"),
)


def _sanitize_and_localize_event_text(
    message: str,
    *,
    extra_secrets: Sequence[str] = (),
) -> str:
    """Redact credentials & absolute local paths and translate common English errors to ID."""
    cleaned = sanitize_error_text(str(message or ""), extra_secrets=extra_secrets)
    cleaned = _redact_local_paths(cleaned)
    for pattern, repl in _EN_EVENT_REPLACEMENTS:
        cleaned = pattern.sub(repl, cleaned)
    return cleaned


@dataclass
class _JobTelemetry:
    started_at: float | None = None
    paused_seconds: float = 0.0
    pause_started_at: float | None = None
    local_cpu_db_seconds: float = 0.0
    free_telemetry: BackendTelemetry = field(default_factory=BackendTelemetry)
    ai_telemetry: BackendTelemetry = field(default_factory=BackendTelemetry)
    lane_rates: dict[Literal["free", "ai"], _LaneRateState] = field(
        default_factory=lambda: {"free": _LaneRateState(), "ai": _LaneRateState()}
    )
    phases: dict[PhaseStepId, _PhaseStepState] = field(
        default_factory=lambda: {
            pid: _PhaseStepState(id=pid, label=label) for pid, label in _PHASE_STEP_LABELS
        }
    )
    events: deque[JobEventEntry] = field(default_factory=lambda: deque(maxlen=150))
    event_seq: int = 0


_MAX_UNDO_SNAPSHOT_ENTRIES = 5_000
_MAX_UNDO_TOTAL_BYTES = 8 * 1024 * 1024


def _estimate_undo_snapshot_bytes(snapshot: Sequence[tuple[str, CacheEntry | None]]) -> int:
    total = 0
    for key, entry in snapshot:
        total += len(key.encode("utf-8", errors="ignore")) + 64
        if entry is not None:
            total += (
                len(entry.source_text.encode("utf-8", errors="ignore"))
                + len(entry.translated_text.encode("utf-8", errors="ignore"))
                + 128
            )
    return total


def _append_undo_snapshot(
    stack: deque[list[tuple[str, CacheEntry | None]]],
    snapshot: list[tuple[str, CacheEntry | None]],
) -> bool:
    """Append an editor undo snapshot while bounding total entries and estimated RAM."""
    if not snapshot:
        return False
    snap_entries = len(snapshot)
    snap_bytes = _estimate_undo_snapshot_bytes(snapshot)
    if snap_entries > _MAX_UNDO_SNAPSHOT_ENTRIES or snap_bytes > _MAX_UNDO_TOTAL_BYTES:
        return False
    total_entries = sum(len(s) for s in stack)
    total_bytes = sum(_estimate_undo_snapshot_bytes(s) for s in stack)
    while stack and (
        total_entries + snap_entries > _MAX_UNDO_SNAPSHOT_ENTRIES
        or total_bytes + snap_bytes > _MAX_UNDO_TOTAL_BYTES
    ):
        dropped = stack.popleft()
        total_entries -= len(dropped)
        total_bytes -= _estimate_undo_snapshot_bytes(dropped)
    stack.append(snapshot)
    return True


@dataclass
class _ManagedJob:
    workspace: _WorkspaceEntry
    snapshot: JobSnapshot
    mode: TranslationMode
    provider: AIProviderKind
    model_id: str
    register: RegisterKind | None
    base_url: str | None
    style_profile: GameStyleProfile | None
    artifact_dir: Path
    free_engine: FreeEngineKind = "google_free"
    billing_tier: BillingTier = "free"
    temperature: float = 0.2
    extra_params: dict[str, Any] = field(default_factory=dict)
    fallback_chain: list[FallbackProviderEntry] = field(default_factory=list)
    persist_style_profile: bool = False
    custom_glossary: dict[str, GlossaryTerm] | None = None
    custom_qa_rules: CustomQARules | None = None
    custom_glossary_yaml: str | None = None
    custom_qa_rules_yaml: str | None = None
    custom_glossary_clear: bool = False
    custom_qa_rules_clear: bool = False
    source_lang: str = "auto"
    resolved_source_lang: str = "en"
    jp_entity_mode: str = "default"
    auto_repair: bool = True
    layout_profile: LayoutProfile = "default"
    save_safe: bool = False
    sfx_mode: SfxMode | None = None
    resume_existing_db: bool = False
    repair_summary: Any = None
    profile_is_synthetic_custom: bool = False
    backend_dirty: bool = False
    source_lang_reset_pending: bool = False
    _error_pause_pending: bool = False
    pending_resume_config: dict[str, Any] | None = None
    pause_event: asyncio.Event = field(default_factory=asyncio.Event)
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    cancel_flag: threading.Event = field(default_factory=threading.Event)
    subscribers: set[_SubscriberQueue] = field(default_factory=set)
    subscriber_last_seq: dict[_SubscriberQueue, int] = field(default_factory=dict)
    snapshot_rev: int = 0
    artifact_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    artifact_paths: dict[str, Path] = field(default_factory=dict)
    summary: WebJobSummary | None = None
    worker: _DaemonJobWorker | None = None
    worker_thread: threading.Thread | None = None
    loop: asyncio.AbstractEventLoop | None = None
    task: asyncio.Task[None] | None = None
    finished_at: float | None = None
    chrome_bridge: ChromeBridgeTranslator | None = None
    bridge_ready_event: asyncio.Event = field(default_factory=asyncio.Event)
    telemetry: _JobTelemetry = field(default_factory=_JobTelemetry)
    editor_undo_stack: deque[list[tuple[str, CacheEntry | None]]] = field(
        default_factory=lambda: deque(maxlen=10)
    )
    editor_state_cache: (
        tuple[list[dict[str, Any]], dict[str, int], TextWidthMeasurer | None, float] | None
    ) = None
    editor_map_names_cache: Any = None
    editor_summary_cache: Any = None
    editor_index_rev: int = -1
    qa_context_cache: tuple[tuple[Any, ...], _QAContext] | None = None
    _snapshot_lock: threading.Lock = field(default_factory=threading.Lock)


@dataclass
class _JobProgressState:
    pending_units: list[TranslationItem]
    completed: int = 0
    translated: int = 0
    quarantined: int = 0
    skipped: int = 0
    cache_hits: int = 0
    retries: int = 0
    cooldown_waits_used: int = 0
    max_cooldown_waits: int = 6
    active_chunk: list[TranslationItem] | None = None
    active_free_chunk: list[TranslationItem] | None = None
    active_ai_chunk: list[TranslationItem] | None = None
    in_flight_ai_completed: int = 0


@dataclass
class _HybridBatchSync:
    progress_lock: asyncio.Lock
    stop_event: asyncio.Event
    pause_exc: tuple[BaseException, PauseReason] | None = None
    pause_from_free_bridge: bool = False


def _load_map_display_names(project_root: Path) -> dict[str, str]:
    """Read-only lookup of `{MapNNN.json: display_name}` from `MapInfos.json`."""
    map_infos_path: Path | None = None
    www_dir = find_child_ci(project_root, "www", want_dir=True)
    if www_dir is not None:
        www_data = find_child_ci(www_dir, "data", want_dir=True)
        if www_data is not None:
            map_infos_path = find_child_ci(www_data, "MapInfos.json", want_dir=False)
    if map_infos_path is None:
        direct_data = find_child_ci(project_root, "data", want_dir=True)
        if direct_data is not None:
            map_infos_path = find_child_ci(direct_data, "MapInfos.json", want_dir=False)
    if map_infos_path is None or not map_infos_path.is_file():
        return {}
    try:
        raw_text = read_bounded_workspace_text(
            map_infos_path,
            project_root,
            max_bytes=MAX_RULES_YAML_BYTES,
            encoding="utf-8-sig",
            label="MapInfos.json",
        )
        raw = json.loads(raw_text)
    except (OSError, ValueError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, list):
        return {}
    out: dict[str, str] = {}
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        map_id = entry.get("id")
        name = entry.get("name")
        if (
            isinstance(map_id, int)
            and not isinstance(map_id, bool)
            and map_id >= 0
            and isinstance(name, str)
            and name.strip()
        ):
            out[f"Map{map_id:03d}.json"] = name.strip()
    return out


_CJK_CHAR_RE = re.compile(
    r"[\u3005\u3040-\u309F\u30A0-\u30FF\u31F0-\u31FF\u3400-\u4DBF\u4E00-\u9FFF\uF900-\uFAFF\uFF66-\uFF9F\uAC00-\uD7AF]"
)


def _compile_replace_pattern(
    find: str,
    *,
    case_sensitive: bool,
    whole_word: bool,
) -> re.Pattern[str]:
    if not find:
        raise InputValidationError("Teks pencarian tidak boleh kosong.")
    escaped = re.escape(find)
    if whole_word:
        # `\w` boundaries fail around CJK characters because they are all treated as word chars.
        prefix = "" if _CJK_CHAR_RE.match(find[0]) else r"(?<!\w)"
        suffix = "" if _CJK_CHAR_RE.match(find[-1]) else r"(?!\w)"
        escaped = f"{prefix}{escaped}{suffix}"
    flags = 0 if case_sensitive else re.IGNORECASE
    return re.compile(escaped, flags)


def _replace_text_tokens_safe(
    text: str,
    pattern: re.Pattern[str],
    replacement: str,
    *,
    custom_tags: Iterable[str] = (),
    enable_mz_slug_macros: bool = True,
) -> tuple[str, int]:
    """Replace matches strictly inside `TEXT` tokens while keeping escape codes intact."""
    parts: list[str] = []
    total_matches = 0
    for tok in tokenize_mv_escapes(
        text,
        custom_tags=custom_tags,
        enable_mz_slug_macros=enable_mz_slug_macros,
    ):
        if tok.kind != "TEXT":
            parts.append(tok.raw)
            continue
        replaced, count = pattern.subn(lambda _m: replacement, tok.raw)
        parts.append(replaced)
        total_matches += count
    return "".join(parts), total_matches


_EDITOR_NOTE_DETAILS: dict[str, str] = {
    "editor_line_overflow": "Melebihi batas 4 baris dialog",
    "editor_double_space": "Mengandung spasi ganda atau spasi berlebih di tepi baris",
    "editor_unbalanced_brackets": "Tanda kurung atau tanda kutip tidak seimbang",
}


def _is_balanced_pairs(text: str, opener: str, closer: str) -> bool:
    depth = 0
    for ch in text:
        if ch == opener:
            depth += 1
        elif ch == closer:
            if depth == 0:
                return False
            depth -= 1
    return depth == 0


def _detect_editor_soft_notes(
    translated_text: str,
    *,
    custom_tags: tuple[str, ...],
    line_overflow: bool,
) -> tuple[str, ...]:
    """Compute lightweight editor-only quality notes for one translated unit."""
    if not translated_text:
        return ()

    notes: list[str] = []
    if line_overflow:
        notes.append("editor_line_overflow")

    tokens = tokenize_mv_escapes(translated_text, custom_tags=custom_tags)
    sentinel_text = "".join(tok.raw if tok.kind == "TEXT" else "\x00" for tok in tokens)
    for line in sentinel_text.split("\n"):
        if "  " in line or line.startswith((" ", "\t")) or line.endswith((" ", "\t")):
            notes.append("editor_double_space")
            break

    plain_text = "".join(tok.raw for tok in tokens if tok.kind == "TEXT")
    if (
        not _is_balanced_pairs(plain_text, "(", ")")
        or not _is_balanced_pairs(plain_text, "[", "]")
        or not _is_balanced_pairs(plain_text, "「", "」")
        or not _is_balanced_pairs(plain_text, "『", "』")
        or not _is_balanced_pairs(plain_text, "（", "）")
        or plain_text.count('"') % 2 != 0
    ):
        notes.append("editor_unbalanced_brackets")

    return tuple(notes)


def _compute_replace_plan_hash(
    *,
    scope: EditorScope,
    file_name: str | None,
    find: str,
    replace: str,
    case_sensitive: bool,
    whole_word: bool,
    matched_changes: Sequence[tuple[str, str, str]],
) -> str:
    """Compute a deterministic SHA-256 preview hash across all valid matched replacements."""
    payload = json.dumps(
        {
            "scope": scope,
            "file_name": file_name,
            "find": find,
            "replace": replace,
            "case_sensitive": case_sensitive,
            "whole_word": whole_word,
            "changes": list(matched_changes),
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _compute_unit_line_info(
    text: str,
    *,
    measurer: TextWidthMeasurer,
    max_width: float,
    max_lines: int = 4,
) -> tuple[int, bool]:
    if not text:
        return 0, False
    wrapped, _ = wrap_text_to_lines(text, max_width=max_width, measurer=measurer)
    line_count = sum(len(line.split("\n")) for line in wrapped)
    return line_count, line_count > max_lines


def _resolve_editor_row_status(
    unit: TextUnit,
    *,
    translated_text: str,
    origin: str,
    is_edited: bool,
    is_quarantined: bool,
    qa_flags: Sequence[str],
) -> EditorUnitStatus:
    if is_quarantined:
        return "quarantined"
    if is_edited:
        return "edited"
    if qa_flags:
        return "flagged"
    if (
        origin in ("skipped", "untranslated")
        or not translated_text
        or translated_text == unit.source_text
    ):
        return "unchanged"
    return "translated"


def _update_qa_flag_counts(
    qa_flag_counts: dict[str, int],
    old_flags: Sequence[str],
    new_flags: Sequence[str],
) -> None:
    for code in old_flags:
        next_val = qa_flag_counts.get(code, 0) - 1
        if next_val > 0:
            qa_flag_counts[code] = next_val
        else:
            qa_flag_counts.pop(code, None)
    for code in new_flags:
        qa_flag_counts[code] = qa_flag_counts.get(code, 0) + 1


def _build_editor_cache_entry(
    unit: TextUnit,
    manual_key: str,
    translated_text: str,
    *,
    source_lang: str = "en",
) -> CacheEntry:
    return CacheEntry(
        cache_key=manual_key,
        source_hash=hash_source_text(unit.source_text),
        context_bucket=unit.bucket,
        speaker_id=unit.speaker,
        mode="human",
        provider="manual",
        model_id="editor",
        source_text=unit.source_text,
        translated_text=translated_text,
        origin="human_edit",
        source_lang=source_lang,
    )


def _count_route_units(
    items: Sequence[TranslationItem],
    mode: TranslationMode,
    *,
    custom_tags: Iterable[str] = (),
    source_lang: str = "en",
    enable_mz_slug_macros: bool = True,
) -> tuple[int, int]:
    """Return `(ai_units, free_units)` over non-skipped items for the given mode."""
    ai_count = 0
    free_count = 0
    for it in items:
        if normalize_for_translation(
            it.source_text,
            bucket=it.bucket,
            custom_tags=custom_tags,
            source_lang=source_lang,
            enable_mz_slug_macros=enable_mz_slug_macros,
        ).skip_translation:
            continue
        if mode == "free":
            free_count += 1
        elif mode == "ai":
            ai_count += 1
        elif classify_hybrid_route(it, source_lang=source_lang) == "free":
            free_count += 1
        else:
            ai_count += 1
    return ai_count, free_count


def _classify_pause_reason(exc: BaseException) -> PauseReason | None:
    if getattr(exc, "fail_fast", False):
        return None
    if isinstance(exc, PaymentRequiredError):
        return "payment_required"
    if isinstance(exc, (DailyQuotaExhaustedError, CircuitBreakerOpenError)):
        return "quota_rpd"
    if isinstance(exc, PauseableBackendError):
        explicit = getattr(exc, "pause_reason", None)
        if explicit in ("user", "auth_error", "payment_required", "quota_rpd"):
            return explicit
        return "payment_required" if getattr(exc, "status_code", None) == 402 else "quota_rpd"
    if isinstance(exc, TranslationBackendError) and exc.status_code == 401:
        return "auth_error"
    return None


def _is_failover_eligible(exc: BaseException) -> bool:
    if getattr(exc, "fail_fast", False):
        return False
    reason = _classify_pause_reason(exc)
    return reason in ("auth_error", "payment_required", "quota_rpd") or isinstance(
        exc, CircuitBreakerOpenError
    )


def _compute_progress_pct(completed: int, total: int) -> int:
    if total <= 0:
        return 0
    if completed >= total:
        return 95
    return min(94, int((completed / total) * 94))


def _extract_instant_hits(stats: Mapping[str, int]) -> int:
    return (
        stats.get("cache_hits", 0) + stats.get("short_phrase_hits", 0) + stats.get("dedup_hits", 0)
    )


def _extract_retry_count(stats: dict[str, int]) -> int:
    return (
        stats.get("fallback_tier2", 0)
        + stats.get("fallback_tier3", 0)
        + stats.get("rate_limit_retries", 0)
        + stats.get("retries", 0)
    )


def _build_progress_updates(
    job_id: str,
    chunk: Sequence[TranslationItem],
    merged_results: Mapping[str, TranslatedItemResult],
    key_for_item: Mapping[str, str],
    *,
    custom_tags: Iterable[str] = (),
    source_lang: str = "en",
    enable_mz_slug_macros: bool = True,
) -> tuple[list[UnitProgressRecord], int, int, int]:
    """Build UnitProgressRecords and return `(updates, translated, quarantined, skipped)`."""
    updates: list[UnitProgressRecord] = []
    d_translated = 0
    d_quarantined = 0
    d_skipped = 0
    for it in chunk:
        res = merged_results[it.unit_id]
        is_noise = normalize_for_translation(
            it.source_text,
            bucket=it.bucket,
            custom_tags=custom_tags,
            source_lang=source_lang,
            enable_mz_slug_macros=enable_mz_slug_macros,
        ).skip_translation
        if res.quarantined:
            u_status: Literal["translated", "quarantined", "skipped"] = "quarantined"
            d_quarantined += 1
            detail = ",".join(res.qa_flags) if res.qa_flags else "quarantined"
        elif is_noise:
            u_status = "skipped"
            d_skipped += 1
            detail = "skip_translation"
        else:
            u_status = "translated"
            d_translated += 1
            detail = None
        updates.append(
            UnitProgressRecord(
                job_id=job_id,
                unit_id=it.unit_id,
                file_name=it.file_name,
                cache_key=key_for_item[it.unit_id],
                status=u_status,
                error_detail=detail,
            )
        )
    return updates, d_translated, d_quarantined, d_skipped


def _chunk_translation_items(
    items: list[TranslationItem],
    *,
    max_chunk_items: int = 20,
) -> list[list[TranslationItem]]:
    """Group items along `(file_name, event_id)` scene boundaries for clean chunked control."""
    if not items:
        return []

    scene_groups: list[list[TranslationItem]] = []
    cur_group: list[TranslationItem] = []
    cur_scene: tuple[str, str | None] | None = None

    for item in items:
        scene = (item.file_name, item.event_id)
        if cur_scene is not None and scene != cur_scene:
            scene_groups.append(cur_group)
            cur_group = [item]
        else:
            cur_group.append(item)
        cur_scene = scene
    if cur_group:
        scene_groups.append(cur_group)

    chunks: list[list[TranslationItem]] = []
    cur_chunk: list[TranslationItem] = []
    for grp in scene_groups:
        if cur_chunk and len(cur_chunk) + len(grp) > max_chunk_items:
            chunks.append(cur_chunk)
            cur_chunk = list(grp)
        else:
            cur_chunk.extend(grp)
    if cur_chunk:
        chunks.append(cur_chunk)
    return chunks


_ARTIFACT_REVISION_NAMES: dict[str, tuple[str, str]] = {
    "zip": ("patch-id", ".zip"),
    "delta": ("patch-delta", ".json"),
    "xlsx": ("review", ".xlsx"),
    "xlsx_collapsed": ("review_collapsed", ".xlsx"),
    "mtool": ("ManualTransFile", ".json"),
    "report": ("coverage_report", ".json"),
    "telemetry": ("benchmark_telemetry", ".json"),
}
_ARTIFACTS_POINTER_NAME = "artifacts_current.json"
_ARTIFACTS_PREV_POINTER_NAME = "artifacts_current.prev.json"


@dataclass
class _ArtifactRevisionState:
    next_rev: int = 0
    current_rev: int = 0
    revisions: dict[int, dict[str, Path]] = field(default_factory=dict)
    pin_counts: dict[int, int] = field(default_factory=dict)
    pending_gc_files: set[Path] = field(default_factory=set)


def _artifact_revision_filename(key: str, rev: int) -> str:
    stem, suffix = _ARTIFACT_REVISION_NAMES[key]
    return f"{stem}.r{rev}{suffix}"


def _replace_file_with_retry(
    src: Path,
    dst: Path,
    *,
    attempts: int = 5,
    base_delay: float = 0.02,
) -> None:
    """Replace `dst` with `src`, retrying transient Windows WinError 5/32 locks."""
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


def _write_text_atomic(path: Path, content: str, *, prefix: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=prefix, suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        _replace_file_with_retry(tmp_path, path)
    finally:
        with suppress(OSError):
            tmp_path.unlink(missing_ok=True)


def _write_json_atomic(path: Path, payload: Mapping[str, Any], *, prefix: str) -> None:
    _write_text_atomic(path, json.dumps(payload, ensure_ascii=False, indent=2), prefix=prefix)


def _write_artifacts_pointer(
    artifact_dir: Path,
    *,
    rev: int,
    files: Mapping[str, str],
) -> None:
    """Atomically rotate `artifacts_current.prev.json` and write `artifacts_current.json`."""
    cur_path = artifact_dir / _ARTIFACTS_POINTER_NAME
    prev_path = artifact_dir / _ARTIFACTS_PREV_POINTER_NAME
    if cur_path.is_file():
        with suppress(OSError, json.JSONDecodeError):
            prev_payload = json.loads(cur_path.read_text(encoding="utf-8"))
            if isinstance(prev_payload, dict) and prev_payload.get("rev") != rev:
                _write_json_atomic(prev_path, prev_payload, prefix=".artifacts-prev.")
    _write_json_atomic(
        cur_path,
        {
            "schema_version": 1,
            "rev": rev,
            "files": dict(files),
        },
        prefix=".artifacts-cur.",
    )


def _norm_db_path(path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


class JobManager:
    """Decoupled async job orchestrator keeping translations alive across SSE reconnects."""

    def __init__(
        self,
        *,
        credential_store: CredentialStore | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        keepalive_interval: float = 15.0,
        max_cached_scans: int = MAX_CACHED_SCANS,
        max_retained_terminal_jobs: int = MAX_RETAINED_TERMINAL_JOBS,
        terminal_job_ttl_seconds: float = TERMINAL_JOB_TTL_SECONDS,
    ) -> None:
        self.credential_store = credential_store or CredentialStore()
        self.transport = transport
        self.keepalive_interval = max(0.01, keepalive_interval)
        self.max_cached_scans = max(1, max_cached_scans)
        self.max_retained_terminal_jobs = max(1, max_retained_terminal_jobs)
        self.terminal_job_ttl_seconds = max(0.0, terminal_job_ttl_seconds)
        self._workspaces: OrderedDict[str, _WorkspaceEntry] = OrderedDict()
        self._jobs: dict[str, _ManagedJob] = {}
        self._lifecycle_lock = threading.RLock()
        self._db_locks: dict[str, asyncio.Lock] = {}
        self._artifact_rev_lock = threading.RLock()
        self._db_artifact_revs: dict[str, int] = {}
        self._job_artifact_revs: dict[str, int] = {}
        self._revision_registry: dict[str, _ArtifactRevisionState] = {}
        self._shutting_down = False
        self._shutdown_event = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None

    @property
    def is_shutting_down(self) -> bool:
        """Return True once graceful shutdown has been initiated."""
        return self._shutting_down or self._shutdown_event.is_set()

    @property
    def shutdown_event(self) -> threading.Event:
        """Thread-safe event set immediately on server shutdown / Ctrl+C."""
        return self._shutdown_event

    def _should_abort_job(self, job: _ManagedJob) -> bool:
        return self.is_shutting_down or job.cancel_flag.is_set() or job.cancel_event.is_set()

    def _raise_if_aborted(self, job: _ManagedJob) -> None:
        if self._should_abort_job(job):
            raise _JobCancelledError("Job cancelled or server shutting down")

    def _get_db_lock(self, db_path: Path) -> asyncio.Lock:
        """Return per-DB asyncio.Lock (Level 1 in Lock DAG, outermost before artifact_lock)."""
        db_key = _norm_db_path(db_path)
        with self._lifecycle_lock:
            lock = self._db_locks.get(db_key)
            if lock is None:
                lock = asyncio.Lock()
                self._db_locks[db_key] = lock
            return lock

    def request_shutdown(self) -> None:
        """Signal all SSE streams and daemon workers to terminate immediately (signal-safe)."""
        self._shutting_down = True
        self._shutdown_event.set()
        loops: set[asyncio.AbstractEventLoop] = set()
        if self._loop is not None:
            loops.add(self._loop)
        for job in tuple(self._jobs.values()):
            job.cancel_flag.set()
            if job.loop is not None:
                loops.add(job.loop)

        def _wake_async() -> None:
            for job in tuple(self._jobs.values()):
                job.cancel_event.set()
                job.pause_event.set()
                if job.chrome_bridge is not None:
                    job.chrome_bridge.cancel_pending("Server sedang dimatikan.")
                for sub_q in tuple(job.subscribers):
                    if sub_q.full():
                        with suppress(asyncio.QueueEmpty):
                            sub_q.get_nowait()
                    with suppress(asyncio.QueueFull):
                        sub_q.put_nowait(("shutdown", 0, None))

        if loops:
            scheduled = False
            for loop in loops:
                if loop.is_closed():
                    continue
                try:
                    loop.call_soon_threadsafe(_wake_async)
                    scheduled = True
                except RuntimeError:
                    continue
            if not scheduled:
                _wake_async()
        else:
            _wake_async()

    def _get_workspace(self, scan_id: str) -> _WorkspaceEntry:
        with self._lifecycle_lock:
            ws = self._workspaces.get(scan_id)
            if ws is None:
                raise ScanNotFoundError(f"Unknown scan_id: {scan_id}")
            self._workspaces.move_to_end(scan_id)
            return ws

    def _get_job(self, job_id: str) -> _ManagedJob:
        job = self._jobs.get(job_id)
        if job is None:
            raise JobNotFoundError(f"Unknown job_id: {job_id}")
        return job

    def _snapshot_lock_for(self, job: _ManagedJob) -> threading.Lock | threading.RLock:
        lock = getattr(job, "_snapshot_lock", None)
        return lock if lock is not None else self._lifecycle_lock

    def _broadcast(
        self,
        job: _ManagedJob,
        event_name: str,
        snapshot: JobSnapshot,
        *,
        snapshot_rev: int | None = None,
    ) -> None:
        with self._lifecycle_lock:
            subs = tuple(job.subscribers)
        eff_rev = snapshot_rev if snapshot_rev is not None else getattr(job, "snapshot_rev", 0)
        for queue in subs:
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait((event_name, eff_rev, snapshot))
            except asyncio.QueueFull:
                pass

    def _active_elapsed(
        self,
        job: _ManagedJob,
        now: float | None = None,
    ) -> tuple[float, float]:
        t = job.telemetry
        if t.started_at is None:
            return 0.0, 0.0
        cur = time.monotonic() if now is None else now
        cur_pause = max(0.0, cur - t.pause_started_at) if t.pause_started_at is not None else 0.0
        total_paused = t.paused_seconds + cur_pause
        active = max(0.0, cur - t.started_at - total_paused)
        return round(active, 3), round(total_paused, 3)

    def _append_job_event(
        self,
        job: _ManagedJob,
        message: str,
        *,
        level: Literal["info", "warn", "error"] = "info",
        category: str = "",
    ) -> None:
        offset, _ = self._active_elapsed(job)
        clean_msg = _sanitize_and_localize_event_text(
            message,
            extra_secrets=tuple(self.credential_store.iter_active_secrets()),
        )
        with self._snapshot_lock_for(job):
            job.telemetry.event_seq += 1
            job.snapshot_rev = getattr(job, "snapshot_rev", 0) + 1
            seq = job.telemetry.event_seq
            job.telemetry.events.append(
                JobEventEntry(
                    seq=seq,
                    offset_seconds=offset,
                    level=level,
                    category=category,
                    message=clean_msg,
                )
            )
            job.snapshot = job.snapshot.model_copy(
                update={
                    "event_seq": seq,
                    "recent_events": list(job.telemetry.events),
                }
            )

    def _record_lane_chunk_progress(
        self,
        job: _ManagedJob,
        lane: Literal["free", "ai"],
        *,
        d_non_skip: int,
        d_cache_hits: int,
        d_instant_hits: int | None = None,
        now: float | None = None,
    ) -> None:
        cur = time.monotonic() if now is None else now
        phase_id: PhaseStepId = "free_translate" if lane == "free" else "ai_translate"
        phase = job.telemetry.phases[phase_id]
        lane_state = job.telemetry.lane_rates[lane]
        e_now = phase.active_elapsed(cur)
        dt = max(0.0, e_now - lane_state.last_commit_elapsed)
        lane_state.last_commit_elapsed = e_now
        lane_state.remaining = max(0, lane_state.remaining - d_non_skip)
        effective_instant = d_cache_hits if d_instant_hits is None else d_instant_hits
        d_work = max(0, d_non_skip - effective_instant)
        if d_work > 0 and dt >= 0.25:
            lane_state.work_units += d_work
            lane_state.work_seconds += dt
            lane_state.work_chunks += 1
            r_k = d_work / dt
            if lane_state.work_chunks <= 2 or lane_state.ewma_rate is None:
                lane_state.ewma_rate = lane_state.work_units / lane_state.work_seconds
            else:
                alpha = min(0.40, max(0.05, 0.25 * (d_work / 160.0)))
                lane_state.ewma_rate = alpha * r_k + (1.0 - alpha) * lane_state.ewma_rate

    def _build_telemetry_fields(
        self,
        job: _ManagedJob,
        *,
        completed_units: int | None = None,
        total_units: int | None = None,
        retries: int | None = None,
        status: WebJobStatus | None = None,
        phase: WebJobPhase | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        _ = total_units
        cur = time.monotonic() if now is None else now
        elapsed_seconds, paused_seconds = self._active_elapsed(job, cur)
        comp = completed_units if completed_units is not None else job.snapshot.completed_units
        eff_status = status if status is not None else job.snapshot.status
        eff_phase = phase if phase is not None else job.snapshot.phase
        t = job.telemetry
        units_per_minute: float | None = None
        eta_seconds: float | None = None

        post_translate_phases = {
            "finalizing",
            "layout",
            "qa",
            "packaging",
            "exporting",
            "completed",
        }
        lane_specs: tuple[tuple[PhaseStepId, _LaneRateState], ...] = (
            ("free_translate", t.lane_rates["free"]),
            ("ai_translate", t.lane_rates["ai"]),
        )
        active = [(pid, ls) for pid, ls in lane_specs if ls.remaining > 0]
        total_work_units = sum(ls.work_units for ls in t.lane_rates.values())
        total_work_seconds = sum(ls.work_seconds for ls in t.lane_rates.values())

        if eff_status in ("cancelled", "failed") or eff_phase in ("cancelled", "failed"):
            if total_work_seconds > 0 and total_work_units > 0:
                units_per_minute = round(60.0 * (total_work_units / total_work_seconds), 2)
        elif (
            eff_status == "completed"
            or eff_phase in post_translate_phases
            or (eff_phase not in ("", "preparing", "profiling") and not active)
        ):
            eta_seconds = 0.0 if eff_status == "completed" else None
            if total_work_seconds > 0 and total_work_units > 0:
                units_per_minute = round(60.0 * (total_work_units / total_work_seconds), 2)
            elif comp > 0 and elapsed_seconds > 1e-6:
                units_per_minute = round((comp / elapsed_seconds) * 60.0, 2)
        elif eff_phase not in ("", "preparing", "profiling"):
            lane_etas: list[float | None] = []
            ready_lanes: list[tuple[float, float]] = []
            for pid, ls in active:
                ready_l = (ls.work_chunks >= 1) and (ls.work_units >= 20 or ls.work_seconds >= 5.0)
                if not ready_l or ls.ewma_rate is None or ls.ewma_rate <= 0:
                    lane_etas.append(None)
                    continue
                dt_inflight = max(0.0, t.phases[pid].active_elapsed(cur) - ls.last_commit_elapsed)
                chunk_cap = 0.85 * (min(ls.remaining, ls.active_chunk_len) / ls.ewma_rate)
                eta_l = max(1.0, (ls.remaining / ls.ewma_rate) - min(dt_inflight, chunk_cap))
                lane_etas.append(eta_l)
                ready_lanes.append((eta_l, ls.ewma_rate))
            if lane_etas and all(val is not None for val in lane_etas) and ready_lanes:
                bottleneck_eta, bottleneck_rate = max(
                    ready_lanes, key=lambda pair: (pair[0], -pair[1])
                )
                units_per_minute = round(60.0 * bottleneck_rate, 2)
                eta_seconds = round(bottleneck_eta, 1)

        ft = t.free_telemetry
        at = t.ai_telemetry
        retry_val = retries if retries is not None else job.snapshot.retries
        breakdown = TimingBreakdown(
            pacer_wait_seconds=round(ft.pacer_wait_seconds + at.pacer_wait_seconds, 3),
            api_network_seconds=round(ft.api_network_seconds + at.api_network_seconds, 3),
            retry_backoff_seconds=round(ft.retry_backoff_seconds + at.retry_backoff_seconds, 3),
            local_cpu_db_seconds=round(t.local_cpu_db_seconds, 3),
            requests_ai=at.requests_count,
            requests_free=ft.requests_count,
            rate_limit_429_count=ft.rate_limit_429_count + at.rate_limit_429_count,
            retry_count=max(retry_val, ft.retry_count + at.retry_count),
            effective_rpm=at.current_rpm,
        )
        active_started_at_ms = (
            int(time.time() * 1000.0 - elapsed_seconds * 1000.0)
            if eff_status == "running" and t.started_at is not None
            else None
        )
        return {
            "elapsed_seconds": elapsed_seconds,
            "paused_seconds": paused_seconds,
            "active_started_at_ms": active_started_at_ms,
            "units_per_minute": units_per_minute,
            "eta_seconds": eta_seconds,
            "phase_steps": [t.phases[pid].snapshot(cur) for pid, _ in _PHASE_STEP_LABELS],
            "timing_breakdown": breakdown,
            "event_seq": t.event_seq,
            "recent_events": list(t.events),
        }

    def _format_pause_error(self, exc: BaseException, reason: PauseReason) -> str | None:
        if reason == "user":
            return None
        return _sanitize_and_localize_event_text(
            str(exc),
            extra_secrets=tuple(self.credential_store.iter_active_secrets()),
        )

    def _mark_job_paused(
        self,
        job: _ManagedJob,
        reason: PauseReason,
        error: str | None = None,
    ) -> None:
        job._error_pause_pending = False
        now = time.monotonic()
        if job.telemetry.pause_started_at is None:
            job.telemetry.pause_started_at = now
        for step in job.telemetry.phases.values():
            step.pause(now)
        msg = "Job dijeda oleh pengguna" if reason == "user" else f"Job dijeda ({reason})"
        lvl: Literal["info", "warn"] = "info" if reason == "user" else "warn"
        self._append_job_event(job, msg, level=lvl)
        self._update_snapshot(
            job,
            status="paused",
            pause_reason=reason,
            phase_detail="",
            error=error,
        )

    def _mark_job_resumed(
        self,
        job: _ManagedJob,
        *,
        phase: str = "translating",
        phase_detail: str = "Menerjemahkan unit dialog...",
    ) -> None:
        now = time.monotonic()
        if job.telemetry.pause_started_at is not None:
            job.telemetry.paused_seconds += max(0.0, now - job.telemetry.pause_started_at)
            job.telemetry.pause_started_at = None
        for step in job.telemetry.phases.values():
            step.resume(now)
        self._append_job_event(job, "Job dilanjutkan")
        self._update_snapshot(
            job,
            status="running",
            pause_reason=None,
            error=None,
            phase=phase,
            phase_detail=phase_detail,
        )

    def _update_snapshot(
        self,
        job: _ManagedJob,
        event_name: str = "snapshot",
        **changes: Any,
    ) -> None:
        raw_err = changes.get("error")
        if isinstance(raw_err, str) and raw_err.strip():
            changes["error"] = _sanitize_and_localize_event_text(
                raw_err,
                extra_secrets=tuple(self.credential_store.iter_active_secrets()),
            )
        with self._snapshot_lock_for(job):
            telemetry_fields = self._build_telemetry_fields(
                job,
                completed_units=changes.get("completed_units"),
                total_units=changes.get("total_units"),
                retries=changes.get("retries"),
                status=changes.get("status"),
                phase=changes.get("phase"),
            )
            merged_changes = {**telemetry_fields, **changes}
            updated = job.snapshot.model_copy(update=merged_changes)
            if updated.status in _TERMINAL_STATUSES:
                if getattr(job, "finished_at", None) is None:
                    job.finished_at = time.monotonic()
            else:
                job.finished_at = None
            job.snapshot_rev = getattr(job, "snapshot_rev", 0) + 1
            rev = job.snapshot_rev
            job.snapshot = updated
        self._broadcast(job, event_name, updated, snapshot_rev=rev)

    def has_running_job(self) -> _ManagedJob | None:
        """Return the active job in `queued` or `running` status, if any."""
        with self._lifecycle_lock:
            for job in tuple(self._jobs.values()):
                if job.snapshot.status in ("queued", "running"):
                    return job
        return None

    def _bump_artifact_rev(self, job: _ManagedJob) -> None:
        db_key = _norm_db_path(job.workspace.db_path)
        with self._artifact_rev_lock:
            self._db_artifact_revs[db_key] = self._db_artifact_revs.get(db_key, 0) + 1
            tid = job.snapshot.job_id
            self._job_artifact_revs[tid] = self._job_artifact_revs.get(tid, 0) + 1

    def _current_artifact_rev(self, job: _ManagedJob) -> int:
        db_key = _norm_db_path(job.workspace.db_path)
        with self._artifact_rev_lock:
            return self._db_artifact_revs.get(db_key, 0) + self._job_artifact_revs.get(
                job.snapshot.job_id, 0
            )

    def _invalidate_editor_cache_for_db(
        self,
        db_path: Path,
        *,
        exclude_job: _ManagedJob | None = None,
    ) -> None:
        db_key = _norm_db_path(db_path)
        for target in self._jobs.values():
            if exclude_job is not None and target is exclude_job:
                continue
            if _norm_db_path(target.workspace.db_path) == db_key:
                target.editor_state_cache = None
                target.editor_summary_cache = None
                target.editor_index_rev = -1
                target.editor_map_names_cache = None

    def _invalidate_editor_post_commit_failure(self, job: _ManagedJob, db_path: Path) -> None:
        job.editor_state_cache = None
        job.editor_summary_cache = None
        job.editor_index_rev = -1
        self._invalidate_editor_cache_for_db(db_path, exclude_job=job)
        self._mark_artifacts_dirty(job)

    def has_active_job_for_db(
        self,
        db_path: Path,
        *,
        exclude_job_id: str | None = None,
    ) -> bool:
        """Return True if any queued/running/paused job targets the same cache DB."""
        target = _norm_db_path(db_path)
        for job in self._jobs.values():
            if exclude_job_id is not None and job.snapshot.job_id == exclude_job_id:
                continue
            if job.snapshot.status not in _ACTIVE_STATUSES:
                continue
            if _norm_db_path(job.workspace.db_path) == target:
                return True
        return False

    @staticmethod
    def _open_workspace_cache(ws: _WorkspaceEntry) -> TranslationCache:
        """Open workspace SQLite cache after validating workspace cache.db trust boundary."""
        project_root = getattr(ws, "project_root", None)
        if project_root is not None:
            assert_safe_workspace_path(ws.db_path, project_root, label="cache.db")
            for suffix in ("-wal", "-shm", "-journal"):
                assert_safe_workspace_path(
                    Path(f"{ws.db_path}{suffix}"),
                    project_root,
                    label=f"cache.db{suffix}",
                )
        return TranslationCache(ws.db_path)

    def ensure_no_running_job(self, action_label: str = "mengubah pengaturan") -> None:
        """Raise JobConflictError if any job is currently queued or running."""
        if self.has_running_job() is not None:
            raise JobConflictError(
                f"Tidak dapat {action_label} saat proses terjemahan sedang berjalan."
            )

    async def register_scan(
        self,
        *,
        project_path: Path | None = None,
        zip_bytes: bytes | None = None,
        provider: AIProviderKind = "gemini",
        model_id: str | None = None,
        source_lang: str = "auto",
    ) -> WebScanSummary:
        """Inspect an unpacked MV directory or uploaded `data.zip` and register its scan."""
        self.ensure_no_running_job("memindai folder atau ZIP baru")
        if (project_path is None) == (zip_bytes is None):
            raise InputValidationError(
                "Provide exactly one of `project_path` or uploaded `zip_bytes`"
            )

        temp_dir: tempfile.TemporaryDirectory[str] | None = None
        if zip_bytes is not None:
            temp_dir = tempfile.TemporaryDirectory(
                prefix="mv-id-scan-",
                ignore_cleanup_errors=True,
            )
            root = Path(temp_dir.name)
            try:
                await _run_in_daemon_thread(safe_extract_zip, zip_bytes, root)
            except BaseException:
                temp_dir.cleanup()
                raise
        else:
            assert project_path is not None
            if not str(project_path).strip():
                raise InputValidationError("Project path must not be empty")
            root = project_path.resolve()

        resolved_model = model_id or DEFAULT_MODEL_BY_PROVIDER[provider]

        def _inspect_sync() -> tuple[
            ProjectProfile,
            ParsedProject,
            list[TranslationItem],
            CostEstimate,
            Literal["en", "ja"],
            dict[str, int],
        ]:
            prof = inspect_project(root, source_lang=source_lang)
            # Extract with "auto" so source_lang counts and mismatch detection stay unbiased.
            prs = extract_project(prof, source_lang="auto")
            itms = translation_items_from_parsed(prs)
            det_lang, det_counts = detect_project_source_lang(it.source_text for it in itms)
            if det_lang == "ja":
                itms = translation_items_from_parsed(prs, source_lang=det_lang)
            cst = estimate_translation_cost(
                itms, provider=provider, model_id=resolved_model, source_lang=det_lang
            )
            return prof, prs, itms, cst, det_lang, det_counts

        try:
            (
                profile,
                parsed,
                items,
                cost,
                detected_source_lang,
                source_lang_counts,
            ) = await _run_in_daemon_thread(_inspect_sync)
        except BaseException:
            if temp_dir is not None:
                temp_dir.cleanup()
            raise

        work_dir = resolve_game_work_dir(profile.project_root, validate=True)
        style_path = work_dir / "style_profile.yaml"
        custom_glossary_path = work_dir / "custom_glossary.yaml"
        custom_qa_rules_path = work_dir / "custom_qa_rules.yaml"
        existing_yaml: str | None = None
        if style_path.is_symlink() or style_path.is_file():
            existing_yaml = await _run_in_daemon_thread(
                read_bounded_workspace_text,
                style_path,
                profile.project_root,
                max_bytes=MAX_RULES_YAML_BYTES,
                encoding="utf-8",
                label="style_profile.yaml",
            )

        scan_id = f"scan-{uuid.uuid4().hex[:12]}"
        layout_kind = profile.data_dir.relative_to(profile.project_root).as_posix()
        protected_count = sum(1 for u in parsed.units if u.protected_logic) + len(
            parsed.logic_scan.occurrences
        )
        speaker_name_units = sum(
            1 for b in parsed.dialogue_blocks if b.speaker_name_unit_id is not None
        )
        map_files_count = sum(1 for name in profile.data_files if _MAP_FILE_RE.fullmatch(name))
        ext_info = profile.external_localization
        has_active_ext = ext_info is not None and bool(ext_info.selected_source_language)
        ext_file = ext_info.file_rel_path if has_active_ext and ext_info is not None else None
        dialogue_count = len(parsed.dialogue_blocks)
        if has_active_ext and dialogue_count == 0:
            dialogue_count = sum(1 for u in parsed.units if u.bucket == "DIALOGUE")
        self._workspaces[scan_id] = _WorkspaceEntry(
            scan_id=scan_id,
            project_root=profile.project_root,
            profile=profile,
            parsed=parsed,
            items=tuple(items),
            work_dir=work_dir,
            db_path=work_dir / "cache.db",
            style_profile_path=style_path,
            custom_glossary_path=custom_glossary_path,
            custom_qa_rules_path=custom_qa_rules_path,
            temp_dir=temp_dir,
        )
        self._workspaces.move_to_end(scan_id)
        summary = WebScanSummary(
            scan_id=scan_id,
            game_title=profile.game_title,
            engine=profile.engine,
            engine_display_name=profile.engine_display_name,
            project_root=str(profile.project_root),
            data_dir=str(profile.data_dir),
            layout_kind=layout_kind,
            translatable_units=len(items),
            dialogue_blocks=dialogue_count,
            choice_groups=len(parsed.choice_groups),
            scroll_blocks=len(parsed.scroll_blocks),
            display_names_count=len(parsed.display_names),
            map_files_count=map_files_count,
            protected_logic_count=protected_count,
            untouched_logic_total=parsed.logic_scan.untouched_english_like_total,
            speaker_name_units=speaker_name_units,
            mz_plugin_commands_skipped=parsed.logic_scan.mz_plugin_command_count,
            encrypted_asset_count=profile.encrypted_asset_count,
            active_plugins=profile.plugins.active_plugins,
            provider=provider,
            model_id=resolved_model,
            estimated_cost=cost,
            style_profile_yaml=existing_yaml,
            external_localization_file=ext_file,
            detected_source_lang=detected_source_lang,
            source_lang_counts=source_lang_counts,
        )
        self._workspaces[scan_id].summary = summary
        self._prune_terminal_jobs(keep_scan_id=scan_id)
        self._evict_old_scans(keep_scan_id=scan_id)
        return summary

    def _prune_terminal_jobs(self, *, keep_scan_id: str | None = None) -> None:
        now = time.monotonic()
        evicted_ids: list[str] = []
        with self._lifecycle_lock:
            terminal_entries: list[tuple[float, str, _ManagedJob]] = []
            for jid, job in tuple(self._jobs.items()):
                if job.snapshot.status not in _TERMINAL_STATUSES:
                    continue
                if job.task is not None and not job.task.done():
                    continue
                if job.subscribers:
                    continue
                with self._artifact_rev_lock:
                    rev_state = self._revision_registry.get(jid)
                    if rev_state is not None and rev_state.pin_counts:
                        continue
                finished_at = getattr(job, "finished_at", None)
                if finished_at is None:
                    job.finished_at = now
                    finished_at = now
                terminal_entries.append((finished_at, jid, job))

            if self.terminal_job_ttl_seconds > 0:
                cutoff = now - self.terminal_job_ttl_seconds
                remaining: list[tuple[float, str, _ManagedJob]] = []
                for finished_at, jid, _job in terminal_entries:
                    if finished_at < cutoff:
                        self._jobs.pop(jid, None)
                        evicted_ids.append(jid)
                    else:
                        remaining.append((finished_at, jid, _job))
                terminal_entries = remaining

            if len(terminal_entries) > self.max_retained_terminal_jobs:
                terminal_entries.sort(key=lambda item: item[0])
                overflow = len(terminal_entries) - self.max_retained_terminal_jobs
                for _, jid, _job in terminal_entries[:overflow]:
                    self._jobs.pop(jid, None)
                    evicted_ids.append(jid)

        if evicted_ids:
            with self._artifact_rev_lock:
                for jid in evicted_ids:
                    self._job_artifact_revs.pop(jid, None)
                    cur_rev = self._revision_registry.get(jid)
                    if cur_rev is None or not cur_rev.pin_counts:
                        self._revision_registry.pop(jid, None)
            self._evict_old_scans(keep_scan_id=keep_scan_id)

    def _evict_old_scans(self, *, keep_scan_id: str | None = None) -> None:
        evicted_temp_dirs: list[Any] = []
        with self._lifecycle_lock:
            if len(self._workspaces) > self.max_cached_scans:
                referenced_scan_ids = {job.workspace.scan_id for job in self._jobs.values()}
                for sid in list(self._workspaces):
                    if len(self._workspaces) <= self.max_cached_scans:
                        break
                    if sid == keep_scan_id or sid in referenced_scan_ids:
                        continue
                    old_ws = self._workspaces.pop(sid, None)
                    if old_ws is not None and old_ws.temp_dir is not None:
                        evicted_temp_dirs.append(old_ws.temp_dir)
                        old_ws.temp_dir = None
            live_db_keys = {_norm_db_path(ws.db_path) for ws in self._workspaces.values()} | {
                _norm_db_path(job.workspace.db_path) for job in self._jobs.values()
            }
            for db_key in list(self._db_locks):
                if db_key in live_db_keys:
                    continue
                lock = self._db_locks[db_key]
                if not lock.locked():
                    self._db_locks.pop(db_key, None)
            with self._artifact_rev_lock:
                for db_key in list(self._db_artifact_revs):
                    if db_key not in live_db_keys:
                        self._db_artifact_revs.pop(db_key, None)
        for tmp_dir in evicted_temp_dirs:
            with suppress(OSError):
                tmp_dir.cleanup()

    async def get_scan_summary(self, scan_id: str) -> WebScanSummary:
        """Return a registered WebScanSummary, refreshing any saved style profile YAML."""
        ws = self._get_workspace(scan_id)
        assert ws.summary is not None
        latest_yaml = ws.summary.style_profile_yaml
        if ws.style_profile_path.is_symlink() or ws.style_profile_path.is_file():
            latest_yaml = await _run_in_daemon_thread(
                read_bounded_workspace_text,
                ws.style_profile_path,
                ws.project_root,
                max_bytes=MAX_RULES_YAML_BYTES,
                encoding="utf-8",
                label="style_profile.yaml",
            )
        return ws.summary.model_copy(update={"style_profile_yaml": latest_yaml})

    def list_jobs(self) -> list[JobSnapshot]:
        """Return snapshots ordered from most recently created to oldest."""
        return [
            self.get_snapshot(job.snapshot.job_id) for job in reversed(list(self._jobs.values()))
        ]

    async def estimate_cost(
        self,
        *,
        scan_id: str,
        mode: TranslationMode = "ai",
        provider: AIProviderKind = "gemini",
        model_id: str | None = None,
        billing_tier: BillingTier = "free",
        base_url: str | None = None,
        source_lang: Literal["auto", "en", "ja"] = "auto",
    ) -> CostEstimate:
        """Re-compute AI cost estimate cleanly for any selected mode/provider/model preset."""
        ws = self._get_workspace(scan_id)
        resolved_model = model_id or DEFAULT_MODEL_BY_PROVIDER[provider]
        resolved_lang = (
            source_lang
            if source_lang in ("en", "ja")
            else _resolve_detected_source_lang(ws.summary)
        )
        return await _run_in_daemon_thread(
            estimate_translation_cost,
            ws.items,
            provider=provider,
            model_id=resolved_model,
            mode=mode,
            billing_tier=billing_tier,
            base_url=base_url,
            source_lang=resolved_lang,
        )

    def _build_ai_config(
        self,
        provider: AIProviderKind,
        model_id: str | None,
        base_url: str | None,
        billing_tier: BillingTier = "free",
        temperature: float | None = None,
        extra_params: Mapping[str, Any] | None = None,
    ) -> AIProviderConfig:
        resolved_model = model_id or DEFAULT_MODEL_BY_PROVIDER[provider]
        clean_base_url = (
            (base_url.strip() or None)
            if base_url is not None and provider in ("ollama", "openai_compat")
            else None
        )
        keys = tuple(self.credential_store.get_keys(provider))
        if provider_requires_api_key(provider, clean_base_url) and not keys:
            raise MissingCredentialError(f"Missing API key credentials for provider '{provider}'")
        return AIProviderConfig(
            provider=provider,
            model_id=resolved_model,
            api_key=keys[0] if keys else None,
            api_keys=keys,
            base_url=clean_base_url,
            billing_tier=billing_tier,
            temperature=0.2 if temperature is None else temperature,
            extra_params=dict(extra_params or {}),
        )

    async def run_profiler(
        self,
        *,
        scan_id: str,
        provider: AIProviderKind = "gemini",
        model_id: str | None = None,
        base_url: str | None = None,
        billing_tier: BillingTier = "free",
        temperature: float | None = None,
        extra_params: Mapping[str, Any] | None = None,
        source_lang: str | None = None,
    ) -> GameStyleProfile:
        """Run Stage 1 Auto-Profiler for a scanned workspace and persist `style_profile.yaml`."""
        self.ensure_no_running_job("menjalankan analisis gaya bahasa")
        ws = self._get_workspace(scan_id)
        ai_cfg = self._build_ai_config(
            provider,
            model_id,
            base_url,
            billing_tier=billing_tier,
            temperature=temperature,
            extra_params=extra_params,
        )
        detected_lang = (
            source_lang
            if source_lang in ("en", "ja")
            else _resolve_detected_source_lang(ws.summary)
        )
        profiler = GameStyleProfiler(ai_cfg, transport=self.transport, source_lang=detected_lang)
        profile = await profiler.profile_project(ws.parsed)

        if self.is_shutting_down:
            raise JobConflictError("Server sedang dimatikan.")
        self.ensure_no_running_job("menyimpan profil gaya bahasa")

        def _save_sync() -> None:
            assert_safe_workspace_path(
                ws.style_profile_path,
                ws.project_root,
                label="style_profile.yaml",
            )
            ws.style_profile_path.parent.mkdir(parents=True, exist_ok=True)
            profile.save_yaml(ws.style_profile_path)

        await _run_in_daemon_thread(_save_sync)
        return profile

    async def start_job(
        self,
        *,
        scan_id: str,
        mode: TranslationMode,
        free_engine: FreeEngineKind = "google_free",
        register: RegisterKind | None = None,
        provider: AIProviderKind = "gemini",
        model_id: str | None = None,
        base_url: str | None = None,
        billing_tier: BillingTier = "free",
        temperature: float | None = None,
        extra_params: Mapping[str, Any] | None = None,
        fallback_chain: Sequence[FallbackProviderEntry] = (),
        profile_yaml: str | None = None,
        custom_glossary_yaml: str | None = None,
        custom_qa_rules_yaml: str | None = None,
        source_lang: str = "auto",
        jp_entity_mode: str = "default",
        auto_repair: bool = True,
        layout_profile: LayoutProfile = "default",
        save_safe: bool = False,
        sfx_mode: SfxMode | None = None,
    ) -> JobSnapshot:
        """Register a non-blocking job in `preparing` phase and launch its daemon worker."""
        if self.is_shutting_down:
            raise JobConflictError("Server sedang dimatikan.")
        self.ensure_no_running_job("memulai terjemahan baru")
        ws = self._get_workspace(scan_id)
        if self.has_active_job_for_db(ws.db_path):
            raise JobConflictError(
                "Masih ada proses terjemahan yang dijeda untuk game ini. "
                "Lanjutkan atau batalkan proses tersebut terlebih dahulu."
            )
        loop = asyncio.get_running_loop()
        self._loop = loop

        normalized_chain = list(fallback_chain)
        from lokarpg.core.models import MAX_FALLBACK_CHAIN

        if len(normalized_chain) > MAX_FALLBACK_CHAIN:
            raise InputValidationError(
                f"Maksimal {MAX_FALLBACK_CHAIN} penyedia cadangan dalam rantai failover."
            )
        eff_temperature = 0.2 if temperature is None else float(temperature)
        eff_extra_params = dict(extra_params or {})
        if profile_yaml is not None and len(profile_yaml.encode("utf-8")) > MAX_RULES_YAML_BYTES:
            raise InputValidationError("Style profile YAML exceeds 512 KB limit")
        if (
            custom_glossary_yaml is not None
            and len(custom_glossary_yaml.encode("utf-8")) > MAX_RULES_YAML_BYTES
        ):
            raise InputValidationError("Custom glossary YAML exceeds 512 KB limit")
        if (
            custom_qa_rules_yaml is not None
            and len(custom_qa_rules_yaml.encode("utf-8")) > MAX_RULES_YAML_BYTES
        ):
            raise InputValidationError("Custom QA rules YAML exceeds 512 KB limit")

        raw_detected_lang = ws.summary.detected_source_lang if ws.summary is not None else "en"
        source_lang_counts = dict(ws.summary.source_lang_counts) if ws.summary is not None else {}
        detected_source_lang = _resolve_detected_source_lang(ws.summary)
        resolved_source_lang = (
            detected_source_lang
            if source_lang == "auto"
            else (source_lang if source_lang in ("en", "ja") else "en")
        )
        # Keep explicit user overrides allowed; record mismatch warnings in job telemetry.
        lang_mismatch = evaluate_source_lang_mismatch(
            resolved_source_lang, raw_detected_lang, source_lang_counts
        )

        def _prepare_sync() -> tuple[
            AIProviderKind,
            str,
            str,
            list[FallbackProviderEntry],
            GameStyleProfile | None,
            bool,
            dict[str, GlossaryTerm] | None,
            str | None,
            bool,
            CustomQARules | None,
            str | None,
            bool,
            int,
            int,
        ]:
            local_chain = list(normalized_chain)
            if mode == "free":
                if free_engine == "chrome_builtin":
                    loc_model = "chrome-translator-api"
                    loc_provider_label = "chrome_builtin"
                else:
                    loc_model = "clients5+gtx"
                    loc_provider_label = "google_free"
                loc_provider: AIProviderKind = "gemini"
                local_chain = []
            else:
                ai_cfg = self._build_ai_config(
                    provider,
                    model_id,
                    base_url,
                    billing_tier=billing_tier,
                    temperature=eff_temperature,
                    extra_params=eff_extra_params,
                )
                for fb in local_chain:
                    self._build_ai_config(
                        fb.provider,
                        fb.model_id,
                        fb.base_url,
                        billing_tier=fb.billing_tier,
                        temperature=eff_temperature,
                        extra_params=eff_extra_params,
                    )
                loc_model = ai_cfg.model_id
                loc_provider = provider
                loc_provider_label = provider

            loc_profile: GameStyleProfile | None = None
            loc_persist_profile = False
            if profile_yaml is not None and profile_yaml.strip():
                try:
                    loc_profile = GameStyleProfile.from_yaml(profile_yaml)
                except (yaml.YAMLError, ValueError, TypeError) as exc:
                    raise InputValidationError(f"Invalid GameStyleProfile YAML: {exc}") from exc
                if sfx_mode is not None:
                    loc_profile = loc_profile.model_copy(update={"sfx_mode": sfx_mode})
                loc_persist_profile = True

            loc_glossary: dict[str, GlossaryTerm] | None = None
            loc_persist_glossary: str | None = None
            loc_clear_glossary = False
            if custom_glossary_yaml is not None:
                if custom_glossary_yaml.strip():
                    try:
                        loc_glossary = parse_custom_glossary_text(custom_glossary_yaml)
                    except (ValueError, TypeError) as exc:
                        raise InputValidationError(f"Invalid custom glossary YAML: {exc}") from exc
                    loc_persist_glossary = custom_glossary_yaml
                else:
                    loc_clear_glossary = True

            loc_qa_rules: CustomQARules | None = None
            loc_persist_qa_rules: str | None = None
            loc_clear_qa_rules = False
            if custom_qa_rules_yaml is not None:
                if custom_qa_rules_yaml.strip():
                    try:
                        loc_qa_rules = parse_custom_qa_rules_text(custom_qa_rules_yaml)
                    except (ValueError, TypeError) as exc:
                        raise InputValidationError(f"Invalid custom QA rules YAML: {exc}") from exc
                    loc_persist_qa_rules = custom_qa_rules_yaml
                else:
                    loc_clear_qa_rules = True

            loc_ai_units, loc_free_units = _count_route_units(
                ws.items,
                mode,
                custom_tags=ws.profile.plugins.custom_text_macros,
                source_lang=resolved_source_lang,
            )
            return (
                loc_provider,
                loc_provider_label,
                loc_model,
                local_chain,
                loc_profile,
                loc_persist_profile,
                loc_glossary,
                loc_persist_glossary,
                loc_clear_glossary,
                loc_qa_rules,
                loc_persist_qa_rules,
                loc_clear_qa_rules,
                loc_ai_units,
                loc_free_units,
            )

        (
            eff_provider,
            eff_provider_label,
            resolved_model,
            normalized_chain,
            parsed_profile,
            persist_style_profile,
            parsed_custom_glossary,
            persist_glossary_yaml,
            clear_custom_glossary,
            parsed_custom_qa_rules,
            persist_qa_rules_yaml,
            clear_custom_qa_rules,
            ai_units,
            free_units,
        ) = await asyncio.to_thread(_prepare_sync)

        # Serialize DB registration against concurrent mutators via Level-1 db_lock.
        async with self._get_db_lock(ws.db_path):
            # Re-check conflicts and register the queued job atomically under `_lifecycle_lock`.
            with self._lifecycle_lock:
                if self.is_shutting_down:
                    raise JobConflictError("Server sedang dimatikan.")
                self.ensure_no_running_job("memulai terjemahan baru")
                if self.has_active_job_for_db(ws.db_path):
                    raise JobConflictError(
                        "Masih ada proses terjemahan yang dijeda untuk game ini. "
                        "Lanjutkan atau batalkan proses tersebut terlebih dahulu."
                    )
                job_id = f"job-{uuid.uuid4().hex[:12]}"
                worker = _DaemonJobWorker(f"lokarpg-worker-{job_id}")
                snapshot = JobSnapshot(
                    job_id=job_id,
                    scan_id=scan_id,
                    mode=mode,
                    free_engine=free_engine,
                    provider=eff_provider_label,
                    model_id=resolved_model,
                    billing_tier=billing_tier,
                    fallback_chain_remaining=len(normalized_chain),
                    style_register=register,
                    status="queued",
                    total_units=len(ws.items),
                    ai_units=ai_units,
                    free_units=free_units,
                    phase="preparing",
                    phase_detail=_PREPARING_PHASE_DETAIL,
                    progress_percent=0,
                    external_localization_file=(
                        ws.profile.external_localization.file_rel_path
                        if ws.profile.external_localization is not None
                        and ws.profile.external_localization.selected_source_language
                        else None
                    ),
                    detected_source_lang=detected_source_lang,
                    source_lang=source_lang,
                    resolved_source_lang=resolved_source_lang,
                    source_lang_counts=source_lang_counts,
                )
                job = _ManagedJob(
                    workspace=ws,
                    snapshot=snapshot,
                    mode=mode,
                    provider=eff_provider,
                    model_id=resolved_model,
                    register=register,
                    base_url=base_url,
                    style_profile=parsed_profile,
                    artifact_dir=ws.work_dir / "web_exports" / job_id,
                    free_engine=free_engine,
                    billing_tier=billing_tier,
                    temperature=eff_temperature,
                    extra_params=eff_extra_params,
                    fallback_chain=normalized_chain,
                    persist_style_profile=persist_style_profile,
                    custom_glossary=parsed_custom_glossary,
                    custom_qa_rules=parsed_custom_qa_rules,
                    custom_glossary_yaml=persist_glossary_yaml,
                    custom_qa_rules_yaml=persist_qa_rules_yaml,
                    custom_glossary_clear=clear_custom_glossary,
                    custom_qa_rules_clear=clear_custom_qa_rules,
                    source_lang=source_lang,
                    resolved_source_lang=resolved_source_lang,
                    jp_entity_mode=jp_entity_mode,
                    auto_repair=auto_repair,
                    layout_profile=layout_profile,
                    save_safe=save_safe,
                    sfx_mode=sfx_mode,
                    worker=worker,
                    worker_thread=worker.thread,
                    loop=loop,
                )
                job.pause_event.set()
                mismatch_level = str(lang_mismatch.get("level", "ok"))
                if mismatch_level in ("strong_mismatch", "unsupported_script"):
                    if mismatch_level == "unsupported_script":
                        warn_msg = (
                            f"Peringatan bahasa sumber: skrip dominan '{raw_detected_lang}' "
                            f"belum didukung penuh (dipakai: {resolved_source_lang.upper()})."
                        )
                    else:
                        suggested = str(lang_mismatch.get("suggested_lang") or raw_detected_lang)
                        warn_msg = (
                            f"Peringatan bahasa sumber: pilihan {resolved_source_lang.upper()} "
                            f"tidak cocok dengan teks dominan {suggested.upper()}."
                        )
                    self._append_job_event(job, warn_msg, level="warn")
                self._jobs[job_id] = job
                try:
                    worker.start()
                    job.task = asyncio.create_task(self._run_job(job), name=f"mv-id-{job_id}")
                except BaseException:
                    self._jobs.pop(job_id, None)
                    worker.stop()
                    raise
                initial_snapshot = job.snapshot
        self._prune_terminal_jobs(keep_scan_id=scan_id)
        return initial_snapshot

    async def _run_job_sync(
        self,
        job: _ManagedJob,
        fn: Callable[..., Any],
        /,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        t0 = time.monotonic()
        try:
            if job.worker is not None:
                return await job.worker.run(fn, *args, **kwargs)
            return await _run_in_daemon_thread(fn, *args, **kwargs)
        finally:
            job.telemetry.local_cpu_db_seconds += max(0.0, time.monotonic() - t0)

    async def _await_pause_gate(self, job: _ManagedJob, cache: TranslationCache) -> bool:
        """Pause cleanly between chunks; return True if cancelled before next chunk."""
        if self._should_abort_job(job):
            return True
        if not job.pause_event.is_set():
            await self._run_job_sync(job, cache.update_job_status, job.snapshot.job_id, "paused")
            self._mark_job_paused(job, "user")
            await job.pause_event.wait()
            if self._should_abort_job(job):
                return True
            try:
                await self._run_job_sync(
                    job, cache.update_job_status, job.snapshot.job_id, "running"
                )
            except BaseException:
                with self._lifecycle_lock:
                    if job.snapshot.status == "running" and not self._should_abort_job(job):
                        job.pause_event.clear()
                        self._update_snapshot(job, status="paused", pause_reason="user")
                raise
            self._mark_job_resumed(job)
        return self._should_abort_job(job)

    async def _await_cancellable(self, job: _ManagedJob, coro: Awaitable[Any]) -> Any:
        """Race an async translation/profiler call against `cancel_event`."""
        if self._should_abort_job(job):
            if inspect.iscoroutine(coro):
                coro.close()
            raise _JobCancelledError("Job cancelled or server shutting down")
        work_task = asyncio.ensure_future(coro)
        cancel_task = asyncio.create_task(job.cancel_event.wait())
        try:
            done, _ = await asyncio.wait(
                {work_task, cancel_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if cancel_task in done or self._should_abort_job(job):
                if not work_task.done():
                    work_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await work_task
                raise _JobCancelledError("Job cancelled or server shutting down")
            return work_task.result()
        finally:
            if not cancel_task.done():
                cancel_task.cancel()
                with suppress(asyncio.CancelledError):
                    await cancel_task
            if not work_task.done():
                work_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await work_task

    async def _sync_partial_chunk_progress(
        self,
        job: _ManagedJob,
        cache: TranslationCache,
        chunk: Sequence[TranslationItem],
        key_for_item: Mapping[str, str],
    ) -> tuple[int, int, int, int]:
        """Flush cached entries from an interrupted chunk into `job_unit_progress`."""
        job_id = job.snapshot.job_id
        prog_map = await self._run_job_sync(job, cache.get_unit_progress_map, job_id)
        lookup_keys = [key_for_item[it.unit_id] for it in chunk if it.unit_id in key_for_item]
        cached_map = (
            await self._run_job_sync(job, cache.get_translations_batch, lookup_keys)
            if lookup_keys
            else {}
        )
        updates: list[UnitProgressRecord] = []
        for it in chunk:
            existing = prog_map.get(it.unit_id)
            if existing is not None and existing.status != "pending":
                continue
            item_key = key_for_item.get(it.unit_id)
            if item_key is None:
                continue
            is_noise = normalize_for_translation(
                it.source_text,
                bucket=it.bucket,
                custom_tags=job.workspace.profile.plugins.custom_text_macros,
                source_lang=job.resolved_source_lang,
            ).skip_translation
            if is_noise:
                updates.append(
                    UnitProgressRecord(
                        job_id=job_id,
                        unit_id=it.unit_id,
                        file_name=it.file_name,
                        cache_key=item_key,
                        status="skipped",
                        error_detail="skip_translation",
                    )
                )
            elif item_key in cached_map:
                updates.append(
                    UnitProgressRecord(
                        job_id=job_id,
                        unit_id=it.unit_id,
                        file_name=it.file_name,
                        cache_key=item_key,
                        status="translated",
                        error_detail=None,
                    )
                )

        if updates:
            await self._run_job_sync(job, cache.mark_unit_progress, updates)

        all_prog = await self._run_job_sync(job, cache.list_job_progress, job_id)
        translated = sum(1 for r in all_prog if r.status == "translated")
        quarantined = sum(1 for r in all_prog if r.status == "quarantined")
        skipped = sum(1 for r in all_prog if r.status == "skipped")
        completed = translated + quarantined + skipped
        total_count = job.snapshot.total_units
        self._update_snapshot(
            job,
            event_name="progress",
            completed_units=completed,
            translated_units=translated,
            quarantined_units=quarantined,
            skipped_units=skipped,
            progress_percent=_compute_progress_pct(completed, total_count),
        )
        return completed, translated, quarantined, skipped

    @staticmethod
    def _invoke_ai_translate_batch(
        ai_tr: AITranslator,
        chunk: Sequence[TranslationItem],
        *,
        context_items: Sequence[TranslationItem],
        on_subbatch_done: Callable[[int, str | None], Awaitable[None] | None] | None = None,
    ) -> Awaitable[Any]:
        if (
            on_subbatch_done is not None
            and "on_subbatch_done" in inspect.signature(ai_tr.translate_batch).parameters
        ):
            return ai_tr.translate_batch(
                chunk,
                context_items=context_items,
                on_subbatch_done=on_subbatch_done,
            )
        return ai_tr.translate_batch(chunk, context_items=context_items)

    def _emit_translating_progress(
        self,
        job: _ManagedJob,
        state: _JobProgressState,
        *,
        current_file: str | None = None,
        phase_detail: str | None = None,
    ) -> None:
        total_count = job.snapshot.total_units
        in_flight = max(0, state.in_flight_ai_completed)
        display_completed = min(total_count, state.completed + in_flight)
        display_translated = min(total_count, state.translated + in_flight)
        pct = _compute_progress_pct(display_completed, total_count)
        is_done = state.completed >= total_count and in_flight == 0
        phase_code = "finalizing" if is_done else "translating"
        default_msg = (
            "Penerjemahan unit selesai — menyiapkan penyusunan patch..."
            if is_done
            else "Menerjemahkan unit dialog..."
        )
        phase_msg = phase_detail if (phase_detail is not None and not is_done) else default_msg
        changes: dict[str, Any] = {
            "completed_units": display_completed,
            "translated_units": display_translated,
            "quarantined_units": state.quarantined,
            "skipped_units": state.skipped,
            "cache_hits": state.cache_hits,
            "retries": state.retries,
            "phase": phase_code,
            "phase_detail": phase_msg,
            "progress_percent": pct,
        }
        if current_file is not None:
            changes["current_file"] = current_file
        self._update_snapshot(job, event_name="progress", **changes)

    async def _mark_cancelled(self, job: _ManagedJob, cache: TranslationCache) -> None:
        await self._run_job_sync(job, cache.update_job_status, job.snapshot.job_id, "cancelled")
        self._update_snapshot(job, status="cancelled", phase="cancelled", phase_detail="")

    def _hybrid_workers_stopping(self, job: _ManagedJob, sync: _HybridBatchSync) -> bool:
        return (
            self._should_abort_job(job)
            or not job.pause_event.is_set()
            or job.backend_dirty
            or sync.stop_event.is_set()
        )

    def _try_advance_fallback(self, job: _ManagedJob, exc: BaseException) -> bool:
        """Switch to next configured fallback provider if eligible; return True if switched."""
        if not job.fallback_chain or not _is_failover_eligible(exc):
            return False
        next_fb = job.fallback_chain.pop(0)
        next_cfg = self._build_ai_config(
            next_fb.provider,
            next_fb.model_id,
            next_fb.base_url,
            billing_tier=next_fb.billing_tier,
            temperature=job.temperature,
            extra_params=job.extra_params,
        )
        old_provider = job.provider
        job.provider = next_cfg.provider
        job.model_id = next_cfg.model_id
        job.base_url = next_fb.base_url
        job.billing_tier = next_fb.billing_tier
        job.backend_dirty = True
        self._append_job_event(
            job,
            f"Failover otomatis dari {old_provider} ke {next_cfg.provider} ({next_cfg.model_id})",
            level="warn",
        )
        self._update_snapshot(
            job,
            provider=next_cfg.provider,
            model_id=next_cfg.model_id,
            billing_tier=next_fb.billing_tier,
            fallback_chain_remaining=len(job.fallback_chain),
            retries=job.snapshot.retries + 1,
            phase_detail=f"Failover ke {next_cfg.provider} ({next_cfg.model_id})...",
        )
        return True

    async def _record_hybrid_pause_exc(
        self,
        sync: _HybridBatchSync,
        exc: BaseException,
        *,
        allow_breaker_failover: bool = False,
        from_free_bridge: bool = False,
    ) -> None:
        reason = _classify_pause_reason(exc)
        if reason is None and not (allow_breaker_failover and _is_failover_eligible(exc)):
            sync.stop_event.set()
            raise exc
        async with sync.progress_lock:
            if sync.pause_exc is None:
                sync.pause_exc = (exc, reason or "quota_rpd")
                sync.pause_from_free_bridge = from_free_bridge
        sync.stop_event.set()

    async def _commit_hybrid_chunk(
        self,
        job: _ManagedJob,
        cache: TranslationCache,
        state: _JobProgressState,
        sync: _HybridBatchSync,
        target_chunk: list[TranslationItem],
        chunk_results: Mapping[str, TranslatedItemResult],
        key_for_item: dict[str, str],
        *,
        d_cache_hits: int,
        d_retries: int,
        is_free: bool,
        d_instant_hits: int | None = None,
        remaining_active: list[TranslationItem] | None = None,
        key_updates: Mapping[str, str] | None = None,
    ) -> None:
        async with sync.progress_lock:
            if key_updates:
                key_for_item.update(key_updates)
            if is_free:
                state.active_free_chunk = remaining_active
            else:
                state.active_ai_chunk = remaining_active
                state.in_flight_ai_completed = 0
            updates: list[UnitProgressRecord] = []
            d_tr = 0
            d_qa = 0
            d_sk = 0
            if target_chunk:
                updates, d_tr, d_qa, d_sk = _build_progress_updates(
                    job.snapshot.job_id,
                    target_chunk,
                    chunk_results,
                    key_for_item,
                    custom_tags=job.workspace.profile.plugins.custom_text_macros,
                    source_lang=job.resolved_source_lang,
                )
        if target_chunk:
            await self._run_job_sync(job, cache.mark_unit_progress, updates)
        async with sync.progress_lock:
            state.cache_hits += d_cache_hits
            state.retries += d_retries
            if target_chunk:
                state.translated += d_tr
                state.quarantined += d_qa
                state.skipped += d_sk
                state.completed += len(updates)
                done_ids = {it.unit_id for it in target_chunk}
                state.pending_units = [
                    it for it in state.pending_units if it.unit_id not in done_ids
                ]
                lane: Literal["free", "ai"] = "free" if is_free else "ai"
                self._record_lane_chunk_progress(
                    job,
                    lane,
                    d_non_skip=d_tr + d_qa,
                    d_cache_hits=d_cache_hits,
                    d_instant_hits=d_instant_hits,
                )
                cur_file = target_chunk[-1].file_name
                if d_qa > 0 or d_retries > 0 or (d_cache_hits > 0 and d_tr == d_cache_hits):
                    lane_label = "Gratis" if is_free else "AI"
                    ev_level: Literal["info", "warn"] = (
                        "warn" if (d_qa > 0 or d_retries > 0) else "info"
                    )
                    self._append_job_event(
                        job,
                        f"Jalur {lane_label} ({cur_file}): {d_tr} ok, {d_cache_hits} cache hit, "
                        f"{d_qa} karantina, {d_retries} retry",
                        level=ev_level,
                        category="chunk",
                    )
                self._emit_translating_progress(
                    job,
                    state,
                    current_file=cur_file,
                )

    async def _hybrid_free_worker(
        self,
        job: _ManagedJob,
        cache: TranslationCache,
        free_tr: BaseFreeTranslator,
        chunks: list[list[TranslationItem]],
        state: _JobProgressState,
        sync: _HybridBatchSync,
        key_for_item: dict[str, str],
    ) -> None:
        free_breaker = getattr(free_tr, "circuit_breaker", None)
        for chunk in chunks:
            if self._hybrid_workers_stopping(job, sync):
                break
            if free_breaker is not None and free_breaker.state == "open":
                if state.cooldown_waits_used < state.max_cooldown_waits:
                    state.cooldown_waits_used += 1
                    if await self._wait_for_breaker_cooldown(
                        job, free_tr, cache, stop_event=sync.stop_event
                    ):
                        if self._should_abort_job(job):
                            raise _JobCancelledError("Job cancelled or server shutting down")
                        break
                else:
                    await self._record_hybrid_pause_exc(
                        sync,
                        CircuitBreakerOpenError(free_breaker.remaining_cooldown_seconds()),
                        from_free_bridge=isinstance(
                            free_tr,
                            (BaseFreeTranslator, FreeGoogleTranslator, ChromeBridgeTranslator),
                        ),
                    )
                    return
            if self._hybrid_workers_stopping(job, sync):
                break

            async with sync.progress_lock:
                state.active_free_chunk = chunk
            extra_retries = 0
            while True:
                try:
                    chunk_res = await self._await_cancellable(job, free_tr.translate_batch(chunk))
                    break
                except (
                    PauseableBackendError,
                    TranslationBackendError,
                    CircuitBreakerOpenError,
                ) as exc:
                    if (
                        isinstance(exc, CircuitBreakerOpenError)
                        and free_breaker is not None
                        and state.cooldown_waits_used < state.max_cooldown_waits
                        and not self._hybrid_workers_stopping(job, sync)
                    ):
                        state.cooldown_waits_used += 1
                        extra_retries += 1
                        interrupted = await self._wait_for_breaker_cooldown(
                            job, free_tr, cache, stop_event=sync.stop_event
                        )
                        if self._should_abort_job(job):
                            raise _JobCancelledError(
                                "Job cancelled or server shutting down"
                            ) from exc
                        if interrupted or self._hybrid_workers_stopping(job, sync):
                            return
                        continue
                    await self._record_hybrid_pause_exc(
                        sync,
                        exc,
                        from_free_bridge=isinstance(
                            free_tr,
                            (BaseFreeTranslator, FreeGoogleTranslator, ChromeBridgeTranslator),
                        ),
                    )
                    return

            merged = {r.unit_id: r for r in chunk_res.results}
            d_hits = chunk_res.stats.get("cache_hits", 0)
            d_instant = _extract_instant_hits(chunk_res.stats)
            d_retries = extra_retries + _extract_retry_count(chunk_res.stats)
            deferred_ids: set[str] = set()

            if (
                free_breaker is not None
                and free_breaker.state == "open"
                and state.cooldown_waits_used < state.max_cooldown_waits
            ):
                item_map = {it.unit_id: it for it in chunk}
                retry_items = [
                    item_map[res.unit_id]
                    for res in merged.values()
                    if res.quarantined
                    and not normalize_for_translation(
                        item_map[res.unit_id].source_text,
                        bucket=item_map[res.unit_id].bucket,
                        custom_tags=job.workspace.profile.plugins.custom_text_macros,
                        source_lang=job.resolved_source_lang,
                    ).skip_translation
                ]
                if retry_items:
                    if self._hybrid_workers_stopping(job, sync):
                        deferred_ids = {it.unit_id for it in retry_items}
                    else:
                        state.cooldown_waits_used += 1
                        interrupted = await self._wait_for_breaker_cooldown(
                            job, free_tr, cache, stop_event=sync.stop_event
                        )
                        if self._should_abort_job(job):
                            raise _JobCancelledError("Job cancelled or server shutting down")
                        if interrupted or self._hybrid_workers_stopping(job, sync):
                            deferred_ids = {it.unit_id for it in retry_items}
                        else:
                            try:
                                retry_res = await self._await_cancellable(
                                    job, free_tr.translate_batch(retry_items)
                                )
                            except (
                                PauseableBackendError,
                                TranslationBackendError,
                                CircuitBreakerOpenError,
                            ) as exc:
                                await self._record_hybrid_pause_exc(
                                    sync,
                                    exc,
                                    from_free_bridge=isinstance(
                                        free_tr,
                                        (
                                            BaseFreeTranslator,
                                            FreeGoogleTranslator,
                                            ChromeBridgeTranslator,
                                        ),
                                    ),
                                )
                                return
                            d_hits += retry_res.stats.get("cache_hits", 0)
                            d_instant += _extract_instant_hits(retry_res.stats)
                            d_retries += 1 + _extract_retry_count(retry_res.stats)
                            for r_res in retry_res.results:
                                merged[r_res.unit_id] = r_res

            if deferred_ids:
                commit_items = [it for it in chunk if it.unit_id not in deferred_ids]
                rem_items = [it for it in chunk if it.unit_id in deferred_ids]
                await self._commit_hybrid_chunk(
                    job,
                    cache,
                    state,
                    sync,
                    commit_items,
                    merged,
                    key_for_item,
                    d_cache_hits=d_hits,
                    d_retries=d_retries,
                    is_free=True,
                    d_instant_hits=d_instant,
                    remaining_active=rem_items,
                )
                break

            await self._commit_hybrid_chunk(
                job,
                cache,
                state,
                sync,
                chunk,
                merged,
                key_for_item,
                d_cache_hits=d_hits,
                d_retries=d_retries,
                is_free=True,
                d_instant_hits=d_instant,
            )
        if not self._hybrid_workers_stopping(job, sync):
            async with sync.progress_lock:
                job.telemetry.lane_rates["free"].remaining = 0
                job.telemetry.phases["free_translate"].finish(time.monotonic(), "done", "Selesai")
                self._append_job_event(job, "Jalur Gratis selesai")
                self._emit_translating_progress(job, state)

    async def _hybrid_ai_worker(
        self,
        job: _ManagedJob,
        cache: TranslationCache,
        ai_tr: AITranslator,
        chunks: list[list[TranslationItem]],
        context_items: Sequence[TranslationItem],
        state: _JobProgressState,
        sync: _HybridBatchSync,
        key_for_item: dict[str, str],
        *,
        free_tr: BaseFreeTranslator | None = None,
    ) -> None:
        for chunk in chunks:
            if self._hybrid_workers_stopping(job, sync):
                break
            in_flight_reported = 0

            async def _on_subbatch_done(
                delta: int,
                current_file: str | None,
                *,
                _chunk_len: int = len(chunk),
            ) -> None:
                nonlocal in_flight_reported
                if delta <= 0 or self._hybrid_workers_stopping(job, sync):
                    return
                async with sync.progress_lock:
                    if self._hybrid_workers_stopping(job, sync):
                        return
                    allowed = min(delta, max(0, _chunk_len - in_flight_reported))
                    if allowed <= 0:
                        return
                    in_flight_reported += allowed
                    state.in_flight_ai_completed = in_flight_reported
                    self._emit_translating_progress(job, state, current_file=current_file)

            async with sync.progress_lock:
                state.active_ai_chunk = chunk
                state.in_flight_ai_completed = 0
            try:
                chunk_res = await self._await_cancellable(
                    job,
                    self._invoke_ai_translate_batch(
                        ai_tr,
                        chunk,
                        context_items=context_items,
                        on_subbatch_done=_on_subbatch_done,
                    ),
                )
            except (PauseableBackendError, TranslationBackendError, CircuitBreakerOpenError) as exc:
                async with sync.progress_lock:
                    state.in_flight_ai_completed = 0
                await self._record_hybrid_pause_exc(
                    sync, exc, allow_breaker_failover=bool(job.fallback_chain)
                )
                return
            except BaseException:
                state.in_flight_ai_completed = 0
                raise

            chunk_results = {r.unit_id: r for r in chunk_res.results}
            key_updates: dict[str, str] = {}
            quarantined_fb = [
                it
                for it in chunk
                if it.bucket in ("BATTLE_LOG", "DIALOGUE")
                and (ai_r := chunk_results.get(it.unit_id)) is not None
                and (ai_r.quarantined or not ai_r.translated_text.strip())
            ]
            if (
                quarantined_fb
                and free_tr is not None
                and not self._hybrid_workers_stopping(job, sync)
            ):
                free_shield_mode = (
                    "free_plain" if isinstance(free_tr, ChromeBridgeTranslator) else "free_html"
                )
                try:
                    fb_batch = await self._await_cancellable(
                        job,
                        free_tr.translate_batch(quarantined_fb),
                    )
                except (asyncio.CancelledError, _JobCancelledError):
                    raise
                except Exception as exc:  # noqa: BLE001
                    logger.debug(
                        "Hybrid AI->Free fallback failed for job %s: %s",
                        job.snapshot.job_id,
                        exc,
                    )
                    self._append_job_event(
                        job,
                        f"Fallback AI->Gratis ({chunk[-1].file_name}) gagal: {exc}",
                        level="warn",
                        category="fallback",
                    )
                    fb_batch = None
                if fb_batch is not None:
                    fb_map = {r.unit_id: r for r in fb_batch.results}
                    rescued = 0
                    for it in quarantined_fb:
                        fb_res = fb_map.get(it.unit_id)
                        if (
                            fb_res is not None
                            and not fb_res.quarantined
                            and fb_res.translated_text.strip()
                        ):
                            chunk_results[it.unit_id] = fb_res
                            key_updates[it.unit_id] = free_tr._build_key(it, free_shield_mode)
                            rescued += 1
                    if rescued > 0:
                        self._append_job_event(
                            job,
                            f"Fallback AI->Gratis ({chunk[-1].file_name}): "
                            f"{rescued}/{len(quarantined_fb)} unit diselamatkan",
                            level="warn",
                            category="fallback",
                        )

            await self._commit_hybrid_chunk(
                job,
                cache,
                state,
                sync,
                chunk,
                chunk_results,
                key_for_item,
                d_cache_hits=chunk_res.stats.get("cache_hits", 0),
                d_retries=_extract_retry_count(chunk_res.stats),
                is_free=False,
                d_instant_hits=_extract_instant_hits(chunk_res.stats),
                key_updates=key_updates or None,
            )
        if not self._hybrid_workers_stopping(job, sync):
            async with sync.progress_lock:
                job.telemetry.lane_rates["ai"].remaining = 0
                job.telemetry.phases["ai_translate"].finish(time.monotonic(), "done", "Selesai")
                self._append_job_event(job, "Jalur AI selesai")
                self._emit_translating_progress(job, state)

    async def _run_sequential_loop(
        self,
        job: _ManagedJob,
        cache: TranslationCache,
        items: Sequence[TranslationItem],
        state: _JobProgressState,
        key_for_item: dict[str, str],
        free_tr: BaseFreeTranslator | None,
        ai_tr: AITranslator | None,
        pause_on_error: Callable[[BaseException, PauseReason], Awaitable[bool]],
    ) -> Literal["done", "rebuild", "cancelled"]:
        job_id = job.snapshot.job_id
        free_breaker = getattr(free_tr, "circuit_breaker", None) if free_tr is not None else None
        ai_chunk_limit = (
            recommended_batch_sizing(
                ai_tr.config,
                source_lang=job.resolved_source_lang,
            ).ai_chunk_items
            if job.mode == "ai" and ai_tr is not None
            else 160
        )
        chunks = _chunk_translation_items(state.pending_units, max_chunk_items=ai_chunk_limit)

        for chunk in chunks:
            if await self._await_pause_gate(job, cache):
                await self._mark_cancelled(job, cache)
                return "cancelled"
            if job.backend_dirty:
                return "rebuild"

            if free_tr is not None and free_breaker is not None and free_breaker.state == "open":
                if state.cooldown_waits_used < state.max_cooldown_waits:
                    state.cooldown_waits_used += 1
                    if await self._wait_for_breaker_cooldown(job, free_tr, cache):
                        await self._mark_cancelled(job, cache)
                        return "cancelled"
                else:
                    breaker_exc = CircuitBreakerOpenError(free_breaker.remaining_cooldown_seconds())
                    if await pause_on_error(breaker_exc, "quota_rpd"):
                        return "cancelled"
                    return "rebuild"

            state.active_chunk = chunk
            chunk_cache_hits = 0
            chunk_instant_hits = 0
            in_flight_reported = 0
            state.in_flight_ai_completed = 0

            def _on_seq_subbatch_done(
                delta: int,
                current_file: str | None,
                *,
                _chunk_len: int = len(chunk),
            ) -> None:
                nonlocal in_flight_reported
                if delta <= 0 or self._should_abort_job(job):
                    return
                allowed = min(delta, max(0, _chunk_len - in_flight_reported))
                if allowed <= 0:
                    return
                in_flight_reported += allowed
                state.in_flight_ai_completed = in_flight_reported
                self._emit_translating_progress(job, state, current_file=current_file)

            while True:
                try:
                    if job.mode == "free":
                        assert free_tr is not None
                        chunk_res = await self._await_cancellable(
                            job, free_tr.translate_batch(chunk)
                        )
                    else:
                        assert ai_tr is not None
                        chunk_res = await self._await_cancellable(
                            job,
                            self._invoke_ai_translate_batch(
                                ai_tr,
                                chunk,
                                context_items=items,
                                on_subbatch_done=_on_seq_subbatch_done,
                            ),
                        )
                    chunk_cache_hits = chunk_res.stats.get("cache_hits", 0)
                    chunk_instant_hits = _extract_instant_hits(chunk_res.stats)
                    state.cache_hits += chunk_cache_hits
                    state.retries += _extract_retry_count(chunk_res.stats)
                    merged_results = {r.unit_id: r for r in chunk_res.results}
                    state.active_chunk = None
                    break
                except (
                    PauseableBackendError,
                    TranslationBackendError,
                    CircuitBreakerOpenError,
                ) as exc:
                    state.in_flight_ai_completed = 0
                    if (
                        isinstance(exc, CircuitBreakerOpenError)
                        and job.mode == "free"
                        and free_tr is not None
                        and free_breaker is not None
                        and state.cooldown_waits_used < state.max_cooldown_waits
                    ):
                        state.cooldown_waits_used += 1
                        state.retries += 1
                        if await self._wait_for_breaker_cooldown(job, free_tr, cache):
                            state.active_chunk = None
                            await self._mark_cancelled(job, cache)
                            return "cancelled"
                        continue
                    state.active_chunk = None
                    reason = _classify_pause_reason(exc)
                    can_failover = bool(job.fallback_chain) and _is_failover_eligible(exc)
                    if reason is None and not can_failover:
                        raise
                    (
                        state.completed,
                        state.translated,
                        state.quarantined,
                        state.skipped,
                    ) = await self._sync_partial_chunk_progress(job, cache, chunk, key_for_item)
                    if (
                        can_failover
                        and job.mode != "free"
                        and not isinstance(
                            free_tr,
                            (BaseFreeTranslator, FreeGoogleTranslator, ChromeBridgeTranslator),
                        )
                        and self._try_advance_fallback(job, exc)
                    ):
                        return "rebuild"
                    if reason is None:
                        raise
                    if await pause_on_error(exc, reason):
                        return "cancelled"
                    return "rebuild"

            if (
                free_tr is not None
                and free_breaker is not None
                and free_breaker.state == "open"
                and state.cooldown_waits_used < state.max_cooldown_waits
            ):
                item_map = {it.unit_id: it for it in chunk}
                retry_items = [
                    item_map[res.unit_id]
                    for res in merged_results.values()
                    if res.quarantined
                    and not normalize_for_translation(
                        item_map[res.unit_id].source_text,
                        bucket=item_map[res.unit_id].bucket,
                        custom_tags=job.workspace.profile.plugins.custom_text_macros,
                        source_lang=job.resolved_source_lang,
                    ).skip_translation
                ]
                if retry_items:
                    state.cooldown_waits_used += 1
                    if await self._wait_for_breaker_cooldown(job, free_tr, cache):
                        await self._mark_cancelled(job, cache)
                        return "cancelled"
                    state.active_chunk = chunk
                    try:
                        retry_res = await self._await_cancellable(
                            job, free_tr.translate_batch(retry_items)
                        )
                    except (
                        PauseableBackendError,
                        TranslationBackendError,
                        CircuitBreakerOpenError,
                    ) as exc:
                        state.active_chunk = None
                        reason = _classify_pause_reason(exc)
                        can_failover = bool(job.fallback_chain) and _is_failover_eligible(exc)
                        if reason is None and not can_failover:
                            raise
                        (
                            state.completed,
                            state.translated,
                            state.quarantined,
                            state.skipped,
                        ) = await self._sync_partial_chunk_progress(job, cache, chunk, key_for_item)
                        if (
                            can_failover
                            and job.mode != "free"
                            and not isinstance(
                                free_tr,
                                (BaseFreeTranslator, FreeGoogleTranslator, ChromeBridgeTranslator),
                            )
                            and self._try_advance_fallback(job, exc)
                        ):
                            return "rebuild"
                        if reason is None:
                            raise
                        if await pause_on_error(exc, reason):
                            return "cancelled"
                        return "rebuild"
                    state.active_chunk = None
                    retry_hits = retry_res.stats.get("cache_hits", 0)
                    chunk_cache_hits += retry_hits
                    chunk_instant_hits += _extract_instant_hits(retry_res.stats)
                    state.cache_hits += retry_hits
                    state.retries += 1 + _extract_retry_count(retry_res.stats)
                    for retry_item_res in retry_res.results:
                        merged_results[retry_item_res.unit_id] = retry_item_res

            state.in_flight_ai_completed = 0
            updates, d_tr, d_qa, d_sk = _build_progress_updates(
                job_id,
                chunk,
                merged_results,
                key_for_item,
                custom_tags=job.workspace.profile.plugins.custom_text_macros,
                source_lang=job.resolved_source_lang,
            )
            state.translated += d_tr
            state.quarantined += d_qa
            state.skipped += d_sk
            state.completed += len(updates)

            await self._run_job_sync(job, cache.mark_unit_progress, updates)
            done_chunk_ids = {it.unit_id for it in chunk}
            state.pending_units = [
                it for it in state.pending_units if it.unit_id not in done_chunk_ids
            ]

            seq_lane: Literal["free", "ai"] = "free" if job.mode == "free" else "ai"
            self._record_lane_chunk_progress(
                job,
                seq_lane,
                d_non_skip=d_tr + d_qa,
                d_cache_hits=chunk_cache_hits,
                d_instant_hits=chunk_instant_hits,
            )
            if d_qa > 0 or (chunk_cache_hits > 0 and d_tr == chunk_cache_hits):
                seq_label = "Gratis" if job.mode == "free" else "AI"
                self._append_job_event(
                    job,
                    f"Jalur {seq_label} ({chunk[-1].file_name}): {d_tr} ok, "
                    f"{chunk_cache_hits} cache hit, {d_qa} karantina",
                    level="warn" if d_qa > 0 else "info",
                    category="chunk",
                )
            self._emit_translating_progress(job, state, current_file=chunk[-1].file_name)

            if await self._await_pause_gate(job, cache):
                await self._mark_cancelled(job, cache)
                return "cancelled"
            if job.backend_dirty:
                return "rebuild"

        return "done"

    async def _run_hybrid_loop(
        self,
        job: _ManagedJob,
        cache: TranslationCache,
        items: Sequence[TranslationItem],
        state: _JobProgressState,
        key_for_item: dict[str, str],
        free_tr: BaseFreeTranslator,
        ai_tr: AITranslator,
        pause_on_error: Callable[[BaseException, PauseReason], Awaitable[bool]],
    ) -> Literal["done", "rebuild", "cancelled"]:
        job_id = job.snapshot.job_id
        progress_lock = asyncio.Lock()

        while state.pending_units:
            if await self._await_pause_gate(job, cache):
                await self._mark_cancelled(job, cache)
                return "cancelled"
            if job.backend_dirty:
                return "rebuild"

            skip_items: list[TranslationItem] = []
            free_items: list[TranslationItem] = []
            ai_items: list[TranslationItem] = []
            for it in state.pending_units:
                if normalize_for_translation(
                    it.source_text,
                    bucket=it.bucket,
                    custom_tags=job.workspace.profile.plugins.custom_text_macros,
                    source_lang=job.resolved_source_lang,
                ).skip_translation:
                    skip_items.append(it)
                elif classify_hybrid_route(it, source_lang=job.resolved_source_lang) == "free":
                    free_items.append(it)
                else:
                    ai_items.append(it)

            if skip_items:
                skip_updates = [
                    UnitProgressRecord(
                        job_id=job_id,
                        unit_id=it.unit_id,
                        file_name=it.file_name,
                        cache_key=key_for_item[it.unit_id],
                        status="skipped",
                        error_detail="skip_translation",
                    )
                    for it in skip_items
                ]
                await self._run_job_sync(job, cache.mark_unit_progress, skip_updates)
                async with progress_lock:
                    state.skipped += len(skip_items)
                    state.completed += len(skip_items)
                    skip_ids = {it.unit_id for it in skip_items}
                    state.pending_units = [
                        it for it in state.pending_units if it.unit_id not in skip_ids
                    ]
                    self._emit_translating_progress(
                        job,
                        state,
                        current_file=skip_items[-1].file_name,
                    )

            if not free_items and not ai_items:
                if await self._await_pause_gate(job, cache):
                    await self._mark_cancelled(job, cache)
                    return "cancelled"
                return "rebuild" if job.backend_dirty else "done"

            free_chunks = _chunk_translation_items(free_items, max_chunk_items=160)
            ai_chunk_limit = recommended_batch_sizing(
                ai_tr.config,
                source_lang=job.resolved_source_lang,
            ).ai_chunk_items
            ai_chunks = _chunk_translation_items(ai_items, max_chunk_items=ai_chunk_limit)
            sync = _HybridBatchSync(progress_lock=progress_lock, stop_event=asyncio.Event())

            free_task = asyncio.create_task(
                self._hybrid_free_worker(
                    job, cache, free_tr, free_chunks, state, sync, key_for_item
                )
            )
            ai_task = asyncio.create_task(
                self._hybrid_ai_worker(
                    job,
                    cache,
                    ai_tr,
                    ai_chunks,
                    items,
                    state,
                    sync,
                    key_for_item,
                    free_tr=free_tr,
                )
            )
            pending_tasks: set[asyncio.Task[None]] = {free_task, ai_task}
            fatal_exc: BaseException | None = None
            cancelled_by_abort = False
            try:
                while pending_tasks:
                    done_tasks, pending_tasks = await asyncio.wait(
                        pending_tasks,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for dt in done_tasks:
                        if dt.cancelled():
                            cancelled_by_abort = True
                            continue
                        dt_exc = dt.exception()
                        if dt_exc is not None:
                            if isinstance(dt_exc, (asyncio.CancelledError, _JobCancelledError)):
                                cancelled_by_abort = True
                            elif fatal_exc is None:
                                fatal_exc = dt_exc
                    # Cancel sibling immediately on error/abort/pause so free calls cannot hang.
                    if (
                        cancelled_by_abort
                        or fatal_exc is not None
                        or self._should_abort_job(job)
                        or sync.stop_event.is_set()
                    ):
                        for pt in pending_tasks:
                            pt.cancel()
                        if pending_tasks:
                            await asyncio.gather(*pending_tasks, return_exceptions=True)
                        break
            finally:
                for wt in (free_task, ai_task):
                    if not wt.done():
                        wt.cancel()
                await asyncio.gather(free_task, ai_task, return_exceptions=True)

            if self._should_abort_job(job) or (cancelled_by_abort and fatal_exc is None):
                raise _JobCancelledError("Job cancelled or server shutting down")
            if fatal_exc is not None:
                raise fatal_exc

            if sync.pause_exc is not None:
                exc, reason = sync.pause_exc
                interrupted_items = [
                    *(state.active_free_chunk or ()),
                    *(state.active_ai_chunk or ()),
                ]
                state.active_free_chunk = None
                state.active_ai_chunk = None
                if interrupted_items:
                    (
                        state.completed,
                        state.translated,
                        state.quarantined,
                        state.skipped,
                    ) = await self._sync_partial_chunk_progress(
                        job, cache, interrupted_items, key_for_item
                    )
                if not sync.pause_from_free_bridge and self._try_advance_fallback(job, exc):
                    return "rebuild"
                if await pause_on_error(exc, reason):
                    return "cancelled"
                return "rebuild"

            state.active_free_chunk = None
            state.active_ai_chunk = None
            if await self._await_pause_gate(job, cache):
                await self._mark_cancelled(job, cache)
                return "cancelled"
            if job.backend_dirty:
                return "rebuild"

        return "done"

    async def _wait_for_breaker_cooldown(
        self,
        job: _ManagedJob,
        backend: Any,
        cache: TranslationCache,
        *,
        stop_event: asyncio.Event | None = None,
    ) -> bool:
        """Wait out an open circuit-breaker cooldown cooperatively; return True if interrupted."""
        breaker = getattr(backend, "circuit_breaker", None)
        if breaker is None:
            if stop_event is not None:
                return (
                    self._should_abort_job(job)
                    or not job.pause_event.is_set()
                    or job.backend_dirty
                    or stop_event.is_set()
                )
            return job.cancel_event.is_set()
        while breaker.state == "open":
            if stop_event is None:
                if await self._await_pause_gate(job, cache):
                    return True
            elif (
                self._should_abort_job(job)
                or not job.pause_event.is_set()
                or job.backend_dirty
                or stop_event.is_set()
            ):
                return True
            remaining = breaker.remaining_cooldown_seconds()
            if remaining <= 0:
                break
            wait_step = min(0.25, remaining)
            wait_t0 = time.monotonic()
            if stop_event is None:
                await asyncio.sleep(wait_step)
            else:
                sleep_task = asyncio.create_task(asyncio.sleep(wait_step))
                cancel_task = asyncio.create_task(job.cancel_event.wait())
                stop_task = asyncio.create_task(stop_event.wait())
                try:
                    await asyncio.wait(
                        {sleep_task, cancel_task, stop_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    for task in (sleep_task, cancel_task, stop_task):
                        if not task.done():
                            task.cancel()
                            with suppress(asyncio.CancelledError):
                                await task
            job.telemetry.free_telemetry.retry_backoff_seconds += max(
                0.0, time.monotonic() - wait_t0
            )
        if stop_event is None:
            return await self._await_pause_gate(job, cache)
        return (
            self._should_abort_job(job)
            or not job.pause_event.is_set()
            or job.backend_dirty
            or stop_event.is_set()
        )

    def _resolve_export_qa_state(
        self,
        job: _ManagedJob,
        *,
        cache: TranslationCache | None = None,
        on_phase: Callable[[str, str, int], None] | None = None,
        ignore_cancel: bool = False,
    ) -> tuple[dict[str, str], Any, Any, set[str], list[Any]]:
        ws = job.workspace

        def emit(phase: str, detail: str, pct: int) -> None:
            if ignore_cancel:
                if self.is_shutting_down:
                    raise JobConflictError("Server sedang dimatikan.")
            else:
                self._raise_if_aborted(job)
            if on_phase is not None:
                on_phase(phase, detail, pct)

        emit("layout", "Menyusun layout 4 baris & menyiapkan data terjemahan...", 95)
        if cache is not None:
            raw_translations, quarantined_items = resolve_cached_translations(
                ws.parsed,
                cache,
                job_id=job.snapshot.job_id,
                source_lang=job.resolved_source_lang,
            )
        else:
            with self._open_workspace_cache(ws) as local_cache:
                raw_translations, quarantined_items = resolve_cached_translations(
                    ws.parsed,
                    local_cache,
                    job_id=job.snapshot.job_id,
                    source_lang=job.resolved_source_lang,
                )

        plan = apply_layout(
            ws.parsed,
            raw_translations,
            layout_profile=getattr(job, "layout_profile", "default"),
            save_safe=bool(getattr(job, "save_safe", False)),
        )
        emit("qa", "Menjalankan audit kualitas QA Bahasa Indonesia...", 96)
        qa_report = run_qa(
            ws.parsed,
            plan.translations,
            style_profile=job.style_profile,
            extra_forbidden_words=(
                job.custom_qa_rules.qa_forbidden_words if job.custom_qa_rules else ()
            ),
            source_lang=job.resolved_source_lang,
        )
        quarantined_ids = {q.unit_id for q in quarantined_items}
        return raw_translations, plan, qa_report, quarantined_ids, quarantined_items

    def _get_revision_state_locked(self, job_id: str) -> _ArtifactRevisionState:
        state = self._revision_registry.get(job_id)
        if state is None:
            state = _ArtifactRevisionState()
            self._revision_registry[job_id] = state
        return state

    def _gc_artifact_revisions_locked(
        self,
        job_id: str,
        *,
        keep_recent: int = 2,
    ) -> None:
        state = self._revision_registry.get(job_id)
        if state is None:
            return
        for stale_path in list(state.pending_gc_files):
            try:
                stale_path.unlink(missing_ok=True)
            except OSError:
                continue
            state.pending_gc_files.discard(stale_path)

        ordered_revs = sorted(state.revisions.keys(), reverse=True)
        keep_set = set(ordered_revs[: max(1, keep_recent)])
        for rev in ordered_revs:
            if rev in keep_set or state.pin_counts.get(rev, 0) > 0:
                continue
            rev_files = state.revisions.pop(rev, {})
            for path in rev_files.values():
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    state.pending_gc_files.add(path)

    def pin_artifact_revision(self, job_id: str, rev: int) -> Callable[[], None]:
        """Pin an artifact revision so lazy GC does not delete files during active downloads."""
        with self._artifact_rev_lock:
            state = self._get_revision_state_locked(job_id)
            state.pin_counts[rev] = state.pin_counts.get(rev, 0) + 1

        released = False

        def _release() -> None:
            nonlocal released
            with self._artifact_rev_lock:
                if released:
                    return
                released = True
                cur_state = self._revision_registry.get(job_id)
                if cur_state is None:
                    return
                remaining = cur_state.pin_counts.get(rev, 0) - 1
                if remaining > 0:
                    cur_state.pin_counts[rev] = remaining
                else:
                    cur_state.pin_counts.pop(rev, None)
                    self._gc_artifact_revisions_locked(job_id, keep_recent=2)

        return _release

    def _build_collapsed_xlsx_sync(
        self,
        job: _ManagedJob,
        *,
        ignore_cancel: bool = False,
    ) -> Path:
        raw_translations, _, qa_report, quarantined_ids, quarantined_items = (
            self._resolve_export_qa_state(job, ignore_cancel=ignore_cancel)
        )
        job.artifact_dir.mkdir(parents=True, exist_ok=True)
        job_id = job.snapshot.job_id
        with self._artifact_rev_lock:
            rev_state = self._get_revision_state_locked(job_id)
            if rev_state.current_rev <= 0:
                rev_state.next_rev += 1
                rev_state.current_rev = rev_state.next_rev
            active_rev = rev_state.current_rev
        collapsed_name = _artifact_revision_filename("xlsx_collapsed", active_rev)
        collapsed_path = job.artifact_dir / collapsed_name
        registered = False
        try:
            export_review_xlsx(
                job.workspace.parsed,
                raw_translations,
                collapsed_path,
                qa_report=qa_report,
                quarantined_unit_ids=quarantined_ids,
                quarantined_items=quarantined_items,
                collapsed=True,
            )
            with self._artifact_rev_lock:
                rev_state = self._get_revision_state_locked(job_id)
                rev_files = rev_state.revisions.setdefault(active_rev, {})
                rev_files["xlsx_collapsed"] = collapsed_path
                pointer_files = {k: p.name for k, p in rev_files.items()}
                registered = True
            _write_artifacts_pointer(job.artifact_dir, rev=active_rev, files=pointer_files)
        except BaseException:
            if not registered:
                with suppress(OSError):
                    collapsed_path.unlink(missing_ok=True)
            raise
        return collapsed_path

    def _build_artifacts_sync(
        self,
        job: _ManagedJob,
        *,
        cache: TranslationCache | None = None,
        on_phase: Callable[[str, str, int], None] | None = None,
        ignore_cancel: bool = False,
    ) -> None:
        ws = job.workspace
        job_id = job.snapshot.job_id
        start_rev = self._current_artifact_rev(job)

        def emit(phase: str, detail: str, pct: int) -> None:
            if ignore_cancel:
                if self.is_shutting_down:
                    raise JobConflictError("Server sedang dimatikan.")
            else:
                self._raise_if_aborted(job)
            if on_phase is not None:
                on_phase(phase, detail, pct)

        raw_translations, plan, qa_report, quarantined_ids, quarantined_items = (
            self._resolve_export_qa_state(
                job,
                cache=cache,
                on_phase=on_phase,
                ignore_cancel=ignore_cancel,
            )
        )

        job.artifact_dir.mkdir(parents=True, exist_ok=True)
        with self._artifact_rev_lock:
            rev_state = self._get_revision_state_locked(job_id)
            rev_state.next_rev += 1
            build_rev = rev_state.next_rev

        zip_path = job.artifact_dir / _artifact_revision_filename("zip", build_rev)
        delta_path = job.artifact_dir / _artifact_revision_filename("delta", build_rev)
        xlsx_path = job.artifact_dir / _artifact_revision_filename("xlsx", build_rev)
        mtool_path = job.artifact_dir / _artifact_revision_filename("mtool", build_rev)
        report_path = job.artifact_dir / _artifact_revision_filename("report", build_rev)
        telemetry_path = job.artifact_dir / _artifact_revision_filename("telemetry", build_rev)
        rev_candidates = (
            zip_path,
            delta_path,
            xlsx_path,
            mtool_path,
            report_path,
            telemetry_path,
        )
        registered = False
        try:
            emit(
                "packaging", "Menyuntikkan JSON, memvalidasi integritas & mengemas arsip ZIP...", 97
            )
            _, manifest = build_patch_zip(
                ws.parsed,
                raw_translations,
                zip_path,
                layout_plan=plan,
                source_lang=job.resolved_source_lang,
                layout_profile=getattr(job, "layout_profile", "default"),
                save_safe=bool(getattr(job, "save_safe", False)),
            )
            sys_data = manifest.get("system_report")
            sys_report = (
                SystemTranslationReport.model_validate(sys_data)
                if isinstance(sys_data, dict)
                else None
            )
            emit("exporting", "Menulis laporan cakupan, Delta Patch & review.xlsx...", 99)
            export_delta_patch(ws.parsed, raw_translations, delta_path)
            repair_summary = getattr(job, "repair_summary", None)
            export_review_xlsx(
                ws.parsed,
                raw_translations,
                xlsx_path,
                qa_report=qa_report,
                quarantined_unit_ids=quarantined_ids,
                quarantined_items=quarantined_items,
                repair_summary=repair_summary,
            )
            export_mtool_json(ws.parsed, raw_translations, mtool_path)
            cov = build_coverage_report(
                ws.parsed,
                plan.translations,
                qa_report=qa_report,
                quarantined_items=quarantined_items,
                system_report=sys_report,
                layout_report=plan.report,
            )
            _write_json_atomic(report_path, cov.model_dump(mode="json"), prefix=".coverage.")
            telemetry_fields = self._build_telemetry_fields(job)
            has_started = job.telemetry.started_at is not None
            elapsed_val = (
                telemetry_fields["elapsed_seconds"] if has_started else job.snapshot.elapsed_seconds
            )
            paused_val = (
                telemetry_fields["paused_seconds"] if has_started else job.snapshot.paused_seconds
            )
            upm_val = (
                telemetry_fields["units_per_minute"]
                if telemetry_fields["units_per_minute"] is not None
                else job.snapshot.units_per_minute
            )
            telemetry_payload: dict[str, Any] = {
                "lokarpg_version": _LOKARPG_VERSION,
                "timestamp_utc": datetime.now(UTC).isoformat(),
                "mode": job.snapshot.mode,
                "free_engine": job.snapshot.free_engine,
                "provider": job.snapshot.provider,
                "model_id": job.snapshot.model_id,
                "billing_tier": job.snapshot.billing_tier,
                "cache_hits": job.snapshot.cache_hits,
                "elapsed_seconds": elapsed_val,
                "paused_seconds": paused_val,
                "units_per_minute": upm_val,
                "ai_units": job.snapshot.ai_units,
                "free_units": job.snapshot.free_units,
                "timing_breakdown": telemetry_fields["timing_breakdown"].model_dump(mode="json"),
                "phase_steps": [
                    step.model_dump(mode="json") for step in telemetry_fields["phase_steps"]
                ],
                "auto_repair": (
                    repair_summary.model_dump(mode="json")
                    if hasattr(repair_summary, "model_dump")
                    else repair_summary
                ),
            }
            _write_json_atomic(telemetry_path, telemetry_payload, prefix=".telemetry.")

            rev_files: dict[str, Path] = {
                "zip": zip_path,
                "delta": delta_path,
                "xlsx": xlsx_path,
                "mtool": mtool_path,
                "report": report_path,
                "telemetry": telemetry_path,
            }
            _write_artifacts_pointer(
                job.artifact_dir,
                rev=build_rev,
                files={k: p.name for k, p in rev_files.items()},
            )
            with self._artifact_rev_lock:
                rev_state = self._get_revision_state_locked(job_id)
                rev_state.revisions[build_rev] = dict(rev_files)
                rev_state.current_rev = build_rev
                registered = True
                self._gc_artifact_revisions_locked(job_id, keep_recent=2)
        except BaseException:
            if not registered:
                for cand in rev_candidates:
                    with suppress(OSError):
                        cand.unlink(missing_ok=True)
            raise

        job.artifact_paths = {
            "zip": zip_path,
            "delta": delta_path,
            "xlsx": xlsx_path,
            "mtool": mtool_path,
            "report": report_path,
        }
        units_by_id = {u.unit_id: u for u in ws.parsed.units}
        sev_order = {"high": 0, "medium": 1, "low": 2}
        qa_items: list[WebQAFlaggedItem] = []
        for uid, flags in qa_report.unit_flags.items():
            unit = units_by_id.get(uid)
            if unit is None:
                continue
            qa_items.append(
                WebQAFlaggedItem(
                    unit_id=uid,
                    file_name=unit.file_name,
                    location=unit.location,
                    flags=flags,
                    source_en=unit.source_text,
                    translation_id=raw_translations.get(uid, ""),
                    severity=classify_qa_flags_severity(flags),
                )
            )
        # Rank high > medium > low before truncating so critical issues are never crowded out.
        qa_items.sort(key=lambda item: sev_order.get(item.severity, 0))
        qa_items = qa_items[:100]

        previews: list[WebPreviewSample] = []
        seen_previews: set[tuple[str, str]] = set()
        for unit in ws.parsed.units:
            if unit.protected_logic or unit.unsupported or unit.unit_id not in raw_translations:
                continue
            trans_text = raw_translations[unit.unit_id]
            dedup_key = (unit.source_text.strip(), trans_text.strip())
            if dedup_key in seen_previews:
                continue
            seen_previews.add(dedup_key)
            previews.append(
                WebPreviewSample(
                    unit_id=unit.unit_id,
                    file_name=unit.file_name,
                    speaker=unit.speaker,
                    bucket=unit.bucket,
                    source_en=unit.source_text,
                    translation_id=trans_text,
                    flags=qa_report.unit_flags.get(unit.unit_id, ()),
                )
            )
            if len(previews) >= 25:
                break

        job.summary = WebJobSummary(
            job_id=job.snapshot.job_id,
            coverage=cov,
            qa_flagged_items=tuple(qa_items),
            preview_samples=tuple(previews),
        )
        # Keep artifacts_dirty True if any mutation occurred during the build.
        with self._artifact_rev_lock:
            still_dirty = self._current_artifact_rev(job) != start_rev
            with self._snapshot_lock_for(job):
                job.snapshot_rev = getattr(job, "snapshot_rev", 0) + 1
                job.snapshot = job.snapshot.model_copy(
                    update={
                        "qa_flagged_units": qa_report.total_flagged,
                        "artifacts_ready": True,
                        "artifacts_dirty": still_dirty,
                    }
                )

    async def _run_job(self, job: _ManagedJob) -> None:
        ws = job.workspace
        job_id = job.snapshot.job_id
        cache: TranslationCache | None = None
        cache_holder: list[TranslationCache] = []
        job_lock: WorkspaceJobLock | None = None
        created_in_db = bool(getattr(job, "resume_existing_db", False))
        job.resume_existing_db = False
        state = _JobProgressState(pending_units=[])
        key_for_item: dict[str, str] = {}
        job_transport_stack = AsyncExitStack()
        job_transport = self.transport

        try:
            self._raise_if_aborted(job)
            if job_transport is None:
                shared_tr = PinnedDNSTransport(
                    shared=True,
                    http2=importlib.util.find_spec("h2") is not None,
                )
                job_transport_stack.push_async_callback(shared_tr.close_shared)
                job_transport = shared_tr
            job.telemetry.started_at = time.monotonic()
            job.telemetry.phases["prepare"].start(job.telemetry.started_at, _PREPARING_PHASE_DETAIL)
            self._update_snapshot(
                job,
                status="running",
                phase="preparing",
                phase_detail=_PREPARING_PHASE_DETAIL,
                progress_percent=0,
            )

            def _prepare_sync() -> tuple[
                list[TranslationItem],
                TranslationCache,
                GameStyleProfile | None,
            ]:
                self._raise_if_aborted(job)
                if (
                    not getattr(job, "source_lang_reset_pending", False)
                    and ws.items
                    and job.resolved_source_lang == _resolve_detected_source_lang(ws.summary)
                ):
                    resolved_items = list(ws.items)
                else:
                    resolved_items = list(
                        translation_items_from_parsed(
                            ws.parsed, source_lang=job.resolved_source_lang
                        )
                    )
                    if not ws.items:
                        ws.items = tuple(resolved_items)
                self._raise_if_aborted(job)

                loaded_profile = job.style_profile
                if job.persist_style_profile and loaded_profile is not None:
                    assert_safe_workspace_path(
                        ws.style_profile_path,
                        ws.project_root,
                        label="style_profile.yaml",
                    )
                    ws.style_profile_path.parent.mkdir(parents=True, exist_ok=True)
                    loaded_profile.save_yaml(ws.style_profile_path)
                elif loaded_profile is None and (
                    ws.style_profile_path.is_symlink() or ws.style_profile_path.is_file()
                ):
                    loaded_profile = GameStyleProfile.from_yaml(
                        read_bounded_workspace_text(
                            ws.style_profile_path,
                            ws.project_root,
                            max_bytes=MAX_RULES_YAML_BYTES,
                            encoding="utf-8",
                            label="style_profile.yaml",
                        )
                    )
                if job.sfx_mode is not None and loaded_profile is not None:
                    loaded_profile = loaded_profile.model_copy(update={"sfx_mode": job.sfx_mode})

                if job.custom_glossary_clear:
                    assert_safe_workspace_path(
                        ws.custom_glossary_path,
                        ws.project_root,
                        label="custom_glossary.yaml",
                    )
                    ws.custom_glossary_path.unlink(missing_ok=True)
                elif job.custom_glossary_yaml is not None:
                    assert_safe_workspace_path(
                        ws.custom_glossary_path,
                        ws.project_root,
                        label="custom_glossary.yaml",
                    )
                    _write_text_atomic(
                        ws.custom_glossary_path,
                        job.custom_glossary_yaml,
                        prefix=".glossary.",
                    )
                elif job.custom_glossary is None and (
                    ws.custom_glossary_path.is_symlink() or ws.custom_glossary_path.is_file()
                ):
                    job.custom_glossary = load_custom_glossary(
                        ws.custom_glossary_path,
                        project_root=ws.project_root,
                        max_bytes=MAX_RULES_YAML_BYTES,
                    )

                if job.custom_qa_rules_clear:
                    assert_safe_workspace_path(
                        ws.custom_qa_rules_path,
                        ws.project_root,
                        label="custom_qa_rules.yaml",
                    )
                    ws.custom_qa_rules_path.unlink(missing_ok=True)
                elif job.custom_qa_rules_yaml is not None:
                    assert_safe_workspace_path(
                        ws.custom_qa_rules_path,
                        ws.project_root,
                        label="custom_qa_rules.yaml",
                    )
                    _write_text_atomic(
                        ws.custom_qa_rules_path,
                        job.custom_qa_rules_yaml,
                        prefix=".qa-rules.",
                    )
                elif job.custom_qa_rules is None and (
                    ws.custom_qa_rules_path.is_symlink() or ws.custom_qa_rules_path.is_file()
                ):
                    job.custom_qa_rules = load_custom_qa_rules(
                        ws.custom_qa_rules_path,
                        project_root=ws.project_root,
                        max_bytes=MAX_RULES_YAML_BYTES,
                    )
                self._raise_if_aborted(job)

                opened_cache = self._open_workspace_cache(ws)
                cache_holder.append(opened_cache)
                with suppress(Exception):
                    opened_cache.recover_stale_running_jobs(
                        work_dir=ws.work_dir,
                        project_root=ws.project_root,
                        ignore_current_pid=True,
                    )
                return resolved_items, opened_cache, loaded_profile

            job_lock = await self._run_job_sync(
                job,
                lambda: WorkspaceJobLock(
                    ws.project_root,
                    source="web",
                    work_dir=ws.work_dir,
                ).acquire(),
            )
            items, cache, prepared_profile = await self._run_job_sync(job, _prepare_sync)
            job.style_profile = prepared_profile
            self._raise_if_aborted(job)
            init_ai_units, init_free_units = _count_route_units(
                items,
                job.mode,
                custom_tags=ws.profile.plugins.custom_text_macros,
                source_lang=job.resolved_source_lang,
            )
            job.telemetry.phases["prepare"].finish(
                time.monotonic(), "done", f"{len(items)} unit siap"
            )
            self._append_job_event(
                job,
                (
                    f"Persiapan selesai: {len(items)} unit "
                    f"({init_ai_units} AI, {init_free_units} gratis)"
                ),
            )

            state = _JobProgressState(pending_units=list(items))

            def _on_free_rate_limit(status_code: int, backoff: float, _rpm: float | None) -> None:
                self._append_job_event(
                    job,
                    f"Jalur Gratis HTTP {status_code} — backoff {backoff:.1f}s",
                    level="warn",
                )

            def _on_ai_rate_limit(status_code: int, backoff: float, new_rpm: float | None) -> None:
                rpm_note = f" (RPM -> {new_rpm:.0f})" if new_rpm is not None else ""
                if status_code > 0:
                    msg = f"Jalur AI HTTP {status_code} — backoff {backoff:.1f}s{rpm_note}"
                else:
                    msg = f"Jalur AI timeout/gangguan jaringan — backoff {backoff:.1f}s{rpm_note}"
                self._append_job_event(job, msg, level="warn")

            def _on_ai_cooldown_wait(
                wait_sec: float,
                cycle: int,
                max_cycles: int,
                reason: str,
            ) -> None:
                if self._should_abort_job(job):
                    return
                self._append_job_event(
                    job,
                    f"Jalur AI menunggu cooldown {wait_sec:.1f}s "
                    f"(percobaan {cycle}/{max_cycles}, {reason})",
                    level="warn",
                )
                self._emit_translating_progress(
                    job,
                    state,
                    phase_detail=f"Jalur AI menunggu pemulihan server ({wait_sec:.1f}s)...",
                )

            job.telemetry.free_telemetry.on_rate_limit = _on_free_rate_limit
            job.telemetry.ai_telemetry.on_rate_limit = _on_ai_rate_limit

            async def _cancel_paused_job() -> bool:
                await self._run_job_sync(job, cache.update_job_status, job_id, "cancelled")
                self._append_job_event(job, "Job dibatalkan saat jeda", level="warn")
                self._update_snapshot(job, status="cancelled", phase="cancelled", phase_detail="")
                return True

            async def _pause_on_error(exc: BaseException, reason: PauseReason) -> bool:
                """Persist paused state and await resume/cancel; return True if cancelled."""
                with self._lifecycle_lock:
                    should_abort = self._should_abort_job(job)
                    if not should_abort:
                        job._error_pause_pending = reason != "user"
                        job.pause_event.clear()
                if should_abort:
                    return await _cancel_paused_job()
                await self._run_job_sync(job, cache.update_job_status, job_id, "paused")
                err_txt = self._format_pause_error(exc, reason)
                with self._lifecycle_lock:
                    aborted_mid = self._should_abort_job(job)
                    if not aborted_mid:
                        self._mark_job_paused(job, reason, error=err_txt)
                if aborted_mid:
                    return await _cancel_paused_job()
                pause_task = asyncio.create_task(job.pause_event.wait())
                cancel_task = asyncio.create_task(job.cancel_event.wait())
                try:
                    await asyncio.wait(
                        {pause_task, cancel_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    for wait_task in (pause_task, cancel_task):
                        if not wait_task.done():
                            wait_task.cancel()
                    await asyncio.gather(pause_task, cancel_task, return_exceptions=True)
                with self._lifecycle_lock:
                    aborted_after = self._should_abort_job(job)
                if aborted_after:
                    return await _cancel_paused_job()
                try:
                    await self._run_job_sync(job, cache.update_job_status, job_id, "running")
                except BaseException:
                    with self._lifecycle_lock:
                        if job.snapshot.status == "running" and not self._should_abort_job(job):
                            job.pause_event.clear()
                            self._update_snapshot(job, status="paused", pause_reason="user")
                    raise
                with self._lifecycle_lock:
                    if self._should_abort_job(job):
                        return True
                    self._mark_job_resumed(job)
                return False

            while True:
                self._raise_if_aborted(job)
                if getattr(job, "source_lang_reset_pending", False):
                    items = await self._run_job_sync(
                        job,
                        lambda: list(
                            translation_items_from_parsed(
                                ws.parsed, source_lang=job.resolved_source_lang
                            )
                        ),
                    )
                ai_units, free_units = _count_route_units(
                    items,
                    job.mode,
                    custom_tags=ws.profile.plugins.custom_text_macros,
                    source_lang=job.resolved_source_lang,
                )
                ai_cfg = (
                    self._build_ai_config(
                        job.provider,
                        job.model_id,
                        job.base_url,
                        billing_tier=job.billing_tier,
                        temperature=job.temperature,
                        extra_params=job.extra_params,
                    )
                    if job.mode in ("ai", "hybrid")
                    else None
                )
                shared_pacer = build_token_bucket_pacer(ai_cfg) if ai_cfg is not None else None
                shared_key_pool = (
                    KeyPoolState(ai_cfg)
                    if ai_cfg is not None and len(ai_cfg.resolved_api_keys()) > 1
                    else None
                )

                if (
                    job.mode in ("ai", "hybrid")
                    and job.style_profile is None
                    and (job.mode == "ai" or ai_units > 0)
                ):
                    assert ai_cfg is not None
                    job.telemetry.phases["profiling"].start(
                        time.monotonic(), "Menganalisis gaya bahasa & Pronoun Matrix..."
                    )
                    self._append_job_event(job, "Memulai Stage 1: profil gaya & glosarium")
                    self._update_snapshot(
                        job,
                        event_name="progress",
                        total_units=len(items),
                        ai_units=ai_units,
                        free_units=free_units,
                        phase="profiling",
                        phase_detail="Menganalisis gaya bahasa & Pronoun Matrix...",
                    )
                    stage1_paused_resume = False
                    stage1_cooldown_cycle = 0
                    max_stage1_cooldown = 2
                    async with AIClient(
                        ai_cfg,
                        transport=job_transport,
                        pacer=shared_pacer,
                        key_pool=shared_key_pool,
                        telemetry=job.telemetry.ai_telemetry,
                        cancel_event=job.cancel_event,
                    ) as profiler_client:
                        profiler = GameStyleProfiler(
                            ai_cfg,
                            client=profiler_client,
                            source_lang=job.resolved_source_lang,
                            cancel_event=job.cancel_event,
                        )
                        while True:
                            try:
                                job.style_profile = await self._await_cancellable(
                                    job,
                                    profiler.profile_project(ws.parsed),
                                )
                                break
                            except (
                                PauseableBackendError,
                                TranslationBackendError,
                                CircuitBreakerOpenError,
                            ) as exc:
                                if self._try_advance_fallback(job, exc):
                                    stage1_paused_resume = True
                                    break
                                reason = _classify_pause_reason(exc)
                                if reason is None:
                                    if (
                                        isinstance(exc, CircuitBreakerOpenError)
                                        or (
                                            isinstance(exc, TranslationBackendError)
                                            and exc.retryable
                                            and not getattr(exc, "fail_fast", False)
                                            and exc.status_code != 401
                                        )
                                    ) and stage1_cooldown_cycle < max_stage1_cooldown:
                                        rem = (
                                            exc.retry_after_seconds
                                            if isinstance(exc, CircuitBreakerOpenError)
                                            else profiler_client.remaining_cooldown_seconds()
                                        )
                                        base_cd = profiler_client.circuit_breaker.cooldown_seconds
                                        wait_sec = (
                                            rem
                                            if rem > 0.0
                                            else (
                                                min(
                                                    base_cd,
                                                    max(0.01, base_cd * 0.5)
                                                    * (stage1_cooldown_cycle + 1),
                                                )
                                                if base_cd > 0.0
                                                else 0.0
                                            )
                                        )
                                        stage1_cooldown_cycle += 1
                                        job.telemetry.ai_telemetry.retry_count += 1
                                        job.telemetry.ai_telemetry.retry_backoff_seconds += max(
                                            0.0, wait_sec
                                        )
                                        self._append_job_event(
                                            job,
                                            f"Jalur AI Stage 1 menunggu cooldown {wait_sec:.1f}s "
                                            f"(percobaan {stage1_cooldown_cycle}/"
                                            f"{max_stage1_cooldown})",
                                            level="warn",
                                        )
                                        self._update_snapshot(
                                            job,
                                            event_name="progress",
                                            phase="profiling",
                                            phase_detail=(
                                                "Stage 1 menunggu pemulihan server AI "
                                                f"({wait_sec:.1f}s)..."
                                            ),
                                        )
                                        if wait_sec > 0.0:
                                            await self._await_cancellable(
                                                job, asyncio.sleep(wait_sec)
                                            )
                                        continue
                                    raise
                                if not created_in_db:
                                    init_meta = ai_cfg.to_safe_config()
                                    init_meta["mode"] = job.mode
                                    init_meta["register"] = job.register or "profile"
                                    init_meta["source_lang"] = job.resolved_source_lang
                                    if job.mode == "hybrid":
                                        init_meta["free_register"] = derive_free_register(
                                            job.register, job.style_profile
                                        )
                                    init_db_mode = "hybrid" if job.mode == "hybrid" else "ai_cerdas"

                                    def _init_paused_db(
                                        _mode: str = init_db_mode,
                                        _meta: dict[str, Any] = init_meta,
                                        _items: list[TranslationItem] = items,
                                    ) -> None:
                                        cache.create_job(
                                            job_id,
                                            ws.project_root,
                                            mode=_mode,
                                            provider=job.snapshot.provider,
                                            model_id=job.snapshot.model_id,
                                            config=_meta,
                                            status="paused",
                                            total_units=len(_items),
                                        )
                                        cache.register_job_units(
                                            job_id,
                                            [
                                                UnitProgressRecord(
                                                    job_id=job_id,
                                                    unit_id=it.unit_id,
                                                    file_name=it.file_name,
                                                    cache_key=f"pending:{it.unit_id}",
                                                    status="pending",
                                                )
                                                for it in _items
                                            ],
                                        )

                                    await self._run_job_sync(job, _init_paused_db)
                                    created_in_db = True
                                if await _pause_on_error(exc, reason):
                                    return
                                stage1_paused_resume = True
                                break
                    if stage1_paused_resume:
                        continue

                    if self._should_abort_job(job):
                        if created_in_db:
                            await self._run_job_sync(
                                job, cache.update_job_status, job_id, "cancelled"
                            )
                        self._update_snapshot(
                            job, status="cancelled", phase="cancelled", phase_detail=""
                        )
                        return

                    def _save_prof() -> None:
                        assert job.style_profile is not None
                        if job.sfx_mode is not None and job.style_profile.sfx_mode != job.sfx_mode:
                            job.style_profile = job.style_profile.model_copy(
                                update={"sfx_mode": job.sfx_mode}
                            )
                        assert_safe_workspace_path(
                            ws.style_profile_path,
                            ws.project_root,
                            label="style_profile.yaml",
                        )
                        ws.style_profile_path.parent.mkdir(parents=True, exist_ok=True)
                        job.style_profile.save_yaml(ws.style_profile_path)

                    await self._run_job_sync(job, _save_prof)
                    job.telemetry.phases["profiling"].finish(
                        time.monotonic(), "done", "Profil gaya siap"
                    )
                    self._append_job_event(job, "Stage 1 selesai: profil gaya & glosarium siap")
                elif job.telemetry.phases["profiling"].status == "pending":
                    if job.mode == "free":
                        skip_reason = "Mode gratis"
                    elif ai_units == 0:
                        skip_reason = "Tidak ada unit AI"
                    else:
                        skip_reason = "Menggunakan profil tersimpan"
                    job.telemetry.phases["profiling"].finish(
                        time.monotonic(), "skipped", skip_reason
                    )
                    self._append_job_event(job, f"Stage 1 dilewati ({skip_reason.lower()})")

                if job.sfx_mode is not None:
                    if job.style_profile is None:
                        job.style_profile = GameStyleProfile(
                            genre_and_tone="",
                            sfx_mode=job.sfx_mode,
                        )
                        job.profile_is_synthetic_custom = True
                    elif job.style_profile.sfx_mode != job.sfx_mode:
                        job.style_profile = job.style_profile.model_copy(
                            update={"sfx_mode": job.sfx_mode}
                        )
                if job.custom_glossary:
                    if job.style_profile is None:
                        if job.mode == "free" or ai_units == 0:
                            job.style_profile = merge_custom_glossary(None, job.custom_glossary)
                            job.profile_is_synthetic_custom = True
                    else:
                        job.style_profile = merge_custom_glossary(
                            job.style_profile, job.custom_glossary
                        )
                if (
                    job.style_profile is not None
                    and job.custom_qa_rules is not None
                    and job.custom_qa_rules.prompt_avoid_words
                ):
                    merged_avoid = tuple(
                        dict.fromkeys(
                            (
                                *job.style_profile.prompt_avoid_words,
                                *job.custom_qa_rules.prompt_avoid_words,
                            )
                        )
                    )
                    job.style_profile = job.style_profile.model_copy(
                        update={"prompt_avoid_words": merged_avoid}
                    )

                free_reg: RegisterKind = derive_free_register(job.register, job.style_profile)
                async with AsyncExitStack() as stack:
                    free_tr: BaseFreeTranslator | None = None
                    ai_tr: AITranslator | None = None
                    job.chrome_bridge = None
                    job.bridge_ready_event.clear()
                    if job.mode in ("free", "hybrid"):
                        effective_free_profile = job.style_profile
                        free_unlocked_actors: tuple[str, ...] = ()
                        if job.mode in ("free", "hybrid") and job.resolved_source_lang == "ja":
                            effective_free_profile, free_unlocked_actors = (
                                seed_free_ja_actor_profile(
                                    effective_free_profile,
                                    ws.profile.database.terms_by_table.get("Actors", ()),
                                    source_lang=job.resolved_source_lang,
                                    game_title=getattr(ws.profile, "game_title", ""),
                                )
                            )
                        free_glossary_hash = fold_unlocked_actors_into_rules_hash(
                            compute_free_rules_hash(effective_free_profile, job.custom_qa_rules),
                            free_unlocked_actors,
                        )
                        free_keep_terms = (
                            tuple(
                                term
                                for term, entry in effective_free_profile.glossary.items()
                                if is_active_keep_glossary_term(entry, job.resolved_source_lang)
                                and (
                                    is_exempt_keep_category(entry.category)
                                    or job.resolved_source_lang == "ja"
                                    or not is_common_english_term(term)
                                )
                            )
                            if effective_free_profile is not None
                            else ()
                        )
                        free_post_editor = PostEditor(
                            default_register=free_reg,
                            extra_replacements=(
                                job.custom_qa_rules.replacements if job.custom_qa_rules else ()
                            ),
                            source_lang=job.resolved_source_lang,
                        )
                        free_style_hash = build_free_style_guide_hash(
                            free_reg, effective_free_profile
                        )
                        if job.free_engine == "chrome_builtin":
                            bridge_tr = await stack.enter_async_context(
                                ChromeBridgeTranslator(
                                    cache=cache,
                                    post_editor=free_post_editor,
                                    glossary_hash=free_glossary_hash,
                                    glossary_keep_terms=free_keep_terms,
                                    style_profile=effective_free_profile,
                                    style_guide_hash=free_style_hash,
                                    telemetry=job.telemetry.free_telemetry,
                                    custom_tags=ws.parsed.profile.plugins.custom_text_macros,
                                    enable_mz_slug_macros=(
                                        getattr(ws.profile, "engine", "mv") != "mv"
                                    ),
                                    source_lang=job.resolved_source_lang,
                                    unlocked_actor_terms=free_unlocked_actors,
                                    jp_entity_mode=job.jp_entity_mode,  # type: ignore[arg-type]
                                )
                            )
                            free_tr = bridge_tr
                            job.chrome_bridge = bridge_tr
                            stack.callback(setattr, job, "chrome_bridge", None)
                            job.bridge_ready_event.set()
                        else:
                            free_tr = await stack.enter_async_context(
                                FreeGoogleTranslator(
                                    cache=cache,
                                    transport=job_transport,
                                    post_editor=free_post_editor,
                                    glossary_hash=free_glossary_hash,
                                    glossary_keep_terms=free_keep_terms,
                                    style_profile=effective_free_profile,
                                    style_guide_hash=free_style_hash,
                                    telemetry=job.telemetry.free_telemetry,
                                    custom_tags=ws.parsed.profile.plugins.custom_text_macros,
                                    enable_mz_slug_macros=(
                                        getattr(ws.profile, "engine", "mv") != "mv"
                                    ),
                                    source_lang=job.resolved_source_lang,
                                    raise_on_breaker_exhausted=True,
                                    unlocked_actor_terms=free_unlocked_actors,
                                    jp_entity_mode=job.jp_entity_mode,  # type: ignore[arg-type]
                                    cancel_event=job.cancel_event,
                                )
                            )
                    if job.mode in ("ai", "hybrid"):
                        assert ai_cfg is not None
                        sizing = recommended_batch_sizing(
                            ai_cfg,
                            source_lang=job.resolved_source_lang,
                        )
                        ai_tr = await stack.enter_async_context(
                            AITranslator(
                                ai_cfg,
                                style_profile=job.style_profile,
                                cache=cache,
                                transport=job_transport,
                                pacer=shared_pacer,
                                key_pool=shared_key_pool,
                                max_batch_items=sizing.max_batch_items,
                                max_batch_tokens=sizing.max_batch_tokens,
                                micro_scene_max_items=sizing.micro_scene_max_items,
                                register=job.register,
                                custom_qa_rules=job.custom_qa_rules,
                                telemetry=job.telemetry.ai_telemetry,
                                max_cooldown_cycles=3,
                                raise_on_breaker_exhausted=True,
                                cancel_event=job.cancel_event,
                                on_cooldown_wait=_on_ai_cooldown_wait,
                                custom_tags=ws.parsed.profile.plugins.custom_text_macros,
                                enable_mz_slug_macros=(getattr(ws.profile, "engine", "mv") != "mv"),
                                work_dir=ws.work_dir,
                                job_id=job_id,
                                source_lang=job.resolved_source_lang,
                                jp_entity_mode=job.jp_entity_mode,  # type: ignore[arg-type]
                                script_leak_exempt_terms=build_script_leak_exempt_terms(
                                    ws.profile.database.terms_by_table,
                                    job.style_profile,
                                    job.resolved_source_lang,
                                ),
                            )
                        )

                    free_shield_mode = (
                        "free_plain" if job.free_engine == "chrome_builtin" else "free_html"
                    )
                    if job.mode == "free":
                        assert free_tr is not None
                        db_mode = free_shield_mode
                        cfg_meta: dict[str, Any] = {
                            "mode": "free",
                            "free_engine": job.free_engine,
                            "register": free_reg,
                            "source_lang": job.resolved_source_lang,
                        }

                        def _key_for(
                            it: TranslationItem,
                            _free_tr: BaseFreeTranslator = free_tr,
                            _mode: str = free_shield_mode,
                        ) -> str:
                            return _free_tr._build_key(it, _mode)
                    elif job.mode == "ai":
                        assert ai_cfg is not None and ai_tr is not None
                        db_mode = "ai_cerdas"
                        cfg_meta = ai_cfg.to_safe_config()
                        cfg_meta["mode"] = "ai"
                        cfg_meta["register"] = job.register or "profile"
                        cfg_meta["source_lang"] = job.resolved_source_lang

                        def _key_for(
                            it: TranslationItem,
                            _ai_tr: AITranslator = ai_tr,
                        ) -> str:
                            return _ai_tr._build_key(it)
                    else:
                        assert ai_cfg is not None and free_tr is not None and ai_tr is not None
                        db_mode = "hybrid"
                        cfg_meta = ai_cfg.to_safe_config()
                        cfg_meta["mode"] = "hybrid"
                        cfg_meta["free_engine"] = job.free_engine
                        cfg_meta["register"] = job.register or "profile"
                        cfg_meta["free_register"] = free_reg
                        cfg_meta["source_lang"] = job.resolved_source_lang

                        def _key_for(
                            it: TranslationItem,
                            _free_tr: BaseFreeTranslator = free_tr,
                            _ai_tr: AITranslator = ai_tr,
                            _mode: str = free_shield_mode,
                        ) -> str:
                            if (
                                classify_hybrid_route(it, source_lang=job.resolved_source_lang)
                                == "free"
                            ):
                                return _free_tr._build_key(it, _mode)
                            return _ai_tr._build_key(it)

                    if not created_in_db:

                        def _init_db_job(
                            _db_mode: str = db_mode,
                            _cfg_meta: dict[str, Any] = cfg_meta,
                            _key_fn: Callable[[TranslationItem], str] = _key_for,
                            _items: list[TranslationItem] = items,
                        ) -> dict[str, str]:
                            built_keys: dict[str, str] = {}
                            for idx, it in enumerate(_items):
                                if idx % 250 == 0:
                                    self._raise_if_aborted(job)
                                built_keys[it.unit_id] = _key_fn(it)
                            self._raise_if_aborted(job)
                            cache.create_job(
                                job_id,
                                ws.project_root,
                                mode=_db_mode,
                                provider=job.snapshot.provider,
                                model_id=job.snapshot.model_id,
                                config=_cfg_meta,
                                total_units=len(_items),
                            )
                            cache.register_job_units(
                                job_id,
                                [
                                    UnitProgressRecord(
                                        job_id=job_id,
                                        unit_id=it.unit_id,
                                        file_name=it.file_name,
                                        cache_key=built_keys[it.unit_id],
                                        status="pending",
                                    )
                                    for it in _items
                                ],
                            )
                            return built_keys

                        key_for_item = await self._run_job_sync(job, _init_db_job)
                        created_in_db = True
                        if getattr(job, "source_lang_reset_pending", False):
                            job.source_lang_reset_pending = False
                    else:
                        if getattr(job, "source_lang_reset_pending", False):

                            def _reset_and_sync_units(
                                _db_mode: str = db_mode,
                                _cfg_meta: dict[str, Any] = cfg_meta,
                                _key_fn: Callable[[TranslationItem], str] = _key_for,
                                _items: list[TranslationItem] = items,
                            ) -> dict[str, str]:
                                built_keys = {it.unit_id: _key_fn(it) for it in _items}
                                existing_ids = {
                                    rec.unit_id for rec in cache.list_job_progress(job_id)
                                }
                                new_ids = set(built_keys)
                                if existing_ids != new_ids:
                                    cache.replace_job_units(
                                        job_id,
                                        [
                                            UnitProgressRecord(
                                                job_id=job_id,
                                                unit_id=it.unit_id,
                                                file_name=it.file_name,
                                                cache_key=built_keys[it.unit_id],
                                                status="pending",
                                            )
                                            for it in _items
                                        ],
                                        mode=_db_mode,
                                        provider=job.snapshot.provider,
                                        model_id=job.snapshot.model_id,
                                        config=_cfg_meta,
                                    )
                                else:
                                    cache.reset_job_progress(job_id, unit_keys=built_keys)
                                return built_keys

                            key_for_item = await self._run_job_sync(job, _reset_and_sync_units)
                            state.completed = 0
                            state.translated = 0
                            state.quarantined = 0
                            state.skipped = 0
                            state.cache_hits = 0
                            state.retries = 0
                            state.in_flight_ai_completed = 0
                            state.pending_units = list(items)
                            job.telemetry.lane_rates = {
                                "free": _LaneRateState(),
                                "ai": _LaneRateState(),
                            }
                            self._update_snapshot(
                                job,
                                total_units=len(items),
                                completed_units=0,
                                translated_units=0,
                                quarantined_units=0,
                                skipped_units=0,
                                cache_hits=0,
                                progress_percent=0,
                                ai_units=ai_units,
                                free_units=free_units,
                            )
                            job.source_lang_reset_pending = False
                        else:
                            all_prog = await self._run_job_sync(
                                job, cache.list_job_progress, job_id
                            )
                            state.translated = sum(1 for r in all_prog if r.status == "translated")
                            state.quarantined = sum(
                                1 for r in all_prog if r.status == "quarantined"
                            )
                            state.skipped = sum(1 for r in all_prog if r.status == "skipped")
                            state.completed = state.translated + state.quarantined + state.skipped
                            resumable = await self._run_job_sync(
                                job, cache.get_resumable_units, job_id
                            )
                            resumable_ids = {rec.unit_id for rec in resumable}
                            state.pending_units = [
                                it for it in items if it.unit_id in resumable_ids
                            ]
                            for it in state.pending_units:
                                key_for_item[it.unit_id] = _key_for(it)
                        if job.backend_dirty:
                            await self._run_job_sync(
                                job,
                                cache.update_job_config,
                                job_id,
                                mode=db_mode,
                                provider=job.snapshot.provider,
                                model_id=job.snapshot.model_id,
                                config=cfg_meta,
                            )

                    now_tr = time.monotonic()
                    if job.mode == "free":
                        job.telemetry.phases["free_translate"].start(now_tr, f"{free_units} unit")
                        job.telemetry.phases["ai_translate"].finish(
                            now_tr, "skipped", "Mode gratis"
                        )
                    elif job.mode == "ai":
                        job.telemetry.phases["free_translate"].finish(now_tr, "skipped", "Mode AI")
                        job.telemetry.phases["ai_translate"].start(now_tr, f"{ai_units} unit")
                    else:
                        if free_units > 0:
                            job.telemetry.phases["free_translate"].start(
                                now_tr, f"{free_units} unit"
                            )
                        else:
                            job.telemetry.phases["free_translate"].finish(
                                now_tr, "skipped", "Tidak ada unit gratis"
                            )
                        if ai_units > 0:
                            job.telemetry.phases["ai_translate"].start(now_tr, f"{ai_units} unit")
                        else:
                            job.telemetry.phases["ai_translate"].finish(
                                now_tr, "skipped", "Tidak ada unit AI"
                            )

                    rem_ai, rem_free = _count_route_units(
                        state.pending_units,
                        job.mode,
                        custom_tags=ws.profile.plugins.custom_text_macros,
                        source_lang=job.resolved_source_lang,
                    )
                    ai_chunk_len = (
                        recommended_batch_sizing(
                            ai_tr.config,
                            source_lang=job.resolved_source_lang,
                        ).ai_chunk_items
                        if ai_tr is not None
                        else 160
                    )
                    free_anchor = job.telemetry.phases["free_translate"].active_elapsed(now_tr)
                    ai_anchor = job.telemetry.phases["ai_translate"].active_elapsed(now_tr)
                    job.telemetry.lane_rates["free"] = _LaneRateState(
                        remaining=rem_free,
                        session_elapsed_anchor=free_anchor,
                        last_commit_elapsed=free_anchor,
                        active_chunk_len=160,
                    )
                    job.telemetry.lane_rates["ai"] = _LaneRateState(
                        remaining=rem_ai,
                        session_elapsed_anchor=ai_anchor,
                        last_commit_elapsed=ai_anchor,
                        active_chunk_len=ai_chunk_len,
                    )

                    job.backend_dirty = False
                    job.pending_resume_config = None
                    self._update_snapshot(
                        job,
                        event_name="progress",
                        total_units=len(items),
                        ai_units=ai_units,
                        free_units=free_units,
                        phase="translating",
                        phase_detail="Menerjemahkan unit dialog...",
                        progress_percent=_compute_progress_pct(state.completed, len(items)),
                    )

                    if not state.pending_units:
                        done_now = time.monotonic()
                        job.telemetry.lane_rates["free"].remaining = 0
                        job.telemetry.lane_rates["ai"].remaining = 0
                        if job.telemetry.phases["free_translate"].status == "running":
                            job.telemetry.phases["free_translate"].finish(
                                done_now, "done", "Selesai"
                            )
                        if job.telemetry.phases["ai_translate"].status == "running":
                            job.telemetry.phases["ai_translate"].finish(done_now, "done", "Selesai")
                        break

                    if job.mode in ("free", "ai"):
                        outcome = await self._run_sequential_loop(
                            job,
                            cache,
                            items,
                            state,
                            key_for_item,
                            free_tr,
                            ai_tr,
                            _pause_on_error,
                        )
                        if outcome == "done":
                            done_now = time.monotonic()
                            if job.mode == "free":
                                job.telemetry.lane_rates["free"].remaining = 0
                                job.telemetry.phases["free_translate"].finish(
                                    done_now, "done", "Selesai"
                                )
                                self._append_job_event(job, "Jalur Gratis selesai")
                            else:
                                job.telemetry.lane_rates["ai"].remaining = 0
                                job.telemetry.phases["ai_translate"].finish(
                                    done_now, "done", "Selesai"
                                )
                                self._append_job_event(job, "Jalur AI selesai")
                    else:
                        assert free_tr is not None and ai_tr is not None
                        outcome = await self._run_hybrid_loop(
                            job,
                            cache,
                            items,
                            state,
                            key_for_item,
                            free_tr,
                            ai_tr,
                            _pause_on_error,
                        )

                    if outcome == "cancelled":
                        return
                    if outcome == "done":
                        break

            non_skipped = state.translated + state.quarantined
            if non_skipped > 0 and state.translated == 0:
                await self._run_job_sync(job, cache.update_job_status, job_id, "failed")
                self._update_snapshot(
                    job,
                    status="failed",
                    phase="failed",
                    phase_detail="",
                    error=f"Semua {non_skipped} unit yang dapat diterjemahkan dikarantina",
                )
                return

            if self._should_abort_job(job):
                await self._run_job_sync(job, cache.update_job_status, job_id, "cancelled")
                self._update_snapshot(job, status="cancelled", phase="cancelled", phase_detail="")
                return

            if (
                job.mode in ("ai", "hybrid")
                and job.auto_repair
                and ai_cfg is not None
                and not self._should_abort_job(job)
            ):
                try:
                    from lokarpg.translators.auto_repair import run_auto_repair_pass

                    self._update_snapshot(
                        job,
                        event_name="progress",
                        phase="qa",
                        phase_detail="Menjalankan auto-repair QA (best-effort)...",
                    )
                    repair_post_editor = PostEditor(
                        default_register=derive_free_register(job.register, job.style_profile),
                        extra_replacements=(
                            job.custom_qa_rules.replacements if job.custom_qa_rules else ()
                        ),
                        source_lang=job.resolved_source_lang,
                    )
                    async with AIClient(
                        ai_cfg,
                        transport=job_transport,
                        pacer=shared_pacer,
                        key_pool=shared_key_pool,
                        telemetry=job.telemetry.ai_telemetry,
                        cancel_event=job.cancel_event,
                    ) as repair_client:
                        job.repair_summary = await self._await_cancellable(
                            job,
                            run_auto_repair_pass(
                                ws.parsed,
                                cache,
                                ai_client=repair_client,
                                job_id=job_id,
                                source_lang=job.resolved_source_lang,
                                style_profile=job.style_profile,
                                extra_forbidden_words=(
                                    job.custom_qa_rules.qa_forbidden_words
                                    if job.custom_qa_rules
                                    else ()
                                ),
                                cancel_event=job.cancel_event,
                                post_editor=repair_post_editor,
                            ),
                        )
                    if job.repair_summary is not None and job.repair_summary.attempted > 0:
                        self._append_job_event(
                            job,
                            f"Auto-repair QA: {job.repair_summary.accepted} diterima / "
                            f"{job.repair_summary.attempted} dicoba",
                        )
                except Exception as exc:  # noqa: BLE001
                    safe_repair_err = sanitize_error_text(
                        str(exc).strip() or type(exc).__name__,
                        extra_secrets=self.credential_store.iter_active_secrets(),
                    )
                    logger.warning(
                        "Auto-repair QA failed non-fatally for job %s: %s",
                        job_id,
                        safe_repair_err,
                    )
                    self._append_job_event(
                        job,
                        f"Auto-repair QA dilewati (error non-fatal): {safe_repair_err}",
                        level="warn",
                        category="repair",
                    )

            loop = asyncio.get_running_loop()

            def _emit_build_phase(phase_code: str, detail: str, pct: int) -> None:
                def _apply() -> None:
                    if job.snapshot.status == "running" and not self._should_abort_job(job):
                        self._update_snapshot(
                            job,
                            event_name="progress",
                            phase=phase_code,
                            phase_detail=detail,
                            progress_percent=pct,
                        )

                with suppress(RuntimeError):
                    loop.call_soon_threadsafe(_apply)

            if self._should_abort_job(job):
                await self._run_job_sync(job, cache.update_job_status, job_id, "cancelled")
                self._update_snapshot(job, status="cancelled", phase="cancelled", phase_detail="")
                return

            job.telemetry.phases["export"].start(
                time.monotonic(), "Menyusun patch ZIP & Excel review..."
            )
            self._append_job_event(job, "Memulai penyusunan patch ZIP & Excel review")
            async with job.artifact_lock:
                await self._run_job_sync(
                    job,
                    self._build_artifacts_sync,
                    job,
                    cache=cache,
                    on_phase=_emit_build_phase,
                )
            final_status: WebJobStatus = "cancelled" if self._should_abort_job(job) else "completed"
            await self._run_job_sync(job, cache.update_job_status, job_id, final_status)
            self._bump_artifact_rev(job)
            self._invalidate_editor_cache_for_db(job.workspace.db_path)
            if final_status == "completed":
                job.telemetry.phases["export"].finish(
                    time.monotonic(), "done", "Patch ZIP & Excel siap"
                )
                self._append_job_event(job, "Job selesai — patch siap diunduh")
                self._update_snapshot(
                    job,
                    status="completed",
                    phase="completed",
                    phase_detail="Patch siap diunduh.",
                    progress_percent=100,
                )
            else:
                self._update_snapshot(
                    job,
                    status="cancelled",
                    phase="cancelled",
                    phase_detail="",
                )
        except (asyncio.CancelledError, _JobCancelledError):
            if cache is not None and created_in_db and not self.is_shutting_down:
                interrupted_chunks = [
                    *(state.active_chunk or ()),
                    *(state.active_free_chunk or ()),
                    *(state.active_ai_chunk or ()),
                ]
                if interrupted_chunks:
                    with suppress(Exception):
                        await self._sync_partial_chunk_progress(
                            job, cache, interrupted_chunks, key_for_item
                        )
                try:
                    if job.worker is not None and not job.worker.is_stopped:
                        await self._run_job_sync(job, cache.update_job_status, job_id, "cancelled")
                    else:
                        await _run_in_daemon_thread(cache.update_job_status, job_id, "cancelled")
                except Exception:  # noqa: BLE001
                    logger.warning("Failed to persist cancelled status for job %s", job_id)
            self._update_snapshot(job, status="cancelled", phase="cancelled", phase_detail="")
        except Exception as exc:  # noqa: BLE001
            err_msg = _sanitize_and_localize_event_text(
                str(exc).strip() or type(exc).__name__,
                extra_secrets=tuple(self.credential_store.iter_active_secrets()),
            )
            err_now = time.monotonic()
            for step in job.telemetry.phases.values():
                if step.status in ("running", "paused"):
                    step.finish(err_now, "failed")
            self._append_job_event(job, f"Job gagal: {err_msg}", level="error")
            if cache is not None and created_in_db and not self.is_shutting_down:
                try:
                    if job.worker is not None and not job.worker.is_stopped:
                        await self._run_job_sync(job, cache.update_job_status, job_id, "failed")
                    else:
                        await _run_in_daemon_thread(cache.update_job_status, job_id, "failed")
                except Exception:  # noqa: BLE001
                    logger.warning("Failed to persist failed status for job %s", job_id)
            self._update_snapshot(
                job,
                status="failed",
                phase="failed",
                phase_detail="",
                error=err_msg,
            )
        finally:
            with suppress(Exception):
                await job_transport_stack.aclose()
            worker = job.worker
            active_cache = (
                cache if cache is not None else (cache_holder[0] if cache_holder else None)
            )
            if active_cache is not None:
                if worker is not None:
                    if not worker.is_busy and worker.is_queue_empty and not worker.is_stopped:
                        try:
                            await worker.run(active_cache.close)
                        except BaseException:  # noqa: BLE001
                            if not worker.submit_best_effort(active_cache.close):
                                with suppress(Exception):
                                    active_cache.close()
                    elif not worker.is_stopped:
                        # Queue close behind in-flight work so SQLite closes on its owning thread.
                        if not worker.submit_best_effort(active_cache.close):
                            with suppress(Exception):
                                active_cache.close()
                    else:
                        # Worker already stopped; close directly to avoid WinError 32 handle leaks.
                        with suppress(Exception):
                            active_cache.close()
                elif not self.is_shutting_down:
                    try:
                        await _run_in_daemon_thread(active_cache.close)
                    except BaseException:  # noqa: BLE001
                        with suppress(Exception):
                            active_cache.close()
                else:
                    with suppress(Exception):
                        active_cache.close()
            if job_lock is not None:
                with suppress(Exception):
                    job_lock.release()
            if worker is not None:
                worker.stop()

    def pause_job(self, job_id: str) -> JobSnapshot:
        """Request cooperative pause after the active batch chunk finishes."""
        with self._lifecycle_lock:
            job = self._get_job(job_id)
            if job.snapshot.status in _TERMINAL_STATUSES:
                raise JobConflictError(f"Cannot pause job in status {job.snapshot.status!r}")
            job.pause_event.clear()
            if getattr(job, "chrome_bridge", None) is not None:
                job.chrome_bridge.cancel_pending(
                    "Proses terjemahan dijeda oleh pengguna.",
                    close=False,
                    pause_reason="user",
                )
            if job.snapshot.status == "running":
                self._update_snapshot(
                    job,
                    phase_detail=_PAUSE_PENDING_DETAIL,
                )
            return job.snapshot

    def resume_job(
        self,
        job_id: str,
        *,
        mode: TranslationMode | None = None,
        free_engine: FreeEngineKind | None = None,
        provider: AIProviderKind | None = None,
        model_id: str | None = None,
        base_url: str | None = None,
        billing_tier: BillingTier | None = None,
        register: RegisterKind | None = None,
        temperature: float | None = None,
        extra_params: Mapping[str, Any] | None = None,
        source_lang: str | None = None,
        retry_quarantined: bool = False,
        _precomputed_route_items: tuple[str, list[TranslationItem]] | None = None,
    ) -> JobSnapshot:
        """Resume a paused job, optionally switching mode, free engine, provider, or register."""
        has_override = any(
            v is not None
            for v in (
                mode,
                free_engine,
                provider,
                model_id,
                base_url,
                billing_tier,
                register,
                temperature,
                extra_params,
                source_lang,
            )
        )
        with self._lifecycle_lock:
            if self.is_shutting_down:
                raise JobConflictError("Server sedang dimatikan.")
            job = self._get_job(job_id)
            cancel_flag = getattr(job, "cancel_flag", None)
            cancel_ev = getattr(job, "cancel_event", None)
            if (cancel_flag is not None and cancel_flag.is_set()) or (
                cancel_ev is not None and cancel_ev.is_set()
            ):
                raise JobConflictError("Cannot resume job that is being cancelled")
            running = self.has_running_job()
            if running is not None and running is not job:
                raise JobConflictError(
                    "Tidak dapat melanjutkan tugas karena ada tugas terjemahan lain "
                    "yang sedang berjalan."
                )
            is_terminal = job.snapshot.status in _TERMINAL_STATUSES
            can_retry_terminal = (
                is_terminal and retry_quarantined and job.snapshot.quarantined_units > 0
            )
            if is_terminal and not can_retry_terminal:
                raise JobConflictError(f"Cannot resume job in status {job.snapshot.status!r}")
            if has_override and job.snapshot.status != "paused" and not can_retry_terminal:
                raise JobConflictError("Cannot change mode or provider unless job is paused")
            if (
                job.snapshot.status in ("queued", "running")
                and not has_override
                and not (retry_quarantined and job.snapshot.quarantined_units > 0)
            ):
                if not getattr(job, "_error_pause_pending", False):
                    job.pause_event.set()
                if job.snapshot.phase_detail == _PAUSE_PENDING_DETAIL:
                    self._update_snapshot(job, phase_detail="")
                return job.snapshot

            target_mode: TranslationMode = mode if mode is not None else job.mode
            target_free_engine: FreeEngineKind = (
                free_engine if free_engine is not None else job.free_engine
            )
            target_provider: AIProviderKind = provider if provider is not None else job.provider
            if base_url is not None:
                target_base_url: str | None = base_url
            elif provider is not None and provider != job.provider:
                target_base_url = None
            else:
                target_base_url = job.base_url
            target_billing_tier: BillingTier = (
                billing_tier if billing_tier is not None else job.billing_tier
            )
            target_register: RegisterKind | None = (
                register if register is not None else job.register
            )
            target_temperature: float = (
                float(temperature) if temperature is not None else job.temperature
            )
            target_extra_params: dict[str, Any] = (
                dict(extra_params) if extra_params is not None else dict(job.extra_params)
            )
            if target_mode == "free":
                cand_model: str | None = None
            elif model_id is not None and model_id.strip():
                cand_model = model_id.strip()
            elif (provider is not None and provider != job.provider) or job.mode == "free":
                cand_model = DEFAULT_MODEL_BY_PROVIDER[target_provider]
            else:
                cand_model = job.model_id

        if target_mode == "free":
            if target_free_engine == "chrome_builtin":
                target_model_id = "chrome-translator-api"
                target_provider_label = "chrome_builtin"
            else:
                target_model_id = "clients5+gtx"
                target_provider_label = "google_free"
        else:
            # Validate AI config & API key BEFORE mutating state or waking pause_event.
            ai_cfg = self._build_ai_config(
                target_provider,
                cand_model,
                target_base_url,
                billing_tier=target_billing_tier,
                temperature=target_temperature,
                extra_params=target_extra_params,
            )
            target_model_id = ai_cfg.model_id
            target_provider_label = target_provider

        with self._lifecycle_lock:
            if self.is_shutting_down:
                raise JobConflictError("Server sedang dimatikan.")
            job = self._get_job(job_id)
            cancel_flag = getattr(job, "cancel_flag", None)
            cancel_ev = getattr(job, "cancel_event", None)
            if (cancel_flag is not None and cancel_flag.is_set()) or (
                cancel_ev is not None and cancel_ev.is_set()
            ):
                raise JobConflictError("Cannot resume job that is being cancelled")
            running = self.has_running_job()
            if running is not None and running is not job:
                raise JobConflictError(
                    "Tidak dapat melanjutkan tugas karena ada tugas terjemahan lain "
                    "yang sedang berjalan."
                )
            was_paused = job.snapshot.status == "paused"
            is_terminal_now = job.snapshot.status in _TERMINAL_STATUSES
            can_retry_terminal_now = (
                is_terminal_now and retry_quarantined and job.snapshot.quarantined_units > 0
            )
            if is_terminal_now and not can_retry_terminal_now:
                raise JobConflictError(f"Cannot resume job in status {job.snapshot.status!r}")
            if has_override and not was_paused and not can_retry_terminal_now:
                raise JobConflictError("Cannot change mode or provider unless job is paused")

            job_task = getattr(job, "task", None)
            job_worker = getattr(job, "worker", None)
            job_loop = getattr(job, "loop", None)
            needs_respawn = (
                can_retry_terminal_now
                or (job_task is not None and job_task.done())
                or (retry_quarantined and job_task is None)
                or (
                    was_paused
                    and job_task is None
                    and (job_worker is not None or (job_loop is not None and job_loop.is_running()))
                )
            )
            target_loop: asyncio.AbstractEventLoop | None = None
            cur_loop_running = False
            if needs_respawn:
                try:
                    target_loop = asyncio.get_running_loop()
                    cur_loop_running = True
                except RuntimeError:
                    if job_loop is not None and job_loop.is_running():
                        target_loop = job_loop
                if target_loop is None:
                    raise JobConflictError("Event loop tidak aktif untuk melanjutkan job.")

            if can_retry_terminal_now:
                with self._open_workspace_cache(job.workspace) as local_cache:
                    reset_n = local_cache.reset_quarantined_units(job_id)
                if reset_n <= 0:
                    raise JobConflictError(f"Cannot resume job in status {job.snapshot.status!r}")
                self._bump_artifact_rev(job)
                job.editor_index_rev = -1
                self._update_snapshot(
                    job,
                    status="paused",
                    completed_units=max(0, job.snapshot.completed_units - reset_n),
                    quarantined_units=max(0, job.snapshot.quarantined_units - reset_n),
                )
                was_paused = True
            elif retry_quarantined and job.snapshot.quarantined_units > 0:
                with self._open_workspace_cache(job.workspace) as local_cache:
                    reset_n = local_cache.reset_quarantined_units(job_id)
                if reset_n > 0:
                    self._bump_artifact_rev(job)
                    job.editor_index_rev = -1
                    self._update_snapshot(
                        job,
                        completed_units=max(0, job.snapshot.completed_units - reset_n),
                        quarantined_units=max(0, job.snapshot.quarantined_units - reset_n),
                    )
            prev_source_lang = job.source_lang
            prev_resolved_source_lang = job.resolved_source_lang
            new_source_lang = job.source_lang
            new_resolved_source_lang = job.resolved_source_lang
            if source_lang in ("en", "ja"):
                new_source_lang = source_lang
                new_resolved_source_lang = source_lang
            elif source_lang == "auto":
                new_source_lang = "auto"
                new_resolved_source_lang = (
                    _resolve_detected_source_lang(job.workspace.summary)
                    if job.workspace.summary is not None
                    else job.resolved_source_lang
                )

            source_lang_changed = new_resolved_source_lang != prev_resolved_source_lang or (
                source_lang == "auto" and prev_source_lang != "auto"
            )
            if source_lang_changed:
                job.style_profile = None
                job.profile_is_synthetic_custom = False
                job.editor_state_cache = None
                job.editor_map_names_cache = None
                job.editor_summary_cache = None
                job.editor_index_rev = -1
                self._bump_artifact_rev(job)
                job.source_lang_reset_pending = True

            if job.profile_is_synthetic_custom and target_mode in ("ai", "hybrid"):
                job.style_profile = None
                job.profile_is_synthetic_custom = False

            needs_rebuild = (
                has_override
                or source_lang_changed
                or job.snapshot.pause_reason in ("auth_error", "payment_required", "quota_rpd")
                or (target_mode in ("ai", "hybrid") and job.style_profile is None)
            )
            if needs_rebuild:
                job.backend_dirty = True
                job.pending_resume_config = {
                    "mode": target_mode,
                    "free_engine": target_free_engine,
                    "provider": target_provider,
                    "model_id": target_model_id,
                    "base_url": target_base_url,
                    "billing_tier": target_billing_tier,
                    "register": target_register,
                    "temperature": target_temperature,
                    "extra_params": target_extra_params,
                    "source_lang": new_resolved_source_lang,
                }

            job.source_lang = new_source_lang
            job.resolved_source_lang = new_resolved_source_lang
            job.mode = target_mode
            job.free_engine = target_free_engine
            job.provider = target_provider
            job.model_id = target_model_id
            job.base_url = target_base_url
            job.billing_tier = target_billing_tier
            job.register = target_register
            job.temperature = target_temperature
            job.extra_params = target_extra_params

            if was_paused or has_override:
                if job.source_lang_reset_pending:
                    if (
                        _precomputed_route_items is not None
                        and _precomputed_route_items[0] == new_resolved_source_lang
                    ):
                        route_items = list(_precomputed_route_items[1])
                    else:
                        route_items = list(
                            translation_items_from_parsed(
                                job.workspace.parsed, source_lang=new_resolved_source_lang
                            )
                        )
                else:
                    route_items = list(job.workspace.items)
                ai_units, free_units = _count_route_units(
                    route_items,
                    target_mode,
                    custom_tags=job.workspace.profile.plugins.custom_text_macros,
                    source_lang=job.resolved_source_lang,
                )
                update_kwargs: dict[str, Any] = {
                    "mode": target_mode,
                    "free_engine": target_free_engine,
                    "provider": target_provider_label,
                    "model_id": target_model_id,
                    "billing_tier": target_billing_tier,
                    "style_register": target_register,
                    "source_lang": new_source_lang,
                    "resolved_source_lang": new_resolved_source_lang,
                    "ai_units": ai_units,
                    "free_units": free_units,
                    "pause_reason": None,
                    "error": None,
                }
                if source_lang_changed:
                    update_kwargs.update(
                        {
                            "total_units": len(route_items),
                            "completed_units": 0,
                            "translated_units": 0,
                            "quarantined_units": 0,
                            "skipped_units": 0,
                            "cache_hits": 0,
                            "progress_percent": 0,
                        }
                    )
                if was_paused:
                    update_kwargs["status"] = "running"
                self._update_snapshot(job, **update_kwargs)

            if needs_respawn:
                assert target_loop is not None
                old_worker = job.worker
                if old_worker is not None:
                    with suppress(Exception):
                        old_worker.stop()
                new_worker = _DaemonJobWorker(f"lokarpg-worker-{job_id}")
                job.worker = new_worker
                job.worker_thread = new_worker.thread
                job.loop = target_loop
                job.resume_existing_db = True
                job.editor_state_cache = None
                job.editor_map_names_cache = None
                job.editor_summary_cache = None
                job.editor_index_rev = -1
                self._bump_artifact_rev(job)
                job.cancel_flag.clear()
                job._error_pause_pending = False
                try:
                    new_worker.start()
                    if cur_loop_running:
                        job.cancel_event = asyncio.Event()
                        job.pause_event = asyncio.Event()
                        job.pause_event.set()
                        job.bridge_ready_event = asyncio.Event()
                        job.task = target_loop.create_task(
                            self._run_job(job), name=f"mv-id-{job_id}"
                        )
                    else:

                        def _spawn_on_loop() -> None:
                            job.cancel_event = asyncio.Event()
                            job.pause_event = asyncio.Event()
                            job.pause_event.set()
                            job.bridge_ready_event = asyncio.Event()
                            job.task = target_loop.create_task(
                                self._run_job(job), name=f"mv-id-{job_id}"
                            )

                        target_loop.call_soon_threadsafe(_spawn_on_loop)
                except BaseException:
                    new_worker.stop()
                    self._update_snapshot(job, status="paused", pause_reason="user")
                    raise
                return job.snapshot

            job._error_pause_pending = False
            job.pause_event.set()
            return job.snapshot

    async def resume_job_async(
        self,
        job_id: str,
        *,
        mode: TranslationMode | None = None,
        free_engine: FreeEngineKind | None = None,
        provider: AIProviderKind | None = None,
        model_id: str | None = None,
        base_url: str | None = None,
        billing_tier: BillingTier | None = None,
        register: RegisterKind | None = None,
        temperature: float | None = None,
        extra_params: Mapping[str, Any] | None = None,
        source_lang: str | None = None,
        retry_quarantined: bool = False,
    ) -> JobSnapshot:
        """Resume a job, offloading EN<->JA re-extraction via asyncio.to_thread."""
        extract_args: tuple[ParsedProject, str] | None = None
        if source_lang in ("en", "ja", "auto"):
            with self._lifecycle_lock:
                job = self._jobs.get(job_id)
                if job is not None and job.snapshot.status == "paused":
                    target_lang = (
                        _resolve_detected_source_lang(job.workspace.summary)
                        if source_lang == "auto" and job.workspace.summary is not None
                        else (
                            source_lang if source_lang in ("en", "ja") else job.resolved_source_lang
                        )
                    )
                    if (
                        target_lang != job.resolved_source_lang
                        or (source_lang == "auto" and job.source_lang != "auto")
                        or job.source_lang_reset_pending
                    ):
                        extract_args = (job.workspace.parsed, target_lang)
        precomputed: tuple[str, list[TranslationItem]] | None = None
        if extract_args is not None:
            parsed_obj, target_lang = extract_args
            extracted = await asyncio.to_thread(
                lambda p=parsed_obj, lang=target_lang: list(
                    translation_items_from_parsed(p, source_lang=lang)
                )
            )
            precomputed = (target_lang, extracted)
        return self.resume_job(
            job_id,
            mode=mode,
            free_engine=free_engine,
            provider=provider,
            model_id=model_id,
            base_url=base_url,
            billing_tier=billing_tier,
            register=register,
            temperature=temperature,
            extra_params=extra_params,
            source_lang=source_lang,
            retry_quarantined=retry_quarantined,
            _precomputed_route_items=precomputed,
        )

    def cancel_job(self, job_id: str) -> JobSnapshot:
        """Cooperatively cancel an active or paused job without deadlocking."""
        with self._lifecycle_lock:
            job = self._get_job(job_id)
            if job.snapshot.status in _TERMINAL_STATUSES:
                return job.snapshot
            job.cancel_flag.set()
            job.cancel_event.set()
            job._error_pause_pending = False
            job.pause_event.set()
            if job.chrome_bridge is not None:
                job.chrome_bridge.cancel_pending("Proses terjemahan dibatalkan oleh pengguna.")
            self._update_snapshot(
                job,
                phase_detail="Membatalkan proses & menyimpan progres cache…",
            )
            return job.snapshot

    async def claim_client_batch(
        self,
        job_id: str,
        *,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        """Return next Chrome Translator batch for `job_id`, or `idle`/`done` status."""
        job = self._get_job(job_id)
        if job.snapshot.status in _TERMINAL_STATUSES:
            return {"status": "done"}
        if job.snapshot.status == "paused" or job.free_engine != "chrome_builtin":
            return {"status": "idle"}
        if job.chrome_bridge is None:
            wait_sec = min(1.0, max(0.05, float(timeout)))
            with suppress(TimeoutError):
                await asyncio.wait_for(job.bridge_ready_event.wait(), timeout=wait_sec)
        if job.snapshot.status in _TERMINAL_STATUSES:
            return {"status": "done"}
        bridge = job.chrome_bridge
        if bridge is None or job.snapshot.status == "paused":
            return {"status": "idle"}
        batch = await bridge.claim_next_batch(timeout=timeout)
        if batch is not None:
            return batch
        if job.snapshot.status in _TERMINAL_STATUSES:
            return {"status": "done"}
        return {"status": "idle"}

    async def submit_client_batch(
        self,
        job_id: str,
        *,
        batch_id: str,
        translations: Sequence[str],
        failed_indices: Sequence[int] = (),
        error: str | None = None,
    ) -> dict[str, str]:
        """Deliver browser-translated strings (or error) to the active bridge batch."""
        job = self._get_job(job_id)
        bridge = job.chrome_bridge
        if bridge is None:
            raise JobConflictError("Jembatan Chrome Translator tidak aktif untuk tugas ini.")
        try:
            await bridge.submit_batch_result(
                batch_id,
                translations=translations,
                failed_indices=failed_indices,
                error=error,
            )
        except StaleClientBatchError as exc:
            raise JobConflictError(str(exc)) from exc
        return {"status": "ok"}

    def get_snapshot(self, job_id: str) -> JobSnapshot:
        """Return the latest immutable JobSnapshot for a job."""
        job = self._get_job(job_id)
        if job.snapshot.status in ("running", "paused"):
            return job.snapshot.model_copy(update=self._build_telemetry_fields(job))
        return job.snapshot

    def reserve_subscriber(
        self,
        job_id: str,
        *,
        after_seq: int = 0,
    ) -> _SubscriberQueue | None:
        """Atomically reserve an SSE subscriber slot before sending response headers."""
        self._loop = asyncio.get_running_loop()
        if self.is_shutting_down:
            return None
        eff_after = max(0, int(after_seq)) if isinstance(after_seq, int) else 0
        with self._lifecycle_lock:
            job = self._get_job(job_id)
            if len(job.subscribers) >= _MAX_JOB_SUBSCRIBERS:
                raise JobConflictError("Batas koneksi pemantauan status tugas telah tercapai.")
            queue: _SubscriberQueue = asyncio.Queue(maxsize=64)
            init_seq = job.snapshot.event_seq
            job.subscriber_last_seq[queue] = 0 if eff_after > init_seq else eff_after
            job.subscribers.add(queue)
            return queue

    def release_subscriber(
        self,
        job_id: str,
        queue: _SubscriberQueue,
    ) -> None:
        """Idempotently release a previously reserved SSE subscriber slot."""
        with self._lifecycle_lock:
            job = self._jobs.get(job_id)
            if job is not None:
                job.subscribers.discard(queue)
                job.subscriber_last_seq.pop(queue, None)

    @staticmethod
    def _serialize_delta_snapshot(snapshot: JobSnapshot, last_seq: int) -> str:
        delta_events = [ev for ev in snapshot.recent_events if ev.seq > last_seq]
        delta_snap = (
            snapshot
            if len(delta_events) == len(snapshot.recent_events)
            else snapshot.model_copy(update={"recent_events": delta_events})
        )
        return delta_snap.model_dump_json()

    async def subscribe(
        self,
        job_id: str,
        *,
        after_seq: int = 0,
    ) -> AsyncIterator[tuple[str, str]]:
        """Yield initial snapshot (filtered by after_seq), delta updates, and keepalives."""
        self._loop = asyncio.get_running_loop()
        reserved = _RESERVED_SUB_QUEUE.get()
        eff_after = max(0, int(after_seq)) if isinstance(after_seq, int) else 0
        if self.is_shutting_down:
            if reserved is not None:
                self.release_subscriber(job_id, reserved)
            return
        if reserved is None:
            queue = self.reserve_subscriber(job_id, after_seq=eff_after)
            if queue is None:
                return
        else:
            queue = reserved
        try:
            job = self._get_job(job_id)
            if self.is_shutting_down:
                return
            with self._snapshot_lock_for(job):
                initial_rev = getattr(job, "snapshot_rev", 0)
                base_snap = job.snapshot
                initial_snap = (
                    base_snap.model_copy(update=self._build_telemetry_fields(job))
                    if base_snap.status in ("running", "paused")
                    else base_snap
                )
            if eff_after > initial_snap.event_seq:
                eff_after = 0
            initial_payload = self._serialize_delta_snapshot(initial_snap, eff_after)
            last_seq = initial_snap.event_seq
            last_rev = initial_rev
            with self._lifecycle_lock:
                if queue in job.subscribers:
                    job.subscriber_last_seq[queue] = last_seq
            yield ("snapshot", initial_payload)
            if initial_snap.status in _TERMINAL_STATUSES or self.is_shutting_down:
                return

            sent_terminal = False
            while not self.is_shutting_down:
                try:
                    event_name, snap_rev, snap = await asyncio.wait_for(
                        queue.get(),
                        timeout=self.keepalive_interval,
                    )
                    if event_name == "shutdown" or snap is None or self.is_shutting_down:
                        return
                    if snap_rev <= last_rev and snap.event_seq <= last_seq:
                        if sent_terminal and queue.empty():
                            return
                        continue
                    payload = self._serialize_delta_snapshot(snap, last_seq)
                    last_seq = max(last_seq, snap.event_seq)
                    last_rev = max(last_rev, snap_rev)
                    with self._lifecycle_lock:
                        if queue in job.subscribers:
                            job.subscriber_last_seq[queue] = last_seq
                    yield (event_name, payload)
                    if snap.status in _TERMINAL_STATUSES:
                        sent_terminal = True
                    if sent_terminal and queue.empty():
                        return
                except TimeoutError:
                    if self.is_shutting_down:
                        return
                    yield ("keepalive", "")
                    with self._snapshot_lock_for(job):
                        final_snap = job.snapshot
                    if final_snap.status in _TERMINAL_STATUSES:
                        final_payload = self._serialize_delta_snapshot(final_snap, last_seq)
                        last_seq = max(last_seq, final_snap.event_seq)
                        yield ("snapshot", final_payload)
                        return
        finally:
            self.release_subscriber(job_id, queue)

    async def import_xlsx_for_job(self, job_id: str, xlsx_bytes: bytes) -> int:
        """Import edited `.xlsx` rows as `human_edit` and invalidate cached export artifacts."""
        if len(xlsx_bytes) > MAX_XLSX_BYTES:
            raise UploadTooLargeError(
                f"Uploaded XLSX file exceeds max allowed size ({MAX_XLSX_BYTES} bytes)"
            )
        job = self._get_job(job_id)
        if job.snapshot.status in _ACTIVE_STATUSES or job.snapshot.status == "failed":
            raise JobConflictError(
                f"Tidak dapat mengimpor Excel saat status tugas adalah {job.snapshot.status!r}."
            )
        ws = job.workspace
        if self.has_active_job_for_db(ws.db_path, exclude_job_id=job_id):
            raise JobConflictError(
                "Tidak dapat mengimpor Excel karena ada proses terjemahan aktif untuk game ini."
            )

        def _import_sync() -> int:
            tmp_path: Path | None = None
            try:
                with tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False) as tmp_f:
                    tmp_path = Path(tmp_f.name)
                    tmp_f.write(xlsx_bytes)
                    tmp_f.flush()
                with self._open_workspace_cache(ws) as cache:
                    try:
                        return import_review_xlsx(
                            tmp_path,
                            cache,
                            parsed=ws.parsed,
                            job_id=job_id,
                            allow_overwrite_human=True,
                            source_lang=job.resolved_source_lang,
                        )
                    except ValueError as exc:
                        raise InputValidationError(str(exc)) from exc
                    except KeyError as exc:
                        if "[Content_Types].xml" in str(exc) or "in the archive" in str(exc):
                            raise InputValidationError("Invalid or corrupt XLSX archive") from exc
                        raise
            finally:
                if tmp_path is not None:
                    with suppress(OSError):
                        tmp_path.unlink(missing_ok=True)

        db_key = _norm_db_path(ws.db_path)
        async with self._acquire_db_artifact_locks(ws.db_path) as db_jobs:
            affected_jobs = [
                target for target in db_jobs if target is job or target.snapshot.artifacts_ready
            ]
            if job.snapshot.status in _ACTIVE_STATUSES or job.snapshot.status == "failed":
                raise JobConflictError(
                    f"Tidak dapat mengimpor Excel saat status tugas adalah {job.snapshot.status!r}."
                )
            if self.has_active_job_for_db(ws.db_path, exclude_job_id=job_id):
                raise JobConflictError(
                    "Tidak dapat mengimpor Excel karena ada proses terjemahan aktif untuk game ini."
                )
            imported = await _run_in_daemon_thread(_import_sync)
            with self._artifact_rev_lock:
                self._db_artifact_revs[db_key] = self._db_artifact_revs.get(db_key, 0) + 1
                for target_job in affected_jobs:
                    tid = target_job.snapshot.job_id
                    self._job_artifact_revs[tid] = self._job_artifact_revs.get(tid, 0) + 1
                    target_job.artifact_paths.pop("xlsx_collapsed", None)
            for target_job in affected_jobs:
                self._update_snapshot(target_job, artifacts_dirty=True)
            self._invalidate_editor_cache_for_db(ws.db_path)
            return imported

    async def acquire_pinned_artifact(
        self,
        job_id: str,
        artifact: ArtifactKind,
        *,
        collapsed: bool = False,
    ) -> tuple[Path, str, str, Callable[[], None]]:
        """Resolve and pin an immutable artifact revision inside `artifact_lock`."""
        job = self._get_job(job_id)
        if job.snapshot.status in _ACTIVE_STATUSES or job.snapshot.status == "failed":
            raise JobConflictError(
                f"Artifacts unavailable while job is in status {job.snapshot.status!r}"
            )

        target_key = "xlsx_collapsed" if (artifact == "xlsx" and collapsed) else artifact

        def _needs_rebuild_unlocked() -> bool:
            base_missing = (
                not job.snapshot.artifacts_ready
                or job.snapshot.artifacts_dirty
                or artifact not in job.artifact_paths
                or not job.artifact_paths[artifact].is_file()
            )
            col_missing = target_key == "xlsx_collapsed" and (
                "xlsx_collapsed" not in job.artifact_paths
                or not job.artifact_paths["xlsx_collapsed"].is_file()
            )
            return base_missing or col_missing

        def _pin_locked() -> tuple[Path, str, str, Callable[[], None]]:
            artifact_path = job.artifact_paths.get(target_key)
            if artifact_path is None or not artifact_path.is_file():
                raise JobConflictError("Artefak tidak tersedia; silakan muat ulang.")
            artifact_root = os.path.normpath(str(job.artifact_dir.resolve()))
            resolved_artifact = artifact_path.resolve()
            resolved_str = os.path.normpath(str(resolved_artifact))
            if os.path.commonpath([artifact_root, resolved_str]) != artifact_root:
                raise JobConflictError("Resolved artifact path escaped job artifact directory")

            with self._artifact_rev_lock:
                rev_state = self._get_revision_state_locked(job_id)
                active_rev = rev_state.current_rev
            release_pin = (
                self.pin_artifact_revision(job_id, active_rev) if active_rev > 0 else (lambda: None)
            )
            filename, media_type = _ARTIFACT_META[artifact]
            if artifact == "zip":
                game_title = getattr(getattr(job.workspace, "profile", None), "game_title", None)
                project_root = getattr(job.workspace, "project_root", None)
                filename = build_patch_zip_filename(game_title, project_root)
            return resolved_artifact, filename, media_type, release_pin

        if not _needs_rebuild_unlocked():
            async with job.artifact_lock:
                if not _needs_rebuild_unlocked():
                    return _pin_locked()

        # Acquire L1 db_lock -> L2 artifact_lock before rebuilding dirty/missing artifacts.
        async with self._get_db_lock(job.workspace.db_path), job.artifact_lock:
            if self.has_active_job_for_db(job.workspace.db_path, exclude_job_id=job_id):
                raise JobConflictError(
                    "Artefak tidak dapat disusun saat job lain pada DB yang sama masih aktif."
                )
            rebuilt_base = False
            if (
                not job.snapshot.artifacts_ready
                or job.snapshot.artifacts_dirty
                or artifact not in job.artifact_paths
                or not job.artifact_paths[artifact].is_file()
            ):
                if self.is_shutting_down:
                    raise JobConflictError("Server sedang dimatikan.")
                try:
                    await _run_in_daemon_thread(
                        self._build_artifacts_sync,
                        job,
                        ignore_cancel=True,
                    )
                except _JobCancelledError as exc:
                    raise JobConflictError("Artefak tidak dapat disusun saat ini.") from exc
                rebuilt_base = True
            if target_key == "xlsx_collapsed" and (
                "xlsx_collapsed" not in job.artifact_paths
                or not job.artifact_paths["xlsx_collapsed"].is_file()
            ):
                if self.is_shutting_down:
                    raise JobConflictError("Server sedang dimatikan.")
                try:
                    collapsed_path = await _run_in_daemon_thread(
                        self._build_collapsed_xlsx_sync,
                        job,
                        ignore_cancel=True,
                    )
                except _JobCancelledError as exc:
                    raise JobConflictError("Artefak Excel tidak dapat disusun saat ini.") from exc
                job.artifact_paths["xlsx_collapsed"] = collapsed_path
            if rebuilt_base:
                with self._snapshot_lock_for(job):
                    snap_to_send = job.snapshot
                    rev_to_send = getattr(job, "snapshot_rev", 0)
                self._broadcast(job, "snapshot", snap_to_send, snapshot_rev=rev_to_send)
            return _pin_locked()

    async def get_artifact_path(
        self,
        job_id: str,
        artifact: ArtifactKind,
        *,
        collapsed: bool = False,
    ) -> tuple[Path, str, str]:
        """Return `(path, filename, media_type)` rebuilding dirty artifacts cleanly if needed."""
        resolved_artifact, filename, media_type, release_pin = await self.acquire_pinned_artifact(
            job_id,
            artifact,
            collapsed=collapsed,
        )
        release_pin()
        return resolved_artifact, filename, media_type

    async def get_job_summary(self, job_id: str) -> WebJobSummary:
        """Return structured coverage report, QA flags, and EN->ID sample preview rows."""
        job = self._require_editable_job(job_id)
        if (
            job.summary is not None
            and job.snapshot.artifacts_ready
            and not job.snapshot.artifacts_dirty
        ):
            async with job.artifact_lock:
                if (
                    job.summary is not None
                    and job.snapshot.artifacts_ready
                    and not job.snapshot.artifacts_dirty
                ):
                    return job.summary

        # Acquire L1 db_lock -> L2 artifact_lock before rebuilding summary/artifacts.
        async with self._get_db_lock(job.workspace.db_path), job.artifact_lock:
            if (
                job.summary is None
                or not job.snapshot.artifacts_ready
                or job.snapshot.artifacts_dirty
            ):
                if self.is_shutting_down:
                    raise JobConflictError("Server sedang dimatikan.")
                if self.has_active_job_for_db(job.workspace.db_path, exclude_job_id=job_id):
                    raise JobConflictError(
                        "Ringkasan tidak dapat disusun saat job lain pada DB sama masih aktif."
                    )
                try:
                    await _run_in_daemon_thread(
                        self._build_artifacts_sync,
                        job,
                        ignore_cancel=True,
                    )
                except _JobCancelledError as exc:
                    raise JobConflictError("Ringkasan tugas tidak dapat disusun saat ini.") from exc
                with self._snapshot_lock_for(job):
                    snap_to_send = job.snapshot
                    rev_to_send = getattr(job, "snapshot_rev", 0)
                self._broadcast(job, "snapshot", snap_to_send, snapshot_rev=rev_to_send)
            assert job.summary is not None
            return job.summary

    def _require_editable_job(
        self,
        job_id: str,
        *,
        check_db_conflict: bool = False,
    ) -> _ManagedJob:
        job = self._get_job(job_id)
        if job.snapshot.status in _ACTIVE_STATUSES or job.snapshot.status == "failed":
            raise JobConflictError(
                f"Editor unavailable while job is in status {job.snapshot.status!r}"
            )
        if check_db_conflict and self.has_active_job_for_db(
            job.workspace.db_path, exclude_job_id=job_id
        ):
            raise JobConflictError(
                "Tidak dapat mengubah terjemahan karena ada proses aktif untuk game ini."
            )
        return job

    def _mark_artifacts_dirty(self, job: _ManagedJob) -> None:
        db_key = _norm_db_path(job.workspace.db_path)
        dirty_targets: list[_ManagedJob] = []
        with self._artifact_rev_lock:
            self._db_artifact_revs[db_key] = self._db_artifact_revs.get(db_key, 0) + 1
            for target in self._jobs.values():
                if target is job or (
                    _norm_db_path(target.workspace.db_path) == db_key
                    and target.snapshot.artifacts_ready
                ):
                    tid = target.snapshot.job_id
                    self._job_artifact_revs[tid] = self._job_artifact_revs.get(tid, 0) + 1
                    target.artifact_paths.pop("xlsx_collapsed", None)
                    dirty_targets.append(target)
        for target in dirty_targets:
            self._update_snapshot(target, artifacts_dirty=True)

    @staticmethod
    def _eligible_units(job: _ManagedJob) -> list[TextUnit]:
        return [
            u for u in job.workspace.parsed.units if not u.protected_logic and not u.unsupported
        ]

    @staticmethod
    def _manual_key_for_unit(unit: TextUnit, *, source_lang: str = "en") -> str:
        return _build_unit_manual_xlsx_key(
            unit.unit_id,
            unit.speaker,
            unit.bucket,
            unit.source_text,
            source_lang=source_lang,
        )

    @staticmethod
    def _resolve_unit_states_sync(
        job: _ManagedJob,
        cache: TranslationCache,
        *,
        run_full_qa: bool = True,
    ) -> tuple[
        list[dict[str, Any]],
        dict[str, int],
        TextWidthMeasurer | None,
        float,
    ]:
        ws = job.workspace
        job_id = job.snapshot.job_id
        source_lang = job.resolved_source_lang
        eligible = JobManager._eligible_units(job)
        manual_keys: dict[str, tuple[str, str, str]] = {}
        unit_hashes: dict[str, str] = {}
        tm_keys: list[tuple[str, str]] = []
        for unit in eligible:
            shash = hash_source_text(unit.source_text)
            unit_hashes[unit.unit_id] = shash
            manual_keys[unit.unit_id] = build_unit_manual_keys(unit, source_lang=source_lang)
            tm_keys.append((shash, unit.bucket))

        snapshot = cache.load_resolution_snapshot(
            job_id,
            [key for triple in manual_keys.values() for key in triple],
            tm_keys=tm_keys,
            repair_keys=list(unit_hashes.items()),
            source_lang=source_lang,
        )

        rows: list[dict[str, Any]] = []
        effective_translations: dict[str, str] = {}
        for idx, unit in enumerate(eligible):
            shash = unit_hashes[unit.unit_id]
            k_unit_xlsx, k_xlsx, k_mtool = manual_keys[unit.unit_id]
            prog = snapshot.progress_map.get(unit.unit_id)
            job_entry = snapshot.entries.get(prog.cache_key) if prog and prog.cache_key else None
            manual_entry = snapshot.entries.get(k_unit_xlsx)

            if prog is not None and prog.status == "skipped":
                machine_text = resolve_skipped_unit_text(
                    unit.source_text,
                    source_lang=source_lang,
                    job_entry_text=job_entry.translated_text if job_entry is not None else None,
                )
            elif job_entry is not None:
                machine_text = job_entry.translated_text
            else:
                machine_text = ""

            eff = resolve_effective_translation(
                unit,
                unit_manual_entry=manual_entry,
                xlsx_entry=snapshot.entries.get(k_xlsx),
                mtool_entry=snapshot.entries.get(k_mtool),
                tm_entry=snapshot.human_tm.get((shash, unit.bucket)),
                repair_entry=snapshot.repairs.get((unit.unit_id, shash)),
                prog=prog,
                job_entry=job_entry,
                source_lang=source_lang,
            )

            if not eff.is_quarantined and eff.text:
                effective_translations[unit.unit_id] = eff.text

            rows.append(
                {
                    "unit": unit,
                    "index": idx,
                    "manual_key": k_unit_xlsx,
                    "k_xlsx": k_xlsx,
                    "k_mtool": k_mtool,
                    "source_hash": shash,
                    "manual_entry": manual_entry,
                    "prog": prog,
                    "machine_text": machine_text,
                    "translated_text": eff.text,
                    "origin": eff.origin,
                    "is_edited": eff.is_edited,
                    "is_quarantined": eff.is_quarantined,
                    "has_unit_override": eff.has_unit_override,
                    "source_tier": eff.tier,
                    "base_text": eff.base_text,
                    "base_tier": eff.base_tier,
                }
            )

        qa_flag_map: dict[str, tuple[str, ...]] = {}
        qa_flag_counts: dict[str, int] = {}
        if run_full_qa and effective_translations:
            extra_forbidden = job.custom_qa_rules.qa_forbidden_words if job.custom_qa_rules else ()
            qa_report = run_qa(
                ws.parsed,
                effective_translations,
                style_profile=job.style_profile,
                extra_forbidden_words=extra_forbidden,
                source_lang=source_lang,
            )
            qa_flag_map = {uid: tuple(flags) for uid, flags in qa_report.unit_flags.items()}
            qa_flag_counts = dict(qa_report.flag_counts)

        layout_cfg = resolve_layout_config(ws.profile)
        max_width = layout_cfg.effective_width(has_face=True)
        measurer: TextWidthMeasurer | None = (
            TextWidthMeasurer(ws.profile, config=layout_cfg) if run_full_qa else None
        )
        custom_tags = ws.profile.plugins.custom_text_macros

        for row in rows:
            flags_list = list(qa_flag_map.get(row["unit"].unit_id, ()))
            if measurer is not None and not row["is_quarantined"] and row["translated_text"]:
                line_count, line_overflow = _compute_unit_line_info(
                    row["translated_text"],
                    measurer=measurer,
                    max_width=max_width,
                )
                editor_notes = _detect_editor_soft_notes(
                    row["translated_text"],
                    custom_tags=custom_tags,
                    line_overflow=line_overflow,
                )
                for code in editor_notes:
                    if code not in flags_list:
                        flags_list.append(code)
                        qa_flag_counts[code] = qa_flag_counts.get(code, 0) + 1
            else:
                line_count, line_overflow = 0, False

            flags = tuple(flags_list)
            row["line_count"] = line_count
            row["line_overflow"] = line_overflow
            row["qa_flags"] = flags
            row["status"] = _resolve_editor_row_status(
                row["unit"],
                translated_text=row["translated_text"],
                origin=row["origin"],
                is_edited=row["is_edited"],
                is_quarantined=row["is_quarantined"],
                qa_flags=flags,
            )

        return rows, qa_flag_counts, measurer, max_width

    @staticmethod
    def _to_editor_unit_item(
        row: Mapping[str, Any],
        *,
        custom_tags: tuple[str, ...],
        measurer: TextWidthMeasurer | None,
        max_width: float,
    ) -> EditorUnitItem:
        unit: TextUnit = row["unit"]
        tags = tuple(
            tok.raw
            for tok in tokenize_mv_escapes(unit.source_text, custom_tags=custom_tags)
            if tok.kind != "TEXT"
        )
        if "line_count" in row and "line_overflow" in row:
            line_count = int(row["line_count"])
            line_overflow = bool(row["line_overflow"])
        elif measurer is not None:
            line_count, line_overflow = _compute_unit_line_info(
                row["translated_text"],
                measurer=measurer,
                max_width=max_width,
            )
        else:
            line_count, line_overflow = 0, False
        qa_flags_tuple = tuple(row["qa_flags"])
        return EditorUnitItem(
            unit_id=unit.unit_id,
            index=row["index"],
            file_name=unit.file_name,
            location=unit.location,
            bucket=unit.bucket,
            speaker=unit.speaker,
            source_text=unit.source_text,
            translated_text=row["translated_text"],
            machine_text=row["machine_text"],
            origin=row["origin"],
            status=row["status"],
            qa_flags=qa_flags_tuple,
            severity=classify_qa_flags_severity(qa_flags_tuple) if qa_flags_tuple else None,
            tags=tags,
            line_count=line_count,
            max_lines=4,
            line_overflow=line_overflow,
            has_unit_override=bool(row.get("has_unit_override", False)),
            source_tier=row.get("source_tier", "untranslated"),
            base_text=str(row.get("base_text", "")),
            base_tier=row.get("base_tier", "untranslated"),
            quarantine_reason=(
                str(row["prog"].error_detail or "")
                if row.get("is_quarantined") and row.get("prog") is not None
                else ""
            ),
        )

    @staticmethod
    def _serialize_editor_index_row(
        row: Mapping[str, Any],
        *,
        measurer: TextWidthMeasurer | None,
        max_width: float,
    ) -> dict[str, Any]:
        unit: TextUnit = row["unit"]
        if "line_count" in row and "line_overflow" in row:
            line_count = int(row["line_count"])
            line_overflow = bool(row["line_overflow"])
        elif measurer is not None:
            line_count, line_overflow = _compute_unit_line_info(
                row["translated_text"],
                measurer=measurer,
                max_width=max_width,
            )
        else:
            line_count, line_overflow = 0, False
        qa_flags_tuple = tuple(row["qa_flags"])
        return {
            "unit_id": unit.unit_id,
            "unit_index": int(row["index"]),
            "file_name": unit.file_name,
            "location": unit.location,
            "bucket": unit.bucket,
            "speaker": unit.speaker,
            "source_text": unit.source_text,
            "translated_text": row["translated_text"],
            "machine_text": row["machine_text"],
            "base_text": str(row.get("base_text", "")),
            "origin": row["origin"],
            "status": row["status"],
            "source_tier": row.get("source_tier", "untranslated"),
            "base_tier": row.get("base_tier", "untranslated"),
            "is_edited": bool(row.get("is_edited", False)),
            "is_quarantined": bool(row.get("is_quarantined", False)),
            "has_unit_override": bool(row.get("has_unit_override", False)),
            "qa_flags": qa_flags_tuple,
            "qa_severity": classify_qa_flags_severity(qa_flags_tuple) if qa_flags_tuple else "",
            "line_count": line_count,
            "line_overflow": line_overflow,
            "quarantine_reason": (
                str(row["prog"].error_detail or "")
                if row.get("is_quarantined") and row.get("prog") is not None
                else ""
            ),
        }

    async def list_editor_units(
        self,
        job_id: str,
        *,
        file: str | None = None,
        status: str = "all",
        flag: str | None = None,
        q: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> EditorUnitsResponse:
        """Return paginated editable units backed by SQLite `editor_unit_index`."""
        job = self._require_editable_job(job_id)
        ws = job.workspace
        custom_tags = ws.profile.plugins.custom_text_macros

        def _list_sync() -> EditorUnitsResponse:
            map_names = getattr(job, "editor_map_names_cache", None)
            if map_names is None:
                map_names = _load_map_display_names(ws.project_root)
                job.editor_map_names_cache = map_names

            with self._artifact_rev_lock:
                start_rev = self._current_artifact_rev(job)

            with self._open_workspace_cache(ws) as cache:
                needs_sync = getattr(
                    job, "editor_index_rev", -1
                ) != start_rev or not cache.has_editor_unit_index(job_id)
                if needs_sync:
                    resolved_rows, _, measurer, max_width = self._resolve_unit_states_sync(
                        job, cache, run_full_qa=True
                    )
                    index_rows = [
                        self._serialize_editor_index_row(
                            r,
                            measurer=measurer,
                            max_width=max_width,
                        )
                        for r in resolved_rows
                    ]
                    cache.replace_editor_unit_index(job_id, index_rows)
                    with self._artifact_rev_lock:
                        if self._current_artifact_rev(job) == start_rev:
                            job.editor_index_rev = start_rev
                            job.editor_state_cache = None
                            job.editor_summary_cache = None

                page_data = cache.query_editor_index_page(
                    job_id,
                    file=file,
                    status=status,
                    flag=flag,
                    q=q,
                    limit=limit,
                    offset=offset,
                )

            unit_items_list: list[EditorUnitItem] = []
            for idx_row in page_data["rows"]:
                try:
                    raw_flags = json.loads(idx_row["qa_flags"])
                except (TypeError, ValueError):
                    raw_flags = []
                qa_flags_tuple = tuple(f for f in raw_flags if isinstance(f, str) and f)
                src_text = str(idx_row["source_text"])
                tags = tuple(
                    tok.raw
                    for tok in tokenize_mv_escapes(src_text, custom_tags=custom_tags)
                    if tok.kind != "TEXT"
                )
                unit_items_list.append(
                    EditorUnitItem(
                        unit_id=str(idx_row["unit_id"]),
                        index=int(idx_row["unit_index"]),
                        file_name=str(idx_row["file_name"]),
                        location=str(idx_row["location"]),
                        bucket=idx_row["bucket"],
                        speaker=str(idx_row["speaker"]),
                        source_text=src_text,
                        translated_text=str(idx_row["translated_text"]),
                        machine_text=str(idx_row["machine_text"]),
                        origin=idx_row["origin"],
                        status=idx_row["status"],
                        qa_flags=qa_flags_tuple,
                        severity=(
                            classify_qa_flags_severity(qa_flags_tuple) if qa_flags_tuple else None
                        ),
                        tags=tags,
                        line_count=int(idx_row["line_count"]),
                        max_lines=4,
                        line_overflow=bool(idx_row["line_overflow"]),
                        has_unit_override=bool(idx_row["has_unit_override"]),
                        source_tier=idx_row["source_tier"],
                        base_text=str(idx_row["base_text"]),
                        base_tier=idx_row["base_tier"],
                        quarantine_reason=str(idx_row["quarantine_reason"]),
                    )
                )

            file_summaries = tuple(
                EditorFileSummary(
                    display_name=map_names.get(st["file_name"], ""),
                    **st,
                )
                for st in page_data["file_stats"]
            )
            g_sum = page_data["summary"]
            summary = EditorGlobalSummary(
                total=g_sum["total"],
                translated=g_sum["translated"],
                edited=g_sum["edited"],
                flagged=g_sum["flagged"],
                quarantined=g_sum["quarantined"],
                artifacts_dirty=job.snapshot.artifacts_dirty,
                can_undo_batch=bool(job.editor_undo_stack),
                qa_high_count=g_sum["qa_high_count"],
                qa_medium_count=g_sum["qa_medium_count"],
                qa_low_count=g_sum["qa_low_count"],
            )
            return EditorUnitsResponse(
                job_id=job_id,
                units=tuple(unit_items_list),
                total_filtered=page_data["total_filtered"],
                limit=limit,
                offset=offset,
                files=file_summaries,
                summary=summary,
                qa_flag_counts=page_data["qa_flag_counts"],
                qa_high_count=g_sum["qa_high_count"],
                qa_medium_count=g_sum["qa_medium_count"],
                qa_low_count=g_sum["qa_low_count"],
            )

        async with job.artifact_lock:
            return await _run_in_daemon_thread(_list_sync)

    async def list_skipped_units(
        self,
        job_id: str,
        *,
        file: str | None = None,
        reason: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> SkippedUnitsResponse:
        """Return read-only skipped, protected_logic, and unsupported units with reasons."""
        job = self._require_editable_job(job_id)
        ws = job.workspace
        eff_limit = max(1, min(500, int(limit)))
        eff_offset = max(0, int(offset))

        def _skipped_sync() -> SkippedUnitsResponse:
            items_all: list[SkippedUnitItem] = []
            reasons: dict[str, int] = {}
            with self._open_workspace_cache(ws) as cache:
                prog_map = cache.get_unit_progress_map(job_id)
            for u in ws.parsed.units:
                prog = prog_map.get(u.unit_id)
                u_reason = ""
                if u.unsupported:
                    u_reason = u.unsupported_reason or "unsupported"
                elif u.protected_logic:
                    u_reason = u.lock_reason or "protected_logic"
                elif prog is not None and prog.status == "skipped":
                    u_reason = "skipped_by_pipeline"
                else:
                    continue
                if file and u.file_name != file:
                    continue
                reasons[u_reason] = reasons.get(u_reason, 0) + 1
                if reason and u_reason != reason:
                    continue
                items_all.append(
                    SkippedUnitItem(
                        unit_id=u.unit_id,
                        file_name=u.file_name,
                        location=u.location,
                        speaker=u.speaker,
                        bucket=u.bucket,
                        source_text=u.source_text,
                        reason=u_reason,
                    )
                )
            total = len(items_all)
            page = tuple(items_all[eff_offset : eff_offset + eff_limit])
            return SkippedUnitsResponse(
                job_id=job_id,
                items=page,
                total=total,
                limit=eff_limit,
                offset=eff_offset,
                mz_plugin_commands_skipped=ws.parsed.logic_scan.mz_plugin_command_count,
                commands_skipped_asset_bound=int(
                    getattr(ws.parsed.logic_scan, "commands_skipped_asset_bound", 0)
                ),
                reasons=reasons,
            )

        async with job.artifact_lock:
            return await _run_in_daemon_thread(_skipped_sync)

    @staticmethod
    def _build_dialogue_block_map(parsed: ParsedProject) -> dict[str, Any]:
        block_map: dict[str, Any] = {}
        for blk in parsed.dialogue_blocks:
            for uid in blk.unit_ids:
                block_map[uid] = blk
            if blk.speaker_name_unit_id:
                block_map[blk.speaker_name_unit_id] = blk
        return block_map

    async def get_unit_preview(
        self,
        job_id: str,
        unit_id: str,
        *,
        draft_text: str | None = None,
    ) -> dict[str, Any]:
        """Build WYSIWYG textbox layout, Window.png palette, and face metadata for one unit."""
        job = self._require_editable_job(job_id)
        ws = job.workspace

        def _preview_sync() -> dict[str, Any]:
            unit = next((u for u in ws.parsed.units if u.unit_id == unit_id), None)
            if unit is None:
                raise KeyError(f"Unknown unit_id: {unit_id}")
            block_map = self._build_dialogue_block_map(ws.parsed)
            blk = block_map.get(unit_id)

            face_name = ""
            face_index = 0
            window_bg = 0
            window_pos = 2
            speaker_name = unit.speaker if unit.speaker != "NARRATOR" else ""
            max_lines = 4
            if blk is not None:
                params = blk.header_parameters
                if len(params) > 0 and isinstance(params[0], str):
                    face_name = params[0].strip()
                if len(params) > 1 and type(params[1]) is int and 0 <= params[1] <= 7:
                    face_index = params[1]
                if len(params) > 2 and type(params[2]) is int:
                    window_bg = params[2]
                if len(params) > 3 and type(params[3]) is int:
                    window_pos = params[3]
                if len(params) > 4 and isinstance(params[4], str) and params[4].strip():
                    speaker_name = params[4].strip()
                if blk.layout_rows is not None and blk.layout_rows > 0:
                    max_lines = int(blk.layout_rows)

            has_face = bool(face_name)
            if draft_text is not None:
                active_text = draft_text
            else:
                with self._open_workspace_cache(ws) as cache:
                    prog_map = cache.get_unit_progress_map(job_id)
                    prog = prog_map.get(unit_id)
                    entry = cache.get_translation(prog.cache_key) if prog is not None else None
                active_text = (
                    entry.translated_text
                    if entry is not None and entry.translated_text
                    else unit.source_text
                )

            sys_meta = read_system_preview_meta(ws.project_root)
            enc_key = sys_meta.get("encryption_key", "")
            palette = extract_window_palette(ws.project_root, encryption_key=enc_key)
            layout_cfg = resolve_layout_config(
                ws.profile,
                layout_profile=getattr(job, "layout_profile", "default"),
                save_safe=bool(getattr(job, "save_safe", False)),
            )
            measurer = TextWidthMeasurer(ws.profile, config=layout_cfg)
            layout = build_preview_layout(
                active_text,
                layout_cfg,
                measurer,
                has_face=has_face,
                palette=palette,
                max_lines=max_lines,
            )
            face_url = (
                f"/api/jobs/{quote(job_id, safe='')}/assets/face"
                f"?name={quote(face_name, safe='')}&index={face_index}"
                if has_face
                else None
            )
            return {
                "job_id": job_id,
                "unit_id": unit_id,
                "file_name": unit.file_name,
                "location": unit.location,
                "game_title": ws.profile.game_title or sys_meta.get("game_title", ""),
                "engine": ws.profile.engine,
                "engine_display_name": ws.profile.engine_display_name,
                "speaker": speaker_name,
                "source_text": unit.source_text,
                "preview_text": active_text,
                "has_face": has_face,
                "face_name": face_name,
                "face_index": face_index,
                "face_url": face_url,
                "window_background": window_bg,
                "window_position": window_pos,
                "palette": palette,
                "layout": layout,
            }

        async with job.artifact_lock:
            return await _run_in_daemon_thread(_preview_sync)

    async def get_face_asset_png(
        self,
        job_id: str,
        face_name: str,
        face_index: int,
    ) -> bytes | None:
        """Return decrypted, cropped 144x144 PNG bytes for one face portrait in the job project."""
        job = self._require_editable_job(job_id)
        ws = job.workspace

        def _face_sync() -> bytes | None:
            sys_meta = read_system_preview_meta(ws.project_root)
            enc_key = sys_meta.get("encryption_key", "")
            return load_face_portrait_png(
                ws.project_root,
                face_name,
                face_index,
                encryption_key=enc_key,
            )

        async with job.artifact_lock:
            return await _run_in_daemon_thread(_face_sync)

    @asynccontextmanager
    async def _acquire_db_artifact_locks(self, db_path: Path) -> AsyncIterator[list[_ManagedJob]]:
        """Acquire Level-1 `db_lock` then Level-2 `artifact_lock`s in deterministic job_id order."""
        db_key = _norm_db_path(db_path)
        async with self._get_db_lock(db_path):
            with self._lifecycle_lock:
                affected_jobs = [
                    target
                    for target in self._jobs.values()
                    if _norm_db_path(target.workspace.db_path) == db_key
                ]
            affected_jobs.sort(key=lambda item: item.snapshot.job_id)
            async with AsyncExitStack() as stack:
                for target_job in affected_jobs:
                    await stack.enter_async_context(target_job.artifact_lock)
                yield affected_jobs

    @staticmethod
    def _get_editor_qa_context(job: _ManagedJob) -> tuple[_QAContext, tuple[str, ...]]:
        """Return a cached `_QAContext` keyed by lang, profile, glossary, and protected terms."""
        ws = job.workspace
        source_lang = job.resolved_source_lang
        style_profile = job.style_profile
        protected_db = tuple(ws.profile.database.protected_terms)
        script_leak_exempt = build_script_leak_exempt_terms(
            ws.profile.database.terms_by_table,
            style_profile,
            source_lang,
        )
        profile_key = (
            (style_profile.profile_hash(), style_profile.glossary_hash())
            if style_profile is not None
            else None
        )
        cache_key = (source_lang, profile_key, protected_db, script_leak_exempt)
        cached = job.qa_context_cache
        if cached is not None and cached[0] == cache_key:
            return cached[1], protected_db
        ctx = _QAContext(
            protected_db,
            style_profile,
            source_lang=source_lang,
            script_leak_exempt_terms=script_leak_exempt,
        )
        job.qa_context_cache = (cache_key, ctx)
        return ctx, protected_db

    async def update_editor_unit(
        self,
        job_id: str,
        unit_id: str,
        translated_text: str,
    ) -> EditorUnitMutationResponse:
        """Validate one edited translation, write only to `unit_manual_key`, and mark dirty."""
        job = self._require_editable_job(job_id, check_db_conflict=True)
        ws = job.workspace
        eligible = self._eligible_units(job)
        unit = next((u for u in eligible if u.unit_id == unit_id), None)
        if unit is None:
            raise UnitNotFoundError(f"Unknown unit_id: {unit_id}")

        enable_mz_slug = ws.profile.engine != "mv"
        custom_tags = ws.profile.plugins.custom_text_macros
        validation = validate_translation(
            unit.source_text,
            translated_text,
            bucket=unit.bucket,
            source_lang=job.resolved_source_lang,
            custom_tags=custom_tags,
            enable_mz_slug_macros=enable_mz_slug,
        )
        if not validation.valid:
            raise EditorValidationError([iss.message for iss in validation.issues])

        extra_forbidden = job.custom_qa_rules.qa_forbidden_words if job.custom_qa_rules else ()

        def _save_sync() -> tuple[EditorUnitMutationResponse, bool, int]:
            manual_key = self._manual_key_for_unit(unit, source_lang=job.resolved_source_lang)
            entry = _build_editor_cache_entry(
                unit,
                manual_key,
                translated_text,
                source_lang=job.resolved_source_lang,
            )
            qa_ctx, protected_db = self._get_editor_qa_context(job)
            qa_issues = check_unit_qa(
                unit,
                translated_text,
                style_profile=job.style_profile,
                protected_terms=protected_db,
                _qa_context=qa_ctx,
                extra_forbidden_words=extra_forbidden,
                source_lang=job.resolved_source_lang,
                custom_tags=custom_tags,
                enable_mz_slug_macros=enable_mz_slug,
            )
            index_base_rev = -1
            cache_committed = False
            try:
                with self._open_workspace_cache(ws) as cache:
                    cache.upsert_translations([entry], allow_overwrite_human=True)
                    cache_committed = True
                    index_synced = False
                    cached = job.editor_state_cache
                    if cached is not None:
                        rows, qa_flag_counts, measurer, max_width = cached
                        row = next(r for r in rows if r["unit"].unit_id == unit_id)
                        old_flags = tuple(row.get("qa_flags", ()))
                        if measurer is None:
                            layout_cfg = resolve_layout_config(ws.profile)
                            measurer = TextWidthMeasurer(ws.profile, config=layout_cfg)
                            max_width = layout_cfg.effective_width(has_face=True)
                        line_count, line_overflow = _compute_unit_line_info(
                            translated_text,
                            measurer=measurer,
                            max_width=max_width,
                        )
                        editor_notes = _detect_editor_soft_notes(
                            translated_text,
                            custom_tags=custom_tags,
                            line_overflow=line_overflow,
                        )
                        new_flags = tuple(
                            dict.fromkeys([*(iss.code for iss in qa_issues), *editor_notes])
                        )
                        row["manual_entry"] = entry
                        row["translated_text"] = translated_text
                        row["origin"] = "human_edit"
                        row["is_edited"] = True
                        row["is_quarantined"] = False
                        row["has_unit_override"] = True
                        row["source_tier"] = "unit_manual"
                        row["line_count"] = line_count
                        row["line_overflow"] = line_overflow
                        row["qa_flags"] = new_flags
                        row["status"] = "edited"
                        _update_qa_flag_counts(qa_flag_counts, old_flags, new_flags)
                        job.editor_summary_cache = None
                    else:
                        rows, _, measurer, max_width = self._resolve_unit_states_sync(
                            job, cache, run_full_qa=False
                        )
                        row = next(r for r in rows if r["unit"].unit_id == unit_id)
                        layout_cfg = resolve_layout_config(ws.profile)
                        measurer = TextWidthMeasurer(ws.profile, config=layout_cfg)
                        max_width = layout_cfg.effective_width(has_face=True)
                        line_count, line_overflow = _compute_unit_line_info(
                            translated_text,
                            measurer=measurer,
                            max_width=max_width,
                        )
                        row["line_count"] = line_count
                        row["line_overflow"] = line_overflow
                        editor_notes = _detect_editor_soft_notes(
                            translated_text,
                            custom_tags=custom_tags,
                            line_overflow=line_overflow,
                        )
                        new_flags = tuple(
                            dict.fromkeys([*(iss.code for iss in qa_issues), *editor_notes])
                        )
                        row["qa_flags"] = new_flags
                        row["status"] = "edited"
                        row["is_edited"] = True
                        row["is_quarantined"] = False
                        row["has_unit_override"] = True
                        row["source_tier"] = "unit_manual"
                        index_synced = False
                        cur_rev = self._current_artifact_rev(job)
                        if getattr(job, "editor_index_rev", -1) == cur_rev and (
                            cache.has_editor_unit_index(job_id)
                        ):
                            index_base_rev = cur_rev
                            cache.upsert_editor_unit_index_row(
                                job_id,
                                self._serialize_editor_index_row(
                                    row,
                                    measurer=measurer,
                                    max_width=max_width,
                                ),
                            )
                            index_synced = True
                        else:
                            job.editor_index_rev = -1
                item = self._to_editor_unit_item(
                    row, custom_tags=custom_tags, measurer=measurer, max_width=max_width
                )
                warnings = (
                    *(f"{iss.code}: {iss.detail}" for iss in qa_issues),
                    *(f"{code}: {_EDITOR_NOTE_DETAILS[code]}" for code in editor_notes),
                )
                return (
                    EditorUnitMutationResponse(
                        unit=item,
                        artifacts_dirty=True,
                        can_undo_batch=bool(job.editor_undo_stack),
                        warnings=warnings,
                    ),
                    index_synced,
                    index_base_rev,
                )
            except BaseException:
                if cache_committed:
                    self._invalidate_editor_post_commit_failure(job, ws.db_path)
                raise

        async with self._acquire_db_artifact_locks(ws.db_path):
            if job.snapshot.status in _ACTIVE_STATUSES:
                raise JobConflictError(
                    "Tidak dapat mengedit terjemahan saat proses terjemahan sedang aktif."
                )
            if self.has_active_job_for_db(ws.db_path, exclude_job_id=job_id):
                raise JobConflictError(
                    "Tidak dapat mengedit terjemahan karena ada proses terjemahan aktif "
                    "untuk game ini."
                )
            result, index_synced, index_base_rev = await _run_in_daemon_thread(_save_sync)
            self._invalidate_editor_cache_for_db(ws.db_path, exclude_job=job)
            self._mark_artifacts_dirty(job)
            if index_synced and index_base_rev >= 0:
                with self._artifact_rev_lock:
                    expected_rev = index_base_rev + 2
                    if self._current_artifact_rev(job) == expected_rev:
                        job.editor_index_rev = expected_rev
                    else:
                        job.editor_index_rev = -1
            else:
                job.editor_index_rev = -1
            return result

    async def reset_editor_unit(self, job_id: str, unit_id: str) -> EditorUnitMutationResponse:
        """Delete `unit_manual_key` for one unit so it falls back to machine translation."""
        job = self._require_editable_job(job_id, check_db_conflict=True)
        ws = job.workspace
        eligible = self._eligible_units(job)
        unit = next((u for u in eligible if u.unit_id == unit_id), None)
        if unit is None:
            raise UnitNotFoundError(f"Unknown unit_id: {unit_id}")

        custom_tags = ws.profile.plugins.custom_text_macros
        extra_forbidden = job.custom_qa_rules.qa_forbidden_words if job.custom_qa_rules else ()

        def _reset_sync() -> tuple[EditorUnitMutationResponse, bool]:
            manual_key = self._manual_key_for_unit(unit, source_lang=job.resolved_source_lang)
            cache_committed = False
            try:
                with self._open_workspace_cache(ws) as cache:
                    deleted = cache.delete_translation(manual_key)
                    cache_committed = bool(deleted)
                    cached = job.editor_state_cache
                    if cached is not None:
                        rows, qa_flag_counts, measurer, max_width = cached
                        row = next(r for r in rows if r["unit"].unit_id == unit_id)
                        old_flags = tuple(row.get("qa_flags", ()))
                        source_lang = job.resolved_source_lang
                        shash = row.get("source_hash") or hash_source_text(unit.source_text)
                        k_unit, k_xlsx, k_mtool = build_unit_manual_keys(
                            unit, source_lang=source_lang
                        )
                        unit_snap = cache.load_resolution_snapshot(
                            job.snapshot.job_id,
                            [k_unit, k_xlsx, k_mtool],
                            tm_keys=[(shash, unit.bucket)],
                            repair_keys=[(unit.unit_id, shash)],
                            source_lang=source_lang,
                            unit_ids=[unit.unit_id],
                        )
                        prog = unit_snap.progress_map.get(unit.unit_id) or row["prog"]
                        job_entry = (
                            unit_snap.entries.get(prog.cache_key)
                            if prog and prog.cache_key
                            else None
                        )
                        eff = resolve_effective_translation(
                            unit,
                            unit_manual_entry=unit_snap.entries.get(k_unit),
                            xlsx_entry=unit_snap.entries.get(k_xlsx),
                            mtool_entry=unit_snap.entries.get(k_mtool),
                            tm_entry=unit_snap.human_tm.get((shash, unit.bucket)),
                            repair_entry=unit_snap.repairs.get((unit.unit_id, shash)),
                            prog=prog,
                            job_entry=job_entry,
                            source_lang=source_lang,
                        )
                        row["prog"] = prog
                        row["manual_entry"] = unit_snap.entries.get(k_unit)
                        row["translated_text"] = eff.text
                        row["origin"] = eff.origin
                        row["is_edited"] = eff.is_edited
                        row["is_quarantined"] = eff.is_quarantined
                        row["has_unit_override"] = eff.has_unit_override
                        row["source_tier"] = eff.tier
                        row["base_text"] = eff.base_text
                        row["base_tier"] = eff.base_tier
                        if eff.text and not eff.is_quarantined:
                            if measurer is None:
                                layout_cfg = resolve_layout_config(ws.profile)
                                measurer = TextWidthMeasurer(ws.profile, config=layout_cfg)
                                max_width = layout_cfg.effective_width(has_face=True)
                            line_count, line_overflow = _compute_unit_line_info(
                                eff.text,
                                measurer=measurer,
                                max_width=max_width,
                            )
                            qa_ctx, protected_db = self._get_editor_qa_context(job)
                            enable_mz_slug = ws.profile.engine != "mv"
                            qa_issues = check_unit_qa(
                                unit,
                                eff.text,
                                style_profile=job.style_profile,
                                protected_terms=protected_db,
                                _qa_context=qa_ctx,
                                extra_forbidden_words=extra_forbidden,
                                source_lang=source_lang,
                                custom_tags=custom_tags,
                                enable_mz_slug_macros=enable_mz_slug,
                            )
                            editor_notes = _detect_editor_soft_notes(
                                eff.text,
                                custom_tags=custom_tags,
                                line_overflow=line_overflow,
                            )
                            new_flags: tuple[str, ...] = tuple(
                                dict.fromkeys([*(iss.code for iss in qa_issues), *editor_notes])
                            )
                        else:
                            line_count, line_overflow = 0, False
                            new_flags = ()
                        row["line_count"] = line_count
                        row["line_overflow"] = line_overflow
                        row["qa_flags"] = new_flags
                        row["status"] = _resolve_editor_row_status(
                            unit,
                            translated_text=eff.text,
                            origin=eff.origin,
                            is_edited=eff.is_edited,
                            is_quarantined=eff.is_quarantined,
                            qa_flags=new_flags,
                        )
                        _update_qa_flag_counts(qa_flag_counts, old_flags, new_flags)
                        job.editor_summary_cache = None
                    else:
                        rows, _, measurer, max_width = self._resolve_unit_states_sync(
                            job, cache, run_full_qa=False
                        )
                        row = next(r for r in rows if r["unit"].unit_id == unit_id)
                        if row["translated_text"] and not row["is_quarantined"]:
                            layout_cfg = resolve_layout_config(ws.profile)
                            measurer = TextWidthMeasurer(ws.profile, config=layout_cfg)
                            max_width = layout_cfg.effective_width(has_face=True)
                            line_count, line_overflow = _compute_unit_line_info(
                                row["translated_text"],
                                measurer=measurer,
                                max_width=max_width,
                            )
                            row["line_count"] = line_count
                            row["line_overflow"] = line_overflow
                            qa_ctx, protected_db = self._get_editor_qa_context(job)
                            enable_mz_slug = ws.profile.engine != "mv"
                            qa_issues = check_unit_qa(
                                unit,
                                row["translated_text"],
                                style_profile=job.style_profile,
                                protected_terms=protected_db,
                                _qa_context=qa_ctx,
                                extra_forbidden_words=extra_forbidden,
                                source_lang=job.resolved_source_lang,
                                custom_tags=custom_tags,
                                enable_mz_slug_macros=enable_mz_slug,
                            )
                            editor_notes = _detect_editor_soft_notes(
                                row["translated_text"],
                                custom_tags=custom_tags,
                                line_overflow=line_overflow,
                            )
                            row["qa_flags"] = tuple(
                                dict.fromkeys([*(iss.code for iss in qa_issues), *editor_notes])
                            )
                            if row["qa_flags"] and row["status"] == "translated":
                                row["status"] = "flagged"
                item = self._to_editor_unit_item(
                    row, custom_tags=custom_tags, measurer=measurer, max_width=max_width
                )
                dirty = bool(deleted or job.snapshot.artifacts_dirty)
                return (
                    EditorUnitMutationResponse(
                        unit=item,
                        artifacts_dirty=dirty,
                        can_undo_batch=bool(job.editor_undo_stack),
                    ),
                    deleted,
                )
            except BaseException:
                if cache_committed:
                    self._invalidate_editor_post_commit_failure(job, ws.db_path)
                raise

        async with self._acquire_db_artifact_locks(ws.db_path):
            if job.snapshot.status in _ACTIVE_STATUSES:
                raise JobConflictError(
                    "Tidak dapat mereset terjemahan saat proses terjemahan sedang aktif."
                )
            if self.has_active_job_for_db(ws.db_path, exclude_job_id=job_id):
                raise JobConflictError(
                    "Tidak dapat mereset terjemahan karena ada proses terjemahan aktif "
                    "untuk game ini."
                )
            result, deleted = await _run_in_daemon_thread(_reset_sync)
            if deleted:
                self._invalidate_editor_cache_for_db(ws.db_path, exclude_job=job)
                job.editor_index_rev = -1
                self._mark_artifacts_dirty(job)
            return result

    async def reject_editor_repair(self, job_id: str, unit_id: str) -> EditorUnitMutationResponse:
        """Mark a unit's repair `user_rejected`, revert to MT, and block re-repair."""
        job = self._require_editable_job(job_id, check_db_conflict=True)
        ws = job.workspace
        eligible = self._eligible_units(job)
        unit = next((u for u in eligible if u.unit_id == unit_id), None)
        if unit is None:
            raise UnitNotFoundError(f"Unknown unit_id: {unit_id}")

        custom_tags = ws.profile.plugins.custom_text_macros
        enable_mz_slug = getattr(ws.profile, "engine", "mv") != "mv"
        extra_forbidden = job.custom_qa_rules.qa_forbidden_words if job.custom_qa_rules else ()

        def _reject_sync() -> tuple[EditorUnitMutationResponse, bool]:
            source_lang = job.resolved_source_lang
            shash = hash_source_text(unit.source_text)
            cache_committed = False
            try:
                with self._open_workspace_cache(ws) as cache:
                    existing_repairs = cache.get_unit_repairs_batch(
                        job.snapshot.job_id, source_lang, [(unit.unit_id, shash)]
                    )
                    prev = existing_repairs.get((unit.unit_id, shash))
                    already_user_rejected = (
                        prev is not None
                        and prev.status == "rejected"
                        and prev.last_error == "user_rejected"
                    )
                    if not already_user_rejected:
                        prog_map = cache.get_unit_progress_map(job.snapshot.job_id)
                        prog_now = prog_map.get(unit.unit_id)
                        job_entry_now = (
                            cache.get_translations_batch([prog_now.cache_key]).get(
                                prog_now.cache_key
                            )
                            if prog_now and prog_now.cache_key
                            else None
                        )
                        original_mt = (
                            prev.original_text
                            if prev is not None and prev.original_text
                            else (
                                job_entry_now.translated_text if job_entry_now is not None else ""
                            )
                        )
                        reject_rec = UnitRepairRecord(
                            job_id=job.snapshot.job_id,
                            unit_id=unit.unit_id,
                            source_lang=source_lang,
                            source_hash=shash,
                            status="rejected",
                            origin_tier=prev.origin_tier if prev is not None else "mt",
                            original_text=original_mt,
                            repaired_text=None,
                            qa_flags_before=prev.qa_flags_before if prev is not None else (),
                            qa_flags_after=prev.qa_flags_before if prev is not None else (),
                            provider=prev.provider if prev is not None else (job.provider or ""),
                            model=prev.model if prev is not None else (job.model_id or ""),
                            prompt_version=prev.prompt_version if prev is not None else "v1",
                            attempts=max(1, prev.attempts) if prev is not None else 1,
                            last_error="user_rejected",
                        )
                        cache.upsert_unit_repairs([reject_rec])
                        cache_committed = True

                    cached = job.editor_state_cache
                    if cached is not None:
                        rows, qa_flag_counts, measurer, max_width = cached
                        row = next(r for r in rows if r["unit"].unit_id == unit_id)
                        old_flags = tuple(row.get("qa_flags", ()))
                        k_unit, k_xlsx, k_mtool = build_unit_manual_keys(
                            unit, source_lang=source_lang
                        )
                        unit_snap = cache.load_resolution_snapshot(
                            job.snapshot.job_id,
                            [k_unit, k_xlsx, k_mtool],
                            tm_keys=[(shash, unit.bucket)],
                            repair_keys=[(unit.unit_id, shash)],
                            source_lang=source_lang,
                            unit_ids=[unit.unit_id],
                        )
                        prog = unit_snap.progress_map.get(unit.unit_id) or row["prog"]
                        job_entry = (
                            unit_snap.entries.get(prog.cache_key)
                            if prog and prog.cache_key
                            else None
                        )
                        eff = resolve_effective_translation(
                            unit,
                            unit_manual_entry=unit_snap.entries.get(k_unit),
                            xlsx_entry=unit_snap.entries.get(k_xlsx),
                            mtool_entry=unit_snap.entries.get(k_mtool),
                            tm_entry=unit_snap.human_tm.get((shash, unit.bucket)),
                            repair_entry=unit_snap.repairs.get((unit.unit_id, shash)),
                            prog=prog,
                            job_entry=job_entry,
                            source_lang=source_lang,
                        )
                        row["prog"] = prog
                        row["manual_entry"] = unit_snap.entries.get(k_unit)
                        row["translated_text"] = eff.text
                        row["origin"] = eff.origin
                        row["is_edited"] = eff.is_edited
                        row["is_quarantined"] = eff.is_quarantined
                        row["has_unit_override"] = eff.has_unit_override
                        row["source_tier"] = eff.tier
                        row["base_text"] = eff.base_text
                        row["base_tier"] = eff.base_tier
                        if eff.text and not eff.is_quarantined:
                            if measurer is None:
                                layout_cfg = resolve_layout_config(ws.profile)
                                measurer = TextWidthMeasurer(ws.profile, config=layout_cfg)
                                max_width = layout_cfg.effective_width(has_face=True)
                            line_count, line_overflow = _compute_unit_line_info(
                                eff.text,
                                measurer=measurer,
                                max_width=max_width,
                            )
                            qa_ctx, protected_db = self._get_editor_qa_context(job)
                            qa_issues = check_unit_qa(
                                unit,
                                eff.text,
                                style_profile=job.style_profile,
                                protected_terms=protected_db,
                                _qa_context=qa_ctx,
                                extra_forbidden_words=extra_forbidden,
                                source_lang=source_lang,
                                custom_tags=custom_tags,
                                enable_mz_slug_macros=enable_mz_slug,
                            )
                            editor_notes = _detect_editor_soft_notes(
                                eff.text,
                                custom_tags=custom_tags,
                                line_overflow=line_overflow,
                            )
                            new_flags: tuple[str, ...] = tuple(
                                dict.fromkeys([*(iss.code for iss in qa_issues), *editor_notes])
                            )
                        else:
                            line_count, line_overflow = 0, False
                            new_flags = ()
                        row["line_count"] = line_count
                        row["line_overflow"] = line_overflow
                        row["qa_flags"] = new_flags
                        row["status"] = _resolve_editor_row_status(
                            unit,
                            translated_text=eff.text,
                            origin=eff.origin,
                            is_edited=eff.is_edited,
                            is_quarantined=eff.is_quarantined,
                            qa_flags=new_flags,
                        )
                        _update_qa_flag_counts(qa_flag_counts, old_flags, new_flags)
                        job.editor_summary_cache = None
                    else:
                        rows, _, measurer, max_width = self._resolve_unit_states_sync(
                            job, cache, run_full_qa=False
                        )
                        row = next(r for r in rows if r["unit"].unit_id == unit_id)
                        if row["translated_text"] and not row["is_quarantined"]:
                            layout_cfg = resolve_layout_config(ws.profile)
                            measurer = TextWidthMeasurer(ws.profile, config=layout_cfg)
                            max_width = layout_cfg.effective_width(has_face=True)
                            line_count, line_overflow = _compute_unit_line_info(
                                row["translated_text"],
                                measurer=measurer,
                                max_width=max_width,
                            )
                            row["line_count"] = line_count
                            row["line_overflow"] = line_overflow
                            qa_ctx, protected_db = self._get_editor_qa_context(job)
                            qa_issues = check_unit_qa(
                                unit,
                                row["translated_text"],
                                style_profile=job.style_profile,
                                protected_terms=protected_db,
                                _qa_context=qa_ctx,
                                extra_forbidden_words=extra_forbidden,
                                source_lang=source_lang,
                                custom_tags=custom_tags,
                                enable_mz_slug_macros=enable_mz_slug,
                            )
                            editor_notes = _detect_editor_soft_notes(
                                row["translated_text"],
                                custom_tags=custom_tags,
                                line_overflow=line_overflow,
                            )
                            row["qa_flags"] = tuple(
                                dict.fromkeys([*(iss.code for iss in qa_issues), *editor_notes])
                            )
                            if row["qa_flags"] and row["status"] == "translated":
                                row["status"] = "flagged"
                item = self._to_editor_unit_item(
                    row, custom_tags=custom_tags, measurer=measurer, max_width=max_width
                )
                changed = not already_user_rejected
                dirty = bool(changed or job.snapshot.artifacts_dirty)
                return (
                    EditorUnitMutationResponse(
                        unit=item,
                        artifacts_dirty=dirty,
                        can_undo_batch=bool(job.editor_undo_stack),
                    ),
                    changed,
                )
            except BaseException:
                if cache_committed:
                    self._invalidate_editor_post_commit_failure(job, ws.db_path)
                raise

        async with self._acquire_db_artifact_locks(ws.db_path):
            if job.snapshot.status in _ACTIVE_STATUSES:
                raise JobConflictError(
                    "Tidak dapat menolak auto-repair saat proses terjemahan sedang aktif."
                )
            if self.has_active_job_for_db(ws.db_path, exclude_job_id=job_id):
                raise JobConflictError(
                    "Tidak dapat menolak auto-repair karena ada proses terjemahan aktif "
                    "untuk game ini."
                )
            result, changed = await _run_in_daemon_thread(_reject_sync)
            if changed:
                self._invalidate_editor_cache_for_db(ws.db_path, exclude_job=job)
                job.editor_index_rev = -1
                self._mark_artifacts_dirty(job)
            return result

    async def preview_replace_units(
        self,
        job_id: str,
        *,
        find: str,
        replace: str,
        scope: EditorScope = "all",
        file_name: str | None = None,
        case_sensitive: bool = False,
        whole_word: bool = False,
    ) -> EditorReplacePreviewResponse:
        """Preview tag-safe Find & Replace strictly on `TEXT` tokens."""
        job = self._require_editable_job(job_id)
        pattern = _compile_replace_pattern(
            find, case_sensitive=case_sensitive, whole_word=whole_word
        )
        if scope == "file" and not file_name:
            raise InputValidationError("file_name wajib diisi saat scope='file'.")
        ws = job.workspace
        custom_tags = ws.profile.plugins.custom_text_macros
        enable_mz_slug = ws.profile.engine != "mv"

        def _preview_sync() -> EditorReplacePreviewResponse:
            with self._open_workspace_cache(ws) as cache:
                rows, _, _, _ = self._resolve_unit_states_sync(job, cache, run_full_qa=False)
            match_count = 0
            unit_count = 0
            samples: list[EditorReplaceSample] = []
            matched_changes: list[tuple[str, str, str]] = []
            for row in rows:
                u: TextUnit = row["unit"]
                if scope == "file" and u.file_name != file_name:
                    continue
                cur = row["translated_text"]
                if not cur or row["is_quarantined"] or row["origin"] == "skipped":
                    continue
                new_text, count = _replace_text_tokens_safe(
                    cur,
                    pattern,
                    replace,
                    custom_tags=custom_tags,
                    enable_mz_slug_macros=enable_mz_slug,
                )
                if count > 0 and new_text != cur:
                    if not validate_translation(
                        u.source_text,
                        new_text,
                        bucket=u.bucket,
                        source_lang=job.resolved_source_lang,
                        custom_tags=custom_tags,
                        enable_mz_slug_macros=enable_mz_slug,
                    ).valid:
                        continue
                    match_count += count
                    unit_count += 1
                    matched_changes.append((u.unit_id, cur, new_text))
                    if len(samples) < 50:
                        samples.append(
                            EditorReplaceSample(
                                unit_id=u.unit_id,
                                file_name=u.file_name,
                                before=cur,
                                after=new_text,
                            )
                        )
            preview_hash = _compute_replace_plan_hash(
                scope=scope,
                file_name=file_name,
                find=find,
                replace=replace,
                case_sensitive=case_sensitive,
                whole_word=whole_word,
                matched_changes=matched_changes,
            )
            return EditorReplacePreviewResponse(
                match_count=match_count,
                unit_count=unit_count,
                samples=tuple(samples),
                preview_hash=preview_hash,
            )

        async with job.artifact_lock:
            return await _run_in_daemon_thread(_preview_sync)

    async def apply_replace_units(
        self,
        job_id: str,
        *,
        find: str,
        replace: str,
        scope: EditorScope = "all",
        file_name: str | None = None,
        case_sensitive: bool = False,
        whole_word: bool = False,
        expected_preview_hash: str | None = None,
    ) -> EditorReplaceApplyResponse:
        """Apply tag-safe Find & Replace, validate each unit, and push undo snapshot."""
        job = self._require_editable_job(job_id, check_db_conflict=True)
        pattern = _compile_replace_pattern(
            find, case_sensitive=case_sensitive, whole_word=whole_word
        )
        if scope == "file" and not file_name:
            raise InputValidationError("file_name wajib diisi saat scope='file'.")
        ws = job.workspace
        custom_tags = ws.profile.plugins.custom_text_macros
        enable_mz_slug = ws.profile.engine != "mv"

        def _apply_sync() -> EditorReplaceApplyResponse:
            cache_committed = False
            try:
                with self._open_workspace_cache(ws) as cache:
                    rows, _, _, _ = self._resolve_unit_states_sync(job, cache, run_full_qa=False)
                    to_upsert: list[CacheEntry] = []
                    undo_snapshot: list[tuple[str, CacheEntry | None]] = []
                    matched_changes: list[tuple[str, str, str]] = []
                    skipped_invalid = 0
                    for row in rows:
                        u: TextUnit = row["unit"]
                        if scope == "file" and u.file_name != file_name:
                            continue
                        cur = row["translated_text"]
                        if not cur or row["is_quarantined"] or row["origin"] == "skipped":
                            continue
                        new_text, count = _replace_text_tokens_safe(
                            cur,
                            pattern,
                            replace,
                            custom_tags=custom_tags,
                            enable_mz_slug_macros=enable_mz_slug,
                        )
                        if count == 0 or new_text == cur:
                            continue
                        if not validate_translation(
                            u.source_text,
                            new_text,
                            bucket=u.bucket,
                            source_lang=job.resolved_source_lang,
                            custom_tags=custom_tags,
                            enable_mz_slug_macros=enable_mz_slug,
                        ).valid:
                            skipped_invalid += 1
                            continue
                        matched_changes.append((u.unit_id, cur, new_text))
                        m_key = row["manual_key"]
                        undo_snapshot.append((m_key, row["manual_entry"]))
                        to_upsert.append(
                            _build_editor_cache_entry(
                                u,
                                m_key,
                                new_text,
                                source_lang=job.resolved_source_lang,
                            )
                        )

                    if expected_preview_hash is not None:
                        actual_hash = _compute_replace_plan_hash(
                            scope=scope,
                            file_name=file_name,
                            find=find,
                            replace=replace,
                            case_sensitive=case_sensitive,
                            whole_word=whole_word,
                            matched_changes=matched_changes,
                        )
                        if not hmac.compare_digest(actual_hash, expected_preview_hash):
                            raise ReplacePreviewStaleError(
                                "Pratinjau ganti massal sudah kedaluwarsa karena data berubah."
                            )

                    if to_upsert:
                        cache.upsert_translations(to_upsert, allow_overwrite_human=True)
                        cache_committed = True
                        _append_undo_snapshot(job.editor_undo_stack, undo_snapshot)

                dirty = bool(to_upsert or job.snapshot.artifacts_dirty)
                return EditorReplaceApplyResponse(
                    updated_count=len(to_upsert),
                    skipped_invalid=skipped_invalid,
                    artifacts_dirty=dirty,
                    can_undo_batch=bool(job.editor_undo_stack),
                )
            except BaseException:
                if cache_committed:
                    self._invalidate_editor_post_commit_failure(job, ws.db_path)
                raise

        async with self._acquire_db_artifact_locks(ws.db_path):
            if job.snapshot.status in _ACTIVE_STATUSES:
                raise JobConflictError(
                    "Tidak dapat mengganti teks saat proses terjemahan sedang aktif."
                )
            if self.has_active_job_for_db(ws.db_path, exclude_job_id=job_id):
                raise JobConflictError(
                    "Tidak dapat mengganti teks karena ada proses terjemahan aktif untuk game ini."
                )
            result = await _run_in_daemon_thread(_apply_sync)
            if result.updated_count > 0:
                self._invalidate_editor_cache_for_db(ws.db_path)
                self._mark_artifacts_dirty(job)
            return result

    async def undo_editor_batch(self, job_id: str) -> EditorBatchMutationResponse:
        """Restore the most recent batch Find & Replace / Reset snapshot."""
        job = self._require_editable_job(job_id, check_db_conflict=True)
        ws = job.workspace

        def _undo_sync() -> EditorBatchMutationResponse:
            if not job.editor_undo_stack:
                return EditorBatchMutationResponse(
                    affected_count=0,
                    artifacts_dirty=job.snapshot.artifacts_dirty,
                    can_undo_batch=False,
                )
            snapshot = job.editor_undo_stack[-1]
            to_delete = [k for k, prev in snapshot if prev is None]
            to_restore = [prev for _, prev in snapshot if prev is not None]
            cache_committed = False
            try:
                with self._open_workspace_cache(ws) as cache:
                    cache.apply_translation_batch(
                        delete_keys=to_delete,
                        upsert_entries=to_restore,
                        allow_overwrite_human=True,
                    )
                    cache_committed = True
                job.editor_undo_stack.pop()
                return EditorBatchMutationResponse(
                    affected_count=len(snapshot),
                    artifacts_dirty=True,
                    can_undo_batch=bool(job.editor_undo_stack),
                )
            except BaseException:
                if cache_committed:
                    self._invalidate_editor_post_commit_failure(job, ws.db_path)
                raise

        async with self._acquire_db_artifact_locks(ws.db_path):
            if job.snapshot.status in _ACTIVE_STATUSES:
                raise JobConflictError(
                    "Tidak dapat membatalkan perubahan batch saat proses terjemahan sedang aktif."
                )
            if self.has_active_job_for_db(ws.db_path, exclude_job_id=job_id):
                raise JobConflictError(
                    "Tidak dapat membatalkan perubahan batch karena ada proses terjemahan aktif "
                    "untuk game ini."
                )
            result = await _run_in_daemon_thread(_undo_sync)
            if result.affected_count > 0:
                self._invalidate_editor_cache_for_db(ws.db_path)
                self._mark_artifacts_dirty(job)
            return result

    async def reset_editor_units(
        self,
        job_id: str,
        *,
        scope: EditorScope = "all",
        file_name: str | None = None,
    ) -> EditorBatchMutationResponse:
        """Delete all `unit_manual_key` edits in scope and record undo snapshot."""
        job = self._require_editable_job(job_id, check_db_conflict=True)
        if scope == "file" and not file_name:
            raise InputValidationError("file_name wajib diisi saat scope='file'.")
        ws = job.workspace

        def _reset_all_sync() -> EditorBatchMutationResponse:
            eligible = self._eligible_units(job)
            target_units = [u for u in eligible if scope == "all" or u.file_name == file_name]
            manual_keys = [
                self._manual_key_for_unit(u, source_lang=job.resolved_source_lang)
                for u in target_units
            ]
            cache_committed = False
            try:
                with self._open_workspace_cache(ws) as cache:
                    existing = cache.get_translations_batch(manual_keys)
                    if existing:
                        deleted = cache.delete_translations(list(existing.keys()))
                        cache_committed = bool(deleted)
                        if deleted:
                            _append_undo_snapshot(job.editor_undo_stack, list(existing.items()))
                    else:
                        deleted = 0
                dirty = bool(deleted or job.snapshot.artifacts_dirty)
                return EditorBatchMutationResponse(
                    affected_count=deleted,
                    artifacts_dirty=dirty,
                    can_undo_batch=bool(job.editor_undo_stack),
                )
            except BaseException:
                if cache_committed:
                    self._invalidate_editor_post_commit_failure(job, ws.db_path)
                raise

        async with self._acquire_db_artifact_locks(ws.db_path):
            if job.snapshot.status in _ACTIVE_STATUSES:
                raise JobConflictError(
                    "Tidak dapat mereset semua teks saat proses terjemahan sedang aktif."
                )
            if self.has_active_job_for_db(ws.db_path, exclude_job_id=job_id):
                raise JobConflictError(
                    "Tidak dapat mereset semua teks karena ada proses terjemahan aktif "
                    "untuk game ini."
                )
            result = await _run_in_daemon_thread(_reset_all_sync)
            if result.affected_count > 0:
                self._invalidate_editor_cache_for_db(ws.db_path)
                self._mark_artifacts_dirty(job)
            return result

    async def rebuild_job_artifacts(self, job_id: str) -> EditorRebuildResponse:
        """Rebuild patch ZIP and export artifacts if dirty, returning fresh summary."""
        job = self._require_editable_job(job_id, check_db_conflict=True)
        async with self._get_db_lock(job.workspace.db_path), job.artifact_lock:
            if job.snapshot.status in _ACTIVE_STATUSES:
                raise JobConflictError(
                    "Tidak dapat menyusun ulang output saat proses terjemahan sedang aktif."
                )
            if self.has_active_job_for_db(job.workspace.db_path, exclude_job_id=job_id):
                raise JobConflictError(
                    "Tidak dapat menyusun ulang output karena ada proses terjemahan aktif "
                    "untuk game ini."
                )
            if (
                job.summary is None
                or not job.snapshot.artifacts_ready
                or job.snapshot.artifacts_dirty
            ):
                if self.is_shutting_down:
                    raise JobConflictError("Server sedang dimatikan.")
                try:
                    await _run_in_daemon_thread(
                        self._build_artifacts_sync,
                        job,
                        ignore_cancel=True,
                    )
                except _JobCancelledError as exc:
                    raise JobConflictError("Output tidak dapat disusun ulang saat ini.") from exc
                with self._snapshot_lock_for(job):
                    snap_to_send = job.snapshot
                    rev_to_send = getattr(job, "snapshot_rev", 0)
                self._broadcast(job, "snapshot", snap_to_send, snapshot_rev=rev_to_send)
            job.editor_state_cache = None
            job.editor_map_names_cache = None
            job.editor_summary_cache = None
            job.editor_index_rev = -1
            assert job.summary is not None
            return EditorRebuildResponse(
                job_id=job_id,
                artifacts_dirty=job.snapshot.artifacts_dirty,
                summary=job.summary,
            )

    async def shutdown(self) -> None:
        """Close SSE streams immediately, cancel daemon jobs, and clean temporary workspaces."""
        self.request_shutdown()
        tasks: list[asyncio.Task[None]] = []
        workers: list[_DaemonJobWorker] = []
        for job in self._jobs.values():
            job.cancel_flag.set()
            job.cancel_event.set()
            job.pause_event.set()
            if job.chrome_bridge is not None:
                job.chrome_bridge.cancel_pending("Server dimatikan.")
            if job.worker is not None:
                workers.append(job.worker)
            if job.task is not None and not job.task.done():
                tasks.append(job.task)

        if tasks:
            _done, pending = await asyncio.wait(tasks, timeout=0.4)
            if pending:
                for task in pending:
                    task.cancel()
                # asyncio.wait returns after timeout even if a task swallows CancelledError.
                await asyncio.wait(pending, timeout=0.5)

        for worker in workers:
            worker.stop()
        for worker in workers:
            if worker.thread.is_alive():
                with suppress(Exception):
                    await asyncio.to_thread(worker.thread.join, 0.3)

        # Persist 'paused' for jobs that were still running when shutdown interrupted them.
        running_to_pause: list[tuple[Path, str]] = []
        with self._lifecycle_lock:
            for job in self._jobs.values():
                if job.snapshot.status == "running" and job.workspace.db_path.is_file():
                    running_to_pause.append((job.workspace.db_path, job.snapshot.job_id))

        def _persist_paused_jobs() -> None:
            for db_path, jid in running_to_pause:
                with suppress(Exception), TranslationCache(db_path) as tmp_cache:
                    rec = tmp_cache.get_job(jid)
                    if rec is not None and rec.status == "running":
                        tmp_cache.update_job_status(jid, "paused")

        if running_to_pause:
            with suppress(Exception):
                await asyncio.wait_for(asyncio.to_thread(_persist_paused_jobs), timeout=1.0)

        for ws in self._workspaces.values():
            if ws.temp_dir is not None:
                with suppress(OSError):
                    ws.temp_dir.cleanup()
                ws.temp_dir = None
