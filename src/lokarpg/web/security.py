"""Localhost security guards, tiered credential storage, log redaction, and safe zip extraction."""

from __future__ import annotations

import hmac
import io
import logging
import os
import posixpath
import re
import socket
import stat
import threading
import zipfile
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path, PurePosixPath
from typing import Any, Literal, get_args

from fastapi import UploadFile
from fastapi.responses import JSONResponse
from pydantic import SecretStr
from starlette.datastructures import Headers, MutableHeaders, QueryParams
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from lokarpg.core.models import AIProviderKind, CredentialSource, CredentialStatus
from lokarpg.engines.rm_json.inspector import resolve_mv_layout
from lokarpg.translators.ai_client import ENV_KEY_BY_PROVIDER, sanitize_error_text

DEFAULT_WEB_HOST = "127.0.0.1"
DEFAULT_WEB_PORT = 18470
KEYRING_SERVICE_NAME = "rpgmv-id-translator"
MAX_ZIP_BYTES = 100 * 1024 * 1024
MAX_XLSX_BYTES = 25 * 1024 * 1024
MAX_RULES_YAML_BYTES = 512 * 1024
MAX_ZIP_FILES = 5000

_UNSET = object()
_PROVIDERS: tuple[AIProviderKind, ...] = tuple(get_args(AIProviderKind))
_SSE_EVENTS_PATH_RE = re.compile(r"^/api/jobs/[^/]+/events$")

try:
    from keyring.errors import KeyringError as _KeyringError
except ImportError:
    _KeyringError = OSError

_SECURITY_HEADERS: dict[str, str] = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store, no-cache, must-revalidate",
}


def build_static_asset_allowlist(static_dir: Path) -> dict[str, Path]:
    """Index bundled static files as `{rel_posix: resolved_path}` for taint-free lookup."""
    root = static_dir.resolve()
    root_str = os.path.normpath(str(root))
    allowlist: dict[str, Path] = {}
    if not root.is_dir():
        return allowlist
    for entry in root.rglob("*"):
        if not entry.is_file():
            continue
        resolved = entry.resolve()
        resolved_str = os.path.normpath(str(resolved))
        if os.path.commonpath([root_str, resolved_str]) != root_str:
            continue
        rel = resolved.relative_to(root).as_posix()
        allowlist[rel] = resolved
    return allowlist


def resolve_static_asset_path(
    allowlist: Mapping[str, Path],
    asset_path: str,
) -> Path | None:
    """Resolve an HTTP static asset request strictly from pre-indexed allowlist entries."""
    if not asset_path or "\x00" in asset_path or "\\" in asset_path:
        return None
    if asset_path.startswith("/") or ".." in asset_path.split("/"):
        return None
    normalized = posixpath.normpath(asset_path).lstrip("/")
    if not normalized or normalized == "." or normalized.startswith(".."):
        return None
    return allowlist.get(normalized)


def validate_local_mv_project_path(raw_path: str) -> Path:
    """Canonicalize and validate a local unpacked RPG Maker MV project directory."""
    if not isinstance(raw_path, str):
        raise TypeError("Project path must be a string")
    if "\x00" in raw_path:
        raise ValueError("Project path contains invalid null byte")
    cleaned = raw_path.strip()
    if not cleaned:
        raise ValueError("Project path must not be empty")
    if ".." in Path(cleaned).parts:
        raise ValueError("Path traversal segments ('..') are not allowed in project path")

    normalized_str = os.path.normpath(os.path.expanduser(cleaned))
    try:
        resolved = Path(normalized_str).resolve(strict=True)
    except OSError as exc:
        raise ValueError(f"Project directory does not exist: {cleaned}") from exc
    if not resolved.is_dir():
        raise ValueError(f"Project path is not a directory: {resolved}")

    _, data_dir = resolve_mv_layout(resolved)
    if not (data_dir / "System.json").is_file():
        raise ValueError(f"RPG Maker MV/MZ System.json not found in {data_dir}")
    return resolved


class UnsafeArchiveError(ValueError):
    """Raised when an uploaded archive violates path traversal, symlink, or size rules."""


