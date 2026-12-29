"""FastAPI local HTTP+SSE backend with strict loopback defenses."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import mimetypes
import secrets
import signal
import sqlite3
import sys
import threading
import weakref
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from typing import Annotated, Any, Literal
from urllib.parse import quote, urlsplit

import yaml
from fastapi import Body, FastAPI, HTTPException, Query, Request, Response, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    field_validator,
)
from pydantic import ValidationError as PydanticValidationError
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from lokarpg import __version__
from lokarpg._paths import (
    DEFAULT_PATCH_ZIP_NAME,
    WEB_STATIC_DIR,
    WEB_TEMPLATES_DIR,
    _sanitize_patch_stem,
)
from lokarpg.cli_ui import _EXTRA_FLAG_LABELS, QA_FLAG_LABELS
from lokarpg.core.builder import OutputBuildError
from lokarpg.core.custom_rules import (
    STARTER_GLOSSARY_YAML,
    STARTER_QA_RULES_YAML,
    parse_custom_glossary_text,
    parse_custom_qa_rules_text,
)
from lokarpg.core.models import (
    MAX_FALLBACK_CHAIN,
    AIProviderKind,
    BillingTier,
    CasualnessTier,
    CostEstimate,
    CredentialStatus,
    DirectedPronounRule,
    EditorBatchMutationResponse,
    EditorRebuildResponse,
    EditorReplaceApplyResponse,
    EditorReplacePreviewResponse,
    EditorScope,
    EditorUnitMutationResponse,
    EditorUnitsResponse,
    FallbackProviderEntry,
    FreeEngineKind,
    GameStyleProfile,
    GlossaryConfidence,
    GlossaryMode,
    GlossaryTerm,
    JobSnapshot,
    JpEntityMode,
    LayoutProfile,
    OllamaStatusResponse,
    ProjectInspectionError,
    PronounRule,
    SfxMode,
    SkippedUnitsResponse,
    TranslationMode,
    UnitBucket,
    WebJobSummary,
    WebScanSummary,
)
from lokarpg.core.qa import _NON_CORE_FLAG_SEVERITY, QA_FLAG_SEVERITY
from lokarpg.l10n.en_id.postedit import RegisterKind
from lokarpg.translators.ai_client import (
    AIRefusalError,
    UnsupportedModelStageError,
    check_ollama_status,
    fetch_openai_compat_models,
    get_provider_catalog_payload,
    sanitize_error_text,
    test_provider_api_key,
)
from lokarpg.translators.base import TranslationBackendError
from lokarpg.translators.profiler import AIProfilerError
from lokarpg.web.job_manager import (
    _RESERVED_SUB_QUEUE,
    ArtifactKind,
    EditorValidationError,
    JobConflictError,
    JobManager,
    JobNotFoundError,
    MissingCredentialError,
    ReplacePreviewStaleError,
    ScanNotFoundError,
    UnitNotFoundError,
    _JobCancelledError,
)
from lokarpg.web.security import (
    DEFAULT_WEB_PORT,
    MAX_RULES_YAML_BYTES,
    MAX_XLSX_BYTES,
    MAX_ZIP_BYTES,
    CredentialStore,
    InputValidationError,
    LocalSecurityMiddleware,
    UnsafeArchiveError,
    UploadTooLargeError,
    build_static_asset_allowlist,
    read_upload_bounded,
    resolve_static_asset_path,
    validate_local_mv_project_path,
)

FolderPickerFn = Callable[[], Awaitable[str | None] | str | None]
_PROVIDER_ADAPTER: TypeAdapter[AIProviderKind] = TypeAdapter(AIProviderKind)
_TK_PICKER_LOCK = threading.Lock()
_STATIC_DIR = WEB_STATIC_DIR
logger = logging.getLogger(__name__)
_FAVICON_PATH = _STATIC_DIR / "img" / "favicon.ico"
_TEMPLATE_PATH = WEB_TEMPLATES_DIR / "index.html"
_TEMPLATE_CACHE_LOCK = threading.Lock()
_TEMPLATE_CACHE: tuple[tuple[str, int, int], str] | None = None
_INVALID_XLSX_DETAIL = "File Excel (.xlsx) rusak atau formatnya tidak didukung."
MAX_JSON_BODY_BYTES = 4 * 1024 * 1024
MAX_CUSTOM_RULES_BODY_BYTES = 2 * 1024 * 1024
_MULTIPART_OVERHEAD_BYTES = 2 * 1024 * 1024


def _build_content_disposition(filename: str, disposition_type: str = "attachment") -> str:
    """Build RFC 6266 header with ASCII fallback filename and RFC 5987 UTF-8 value when needed."""
    cleaned = filename.replace("\r", "").replace("\n", "").replace('"', "_").replace(";", "_")
    try:
        cleaned.encode("ascii")
        return f'{disposition_type}; filename="{cleaned}"'
    except UnicodeEncodeError:
        pass
    suffix = "_patch_id.zip" if cleaned.endswith("_patch_id.zip") else ""
    raw_stem = cleaned[: -len(suffix)] if suffix else cleaned
    ascii_only = raw_stem.encode("ascii", errors="ignore").decode("ascii")
    ascii_stem = _sanitize_patch_stem(ascii_only)
    if suffix:
        ascii_fallback = f"{ascii_stem}{suffix}" if ascii_stem else DEFAULT_PATCH_ZIP_NAME
    else:
        ascii_fallback = ascii_stem or "download.bin"
    encoded = quote(cleaned, safe=".-_~")
    return f"{disposition_type}; filename=\"{ascii_fallback}\"; filename*=UTF-8''{encoded}"


class PinnedFileResponse(FileResponse):
    """FileResponse subclass releasing an artifact revision pin without BackgroundTask."""

    def __init__(
        self,
        *,
        release_pin: Callable[[], None],
        headers: dict[str, str] | None = None,
        filename: str | None = None,
        **kwargs: Any,
    ) -> None:
        merged_headers = {"Cache-Control": "no-store", **(headers or {})}
        if filename is not None:
            merged_headers.setdefault("Content-Disposition", _build_content_disposition(filename))
        kwargs.pop("background", None)
        super().__init__(headers=merged_headers, filename=filename, **kwargs)
        released = False

        def _release_once() -> None:
            nonlocal released
            if released:
                return
            released = True
            release_pin()

        self._release_once = _release_once
        self._finalize = weakref.finalize(self, _release_once)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._release_once()


class _BodyTooLargeError(Exception):
    """Internal sentinel raised by streaming multipart byte counter on overflow."""


mimetypes.add_type("font/woff2", ".woff2")
_STATIC_MEDIA_TYPES: dict[str, str] = {
    ".css": "text/css; charset=utf-8",
    ".ico": "image/x-icon",
    ".js": "application/javascript; charset=utf-8",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".woff2": "font/woff2",
}


class _EstimateBody(BaseModel):
    scan_id: str = Field(max_length=128)
    mode: TranslationMode = "ai"
    provider: AIProviderKind = "gemini"
    model: str | None = Field(default=None, max_length=256)
    billing_tier: BillingTier = "free"
    base_url: str | None = Field(default=None, max_length=2048)
    source_lang: Literal["auto", "en", "ja"] = "auto"


def _is_default_openai_compat_base_url(base_url: str | None) -> bool:
    """Return True when base_url is empty or targets the default api.openai.com origin."""
    if base_url is None or not base_url.strip():
        return True
    try:
        parsed = urlsplit(base_url.strip())
        port = parsed.port
    except ValueError:
        return False
    host = (parsed.hostname or "").strip().rstrip(".").lower()
    return parsed.scheme.lower() == "https" and host == "api.openai.com" and port in (None, 443)


def _load_index_template() -> str:
    global _TEMPLATE_CACHE
    path = _TEMPLATE_PATH
    st = path.stat()
    key = (str(path), st.st_mtime_ns, st.st_size)
    cached = _TEMPLATE_CACHE
    if cached is not None and cached[0] == key:
        return cached[1]
    with _TEMPLATE_CACHE_LOCK:
        cached = _TEMPLATE_CACHE
        if cached is not None and cached[0] == key:
            return cached[1]
        text = path.read_text(encoding="utf-8")
        _TEMPLATE_CACHE = (key, text)
        return text


def _safe_json_for_html_script(value: str) -> str:
    return json.dumps(value).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


_NOT_FOUND_MESSAGES: tuple[tuple[type[BaseException], str], ...] = (
    (
        ScanNotFoundError,
        "Data pemindaian game tidak ditemukan. Silakan pindai ulang folder atau file ZIP game.",
    ),
    (
        JobNotFoundError,
        "Data tugas terjemahan tidak ditemukan. Muat ulang halaman atau mulai tugas baru.",
    ),
    (
        UnitNotFoundError,
        "Baris teks (unit_id) yang dimaksud tidak ditemukan pada proyek ini.",
    ),
)

_BAD_REQUEST_MESSAGES: tuple[tuple[type[BaseException], str], ...] = (
    (
        UnsafeArchiveError,
        "Arsip ZIP tidak aman atau melebihi batas ukuran atau jumlah file yang diizinkan.",
    ),
    (
        ProjectInspectionError,
        "Folder game tidak memiliki data RPG Maker MV/MZ yang valid (www/data atau data).",
    ),
    (
        UnsupportedModelStageError,
        (
            "Model AI yang dipilih tidak mendukung tahap analisis gaya bahasa (Stage 1). "
            "Silakan pilih model lain."
        ),
    ),
    (
        yaml.YAMLError,
        "Format YAML/JSON tidak valid. Periksa kembali penulisan tanda baca dan indentasi.",
    ),
    (
        zipfile.BadZipFile,
        "File ZIP rusak atau bukan arsip ZIP yang valid.",
    ),
    (
        ET.ParseError,
        "Format file XML atau dokumen tidak valid atau rusak.",
    ),
)

_INTERNAL_ERROR_MESSAGES: tuple[tuple[type[BaseException], str], ...] = (
    (
        sqlite3.Error,
        "Terjadi gangguan saat membaca atau menyimpan basis data cache lokal.",
    ),
    (
        OSError,
        "Terjadi kesalahan sistem saat mengakses file atau folder proyek.",
    ),
)

_BACKEND_ERROR_MESSAGES: tuple[tuple[type[BaseException], str], ...] = (
    (
        AIRefusalError,
        "Penyedia AI menolak memproses permintaan ini. Coba ganti model atau sesuaikan aturan.",
    ),
    (
        AIProfilerError,
        (
            "Analisis gaya bahasa (Auto-Profiler) gagal dijalankan. "
            "Periksa koneksi, kunci API, atau pilih model lain."
        ),
    ),
    (
        TranslationBackendError,
        (
            "Layanan penerjemahan mengalami gangguan saat menghubungi penyedia. "
            "Silakan coba lagi beberapa saat lagi."
        ),
    ),
    (
        OutputBuildError,
        "Gagal menyusun file hasil terjemahan. Silakan coba jalankan ulang pembuatan output.",
    ),
)


_PYDANTIC_FIELD_LABELS: dict[str, str] = {
    "project_path": "Path folder game",
    "scan_id": "ID pemindaian",
    "mode": "Mode terjemahan",
    "provider": "Penyedia AI",
    "model": "Model AI",
    "api_key": "Kunci API",
    "base_url": "URL server AI",
    "temperature": "Temperatur",
    "fallback_chain": f"Rantai penyedia cadangan (maks {MAX_FALLBACK_CHAIN})",
    "profile_yaml": "Profil gaya YAML",
    "custom_glossary_yaml": "Kamus istilah YAML",
    "custom_qa_rules_yaml": "Aturan QA YAML",
    "source_lang": "Bahasa sumber",
    "translated_text": "Teks terjemahan",
    "find": "Teks pencarian",
    "replace": "Teks pengganti",
    "scope": "Cakupan",
    "file_name": "Nama file",
    "limit": "Batas baris",
    "offset": "Offset halaman",
    "source": "Istilah sumber",
    "speaker": "Nama tokoh",
}


def _localize_pydantic_error(err: dict[str, Any]) -> str:
    """Translate Pydantic v2 validation errors into clear Indonesian without echoing raw input."""
    loc_parts = [str(part) for part in err.get("loc", ()) if part != "body"]
    raw_field = loc_parts[-1] if loc_parts else ""
    field_label = _PYDANTIC_FIELD_LABELS.get(raw_field, ".".join(loc_parts))
    err_type = str(err.get("type", ""))
    ctx = err.get("ctx") if isinstance(err.get("ctx"), dict) else {}

    if err_type == "missing":
        msg = "wajib diisi."
    elif err_type == "string_too_short":
        min_len = ctx.get("min_length", 1)
        msg = f"minimal {min_len} karakter."
    elif err_type == "string_too_long":
        max_len = ctx.get("max_length")
        msg = f"maksimal {max_len} karakter." if max_len is not None else "teks terlalu panjang."
    elif err_type == "too_long":
        max_len = ctx.get("max_length")
        msg = f"maksimal {max_len} item." if max_len is not None else "jumlah item melebihi batas."
    elif err_type == "greater_than_equal":
        ge = ctx.get("ge")
        msg = (
            f"harus lebih besar atau sama dengan {ge}."
            if ge is not None
            else "nilai terlalu kecil."
        )
    elif err_type == "less_than_equal":
        le = ctx.get("le")
        msg = (
            f"harus lebih kecil atau sama dengan {le}."
            if le is not None
            else "nilai terlalu besar."
        )
    elif err_type == "literal_error":
        expected = ctx.get("expected")
        msg = (
            f"pilihan tidak valid (yang diizinkan: {expected})."
            if expected
            else "pilihan tidak valid."
        )
    elif err_type in ("int_parsing", "int_type"):
        msg = "harus berupa bilangan bulat."
    elif err_type in ("float_parsing", "float_type"):
        msg = "harus berupa angka."
    elif err_type in ("bool_parsing", "bool_type"):
        msg = "harus berupa nilai benar/salah."
    elif err_type == "json_invalid":
        msg = "format JSON tidak valid."
    elif err_type == "extra_forbidden":
        msg = "parameter tidak dikenali."
    elif err_type == "value_error":
        raw_msg = str(err.get("msg", "")).removeprefix("Value error, ").strip()
        msg = raw_msg or "nilai tidak valid."
    else:
        msg = "input tidak valid."

    return f"{field_label}: {msg}" if field_label else msg


def _resolve_static_error_detail(
    exc: BaseException,
    mapping: tuple[tuple[type[BaseException], str], ...],
    default: str,
) -> str:
    """Map an exception instance to a static Indonesian message without exposing `exc`."""
    for exc_type, detail in mapping:
        if isinstance(exc, exc_type):
            return detail
    return default


class _ScanJsonBody(BaseModel):
    project_path: str = Field(min_length=1, max_length=2048)
    provider: AIProviderKind = "gemini"
    model: str | None = Field(default=None, max_length=256)
    source_lang: Literal["auto", "en", "ja"] = "auto"


class _CredentialBody(BaseModel):
    provider: AIProviderKind
    api_key: str = Field(min_length=1, max_length=4096)
    persist: Literal["session", "keyring"] = "session"


class _CredentialTestBody(BaseModel):
    provider: AIProviderKind
    api_key: str | None = Field(default=None, max_length=4096)
    key_id: str | None = Field(default=None, max_length=128)
    base_url: str | None = Field(default=None, max_length=2048)


class _ProviderModelsBody(BaseModel):
    provider: AIProviderKind = "openai_compat"
    base_url: str | None = Field(default=None, max_length=2048)
    api_key: str | None = Field(default=None, max_length=4096)
    key_id: str | None = Field(default=None, max_length=128)


class _AddPoolKeyBody(BaseModel):
    api_key: str = Field(min_length=1, max_length=4096)
    persist: Literal["session", "keyring"] | bool = "session"
    label: str | None = Field(default=None, max_length=48)


class _ProfileBody(BaseModel):
    scan_id: str = Field(max_length=128)
    provider: AIProviderKind = "gemini"
    model: str | None = Field(default=None, max_length=256)
    base_url: str | None = Field(default=None, max_length=2048)
    billing_tier: BillingTier = "free"
    source_lang: Literal["auto", "en", "ja"] | None = None


class _StartJobBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    scan_id: str = Field(max_length=128)
    mode: TranslationMode
    free_engine: FreeEngineKind = "google_free"
    style_register: RegisterKind | None = Field(default=None, alias="register")
    provider: AIProviderKind = "gemini"
    model: str | None = Field(default=None, max_length=256)
    base_url: str | None = Field(default=None, max_length=2048)
    billing_tier: BillingTier = "free"
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    extra_params: dict[str, Any] = Field(default_factory=dict)
    fallback_chain: list[FallbackProviderEntry] = Field(
        default_factory=list, max_length=MAX_FALLBACK_CHAIN
    )
    profile_yaml: str | None = Field(default=None, max_length=524_288)
    custom_glossary_yaml: str | None = Field(default=None, max_length=524_288)
    custom_qa_rules_yaml: str | None = Field(default=None, max_length=524_288)
    source_lang: Literal["auto", "en", "ja"] = "auto"
    jp_entity_mode: JpEntityMode = "default"
    auto_repair: bool = True
    layout_profile: LayoutProfile = "default"
    save_safe: bool = False
    sfx_mode: SfxMode | None = None

    @field_validator("profile_yaml", "custom_glossary_yaml", "custom_qa_rules_yaml")
    @classmethod
    def _validate_yaml_bytes(cls, v: str | None) -> str | None:
        if v is not None and len(v.encode("utf-8")) > MAX_RULES_YAML_BYTES:
            raise ValueError("Ukuran teks YAML melebihi batas 512 KB UTF-8.")
        return v


class _CustomRulesValidateBody(BaseModel):
    kind: Literal["glossary", "qa_rules"]
    # Keep unbounded here so oversized payloads reach the handler's 400/413 check instead of 422.
    content: str


class _GlossaryParseBody(BaseModel):
    profile_yaml: str | None = None
    custom_glossary_yaml: str | None = None


class _GlossarySerializeEntry(BaseModel):
    source: str = Field(min_length=1, max_length=512)
    target: str = Field(default="", max_length=512)
    mode: GlossaryMode = "keep"
    confidence: GlossaryConfidence = "high"
    category: str = Field(default="", max_length=128)
    buckets: list[UnitBucket] = Field(default_factory=list, max_length=16)
    origin: Literal["profile", "custom"] = "custom"
    edited: bool = False


class _GlossarySerializeCharacter(BaseModel):
    speaker: str = Field(min_length=1, max_length=256)
    self_pronoun: str = Field(max_length=128)
    other_pronoun: str = Field(max_length=128)
    tone: str = Field(default="", max_length=512)
    casualness_tier: CasualnessTier = "tier_2_santai_natural"
    emotional_style_shifts: str = Field(default="", max_length=1024)
    addressee_overrides: dict[str, DirectedPronounRule] = Field(default_factory=dict)


class _GlossarySerializeMeta(BaseModel):
    version: int | None = None
    game_title: str | None = Field(default=None, max_length=256)
    genre_and_tone: str | None = Field(default=None, max_length=2048)
    default_casualness_tier: CasualnessTier | None = None
    genre_guard: str | None = Field(default=None, max_length=1024)
    prompt_avoid_words: list[Annotated[str, Field(max_length=200)]] | None = Field(
        default=None,
        max_length=500,
    )
    sfx_mode: SfxMode | None = None


class _GlossarySerializeBody(BaseModel):
    target: Literal["profile", "custom_glossary"]
    base_yaml: str | None = None
    glossary: list[_GlossarySerializeEntry] | None = Field(default=None, max_length=5000)
    characters: list[_GlossarySerializeCharacter] | None = Field(default=None, max_length=5000)
    meta: _GlossarySerializeMeta | None = None
    dirty: bool = True


class _ResumeJobBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    mode: TranslationMode | None = None
    free_engine: FreeEngineKind | None = None
    provider: AIProviderKind | None = None
    model: str | None = Field(default=None, max_length=256)
    base_url: str | None = Field(default=None, max_length=2048)
    billing_tier: BillingTier | None = None
    style_register: RegisterKind | None = Field(default=None, alias="register")
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    extra_params: dict[str, Any] = Field(default_factory=dict)
    source_lang: Literal["auto", "en", "ja"] | None = None
    api_key: str | None = Field(default=None, max_length=4096)
    persist: Literal["session", "keyring"] = "session"
    retry_quarantined: bool = False


class _ClientBatchSubmitBody(BaseModel):
    batch_id: str = Field(min_length=1, max_length=128)
    translations: list[str] = Field(default_factory=list, max_length=1000)
    failed_indices: list[int] = Field(default_factory=list, max_length=1000)
    error: str | None = Field(default=None, max_length=4096)


class _EditorUnitPatchBody(BaseModel):
    translated_text: str = Field(max_length=65_536)


class _EditorRepairActionBody(BaseModel):
    action: Literal["reject"]


class _EditorReplaceBody(BaseModel):
    find: str = Field(min_length=1, max_length=4096)
    replace: str = Field(default="", max_length=4096)
    scope: EditorScope = "all"
    file_name: str | None = Field(default=None, max_length=256)
    case_sensitive: bool = False
    whole_word: bool = False
    expected_preview_hash: str | None = Field(default=None, max_length=128)


class _EditorResetAllBody(BaseModel):
    scope: EditorScope = "all"
    file_name: str | None = Field(default=None, max_length=256)


class _EditorUnitPreviewBody(BaseModel):
    text: str | None = Field(default=None, max_length=65_536)


def _enable_windows_dpi_awareness() -> None:
    """Enable per-monitor HiDPI awareness before opening Windows Tk dialogs."""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        windll = getattr(ctypes, "windll", None)
    except Exception:  # noqa: BLE001
        return
    if windll is None:
        return

    user32 = getattr(windll, "user32", None)
    if user32 is not None and hasattr(user32, "SetProcessDpiAwarenessContext"):
        with suppress(Exception):
            fn = user32.SetProcessDpiAwarenessContext
            fn.argtypes = [ctypes.c_void_p]
            if fn(ctypes.c_void_p(-4)):
                return

    shcore = getattr(windll, "shcore", None)
    if shcore is not None and hasattr(shcore, "SetProcessDpiAwareness"):
        with suppress(Exception):
            if shcore.SetProcessDpiAwareness(2) == 0:
                return

    if user32 is not None and hasattr(user32, "SetProcessDPIAware"):
        with suppress(Exception):
            user32.SetProcessDPIAware()


def _pick_folder_tkinter() -> str | None:
    try:
        import tkinter as tk
        from tkinter import filedialog
    except ImportError:
        return None
    with _TK_PICKER_LOCK:
        _enable_windows_dpi_awareness()
        try:
            root = tk.Tk()
        except tk.TclError:
            return None
        try:
            root.withdraw()
            root.attributes("-topmost", True)
            chosen = filedialog.askdirectory(title="Select RPG Maker MV / MZ Game Folder")
            return str(chosen) if chosen else None
        finally:
            root.destroy()


class _JsonBodySizeMiddleware:
    """Reject oversized non-multipart API bodies before FastAPI buffers or parses JSON."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method = str(scope.get("method", "GET")).upper()
        path = str(scope.get("path", ""))
        if method not in ("POST", "PUT", "PATCH") or not path.startswith("/api/"):
            await self.app(scope, receive, send)
            return

        raw_headers = {k.lower(): v for k, v in scope.get("headers", ())}
        content_type = raw_headers.get(b"content-type", b"").decode("latin-1").lower()
        is_upload_route = path == "/api/scan" or (
            path.startswith("/api/jobs/") and path.endswith("/import-xlsx")
        )
        media_type = content_type.split(";", 1)[0].strip().lower()
        if is_upload_route and media_type == "multipart/form-data":
            upload_limit = (
                MAX_ZIP_BYTES if path == "/api/scan" else MAX_XLSX_BYTES
            ) + _MULTIPART_OVERHEAD_BYTES
            raw_cl = raw_headers.get(b"content-length")
            if raw_cl is not None:
                try:
                    content_length = int(raw_cl.decode("latin-1").strip())
                except ValueError:
                    resp = JSONResponse(
                        {"detail": "Header Content-Length tidak valid."},
                        status_code=400,
                    )
                    await resp(scope, receive, send)
                    return
                if content_length < 0:
                    resp = JSONResponse(
                        {"detail": "Header Content-Length tidak valid."},
                        status_code=400,
                    )
                    await resp(scope, receive, send)
                    return
                if content_length > upload_limit:
                    resp = JSONResponse(
                        {"detail": "Ukuran permintaan melebihi batas yang diizinkan."},
                        status_code=413,
                    )
                    await resp(scope, receive, send)
                    return

            seen_bytes = 0
            response_started = False

            async def _counting_receive() -> Message:
                nonlocal seen_bytes
                message = await receive()
                if message["type"] == "http.request":
                    seen_bytes += len(message.get("body", b""))
                    if seen_bytes > upload_limit:
                        raise _BodyTooLargeError
                return message

            async def _tracking_send(message: Message) -> None:
                nonlocal response_started
                if message["type"] == "http.response.start":
                    response_started = True
                await send(message)

            try:
                await self.app(scope, _counting_receive, _tracking_send)
            except _BodyTooLargeError:
                if not response_started:
                    resp = JSONResponse(
                        {"detail": "Ukuran permintaan melebihi batas yang diizinkan."},
                        status_code=413,
                    )
                    await resp(scope, receive, send)
            return

        limit = (
            MAX_CUSTOM_RULES_BODY_BYTES
            if path
            in {
                "/api/custom-rules/validate",
                "/api/glossary/parse",
                "/api/glossary/serialize",
            }
            else MAX_JSON_BODY_BYTES
        )
        raw_cl = raw_headers.get(b"content-length")
        if raw_cl is not None:
            try:
                content_length = int(raw_cl.decode("latin-1").strip())
            except ValueError:
                resp = JSONResponse(
                    {"detail": "Header Content-Length tidak valid."},
                    status_code=400,
                )
                await resp(scope, receive, send)
                return
            if content_length < 0:
                resp = JSONResponse(
                    {"detail": "Header Content-Length tidak valid."},
                    status_code=400,
                )
                await resp(scope, receive, send)
                return
            if content_length > limit:
                resp = JSONResponse(
                    {"detail": "Ukuran permintaan melebihi batas yang diizinkan."},
                    status_code=413,
                )
                await resp(scope, receive, send)
                return

        buffered = bytearray()
        more_body = True
        while more_body:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            if len(buffered) + len(chunk) > limit:
                resp = JSONResponse(
                    {"detail": "Ukuran permintaan melebihi batas yang diizinkan."},
                    status_code=413,
                )
                await resp(scope, receive, send)
                return
            buffered.extend(chunk)
            more_body = bool(message.get("more_body", False))

        replayed = False
        payload = bytes(buffered)

        async def _replay_receive() -> Message:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": payload, "more_body": False}
            return await receive()

        await self.app(scope, _replay_receive, send)


