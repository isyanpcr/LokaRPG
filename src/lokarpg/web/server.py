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
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from typing import Annotated, Any, Literal

import yaml
from fastapi import Body, FastAPI, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from openpyxl.utils.exceptions import InvalidFileException
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter
from starlette.middleware.trustedhost import TrustedHostMiddleware

from lokarpg import __version__
from lokarpg._paths import WEB_STATIC_DIR, WEB_TEMPLATES_DIR
from lokarpg.core.builder import OutputBuildError
from lokarpg.core.custom_rules import (
    STARTER_GLOSSARY_YAML,
    STARTER_QA_RULES_YAML,
    parse_custom_glossary_text,
    parse_custom_qa_rules_text,
)
from lokarpg.core.models import (
    AIProviderKind,
    BillingTier,
    CostEstimate,
    CredentialStatus,
    EditorBatchMutationResponse,
    EditorRebuildResponse,
    EditorReplaceApplyResponse,
    EditorReplacePreviewResponse,
    EditorScope,
    EditorUnitMutationResponse,
    EditorUnitsResponse,
    FallbackProviderEntry,
    FreeEngineKind,
    JobSnapshot,
    OllamaStatusResponse,
    ProjectInspectionError,
    TranslationMode,
    WebJobSummary,
    WebScanSummary,
)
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
    ArtifactKind,
    EditorValidationError,
    JobConflictError,
    JobManager,
    JobNotFoundError,
    ScanNotFoundError,
    UnitNotFoundError,
)
from lokarpg.web.security import (
    DEFAULT_WEB_PORT,
    MAX_RULES_YAML_BYTES,
    MAX_XLSX_BYTES,
    MAX_ZIP_BYTES,
    CredentialStore,
    LocalSecurityMiddleware,
    UnsafeArchiveError,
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
    scan_id: str
    mode: TranslationMode = "ai"
    provider: AIProviderKind = "gemini"
    model: str | None = None
    billing_tier: BillingTier = "free"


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
        InvalidFileException,
        "File Excel (.xlsx) rusak atau formatnya tidak didukung.",
    ),
    (
        ET.ParseError,
        "Format file XML atau dokumen tidak valid atau rusak.",
    ),
    (
        sqlite3.Error,
        "Terjadi gangguan saat membaca atau menyimpan basis data cache lokal.",
    ),
    (
        OSError,
        "Gagal mengakses file atau folder yang dipilih. Periksa keberadaan dan izin aksesnya.",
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
    project_path: str = Field(min_length=1)
    provider: AIProviderKind = "gemini"
    model: str | None = None


class _CredentialBody(BaseModel):
    provider: AIProviderKind
    api_key: str = Field(min_length=1)
    persist: Literal["session", "keyring"] = "session"


class _CredentialTestBody(BaseModel):
    provider: AIProviderKind
    api_key: str | None = None
    key_id: str | None = None
    base_url: str | None = None


class _ProviderModelsBody(BaseModel):
    provider: AIProviderKind = "openai_compat"
    base_url: str | None = None
    api_key: str | None = None
    key_id: str | None = None


class _AddPoolKeyBody(BaseModel):
    api_key: str = Field(min_length=1)
    persist: Literal["session", "keyring"] | bool = "session"
    label: str | None = Field(default=None, max_length=48)


class _ProfileBody(BaseModel):
    scan_id: str
    provider: AIProviderKind = "gemini"
    model: str | None = None
    base_url: str | None = None
    billing_tier: BillingTier = "free"


class _StartJobBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    scan_id: str
    mode: TranslationMode
    free_engine: FreeEngineKind = "google_free"
    style_register: RegisterKind | None = Field(default=None, alias="register")
    provider: AIProviderKind = "gemini"
    model: str | None = None
    base_url: str | None = None
    billing_tier: BillingTier = "free"
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    extra_params: dict[str, Any] = Field(default_factory=dict)
    fallback_chain: list[FallbackProviderEntry] = Field(default_factory=list, max_length=5)
    profile_yaml: str | None = None
    custom_glossary_yaml: str | None = Field(default=None, max_length=524_288)
    custom_qa_rules_yaml: str | None = Field(default=None, max_length=524_288)


class _CustomRulesValidateBody(BaseModel):
    kind: Literal["glossary", "qa_rules"]
    content: str


class _ResumeJobBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    mode: TranslationMode | None = None
    free_engine: FreeEngineKind | None = None
    provider: AIProviderKind | None = None
    model: str | None = None
    base_url: str | None = None
    billing_tier: BillingTier | None = None
    style_register: RegisterKind | None = Field(default=None, alias="register")
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    extra_params: dict[str, Any] = Field(default_factory=dict)


class _ClientBatchSubmitBody(BaseModel):
    batch_id: str = Field(min_length=1)
    translations: list[str] = Field(default_factory=list)
    failed_indices: list[int] = Field(default_factory=list)
    error: str | None = None


class _EditorUnitPatchBody(BaseModel):
    translated_text: str


class _EditorReplaceBody(BaseModel):
    find: str = Field(min_length=1)
    replace: str = ""
    scope: EditorScope = "all"
    file_name: str | None = None
    case_sensitive: bool = False
    whole_word: bool = False


class _EditorResetAllBody(BaseModel):
    scope: EditorScope = "all"
    file_name: str | None = None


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


def create_app(
    *,
    port: int = DEFAULT_WEB_PORT,
    session_token: str | None = None,
    credential_store: CredentialStore | None = None,
    job_manager: JobManager | None = None,
    folder_picker: FolderPickerFn | None = None,
    transport: Any = None,
    keepalive_interval: float = 15.0,
    allow_sse_query_token: bool = True,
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
            sanitize_error_text(str(exc)),
        )
        detail = _resolve_static_error_detail(
            exc,
            _NOT_FOUND_MESSAGES,
            "Data yang diminta tidak ditemukan.",
        )
        return JSONResponse({"detail": detail}, status_code=404)

    @app.exception_handler(JobConflictError)
    async def _handle_conflict(_req: Request, exc: JobConflictError) -> JSONResponse:
        logger.warning(
            "Konflik status tugas (%s): %s",
            type(exc).__name__,
            sanitize_error_text(str(exc)),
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

    @app.exception_handler(UnsafeArchiveError)
    @app.exception_handler(ProjectInspectionError)
    @app.exception_handler(UnsupportedModelStageError)
    @app.exception_handler(yaml.YAMLError)
    @app.exception_handler(zipfile.BadZipFile)
    @app.exception_handler(InvalidFileException)
    @app.exception_handler(ET.ParseError)
    @app.exception_handler(sqlite3.Error)
    @app.exception_handler(OSError)
    @app.exception_handler(KeyError)
    @app.exception_handler(TypeError)
    @app.exception_handler(ValueError)
    async def _handle_bad_request(_req: Request, exc: Exception) -> JSONResponse:
        logger.warning(
            "Permintaan tidak valid (%s): %s",
            type(exc).__name__,
            sanitize_error_text(str(exc)),
        )
        detail = _resolve_static_error_detail(
            exc,
            _BAD_REQUEST_MESSAGES,
            "Permintaan tidak valid. Periksa kembali input, file, atau pengaturan yang dipilih.",
        )
        return JSONResponse({"detail": detail}, status_code=400)

    @app.exception_handler(AIProfilerError)
    @app.exception_handler(AIRefusalError)
    @app.exception_handler(TranslationBackendError)
    @app.exception_handler(OutputBuildError)
    async def _handle_backend_error(_req: Request, exc: Exception) -> JSONResponse:
        logger.warning(
            "Kesalahan layanan pemrosesan (%s): %s",
            type(exc).__name__,
            sanitize_error_text(str(exc)),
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
        template = _TEMPLATE_PATH.read_text(encoding="utf-8")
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
        return HTMLResponse(content=html, headers={"Content-Security-Policy": csp})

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
        else:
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

    @app.post("/api/pick-folder")
    async def pick_folder_route() -> dict[str, str | None]:
        _guard_no_running_job("memilih folder game")
        chosen = await _pick_folder_async()
        return {"path": str(chosen) if chosen else None}

    @app.post("/api/scan", response_model=WebScanSummary)
    async def scan_project(request: Request) -> WebScanSummary:
        _guard_no_running_job("memindai folder atau ZIP baru")
        content_type = request.headers.get("content-type", "").lower()
        if "multipart/form-data" in content_type:
            form = await request.form()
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
            zip_bytes = await read_upload_bounded(
                upload,  # type: ignore[arg-type]
                max_bytes=MAX_ZIP_BYTES,
                label="Uploaded ZIP archive",
            )
            return await manager.register_scan(
                zip_bytes=zip_bytes,
                provider=provider,
                model_id=model_id,
            )

        raw_json = await request.json()
        body = _ScanJsonBody.model_validate(raw_json)
        validated_root = validate_local_mv_project_path(body.project_path)
        return await manager.register_scan(
            project_path=validated_root,
            provider=body.provider,
            model_id=body.model,
        )

    @app.get("/api/credentials", response_model=dict[str, CredentialStatus])
    async def list_credentials() -> dict[str, CredentialStatus]:
        return store.list_statuses()

    @app.post("/api/credentials", response_model=CredentialStatus)
    async def save_credential(body: _CredentialBody) -> CredentialStatus:
        _guard_no_running_job("mengubah kunci API")
        store.set_key(body.provider, body.api_key, persist=body.persist)
        return store.get_status(body.provider)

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
            target_key = store.get_key(body.provider)
            if target_key is None and not (
                body.provider == "openai_compat" and body.base_url and body.base_url.strip()
            ):
                raise HTTPException(
                    status_code=400,
                    detail="Masukkan atau pilih API key terlebih dahulu.",
                )
        return await test_provider_api_key(
            body.provider,
            target_key,
            base_url=body.base_url,
            transport=effective_transport,
        )

    @app.post("/api/credentials/{provider}/keys", response_model=CredentialStatus)
    async def add_pool_credential(
        provider: AIProviderKind,
        body: _AddPoolKeyBody,
    ) -> CredentialStatus:
        _guard_no_running_job("menambah kunci API cadangan")
        store.add_key(provider, body.api_key, persist=body.persist, label=body.label)
        return store.get_status(provider)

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
        prof = await manager.run_profiler(
            scan_id=body.scan_id,
            provider=body.provider,
            model_id=body.model,
            base_url=body.base_url,
            billing_tier=body.billing_tier,
        )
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
                terms = parse_custom_glossary_text(body.content)
                return JSONResponse({"valid": True, "summary": {"terms": len(terms)}})
            rules = parse_custom_qa_rules_text(body.content)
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
                sanitize_error_text(str(exc)),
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
                sanitize_error_text(str(exc)),
            )
            detail = (
                "Format glosarium kustom tidak valid. Pastikan setiap entri memiliki "
                "istilah sumber dan terjemahan yang benar."
                if body.kind == "glossary"
                else "Format aturan QA kustom tidak valid. Periksa struktur YAML/JSON "
                "serta pola regex yang dimasukkan."
            )
            return JSONResponse({"detail": detail}, status_code=400)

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
            return manager.resume_job(job_id)
        extra_kwargs: dict[str, Any] = {}
        if body.free_engine is not None:
            extra_kwargs["free_engine"] = body.free_engine
        if body.temperature is not None:
            extra_kwargs["temperature"] = body.temperature
        if "extra_params" in body.model_fields_set:
            extra_kwargs["extra_params"] = body.extra_params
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
    async def stream_job_events(job_id: str) -> StreamingResponse:
        manager.get_snapshot(job_id)

        async def _event_stream() -> AsyncIterator[str]:
            if shutdown_event.is_set() or manager.is_shutting_down:
                return
            sub_iter = manager.subscribe(job_id).__aiter__()
            shutdown_waiter: asyncio.Task[bool] | None = None
            next_item_task: asyncio.Task[tuple[str, str]] | None = None
            try:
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
                aclose = getattr(sub_iter, "aclose", None)
                if callable(aclose):
                    with suppress(Exception):
                        await aclose()

        return StreamingResponse(
            _event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-store",
                "X-Accel-Buffering": "no",
            },
        )

    @app.get("/api/jobs/{job_id}/summary", response_model=WebJobSummary)
    async def get_job_summary_route(job_id: str) -> WebJobSummary:
        return await manager.get_job_summary(job_id)

    @app.get("/api/jobs/{job_id}/download/{artifact}")
    async def download_job_artifact(
        job_id: str,
        artifact: ArtifactKind,
        collapsed: bool = False,
    ) -> FileResponse:
        path, filename, media_type = await manager.get_artifact_path(
            job_id,
            artifact,
            collapsed=collapsed,
        )
        return FileResponse(path=path, filename=filename, media_type=media_type)

    @app.post("/api/jobs/{job_id}/import-xlsx")
    async def import_job_xlsx(job_id: str, file: UploadFile) -> dict[str, int]:
        raw_bytes = await read_upload_bounded(
            file,
            max_bytes=MAX_XLSX_BYTES,
            label="Uploaded XLSX file",
        )
        if not raw_bytes:
            raise HTTPException(
                status_code=400,
                detail="File Excel (.xlsx) yang diunggah kosong.",
            )
        imported = await manager.import_xlsx_for_job(job_id, raw_bytes)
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

    @app.post("/api/jobs/{job_id}/rebuild", response_model=EditorRebuildResponse)
    async def rebuild_job_editor_artifacts(job_id: str) -> EditorRebuildResponse:
        return await manager.rebuild_job_artifacts(job_id)

    # Wrap security middlewares LIFO: TrustedHost outermost, LocalSecurity inner.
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