def find_available_port(
    host: str = DEFAULT_WEB_HOST,
    preferred: int = DEFAULT_WEB_PORT,
) -> int:
    """Bind `preferred` on `host`, falling back cleanly to an ephemeral port if occupied."""
    if not (0 <= preferred <= 65535):
        raise ValueError(f"Port must be between 0 and 65535, got {preferred}")
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    if preferred > 0:
        with socket.socket(family, socket.SOCK_STREAM) as sock:
            try:
                sock.bind((host, preferred))
                return int(sock.getsockname()[1])
            except OSError:
                pass
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def _load_default_keyring() -> Any | None:
    try:
        import keyring
        from keyring.backends.fail import Keyring as FailKeyring
    except ImportError:
        return None
    try:
        backend = keyring.get_keyring()
    except (_KeyringError, OSError, RuntimeError, ValueError):
        return None
    if isinstance(backend, FailKeyring):
        return None
    return keyring


class CredentialStore:
    """Tiered API key store: in-memory session -> OS keyring -> environment variables."""

    def __init__(
        self,
        *,
        keyring_backend: Any = _UNSET,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._session: dict[str, SecretStr] = {}
        self._known_secrets: set[str] = set()
        self._environ: Mapping[str, str] = os.environ if environ is None else environ
        self._keyring = _load_default_keyring() if keyring_backend is _UNSET else keyring_backend
        self._keyring_broken = self._keyring is None
        for p in _PROVIDERS:
            env_k = self._read_env(p)
            if env_k is not None:
                self._known_secrets.add(env_k.get_secret_value())

    @property
    def keyring_available(self) -> bool:
        """Return True when a functional OS keyring backend is configured."""
        return self._keyring is not None and not self._keyring_broken

    def _read_keyring(self, provider: AIProviderKind) -> SecretStr | None:
        if not self.keyring_available or provider == "ollama":
            return None
        try:
            raw = self._keyring.get_password(KEYRING_SERVICE_NAME, provider)
        except (_KeyringError, OSError, RuntimeError, ValueError):
            self._keyring_broken = True
            return None
        if isinstance(raw, str) and raw.strip():
            cleaned = raw.strip()
            with self._lock:
                self._known_secrets.add(cleaned)
            return SecretStr(cleaned)
        return None

    def _read_env(self, provider: AIProviderKind) -> SecretStr | None:
        for env_name in ENV_KEY_BY_PROVIDER.get(provider, ()):
            raw = self._environ.get(env_name, "").strip()
            if raw:
                return SecretStr(raw)
        return None

    def set_key(
        self,
        provider: AIProviderKind,
        api_key: str,
        *,
        persist: Literal["session", "keyring"] = "session",
    ) -> Literal["session", "keyring"]:
        """Store an API key in session memory or OS keyring, falling back cleanly."""
        if provider == "ollama":
            raise ValueError("Ollama runs locally and does not use API keys")
        cleaned = api_key.strip()
        if not cleaned:
            raise ValueError("API key must not be empty")
        with self._lock:
            self._known_secrets.add(cleaned)
            if persist == "keyring" and self.keyring_available:
                try:
                    self._keyring.set_password(KEYRING_SERVICE_NAME, provider, cleaned)
                    self._session.pop(provider, None)
                    return "keyring"
                except (_KeyringError, OSError, RuntimeError, ValueError):
                    self._keyring_broken = True
            self._session[provider] = SecretStr(cleaned)
            return "session"

    def get_key(self, provider: AIProviderKind) -> SecretStr | None:
        """Resolve provider key with strict precedence: session -> keyring -> env."""
        if provider == "ollama":
            return None
        with self._lock:
            if provider in self._session:
                return self._session[provider]
        kr = self._read_keyring(provider)
        if kr is not None:
            return kr
        env_key = self._read_env(provider)
        if env_key is not None:
            with self._lock:
                self._known_secrets.add(env_key.get_secret_value())
        return env_key

    def delete_key(self, provider: AIProviderKind) -> None:
        """Remove provider credentials from session memory and OS keyring."""
        with self._lock:
            self._session.pop(provider, None)
        if self.keyring_available:
            try:
                self._keyring.delete_password(KEYRING_SERVICE_NAME, provider)
            except (_KeyringError, OSError, RuntimeError, ValueError):
                pass

    def get_status(self, provider: AIProviderKind) -> CredentialStatus:
        """Return non-secret credential availability and effective source."""
        source: CredentialSource = "none"
        with self._lock:
            has_session = provider in self._session
        if has_session:
            source = "session"
        elif self._read_keyring(provider) is not None:
            source = "keyring"
        elif self._read_env(provider) is not None:
            source = "env"
        return CredentialStatus(
            provider=provider,
            configured=source != "none",
            source=source,
            keyring_available=self.keyring_available,
        )

    def list_statuses(self) -> dict[str, CredentialStatus]:
        """Return non-secret statuses across all supported providers."""
        return {p: self.get_status(p) for p in _PROVIDERS}

    def iter_active_secrets(self) -> list[str]:
        """Return thread-safe snapshot of tracked secrets without calling OS keyring IPC."""
        with self._lock:
            return list(self._known_secrets)


class SecretRedactingFilter(logging.Filter):
    """Scrub API keys, session tokens, and query secrets from log records."""

    def __init__(
        self,
        *,
        secret_getter: Callable[[], Iterable[str]] | None = None,
    ) -> None:
        super().__init__()
        self._secret_getter = secret_getter

    def _scrub_text(self, text: str) -> str:
        out = text
        if self._secret_getter is not None:
            for secret_val in self._secret_getter():
                if secret_val and len(secret_val) >= 4:
                    out = out.replace(secret_val, "[REDACTED]")
        return sanitize_error_text(out)

    def filter(self, record: logging.LogRecord) -> bool:
        """Redact secrets while keeping `uvicorn.access` tuple args intact for AccessFormatter."""
        if record.name == "uvicorn.access" and isinstance(record.args, tuple):
            if isinstance(record.msg, str):
                record.msg = self._scrub_text(record.msg)
            record.args = tuple(
                self._scrub_text(arg) if isinstance(arg, str) else arg for arg in record.args
            )
            return True

        color_message = record.__dict__.get("color_message")
        if isinstance(color_message, str):
            try:
                formatted_color = color_message % record.args if record.args else color_message
                record.__dict__["color_message"] = self._scrub_text(formatted_color)
            except (TypeError, ValueError):
                record.__dict__.pop("color_message", None)

        try:
            rendered = record.getMessage()
        except (TypeError, ValueError):
            rendered = str(record.msg)
        record.msg = self._scrub_text(rendered)
        record.args = None
        return True


_WINDOWS_RESERVED_NAMES: frozenset[str] = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


def _validate_zip_member_path(raw_name: str) -> PurePosixPath | None:
    if not raw_name:
        return None
    if "\x00" in raw_name:
        raise UnsafeArchiveError(f"Null byte not allowed in archive path: {raw_name!r}")
    if "\\" in raw_name or raw_name.startswith("/"):
        raise UnsafeArchiveError(f"Unsafe absolute or backslash path in archive: {raw_name!r}")
    if re.match(r"^[A-Za-z]:", raw_name):
        raise UnsafeArchiveError(f"Drive-prefixed path not allowed in archive: {raw_name!r}")
    posix = PurePosixPath(raw_name)
    if not posix.parts or any(part in ("..", ".", "") for part in posix.parts):
        raise UnsafeArchiveError(f"Unsafe directory or traversal path in archive: {raw_name!r}")
    for part in posix.parts:
        stem = part.split(".", 1)[0].rstrip(" ").upper()
        if stem in _WINDOWS_RESERVED_NAMES:
            raise UnsafeArchiveError(
                f"Windows reserved device name not allowed in archive: {raw_name!r}"
            )
    if raw_name.endswith("/"):
        return None
    return posix


async def read_upload_bounded(
    upload: UploadFile,
    *,
    max_bytes: int,
    label: str = "uploaded file",
) -> bytes:
    """Read an uploaded file stream cleanly while enforcing a strict byte cap before RAM growth."""
    chunks: list[bytes] = []
    total = 0
    while chunk := await upload.read(65536):
        total += len(chunk)
        if total > max_bytes:
            raise ValueError(f"{label} exceeds max allowed size ({max_bytes} bytes)")
        chunks.append(chunk)
    return b"".join(chunks)


def safe_extract_zip(
    archive: Path | bytes,
    dest_dir: Path,
    *,
    max_uncompressed_bytes: int = MAX_ZIP_BYTES,
    max_files: int = MAX_ZIP_FILES,
) -> Path:
    """Safely extract a ZIP archive with symlink, traversal, and size caps."""
    dest_resolved = dest_dir.resolve()
    dest_resolved.mkdir(parents=True, exist_ok=True)
    source: Path | io.BytesIO = archive if isinstance(archive, Path) else io.BytesIO(archive)

    try:
        zf_cm = zipfile.ZipFile(source, "r")
    except zipfile.BadZipFile as exc:
        raise UnsafeArchiveError(f"Invalid ZIP archive: {exc}") from exc

    with zf_cm as zf:
        infos = zf.infolist()
        if len(infos) > max_files:
            raise UnsafeArchiveError(f"Archive exceeds maximum file limit ({max_files})")

        declared_total = 0
        validated: list[tuple[zipfile.ZipInfo, PurePosixPath]] = []
        seen_casefold: set[str] = set()

        for info in infos:
            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode):
                raise UnsafeArchiveError(f"Symlink entry forbidden in archive: {info.filename!r}")
            posix = _validate_zip_member_path(info.filename)
            if posix is None:
                continue
            norm_key = posix.as_posix().casefold()
            if norm_key in seen_casefold:
                raise UnsafeArchiveError(
                    f"Case-insensitive duplicate path collision in archive: {info.filename!r}"
                )
            seen_casefold.add(norm_key)
            declared_total += info.file_size
            if declared_total > max_uncompressed_bytes:
                raise UnsafeArchiveError(
                    f"Archive exceeds max uncompressed size ({max_uncompressed_bytes} bytes)"
                )
            validated.append((info, posix))

        if validated:
            top_dirs = {p.parts[0] for _, p in validated}
            if (
                len(top_dirs) == 1
                and all(len(p.parts) >= 2 for _, p in validated)
                and next(iter(top_dirs)).casefold() not in ("www", "data")
                and any(
                    p.parts[1:] in (("www", "data", "System.json"), ("data", "System.json"))
                    for _, p in validated
                )
            ):
                validated = [(info, PurePosixPath(*p.parts[1:])) for info, p in validated]

        has_root_system_json = any(
            len(p.parts) == 1 and p.name == "System.json" for _, p in validated
        )
        has_nested_data = any(len(p.parts) >= 2 and p.parts[-2] == "data" for _, p in validated)

        # Flat ZIPs containing raw MV/MZ JSONs (e.g. Map001.json, System.json) nest under data/.
        target_base = (
            dest_resolved / "data"
            if has_root_system_json and not has_nested_data
            else dest_resolved
        )
        target_base.mkdir(parents=True, exist_ok=True)

        running_bytes = 0
        for info, posix in validated:
            out_path = (target_base.joinpath(*posix.parts)).resolve()
            if not out_path.is_relative_to(dest_resolved):
                raise UnsafeArchiveError(f"Archive member escapes target dir: {info.filename!r}")
            out_path.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src_stream, out_path.open("wb") as dst_stream:
                while chunk := src_stream.read(65536):
                    running_bytes += len(chunk)
                    if running_bytes > max_uncompressed_bytes:
                        raise UnsafeArchiveError(
                            f"Decompressed bytes exceed limit ({max_uncompressed_bytes})"
                        )
                    dst_stream.write(chunk)

    return dest_resolved