def create_app(
    *,
    port: int = DEFAULT_WEB_PORT,
    session_token: str | None = None,
    credential_store: CredentialStore | None = None,
    job_manager: JobManager | None = None,
    folder_picker: FolderPickerFn | None = None,
    transport: Any = None,
    keepalive_interval: float = 15.0,
    allow_sse_query_token: bool = False,
) -> FastAPI:
    """Build the hardened local FastAPI application for `lokarpg web` / `mv-id web`."""
    token = session_token or secrets.token_urlsafe(32)
    store = credential_store or (
        job_manager.credential_store if job_manager is not None else CredentialStore()
    )
    manager = job_manager or JobManager(
        credential_store=store,
        transport=transport,
        keepalive_interval=keepalive_interval,
    )
    allowed_origins = frozenset(
        {
            f"http://127.0.0.1:{port}",
            f"http://localhost:{port}",
        }
    )

    shutdown_event = asyncio.Event()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        loop = asyncio.get_running_loop()
        saved_handlers: list[tuple[signal.Signals, Any]] = []
        if threading.current_thread() is threading.main_thread():
            for sig_name in ("SIGINT", "SIGTERM"):
                sig = getattr(signal, sig_name, None)
                if sig is None:
                    continue
                with suppress(ValueError, OSError):
                    prev = signal.getsignal(sig)

                    def _on_shutdown_signal(
                        signum: int,
                        frame: Any,
                        _prev: Any = prev,
                    ) -> None:
                        manager.request_shutdown()
                        with suppress(RuntimeError):
                            loop.call_soon_threadsafe(shutdown_event.set)
                        if callable(_prev):
                            _prev(signum, frame)
                        elif _prev == signal.SIG_DFL and signum == signal.SIGINT:
                            raise KeyboardInterrupt

                    signal.signal(sig, _on_shutdown_signal)
                    saved_handlers.append((sig, prev))
        try:
            yield
        finally:
            for sig, prev in reversed(saved_handlers):
                with suppress(ValueError, OSError):
                    signal.signal(sig, prev)
            shutdown_event.set()
            manager.request_shutdown()
            await manager.shutdown()

    app = FastAPI(
        title="LokaRPG",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.job_manager = manager
    app.state.shutdown_event = shutdown_event

    @app.exception_handler(ScanNotFoundError)
    @app.exception_handler(JobNotFoundError)
    @app.exception_handler(UnitNotFoundError)
    async def _handle_not_found(_req: Request, exc: LookupError) -> JSONResponse:
        logger.warning(
            "Resource tidak ditemukan (%s): %s",
            type(exc).__name__,
            sanitize_error_text(str(exc), extra_secrets=store.iter_active_secrets()),
        )
        detail = _resolve_static_error_detail(
            exc,
            _NOT_FOUND_MESSAGES,
            "Data yang diminta tidak ditemukan.",
        )
        return JSONResponse({"detail": detail}, status_code=404)

    @app.exception_handler(JobConflictError)
    @app.exception_handler(_JobCancelledError)
    async def _handle_conflict(_req: Request, exc: Exception) -> JSONResponse:
        logger.warning(
            "Konflik status tugas (%s): %s",
            type(exc).__name__,
            sanitize_error_text(str(exc), extra_secrets=store.iter_active_secrets()),
        )
        if isinstance(exc, ReplacePreviewStaleError):
            return JSONResponse(
                {
                    "detail": (
                        "Pratinjau ganti massal sudah kedaluwarsa karena data terjemahan "
                        "berubah. Klik Pratinjau ulang sebelum menerapkan."
                    ),
                    "code": "replace_preview_stale",
                },
                status_code=409,
            )
        return JSONResponse(
            {
                "detail": (
                    "Permintaan tidak dapat dijalankan karena ada tugas terjemahan yang "
                    "sedang aktif atau status tugas sudah berubah."
                )
            },
            status_code=409,
        )

    @app.exception_handler(EditorValidationError)
    async def _handle_editor_validation(
        _req: Request,
        exc: EditorValidationError,
    ) -> JSONResponse:
        return JSONResponse(
            {
                "detail": "Perubahan ditolak karena merusak tag atau struktur kode game.",
                "errors": list(exc.errors),
            },
            status_code=422,
        )

    @app.exception_handler(RequestValidationError)
    async def _handle_request_validation(
        _req: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        parts = [_localize_pydantic_error(err) for err in exc.errors()]
        # Omit Pydantic's raw `input` payload so plaintext secrets like `api_key` never echo back.
        detail = sanitize_error_text(
            "; ".join(parts) or "Format permintaan tidak valid.",
            extra_secrets=store.iter_active_secrets(),
        )
        return JSONResponse({"detail": detail}, status_code=422)

    @app.exception_handler(MissingCredentialError)
    async def _handle_missing_credential(
        _req: Request,
        exc: MissingCredentialError,
    ) -> JSONResponse:
        logger.warning(
            "Kredensial belum tersedia (%s): %s",
            type(exc).__name__,
            sanitize_error_text(str(exc), extra_secrets=store.iter_active_secrets()),
        )
        return JSONResponse(
            {
                "detail": (
                    "Kunci API untuk penyedia AI yang dipilih belum diisi atau disimpan. "
                    "Masukkan dan simpan kunci API terlebih dahulu."
                ),
                "error_code": "missing_credential",
            },
            status_code=400,
        )

    @app.exception_handler(UnsafeArchiveError)
    @app.exception_handler(ProjectInspectionError)
    @app.exception_handler(UnsupportedModelStageError)
    @app.exception_handler(yaml.YAMLError)
    @app.exception_handler(zipfile.BadZipFile)
    @app.exception_handler(ET.ParseError)
    @app.exception_handler(json.JSONDecodeError)
    @app.exception_handler(PydanticValidationError)
    @app.exception_handler(InputValidationError)
    async def _handle_bad_request(_req: Request, exc: Exception) -> JSONResponse:
        logger.warning(
            "Permintaan tidak valid (%s): %s",
            type(exc).__name__,
            sanitize_error_text(str(exc), extra_secrets=store.iter_active_secrets()),
        )
        detail = _resolve_static_error_detail(
            exc,
            _BAD_REQUEST_MESSAGES,
            "Permintaan tidak valid. Periksa kembali input, file, atau pengaturan yang dipilih.",
        )
        return JSONResponse({"detail": detail}, status_code=400)

    @app.exception_handler(sqlite3.Error)
    @app.exception_handler(OSError)
    @app.exception_handler(KeyError)
    @app.exception_handler(TypeError)
    @app.exception_handler(ValueError)
    async def _handle_internal_error(_req: Request, exc: Exception) -> JSONResponse:
        logger.error(
            "Kesalahan internal server (%s): %s",
            type(exc).__name__,
            sanitize_error_text(str(exc), extra_secrets=store.iter_active_secrets()),
        )
        detail = _resolve_static_error_detail(
            exc,
            _INTERNAL_ERROR_MESSAGES,
            "Terjadi kesalahan internal pada server. Silakan coba lagi.",
        )
        return JSONResponse({"detail": detail}, status_code=500)

    @app.exception_handler(AIProfilerError)
    @app.exception_handler(AIRefusalError)
    @app.exception_handler(TranslationBackendError)
    @app.exception_handler(OutputBuildError)
    async def _handle_backend_error(_req: Request, exc: Exception) -> JSONResponse:
        logger.warning(
            "Kesalahan layanan pemrosesan (%s): %s",
            type(exc).__name__,
            sanitize_error_text(str(exc), extra_secrets=store.iter_active_secrets()),
        )
        detail = _resolve_static_error_detail(
            exc,
            _BACKEND_ERROR_MESSAGES,
            "Layanan pemrosesan mengalami gangguan sementara. Silakan coba lagi nanti.",
        )
        return JSONResponse({"detail": detail}, status_code=502)

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon() -> Response:
        if _FAVICON_PATH.is_file():
            return FileResponse(
                path=_FAVICON_PATH,
                media_type="image/x-icon",
                headers={"Cache-Control": "public, max-age=86400"},
            )
        return Response(status_code=204)

    @app.get("/", response_class=HTMLResponse)
    async def index() -> HTMLResponse:
        nonce = secrets.token_urlsafe(16)
        token_literal = _safe_json_for_html_script(token)
        template = _load_index_template()
        html = (
            template.replace("__CSP_NONCE__", nonce)
            .replace("__LOCAL_TOKEN_JSON__", token_literal)
            .replace("__APP_VERSION__", __version__)
        )
        csp = (
            f"default-src 'self'; script-src 'self' 'nonce-{nonce}'; "
            "style-src 'self'; font-src 'self'; img-src 'self' data:; connect-src 'self'; "
            "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
        )
        return HTMLResponse(
            content=html,
            headers={
                "Content-Security-Policy": csp,
                "Cross-Origin-Resource-Policy": "same-origin",
            },
        )

    static_assets = build_static_asset_allowlist(_STATIC_DIR)

    @app.get("/static/{asset_path:path}")
    async def serve_static_asset(asset_path: str) -> FileResponse:
        candidate = resolve_static_asset_path(static_assets, asset_path)
        if candidate is None or not candidate.is_file():
            raise HTTPException(status_code=404, detail="Static asset not found")
        media_type = _STATIC_MEDIA_TYPES.get(candidate.suffix.lower(), "application/octet-stream")
        return FileResponse(path=candidate, media_type=media_type)

    @app.get("/api/providers")
    async def list_ai_providers() -> dict[str, Any]:
        return get_provider_catalog_payload()

    @app.get("/api/meta")
    async def get_app_meta() -> dict[str, Any]:
        return {
            "qa_flags": dict(QA_FLAG_SEVERITY),
            "non_core_flags": dict(_NON_CORE_FLAG_SEVERITY),
            "labels": dict(QA_FLAG_LABELS),
            "extra_labels": dict(_EXTRA_FLAG_LABELS),
        }

    @app.post("/api/providers/models")
    async def list_provider_models(body: _ProviderModelsBody) -> dict[str, Any]:
        if body.provider != "openai_compat":
            raise HTTPException(
                status_code=400,
                detail="Daftar model dinamis hanya didukung untuk penyedia OpenAI-Compatible.",
            )
        effective_transport = (
            transport if transport is not None else getattr(manager, "transport", None)
        )
        target_key: Any = None
        if body.api_key is not None and body.api_key.strip():
            target_key = body.api_key.strip()
        elif body.key_id is not None and body.key_id.strip():
            target_key = store.get_key_by_id(body.provider, body.key_id)
            if target_key is None:
                raise HTTPException(
                    status_code=400,
                    detail="API key tidak ditemukan di penyimpanan.",
                )
        elif _is_default_openai_compat_base_url(body.base_url):
            target_key = store.get_key(body.provider)
        return await fetch_openai_compat_models(
            body.base_url,
            target_key,
            transport=effective_transport,
        )

    @app.get("/api/ollama/status", response_model=OllamaStatusResponse)
    async def get_ollama_status(base_url: str | None = None) -> OllamaStatusResponse:
        effective_transport = (
            transport if transport is not None else getattr(manager, "transport", None)
        )
        return await check_ollama_status(base_url, transport=effective_transport)

    @app.get("/api/scans/{scan_id}", response_model=WebScanSummary)
    async def get_scan_details(scan_id: str) -> WebScanSummary:
        return await manager.get_scan_summary(scan_id)

    @app.post("/api/estimate", response_model=CostEstimate)
    async def estimate_project_cost(body: _EstimateBody) -> CostEstimate:
        return await manager.estimate_cost(
            scan_id=body.scan_id,
            mode=body.mode,
            provider=body.provider,
            model_id=body.model,
            billing_tier=body.billing_tier,
            base_url=body.base_url,
            source_lang=body.source_lang,
        )

    async def _pick_folder_async() -> str | None:
        if folder_picker is None:
            return await asyncio.to_thread(_pick_folder_tkinter)
        res = folder_picker()
        if inspect.isawaitable(res):
            return await res
        return res

    def _guard_no_running_job(action: str) -> None:
        check_fn = getattr(manager, "ensure_no_running_job", None)
        if callable(check_fn):
            check_fn(action)

    picker_lock = asyncio.Lock()

    @app.post("/api/pick-folder")
    async def pick_folder_route() -> dict[str, str | None]:
        _guard_no_running_job("memilih folder game")
        if picker_lock.locked():
            raise JobConflictError("Dialog pemilihan folder sedang terbuka.")
        async with picker_lock:
            chosen = await _pick_folder_async()
            return {"path": str(chosen) if chosen else None}

    @app.post("/api/scan", response_model=WebScanSummary)
    async def scan_project(request: Request) -> WebScanSummary:
        _guard_no_running_job("memindai folder atau ZIP baru")
        content_type = request.headers.get("content-type", "").lower()
        if "multipart/form-data" in content_type:
            form = await request.form(max_files=1, max_fields=8, max_part_size=64 * 1024)
            try:
                upload = form.get("file")
                if not isinstance(upload, UploadFile) and not hasattr(upload, "read"):
                    raise HTTPException(
                        status_code=400,
                        detail="File ZIP belum dipilih atau tidak ditemukan pada formulir.",
                    )
                raw_provider = form.get("provider")
                provider_str = "gemini" if raw_provider is None else raw_provider
                if not isinstance(provider_str, str) or not provider_str.strip():
                    raise HTTPException(
                        status_code=400,
                        detail="Pilihan penyedia AI tidak valid.",
                    )
                provider = _PROVIDER_ADAPTER.validate_python(provider_str.strip())
                model_raw = form.get("model")
                model_id = (
                    model_raw.strip() if isinstance(model_raw, str) and model_raw.strip() else None
                )
                raw_source_lang = form.get("source_lang")
                cleaned_source = (
                    raw_source_lang.strip().lower() if isinstance(raw_source_lang, str) else ""
                )
                if cleaned_source not in ("", "auto", "en", "ja"):
                    raise HTTPException(
                        status_code=422,
                        detail="Nilai source_lang tidak valid (gunakan auto, en, atau ja).",
                    )
                source_lang: Literal["auto", "en", "ja"] = "auto"
                if cleaned_source == "en":
                    source_lang = "en"
                elif cleaned_source == "ja":
                    source_lang = "ja"
                try:
                    zip_bytes = await read_upload_bounded(
                        upload,  # type: ignore[arg-type]
                        max_bytes=MAX_ZIP_BYTES,
                        label="Uploaded ZIP archive",
                    )
                except UploadTooLargeError as exc:
                    raise HTTPException(status_code=413, detail=str(exc)) from exc
                return await manager.register_scan(
                    zip_bytes=zip_bytes,
                    provider=provider,
                    model_id=model_id,
                    source_lang=source_lang,
                )
            finally:
                await form.close()

        raw_json = await request.json()
        body = _ScanJsonBody.model_validate(raw_json)
        try:
            validated_root = validate_local_mv_project_path(body.project_path)
        except OSError as exc:
            logger.warning(
                "Validasi folder game gagal (%s): %s",
                type(exc).__name__,
                sanitize_error_text(str(exc), extra_secrets=store.iter_active_secrets()),
            )
            return JSONResponse(  # type: ignore[return-value]
                {
                    "detail": (
                        "Folder game tidak valid atau tidak dapat diakses. "
                        "Periksa kembali jalur folder yang dipilih."
                    )
                },
                status_code=400,
            )
        return await manager.register_scan(
            project_path=validated_root,
            provider=body.provider,
            model_id=body.model,
            source_lang=body.source_lang,
        )

    @app.get("/api/credentials", response_model=dict[str, CredentialStatus])
    async def list_credentials() -> dict[str, CredentialStatus]:
        return store.list_statuses()

    class _CredentialWriteStatus(CredentialStatus):
        downgraded: bool = False

    @app.post("/api/credentials", response_model=_CredentialWriteStatus)
    async def save_credential(body: _CredentialBody) -> _CredentialWriteStatus:
        _guard_no_running_job("mengubah kunci API")
        saved_source = store.set_key(body.provider, body.api_key, persist=body.persist)
        downgraded = body.persist in ("keyring", True) and saved_source == "session"
        status = store.get_status(body.provider)
        return _CredentialWriteStatus(**status.model_dump(), downgraded=downgraded)

    @app.delete("/api/credentials/{provider}", response_model=CredentialStatus)
    async def remove_credential(provider: AIProviderKind) -> CredentialStatus:
        _guard_no_running_job("menghapus kunci API")
        store.delete_key(provider)
        return store.get_status(provider)

    @app.post("/api/credentials/test")
    async def test_credential(body: _CredentialTestBody) -> dict[str, Any]:
        effective_transport = (
            transport if transport is not None else getattr(manager, "transport", None)
        )
        target_key: Any = None
        if body.api_key is not None and body.api_key.strip():
            target_key = body.api_key.strip()
        elif body.key_id is not None and body.key_id.strip():
            target_key = store.get_key_by_id(body.provider, body.key_id)
            if target_key is None:
                raise HTTPException(
                    status_code=400,
                    detail="API key tidak ditemukan di penyimpanan.",
                )
        elif body.provider != "ollama":
            if body.provider != "openai_compat" or _is_default_openai_compat_base_url(
                body.base_url
            ):
                target_key = store.get_key(body.provider)
            if target_key is None and not (
                body.provider == "openai_compat" and body.base_url and body.base_url.strip()
            ):
                raise HTTPException(
                    status_code=400,
                    detail="Masukkan atau pilih API key terlebih dahulu.",
                )
        effective_base_url = body.base_url if body.provider in ("ollama", "openai_compat") else None
        return await test_provider_api_key(
            body.provider,
            target_key,
            base_url=effective_base_url,
            transport=effective_transport,
        )

    @app.post("/api/credentials/{provider}/keys", response_model=_CredentialWriteStatus)
    async def add_pool_credential(
        provider: AIProviderKind,
        body: _AddPoolKeyBody,
    ) -> _CredentialWriteStatus:
        _guard_no_running_job("menambah kunci API cadangan")
        info = store.add_key(provider, body.api_key, persist=body.persist, label=body.label)
        downgraded = body.persist in ("keyring", True) and info.source == "session"
        status = store.get_status(provider)
        return _CredentialWriteStatus(**status.model_dump(), downgraded=downgraded)

    @app.delete("/api/credentials/{provider}/keys/{key_id}", response_model=CredentialStatus)
    async def remove_pool_credential(
        provider: AIProviderKind,
        key_id: str,
    ) -> CredentialStatus:
        _guard_no_running_job("menghapus kunci API cadangan")
        store.remove_key(provider, key_id)
        return store.get_status(provider)

    @app.post("/api/profile")
    async def build_style_profile(body: _ProfileBody) -> dict[str, str]:
        _guard_no_running_job("menjalankan analisis gaya bahasa")
        kwargs: dict[str, Any] = {
            "scan_id": body.scan_id,
            "provider": body.provider,
            "model_id": body.model,
            "base_url": body.base_url,
            "billing_tier": body.billing_tier,
        }
        if body.source_lang is not None:
            kwargs["source_lang"] = body.source_lang
        prof = await manager.run_profiler(**kwargs)
        return {
            "profile_yaml": prof.to_yaml(),
            "glossary_hash": prof.glossary_hash(),
            "pronoun_matrix_hash": prof.pronoun_matrix_hash(),
            "style_guide_hash": prof.style_guide_hash(),
        }

    @app.get("/api/templates/{kind}")
    async def download_custom_rules_template(kind: Literal["glossary", "qa_rules"]) -> Response:
        content = STARTER_GLOSSARY_YAML if kind == "glossary" else STARTER_QA_RULES_YAML
        return Response(
            content=content,
            media_type="text/yaml; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{kind}_starter.yaml"'},
        )

    @app.post("/api/custom-rules/validate")
    async def validate_custom_rules(body: _CustomRulesValidateBody) -> JSONResponse:
        if len(body.content.encode("utf-8")) > MAX_RULES_YAML_BYTES:
            return JSONResponse(
                {"detail": "Custom rules YAML exceeds 512 KB limit"},
                status_code=413,
            )
        try:
            if body.kind == "glossary":
                terms = await asyncio.to_thread(parse_custom_glossary_text, body.content)
                return JSONResponse({"valid": True, "summary": {"terms": len(terms)}})
            rules = await asyncio.to_thread(parse_custom_qa_rules_text, body.content)
            return JSONResponse(
                {
                    "valid": True,
                    "summary": {
                        "avoid": len(rules.prompt_avoid_words),
                        "replacements": len(rules.replacements),
                        "forbidden": len(rules.qa_forbidden_words),
                    },
                }
            )
        except yaml.YAMLError as exc:
            logger.warning(
                "Validasi aturan kustom (%s) gagal karena YAML tidak valid: %s",
                body.kind,
                sanitize_error_text(str(exc), extra_secrets=store.iter_active_secrets()),
            )
            return JSONResponse(
                {
                    "detail": (
                        "Format YAML/JSON tidak valid. Periksa kembali penulisan "
                        "tanda kutip, titik dua, dan indentasi."
                    )
                },
                status_code=400,
            )
        except (ValueError, TypeError) as exc:
            logger.warning(
                "Validasi aturan kustom (%s) ditolak (%s): %s",
                body.kind,
                type(exc).__name__,
                sanitize_error_text(str(exc), extra_secrets=store.iter_active_secrets()),
            )
            detail = (
                "Format glosarium kustom tidak valid. Pastikan setiap entri memiliki "
                "istilah sumber dan terjemahan yang benar."
                if body.kind == "glossary"
                else "Format aturan QA kustom tidak valid. Periksa struktur YAML/JSON "
                "serta pola regex yang dimasukkan."
            )
            return JSONResponse({"detail": detail}, status_code=400)

    def _has_yaml_comments(raw_text: str | None) -> bool:
        if not raw_text:
            return False
        return any(line.lstrip().startswith("#") for line in raw_text.splitlines())

    def _build_custom_glossary_digest_profile(
        terms: dict[str, GlossaryTerm],
    ) -> GameStyleProfile:
        return GameStyleProfile(genre_and_tone="", glossary=terms)

    def _serialize_custom_glossary_yaml(terms: dict[str, GlossaryTerm]) -> str:
        payload: dict[str, dict[str, Any]] = {}
        for src, term in terms.items():
            entry: dict[str, Any] = {
                "target": term.target,
                "mode": term.mode,
            }
            if term.category:
                entry["category"] = term.category
            if term.buckets:
                entry["buckets"] = list(term.buckets)
            payload[src] = entry
        return yaml.safe_dump({"glossary": payload}, sort_keys=False, allow_unicode=True)

    @app.post("/api/glossary/parse")
    async def parse_glossary_drawer(body: _GlossaryParseBody) -> JSONResponse:
        for raw_field in (body.profile_yaml, body.custom_glossary_yaml):
            if raw_field is not None and len(raw_field.encode("utf-8")) > MAX_RULES_YAML_BYTES:
                return JSONResponse(
                    {"detail": "YAML payload exceeds 512 KB limit"},
                    status_code=413,
                )
        raw_profile = (body.profile_yaml or "").strip()
        raw_custom = (body.custom_glossary_yaml or "").strip()
        warnings: list[str] = []

        try:
            profile: GameStyleProfile | None = None
            if raw_profile:
                profile = await asyncio.to_thread(GameStyleProfile.from_yaml, raw_profile)
            custom_terms: dict[str, GlossaryTerm] = {}
            if raw_custom:
                custom_terms = await asyncio.to_thread(parse_custom_glossary_text, raw_custom)
        except yaml.YAMLError as exc:
            logger.warning(
                "Parsing glosarium gagal karena YAML tidak valid: %s",
                sanitize_error_text(str(exc), extra_secrets=store.iter_active_secrets()),
            )
            return JSONResponse(
                {
                    "detail": (
                        "Format YAML/JSON tidak valid. Periksa kembali penulisan "
                        "tanda kutip, titik dua, alias, dan indentasi."
                    )
                },
                status_code=400,
            )
        except (ValueError, TypeError) as exc:
            logger.warning(
                "Parsing glosarium ditolak (%s): %s",
                type(exc).__name__,
                sanitize_error_text(str(exc), extra_secrets=store.iter_active_secrets()),
            )
            return JSONResponse(
                {
                    "detail": (
                        "Format glosarium atau profil tidak valid. Pastikan struktur YAML "
                        "sesuai skema LokaRPG."
                    )
                },
                status_code=400,
            )

        if raw_profile and raw_custom:
            source_type = "both"
        elif raw_profile:
            source_type = "profile"
        elif raw_custom:
            source_type = "custom_glossary"
        else:
            source_type = "empty"

        merged_entries: dict[str, dict[str, Any]] = {}
        if profile is not None:
            for src, term in profile.glossary.items():
                merged_entries[src] = {
                    "source": src,
                    "target": term.target,
                    "mode": term.mode,
                    "confidence": term.confidence,
                    "category": term.category,
                    "buckets": list(term.buckets),
                    "origin": "profile",
                }
        for src, term in custom_terms.items():
            if src in merged_entries:
                warnings.append(f"Istilah '{src}' dari custom glossary menimpa entri profil.")
            merged_entries[src] = {
                "source": src,
                "target": term.target,
                "mode": term.mode,
                "confidence": "high",
                "category": term.category,
                "buckets": list(term.buckets),
                "origin": "custom",
            }

        characters: list[dict[str, Any]] = []
        meta: dict[str, Any] | None = None
        if profile is not None:
            for speaker, rule in profile.pronoun_matrix.items():
                characters.append(
                    {
                        "speaker": speaker,
                        "self_pronoun": rule.self_pronoun,
                        "other_pronoun": rule.other_pronoun,
                        "tone": rule.tone,
                        "casualness_tier": rule.casualness_tier,
                        "emotional_style_shifts": rule.emotional_style_shifts,
                        "addressee_overrides": {
                            addr: ov.model_dump(mode="json")
                            for addr, ov in rule.addressee_overrides.items()
                        },
                    }
                )
            meta = {
                "version": profile.version,
                "game_title": profile.game_title,
                "genre_and_tone": profile.genre_and_tone,
                "default_casualness_tier": profile.default_casualness_tier,
                "genre_guard": profile.genre_guard,
                "prompt_avoid_words": list(profile.prompt_avoid_words),
                "sfx_mode": profile.sfx_mode,
            }

        has_comments = _has_yaml_comments(body.profile_yaml) or _has_yaml_comments(
            body.custom_glossary_yaml
        )
        return JSONResponse(
            {
                "source_type": source_type,
                "glossary": list(merged_entries.values()),
                "characters": characters,
                "meta": meta,
                "has_comments": has_comments,
                "warnings": warnings,
            }
        )

    @app.post("/api/glossary/serialize")
    async def serialize_glossary_drawer(body: _GlossarySerializeBody) -> JSONResponse:
        if (
            body.base_yaml is not None
            and len(body.base_yaml.encode("utf-8")) > MAX_RULES_YAML_BYTES
        ):
            return JSONResponse(
                {"detail": "YAML payload exceeds 512 KB limit"},
                status_code=413,
            )

        raw_base = body.base_yaml if body.base_yaml is not None else ""
        base_stripped = raw_base.strip()

        try:
            if body.target == "custom_glossary":
                base_terms: dict[str, GlossaryTerm] = {}
                if base_stripped:
                    base_terms = await asyncio.to_thread(parse_custom_glossary_text, base_stripped)
                base_hash_profile = _build_custom_glossary_digest_profile(base_terms)
                if not body.dirty:
                    return JSONResponse(
                        {
                            "yaml": raw_base,
                            "glossary_hash": base_hash_profile.glossary_hash(),
                            "pronoun_matrix_hash": base_hash_profile.pronoun_matrix_hash(),
                            "style_guide_hash": base_hash_profile.style_guide_hash(),
                            "changed": False,
                        }
                    )

                new_terms: dict[str, GlossaryTerm] = {}
                for item in body.glossary or ():
                    if item.origin == "profile" and not item.edited:
                        continue
                    src = item.source.strip()
                    if not src:
                        continue
                    target = item.target.strip()
                    if item.mode == "keep" and not target:
                        target = src
                    if not target:
                        raise ValueError(
                            f"Custom glossary entry {src!r} requires a non-empty target"
                        )
                    category = item.category.strip() or "Custom"
                    new_terms[src] = GlossaryTerm(
                        target=target,
                        mode=item.mode,
                        confidence="high",
                        category=category,
                        buckets=tuple(item.buckets),
                    )

                new_hash_profile = _build_custom_glossary_digest_profile(new_terms)
                if (
                    body.base_yaml is not None
                    and new_hash_profile.glossary_hash() == base_hash_profile.glossary_hash()
                    and new_hash_profile.pronoun_matrix_hash()
                    == base_hash_profile.pronoun_matrix_hash()
                    and new_hash_profile.style_guide_hash() == base_hash_profile.style_guide_hash()
                ):
                    return JSONResponse(
                        {
                            "yaml": raw_base,
                            "glossary_hash": base_hash_profile.glossary_hash(),
                            "pronoun_matrix_hash": base_hash_profile.pronoun_matrix_hash(),
                            "style_guide_hash": base_hash_profile.style_guide_hash(),
                            "changed": False,
                        }
                    )

                out_yaml = await asyncio.to_thread(_serialize_custom_glossary_yaml, new_terms)
                if len(out_yaml.encode("utf-8")) > MAX_RULES_YAML_BYTES:
                    return JSONResponse(
                        {"detail": "Serialized YAML payload exceeds 512 KB limit"},
                        status_code=413,
                    )
                return JSONResponse(
                    {
                        "yaml": out_yaml,
                        "glossary_hash": new_hash_profile.glossary_hash(),
                        "pronoun_matrix_hash": new_hash_profile.pronoun_matrix_hash(),
                        "style_guide_hash": new_hash_profile.style_guide_hash(),
                        "changed": True,
                    }
                )

            base_profile: GameStyleProfile | None = None
            if base_stripped:
                base_profile = await asyncio.to_thread(GameStyleProfile.from_yaml, base_stripped)

            if not body.dirty:
                hash_src = base_profile or GameStyleProfile(genre_and_tone="")
                return JSONResponse(
                    {
                        "yaml": raw_base,
                        "glossary_hash": hash_src.glossary_hash(),
                        "pronoun_matrix_hash": hash_src.pronoun_matrix_hash(),
                        "style_guide_hash": hash_src.style_guide_hash(),
                        "changed": False,
                    }
                )

            if body.glossary is None:
                new_glossary: dict[str, GlossaryTerm] = (
                    dict(base_profile.glossary) if base_profile is not None else {}
                )
            else:
                profile_items = [item for item in body.glossary if item.origin == "profile"]
                has_edited_profile_term = any(item.edited for item in profile_items)
                incoming_profile_keys = {
                    item.source.strip() for item in profile_items if item.source.strip()
                }
                removed_profile_term = base_profile is not None and incoming_profile_keys != set(
                    base_profile.glossary.keys()
                )
                if (
                    base_profile is not None
                    and not has_edited_profile_term
                    and not removed_profile_term
                ):
                    new_glossary = dict(base_profile.glossary)
                else:
                    new_glossary = {}
                    for item in profile_items:
                        src = item.source.strip()
                        if not src:
                            continue
                        target = item.target.strip()
                        if item.mode == "keep" and not target:
                            target = src
                        if not target:
                            raise ValueError(
                                f"Profile glossary entry {src!r} requires a non-empty target"
                            )
                        new_glossary[src] = GlossaryTerm(
                            target=target,
                            mode=item.mode,
                            confidence=item.confidence,
                            category=item.category.strip(),
                            buckets=tuple(item.buckets),
                        )

            if body.characters is not None:
                new_matrix: dict[str, PronounRule] = {}
                for ch in body.characters:
                    spk = ch.speaker.strip()
                    if not spk:
                        continue
                    new_matrix[spk] = PronounRule(
                        self_pronoun=ch.self_pronoun,
                        other_pronoun=ch.other_pronoun,
                        tone=ch.tone,
                        casualness_tier=ch.casualness_tier,
                        emotional_style_shifts=ch.emotional_style_shifts,
                        addressee_overrides=dict(ch.addressee_overrides),
                    )
            elif base_profile is not None:
                new_matrix = dict(base_profile.pronoun_matrix)
            else:
                new_matrix = {}

            meta_in = body.meta
            version = (
                meta_in.version
                if meta_in is not None and meta_in.version is not None
                else (base_profile.version if base_profile is not None else 1)
            )
            game_title = (
                meta_in.game_title
                if meta_in is not None and meta_in.game_title is not None
                else (base_profile.game_title if base_profile is not None else "")
            )
            genre_and_tone = (
                meta_in.genre_and_tone
                if meta_in is not None and meta_in.genre_and_tone is not None
                else (base_profile.genre_and_tone if base_profile is not None else "")
            )
            default_tier = (
                meta_in.default_casualness_tier
                if meta_in is not None and meta_in.default_casualness_tier is not None
                else (
                    base_profile.default_casualness_tier
                    if base_profile is not None
                    else "tier_2_santai_natural"
                )
            )
            genre_guard = (
                meta_in.genre_guard
                if meta_in is not None and meta_in.genre_guard is not None
                else (base_profile.genre_guard if base_profile is not None else "")
            )
            prompt_avoid_words = (
                tuple(meta_in.prompt_avoid_words)
                if meta_in is not None and meta_in.prompt_avoid_words is not None
                else (base_profile.prompt_avoid_words if base_profile is not None else ())
            )
            sfx_mode: SfxMode = (
                meta_in.sfx_mode
                if meta_in is not None and meta_in.sfx_mode is not None
                else (base_profile.sfx_mode if base_profile is not None else "localize")
            )
            formal_speakers = base_profile.formal_speakers if base_profile is not None else ()
            slang_allowlist = base_profile.slang_allowlist if base_profile is not None else ()

            new_profile = GameStyleProfile(
                version=version,
                game_title=game_title,
                genre_and_tone=genre_and_tone,
                default_casualness_tier=default_tier,
                genre_guard=genre_guard,
                pronoun_matrix=new_matrix,
                glossary=new_glossary,
                prompt_avoid_words=prompt_avoid_words,
                formal_speakers=formal_speakers,
                sfx_mode=sfx_mode,
                slang_allowlist=slang_allowlist,
            )

            if (
                base_profile is not None
                and new_profile.glossary_hash() == base_profile.glossary_hash()
                and new_profile.pronoun_matrix_hash() == base_profile.pronoun_matrix_hash()
                and new_profile.style_guide_hash() == base_profile.style_guide_hash()
                and new_profile.sfx_mode == base_profile.sfx_mode
                and new_profile.formal_speakers == base_profile.formal_speakers
                and new_profile.slang_allowlist == base_profile.slang_allowlist
            ):
                return JSONResponse(
                    {
                        "yaml": raw_base,
                        "glossary_hash": base_profile.glossary_hash(),
                        "pronoun_matrix_hash": base_profile.pronoun_matrix_hash(),
                        "style_guide_hash": base_profile.style_guide_hash(),
                        "changed": False,
                    }
                )

            out_yaml = await asyncio.to_thread(new_profile.to_yaml)
            if len(out_yaml.encode("utf-8")) > MAX_RULES_YAML_BYTES:
                return JSONResponse(
                    {"detail": "Serialized YAML payload exceeds 512 KB limit"},
                    status_code=413,
                )
            return JSONResponse(
                {
                    "yaml": out_yaml,
                    "glossary_hash": new_profile.glossary_hash(),
                    "pronoun_matrix_hash": new_profile.pronoun_matrix_hash(),
                    "style_guide_hash": new_profile.style_guide_hash(),
                    "changed": True,
                }
            )
        except yaml.YAMLError as exc:
            logger.warning(
                "Serialisasi glosarium (%s) gagal karena YAML tidak valid: %s",
                body.target,
                sanitize_error_text(str(exc), extra_secrets=store.iter_active_secrets()),
            )
            return JSONResponse(
                {
                    "detail": (
                        "Format YAML/JSON tidak valid. Periksa kembali penulisan "
                        "tanda kutip, titik dua, alias, dan indentasi."
                    )
                },
                status_code=400,
            )
        except (ValueError, TypeError) as exc:
            logger.warning(
                "Serialisasi glosarium (%s) ditolak (%s): %s",
                body.target,
                type(exc).__name__,
                sanitize_error_text(str(exc), extra_secrets=store.iter_active_secrets()),
            )
            return JSONResponse(
                {"detail": ("Data glosarium atau profil tidak valid untuk diserialisasi ke YAML.")},
                status_code=400,
            )

    @app.post("/api/jobs", response_model=JobSnapshot)
    async def start_translation_job(body: _StartJobBody) -> JobSnapshot:
        return await manager.start_job(
            scan_id=body.scan_id,
            mode=body.mode,
            free_engine=body.free_engine,
            register=body.style_register,
            provider=body.provider,
            model_id=body.model,
            base_url=body.base_url,
            billing_tier=body.billing_tier,
            temperature=body.temperature,
            extra_params=body.extra_params,
            fallback_chain=body.fallback_chain,
            profile_yaml=body.profile_yaml,
            custom_glossary_yaml=body.custom_glossary_yaml,
            custom_qa_rules_yaml=body.custom_qa_rules_yaml,
            source_lang=body.source_lang,
            jp_entity_mode=body.jp_entity_mode,
            auto_repair=body.auto_repair,
            layout_profile=body.layout_profile,
            save_safe=body.save_safe,
            sfx_mode=body.sfx_mode,
        )

    @app.post("/api/jobs/{job_id}/pause", response_model=JobSnapshot)
    async def pause_translation_job(job_id: str) -> JobSnapshot:
        return manager.pause_job(job_id)

    @app.post("/api/jobs/{job_id}/resume", response_model=JobSnapshot)
    async def resume_translation_job(
        job_id: str,
        body: Annotated[_ResumeJobBody | None, Body()] = None,
    ) -> JobSnapshot:
        if body is None:
            if hasattr(manager, "resume_job_async"):
                return await manager.resume_job_async(job_id)
            return await asyncio.to_thread(manager.resume_job, job_id)
        if body.api_key is not None and body.api_key.strip():
            snap = manager.get_snapshot(job_id)
            target_mode = body.mode or snap.mode
            raw_prov = body.provider or snap.provider
            if (
                snap.status == "paused"
                and target_mode != "free"
                and raw_prov
                in (
                    "gemini",
                    "deepseek",
                    "groq",
                    "openrouter",
                    "openai_compat",
                    "mistral",
                )
            ):
                store.set_key(raw_prov, body.api_key.strip(), persist=body.persist)  # type: ignore[arg-type]
        extra_kwargs: dict[str, Any] = {}
        if body.free_engine is not None:
            extra_kwargs["free_engine"] = body.free_engine
        if body.temperature is not None:
            extra_kwargs["temperature"] = body.temperature
        if "extra_params" in body.model_fields_set:
            extra_kwargs["extra_params"] = body.extra_params
        if body.source_lang is not None:
            extra_kwargs["source_lang"] = body.source_lang
        if body.retry_quarantined:
            extra_kwargs["retry_quarantined"] = True
        if hasattr(manager, "resume_job_async"):
            return await manager.resume_job_async(
                job_id,
                mode=body.mode,
                provider=body.provider,
                model_id=body.model,
                base_url=body.base_url,
                billing_tier=body.billing_tier,
                register=body.style_register,
                **extra_kwargs,
            )
        return manager.resume_job(
            job_id,
            mode=body.mode,
            provider=body.provider,
            model_id=body.model,
            base_url=body.base_url,
            billing_tier=body.billing_tier,
            register=body.style_register,
            **extra_kwargs,
        )

    @app.post("/api/jobs/{job_id}/cancel", response_model=JobSnapshot)
    async def cancel_translation_job(job_id: str) -> JobSnapshot:
        return manager.cancel_job(job_id)

    @app.get("/api/jobs", response_model=list[JobSnapshot])
    async def list_translation_jobs() -> list[JobSnapshot]:
        return manager.list_jobs()

    @app.get("/api/jobs/{job_id}", response_model=JobSnapshot)
    async def get_job_status(job_id: str) -> JobSnapshot:
        return manager.get_snapshot(job_id)

    @app.get("/api/jobs/{job_id}/client-batch")
    async def claim_client_batch_route(
        job_id: str,
        timeout: Annotated[float, Query(ge=0.05, le=15.0)] = 15.0,
    ) -> dict[str, Any]:
        return await manager.claim_client_batch(job_id, timeout=timeout)

    @app.post("/api/jobs/{job_id}/client-batch")
    async def submit_client_batch_route(
        job_id: str,
        body: _ClientBatchSubmitBody,
    ) -> dict[str, str]:
        return await manager.submit_client_batch(
            job_id,
            batch_id=body.batch_id,
            translations=body.translations,
            failed_indices=body.failed_indices,
            error=body.error,
        )

    @app.get("/api/jobs/{job_id}/events")
    async def stream_job_events(
        job_id: str,
        after_seq: int = Query(default=0, ge=0),
    ) -> StreamingResponse:
        manager.get_snapshot(job_id)
        if shutdown_event.is_set() or manager.is_shutting_down:

            async def _empty_stream() -> AsyncIterator[str]:
                if False:  # pragma: no cover
                    yield ""

            return StreamingResponse(
                _empty_stream(),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-store",
                    "X-Accel-Buffering": "no",
                },
            )

        # Reserve slot atomically before returning StreamingResponse so overflow yields HTTP 409.
        sub_queue = manager.reserve_subscriber(job_id, after_seq=after_seq)
        finalize_handle: weakref.finalize[Any, Any] | None = None

        def _release_once() -> None:
            if finalize_handle is not None:
                finalize_handle.detach()
            if sub_queue is not None:
                manager.release_subscriber(job_id, sub_queue)

        async def _event_stream() -> AsyncIterator[str]:
            if sub_queue is None or shutdown_event.is_set() or manager.is_shutting_down:
                _release_once()
                return
            sub_iter: AsyncIterator[tuple[str, str]] | None = None
            shutdown_waiter: asyncio.Task[bool] | None = None
            next_item_task: asyncio.Task[tuple[str, str]] | None = None
            try:
                reserved_tok = _RESERVED_SUB_QUEUE.set(sub_queue)
                try:
                    sub_iter = manager.subscribe(job_id, after_seq=after_seq).__aiter__()
                    first_item = await sub_iter.__anext__()
                except StopAsyncIteration:
                    return
                finally:
                    _RESERVED_SUB_QUEUE.reset(reserved_tok)
                first_name, first_payload = first_item
                if first_name == "keepalive":
                    yield ": keepalive\n\n"
                else:
                    yield f"event: {first_name}\ndata: {first_payload}\n\n"
                while not (shutdown_event.is_set() or manager.is_shutting_down):
                    if shutdown_waiter is None:
                        shutdown_waiter = asyncio.create_task(shutdown_event.wait())
                    next_item_task = asyncio.create_task(sub_iter.__anext__())
                    done, _ = await asyncio.wait(
                        {next_item_task, shutdown_waiter},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if (
                        shutdown_waiter in done
                        or shutdown_event.is_set()
                        or manager.is_shutting_down
                    ):
                        next_item_task.cancel()
                        with suppress(asyncio.CancelledError, StopAsyncIteration):
                            await next_item_task
                        next_item_task = None
                        return
                    try:
                        event_name, payload = next_item_task.result()
                    except StopAsyncIteration:
                        next_item_task = None
                        return
                    next_item_task = None
                    if event_name == "keepalive":
                        yield ": keepalive\n\n"
                    else:
                        yield f"event: {event_name}\ndata: {payload}\n\n"
            finally:
                if next_item_task is not None and not next_item_task.done():
                    next_item_task.cancel()
                    with suppress(asyncio.CancelledError, StopAsyncIteration):
                        await next_item_task
                if shutdown_waiter is not None and not shutdown_waiter.done():
                    shutdown_waiter.cancel()
                    with suppress(asyncio.CancelledError):
                        await shutdown_waiter
                if sub_iter is not None:
                    aclose = getattr(sub_iter, "aclose", None)
                    if callable(aclose):
                        with suppress(Exception):
                            await aclose()
                _release_once()

        gen = _event_stream()
        try:
            if sub_queue is not None:
                finalize_handle = weakref.finalize(
                    gen, manager.release_subscriber, job_id, sub_queue
                )
            return StreamingResponse(
                gen,
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-store",
                    "X-Accel-Buffering": "no",
                },
            )
        except BaseException:
            _release_once()
            raise

    @app.get("/api/jobs/{job_id}/summary", response_model=WebJobSummary)
    async def get_job_summary_route(job_id: str) -> WebJobSummary:
        return await manager.get_job_summary(job_id)

    @app.get("/api/jobs/{job_id}/download/{artifact}")
    async def download_job_artifact(
        job_id: str,
        artifact: ArtifactKind,
        collapsed: bool = False,
    ) -> FileResponse:
        if hasattr(manager, "acquire_pinned_artifact"):
            path, filename, media_type, release_pin = await manager.acquire_pinned_artifact(
                job_id,
                artifact,
                collapsed=collapsed,
            )
            try:
                return PinnedFileResponse(
                    path=path,
                    filename=filename,
                    media_type=media_type,
                    release_pin=release_pin,
                )
            except BaseException:
                release_pin()
                raise
        path, filename, media_type = await manager.get_artifact_path(
            job_id,
            artifact,
            collapsed=collapsed,
        )
        return FileResponse(
            path=path,
            filename=filename,
            media_type=media_type,
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/api/jobs/{job_id}/import-xlsx")
    async def import_job_xlsx(job_id: str, request: Request) -> dict[str, int]:
        form = await request.form(max_files=1, max_fields=2, max_part_size=64 * 1024)
        try:
            file = form.get("file")
            if not isinstance(file, UploadFile) and not hasattr(file, "read"):
                raise HTTPException(
                    status_code=400,
                    detail="File Excel (.xlsx) belum dipilih atau tidak ditemukan pada formulir.",
                )
            try:
                raw_bytes = await read_upload_bounded(
                    file,
                    max_bytes=MAX_XLSX_BYTES,
                    label="Uploaded XLSX file",
                )
            except UploadTooLargeError as exc:
                raise HTTPException(status_code=413, detail=str(exc)) from exc
        finally:
            await form.close()
        if not raw_bytes:
            raise HTTPException(
                status_code=400,
                detail="File Excel (.xlsx) yang diunggah kosong.",
            )
        try:
            imported = await manager.import_xlsx_for_job(job_id, raw_bytes)
        except Exception as exc:
            # Check lazily so importing lokarpg.web.server does not eagerly load openpyxl.
            openpyxl_exc_mod = sys.modules.get("openpyxl.utils.exceptions")
            invalid_file_exc = getattr(openpyxl_exc_mod, "InvalidFileException", None)
            if invalid_file_exc is not None and isinstance(exc, invalid_file_exc):
                logger.warning(
                    "Permintaan tidak valid (%s): %s",
                    type(exc).__name__,
                    sanitize_error_text(str(exc), extra_secrets=store.iter_active_secrets()),
                )
                return JSONResponse({"detail": _INVALID_XLSX_DETAIL}, status_code=400)
            raise
        return {"imported_rows": imported}

    @app.get("/api/jobs/{job_id}/units", response_model=EditorUnitsResponse)
    async def list_job_editor_units(
        job_id: str,
        file: str | None = None,
        status: str = "all",
        flag: str | None = None,
        q: str | None = None,
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> EditorUnitsResponse:
        return await manager.list_editor_units(
            job_id,
            file=file,
            status=status,
            flag=flag,
            q=q,
            limit=limit,
            offset=offset,
        )

    @app.get("/api/jobs/{job_id}/skipped", response_model=SkippedUnitsResponse)
    async def list_job_skipped_units(
        job_id: str,
        file: str | None = None,
        reason: str | None = None,
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> SkippedUnitsResponse:
        return await manager.list_skipped_units(
            job_id,
            file=file,
            reason=reason,
            limit=limit,
            offset=offset,
        )

    @app.post("/api/jobs/{job_id}/units/{unit_id}/preview")
    async def preview_job_editor_unit(
        job_id: str,
        unit_id: str,
        body: Annotated[_EditorUnitPreviewBody | None, Body()] = None,
    ) -> dict[str, Any]:
        draft_text = body.text if body is not None else None
        try:
            return await manager.get_unit_preview(job_id, unit_id, draft_text=draft_text)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Unit tidak ditemukan.") from exc

    @app.get("/api/jobs/{job_id}/assets/face")
    async def get_job_face_asset(
        job_id: str,
        name: Annotated[str, Query(min_length=1, max_length=256)],
        index: Annotated[int, Query(ge=0, le=7)] = 0,
    ) -> Response:
        try:
            png_bytes = await manager.get_face_asset_png(job_id, name, index)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if png_bytes is None:
            raise HTTPException(status_code=404, detail="Face portrait tidak ditemukan.")
        return Response(
            content=png_bytes,
            media_type="image/png",
            headers={
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "private, max-age=300",
            },
        )

    @app.post(
        "/api/jobs/{job_id}/units/replace-preview",
        response_model=EditorReplacePreviewResponse,
    )
    async def preview_job_editor_replace(
        job_id: str,
        body: _EditorReplaceBody,
    ) -> EditorReplacePreviewResponse:
        return await manager.preview_replace_units(
            job_id,
            find=body.find,
            replace=body.replace,
            scope=body.scope,
            file_name=body.file_name,
            case_sensitive=body.case_sensitive,
            whole_word=body.whole_word,
        )

    @app.post(
        "/api/jobs/{job_id}/units/replace-apply",
        response_model=EditorReplaceApplyResponse,
    )
    async def apply_job_editor_replace(
        job_id: str,
        body: _EditorReplaceBody,
    ) -> EditorReplaceApplyResponse:
        return await manager.apply_replace_units(
            job_id,
            find=body.find,
            replace=body.replace,
            scope=body.scope,
            file_name=body.file_name,
            case_sensitive=body.case_sensitive,
            whole_word=body.whole_word,
            expected_preview_hash=body.expected_preview_hash,
        )

    @app.post(
        "/api/jobs/{job_id}/units/undo-batch",
        response_model=EditorBatchMutationResponse,
    )
    async def undo_job_editor_batch(job_id: str) -> EditorBatchMutationResponse:
        return await manager.undo_editor_batch(job_id)

    @app.post(
        "/api/jobs/{job_id}/units/reset-all",
        response_model=EditorBatchMutationResponse,
    )
    async def reset_job_editor_units(
        job_id: str,
        body: _EditorResetAllBody | None = None,
    ) -> EditorBatchMutationResponse:
        payload = body or _EditorResetAllBody()
        return await manager.reset_editor_units(
            job_id,
            scope=payload.scope,
            file_name=payload.file_name,
        )

    @app.patch(
        "/api/jobs/{job_id}/units/{unit_id}",
        response_model=EditorUnitMutationResponse,
    )
    async def patch_job_editor_unit(
        job_id: str,
        unit_id: str,
        body: _EditorUnitPatchBody,
    ) -> EditorUnitMutationResponse:
        return await manager.update_editor_unit(job_id, unit_id, body.translated_text)

    @app.post(
        "/api/jobs/{job_id}/units/{unit_id}/reset",
        response_model=EditorUnitMutationResponse,
    )
    async def reset_job_editor_unit(
        job_id: str,
        unit_id: str,
    ) -> EditorUnitMutationResponse:
        return await manager.reset_editor_unit(job_id, unit_id)

    @app.post(
        "/api/jobs/{job_id}/units/{unit_id}/repair",
        response_model=EditorUnitMutationResponse,
    )
    async def repair_action_job_editor_unit(
        job_id: str,
        unit_id: str,
        body: _EditorRepairActionBody,
    ) -> EditorUnitMutationResponse:
        if body.action == "reject":
            return await manager.reject_editor_repair(job_id, unit_id)
        raise HTTPException(status_code=400, detail="Unsupported repair action")

    @app.post("/api/jobs/{job_id}/rebuild", response_model=EditorRebuildResponse)
    async def rebuild_job_editor_artifacts(job_id: str) -> EditorRebuildResponse:
        return await manager.rebuild_job_artifacts(job_id)

    # Wrap security middlewares LIFO: TrustedHost outermost, LocalSecurity middle,
    # JSON body size cap innermost so auth/origin run first and headers attach to 413.
    app.add_middleware(_JsonBodySizeMiddleware)
    app.add_middleware(
        LocalSecurityMiddleware,
        allowed_origins=allowed_origins,
        session_token=token,
        allow_sse_query_token=allow_sse_query_token,
    )
    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=["127.0.0.1", "localhost"],
        www_redirect=False,
    )
    return app