class LocalSecurityMiddleware:
    """Pure ASGI middleware enforcing localhost Origin, X-Local-Token, and security headers."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        allowed_origins: frozenset[str],
        session_token: str,
        allow_sse_query_token: bool = True,
    ) -> None:
        self.app = app
        self.allowed_origins = allowed_origins
        self.session_token = session_token
        self.allow_sse_query_token = allow_sse_query_token

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Validate Origin and X-Local-Token and inject security headers cleanly."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        origin = headers.get("origin")
        if origin is not None and origin not in self.allowed_origins:
            resp = JSONResponse(
                {"detail": "Forbidden Origin"},
                status_code=403,
                headers=_SECURITY_HEADERS,
            )
            await resp(scope, receive, send)
            return

        path = str(scope.get("path", ""))
        method = str(scope.get("method", "GET")).upper()
        if path == "/api" or path.startswith("/api/"):
            provided = headers.get("x-local-token", "")
            if (
                not provided
                and self.allow_sse_query_token
                and method == "GET"
                and _SSE_EVENTS_PATH_RE.fullmatch(path) is not None
            ):
                query = QueryParams(scope.get("query_string", b""))
                provided = query.get("token", "")
            if not provided or not hmac.compare_digest(provided, self.session_token):
                resp = JSONResponse(
                    {"detail": "Invalid or missing X-Local-Token"},
                    status_code=403,
                    headers=_SECURITY_HEADERS,
                )
                await resp(scope, receive, send)
                return

        async def _send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                resp_headers = MutableHeaders(scope=message)
                for header_name, header_val in _SECURITY_HEADERS.items():
                    resp_headers.setdefault(header_name, header_val)
            await send(message)

        await self.app(scope, receive, _send_with_headers)
